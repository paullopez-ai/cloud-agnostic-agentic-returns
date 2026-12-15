# ============================================================================
# core/tests/test_fraud_scoring.py — edge cases for the pure-Python fraud scorer.
# ----------------------------------------------------------------------------
# Covers each of the five signals in isolation, the weighted combination,
# determinism (same input -> same score), and the property that matters most for
# the synthetic data: a "risky" customer clears the 0.70 routing override while a
# clean customer stays well below it.
# ============================================================================
from datetime import date

import pytest

from core.fraud_scoring import (
    WEIGHTS,
    assess_fraud,
    fraud_score,
)
from core.domain import CustomerHistory, ReturnRequest
from core.routing import FRAUD_OVERRIDE_THRESHOLD


# --- small builders so each test states only what it cares about ---------------
def _history(
    *,
    total_orders=10,
    total_returns=1,
    return_rate=0.10,
    prior_fraud_flags=0,
    account_age_days=800,
) -> CustomerHistory:
    return CustomerHistory(
        customer_id="C-1",
        total_orders=total_orders,
        total_returns=total_returns,
        return_rate=return_rate,
        prior_fraud_flags=prior_fraud_flags,
        account_age_days=account_age_days,
    )


def _request(category="apparel") -> ReturnRequest:
    return ReturnRequest(
        request_id="R-1",
        order_id="O-1",
        customer_id="C-1",
        item_sku="S-1",
        category=category,
        reason="changed mind",
        request_date=date(2026, 7, 28),
    )


def test_weights_sum_to_one():
    """The normalization invariant the whole [0,1] contract rests on."""
    assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9


def test_squeaky_clean_customer_scores_low():
    """Established account, low returns, no flags, cheap item -> near zero."""
    a = assess_fraud(_history(), _request(), item_value=20.0)
    assert a.score < 0.20
    assert a.reasons == []           # nothing tripped, so nothing to explain


def test_score_is_in_range_and_deterministic():
    """Same inputs -> identical score, and always within [0,1]."""
    h, r = _history(return_rate=0.5, account_age_days=100), _request()
    s1 = fraud_score(h, r, item_value=300.0)
    s2 = fraud_score(h, r, item_value=300.0)
    assert s1 == s2
    assert 0.0 <= s1 <= 1.0


# --- one test per signal path -------------------------------------------------
class TestSignals:
    def test_prior_fraud_flag_contributes(self):
        a = assess_fraud(_history(prior_fraud_flags=1), _request())
        assert a.components["prior_flags"] == pytest.approx(0.80)
        assert any("prior fraud" in r for r in a.reasons)

    def test_multiple_prior_flags_max_out(self):
        a = assess_fraud(_history(prior_fraud_flags=3), _request())
        assert a.components["prior_flags"] == 1.0

    def test_high_return_rate_contributes(self):
        # 0.60 is the top of the ramp -> sub-score 1.0.
        a = assess_fraud(_history(return_rate=0.60), _request())
        assert a.components["return_rate"] == pytest.approx(1.0)

    def test_return_rate_below_floor_is_silent(self):
        a = assess_fraud(_history(return_rate=0.20), _request())
        assert a.components["return_rate"] == 0.0

    def test_velocity_high_on_young_bursty_account(self):
        # 6 returns on a 30-day account = ~6/month, past the 3/month ceiling.
        a = assess_fraud(_history(total_returns=6, account_age_days=30), _request())
        assert a.components["velocity"] == pytest.approx(1.0)

    def test_new_account_signal_descends_with_age(self):
        young = assess_fraud(_history(account_age_days=7), _request()).components["new_account"]
        old = assess_fraud(_history(account_age_days=365), _request()).components["new_account"]
        assert young == pytest.approx(1.0)
        assert old == 0.0

    def test_high_value_item_contributes(self):
        a = assess_fraud(_history(), _request(), item_value=500.0)
        assert a.components["high_value"] == pytest.approx(1.0)

    def test_high_value_none_is_silent(self):
        a = assess_fraud(_history(), _request(), item_value=None)
        assert a.components["high_value"] == 0.0


# --- the property that matters for routing ------------------------------------
def test_risky_customer_clears_the_override_threshold():
    """A serial returner on a young account with a confirmed flag must exceed 0.70
    so routing forces HUMAN_REVIEW — this mirrors the planted 'fraud' synthetic cases."""
    risky = _history(
        total_orders=8,
        total_returns=6,
        return_rate=0.75,
        prior_fraud_flags=1,
        account_age_days=25,
    )
    a = assess_fraud(risky, _request(), item_value=400.0)
    assert a.score > FRAUD_OVERRIDE_THRESHOLD
    assert len(a.reasons) >= 3       # several corroborating signals, not just one


def test_single_moderate_signal_does_not_over_trigger():
    """A lone moderate signal (mildly high return rate) shouldn't cross 0.70 —
    corroboration is required, which is the whole point of the weighted sum."""
    a = assess_fraud(_history(return_rate=0.45), _request())
    assert a.score <= FRAUD_OVERRIDE_THRESHOLD
