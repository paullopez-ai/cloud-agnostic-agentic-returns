# ============================================================================
# core/tests/test_routing.py — proves route() matches the LOCKED thresholds.
# ----------------------------------------------------------------------------
# These are boundary tests: their whole point is to pin the EXACT edges of the
# design/DESIGN.md §2 ladder so a future refactor can't silently shift 0.85 to
# 0.84 or turn the fraud override from strict-greater into greater-equal.
# If the thresholds ever legitimately change, that's a DECISIONS.md checkpoint,
# and THESE numbers change with it — deliberately, not by accident.
#
# pytest docs: https://docs.pytest.org/
# ============================================================================
import pytest

from core.domain import Outcome
from core.routing import route


class TestFraudOverride:
    """fraud_score > 0.70 forces HUMAN_REVIEW regardless of confidence."""

    def test_high_fraud_overrides_even_perfect_confidence(self):
        # confidence 1.0 would normally auto-approve; fraud must veto it.
        assert route(confidence=1.0, fraud_score=0.71) is Outcome.HUMAN_REVIEW

    def test_fraud_exactly_at_threshold_does_not_override(self):
        # 0.70 is NOT strictly greater than 0.70 -> no override; falls through to
        # the confidence ladder, where 0.90 auto-approves.
        assert route(confidence=0.90, fraud_score=0.70) is Outcome.AUTO_APPROVE

    def test_fraud_just_above_threshold_overrides(self):
        assert route(confidence=0.90, fraud_score=0.7001) is Outcome.HUMAN_REVIEW


class TestConfidenceLadder:
    """With fraud <= 0.70, the half-open [0.60, 0.85) band decides."""

    def test_auto_approve_at_exactly_085(self):
        assert route(confidence=0.85, fraud_score=0.0) is Outcome.AUTO_APPROVE

    def test_human_review_just_below_085(self):
        assert route(confidence=0.8499, fraud_score=0.0) is Outcome.HUMAN_REVIEW

    def test_human_review_at_exactly_060(self):
        assert route(confidence=0.60, fraud_score=0.0) is Outcome.HUMAN_REVIEW

    def test_deny_just_below_060(self):
        assert route(confidence=0.5999, fraud_score=0.0) is Outcome.DENY

    def test_deny_at_zero_confidence(self):
        assert route(confidence=0.0, fraud_score=0.0) is Outcome.DENY


@pytest.mark.parametrize(
    "confidence,fraud_score,expected",
    [
        (0.95, 0.10, Outcome.AUTO_APPROVE),   # clean, confident
        (0.72, 0.10, Outcome.HUMAN_REVIEW),   # ambiguous middle
        (0.30, 0.10, Outcome.DENY),           # low confidence
        (0.95, 0.90, Outcome.HUMAN_REVIEW),   # confident but fraudulent -> veto
        (0.30, 0.90, Outcome.HUMAN_REVIEW),   # low confidence AND fraud -> still review
    ],
)
def test_representative_cases(confidence, fraud_score, expected):
    """A spread of realistic (confidence, fraud) pairs, one per routing path."""
    assert route(confidence, fraud_score) is expected
