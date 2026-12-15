# ============================================================================
# orchestrations/langgraph_app/state.py — the value threaded through the graph
# ----------------------------------------------------------------------------
# LangGraph runs a graph by passing a single mutable "state" object from node to
# node. Every node receives the whole state and returns a PARTIAL update (a dict
# of just the keys it changed); LangGraph merges that update back in. This file
# defines the SHAPE of that state for the returns pipeline.
#
# WHY A TypedDict (not a Pydantic model)?
#   LangGraph's default channel behaviour is "last write wins" per key, and it
#   works most naturally with a TypedDict schema — each key is an independent
#   channel. A TypedDict is just a dict at runtime (zero overhead, ordinary
#   dict access) but gives static type checkers the key/type map. We keep the
#   RICH domain types (Order, Determination, ...) as the VALUES, so all the
#   Pydantic validation still happens in core/ where it belongs.
#   docs: https://langchain-ai.github.io/langgraph/concepts/low_level/#state
#
# WHY total=False?
#   The graph fills the state in progressively: `order` doesn't exist until
#   validate_order runs, `confidence` not until score_confidence, etc. total=False
#   marks every key as "may be absent," so a node reading a not-yet-set key does
#   so deliberately (via .get(...)) instead of the type checker forcing us to
#   pretend everything is present from the start.
#
# REDUCER NOTE (a LangGraph gotcha worth stating): because we do NOT attach a
# custom reducer (e.g. Annotated[list, add]) to any key, each key uses the
# default overwrite channel. That is exactly what we want here — every field is
# written by exactly ONE node, so there is nothing to accumulate. If two nodes
# ever needed to append to the same list, THAT key would need an explicit
# reducer or the second write would silently clobber the first.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

from typing import TypedDict

# Import the shared domain vocabulary. These are the SAME types the MCP servers
# will return on Day 4, so nothing gets reshaped between the data layer and here.
from core.domain import (
    AuditMeta,
    CustomerHistory,
    Determination,
    Order,
    Policy,
    PolicyEvaluation,
    RefundResult,
    ReturnRequest,
)


class ReturnState(TypedDict, total=False):
    """Everything the return-decision graph accumulates from intake to outcome.

    Read it top-to-bottom as the pipeline's timeline: `request` exists at intake;
    each subsequent field is populated by the node named in its comment. The
    terminal product is `determination` (+ the emitted `audit_event`).
    """

    # --- Intake: present from the very start (seeded by main/test) -----------
    request: ReturnRequest

    # --- ValidateOrder / CheckPolicy: fetched facts (via the MCP data module) -----
    order: Order | None                 # set by validate_order (None => not found)
    policy: Policy | None               # set by check_policy
    policy_eval: PolicyEvaluation | None  # set by check_policy (drives hard-block deny)

    # --- FraudCheck: the fraud signal (pure-Python, from core) ----------------
    history: CustomerHistory | None     # set by fraud_check (fraud inputs)
    fraud_score: float                  # set by fraud_check
    fraud_reasons: list[str]            # set by fraud_check (explainability)

    # --- ScoreConfidence: the LLM eligibility signal (via core.providers) -----
    confidence: float                   # set by score_confidence
    llm_reasons: list[str]              # set by score_confidence (policy-grounded)
    audit: AuditMeta | None             # provider/cost provenance from the LLM call

    # --- HumanReview: injected by a person while the graph is paused ----------
    # None until a human decides; True = approve (-> refund), False = reject (-> deny).
    human_approved: bool | None

    # --- Route + terminals: the decision and its side effects -----------------
    determination: Determination        # the final answer (outcome + signals + reasons)
    refund: RefundResult | None         # set by issue_refund on approval
    audit_event: dict                   # set by notify (the structured audit record)
