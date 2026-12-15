# ============================================================================
# core/domain.py — the typed vocabulary of the whole project
# ----------------------------------------------------------------------------
# Every other layer (the five orchestrations, both MCP servers, providers.py,
# the audit writer) speaks in the models defined here. They are a 1:1
# transcription of the frozen MCP tool contract in design/DESIGN.md §3, plus two
# result types the pipeline produces: `Determination` (the final answer) and
# `AuditMeta` (the provenance record attached to it).
#
# WHY PYDANTIC v2 (not dataclasses or dicts):
#   - Validation at the boundary: an `Order` coming back from an MCP tool is
#     *parsed*, so a malformed row fails loudly here instead of surfacing as a
#     mysterious KeyError three layers away.
#   - One schema, many uses: the same class validates MCP output AND becomes the
#     JSON schema we hand the LLM for structured output in providers.py.
#   docs: https://docs.pydantic.dev/latest/concepts/models/
#
# ARCHITECTURE RULE (CLAUDE.md): this file is pure domain logic — no cloud SDKs,
# no orchestration frameworks. It sits at the very bottom of the import graph.
# ============================================================================
# `from __future__ import annotations` (PEP 563) makes Python treat every type
# annotation in this file as a plain STRING and never evaluate it at runtime.
# That's what lets `Determination.audit: "AuditMeta"` and other forward/recursive
# references resolve cleanly — the name is only looked up later, on demand, by the
# tools that need it (Pydantic building its schema, a type checker). It also means
# annotations cost nothing at import time.
# Gotcha to know: because annotations are now strings, any code that inspects them
# at runtime must resolve them explicitly (e.g. typing.get_type_hints()) instead of
# reading __annotations__ directly. Pydantic v2 does this correctly for us.
#   docs: https://peps.python.org/pep-0563/  ·  https://docs.python.org/3/library/__future__.html
from __future__ import annotations

from datetime import date, datetime
from enum import Enum

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Outcome — the three terminal decisions the pipeline can reach.
# ---------------------------------------------------------------------------
# Subclassing `str` (a "string enum") means the value serializes to plain JSON
# ("auto_approve") with no custom encoder, and `Outcome.AUTO_APPROVE == "auto_approve"`
# is True — convenient when comparing against values read back from JSON/logs.
# docs: https://docs.python.org/3/library/enum.html#enum.StrEnum
class Outcome(str, Enum):
    """The terminal routing decision for a return request."""

    AUTO_APPROVE = "auto_approve"   # confident + not fraudulent -> refund without a human
    HUMAN_REVIEW = "human_review"   # ambiguous OR fraud-flagged -> a person decides
    DENY = "deny"                   # low confidence OR hard policy block -> refuse


# ---------------------------------------------------------------------------
# DESIGN §3a — order-store server models
# ---------------------------------------------------------------------------
class OrderItem(BaseModel):
    """A single line item within an order (one SKU at one price/qty)."""

    sku: str
    category: str          # maps to a policy category (electronics, apparel, final-sale, ...)
    name: str
    qty: int
    unit_price: float


class Order(BaseModel):
    """An order of record, as returned by the `get_order` MCP tool."""

    order_id: str
    customer_id: str
    order_date: date       # pydantic parses "2026-07-01" strings into date objects
    items: list[OrderItem]
    total: float
    currency: str
    status: str            # e.g. "fulfilled", "cancelled" — validity checked in ValidateOrder


class CustomerHistory(BaseModel):
    """Customer return behaviour, from `get_customer_history` — the fraud-scoring inputs.

    `return_rate` and `prior_fraud_flags` are the primary fraud signals; keeping
    them behind an MCP tool (rather than computing inline) preserves the
    "always go through MCP" constraint (design/DESIGN.md §3 contract notes).
    """

    customer_id: str
    total_orders: int
    total_returns: int
    return_rate: float         # total_returns / total_orders, precomputed in the store
    prior_fraud_flags: int     # count of previously confirmed fraud incidents
    account_age_days: int      # young accounts are a classic fraud signal


class RefundResult(BaseModel):
    """The receipt returned by `create_refund` — the only state-changing tool."""

    refund_id: str
    order_id: str
    amount: float
    currency: str
    status: str            # e.g. "issued", "pending"
    created_at: datetime


# ---------------------------------------------------------------------------
# DESIGN §3b — policy-store server models
# ---------------------------------------------------------------------------
class Policy(BaseModel):
    """A category return policy, from `get_policy`."""

    category: str
    window_days: int              # 0 == final sale / no returns
    restocking_fee_pct: float     # fraction in [0,1] deducted from the refund
    final_sale: bool
    conditions: list[str]         # human-readable extra rules (e.g. "unopened only")
    version: str                  # policy version stamp (POLICY_VERSION, e.g. "2026.1")


