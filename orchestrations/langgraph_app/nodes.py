# ============================================================================
# orchestrations/langgraph_app/nodes.py — the graph's nodes (deliberately THIN)
# ----------------------------------------------------------------------------
# This is the heart of the "five frameworks, one brain" thesis. Each node maps
# 1:1 to a state in design/DESIGN.md §1, and each node does as little as possible:
# it fetches data (via the injected data module — the MCP client) or DELEGATES a
# computation to core/, then returns a small state delta. There is intentionally
# NO fraud math, NO routing thresholds, and NO policy rules re-implemented here —
# all of that lives in core/ and behind the two MCP servers. If logic leaked into
# these nodes, the cross-framework comparison would be contaminated.
#
# DAY-4 NOTE: swapping the Day-3 local data bridge for the MCP client changed
# exactly ONE line in graph.py (the default `data=` module). This file's node
# LOGIC was untouched — only these comments were refreshed to name the MCP client
# instead of the deleted bridge — which is the whole payoff of the injection seam.
#
# NODE CONTRACT (a LangGraph rule worth stating): a node returns a PARTIAL dict
# of only the keys it sets. It must NOT return the whole state or mutate `state`
# in place — LangGraph merges the returned delta into the state via each key's
# channel. Returning the full dict "works" but fights the reducer model and makes
# accidental clobbering easy; returning a small delta is the idiom.
#   docs: https://langchain-ai.github.io/langgraph/concepts/low_level/#nodes
#
# DEPENDENCY INJECTION: nodes that need external collaborators (the data module,
# the LLM provider) take them as keyword args. graph.py binds those with
# functools.partial so LangGraph can still call each node as node(state). This
# keeps nodes unit-testable in isolation (pass a fake data module / provider) and
# is exactly why the Day-4 bridge->MCP swap was a one-line change in graph.py.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

from types import ModuleType

import structlog

# --- core/ = the brain. Nodes call these; they never re-implement them. -------
from core.domain import Determination, Outcome, ReturnRequest
from core.fraud_scoring import assess_fraud
from core.policy_engine import PolicyReply, build_policy_prompt
from core.routing import route
from core.audit import audit_determination

# The provider Protocol is a structural type: any object with a matching
# generate(prompt, schema) satisfies it — the real providers OR a test double.
from core.providers import LLMProvider

from langgraph_app.state import ReturnState

_log = structlog.get_logger().bind(component="langgraph")


# ---------------------------------------------------------------------------
# Small local helpers (graph glue, NOT business logic).
# ---------------------------------------------------------------------------
def _returned_item_value(state: ReturnState) -> float | None:
    """Unit price of the specific returned SKU, for the fraud high-value signal.

    Pure lookup over the already-fetched order — no scoring here; the score is
    core.fraud_scoring's job. Returns None when the SKU isn't on the order, which
    core treats as "unknown value" (contributes nothing to the fraud score).
    """
    order = state.get("order")
    if order is None:
        return None
    request: ReturnRequest = state["request"]
    item = next((i for i in order.items if i.sku == request.item_sku), None)
    return item.unit_price if item is not None else None


def _build_determination(state: ReturnState, outcome: Outcome) -> Determination:
    """Assemble the normalized Determination from whatever the state has so far.

    This is orchestration GLUE, not decision logic: it packs already-computed
    signals (confidence, fraud_score) and already-produced reasons into the shared
    core type. The OUTCOME is decided elsewhere (core.routing.route, or a hard
    block / human reject) and passed in — this function never picks it.
    """
    policy_eval = state.get("policy_eval")
    # Merge every explanation we gathered so the audit trail is human-defensible.
    reasons = [
        *(policy_eval.reasons if policy_eval is not None else []),
        *state.get("llm_reasons", []),
        *state.get("fraud_reasons", []),
    ]
    # A refund figure only makes sense when the policy path produced one.
    refund_amount = policy_eval.refund_amount if policy_eval is not None else None
    order = state.get("order")
    currency = order.currency if (order is not None and refund_amount is not None) else None
    return Determination(
        outcome=outcome,
        # These default to 0.0 on the pre-confidence deny paths (invalid order,
        # hard block), which is honest: no confidence was ever computed.
        confidence=state.get("confidence", 0.0),
        fraud_score=state.get("fraud_score", 0.0),
        reasons=reasons or ["no additional detail"],
        refund_amount=refund_amount if outcome != Outcome.DENY else None,
        currency=currency if outcome != Outcome.DENY else None,
        audit=state.get("audit"),
    )


