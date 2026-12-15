# ============================================================================
# core/routing.py — the LOCKED routing thresholds as one pure function
# ----------------------------------------------------------------------------
# This is the single place the design/DESIGN.md §2 thresholds turn into code.
# Every orchestration calls THIS function; none reimplements the if/elif ladder.
# That is what guarantees "one use case, five frameworks" route identically.
#
# THE THRESHOLDS ARE LOCKED (CLAUDE.md). Changing any number here requires a
# DECISIONS.md checkpoint entry — do not tweak them to make a test pass.
#
# WHY A PURE FUNCTION (no I/O, no state, no logging):
#   - Deterministic: same (confidence, fraud_score) always yields the same
#     Outcome, so it is trivially unit-testable at the exact boundaries.
#   - Reusable: safe to call from any framework, any thread, any cloud.
# ============================================================================
# `from __future__ import annotations` (PEP 563) tells Python to treat every type
# annotation in this file as a plain STRING and never evaluate it at runtime.
# Practical effect: forward references "just work" (you can annotate with a type
# defined later in the file, or a class inside itself, without NameErrors or
# manual quotes), and annotations cost nothing at import time. Not strictly
# required here (our hints are only `float`/`Outcome`), but we standardize it at
# the top of every core module for consistency as files grow.
#   docs: https://peps.python.org/pep-0563/  ·  https://docs.python.org/3/library/__future__.html
from __future__ import annotations

from core.domain import Outcome

# Named constants instead of magic numbers scattered in the ladder — one place
# to read the policy, and the names double as documentation at the call site.
FRAUD_OVERRIDE_THRESHOLD = 0.70   # fraud_score STRICTLY above this forces human review
AUTO_APPROVE_THRESHOLD = 0.85     # confidence at/above this auto-approves
HUMAN_REVIEW_FLOOR = 0.60         # confidence at/above this (but below auto) -> human review


def route(confidence: float, fraud_score: float) -> Outcome:
    """Map an eligibility `confidence` and a `fraud_score` to a terminal Outcome.

    Precedence is fixed and fraud is evaluated FIRST: a high-confidence but
    fraudulent request must never auto-approve — the most expensive failure mode
    (see DECISIONS.md "fraud-first routing").

        fraud_score > 0.70                 -> HUMAN_REVIEW   (override, any confidence)
        confidence  >= 0.85                -> AUTO_APPROVE
        0.60 <= confidence < 0.85          -> HUMAN_REVIEW   (half-open band [0.60, 0.85))
        confidence  < 0.60                 -> DENY

    Boundary resolution (design/DESIGN.md §2): the human-review band is the
    half-open interval [0.60, 0.85). Exactly 0.85 auto-approves; exactly 0.70
    fraud does NOT override (must be strictly greater). These edges are covered
    by unit tests so a refactor can't silently shift them.

    Args:
        confidence: eligibility-determination confidence in [0, 1].
        fraud_score: fraud risk in [0, 1] from core.fraud_scoring.

    Returns:
        The single terminal Outcome for this request.
    """
    # 1) Fraud override comes first and short-circuits everything else.
    if fraud_score > FRAUD_OVERRIDE_THRESHOLD:
        return Outcome.HUMAN_REVIEW

    # 2) Clearly-safe, high-confidence cases auto-approve.
    if confidence >= AUTO_APPROVE_THRESHOLD:
        return Outcome.AUTO_APPROVE

    # 3) The ambiguous middle band goes to a person.
    if confidence >= HUMAN_REVIEW_FLOOR:
        return Outcome.HUMAN_REVIEW

    # 4) Everything below the floor is denied.
    return Outcome.DENY
