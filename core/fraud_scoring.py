# ============================================================================
# core/fraud_scoring.py — deterministic, pure-Python fraud scoring
# ----------------------------------------------------------------------------
# Turns a customer's return history (+ the value at stake) into a single
# fraud_score in [0,1] AND the human-readable reasons behind it. This score is
# fed to core.routing.route(): a score > 0.70 forces HUMAN_REVIEW regardless of
# how confident the eligibility model is.
#
# WHY PURE PYTHON, NOT AN LLM (DECISIONS.md):
#   Fraud decisions get audited, disputed, and sometimes regulated. We want a
#   score we can defend line-by-line and reproduce byte-for-byte on the seeded
#   synthetic data — so this is deterministic arithmetic over named signals, not
#   a model call. Same inputs -> same score, every time.
#
# DESIGN: weighted sum of five normalized signals ("Option A"), each producing a
# sub-score in [0,1] and, when non-zero, a reason string. The weights sum to 1.0
# by construction, so the natural output range is already ~[0,1]; the final
# clamp is a guardrail against rounding, not the primary mechanism. Combining
# corroborating weak signals (rather than trusting any single one) is the point:
# real fraud is usually several moderate signals co-occurring, not one giant flag.
#
# ARCHITECTURE RULE (CLAUDE.md): pure domain logic — no cloud SDKs, no
# orchestration frameworks. Only imports from core.domain and the stdlib.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py for the why

from pydantic import BaseModel, Field

from core.domain import CustomerHistory, ReturnRequest


# ---------------------------------------------------------------------------
# Tunable constants — the knobs a client conversation would actually turn.
# ---------------------------------------------------------------------------
# Kept as named module-level constants (not magic numbers buried in formulas) so
# they can be tuned against evals/golden_set.jsonl and defended one by one. Any
# change here shifts fraud behavior and should be measured on the labeled set
# before shipping (fraud best practice: tune thresholds on data, not vibes).

# Signal weights — MUST sum to 1.0 (asserted at import time below).
WEIGHTS = {
    "prior_flags": 0.30,   # confirmed past fraud is the single strongest signal
    "return_rate": 0.25,   # serial-returner behavior
    "velocity":    0.20,   # a burst of returns in a short account lifetime
    "new_account": 0.15,   # young accounts are a classic fraud vector
    "high_value":  0.10,   # more money at stake => more reason to scrutinize
}

# return_rate signal ramps linearly from LOW (sub-score 0) to HIGH (sub-score 1).
#
# How a ramp works (via _ramp): sub_score = clamp((rate - LOW) / (HIGH - LOW), 0, 1).
# Two clamps to keep separate in your head:
#   - THIS per-signal clamp is intentional SHAPING — it flattens the extremes so
#     one signal saturates (below LOW adds nothing; above HIGH can't add more).
#     Hitting the floor/ceiling here is normal and expected.
#   - The FINAL clamp in assess_fraud (on the weighted sum) is a guardrail that
#     should essentially never fire, since the weights sum to 1.0.
#
#   raw return_rate | (rate-0.20)/0.40 | sub-score
#   ----------------+------------------+----------
#        0.10       |     -0.25        |  0.0   (clamped up; contributes nothing)
#        0.20       |      0.00        |  0.0   (floor)
#        0.30       |      0.25        |  0.25  (linear region)
#        0.40       |      0.50        |  0.50
#        0.60       |      1.00        |  1.0   (ceiling — "maxed out")
#        0.90       |      1.75        |  1.0   (clamped down; 60% and 90% score the same)
#
# (Note: sub-scores below SIGNAL_EPSILON are later zeroed as noise, so rates just
# above 0.20 may still be suppressed until the sub-score clears ~0.05.)
RETURN_RATE_LOW = 0.20     # at/below this, return rate contributes nothing
RETURN_RATE_HIGH = 0.60    # at/above this, return rate is maxed out