class WindowResult(BaseModel):
    """Return-window math, from `check_return_window`."""

    within_window: bool
    days_elapsed: int
    window_days: int
    days_remaining: int           # negative when the window has closed


class PolicyEvaluation(BaseModel):
    """Eligibility verdict, from `evaluate_policy`.

    `hard_block=True` drives the CheckPolicy -> Deny edge WITHOUT consulting
    confidence (final-sale, window closed). `discretionary=True` marks cases the
    agent must *judge*, which is what feeds ScoreConfidence downstream.
    """

    eligible: bool
    reasons: list[str]
    hard_block: bool              # non-negotiable denial -> deny immediately
    discretionary: bool           # requires judgement -> feeds confidence scoring
    refund_amount: float | None
    restocking_fee: float | None


# ---------------------------------------------------------------------------
# ReturnRequest — the intake object; the thing the whole pipeline is about.
# ---------------------------------------------------------------------------
# Not itself an MCP tool output, but part of the contract: `evaluate_policy`
# takes `(order, return_request)`. Shape mirrors the `return_requests` table in
# data/generate_synthetic.py so the store maps rows straight onto it on Day 4.
class ReturnRequest(BaseModel):
    """A customer's request to return one item from an order."""

    request_id: str
    order_id: str
    customer_id: str
    item_sku: str
    category: str
    reason: str
    request_date: date
    # `label` is the synthetic ground-truth tag (clean/violation/fraud) used only
    # by evals; production requests won't carry it, hence Optional with default None.
    label: str | None = None


# ---------------------------------------------------------------------------
# AuditMeta — provenance attached to every Determination.
# ---------------------------------------------------------------------------
# Captured per LLM call so Day 6 can build a cost-per-determination comparison
# across the three providers. Building this in now is cheaper than retrofitting
# an audit trail after five orchestrations already exist.
class AuditMeta(BaseModel):
    """Where a determination came from and what it cost."""

    provider: str                 # "anthropic" | "azure_openai" | "vertex_gemini"
    model: str                    # concrete model id used
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0         # computed from tokens * per-model price (Day 6 detail)
    latency_ms: float = 0.0
    # -- Teaching note: default_factory=lambda: datetime.now() --------------------
    # This is the important part, and the reason it's written this "weird" way.
    #
    # Why not just `created_at: datetime = datetime.now()`?
    #   That's a trap. `datetime.now()` would run ONCE — the moment Python first
    #   reads this class definition (at import time). That single frozen timestamp
    #   would become the default for EVERY AuditMeta ever created. An audit record
    #   written at 3pm would carry the timestamp from whenever the program started.
    #   Useless for an audit trail.
    #
    # What default_factory fixes:
    #   default_factory takes a FUNCTION, not a value. Pydantic calls that function
    #   FRESH each time a new object is created without an explicit created_at, so
    #   every AuditMeta gets its own real "now":
    #       AuditMeta(provider="anthropic", model="claude-x")  # created_at = THIS call's time
    #       # ...five minutes later...
    #       AuditMeta(provider="anthropic", model="claude-x")  # a DIFFERENT, later time
    #
    # What's the lambda?
    #   default_factory needs a zero-argument function. `lambda: datetime.now()` is
    #   a tiny anonymous function meaning "when called with no args, return
    #   datetime.now()." (For this exact case `default_factory=datetime.now` also
    #   works, since datetime.now is already a zero-arg callable.)
    #   docs: https://docs.pydantic.dev/latest/concepts/fields/#the-default_factory-parameter
    created_at: datetime = Field(default_factory=lambda: datetime.now())


# ---------------------------------------------------------------------------
# Determination — the normalized result EVERY provider and orchestration returns.
# ---------------------------------------------------------------------------
# This is the load-bearing output shape of the project. `confidence` comes from
# the policy-evaluation model; `fraud_score` comes from core/fraud_scoring.py.
# They are kept as two INDEPENDENT signals (not blended) so routing's fraud
# override stays auditable — see DECISIONS.md "State machine + fraud-first routing".
class Determination(BaseModel):
    """The final decision for a return request, plus the signals behind it."""

    outcome: Outcome
    confidence: float = Field(ge=0.0, le=1.0)   # eligibility-determination confidence
    fraud_score: float = Field(ge=0.0, le=1.0)  # from fraud_scoring, fed into routing
    reasons: list[str]                          # policy + fraud explanation, human-readable
    refund_amount: float | None = None
    currency: str | None = None
    audit: AuditMeta | None = None              # None until a real LLM call attaches provenance
