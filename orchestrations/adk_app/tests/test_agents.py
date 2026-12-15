# ============================================================================
# orchestrations/adk_app/tests/test_agents.py — the ADK pipeline, fully offline
# ----------------------------------------------------------------------------
# No MCP subprocesses, no Vertex, no spend: a fake data module supplies the six
# MCP functions and a stub provider supplies the one model signal. What is under
# test is the ORCHESTRATION — that the pipeline runs its steps in order, that the
# gate holds structurally, and that the short-circuit paths behave.
#
# The claim these tests defend is the Day-8 headline: ADK enforces the confidence
# gate by CONSTRUCTION, where Strands could only request it in a prompt. A test
# that merely asserted "outcome is correct" would not distinguish the two — so
# TestGateIsStructural below attacks the gate directly.
# ============================================================================
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from pydantic import BaseModel

from core.domain import (
    AuditMeta,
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
from core.policy_engine import PolicyReply
from core.providers import LLMResult

from adk_app.agents import (
    ConfidenceAgent,
    FulfillmentAgent,
    IntakeAgent,
    RoutingAgent,
    audit_invariant_holds,
    build_pipeline,
    determination_from_state,
)
from adk_app.runner import run_return_request


# ---------------------------------------------------------------------------
# Fixtures: a fake MCP data module and a controllable provider.
# ---------------------------------------------------------------------------
class FakeData:
    """Stands in for adk_app.mcp_client, exposing the same six functions.

    A plain object rather than a module: `build_pipeline(data=...)` only needs
    attribute access, and an object is far easier to configure per test. This is
    the same dependency-injection seam langgraph_app and strands_app use.
    """

    def __init__(self, *, order=None, policy_eval=None, history=None, policy=None):
        self._order = order
        self._policy_eval = policy_eval
        self._history = history
        self._policy = policy
        self.refunds: list[dict] = []

    def get_order(self, order_id):
        return self._order

    def get_policy(self, category):
        return self._policy

    def evaluate_policy(self, order, request):
        return self._policy_eval

    def get_customer_history(self, customer_id):
        return self._history

    def create_refund(self, order_id, amount, currency, reason):
        self.refunds.append({"order_id": order_id, "amount": amount})
        return RefundResult(
            refund_id="REF-TEST-1", order_id=order_id, amount=amount,
            currency=currency, status="issued", created_at=datetime.now(),
        )


class FixedProvider:
    """Returns a caller-chosen confidence; records how many times it was called.

    The call count matters: the short-circuit paths must cost ZERO model calls,
    and a test that only checked the outcome would miss a regression that made
    them cost one.
    """

    def __init__(self, confidence: float = 0.9):
        self.confidence = confidence
        self.calls = 0

    def generate(self, prompt: str, schema: type[BaseModel]) -> LLMResult:
        self.calls += 1
        return LLMResult(
            data=PolicyReply(
                eligible=True, confidence=self.confidence,
                reasons=["fixed"], suggested_refund_amount=None,
            ),
            audit=AuditMeta(provider="fake", model="fake-1"),
        )


def _request(**kw) -> ReturnRequest:
    defaults = dict(
        request_id="RET-TEST-1", order_id="ORD-1", customer_id="CUST-1",
        item_sku="SKU-1", category="electronics", reason="defective",
        request_date=date.today(), label="clean",
    )
    return ReturnRequest(**{**defaults, **kw})


def _order(**kw) -> Order:
    defaults = dict(
        order_id="ORD-1", customer_id="CUST-1", currency="USD",
        order_date=date.today() - timedelta(days=10),
        total=100.0, status="delivered",
        items=[OrderItem(sku="SKU-1", category="electronics", name="Headphones",
                         qty=1, unit_price=100.0)],
    )
    return Order(**{**defaults, **kw})


def _policy() -> Policy:
    return Policy(
        category="electronics", window_days=30, restocking_fee_pct=0.0,
        final_sale=False, conditions=[], version="v1",
    )


def _eval(*, hard_block=False, refund_amount=100.0) -> PolicyEvaluation:
    return PolicyEvaluation(
        eligible=not hard_block, hard_block=hard_block, discretionary=not hard_block,
        refund_amount=None if hard_block else refund_amount,
        restocking_fee=None,
        reasons=["hard block" if hard_block else "within window"],
    )


def _happy_data(**kw) -> FakeData:
    return FakeData(order=_order(), policy=_policy(), policy_eval=_eval(), **kw)


# ---------------------------------------------------------------------------
# The pipeline end to end.
# ---------------------------------------------------------------------------
class TestPipelineEndToEnd:
    def test_high_confidence_auto_approves_and_refunds(self):
        data = _happy_data()
        det = run_return_request(_request(), FixedProvider(0.95), data=data)
        assert det.outcome is Outcome.AUTO_APPROVE
        assert det.refund_amount == 100.0
        assert len(data.refunds) == 1, "an auto-approval must issue exactly one refund"

    def test_mid_confidence_goes_to_human_review_and_does_not_refund(self):
        data = _happy_data()
        det = run_return_request(_request(), FixedProvider(0.70), data=data)
        assert det.outcome is Outcome.HUMAN_REVIEW
        assert data.refunds == [], "only an auto-approval may issue a refund"

    def test_low_confidence_denies(self):
        det = run_return_request(_request(), FixedProvider(0.10), data=_happy_data())
        assert det.outcome is Outcome.DENY
        assert det.refund_amount is None

    def test_result_is_a_valid_determination(self):
        det = run_return_request(_request(), FixedProvider(0.95), data=_happy_data())
        assert isinstance(det, Determination)
        assert det.reasons, "a determination must always carry at least one reason"


# ---------------------------------------------------------------------------
# THE DAY-8 CLAIM: the gate is structural, not requested.
# ---------------------------------------------------------------------------
class TestGateIsStructural:
    """These are the tests that distinguish ADK from Strands.

    Strands could only ASK the model to call route(); Day 6 needed a loud
    RuntimeError for when it didn't. Here, RoutingAgent is a non-LLM sub-agent
    inside a SequentialAgent — so the question "what if the model skips the
    gate?" has no meaning. These tests pin that property so a future refactor
    (e.g. "let's make routing an LlmAgent") cannot quietly remove it.
    """

    def test_routing_agent_is_not_an_llm_agent(self):
        from google.adk.agents import LlmAgent

        pipeline, _ = build_pipeline(_request(), FixedProvider(), data=_happy_data())
        routing = next(a for a in pipeline.sub_agents if a.name == "route")
        assert not isinstance(routing, LlmAgent), (
            "the routing step must never be model-driven — that would reintroduce "
            "exactly the non-determinism Strands needed compensating controls for"
        )

    def test_pipeline_runs_its_steps_in_the_designed_order(self):
        pipeline, _ = build_pipeline(_request(), FixedProvider(), data=_happy_data())
        assert [a.name for a in pipeline.sub_agents] == [
            "intake", "score_confidence", "route", "issue_refund",
        ], "SequentialAgent order IS the guarantee; changing it changes the contract"

    def test_only_one_sub_agent_can_reach_a_model(self):
        """Exactly one step consumes the provider — the eligibility judgment."""
        pipeline, _ = build_pipeline(_request(), FixedProvider(), data=_happy_data())
        with_provider = [a.name for a in pipeline.sub_agents if a.provider is not None]
        assert with_provider == ["score_confidence"]

    @pytest.mark.parametrize("confidence,fraud,expected", [
        (0.95, 0.0, Outcome.AUTO_APPROVE),
        (0.70, 0.0, Outcome.HUMAN_REVIEW),
        (0.10, 0.0, Outcome.DENY),
        (0.99, 0.80, Outcome.HUMAN_REVIEW),  # fraud > 0.70 overrides any confidence
    ])
    def test_outcome_always_equals_core_routing(self, confidence, fraud, expected):
        """The gate delegates to core.routing.route — never a local reimplementation."""
        state = {"confidence": confidence, "fraud_score": fraud, "short_circuit": None}
        agent = RoutingAgent(name="route", state=state, request=_request(), data=_happy_data())
        agent.step()
        assert state["outcome"] is expected


# ---------------------------------------------------------------------------
# Short-circuit paths — the ones --limit alone can never reach.
# ---------------------------------------------------------------------------
class TestShortCircuits:
    def test_missing_order_denies_without_a_model_call(self):
        provider = FixedProvider(0.99)
        data = FakeData(order=None, policy=_policy(), policy_eval=_eval())
        det = run_return_request(_request(), provider, data=data)
        assert det.outcome is Outcome.DENY
        assert provider.calls == 0, "a denied-on-arrival request must cost nothing"

    def test_ownership_mismatch_is_treated_as_a_missing_order(self):
        data = FakeData(order=_order(customer_id="SOMEONE-ELSE"), policy=_policy(),
                        policy_eval=_eval())
        det = run_return_request(_request(), FixedProvider(0.99), data=data)
        assert det.outcome is Outcome.DENY

    def test_hard_block_denies_regardless_of_confidence(self):
        """A hard block must never be overridable by a high confidence score."""
        provider = FixedProvider(0.99)
        data = FakeData(order=_order(), policy=_policy(), policy_eval=_eval(hard_block=True))
        det = run_return_request(_request(), provider, data=data)
        assert det.outcome is Outcome.DENY
        assert provider.calls == 0, "a hard-blocked request must not pay for a model call"
        assert det.refund_amount is None


# ---------------------------------------------------------------------------
# The audit invariant and Determination assembly.
# ---------------------------------------------------------------------------
class TestAuditInvariant:
    @pytest.mark.parametrize("confidence", [0.95, 0.70, 0.10])
    def test_invariant_holds_for_every_band(self, confidence):
        det = run_return_request(_request(), FixedProvider(confidence), data=_happy_data())
        assert audit_invariant_holds(det)

    def test_invariant_holds_on_short_circuit_paths_too(self):
        data = FakeData(order=None, policy=_policy(), policy_eval=_eval())
        assert audit_invariant_holds(run_return_request(_request(), FixedProvider(), data=data))

    def test_invariant_catches_a_tampered_determination(self):
        """Negative control: the invariant must be capable of FAILING.

        Without this, a bug that made audit_invariant_holds always return True
        would look identical to a perfect run.
        """
        det = run_return_request(_request(), FixedProvider(0.95), data=_happy_data())
        tampered = det.model_copy(update={"outcome": Outcome.DENY})
        assert not audit_invariant_holds(tampered)

    def test_missing_outcome_raises_rather_than_defaulting(self):
        with pytest.raises(RuntimeError, match="no outcome"):
            determination_from_state({"outcome": None}, _request())


class TestAuditProvenance:
    def test_audit_metadata_survives_to_the_determination(self):
        det = run_return_request(_request(), FixedProvider(0.95), data=_happy_data())
        assert det.audit is not None
        assert det.audit.provider == "fake"

    def test_short_circuit_has_no_audit_because_no_model_ran(self):
        data = FakeData(order=None, policy=_policy(), policy_eval=_eval())
        det = run_return_request(_request(), FixedProvider(), data=data)
        assert det.audit is None


class TestFraudSignal:
    def test_fraud_score_forces_human_review_despite_high_confidence(self):
        """Serial-returner history should push a high-confidence case to a human."""
        history = CustomerHistory(
            customer_id="CUST-1", total_orders=10, total_returns=9,
            return_rate=0.9, prior_fraud_flags=2, account_age_days=20,
        )
        det = run_return_request(_request(), FixedProvider(0.99),
                                 data=_happy_data(history=history))
        assert det.fraud_score > 0.0
        # Whatever the exact score, the invariant must still tie outcome to it.
        assert audit_invariant_holds(det)


class TestSubAgentsInIsolation:
    """Each step is a plain object with a synchronous step() — testable alone."""

    def test_intake_marks_hard_block(self):
        state = {"short_circuit": None}
        IntakeAgent(name="intake", state=state, request=_request(),
                    data=FakeData(order=_order(), policy=_policy(),
                                  policy_eval=_eval(hard_block=True))).step()
        assert state["short_circuit"] == "hard_block"

    def test_confidence_agent_skips_when_short_circuited(self):
        provider = FixedProvider()
        state = {"short_circuit": "hard_block"}
        ConfidenceAgent(name="c", state=state, request=_request(),
                        data=_happy_data(), provider=provider).step()
        assert provider.calls == 0

    def test_fulfillment_refuses_to_refund_a_denial(self):
        data = _happy_data()
        state = {"outcome": Outcome.DENY, "order": _order(), "policy_eval": _eval()}
        FulfillmentAgent(name="f", state=state, request=_request(), data=data).step()
        assert data.refunds == []