# velocity = returns per 30 days of account life; ramps 0 -> VELOCITY_HIGH.
VELOCITY_HIGH_PER_MONTH = 3.0   # 3+ returns/month of account age => maxed out

# new-account signal ramps from age 0 (max) down to NEW_ACCOUNT_SAFE_DAYS (zero).
NEW_ACCOUNT_MAX_DAYS = 7        # at/below this age, signal is maxed (brand-new)
NEW_ACCOUNT_SAFE_DAYS = 365     # at/above this age, signal is zero (established)

# high-value signal ramps from HIGH_VALUE_FLOOR (zero) to HIGH_VALUE_CEIL (max).
HIGH_VALUE_FLOOR = 50.0    # at/below this refund value, no contribution
HIGH_VALUE_CEIL = 500.0    # at/above this refund value, maxed out

# Confirmed prior-fraud sub-score steps (0 flags / 1 flag / 2+ flags).
PRIOR_FLAG_ONE = 0.80
PRIOR_FLAG_MANY = 1.00

# Noise floor: sub-scores below this are treated as zero — no contribution AND
# no reason. Without it, a ramp can emit a tiny value (e.g. 1 return over 800
# days = ~0.01 velocity) that adds nothing to the score but produces a
# misleading reason string like "return velocity ~0.0/month". Suppressing these
# keeps the reason list honest (fraud best practice: reason codes must be
# meaningful, not noise).
SIGNAL_EPSILON = 0.05

# Fail fast if someone edits the weights and forgets to keep them normalized:
# a non-1.0 sum silently rescales every score and breaks the [0,1] contract.
assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9, "fraud WEIGHTS must sum to 1.0"


class FraudAssessment(BaseModel):
    """The full, explainable result of scoring one return request.

    We return this richer object (not just a float) because a bare 0.82 is
    unusable to a human reviewer or an auditor — best practice is to emit reason
    codes alongside the number. `components` keeps each signal's raw sub-score so
    "why did this score 0.82?" is answerable exactly.
    """

    score: float = Field(ge=0.0, le=1.0)      # the final fraud_score fed to routing
    reasons: list[str]                        # human-readable, one per contributing signal
    components: dict[str, float]              # signal name -> its sub-score in [0,1]


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """Force x into [lo, hi]. Guardrail so arithmetic can never break the contract."""
    return max(lo, min(hi, x))


def _ramp(value: float, low: float, high: float) -> float:
    """Linear 0->1 ramp: 0 at/below `low`, 1 at/above `high`, linear in between.

    Handles the descending case too (when low > high) so the same helper drives
    the new-account signal, which *decreases* with age.
    """
    if low == high:
        return 1.0 if value >= high else 0.0
    frac = (value - low) / (high - low)
    return _clamp(frac)


# ---------------------------------------------------------------------------
# The five signal functions. Each returns (sub_score, reason_or_None).
# Splitting them out keeps every signal independently testable and lets the
# reason strings live right next to the math that produced them.
# ---------------------------------------------------------------------------
def _prior_flags_signal(flags: int) -> tuple[float, str | None]:
    """Confirmed past fraud. Stepped, not ramped — one confirmed incident is a big jump."""
    if flags <= 0:
        return 0.0, None
    if flags == 1:
        return PRIOR_FLAG_ONE, "1 confirmed prior fraud flag"
    return PRIOR_FLAG_MANY, f"{flags} confirmed prior fraud flags"


def _return_rate_signal(return_rate: float) -> tuple[float, str | None]:
    """Serial-returner behavior: fraction of orders that come back."""
    sub = _ramp(return_rate, RETURN_RATE_LOW, RETURN_RATE_HIGH)
    if sub <= 0.0:
        return 0.0, None
    return sub, f"high return rate ({return_rate:.0%} of orders returned)"


