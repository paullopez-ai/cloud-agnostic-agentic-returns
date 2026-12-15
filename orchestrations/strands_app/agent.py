# ============================================================================
# orchestrations/strands_app/agent.py — the Strands agent + the gate compensation
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   Builds and runs an idiomatic Strands `Agent`: given a system prompt that
#   encodes design/DESIGN.md's routing policy, the agent decides for ITSELF
#   which tools to call and in what order (unlike langgraph_app/graph.py, which
#   hard-wires that order via edges). This file is the Day-6 thesis in code —
#   see the module docstring on `_determination_from_state` for how we buy back
#   the guarantee a graph gives for free.
#     Strands docs: https://strandsagents.com/
#
# TWO RUN PATHS, ON PURPOSE (see run_return_agent's docstring for the honest
# reason a "stub provider" can't just plug into a Strands Agent the way it
# plugs into a LangGraph node).
# ============================================================================
from __future__ import annotations

from strands import Agent

from core.audit import audit_determination
from core.domain import Determination, Order, Outcome, ReturnRequest
from core.providers import LLMProvider
from core.routing import route as core_route
from strands_app import mcp_client
from strands_app.tools import build_tools

# The system prompt encodes design/DESIGN.md §2's policy in PROSE (an LLM
# agent has no graph edges to enforce it structurally) and REQUIRES route() as
# the sole source of the outcome. This is the prompt-side half of the gate
# compensation described in tools.py's module docstring; main.py's audit
# invariant is the other half.
SYSTEM_PROMPT = """You are the returns-decision agent for a retail returns pipeline.
For the ONE return request you are given, decide its outcome by calling tools in
this order:

1. validate_order() - confirm the order exists and belongs to this customer.
   If it is NOT valid, skip to step 5 and call route(0.0, 0.0).
2. check_policy() - fetch the category policy and evaluate eligibility.
   If hard_block is true, the request cannot be approved on any confidence:
   skip fraud_check and score_confidence, then go to step 5 and call
   route(0.0, 0.0).
3. fraud_check() - compute the deterministic fraud_score.
4. score_confidence() - get the eligibility confidence in [0,1].
5. route(confidence, fraud_score) - ALWAYS call this to obtain the outcome,
   on every path including the two short-circuits above. Pass the EXACT
   confidence and fraud_score values from steps 3-4, or 0.0 and 0.0 when you
   short-circuited before computing them. This is the ONLY way to determine
   the outcome. Never decide auto_approve, human_review, or deny yourself -
   always call route() and report exactly what it returns.
6. issue_refund() - call this ONLY if route() returned "auto_approve".

After finishing, summarize the outcome in one short sentence. Do not invent
policy rules, fraud signals, or confidence numbers - use only what the tools
tell you."""


def build_anthropic_model(api_key: str, model_id: str = "claude-opus-5-5"):
    """Build a real strands.models.anthropic.AnthropicModel bound to Anthropic-direct.

    Default is Claude Opus 5.5 (updated 2026-12-14 from Opus 4.8). Opus 5.5
    always thinks and rejects forced tool_choice; this agent uses neither
    structured_output nor a forced tool, so the default `auto` choice is fine.
    max_tokens is 4096 so each agent turn has room for thinking plus a tool call.

    Import is LOCAL to this function (not top-of-file) so the `anthropic` extra
    (`strands-agents[anthropic]`) is only required when this path is actually
    used — the stub path (agent.py's other run mode) needs no model at all.
    Mirrors core/providers.py's own lazy-SDK-import discipline, one layer up.
      docs: https://strandsagents.com/  (Models: Anthropic)
    """
    from strands.models.anthropic import AnthropicModel

    return AnthropicModel(
        client_args={"api_key": api_key},
        model_id=model_id,
        max_tokens=4096,
    )


