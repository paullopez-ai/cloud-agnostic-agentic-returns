# ============================================================================
# orchestrations/adk_app/agents.py — the ADK SequentialAgent pipeline
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   The third orchestration of the SAME returns pipeline (design/DESIGN.md §1),
#   built on Google's Agent Development Kit. Where langgraph_app wires typed
#   edges and strands_app lets a model choose its own tool order, ADK composes
#   named sub-agents into a `SequentialAgent` that runs them in a FIXED order.
#     ADK docs: https://google.github.io/adk-docs/
#               https://google.github.io/adk-docs/agents/workflow-agents/sequential-agents/
#
# THE HEADLINE FINDING (the open design question, answered in code)
#   "Can ADK structurally enforce the confidence gate that Strands could not?"
#   YES — and the reason is worth understanding, because it is the whole
#   distinction between the three frameworks:
#
#     LangGraph  the gate holds because a graph EDGE goes route -> outcome node.
#                The runtime cannot skip a node.
#     Strands    the gate is a REQUEST. The system prompt tells the model it must
#                call route(); nothing stops it forgetting. Day 6 therefore added
#                two compensating controls (a mandatory route() tool + a post-hoc
#                audit invariant) and a loud failure when the model skipped it.
#     ADK        the gate holds because RoutingAgent is a sub-agent in a
#                SequentialAgent, and it is NOT an LlmAgent — it is a
#                deterministic BaseAgent whose _run_async_impl calls
#                core.routing.route directly. There is no model in that step to
#                forget, improvise, or mis-transcribe. SequentialAgent guarantees
#                it runs, and it guarantees it runs AFTER the steps that produce
#                its inputs.
#
#   So ADK lands where LangGraph does on guarantees, by a different mechanism:
#   LangGraph enforces order through graph topology, ADK through pipeline
#   composition. Neither needs Strands' compensation.
#
# WHY THE SUB-AGENTS ARE DETERMINISTIC BaseAgents, NOT LlmAgents
#   ADK's headline agent type is `LlmAgent`, and an LlmAgent per step would be
#   the flashier build. We deliberately did not do that, for two reasons:
#     1. CORRECTNESS. Every step except the eligibility judgment is arithmetic or
#        I/O — fetching an order, computing a fraud score, applying locked
#        thresholds. Handing those to a model would reintroduce exactly the
#        non-determinism Strands needed compensating for, in steps that have a
#        single correct answer.
#     2. COMPARABILITY. Day 6 locked the precedent (DECISIONS.md, "confidence
#        signal source") that the ONE model-judged signal comes from core/'s
#        provider abstraction, not the framework's own model layer. Keeping that
#        here means Day 10's five-framework table measures ORCHESTRATION
#        differences rather than provider differences.
#   Mixing deterministic BaseAgents with LlmAgents inside a SequentialAgent is a
#   documented ADK pattern, not a workaround.
#     custom agents: https://google.github.io/adk-docs/agents/custom-agents/
#
# WHY STATE LIVES IN A PLAIN DICT, NOT ADK SESSION STATE
#   ADK sub-agents share data through `ctx.session.state`, which is designed to
#   round-trip through a session service and therefore holds JSON-ish values. Our
#   pipeline passes rich pydantic objects (Order, PolicyEvaluation,
#   CustomerHistory) between steps. Rather than serialize and revalidate them at
#   every hop — and risk the silent type degradation Day 5 hit with LangGraph's
#   checkpointer (DECISIONS.md #26) — each run builds ONE fresh `state` dict that
#   the sub-agents close over, exactly as strands_app/tools.py does. Small,
#   LLM-irrelevant, and never crosses a serialization boundary.
# ============================================================================
from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents import BaseAgent, SequentialAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event

from core.domain import Determination, Order, Outcome, ReturnRequest
from core.fraud_scoring import assess_fraud
from core.policy_engine import PolicyReply, build_policy_prompt
from core.providers import LLMProvider
from core.routing import route as core_route

from adk_app import mcp_client


def _returned_item_value(order: Order | None, request: ReturnRequest) -> float | None:
    """Unit price of the returned SKU on the order, for the fraud high-value signal.

    Pure lookup, no scoring — mirrors the identical helper in langgraph_app/nodes.py
    and strands_app/tools.py. Duplicated rather than imported because each
    orchestration installs into its own venv (CLAUDE.md) and must not depend on a
    sibling app's package. It is a 4-line lookup, not business logic.
    """
    if order is None:
        return None
    item = next((i for i in order.items if i.sku == request.item_sku), None)
    return item.unit_price if item is not None else None


