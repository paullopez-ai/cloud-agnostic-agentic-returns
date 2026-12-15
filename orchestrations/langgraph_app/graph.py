# ============================================================================
# orchestrations/langgraph_app/graph.py — wire the nodes into a LangGraph StateGraph
# ----------------------------------------------------------------------------
# This file expresses design/DESIGN.md §1 as a LangGraph graph: it registers the
# nodes (from nodes.py), connects them with edges, and encodes the branch points
# as CONDITIONAL edges whose routing functions delegate to core/ (never to
# hard-coded thresholds). It is the only file that knows about LangGraph — the
# nodes know only about core/ and the injected data module (the MCP client), so porting to another
# framework (Strands/ADK/CrewAI/AutoGen on later days) means rewriting this file
# and nothing else.
#
# KEY LANGGRAPH CONCEPTS USED (with one-line explanations):
#   * StateGraph(ReturnState): a graph whose shared state has our TypedDict shape.
#   * add_node(name, fn): register a node function (fn returns a state delta).
#   * add_edge(a, b): unconditional "after a, go to b". START/END are sentinels.
#   * add_conditional_edges(a, router, mapping): after `a`, call router(state) ->
#     a string key, and follow mapping[key] to the next node. This is how one node
#     fans out to several possible successors (our routing decision).
#   * interrupt_before=[...]: PAUSE the run just before those nodes so a human can
#     act; resume by invoking the graph again with the same thread id. Requires a
#     checkpointer to persist the paused state.
#   * MemorySaver(): an in-process checkpointer (enough to demo the pause; durable
#     persistence is a deployment-day concern, explicitly out of scope for Day 3).
#   docs: https://langchain-ai.github.io/langgraph/concepts/low_level/
#         https://langchain-ai.github.io/langgraph/how-tos/human_in_the_loop/
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

import functools
from types import ModuleType

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph

from core.domain import (
    AuditMeta,
    CustomerHistory,
    Determination,
    Order,
    Outcome,
    Policy,
    PolicyEvaluation,
    RefundResult,
    ReturnRequest,
)
from core.providers import LLMProvider

# ---------------------------------------------------------------------------
# Checkpoint deserialization allowlist (a SECURITY boundary, not just a warning).
# ---------------------------------------------------------------------------
# WHAT THIS FIXES: our graph state holds core.domain objects, and the checkpointer
# serializes them at every pause. On deserialize, LangGraph warned:
#     "Deserializing unregistered type core.domain.ReturnRequest from checkpoint.
#      This will be blocked in a future version."
# Two reasons to fix it now rather than live with the noise:
#   1. FUTURE BREAKAGE, AND IT IS SILENT — LangGraph will eventually BLOCK
#      unregistered types. Verified 2026-08-04 what "blocked" actually does, and
#      it is NOT a loud crash: the object is degraded to a primitive.
#          strict, no allowlist:  Outcome.AUTO_APPROVE -> str 'auto_approve'
#          with our allowlist:    Outcome.AUTO_APPROVE -> Outcome.AUTO_APPROVE
#      So a future LangGraph upgrade would quietly turn `Determination.outcome`
#      from an Enum into a str. Nothing raises; `.value` breaks and comparisons
#      against Outcome.DENY silently stop matching, far from the real cause — in
#      the one field that decides whether money moves. Reproduce with
#      LANGGRAPH_STRICT_MSGPACK=true.
#   2. SECURITY — the permissive default (`allowed_msgpack_modules=True`) accepts
#      ANY type found in a checkpoint. LangGraph's own docs warn that an attacker
#      who can write to the checkpoint database "may be able to trigger code
#      execution when data is deserialized". An explicit allowlist means a
#      tampered checkpoint naming some other class is refused, not constructed.
#
# WHY PASS THE CLASSES, NOT ("core.domain", "ReturnRequest") STRING TUPLES:
# LangGraph normalizes a class to (cls.__module__, cls.__name__) for us. Passing
# the real types means renaming or moving one of these models breaks the IMPORT
# here immediately, instead of silently leaving a stale string in an allowlist
# that then blocks deserialization at runtime.
#   docs: https://langchain-ai.github.io/langgraph/concepts/persistence/
CHECKPOINTED_DOMAIN_TYPES = (
    ReturnRequest,
    Order,
    Policy,
    PolicyEvaluation,
    CustomerHistory,
    AuditMeta,
    Outcome,          # an Enum, not a BaseModel — still crosses the checkpoint
    Determination,
    RefundResult,
)


def build_checkpoint_serializer() -> JsonPlusSerializer:
    """Serializer that allows exactly our domain types and nothing else.

    Passing an explicit `allowed_msgpack_modules` switches the serializer out of
    its permissive default: LangGraph's built-in SAFE_MSGPACK_TYPES stay allowed,
    our nine domain types are added, and anything else is refused rather than
    warned about. Exposed as a function (not a module constant) so tests and
    future durable checkpointers can build their own saver with the same policy.
    """
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINTED_DOMAIN_TYPES)

from langgraph_app import mcp_client, nodes
from langgraph_app.state import ReturnState

# The node name we pause before for human-in-the-loop review. Kept as a constant
# so the graph wiring and the interrupt list can never drift apart by a typo.
HUMAN_REVIEW_NODE = "human_review"


# ---------------------------------------------------------------------------
# Conditional-edge routers. Each takes the state and returns a STRING key that
# the edge mapping turns into the next node. These encode the state machine's
# branch points — and crucially, the routing branch calls core.routing.route
# rather than re-deriving any threshold here.
# ---------------------------------------------------------------------------
def order_valid_edge(state: ReturnState) -> str:
    """After ValidateOrder: valid order -> CheckPolicy, otherwise -> Deny."""
    return "check_policy" if state.get("order") is not None else "deny"