def _determination_from_state(state: dict, request: ReturnRequest) -> Determination:
    """Assemble the Determination from a finished tool-call `state` dict.

    THE GATE COMPENSATION, restated concretely: `state["outcome"]` is whatever
    the agent's route() call returned — i.e. whatever confidence/fraud_score
    numbers the MODEL chose to pass in. If the agent never called route() at
    all (a real risk with a free-roaming LLM loop, unlike a graph that cannot
    skip a required node), `state["outcome"]` is still None here, and we fail
    LOUD rather than silently defaulting to a safe-looking outcome — an agent
    that never reached a decision is a bug to surface, not paper over.
    """
    outcome = state.get("outcome")
    if outcome is None:
        raise RuntimeError(
            f"agent for {request.request_id} never called route() - no outcome was decided "
            "(the mandatory-tool compensation failed to hold; see agent.py SYSTEM_PROMPT)"
        )

    policy_eval = state.get("policy_eval")
    order_missing = state.get("order") is None
    hard_blocked = policy_eval is not None and policy_eval.hard_block

    # SECOND GATE, easy to miss: route() only enforces the CONFIDENCE/FRAUD
    # thresholds. LangGraph additionally guarantees the two PRE-CONFIDENCE deny
    # conditions structurally — its `order_valid_edge` and `policy_edge` jump
    # straight to the `deny` node, so an invalid order or a hard policy block
    # can NEVER reach an approval no matter what the signals say. An agent that
    # ignores the prompt could call fraud_check/score_confidence anyway on such
    # a request and route(0.0, high_fraud) -> HUMAN_REVIEW, or route(high_conf,
    # ...) -> AUTO_APPROVE. The audit invariant would NOT catch that: it only
    # asserts outcome == route(inputs), which would be true. So we enforce the
    # hard gate here, and fail loud for the same reason as above — a request
    # that bypassed a non-negotiable block is a bug to surface, not to quietly
    # coerce into the right answer.
    if (order_missing or hard_blocked) and outcome != Outcome.DENY:
        raise RuntimeError(
            f"agent for {request.request_id} returned {outcome.value} despite a "
            f"{'missing/mismatched order' if order_missing else 'hard policy block'} - "
            "a pre-confidence deny condition must always terminate in DENY "
            "(see design/DESIGN.md §1; langgraph_app enforces this via graph edges)"
        )

    reasons = [
        *(policy_eval.reasons if policy_eval is not None else []),
        *state.get("llm_reasons", []),
        *state.get("fraud_reasons", []),
    ]
    refund_amount = policy_eval.refund_amount if policy_eval is not None else None
    order: Order | None = state.get("order")
    currency = order.currency if (order is not None and refund_amount is not None) else None
    refund = state.get("refund")
    return Determination(
        outcome=outcome,
        confidence=state.get("confidence", 0.0),
        fraud_score=state.get("fraud_score", 0.0),
        reasons=reasons or ["no additional detail"],
        # If issue_refund actually ran, prefer its confirmed figures over the
        # policy-computed estimate (mirrors langgraph_app/nodes.issue_refund).
        refund_amount=(refund.amount if refund is not None else refund_amount)
        if outcome != Outcome.DENY
        else None,
        currency=(refund.currency if refund is not None else currency)
        if outcome != Outcome.DENY
        else None,
        audit=state.get("audit"),
    )


def _run_scripted(state: dict, tools: list) -> None:
    """Deterministic offline stand-in for the agent's tool-calling LOOP (not its decisions).

    WHY THIS EXISTS (an honest gap worth naming explicitly): langgraph_app's
    offline StubProvider works because the GRAPH still drives node order — only
    the one number ScoreConfidence asks for is faked. A Strands agent has no
    graph: an LLM decides, turn by turn, which tool to call next. There is no
    "stub LLM" that can stand in for that decision-making the way StubProvider
    stands in for one structured-output call, short of writing a full fake
    strands.models.Model that scripts a fake conversation - out of scope for a
    single build day per the build's fallback clause ("ship a truthful partial").
    So RETURNS_MOCK_LLM=1 runs the SAME @tool functions, in the SAME fixed
    order the system prompt asks a real model to follow, called directly as
    plain functions (the `@tool` decorator does not stop that - see tools.py's
    docstring on `tool()`). This exercises every tool, the route()-as-decider
    rule, and the audit invariant with zero spend and full reproducibility; it
    is NOT a test of the model's own tool-selection judgement, which only the
    real Anthropic-direct path in run_return_agent below actually exercises.

    IMPORTANT (a bug this file previously had, worth keeping as a warning): the
    short-circuit paths below must call the route() TOOL like every other path,
    NOT core.routing.route directly. Calling core routing directly here made
    "route() is the only decider" untrue in the offline path AND masked the
    fact that SYSTEM_PROMPT must likewise instruct the model to call
    route(0.0, 0.0) on those paths — without which every hard-blocked request
    reached _determination_from_state with no outcome and raised RuntimeError
    on the real-LLM path (30% of the synthetic set). Keeping this sequence
    EXACTLY parallel to the prompt is what makes the offline run a meaningful
    rehearsal of the real one instead of a divergent happy path.
    """
    validate_order, check_policy, fraud_check, score_confidence, route, issue_refund = tools
    # Pre-confidence deny paths pass 0.0/0.0 — honest, since neither signal was
    # ever computed. route(0.0, 0.0) yields DENY, matching LangGraph's jump
    # straight to its `deny` node on the same two conditions.
    if not validate_order()["valid"]:
        route(0.0, 0.0)
        return
    if check_policy()["hard_block"]:
        route(0.0, 0.0)
        return
    fraud_check()
    score_confidence()
    outcome_value = route(state["confidence"], state["fraud_score"])
    if outcome_value == Outcome.AUTO_APPROVE.value:
        issue_refund()


