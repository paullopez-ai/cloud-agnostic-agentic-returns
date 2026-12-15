# ============================================================================
# core/tests/test_audit.py — the audit event captures the decision + provenance.
# ----------------------------------------------------------------------------
# audit_determination returns the event dict (as well as logging it), so we can
# assert on the fields without capturing log output.
# ============================================================================
import uuid
from datetime import date, datetime

import pytest

from core.audit import audit_determination, get_run_context, set_run_context
from core.domain import (
    AuditMeta,
    CustomerHistory,
    Determination,
    Outcome,
    ReturnRequest,
)


def _request() -> ReturnRequest:
    return ReturnRequest(
        request_id="R-1", order_id="O-1", customer_id="C-1",
        item_sku="S-1", category="apparel", reason="too small",
        request_date=date(2026, 7, 10),
    )


def _determination(with_audit: bool) -> Determination:
    return Determination(
        outcome=Outcome.HUMAN_REVIEW,
        confidence=0.72,
        fraud_score=0.80,
        reasons=["high return rate", "young account"],
        refund_amount=None,
        currency=None,
        audit=(
            AuditMeta(
                provider="anthropic", model="claude-opus-4-8",
                input_tokens=100, output_tokens=25, cost_usd=0.0034, latency_ms=210.0,
                created_at=datetime(2026, 7, 28, 12, 0, 0),
            )
            if with_audit
            else None
        ),
    )


def test_event_captures_decision_and_signals():
    event = audit_determination(_determination(with_audit=True), _request())
    assert event["event"] == "determination"
    assert event["outcome"] == "human_review"     # enum serialized to plain string
    assert event["confidence"] == 0.72
    assert event["fraud_score"] == 0.80
    assert event["reasons"] == ["high return rate", "young account"]
    assert event["request_id"] == "R-1"


def test_event_includes_provider_provenance_when_present():
    event = audit_determination(_determination(with_audit=True), _request())
    assert event["provider"] == "anthropic"
    assert event["model"] == "claude-opus-4-8"
    assert event["cost_usd"] == 0.0034


def test_event_omits_provenance_when_no_llm_call():
    event = audit_determination(_determination(with_audit=False), _request())
    assert "provider" not in event                 # deterministic-only path, no LLM


def test_optional_context_is_attached_when_supplied():
    history = CustomerHistory(
        customer_id="C-1", total_orders=8, total_returns=6,
        return_rate=0.75, prior_fraud_flags=1, account_age_days=25,
    )
    event = audit_determination(
        _determination(with_audit=True), _request(), customer_history=history
    )
    assert event["customer_return_rate"] == 0.75
    assert event["customer_prior_fraud_flags"] == 1


# ---------------------------------------------------------------------------
# Run context (DECISIONS #34) — the sort key half of the audit row's identity.
# These tests guard a SILENT failure: without a distinct run_id, a second run
# overwrites the first in DynamoDB/Azure Table with no error at all, so nothing
# but a test can tell you it broke.
# ---------------------------------------------------------------------------
class TestRunContext:
    def test_every_event_carries_a_run_id(self):
        event = audit_determination(_determination(False), _request())
        assert event["run_id"], "run_id must never be blank — it is a sort key"

    def test_set_run_context_is_reflected_in_events(self):
        set_run_context("strands#2026-08-05T19:55:00Z")
        try:
            event = audit_determination(_determination(False), _request())
            assert event["run_id"] == "strands#2026-08-05T19:55:00Z"
        finally:
            set_run_context(f"test#{uuid.uuid4().hex[:12]}")

    def test_default_run_id_is_generated_not_constant(self):
        """Forgetting set_run_context must not make processes collide.

        A constant default would cause exactly the cross-run overwrite this key
        exists to prevent, so the fallback is per-process and unique.
        """
        assert get_run_context() not in ("", "unset", None)

    def test_empty_run_id_is_refused_at_the_seam(self):
        """Fail loudly at configuration time, not silently at write time.

        DynamoDB rejects a blank sort key when the row is written — inside the
        audit sink, whose failures are deliberately swallowed. The run would
        complete, report success, and store nothing.
        """
        with pytest.raises(ValueError):
            set_run_context("")