# ---------------------------------------------------------------------------
# The nodes, in pipeline order (each maps to a DESIGN §1 state).
# ---------------------------------------------------------------------------
def intake(state: ReturnState) -> dict:
    """Intake: the ReturnRequest is already parsed upstream; log and pass through.

    Kept as an explicit node so the graph maps 1:1 to the DESIGN state machine
    (and so future intake-time normalization has an obvious home).
    """
    _log.info("intake", request_id=state["request"].request_id)
    return {}


def validate_order(state: ReturnState, *, data: ModuleType) -> dict:
    """ValidateOrder: fetch the order and confirm it belongs to the customer.

    Sets `order` to None when the order is missing OR owned by a different
    customer — both are Deny conditions, resolved by the conditional edge that
    follows (see graph.order_valid_edge). We fail safe: no order => no refund.
    """
    request = state["request"]
    order = data.get_order(request.order_id)
    if order is not None and order.customer_id != request.customer_id:
        # Ownership mismatch is as disqualifying as a missing order.
        order = None
    return {"order": order}


def check_policy(state: ReturnState, *, data: ModuleType) -> dict:
    """CheckPolicy: retrieve the policy and evaluate hard blocks / eligibility.

    Delegates the actual rule evaluation to the policy-store's evaluate_policy
    tool (reached over MCP via the injected data module). A `hard_block` here
    short-circuits to Deny without ever consulting the model's confidence.
    """
    request = state["request"]
    order = state["order"]  # guaranteed present: we only reach here on a valid order
    policy = data.get_policy(request.category)
    policy_eval = data.evaluate_policy(order, request)
    return {"policy": policy, "policy_eval": policy_eval}


def fraud_check(state: ReturnState, *, data: ModuleType) -> dict:
    """FraudCheck: pure-Python fraud score from customer history (via core).

    Fetches the fraud inputs (customer history) via the order-store MCP tool, then
    hands them to core.fraud_scoring.assess_fraud. The math and thresholds are
    entirely core's; this node only supplies inputs and unpacks the result.
    """
    request = state["request"]
    history = data.get_customer_history(request.customer_id)
    if history is None:
        # No history => no behavioral signal. Score 0 rather than guessing; the
        # LLM/confidence path still applies. (A missing customer is unusual but
        # shouldn't crash a determination.)
        return {"history": None, "fraud_score": 0.0, "fraud_reasons": []}
    assessment = assess_fraud(history, request, item_value=_returned_item_value(state))
    return {
        "history": history,
        "fraud_score": assessment.score,
        "fraud_reasons": assessment.reasons,
    }


def score_confidence(state: ReturnState, *, provider: LLMProvider) -> dict:
    """ScoreConfidence: ask the eligibility model for a confidence in [0,1].

    Builds the deterministic prompt in core.policy_engine, then calls the injected
    provider (any object satisfying the LLMProvider protocol — real cloud SDK in
    production, a stub/fake in tests and offline runs). The provider returns a
    validated PolicyReply plus cost/latency provenance, which we thread on for the
    audit trail.
    """
    request = state["request"]
    order = state["order"]
    policy = state["policy"]
    prompt = build_policy_prompt(order, request, policy)
    result = provider.generate(prompt, PolicyReply)
    reply: PolicyReply = result.data  # validated PolicyReply
    return {
        "confidence": reply.confidence,
        "llm_reasons": reply.reasons,
        "audit": result.audit,
    }


