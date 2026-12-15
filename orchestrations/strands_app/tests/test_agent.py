# ============================================================================
# orchestrations/strands_app/tests/test_agent.py — proves the gate compensation holds
# ----------------------------------------------------------------------------
# Mirrors langgraph_app/tests/test_graph.py's shape (fake data module + fake
# provider, no SQLite/network/real model), but tests a DIFFERENT thing: since
# Strands has no graph edges to unit-test, the acceptance criteria that matter
# here are (1) tools.py's tools return the DESIGN-shaped data, (2) route() is
# the only path to an outcome, and (3) the audit invariant holds across the
# offline scripted run — i.e. that Day 6's "bought-back guarantee" is real.
#
# `RETURNS_MOCK_LLM=1`-style determinism: run_return_agent(model=None) drives
# agent._run_scripted, which calls the SAME @tool functions a real model would
# — no strands.Agent event loop or real model is exercised in this file (that
# would require network/API keys); see agent.py's _run_scripted docstring for
# why that split is honest rather than a shortcut.
# ============================================================================
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from core.domain import (
    AuditMeta,
    CustomerHistory,
    Order,
    OrderItem,
    Outcome,
    Policy,
    PolicyEvaluation,
    RefundResult,
    ReturnRequest,
)
from core.policy_engine import PolicyReply
from core.providers import LLMResult
from core.routing import route as core_route

from strands_app.agent import audit_invariant_holds, run_return_agent
from strands_app.tools import build_tools


# ---------------------------------------------------------------------------
# Test doubles — same shapes as langgraph_app's, since both apps reach the
# same MCP contract and the same LLMProvider protocol.
# ---------------------------------------------------------------------------
class FakeProvider:
    """LLMProvider double returning a FIXED confidence — no network, no SDK."""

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
    *, order: Order | None, history: CustomerHistory | None, policy_eval: PolicyEvaluation
) -> SimpleNamespace:
    """A stand-in for mcp_client exposing exactly the six functions tools.py calls."""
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


# ---------------------------------------------------------------------------
# 1. Unit tests: the tools themselves return DESIGN-shaped data, no re-encoded
#    business logic (they delegate to core/ and the fake data module).
# ---------------------------------------------------------------------------
def test_tools_are_plain_callables_too():
    """The @tool decorator must not stop a tool from being called directly (agent._run_scripted relies on this)."""
    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval())
    tools, state = build_tools(_request(), FakeProvider(0.9), data=data)
    validate_order, check_policy, fraud_check, score_confidence, route, issue_refund = tools

    assert validate_order()["valid"] is True
    assert state["order"] is not None


def test_validate_order_rejects_ownership_mismatch():
    mismatched_order = _order().model_copy(update={"customer_id": "SOMEONE-ELSE"})
    data = _fake_data(order=mismatched_order, history=_history(), policy_eval=_policy_eval())
    tools, state = build_tools(_request(), FakeProvider(0.9), data=data)
    validate_order = tools[0]

    result = validate_order()
    assert result["valid"] is False
    assert state["order"] is None  # fail-safe: mismatched order treated as missing


def test_check_policy_hard_block_short_circuits():
    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval(hard_block=True))
    tools, state = build_tools(_request(), FakeProvider(0.9), data=data)
    validate_order, check_policy, *_ = tools

    validate_order()
    result = check_policy()
    assert result["hard_block"] is True
    assert state["policy_eval"].hard_block is True


def test_fraud_check_delegates_to_core_fraud_scoring():
    """fraud_check must not re-derive fraud math — same score core.fraud_scoring.assess_fraud would give."""
    from core.fraud_scoring import assess_fraud

    history = _history(prior_flags=2, return_rate=0.5, age_days=3)
    data = _fake_data(order=_order(), history=history, policy_eval=_policy_eval())
    tools, state = build_tools(_request(), FakeProvider(0.9), data=data)
    validate_order, check_policy, fraud_check, *_ = tools

    validate_order()
    check_policy()
    fraud_check()

    expected = assess_fraud(history, _request(), item_value=40.0).score
    assert state["fraud_score"] == pytest.approx(expected)


@pytest.mark.parametrize(
    "confidence,fraud,expected",
    [
        (0.95, 0.10, Outcome.AUTO_APPROVE),
        (0.72, 0.10, Outcome.HUMAN_REVIEW),
        (0.30, 0.10, Outcome.DENY),
        (0.95, 0.80, Outcome.HUMAN_REVIEW),  # fraud override beats high confidence
    ],
)
def test_route_tool_is_the_only_decider(confidence, fraud, expected):
    """route() must delegate to core.routing.route verbatim — no re-encoded thresholds."""
    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval())
    tools, state = build_tools(_request(), FakeProvider(confidence), data=data)
    route = tools[4]

    outcome_value = route(confidence, fraud)
    assert outcome_value == expected.value
    assert state["outcome"] == expected


