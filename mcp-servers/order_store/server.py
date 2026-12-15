# ============================================================================
# mcp-servers/order_store/server.py — the "order-store" MCP server
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   A Model Context Protocol (MCP) server that owns the order/customer data of
#   record and the single refund WRITE. It exposes three tools (design/DESIGN.md
#   §3a): get_order, get_customer_history, create_refund. Every orchestration
#   (LangGraph today; Strands/ADK/CrewAI/AutoGen later) reaches this data ONLY
#   through these tools — so the tool logic lives in exactly one place, satisfying
#   CLAUDE.md's "always go through MCP; never duplicate tool logic in an app."
#
#   This file replaces the Day-3 `data_access.py` bridge's order-store half. The
#   SQL and row->domain mapping below are the SAME logic, moved here unchanged in
#   behavior; the bridge is deleted once the LangGraph app talks to this server.
#
# WHY FastMCP
#   FastMCP is the high-level Python framework for MCP servers: you decorate a
#   plain function with `@mcp.tool` and it auto-generates the tool schema from the
#   function's type hints and docstring, and serializes Pydantic return values.
#   That keeps this file almost pure business logic.
#     FastMCP docs: https://gofastmcp.com/
#     MCP spec:     https://modelcontextprotocol.io/
#
# TRANSPORT
#   `mcp.run()` (see order_store/main.py) serves over stdio by default — the
#   standard way an MCP client launches and talks to a local server as a
#   subprocess. The same `mcp` object can also be handed directly to an in-process
#   FastMCP `Client` for tests (no subprocess), which is how our tests below and
#   the LangGraph client exercise it.
#     stdio transport: https://modelcontextprotocol.io/docs/concepts/transports
# ----------------------------------------------------------------------------
# ARCHITECTURE NOTE: sqlite3 is stdlib — no cloud SDK, no orchestration-framework
# import here. This server depends only on `fastmcp` + shared `core` domain types.
#   sqlite3 docs: https://docs.python.org/3/library/sqlite3.html
# ============================================================================
from __future__ import annotations  # annotations-as-strings (PEP 563); see core/domain.py

import os
import sqlite3
import uuid
from datetime import date, datetime
from pathlib import Path

from fastmcp import FastMCP

from core.domain import CustomerHistory, Order, OrderItem, RefundResult

# --- Locate the synthetic DB --------------------------------------------------
# `__file__` is .../mcp-servers/order_store/server.py, so parents[2] is the repo
# root. Resolving from the file (not os.getcwd()) means the server works no matter
# which directory the MCP client launches it from — a common footgun when a script
# assumes it runs from the repo root.
#
# BUT THAT MATH IS LAYOUT-SPECIFIC, and the layout changes when this ships.
# Day 7 (AWS) proved it: the Lambda image flattens `mcp-servers/order_store/` to
# `/var/task/order_store/`, one level shallower, so parents[2] resolved to `/var`
# and every order lookup failed in production while passing every local test.
# `RETURNS_DB_PATH` lets the deployment state the location outright instead of
# depending on a directory shape that only holds in the repo. See DECISIONS #35.
_ENV_DB_PATH = os.environ.get("RETURNS_DB_PATH")
if _ENV_DB_PATH:
    _DB_PATH = Path(_ENV_DB_PATH)
else:
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    _DB_PATH = _REPO_ROOT / "data" / "synthetic" / "returns.db"

# The server instance. `name` is what shows up to clients in tool listings/logs.
mcp = FastMCP(name="order-store")


