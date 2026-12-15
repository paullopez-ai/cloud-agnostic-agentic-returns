# ============================================================================
# tests/test_graph.py — the LangGraph baseline behaves per design/DESIGN.md §1
# ----------------------------------------------------------------------------
# Two flavors of test here:
#   1. UNIT tests of the pure routing/edge helpers and route_node — proving the
#      graph delegates decisions to core/ and never re-encodes a threshold.
#   2. INTEGRATION tests of the compiled graph, driven with INJECTED FAKES (a
#      fake data bridge + a fake LLM provider) so every terminal path and the
#      human-in-the-loop interrupt are reachable deterministically — with NO
#      SQLite and NO network. That satisfies the "LLM mocked in tests / no
#      real cloud calls" requirement structurally: the fake simply never calls out.
#
# WHY inject fakes instead of monkeypatching: build_graph(provider, data=...) was
# written to take both collaborators as arguments, so a test constructs exactly
# the world it wants. This is also the seam Day 4 uses to swap in the MCP client.
# ============================================================================
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from pydantic import BaseModel  # used by the checkpoint-allowlist tests below

from core.domain import (
    CustomerHistory,
    Determination,
    Order,
    OrderItem,
    Outcome,
    Policy,
    PolicyEvaluation,
    RefundResult,
    ReturnRequest,
)
from core.providers import LLMResult
from core.policy_engine import PolicyReply
from core.domain import AuditMeta

from langgraph_app import graph as graph_mod
from langgraph_app.graph import (
    build_graph,
    human_edge,
    order_valid_edge,
    policy_edge,
    route_edge,
)
from langgraph_app import nodes


# ---------------------------------------------------------------------------
# Test doubles: a fake LLM provider and a fake data bridge.
# ---------------------------------------------------------------------------
class FakeProvider:
    """LLMProvider double returning a fixed confidence — no network, no SDK."""

    def __init__(self, confidence: float, eligible: bool = True):
        self._confidence = confidence
        self._eligible = eligible

    def generate(self, prompt: str, schema) -> LLMResult:
        reply = PolicyReply(
            eligible=self._eligible,
            confidence=self._confidence,
            reasons=[f"fake confidence {self._confidence}"],
        )
        return LLMResult(data=reply, audit=AuditMeta(provider="fake", model="fake"))


def _request(category: str = "apparel") -> ReturnRequest:
    return ReturnRequest(
        request_id="RET-TEST", order_id="ORD-TEST", customer_id="CUST-TEST",
        item_sku="SKU-TEST", category=category, reason="too small",
        request_date=date(2026, 7, 10), label="clean",
    )


def _order() -> Order:
    return Order(
        order_id="ORD-TEST", customer_id="CUST-TEST", order_date=date(2026, 7, 1),
        items=[OrderItem(sku="SKU-TEST", category="apparel", name="Shirt", qty=1, unit_price=40.0)],
        total=40.0, currency="USD", status="delivered",
    )


def _history(prior_flags: int = 0, return_rate: float = 0.1, age_days: int = 500) -> CustomerHistory:
    return CustomerHistory(
        customer_id="CUST-TEST", total_orders=10, total_returns=1,
        return_rate=return_rate, prior_fraud_flags=prior_flags, account_age_days=age_days,
    )


def _policy_eval(hard_block: bool = False) -> PolicyEvaluation:
    return PolicyEvaluation(
        eligible=not hard_block, reasons=["within window" if not hard_block else "final sale"],
        hard_block=hard_block, discretionary=not hard_block,
        refund_amount=None if hard_block else 40.0,
        restocking_fee=None if hard_block else 0.0,
    )


def _fake_data(
    *, order: Order | None, history: CustomerHistory, policy_eval: PolicyEvaluation
) -> SimpleNamespace:
    """A stand-in for the data bridge exposing exactly the funcs the nodes call."""
    return SimpleNamespace(
        get_order=lambda oid: order,
        get_policy=lambda cat: Policy(
            category=cat, window_days=30, restocking_fee_pct=0.0,
            final_sale=False, conditions=[], version="test",
        ),
        evaluate_policy=lambda o, r: policy_eval,
        get_customer_history=lambda cid: history,
        create_refund=lambda order_id, amount, currency, reason: RefundResult(
            refund_id="REF-TEST", order_id=order_id, amount=amount,
            currency=currency, status="issued", created_at=datetime(2026, 7, 11, 12, 0, 0),
        ),
    )


def _run(app, request, human_approved: bool | None = None) -> Determination:
    """Invoke the graph, auto-resuming a human-review interrupt if one fires."""
    config = {"configurable": {"thread_id": request.request_id}}
    app.invoke({"request": request}, config)
    snap = app.get_state(config)
    if "human_review" in snap.next:
        app.update_state(config, {"human_approved": human_approved})
        app.invoke(None, config)
        snap = app.get_state(config)
    return snap.values["determination"]