# ---------------------------------------------------------------------------
# 2. Integration tests: the offline scripted run (agent.run_return_agent with
#    model=None) reaches every terminal path and the audit invariant holds.
# ---------------------------------------------------------------------------
def test_run_return_agent_auto_approve_path():
    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval())
    determination = run_return_agent(_request(), FakeProvider(0.95), model=None, data=data)

    assert determination.outcome == Outcome.AUTO_APPROVE
    assert determination.refund_amount == pytest.approx(40.0)
    assert determination.currency == "USD"


def test_run_return_agent_deny_on_invalid_order():
    data = _fake_data(order=None, history=_history(), policy_eval=_policy_eval())
    determination = run_return_agent(_request(), FakeProvider(0.95), model=None, data=data)

    assert determination.outcome == Outcome.DENY
    assert determination.refund_amount is None


def test_run_return_agent_deny_on_hard_block():
    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval(hard_block=True))
    determination = run_return_agent(_request(), FakeProvider(0.95), model=None, data=data)

    assert determination.outcome == Outcome.DENY


def test_run_return_agent_human_review_on_fraud_override():
    # High confidence (0.95) but fraud-flagged history should still land on a human.
    data = _fake_data(order=_order(), history=_history(prior_flags=3, return_rate=0.8, age_days=2), policy_eval=_policy_eval())
    determination = run_return_agent(_request(), FakeProvider(0.95), model=None, data=data)

    assert determination.outcome == Outcome.HUMAN_REVIEW
    assert determination.fraud_score > 0.70


@pytest.mark.parametrize(
    "confidence,history_kwargs",
    [
        (0.95, {}),                                              # auto_approve
        (0.72, {}),                                               # human_review (mid-band)
        (0.10, {}),                                               # deny (low confidence)
        (0.95, {"prior_flags": 3, "return_rate": 0.8, "age_days": 2}),  # human_review (fraud override)
    ],
)
def test_audit_invariant_holds_on_a_sample(confidence, history_kwargs):
    """The audit-validation gate: outcome == core.routing.route(confidence, fraud_score), for every path."""
    data = _fake_data(order=_order(), history=_history(**history_kwargs), policy_eval=_policy_eval())
    determination = run_return_agent(_request(), FakeProvider(confidence), model=None, data=data)

    assert audit_invariant_holds(determination)
    assert determination.outcome == core_route(determination.confidence, determination.fraud_score)


# ---------------------------------------------------------------------------
# 3. REGRESSION: the short-circuit paths must still go through route().
# ---------------------------------------------------------------------------
# These reproduce what a REAL model does when it follows SYSTEM_PROMPT exactly,
# which the offline scripted path previously diverged from. The original code
# told the model "hard_block -> you are done, do not call route", while
# _determination_from_state requires an outcome — so 30% of the synthetic set
# (every hard-blocked request) raised RuntimeError on the real-LLM path, and
# the offline run could not catch it because it called core.routing.route
# directly instead of the route() tool. Both halves are fixed; these lock it.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("prompt_step", ["hard_block", "invalid_order"])
def test_short_circuit_paths_still_reach_an_outcome_via_route(prompt_step):
    """Following SYSTEM_PROMPT's short-circuits must yield DENY, not RuntimeError."""
    if prompt_step == "hard_block":
        data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval(hard_block=True))
    else:
        data = _fake_data(order=None, history=_history(), policy_eval=_policy_eval())

    # A confidence that WOULD auto-approve, to prove the short-circuit wins.
    determination = run_return_agent(_request(), FakeProvider(0.99), model=None, data=data)

    assert determination.outcome == Outcome.DENY
    assert determination.confidence == 0.0   # no confidence was ever computed
    assert determination.fraud_score == 0.0  # fraud_check was correctly skipped
    assert audit_invariant_holds(determination)