def route_node(state: ReturnState) -> dict:
    """Route: apply the LOCKED thresholds (via core.routing.route) and build the Determination.

    The node does not encode any threshold — it calls core.routing.route with the
    two independent signals (confidence, fraud_score) and packs the returned
    Outcome into a Determination. The conditional edge (graph.route_edge) then
    sends the graph to the matching terminal node.
    """
    outcome = route(state["confidence"], state["fraud_score"])
    determination = _build_determination(state, outcome)
    _log.info(
        "route",
        request_id=state["request"].request_id,
        outcome=outcome.value,
        confidence=state["confidence"],
        fraud_score=state["fraud_score"],
    )
    return {"determination": determination}


def auto_approve(state: ReturnState) -> dict:
    """AutoApprove: confident + not fraudulent. No-op marker; edge -> issue_refund."""
    _log.info("auto_approve", request_id=state["request"].request_id)
    return {}


def human_review(state: ReturnState) -> dict:
    """HumanReview: the graph pauses BEFORE this node (interrupt_before in graph.py).

    By the time this node executes, a person has resumed the graph after setting
    `human_approved` in the state. We only record the human's note into the
    determination's reasons; the following conditional edge (graph.human_edge)
    turns approve -> issue_refund and reject -> deny.
    """
    approved = state.get("human_approved")
    note = (
        "human reviewer approved the refund"
        if approved
        else "human reviewer rejected the refund"
    )
    determination = state["determination"].model_copy(
        update={"reasons": [*state["determination"].reasons, note]}
    )
    _log.info(
        "human_review",
        request_id=state["request"].request_id,
        human_approved=bool(approved),
    )
    return {"determination": determination}


def deny(state: ReturnState) -> dict:
    """Deny (terminal): force the outcome to DENY, whatever route we arrived by.

    Reached from four places (invalid order, hard policy block, low confidence,
    human reject). It is idempotent: if a Determination already exists we copy it
    with outcome=DENY (and clear any refund figure); otherwise we build one from
    the pre-confidence state. Centralizing this keeps "what a denial looks like"
    in exactly one place.
    """
    existing = state.get("determination")
    if existing is not None:
        determination = existing.model_copy(
            update={"outcome": Outcome.DENY, "refund_amount": None, "currency": None}
        )
    else:
        determination = _build_determination(state, Outcome.DENY)
    _log.info("deny", request_id=state["request"].request_id)
    return {"determination": determination}


def issue_refund(state: ReturnState, *, data: ModuleType) -> dict:
    """IssueRefund: record the refund via the create_refund tool.

    Uses the policy-computed refund amount (never a model-suggested number) so the
    money figure is deterministic and defensible. This call goes through the
    order-store MCP server — the single state-changing tool and security boundary.
    """
    determination = state["determination"]
    order = state["order"]
    amount = determination.refund_amount or 0.0
    refund = data.create_refund(
        order_id=order.order_id,
        amount=amount,
        currency=order.currency,
        reason=state["request"].reason,
    )
    # Reflect the confirmed refund figure/currency onto the determination.
    determination = determination.model_copy(
        update={"refund_amount": refund.amount, "currency": refund.currency}
    )
    _log.info(
        "issue_refund",
        request_id=state["request"].request_id,
        refund_id=refund.refund_id,
        amount=refund.amount,
    )
    return {"refund": refund, "determination": determination}


def notify(state: ReturnState) -> dict:
    """Notify: emit the structured audit record for the final determination (via core).

    Terminal for every path. audit_determination lives in core so the SAME audit
    shape is produced regardless of framework — the record is what a reviewer or
    regulator reads back later.
    """
    event = audit_determination(
        determination=state["determination"],
        request=state["request"],
        order=state.get("order"),
        customer_history=state.get("history"),
    )
    return {"audit_event": event}