# ---------------------------------------------------------------------------
# 1. Unit tests: edges + route_node delegate to core, never re-encode thresholds.
# ---------------------------------------------------------------------------
def test_build_graph_compiles():
    app = build_graph(FakeProvider(0.9))
    assert hasattr(app, "invoke")  # a compiled LangGraph app


def test_order_valid_edge():
    assert order_valid_edge({"order": _order()}) == "check_policy"
    assert order_valid_edge({"order": None}) == "deny"


def test_policy_edge_hard_block_denies():
    assert policy_edge({"policy_eval": _policy_eval(hard_block=True)}) == "deny"
    assert policy_edge({"policy_eval": _policy_eval(hard_block=False)}) == "fraud_check"


def test_human_edge():
    assert human_edge({"human_approved": True}) == "issue_refund"
    assert human_edge({"human_approved": False}) == "deny"
    assert human_edge({}) == "deny"  # no decision recorded => fail safe to deny


@pytest.mark.parametrize("outcome", list(Outcome))
def test_route_edge_covers_every_outcome(outcome):
    """Every Outcome maps to a real successor node (no KeyError on a new outcome)."""
    state = {"determination": Determination(
        outcome=outcome, confidence=0.5, fraud_score=0.1, reasons=["x"],
    )}
    assert route_edge(state) in {"auto_approve", "human_review", "deny"}


@pytest.mark.parametrize(
    "confidence,fraud,expected",
    [
        (0.95, 0.10, Outcome.AUTO_APPROVE),   # confident, clean
        (0.72, 0.10, Outcome.HUMAN_REVIEW),   # mid-band [0.60,0.85)
        (0.30, 0.10, Outcome.DENY),           # below floor
        (0.95, 0.80, Outcome.HUMAN_REVIEW),   # fraud override beats high confidence
    ],
)
def test_route_node_delegates_to_core_routing(confidence, fraud, expected):
    """route_node's outcome must equal core.routing.route for the same signals."""
    state = {
        "request": _request(), "confidence": confidence, "fraud_score": fraud,
        "policy_eval": _policy_eval(), "order": _order(),
    }
    delta = nodes.route_node(state)
    assert delta["determination"].outcome == expected


# ---------------------------------------------------------------------------
# 2. Integration tests: each terminal path is reachable through the compiled graph.
# ---------------------------------------------------------------------------
def test_auto_approve_path_issues_refund():
    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval())
    app = build_graph(FakeProvider(0.95), data=data)
    det = _run(app, _request())
    assert det.outcome == Outcome.AUTO_APPROVE
    assert det.refund_amount == 40.0  # policy-computed refund flowed through


def test_low_confidence_denies():
    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval())
    app = build_graph(FakeProvider(0.30), data=data)
    det = _run(app, _request())
    assert det.outcome == Outcome.DENY
    assert det.refund_amount is None


def test_hard_block_denies_without_calling_the_model():
    # A provider that explodes if called proves the hard-block path skips the LLM.
    class BoomProvider:
        def generate(self, prompt, schema):
            raise AssertionError("model must not be called on a hard policy block")

    data = _fake_data(
        order=_order(), history=_history(), policy_eval=_policy_eval(hard_block=True)
    )
    app = build_graph(BoomProvider(), data=data)
    det = _run(app, _request())
    assert det.outcome == Outcome.DENY


def test_invalid_order_denies():
    data = _fake_data(order=None, history=_history(), policy_eval=_policy_eval())
    app = build_graph(FakeProvider(0.95), data=data)
    det = _run(app, _request())
    assert det.outcome == Outcome.DENY


# ---------------------------------------------------------------------------
# 3. Human-in-the-loop: interrupt_before fires; resume approve/reject both work.
# ---------------------------------------------------------------------------
def _fraud_forcing_graph(provider_conf: float = 0.90):
    """A world where fraud_score > 0.70 (many prior flags) forces human review."""
    data = _fake_data(
        order=_order(),
        history=_history(prior_flags=3, return_rate=0.9, age_days=5),  # very risky
        policy_eval=_policy_eval(),
    )
    return build_graph(FakeProvider(provider_conf), data=data)


def test_interrupt_fires_before_human_review():
    app = _fraud_forcing_graph()
    req = _request()
    config = {"configurable": {"thread_id": req.request_id}}
    app.invoke({"request": req}, config)
    # The run paused; the next pending node is human_review (not a terminal).
    assert "human_review" in app.get_state(config).next


def test_human_approve_resumes_to_refund():
    det = _run(_fraud_forcing_graph(), _request(), human_approved=True)
    assert det.outcome == Outcome.HUMAN_REVIEW
    assert det.refund_amount == 40.0  # approval => refund issued
    assert any("approved" in r for r in det.reasons)