def test_scripted_path_uses_the_route_tool_on_short_circuits():
    """The offline path must set outcome THROUGH the route() tool, keeping it the only decider.

    Guards the specific divergence that masked the original bug: if
    _run_scripted ever again calls core.routing.route directly, the tool's own
    `state["outcome"]` write is what disappears — so we assert the tool ran by
    checking the state the TOOL (not the helper) is responsible for setting.
    """
    from strands_app.agent import _run_scripted

    data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval(hard_block=True))
    tools, state = build_tools(_request(), FakeProvider(0.99), data=data)

    assert state["outcome"] is None
    _run_scripted(state, tools)
    assert state["outcome"] == Outcome.DENY  # written by the route() tool itself


@pytest.mark.parametrize(
    "scenario,confidence,history_kwargs",
    [
        # A disobedient model that ignores the short-circuit and scores anyway:
        ("hard_block", 0.99, {}),                                          # -> would auto_approve
        ("hard_block", 0.0, {"prior_flags": 3, "return_rate": 0.8, "age_days": 2}),  # -> human_review
        ("invalid_order", 0.0, {"prior_flags": 3, "return_rate": 0.8, "age_days": 2}),
    ],
)
def test_pre_confidence_deny_conditions_cannot_be_routed_around(scenario, confidence, history_kwargs):
    """A hard block / invalid order must never yield anything but DENY, even if route() says otherwise.

    Simulates an agent that DISOBEYS SYSTEM_PROMPT's short-circuit and runs the
    full signal-gathering sequence anyway. route() would then legitimately
    return auto_approve (high confidence) or human_review (fraud override) —
    and the audit invariant alone would NOT flag it, since outcome really does
    equal route(inputs). The pre-confidence gate in _determination_from_state
    is what catches it.
    """
    from strands_app.agent import _determination_from_state

    if scenario == "hard_block":
        data = _fake_data(order=_order(), history=_history(**history_kwargs), policy_eval=_policy_eval(hard_block=True))
    else:
        data = _fake_data(order=None, history=_history(**history_kwargs), policy_eval=_policy_eval())

    tools, state = build_tools(_request(), FakeProvider(confidence), data=data)
    validate_order, check_policy, fraud_check, score_confidence, route, _ = tools

    validate_order()
    check_policy()
    fraud_check()
    score_confidence()
    route(state["confidence"], state["fraud_score"])

    with pytest.raises(RuntimeError, match="must always terminate in DENY"):
        _determination_from_state(state, _request())


def test_run_return_agent_raises_if_route_never_called():
    """A tool set that never calls route() must fail loudly, not silently pick an outcome."""
    tools, state = build_tools(_request(), FakeProvider(0.9), data=_fake_data(
        order=_order(), history=_history(), policy_eval=_policy_eval()
    ))
    from strands_app.agent import _determination_from_state

    with pytest.raises(RuntimeError, match="never called route"):
        _determination_from_state(state, _request())


# ---------------------------------------------------------------------------
# 3. The audit record is actually EMITTED (DECISIONS #35).
#
# This section exists because its absence went unnoticed until a live AWS
# invocation. LangGraph audits in its terminal `notify` node; Strands has no
# terminal node and nothing replaced it, so the Strands path produced refund
# decisions with no audit trail at all. The deployed Lambda installed a DynamoDB
# sink and the table stayed empty through a fully successful determination — a
# sink with nothing feeding it cannot report that it is idle.
#
# Every framework in this project needs an equivalent test. A determination that
# is not recorded cannot be defended to a reviewer or a regulator later.
# ---------------------------------------------------------------------------
class TestAuditIsEmitted:
    def test_a_determination_writes_exactly_one_audit_event(self):
        from core.audit import set_audit_sink

        events: list[dict] = []
        set_audit_sink(events.append)
        try:
            data = _fake_data(order=_order(), history=_history(), policy_eval=_policy_eval())
            determination = run_return_agent(
                _request(), FakeProvider(0.95), model=None, data=data
            )
            assert len(events) == 1, "expected exactly one audit event per determination"
            event = events[0]
            assert event["request_id"] == _request().request_id
            assert event["outcome"] == determination.outcome.value
            assert event["run_id"], "audit rows are keyed by run_id — it must be set"
        finally:
            set_audit_sink(None)

    def test_denied_determinations_are_audited_too(self):
        """A denial is the decision most likely to be challenged later."""
        from core.audit import set_audit_sink

        events: list[dict] = []
        set_audit_sink(events.append)
        try:
            data = _fake_data(
                order=_order(), history=_history(), policy_eval=_policy_eval(hard_block=True)
            )
            run_return_agent(_request(), FakeProvider(0.95), model=None, data=data)
            assert len(events) == 1
            assert events[0]["outcome"] == "deny"
        finally:
            set_audit_sink(None)