def _velocity_signal(total_returns: int, account_age_days: int) -> tuple[float, str | None]:
    """Returns per 30 days of account life — bursty returning on a young account."""
    # Guard against divide-by-zero for a brand-new (0-day) account.
    months = max(account_age_days, 1) / 30.0
    per_month = total_returns / months
    sub = _ramp(per_month, 0.0, VELOCITY_HIGH_PER_MONTH)
    if sub <= 0.0:
        return 0.0, None
    return sub, f"return velocity ~{per_month:.1f}/month"


def _new_account_signal(account_age_days: int) -> tuple[float, str | None]:
    """Young accounts are riskier. Descending ramp: newer => higher signal."""
    # Descending: max at NEW_ACCOUNT_MAX_DAYS (or younger), zero at SAFE_DAYS (or older).
    sub = _ramp(account_age_days, NEW_ACCOUNT_SAFE_DAYS, NEW_ACCOUNT_MAX_DAYS)
    if sub <= 0.0:
        return 0.0, None
    return sub, f"young account ({account_age_days} days old)"


def _high_value_signal(item_value: float | None) -> tuple[float, str | None]:
    """More money at stake => more scrutiny. `None` when the caller didn't supply a value."""
    if item_value is None:
        return 0.0, None
    sub = _ramp(item_value, HIGH_VALUE_FLOOR, HIGH_VALUE_CEIL)
    if sub <= 0.0:
        return 0.0, None
    return sub, f"high-value item (${item_value:.0f})"


def assess_fraud(
    customer_history: CustomerHistory,
    request: ReturnRequest,
    item_value: float | None = None,
) -> FraudAssessment:
    """Score fraud risk for one return request, with the reasons behind the score.

    The five signals are computed independently, each normalized to [0,1], then
    combined as a weighted sum (WEIGHTS) and clamped. `request` is currently used
    only for its identity/context; the behavioral signals live in
    `customer_history`, and `item_value` (the refunded item's price, looked up
    from the Order upstream) drives the high-value signal. We pass value in
    rather than the whole Order to keep this function's inputs minimal and pure.

    Args:
        customer_history: the customer's return behavior (fraud signal source).
        request: the return request being scored (context / future signals).
        item_value: unit price of the item being returned, or None if unknown.

    Returns:
        A FraudAssessment with the final score, reason codes, and per-signal breakdown.

    Note: `request` intentionally carries no protected-class attributes; all
    signals are behavioral (return patterns, account age, value), never proxies
    for a protected class — a deliberate fairness guardrail.
    """
    # Compute each signal once; keep sub-score + optional reason together.
    raw: dict[str, tuple[float, str | None]] = {
        "prior_flags": _prior_flags_signal(customer_history.prior_fraud_flags),
        "return_rate": _return_rate_signal(customer_history.return_rate),
        "velocity": _velocity_signal(
            customer_history.total_returns, customer_history.account_age_days
        ),
        "new_account": _new_account_signal(customer_history.account_age_days),
        "high_value": _high_value_signal(item_value),
    }

    # Apply the noise floor: anything below SIGNAL_EPSILON contributes nothing and
    # emits no reason, so the reason list only ever contains meaningful signals.
    signals = {
        name: (sub, reason) if sub >= SIGNAL_EPSILON else (0.0, None)
        for name, (sub, reason) in raw.items()
    }

    components = {name: sub for name, (sub, _reason) in signals.items()}
    reasons = [reason for (_sub, reason) in signals.values() if reason is not None]

    # Weighted sum, then clamp as a guardrail (weights sum to 1.0, so this rarely bites).
    weighted = sum(WEIGHTS[name] * sub for name, sub in components.items())
    score = _clamp(weighted)

    return FraudAssessment(score=score, reasons=reasons, components=components)


def fraud_score(
    customer_history: CustomerHistory,
    request: ReturnRequest,
    item_value: float | None = None,
) -> float:
    """Thin wrapper returning only the float, for callers that don't need reasons.

    Matches the original `fraud_score(...) -> float` contract; prefer `assess_fraud`
    when you need the reason codes (routing/audit paths do).
    """
    return assess_fraud(customer_history, request, item_value).score