def policy_edge(state: ReturnState) -> str:
    """After CheckPolicy: a hard policy block -> Deny, otherwise -> FraudCheck."""
    policy_eval = state.get("policy_eval")
    if policy_eval is not None and policy_eval.hard_block:
        return "deny"
    return "fraud_check"


# Map each terminal Outcome to the node that handles it. Built from the Outcome
# enum (not string literals) so a new/renamed outcome surfaces here immediately.
_OUTCOME_TO_NODE = {
    Outcome.AUTO_APPROVE: "auto_approve",
    Outcome.HUMAN_REVIEW: "human_review",
    Outcome.DENY: "deny",
}


def route_edge(state: ReturnState) -> str:
    """After Route: send to the node matching the Determination's outcome.

    The outcome was already decided by core.routing.route inside route_node; here
    we just translate it to the successor node name.
    """
    return _OUTCOME_TO_NODE[state["determination"].outcome]


def human_edge(state: ReturnState) -> str:
    """After HumanReview: approve -> IssueRefund, reject -> Deny."""
    return "issue_refund" if state.get("human_approved") else "deny"


# ---------------------------------------------------------------------------
# Graph builder — dependency-injected so tests can pass a fake provider / data.
# ---------------------------------------------------------------------------
def build_graph(
    provider: LLMProvider,
    *,
    data: ModuleType = mcp_client,
    checkpointer=None,
):
    """Compile and return the returns-decision graph.

    Args:
        provider: any object satisfying core.providers.LLMProvider (real cloud
            provider in production; a stub/fake offline and in tests).
        data: the data-access module. Defaults to `mcp_client` (Day 4: reaches the
            order-store / policy-store tools over MCP). Tests inject a fake module
            exposing the same function names — the graph wiring here does not change.
            (Day 3 defaulted to a local `data_access` bridge, now deleted.)
        checkpointer: LangGraph checkpointer. Defaults to an in-memory MemorySaver
            built with our explicit deserialization allowlist (see
            build_checkpoint_serializer), which is required for interrupt_before
            to persist the paused state. A caller supplying its OWN checkpointer
            is responsible for its serde policy — pass
            `serde=build_checkpoint_serializer()` to keep the same guarantee.

    Returns:
        A compiled LangGraph app. Invoke with a `{"configurable": {"thread_id": ...}}`
        config so the checkpointer can track each request's run independently.
    """
    if checkpointer is None:
        # serde= is what carries the allowlist into every save/load this graph does.
        checkpointer = MemorySaver(serde=build_checkpoint_serializer())

    graph = StateGraph(ReturnState)

    # --- Register nodes. Nodes needing collaborators get them bound via partial,
    #     so LangGraph can still call each as node(state). functools.partial
    #     freezes the keyword arg now and leaves `state` to be supplied at call
    #     time — cleaner than a module global and trivially swappable in tests.
    graph.add_node("intake", nodes.intake)
    graph.add_node("validate_order", functools.partial(nodes.validate_order, data=data))
    graph.add_node("check_policy", functools.partial(nodes.check_policy, data=data))
    graph.add_node("fraud_check", functools.partial(nodes.fraud_check, data=data))
    graph.add_node(
        "score_confidence", functools.partial(nodes.score_confidence, provider=provider)
    )
    graph.add_node("route", nodes.route_node)
    graph.add_node("auto_approve", nodes.auto_approve)
    graph.add_node(HUMAN_REVIEW_NODE, nodes.human_review)
    graph.add_node("issue_refund", functools.partial(nodes.issue_refund, data=data))
    graph.add_node("deny", nodes.deny)
    graph.add_node("notify", nodes.notify)

    # --- Edges: the linear spine plus the four branch points. -----------------
    graph.add_edge(START, "intake")
    graph.add_edge("intake", "validate_order")

    # ValidateOrder -> {CheckPolicy | Deny}
    graph.add_conditional_edges(
        "validate_order", order_valid_edge,
        {"check_policy": "check_policy", "deny": "deny"},
    )
    # CheckPolicy -> {FraudCheck | Deny}
    graph.add_conditional_edges(
        "check_policy", policy_edge,
        {"fraud_check": "fraud_check", "deny": "deny"},
    )

    # FraudCheck -> ScoreConfidence -> Route (linear middle).
    graph.add_edge("fraud_check", "score_confidence")
    graph.add_edge("score_confidence", "route")

    # Route -> {AutoApprove | HumanReview | Deny}
    graph.add_conditional_edges(
        "route", route_edge,
        {"auto_approve": "auto_approve", "human_review": HUMAN_REVIEW_NODE, "deny": "deny"},
    )

    # AutoApprove -> IssueRefund (a confident, clean approval needs no human).
    graph.add_edge("auto_approve", "issue_refund")

    # HumanReview -> {IssueRefund | Deny} based on the person's decision.
    graph.add_conditional_edges(
        HUMAN_REVIEW_NODE, human_edge,
        {"issue_refund": "issue_refund", "deny": "deny"},
    )

    # Both terminals converge on Notify (emit the audit record), then END.
    graph.add_edge("issue_refund", "notify")
    graph.add_edge("deny", "notify")
    graph.add_edge("notify", END)

    # interrupt_before pauses the run right before human_review so a person can
    # inject `human_approved` and resume. This is the human-in-the-loop gate.
    return graph.compile(
        checkpointer=checkpointer,
        interrupt_before=[HUMAN_REVIEW_NODE],
    )
