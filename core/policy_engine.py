# ============================================================================
# core/policy_engine.py — build the eligibility PROMPT, parse the model's reply
# ----------------------------------------------------------------------------
# This module owns the LLM-facing half of a determination: given an Order, the
# ReturnRequest, and the applicable Policy, it (1) constructs a precise prompt
# asking the model to judge eligibility and emit a confidence, and (2) validates
# the model's structured reply into a typed object the pipeline can route on.
#
# WHAT THIS MODULE IS *NOT*:
#   - It does NOT call an LLM. It builds a prompt string and parses a reply.
#     The actual call goes through core.providers (which is the only file allowed
#     to import a cloud SDK). Keeping "what to ask" separate from "how to call"
#     means the same prompt logic works across Anthropic / Azure / Vertex.
#   - It does NOT do fraud scoring (that's core.fraud_scoring, pure Python) and
#     it does NOT apply the routing thresholds (that's core.routing). It produces
#     the `confidence` signal; routing combines it with `fraud_score`.
#   - It does NOT talk to MCP. The Policy/Order/ReturnRequest are handed in;
#     retrieving them via the policy-store/order-store tools is Day 4.
#
# WHY A STRUCTURED REPLY SCHEMA (PolicyReply) INSTEAD OF FREE TEXT:
#   We ask the model to return JSON matching a Pydantic schema so the answer is
#   machine-checkable — eligibility as a bool, confidence as a bounded float,
#   reasons as a list. Free-text "looks eligible to me" can't be routed or
#   audited. Providers pass this schema to their structured-output APIs.
#
# ARCHITECTURE RULE (CLAUDE.md): pure domain logic — stdlib + pydantic + core
# only. No cloud SDKs, no orchestration frameworks.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

from pydantic import BaseModel, Field

from core.domain import Order, Policy, ReturnRequest


class PolicyReply(BaseModel):
    """The structured answer we require back from the eligibility model.

    This is the `schema` handed to core.providers' `generate(prompt, schema)`.
    Keeping it small and strict makes the model's job unambiguous and the reply
    trivially validatable — a malformed reply raises here rather than silently
    routing on garbage.
    """

    eligible: bool                              # is the return allowable under policy?
    confidence: float = Field(ge=0.0, le=1.0)   # model's confidence in that judgement, [0,1]
    reasons: list[str]                          # short justifications, policy-grounded
    # The model may propose a refund amount, but we treat it as advisory — the
    # authoritative number comes from policy math (restocking fee etc.), computed
    # deterministically rather than trusted from the model.
    suggested_refund_amount: float | None = None


# System framing kept as a module constant so the "role" the model plays is
# reviewable in one place and identical across all three providers.
SYSTEM_INSTRUCTIONS = (
    "You are a retail returns eligibility assessor. Decide whether a specific "
    "return request is allowable under the stated category policy. Judge ONLY "
    "eligibility and your confidence in it — do NOT assess fraud (handled "
    "separately) and do NOT make the final approve/deny decision. Base your "
    "reasoning strictly on the policy and order facts provided; do not invent "
    "rules. Return your answer in the required structured format."
)


def build_policy_prompt(order: Order, request: ReturnRequest, policy: Policy) -> str:
    """Construct the eligibility prompt from the order, the request, and the policy.

    The prompt is deterministic given its inputs (no timestamps, no randomness),
    so the same case yields the same prompt — important for reproducibility and
    for caching/eval comparisons later.

    Args:
        order: the order the item belongs to (validated upstream).
        request: the specific return being judged.
        policy: the category policy that applies to the item.

    Returns:
        A single prompt string. The caller (core.providers) pairs it with the
        PolicyReply schema when invoking the model.
    """
    # Pull the specific line item being returned, if we can match it by SKU, so
    # the model sees the exact price/qty rather than the whole basket.
    item = next((i for i in order.items if i.sku == request.item_sku), None)
    item_line = (
        f"- Returned item: {item.name} (sku={item.sku}, category={item.category}, "
        f"qty={item.qty}, unit_price={item.unit_price} {order.currency})"
        if item is not None
        else f"- Returned item: sku={request.item_sku} (not found on order — flag as a concern)"
    )

    # A compact, explicit rendering of the policy. We spell out the conditions so
    # the model can cite them in its reasons instead of guessing.
    conditions = "; ".join(policy.conditions) if policy.conditions else "none"

    # f-string prompt: labeled sections keep it parseable by a human reviewer and
    # unambiguous for the model. Dates are ISO (date.isoformat via str()).
    return (
        f"{SYSTEM_INSTRUCTIONS}\n\n"
        f"## Order\n"
        f"- order_id: {order.order_id}\n"
        f"- order_date: {order.order_date}\n"
        f"- status: {order.status}\n"
        f"- order_total: {order.total} {order.currency}\n"
        f"{item_line}\n\n"
        f"## Return request\n"
        f"- request_id: {request.request_id}\n"
        f"- request_date: {request.request_date}\n"
        f"- reason given: {request.reason}\n\n"
        f"## Applicable policy (category: {policy.category}, version {policy.version})\n"
        f"- return window: {policy.window_days} days\n"
        f"- final sale (no returns): {policy.final_sale}\n"
        f"- restocking fee: {policy.restocking_fee_pct:.0%}\n"
        f"- extra conditions: {conditions}\n\n"
        f"## Your task\n"
        f"Assess whether this return is eligible under the policy above and how "
        f"confident you are. Consider the return window (order_date vs "
        f"request_date), final-sale status, and the stated conditions. Provide "
        f"concise, policy-grounded reasons.\n"
    )


def parse_policy_reply(raw: BaseModel) -> PolicyReply:
    """Validate/normalize a provider's structured reply into a PolicyReply.

    Providers return a validated instance of the schema they were handed, so in
    the common path `raw` is already a PolicyReply and this is an identity check.
    We still funnel through here so there is ONE place to add cross-field
    validation later (e.g. "eligible=False must have at least one reason")
    without touching every provider.

    Args:
        raw: the model reply as returned by core.providers.generate().

    Returns:
        A PolicyReply guaranteed to satisfy the schema.
    """
    # model_validate accepts either a PolicyReply or any object/dict with the
    # right fields, re-running validation so we never route on an unchecked reply.
    return PolicyReply.model_validate(
        raw if isinstance(raw, dict) else raw.model_dump()
    )