class _PipelineAgent(BaseAgent):
    """Base for our deterministic sub-agents: closes over one request's state.

    ADK agents are pydantic models, so extra attributes must be declared rather
    than simply assigned in __init__ — hence the explicit field declarations and
    `model_config`. Subclasses implement `step()`, a plain synchronous method;
    this base adapts it to ADK's async-generator protocol so each subclass stays
    readable and directly unit-testable without an event loop.
    """

    # ADK's BaseAgent is a pydantic BaseModel; arbitrary types (our state dict
    # holds pydantic objects and a provider) need this to pass validation.
    model_config = {"arbitrary_types_allowed": True}

    # *** THE PYDANTIC GOTCHA THAT MAKES THIS WHOLE FILE WORK ***
    # All four fields are annotated `Any` on purpose. Two separate traps, both
    # caused by BaseAgent being a pydantic BaseModel rather than a plain class:
    #
    #   1. `state: dict` SILENTLY BREAKS THE SHARED STATE. Pydantic validates a
    #      `dict` field by building a NEW dict from the input. Each sub-agent
    #      would therefore receive its own COPY — IntakeAgent's writes would be
    #      invisible to RoutingAgent, and the pipeline would produce a
    #      determination from an empty state with no error anywhere. Annotated
    #      `Any`, pydantic passes the object through by reference and all four
    #      sub-agents genuinely share one dict, which is the design.
    #      (This is the same "validation quietly returns a different object"
    #      family as the msgpack degradation in DECISIONS.md #26 — it does not
    #      raise, it just hands you something subtly other than what you passed.)
    #
    #   2. `data: ModuleType` REJECTS TEST DOUBLES. Unlike strands_app/tools.py,
    #      where the identical hint sat on an unvalidated function, here it is
    #      enforced — so any fake that was not literally a module failed at
    #      construction. Both `data` and `provider` are DUCK-TYPED seams by
    #      design (`data` needs the six MCP functions, `provider` needs
    #      `.generate()`), so the contract is documented here rather than
    #      expressed as an annotation that would only forbid the injection these
    #      fields exist to allow.
    state: Any
    request: Any
    data: Any
    provider: Any = None

    def step(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        """ADK's required entry point: do the work, then yield one Event.

        A sub-agent MUST yield at least one Event — that is how ADK records that
        the step ran and advances the pipeline. We do the deterministic work
        first, then emit a single empty-authored event rather than streaming
        partial output, because none of these steps produce model text.
        """
        self.step()
        yield Event(author=self.name)


class IntakeAgent(_PipelineAgent):
    """Step 1 — fetch the order, evaluate policy, and score fraud (all via MCP/core).

    Combines DESIGN §1's ValidateOrder / CheckPolicy / FraudCheck into one
    deterministic step. They are merged because none involves a model and none
    can be reordered: each strictly depends on the previous one's output, so
    splitting them into three ADK sub-agents would add pipeline ceremony without
    adding a guarantee.

    Sets `state["short_circuit"]` when the request can never be approved — an
    invalid order or a hard policy block. Downstream steps honor that flag; see
    RoutingAgent for why that is safe here but was not in strands_app.
    """

    def step(self) -> None:
        request, state, data = self.request, self.state, self.data

        # --- validate order -------------------------------------------------
        order = data.get_order(request.order_id)
        if order is not None and order.customer_id != request.customer_id:
            # Ownership mismatch is as disqualifying as a missing order.
            order = None
        state["order"] = order
        if order is None:
            state["short_circuit"] = "order_missing"
            return

        # --- policy ---------------------------------------------------------
        state["policy"] = data.get_policy(request.category)
        policy_eval = data.evaluate_policy(order, request)
        state["policy_eval"] = policy_eval
        if policy_eval.hard_block:
            # A hard block (final sale, window closed) is non-negotiable: no
            # confidence value may override it, so we never even ask the model.
            state["short_circuit"] = "hard_block"
            return

        # --- fraud ----------------------------------------------------------
        history = data.get_customer_history(request.customer_id)
        state["history"] = history
        if history is None:
            return  # no history -> fraud_score stays 0.0
        assessment = assess_fraud(
            history, request, item_value=_returned_item_value(order, request)
        )
        state["fraud_score"] = assessment.score
        state["fraud_reasons"] = assessment.reasons


class ConfidenceAgent(_PipelineAgent):
    """Step 2 — the ONE model-judged signal: eligibility confidence in [0,1].

    Uses core.policy_engine's prompt/schema and core.providers' abstraction, so
    this signal is produced identically in every orchestration. Skipped
    entirely when Intake short-circuited: a denied-on-arrival request must not
    cost a model call, which is also why the two short-circuit paths are the
    cheapest in the pipeline.
    """

    def step(self) -> None:
        state = self.state
        if state.get("short_circuit"):
            return
        order, policy = state.get("order"), state.get("policy")
        if order is None or policy is None or self.provider is None:
            return
        result = self.provider.generate(
            build_policy_prompt(order, self.request, policy), PolicyReply
        )
        reply: PolicyReply = result.data
        state["confidence"] = reply.confidence
        state["llm_reasons"] = reply.reasons
        state["audit"] = result.audit


class RoutingAgent(_PipelineAgent):
    """Step 3 — THE GATE. Computes the outcome from core.routing.route.

    This is the structural guarantee described in the module header. There is no
    model in this step: the outcome is a pure function of the recorded
    confidence and fraud_score, applying the LOCKED thresholds in core/routing.py
    (CLAUDE.md — changing them requires a checkpoint).

    On a short-circuit, route(0.0, 0.0) is called rather than assigning DENY
    directly. That is deliberate: it keeps `core.routing.route` the single
    decider on EVERY path, so the audit invariant (main.py) is a real check
    rather than a tautology on the paths that skipped it. Strands hit exactly
    this bug on Day 6 — its offline path called core routing directly on the
    short-circuits, which made "route() is the only decider" quietly untrue.
    """

    def step(self) -> None:
        state = self.state
        confidence = 0.0 if state.get("short_circuit") else state.get("confidence", 0.0)
        fraud_score = 0.0 if state.get("short_circuit") else state.get("fraud_score", 0.0)
        state["outcome"] = core_route(confidence, fraud_score)
        # Record what was actually routed on, so the post-hoc invariant compares
        # against the true inputs rather than re-deriving them.
        state["routed_confidence"] = confidence
        state["routed_fraud_score"] = fraud_score


class FulfillmentAgent(_PipelineAgent):
    """Step 4 — issue the refund, and ONLY on an auto-approval.

    The single write operation and the security boundary of the pipeline. The
    amount is the policy-computed figure from core/, never a model-suggested
    number — a model may describe a refund, it may not size one.
    """

    def step(self) -> None:
        state = self.state
        if state.get("outcome") != Outcome.AUTO_APPROVE:
            return
        order, policy_eval = state.get("order"), state.get("policy_eval")
        if order is None or policy_eval is None or policy_eval.refund_amount is None:
            return
        state["refund"] = self.data.create_refund(
            order_id=order.order_id,
            amount=policy_eval.refund_amount,
            currency=order.currency,
            reason=self.request.reason,
        )


def build_pipeline(
    request: ReturnRequest,
    provider: LLMProvider,
    *,
    data: Any = mcp_client,
) -> tuple[SequentialAgent, dict]:
    """Build a fresh SequentialAgent + its state dict for ONE return request.

    Args:
        request: the return request to decide.
        provider: any core.providers.LLMProvider (real Vertex Gemini in
            production, a deterministic stub offline and in tests).
        data: the MCP data-access module. Defaults to `mcp_client`; tests inject
            a fake module exposing the same six functions.

    Returns:
        `(pipeline, state)` — `state` is the SAME dict the sub-agents mutate, and
        the caller reads it after the run to assemble the Determination.

    Built per request (not once, module-level) so each run gets its own closed-over
    state — no cross-request leakage and no globals to reset between requests.
    """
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
        "short_circuit": None,
    }
    common = {"state": state, "request": request, "data": data}
    pipeline = SequentialAgent(
        name="returns_pipeline",
        sub_agents=[
            IntakeAgent(name="intake", **common),
            ConfidenceAgent(name="score_confidence", provider=provider, **common),
            RoutingAgent(name="route", **common),
            FulfillmentAgent(name="issue_refund", **common),
        ],
    )
    return pipeline, state


