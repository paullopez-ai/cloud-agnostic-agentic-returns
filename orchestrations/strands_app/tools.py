# ============================================================================
# orchestrations/strands_app/tools.py — the deterministic @tool wrappers
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   Each function below is a Strands "tool" — a plain Python function decorated
#   with `@tool` (from the `strands` package). Strands inspects the function's
#   type hints + docstring to build a JSON-schema tool spec, hands that spec to
#   the model, and when the model wants to call it, Strands validates the
#   model's arguments against the hints and invokes the function for real.
#     docs: https://strandsagents.com/  (Agent Loop / Tools concepts)
#
#   None of these functions contain business logic. Each is a THIN wrapper that
#   either (a) calls the shared MCP servers via mcp_client.py, or (b) calls a
#   pure function in core/ (fraud_scoring, routing, policy_engine). This mirrors
#   langgraph_app/nodes.py's rule almost exactly, translated from "graph node"
#   to "agent tool" — CLAUDE.md: tool logic is never duplicated inside an
#   orchestration, it always goes through MCP / core.
#
# WHY CLOSURE STATE INSTEAD OF ROUND-TRIPPING FULL OBJECTS THROUGH THE MODEL
#   A Strands agent's tool-calling loop works by the MODEL choosing what to
#   call and with what arguments, then reading back the tool's return value as
#   the next piece of context. If validate_order returned the full Order JSON
#   and check_policy needed to receive it back as an argument, we would be
#   asking the model to faithfully transcribe a large object across turns —
#   error-prone and wasteful of tokens. Instead, `build_tools()` below creates
#   one FRESH closure per return request: a small `state` dict that every tool
#   function reads from and writes to directly (via Python closure, not via the
#   model). Tools return only small, LLM-relevant summaries (booleans, floats,
#   reason strings) — enough for the model to decide what to do next — while
#   the actual typed data (Order, PolicyEvaluation, CustomerHistory) stays out
#   of the model's context entirely. `main.py` reads the finished `state` dict
#   directly to assemble the Determination once the agent stops.
#
# THE COMPENSATION: route() IS THE ONLY DECIDER
#   `route()` is the one tool that is NOT advisory. It wraps core.routing.route
#   verbatim (the LOCKED thresholds — CLAUDE.md) and its return value becomes
#   the state's `outcome`. The system prompt (agent.py) instructs the model it
#   MUST call this tool to obtain the outcome and must never invent one. But a
#   model can still mis-transcribe which confidence/fraud_score numbers it
#   passes in — that's exactly why main.py additionally re-derives
#   `core.routing.route(state["confidence"], state["fraud_score"])` from the
#   tools' OWN recorded truth after the run and asserts it matches `outcome`
#   (the post-hoc audit-validation invariant). route() alone is the
#   agent-loop safeguard; the invariant is the audit safeguard behind it.
# ============================================================================
from __future__ import annotations

from types import ModuleType

from strands import tool

from core.domain import Order, Outcome, PolicyEvaluation, ReturnRequest
from core.fraud_scoring import assess_fraud
from core.policy_engine import PolicyReply, build_policy_prompt
from core.providers import LLMProvider
from core.routing import route as core_route


def _returned_item_value(order: Order | None, request: ReturnRequest) -> float | None:
    """Unit price of the returned SKU on the order, for the fraud high-value signal.

    Pure lookup, no scoring — mirrors langgraph_app/nodes.py's identical helper.
    """
    if order is None:
        return None
    item = next((i for i in order.items if i.sku == request.item_sku), None)
    return item.unit_price if item is not None else None


