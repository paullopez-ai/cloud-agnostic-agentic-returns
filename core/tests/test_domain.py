# ============================================================================
# core/tests/test_domain.py — the domain models parse and validate as intended.
# ----------------------------------------------------------------------------
# Light but meaningful: confirms (1) the DESIGN §3 shapes round-trip from plain
# dicts/JSON the way MCP tool output will arrive, (2) date strings coerce to
# `date`, and (3) the Determination bounds validators actually bite.
# ============================================================================
import pytest
from pydantic import ValidationError

from core.domain import (
    AuditMeta,
    Determination,
    Order,
    Outcome,
)


def test_order_parses_from_dict_and_coerces_date():
    """An Order built from JSON-shaped data parses; order_date becomes a date."""
    order = Order.model_validate(
        {
            "order_id": "O-1",
            "customer_id": "C-1",
            "order_date": "2026-07-01",  # string in, date out
            "items": [
                {"sku": "S-1", "category": "electronics", "name": "Earbuds", "qty": 1, "unit_price": 79.0}
            ],
            "total": 79.0,
            "currency": "USD",
            "status": "fulfilled",
        }
    )
    assert order.order_date.year == 2026
    assert order.items[0].category == "electronics"


def test_outcome_serializes_to_plain_string():
    """String-enum values JSON-encode as their value, not 'Outcome.AUTO_APPROVE'."""
    assert Outcome.AUTO_APPROVE == "auto_approve"


def test_determination_rejects_out_of_range_confidence():
    """confidence/fraud_score are constrained to [0,1]; 1.5 must fail validation."""
    with pytest.raises(ValidationError):
        Determination(
            outcome=Outcome.AUTO_APPROVE,
            confidence=1.5,   # out of [0,1]
            fraud_score=0.1,
            reasons=["x"],
        )


def test_determination_audit_defaults_to_none():
    """A Determination is valid before any LLM provenance is attached."""
    det = Determination(
        outcome=Outcome.DENY,
        confidence=0.2,
        fraud_score=0.1,
        reasons=["confidence below floor"],
    )
    assert det.audit is None


def test_audit_meta_autostamps_created_at():
    """AuditMeta fills created_at automatically so callers can't forget it."""
    meta = AuditMeta(provider="anthropic", model="claude-x")
    assert meta.created_at is not None
