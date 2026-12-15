# ============================================================================
# core/tests/test_policy_engine.py — prompt construction + reply parsing.
# ----------------------------------------------------------------------------
# No LLM here: we test that the prompt is deterministic and contains the facts
# the model needs, and that a structured reply validates into PolicyReply.
# ============================================================================
from datetime import date

import pytest

from core.domain import Order, OrderItem, Policy, ReturnRequest
from core.policy_engine import PolicyReply, build_policy_prompt, parse_policy_reply


def _order() -> Order:
    return Order(
        order_id="O-1",
        customer_id="C-1",
        order_date=date(2026, 7, 1),
        items=[OrderItem(sku="S-1", category="apparel", name="Jacket", qty=1, unit_price=120.0)],
        total=120.0,
        currency="USD",
        status="fulfilled",
    )


def _request(sku="S-1") -> ReturnRequest:
    return ReturnRequest(
        request_id="R-1", order_id="O-1", customer_id="C-1",
        item_sku=sku, category="apparel", reason="too small",
        request_date=date(2026, 7, 10),
    )


def _policy() -> Policy:
    return Policy(
        category="apparel", window_days=30, restocking_fee_pct=0.10,
        final_sale=False, conditions=["unworn", "tags attached"], version="2026.1",
    )


def test_prompt_is_deterministic():
    """Same inputs -> byte-identical prompt (no timestamps/randomness)."""
    p1 = build_policy_prompt(_order(), _request(), _policy())
    p2 = build_policy_prompt(_order(), _request(), _policy())
    assert p1 == p2


def test_prompt_contains_key_facts():
    """The prompt surfaces the facts the model must reason over."""
    prompt = build_policy_prompt(_order(), _request(), _policy())
    for needle in ["2026-07-01", "2026-07-10", "30 days", "unworn", "Jacket", "2026.1"]:
        assert needle in prompt


def test_prompt_flags_item_not_on_order():
    """A SKU not present on the order is called out as a concern, not silently dropped."""
    prompt = build_policy_prompt(_order(), _request(sku="GHOST"), _policy())
    assert "not found on order" in prompt


def test_parse_reply_from_model_instance():
    reply = PolicyReply(eligible=True, confidence=0.8, reasons=["within window"])
    assert parse_policy_reply(reply).confidence == 0.8


def test_parse_reply_from_dict():
    parsed = parse_policy_reply(
        {"eligible": False, "confidence": 0.4, "reasons": ["final sale"]}
    )
    assert parsed.eligible is False


def test_parse_reply_rejects_out_of_range_confidence():
    with pytest.raises(Exception):  # pydantic.ValidationError
        parse_policy_reply({"eligible": True, "confidence": 2.0, "reasons": []})