def build_tools(
    request: ReturnRequest,
    provider: LLMProvider,
    *,
    data: ModuleType,
) -> tuple[list, dict]:
    """Build a fresh set of @tool-decorated functions bound to ONE return request.

    Called once per request (see agent.py / main.py) so each request's tools
    have their own private `state` dict — no cross-request leakage, and no
    globals to reset between runs. Returns `(tools, state)`: `tools` is the list
    to hand to `strands.Agent(tools=...)`; `state` is the SAME dict the tools
    mutate, which the caller reads after the agent stops to build the final
    Determination (see agent.py `_determination_from_state`).

    Args:
        request: the ReturnRequest this tool set decides.
        provider: an LLMProvider (core.providers) used ONLY by score_confidence —
            the one LLM-judged signal, called via core/ like every other
            orchestration (keeps the provider abstraction consistent
            rather than letting Strands' own model layer double as the judge;
            see DECISIONS.md "confidence signal source").
        data: the MCP data-access module (defaults to `mcp_client` at the call
            site; tests inject a fake module exposing the same six functions).

    Returns:
        (tools, state) as described above.
    """
    # `state` is captured by every closure below via Python's normal closure
    # rules (no `nonlocal` needed for dict MUTATION, only for rebinding a name).
    # Gotcha worth knowing: this is the SAME "closures over a loop variable"
    # trap category as `for i in range(3): fns.append(lambda: i)` — but here
    # it's safe because build_tools() is called fresh per request (a new
    # `request`/`state` pair each time), not inside a shared loop that reuses
    # one set of tool closures across iterations.
    state: dict = {
        "order": None,
        "policy": None,
        "policy_eval": None,
        "history": None,
        "fraud_score": 0.0,
        "fraud_reasons": [],
        "confidence": 0.0,
        "llm_reasons": [],
        "audit": None,
        "outcome": None,
        "refund": None,
    }

    @tool
    def validate_order() -> dict:
        """Fetch the order for this return request and confirm it belongs to the requesting customer.

        Call this FIRST. Returns whether the order is valid; an invalid order
        means the request cannot proceed (deny it without calling other tools).
        """
        order = data.get_order(request.order_id)
        if order is not None and order.customer_id != request.customer_id:
            # Ownership mismatch is as disqualifying as a missing order.
            order = None
        state["order"] = order
        return {"valid": order is not None, "order_id": request.order_id}

    @tool
    def check_policy() -> dict:
        """Fetch the category return policy and evaluate hard-block/eligibility for this order.

        Call this AFTER validate_order succeeds. If `hard_block` is true, deny
        the request immediately without calling fraud_check or score_confidence
        — a hard block (e.g. final-sale, window closed) is non-negotiable and
        must never be overridden by confidence.
        """
        order = state.get("order")
        if order is None:
            return {"hard_block": True, "eligible": False, "reasons": ["no valid order"]}
        policy = data.get_policy(request.category)
        policy_eval: PolicyEvaluation = data.evaluate_policy(order, request)
        state["policy"] = policy
        state["policy_eval"] = policy_eval
        return {
            "hard_block": policy_eval.hard_block,
            "discretionary": policy_eval.discretionary,
            "eligible": policy_eval.eligible,
            "reasons": policy_eval.reasons,
        }

    @tool
    def fraud_check() -> dict:
        """Compute the deterministic fraud_score for this customer/request (core.fraud_scoring).

        Call this after check_policy (unless hard-blocked). This is pure
        arithmetic over customer history, not a model judgement — the score and
        its reasons are fully reproducible for the same inputs.
        """
        history = data.get_customer_history(request.customer_id)
        state["history"] = history
        if history is None:
            state["fraud_score"] = 0.0
            state["fraud_reasons"] = []
            return {"fraud_score": 0.0, "reasons": []}
        item_value = _returned_item_value(state.get("order"), request)
        assessment = assess_fraud(history, request, item_value=item_value)
        state["fraud_score"] = assessment.score
        state["fraud_reasons"] = assessment.reasons
        return {"fraud_score": assessment.score, "reasons": assessment.reasons}

    @tool
    def score_confidence() -> dict:
        """Ask the eligibility model for a confidence in [0,1] that this return is policy-eligible.

        Call this after check_policy (only needed when the case is
        discretionary — a hard block already decided eligibility). Uses the
        SAME structured prompt/schema (core.policy_engine) and provider
        abstraction (core.providers) every other orchestration uses, so the
        confidence signal is produced identically regardless of framework.
        """
        order = state.get("order")
        policy = state.get("policy")
        if order is None or policy is None:
            return {"confidence": 0.0, "reasons": ["missing order or policy context"]}
        prompt = build_policy_prompt(order, request, policy)
        result = provider.generate(prompt, PolicyReply)
        reply: PolicyReply = result.data
        state["confidence"] = reply.confidence
        state["llm_reasons"] = reply.reasons
        state["audit"] = result.audit
        return {"confidence": reply.confidence, "reasons": reply.reasons}

    @tool
    def route(confidence: float, fraud_score: float) -> str:
        """Compute the FINAL routing outcome from a confidence and a fraud_score.

        This is the ONLY way to obtain the outcome — you must call this tool
        rather than deciding auto_approve/human_review/deny yourself. It wraps
        the locked routing thresholds (fraud > 0.70 forces human_review
        regardless of confidence; confidence >= 0.85 auto-approves; 0.60-0.84
        goes to human_review; below 0.60 is denied). Pass the EXACT
        confidence/fraud_score values you obtained from fraud_check and
        score_confidence — do not estimate or round them.

        Returns one of: "auto_approve", "human_review", "deny".
        """
        outcome: Outcome = core_route(confidence, fraud_score)
        state["outcome"] = outcome
        return outcome.value

    @tool
    def issue_refund() -> dict:
        """Issue the refund for an AUTO-APPROVED request (the single write operation).

        Only call this after route() returned "auto_approve". Uses the
        policy-computed refund amount (never a model-suggested number) via the
        order-store's create_refund tool — the single state-changing operation
        and security boundary in the whole pipeline.
        """
        order = state.get("order")
        policy_eval = state.get("policy_eval")
        if order is None or policy_eval is None or policy_eval.refund_amount is None:
            return {"issued": False, "reason": "no computed refund amount available"}
        refund = data.create_refund(
            order_id=order.order_id,
            amount=policy_eval.refund_amount,
            currency=order.currency,
            reason=request.reason,
        )
        state["refund"] = refund
        return {
            "issued": True,
            "refund_id": refund.refund_id,
            "amount": refund.amount,
            "currency": refund.currency,
        }

    return (
        [validate_order, check_policy, fraud_check, score_confidence, route, issue_refund],
        state,
    )