def determination_from_state(state: dict, request: ReturnRequest) -> Determination:
    """Assemble the final Determination from a finished pipeline's state.

    Unlike strands_app's equivalent, this cannot fail with "the agent never
    decided" — SequentialAgent guarantees RoutingAgent ran, so `outcome` is
    always set. The assertion is kept anyway as a cheap structural check: if it
    ever fires, the pipeline was misassembled, which is a programming error worth
    surfacing loudly rather than defaulting to a safe-looking outcome.
    """
    outcome: Outcome | None = state.get("outcome")
    if outcome is None:
        raise RuntimeError(
            f"pipeline for {request.request_id} produced no outcome — RoutingAgent "
            "did not run (the SequentialAgent was misassembled; see build_pipeline)"
        )

    policy_eval = state.get("policy_eval")
    reasons = [
        *(policy_eval.reasons if policy_eval is not None else []),
        *state.get("llm_reasons", []),
        *state.get("fraud_reasons", []),
    ]
    refund = state.get("refund")
    order: Order | None = state.get("order")
    refund_amount = policy_eval.refund_amount if policy_eval is not None else None
    currency = order.currency if (order is not None and refund_amount is not None) else None
    return Determination(
        outcome=outcome,
        confidence=state.get("routed_confidence", 0.0),
        fraud_score=state.get("routed_fraud_score", 0.0),
        reasons=reasons or ["no additional detail"],
        # Prefer the refund's confirmed figures over the policy estimate when the
        # write actually happened (mirrors langgraph_app/nodes.issue_refund).
        refund_amount=(refund.amount if refund is not None else refund_amount)
        if outcome != Outcome.DENY
        else None,
        currency=(refund.currency if refund is not None else currency)
        if outcome != Outcome.DENY
        else None,
        audit=state.get("audit"),
    )


def audit_invariant_holds(determination: Determination) -> bool:
    """The post-hoc audit-validation invariant: outcome == route(confidence, fraud_score).

    Identical to strands_app's check, kept so the two frameworks are measured by
    exactly the same yardstick. Here it should hold by construction rather than
    by compensation — which is itself the finding worth reporting.
    """
    return determination.outcome == core_route(
        determination.confidence, determination.fraud_score
    )
