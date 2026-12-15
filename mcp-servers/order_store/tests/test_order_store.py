# ============================================================================
# tests/test_order_store.py — the order-store MCP tools behave per DESIGN §3a
# ----------------------------------------------------------------------------
# Two flavors of test:
#   1. IN-PROCESS logic tests: call each tool function directly. FastMCP's
#      `@mcp.tool` registers the tool but returns the original function unchanged,
#      so `server.get_order(...)` runs the plain callable — fast, no protocol
#      round-trip — ideal for asserting SQL/row-mapping behavior.
#   2. OVER-THE-PROTOCOL test: drive the real MCP tool through an in-memory
#      FastMCP `Client(mcp)`. This exercises schema generation + (de)serialization
#      exactly as a client would, WITHOUT spawning a subprocess or a network — the
#      same seam the LangGraph client uses. Proves the tools are actually callable
#      as MCP tools, not just as Python functions.
#
# These tests need the synthetic DB (data/synthetic/returns.db). CI regenerates it
# before running (it is gitignored); locally, run data/generate_synthetic.py once.
#   FastMCP client testing: https://gofastmcp.com/clients/client
# ============================================================================
from __future__ import annotations

import importlib
import sqlite3

import pytest
from order_store import server

from core.domain import CustomerHistory, Order, RefundResult


# ---------------------------------------------------------------------------
# 1. In-process logic tests (call each tool function directly).
# ---------------------------------------------------------------------------
def test_get_order_returns_typed_order_with_items():
    """A known seeded order comes back as an Order with at least one line item."""
    # Pull any real order id from the DB so the test isn't tied to a magic string.
    with server._connect() as conn:
        order_id = conn.execute("SELECT order_id FROM orders LIMIT 1").fetchone()[0]

    order = server.get_order(order_id)
    assert isinstance(order, Order)
    assert order.order_id == order_id
    assert len(order.items) >= 1  # every seeded order has line items


def test_get_order_missing_returns_none():
    """A non-existent order id yields None (caller turns this into a Deny)."""
    assert server.get_order("ORD-DOES-NOT-EXIST") is None


def test_get_customer_history_shape():
    """get_customer_history returns the fraud-scoring input row for a real customer."""
    with server._connect() as conn:
        cid = conn.execute("SELECT customer_id FROM customers LIMIT 1").fetchone()[0]

    hist = server.get_customer_history(cid)
    assert isinstance(hist, CustomerHistory)
    assert hist.customer_id == cid
    assert 0.0 <= hist.return_rate <= 1.0


def test_get_customer_history_missing_returns_none():
    assert server.get_customer_history("CUST-NOPE") is None


def test_create_refund_mints_receipt_without_mutating_db():
    """create_refund returns a receipt and does NOT write a row to the seeded DB.

    The seeded DB is a deterministic fixture; the end-to-end 60-request test
    depends on it not drifting, so the only write tool mints an in-memory receipt
    only. We assert the orders row count is unchanged across the call.
    """
    with server._connect() as conn:
        before = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]

    receipt = server.create_refund(
        order_id="ORD-TEST", amount=40.129, currency="USD", reason="too small"
    )
    assert isinstance(receipt, RefundResult)
    assert receipt.status == "issued"
    assert receipt.refund_id.startswith("REF-")
    assert receipt.amount == 40.13  # rounded to cents

    with server._connect() as conn:
        after = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    assert before == after  # no mutation of the seeded fixture


# ---------------------------------------------------------------------------
# 2. Over-the-protocol test (real MCP call via an in-memory client).
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_order_over_mcp_protocol():
    """Call get_order as a real MCP tool through an in-memory FastMCP client.

    `Client(server.mcp)` uses the in-memory transport — no subprocess, no network,
    but the full MCP request/response + (de)serialization path. `result.data` is
    the tool's return value reconstructed as the declared type.
    """
    from fastmcp import Client  # imported here so the module loads without fastmcp at collection

    with server._connect() as conn:
        order_id = conn.execute("SELECT order_id FROM orders LIMIT 1").fetchone()[0]

    async with Client(server.mcp) as client:
        # list_tools proves the three tools are registered and discoverable.
        names = {t.name for t in await client.list_tools()}
        assert {"get_order", "get_customer_history", "create_refund"} <= names

        result = await client.call_tool("get_order", {"order_id": order_id})
        assert result.data.order_id == order_id


# ---------------------------------------------------------------------------
# Deployment-layout regressions (DECISIONS #35).
# These exist because the Day 7 AWS deploy failed in a way NO local test could
# catch: the container flattens mcp-servers/order_store/ to /var/task/order_store/,
# so the __file__-relative DB path resolved one directory too high — and the DB
# was not in the image at all.
# ---------------------------------------------------------------------------
class TestDatabaseLocation:
    def test_env_var_overrides_the_file_relative_path(self, monkeypatch, tmp_path):
        """The deployment must be able to state the DB path outright.

        The module is reloaded because the path is resolved at import time.
        """
        target = tmp_path / "elsewhere.db"
        monkeypatch.setenv("RETURNS_DB_PATH", str(target))
        importlib.reload(server)
        try:
            assert server._DB_PATH == target
        finally:
            monkeypatch.delenv("RETURNS_DB_PATH")
            importlib.reload(server)

    def test_missing_database_raises_instead_of_creating_an_empty_one(
        self, monkeypatch, tmp_path
    ):
        """A misconfigured path must fail loudly, not deny every customer.

        `sqlite3.connect(path)` CREATES an empty database when the file is
        missing. Every order would then come back "not found" — indistinguishable
        from an order that never existed, and grounds to refuse a refund.
        `mode=rw` makes that impossible.
        """
        missing = tmp_path / "not-there.db"
        monkeypatch.setenv("RETURNS_DB_PATH", str(missing))
        importlib.reload(server)
        try:
            with pytest.raises(sqlite3.OperationalError):
                server._connect()
            assert not missing.exists(), "an empty DB was created — the trap is back"
        finally:
            monkeypatch.delenv("RETURNS_DB_PATH")
            importlib.reload(server)