def test_human_reject_resumes_to_deny():
    det = _run(_fraud_forcing_graph(), _request(), human_approved=False)
    assert det.outcome == Outcome.DENY
    assert det.refund_amount is None


# ---------------------------------------------------------------------------
# 4. Full synthetic run: all 60 requests reach a valid Determination (LLM stubbed).
# ----------------------------------------------------------------------------
# Day 4: this is now a REAL end-to-end MCP run. `build_graph(StubProvider())` uses
# the default `data=mcp_client`, which spawns the two MCP servers as subprocesses
# and calls their tools over stdio. Only the LLM is stubbed (offline); the tool
# layer is the genuine article. We tear the servers down in a finally so the test
# never leaks child processes.
# ---------------------------------------------------------------------------
def test_full_synthetic_run_produces_60_valid_determinations():
    from langgraph_app import mcp_client
    from langgraph_app.main import StubProvider, run_one

    app = build_graph(StubProvider())  # default data=mcp_client (real MCP) + offline stub
    try:
        requests = mcp_client.iter_return_requests()
        assert len(requests) == 60

        outcomes = [run_one(app, req) for req in requests]
        assert len(outcomes) == 60
        valid = {o.value for o in Outcome}
        assert all(o in valid for o in outcomes)
    finally:
        mcp_client.shutdown()


# ---------------------------------------------------------------------------
# Checkpoint deserialization allowlist (security boundary).
# ---------------------------------------------------------------------------
# Added 2026-08-04 after the first live Azure run surfaced:
#   "Deserializing unregistered type core.domain.ReturnRequest from checkpoint.
#    This will be blocked in a future version."
# These tests pin BOTH halves of the fix: our domain types survive a checkpoint
# round-trip, and a type we did NOT list is refused rather than constructed.
# ---------------------------------------------------------------------------
class TestCheckpointAllowlist:
    def test_every_domain_type_crossing_the_checkpoint_is_listed(self):
        """Guard against a new state field being added without allowlisting it.

        The graph's state carries these nine types; if someone adds a tenth to
        ReturnsState and forgets the allowlist, deserialization starts warning
        today and BREAKS whenever LangGraph flips the default to strict.
        """
        from langgraph_app.graph import CHECKPOINTED_DOMAIN_TYPES

        names = {t.__name__ for t in CHECKPOINTED_DOMAIN_TYPES}
        assert names == {
            "ReturnRequest", "Order", "Policy", "PolicyEvaluation",
            "CustomerHistory", "AuditMeta", "Outcome", "Determination",
            "RefundResult",
        }
        # All must come from core.domain — the allowlist is keyed on module path.
        assert {t.__module__ for t in CHECKPOINTED_DOMAIN_TYPES} == {"core.domain"}

    def test_allowed_domain_type_round_trips(self):
        """A listed type must serialize and come back as the SAME type."""
        from langgraph_app.graph import build_checkpoint_serializer

        serde = build_checkpoint_serializer()
        original = Outcome.AUTO_APPROVE
        restored = serde.loads_typed(serde.dumps_typed(original))
        assert restored == original

    def test_blocked_type_degrades_silently_without_the_allowlist(self):
        """Document the failure mode this fix prevents — it is NOT a crash.

        Verified against langgraph 1.2.10: a blocked type is not refused loudly,
        it is degraded to a primitive. Without the allowlist a future strict
        LangGraph would turn Determination.outcome from an Enum into a plain str
        and nothing would raise. This test exists so that if LangGraph ever
        changes to raising instead, we find out here rather than in production.
        """
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

        payload = JsonPlusSerializer().dumps_typed(Outcome.AUTO_APPROVE)
        no_allowlist = JsonPlusSerializer(allowed_msgpack_modules=None)
        degraded = no_allowlist.loads_typed(payload)
        assert not isinstance(degraded, Outcome), "expected silent degradation"
        assert degraded == "auto_approve"  # an equal-looking str, not the Enum

    def test_unlisted_type_is_not_reconstructed(self):
        """THE SECURITY PROPERTY: an unlisted class must not be instantiated.

        LangGraph's permissive default would happily rebuild ANY type named in a
        checkpoint — the documented code-execution risk if an attacker can write
        to the checkpoint store. With an explicit allowlist, a tampered payload
        naming some other class is refused (raised or degraded), never revived
        into a live object of that class.
        """
        from langgraph_app.graph import build_checkpoint_serializer

        class NotAllowed(BaseModel):
            value: str = "x"

        serde = build_checkpoint_serializer()
        try:
            restored = serde.loads_typed(serde.dumps_typed(NotAllowed()))
        except Exception:
            return  # refused outright — the strongest possible outcome
        assert not isinstance(restored, NotAllowed), (
            "an unlisted type was reconstructed; the allowlist is not in effect"
        )