def _connect() -> sqlite3.Connection:
    """Open a fresh read-mostly connection with dict-like row access.

    A NEW connection per call (rather than one shared module-level connection) is
    deliberate: sqlite3 connections are not safe to share across threads by
    default, and an MCP server may service calls from different threads. Opening
    per call is cheap for this synthetic DB and sidesteps that entirely.

    `row_factory = sqlite3.Row` lets us read columns by name (`row["order_id"]`)
    instead of by fragile positional index — safer and self-documenting.

    GOTCHA WITH A BUSINESS CONSEQUENCE — why `mode=rw` and not a bare path:
    `sqlite3.connect("/some/missing.db")` does NOT fail. It CREATES an empty
    database. If the deployment ever puts the file somewhere we don't expect but
    the parent directory happens to exist, every query would succeed against an
    empty schema and every order would come back "not found" — indistinguishable
    from a customer whose order genuinely doesn't exist, and grounds to refuse a
    refund. The URI form with `mode=rw` opens an EXISTING database only and
    raises `OperationalError` otherwise, so a misconfiguration announces itself
    instead of quietly denying real customers.
      https://docs.python.org/3/library/sqlite3.html#sqlite3-uri-tricks
    """
    conn = sqlite3.connect(f"file:{_DB_PATH}?mode=rw", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# HOW THE `@mcp.tool` DECORATOR WORKS (orientation note)
# ---------------------------------------------------------------------------
# FastMCP is "used" in exactly two places in this file, on purpose — the whole
# point of the framework is to stay OUT of your business logic:
#   1. line ~56:  mcp = FastMCP(name="order-store")   # make the server object
#   2. below:     @mcp.tool  above each function       # register it as a tool
#
# `@mcp.tool` is a decorator: `mcp` is the FastMCP instance, `.tool` is a method
# on it. Placing `@mcp.tool` above a function hands that function to FastMCP,
# which reads its TYPE HINTS (params -> input schema, return -> output schema)
# and DOCSTRING (-> the description clients see), then records it in the server's
# tool registry. There is no FastMCP code INSIDE the function body because there
# doesn't need to be — the decorator does the wiring. The tools run only once
# main.py calls `mcp.run()`, which serves whatever the decorators registered.
#
# Note what is NOT decorated: `_connect()` above has no decorator, so it is a
# plain private helper (leading underscore = internal). FastMCP never sees it and
# no client can call it; the tools just use it as ordinary plumbing.
#
# COMING FROM THE LOW-LEVEL `mcp` SDK? A common point of confusion the first time:
# you do NOT decorate with a bare `@mcp`. In the low-level SDK you register tools
# indirectly — a `@server.list_tools()` handler returns Tool definitions and a
# `@server.call_tool()` dispatcher routes incoming calls by name (one dispatcher
# for all tools). FastMCP collapses that whole dance into a single `@mcp.tool`
# per function. So it is `@mcp.tool` (a method on the instance), never `@mcp`.
#
# VERSION QUIRK (see FastMCP.md): on our FastMCP version `@mcp.tool` returns the
# ORIGINAL plain function unchanged, so a tool can still be called directly by its
# name elsewhere (e.g. policy_store calls `get_policy(category)` with no `.fn`).
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Tool 1: get_order (DESIGN §3a #1)
# ---------------------------------------------------------------------------
@mcp.tool
def get_order(order_id: str) -> Order | None:
    """Fetch a single order (with its line items) by id, or None if not found.

    Args:
        order_id: the order's unique id (e.g. "ORD-01234").

    Returns:
        An `Order` with its `items`, or `None` when the id doesn't exist. The
        caller (ValidateOrder) turns None into a Deny, so a missing order fails
        safe rather than crashing the determination.
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if row is None:
            return None
        item_rows = conn.execute(
            "SELECT sku, category, name, qty, unit_price FROM order_items "
            "WHERE order_id = ?",
            (order_id,),
        ).fetchall()

    items = [
        OrderItem(
            sku=r["sku"],
            category=r["category"],
            name=r["name"],
            qty=r["qty"],
            unit_price=r["unit_price"],
        )
        for r in item_rows
    ]
    return Order(
        order_id=row["order_id"],
        customer_id=row["customer_id"],
        # DB stores dates as ISO strings ("2026-05-28"); date.fromisoformat parses
        # them back into date objects so the domain model stays strongly typed.
        order_date=date.fromisoformat(row["order_date"]),
        items=items,
        total=row["total"],
        currency=row["currency"],
        status=row["status"],
    )


# ---------------------------------------------------------------------------
# Tool 2: get_customer_history (DESIGN §3a #2)
# ---------------------------------------------------------------------------
@mcp.tool
def get_customer_history(customer_id: str) -> CustomerHistory | None:
    """Fetch the customer's return/fraud history row, or None if unknown.

    `return_rate` and `prior_fraud_flags` are the primary inputs to core's
    fraud_score — keeping them behind a tool (not inline in a node) is exactly the
    "always go through MCP" constraint in action.
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM customers WHERE customer_id = ?", (customer_id,)
        ).fetchone()
    if row is None:
        return None
    return CustomerHistory(
        customer_id=row["customer_id"],
        total_orders=row["total_orders"],
        total_returns=row["total_returns"],
        return_rate=row["return_rate"],
        prior_fraud_flags=row["prior_fraud_flags"],
        account_age_days=row["account_age_days"],
    )


# ---------------------------------------------------------------------------
# Tool 3: create_refund (DESIGN §3a #3) — the ONLY state-changing tool
# ---------------------------------------------------------------------------
@mcp.tool
def create_refund(
    order_id: str, amount: float, currency: str, reason: str
) -> RefundResult:
    """Record a refund and return its receipt. THE single write/security boundary.

    Args:
        order_id: the order being refunded.
        amount:   refund amount (already computed by policy; rounded here to cents).
        currency: ISO currency code, carried through from the order.
        reason:   human-readable justification, for the audit trail.

    Returns:
        A `RefundResult` receipt with a freshly minted `refund_id`.

    Day-4 note: we do NOT write a refund row back to the synthetic DB — that DB is
    a fixed, seeded fixture we re-run deterministically (the end-to-end 60-request
    test depends on it not drifting). We mint a receipt object so callers have a
    realistic RefundResult to audit. Concentrating the only mutating tool behind
    this one server is where the deployment days add auth + persistent write.
    """
    return RefundResult(
        refund_id=f"REF-{uuid.uuid4().hex[:10]}",  # unique receipt id
        order_id=order_id,
        amount=round(amount, 2),
        currency=currency,
        status="issued",
        # A plain `datetime.now()` default would be fine HERE (it's a call, not a
        # dataclass field default), but note the recurring repo gotcha: as a
        # Pydantic *field* default you'd need default_factory, else the timestamp
        # freezes at import. See core/domain.py.
        created_at=datetime.now(),
    )
