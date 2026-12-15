# ============================================================================
# tests/test_policy_store.py — the policy-store MCP tools behave per DESIGN §3b
# ----------------------------------------------------------------------------
# Same two flavors as the order-store suite:
#   1. IN-PROCESS logic tests calling each tool function directly — assert window
#      math + the hard-block / discretionary verdict, the deterministic rules that
#      must never be overridden by a confident model.
#   2. OVER-THE-PROTOCOL test via an in-memory FastMCP `Client(mcp)` — proves the
#      tools are callable as real MCP tools (schema + serialization), including a
#      tool whose inputs are nested Pydantic models (evaluate_policy).
#
# Needs the synthetic DB (regenerated in CI; run data/generate_synthetic.py once
# locally).  FastMCP client testing: https://gofastmcp.com/clients/client
# ============================================================================
from __future__ import annotations

from datetime import date

import pytest

from core.domain import (
    Order,
    OrderItem,
    Policy,
    PolicyEvaluation,
    ReturnRequest,
    WindowResult,
)
from policy_store import server


# --- Small builders so each test states exactly the world it needs -----------
def _order(order_date: date, sku: str = "SKU-1", category: str = "apparel") -> Order:
    return Order(
        order_id="ORD-1", customer_id="CUST-1", order_date=order_date,
        items=[OrderItem(sku=sku, category=category, name="Shirt", qty=1, unit_price=40.0)],
        total=40.0, currency="USD", status="delivered",
    )


def _request(category: str, request_date: date, sku: str = "SKU-1") -> ReturnRequest:
    return ReturnRequest(
        request_id="RET-1", order_id="ORD-1", customer_id="CUST-1", item_sku=sku,
        category=category, reason="too small", request_date=request_date, label="clean",
    )


def _a_category_with(*, final_sale: bool) -> str:
    """Return a real category name from the seeded policies with the given final_sale flag."""
    with server._connect() as conn:
        row = conn.execute(
            "SELECT category FROM policies WHERE final_sale = ? LIMIT 1",
            (1 if final_sale else 0,),
        ).fetchone()
    assert row is not None, "seed data should contain both final-sale and returnable policies"
    return row[0]


# ---------------------------------------------------------------------------
# 1. In-process logic tests.
# ---------------------------------------------------------------------------
def test_get_policy_shape_and_missing():
    cat = _a_category_with(final_sale=False)
    policy = server.get_policy(cat)
    assert isinstance(policy, Policy)
    assert policy.window_days >= 0
    assert server.get_policy("no-such-category") is None


def test_check_return_window_inside_and_closed():
    cat = _a_category_with(final_sale=False)
    window_days = server.get_policy(cat).window_days

    # Requested the day after the order => comfortably inside the window.
    inside = server.check_return_window(date(2026, 7, 1), date(2026, 7, 2), cat)
    assert isinstance(inside, WindowResult)
    assert inside.within_window is True

    # Requested well past the window => closed, days_remaining negative.
    # Build a genuinely-late request: order_date + (window_days + 10) days elapsed.
    from datetime import timedelta
    late_request = date(2026, 1, 1) + timedelta(days=window_days + 10)
    closed = server.check_return_window(date(2026, 1, 1), late_request, cat)
    assert closed.within_window is False
    assert closed.days_remaining < 0


def test_evaluate_policy_final_sale_is_hard_block():
    cat = _a_category_with(final_sale=True)
    order = _order(date(2026, 7, 1), category=cat)
    req = _request(cat, date(2026, 7, 2))
    verdict = server.evaluate_policy(order, req)
    assert isinstance(verdict, PolicyEvaluation)
    assert verdict.hard_block is True
    assert verdict.eligible is False
    assert verdict.refund_amount is None


def test_evaluate_policy_window_closed_is_hard_block():
    from datetime import timedelta
    cat = _a_category_with(final_sale=False)
    window_days = server.get_policy(cat).window_days
    order_date = date(2026, 1, 1)
    order = _order(order_date, category=cat)
    req = _request(cat, order_date + timedelta(days=window_days + 5))  # too late
    verdict = server.evaluate_policy(order, req)
    assert verdict.hard_block is True
    assert verdict.eligible is False


def test_evaluate_policy_discretionary_computes_refund_math():
    cat = _a_category_with(final_sale=False)
    order = _order(date(2026, 7, 1), category=cat)
    req = _request(cat, date(2026, 7, 2))  # inside window
    verdict = server.evaluate_policy(order, req)
    assert verdict.hard_block is False
    assert verdict.discretionary is True
    # item value 40.0; refund = value - restocking fee, both rounded to cents.
    policy = server.get_policy(cat)
    expected_fee = round(40.0 * policy.restocking_fee_pct, 2)
    assert verdict.restocking_fee == expected_fee
    assert verdict.refund_amount == round(40.0 - expected_fee, 2)


def test_evaluate_policy_unknown_category_fails_safe():
    order = _order(date(2026, 7, 1), category="mystery")
    req = _request("mystery", date(2026, 7, 2))
    verdict = server.evaluate_policy(order, req)
    assert verdict.hard_block is True  # no policy => deny, never auto-approve
    assert verdict.eligible is False


# ---------------------------------------------------------------------------
# 2. Over-the-protocol test (nested-model inputs through a real MCP client).
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_evaluate_policy_over_mcp_protocol():
    from fastmcp import Client

    cat = _a_category_with(final_sale=False)
    order = _order(date(2026, 7, 1), category=cat)
    req = _request(cat, date(2026, 7, 2))

    async with Client(server.mcp) as client:
        names = {t.name for t in await client.list_tools()}
        assert {"get_policy", "check_return_window", "evaluate_policy"} <= names

        # Nested Pydantic models are passed as plain dicts over the wire; FastMCP
        # rebuilds them from the tool's type hints (Order / ReturnRequest).
        result = await client.call_tool(
            "evaluate_policy",
            {"order": order.model_dump(mode="json"),
             "return_request": req.model_dump(mode="json")},
        )
        assert result.data.discretionary is True