def run_return_agent(
    request: ReturnRequest,
    provider: LLMProvider,
    *,
    model=None,
    data=mcp_client,
) -> Determination:
    """Run ONE return request to a Determination, via the Strands agent or the offline stand-in.

    Args:
        request: the return request to decide.
        provider: core.providers LLMProvider used by the score_confidence tool
            (see tools.py — kept as core/'s abstraction, not Strands' own model
            layer, per the confidence-signal-source decision in DECISIONS.md).
        model: a strands Model instance (e.g. from build_anthropic_model). When
            None, runs the deterministic `_run_scripted` stand-in described
            above instead of constructing a real strands.Agent — this is how
            RETURNS_MOCK_LLM=1 stays a real offline, zero-spend run.
        data: the MCP data-access module (defaults to mcp_client; tests inject
            a fake module with the same six functions).

    Returns:
        The Determination, built from the tool set's finished `state`.
    """
    tools, state = build_tools(request, provider, data=data)

    if model is None:
        _run_scripted(state, tools)
    else:
        # The REAL idiomatic path: the model decides the loop for itself.
        agent = Agent(model=model, tools=tools, system_prompt=SYSTEM_PROMPT)
        agent(f"Decide the outcome for return request {request.request_id}.")

    determination = _determination_from_state(state, request)

    # THE AUDIT RECORD. Emitted here, at the single exit point both the real
    # agent loop and the scripted stand-in pass through, so every determination
    # this module produces is recorded exactly once.
    #
    # WHY THIS WAS MISSING AND WHY IT MATTERED: LangGraph audits in its terminal
    # `notify` node; Strands has no terminal node, and nothing took its place —
    # so the Strands path produced refund decisions with NO audit trail. The AWS
    # Lambda installed a DynamoDB sink at cold start and the table stayed empty
    # through a fully successful live determination, because a sink with nothing
    # feeding it fails silently by construction. Found on Day 7 by checking the
    # table rather than trusting the deploy (DECISIONS #35).
    #
    # BUSINESS CONSEQUENCE: this record is what a reviewer or regulator reads
    # back to justify a refund that was approved or denied. `audit_determination`
    # lives in core/ so the record has the identical shape across all five
    # frameworks — which is also what makes the Day 10 comparison meaningful.
    audit_determination(
        determination=determination,
        request=request,
        order=state.get("order"),
        customer_history=state.get("history"),
    )
    return determination


def audit_invariant_holds(determination: Determination) -> bool:
    """THE post-hoc audit-validation invariant: outcome == route(confidence, fraud_score).

    Recomputes the outcome from the tool set's OWN recorded confidence/
    fraud_score (state's ground truth, not whatever numbers the model claimed
    to pass into route()) and compares it to the outcome the agent actually
    emitted. This is what proves the gate held even though an LLM drove the
    loop — see tools.py's module docstring for the full reasoning.
    """
    return determination.outcome == core_route(determination.confidence, determination.fraud_score)
