# ============================================================================
# orchestrations/strands_app/mcp_client.py — the Strands app's MCP tool client
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   Reaches the SAME two MCP servers (order-store, policy-store) the LangGraph
#   app uses — CLAUDE.md forbids duplicating tool logic per orchestration, so
#   both apps go through the identical MCP tool contract (design/DESIGN.md §3).
#   This file exposes plain Python functions (get_order, get_customer_history,
#   get_policy, evaluate_policy, create_refund, iter_return_requests) that the
#   Strands @tool wrappers in tools.py call.
#
# WHY MIRRORED, NOT STRANDS' NATIVE MCPClient (a Day-6 decision, see DECISIONS.md)
#   Strands ships `strands.tools.mcp.MCPClient`, which can auto-register an MCP
#   server's tools directly onto an Agent via `client.list_tools_sync()`. That's
#   attractive, but it hands the RAW MCP tools straight to the model — e.g. the
#   model could call `create_refund` with an amount it invented, with no
#   deterministic guardrail in between. Day 6's whole thesis is "buy back the
#   guarantee a graph gives for free" (see agent.py's system prompt + the
#   route()-tool + audit-invariant compensation); routing raw MCP tools to the
#   model directly would undercut that story. So we mirror the langgraph_app
#   pattern instead: THIS module is a plain synchronous Python client (same
#   subprocess-stdio transport, same persistent-session trick), and tools.py
#   wraps each call behind a THIN, deterministic @tool — the model never talks
#   to MCP directly. Mirroring also de-risks the SDK-integration timebox
#   since this transport is already proven working code.
#
# The transport/session/type-revalidation mechanics below are copied verbatim
# from orchestrations/langgraph_app/mcp_client.py — see that file's header for
# the full explanation of each design point (subprocess stdio spawn via
# `sys.executable`, one persistent event loop + open session per server so a
# 60-request batch pays the MCP `initialize` handshake once not 60 times, and
# the `["result"]`-unwrap gotcha for FastMCP's Optional-return wrapping). We
# repeat the mechanics here (not import them) because each orchestration
# installs into its OWN `uv` venv and must not depend on a sibling app's
# package (CLAUDE.md: "each orchestration subfolder installs into its own
# virtualenv").
#   FastMCP transports: https://gofastmcp.com/clients/transports
#   MCP stdio:          https://modelcontextprotocol.io/docs/concepts/transports
# ============================================================================
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from core.domain import (
    CustomerHistory,
    Order,
    Policy,
    PolicyEvaluation,
    RefundResult,
    ReturnRequest,
)

# Repo root is three levels up (orchestrations/strands_app/mcp_client.py).
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DB_PATH = _REPO_ROOT / "data" / "synthetic" / "returns.db"

# --- Environment for the spawned servers -------------------------------------
# MUST be passed explicitly. The MCP stdio transport does NOT inherit the parent
# process environment — it builds a SANITIZED one containing only a small safe
# subset (PATH, HOME, and similar). That is a sensible security default for a
# protocol designed to launch third-party servers, and it silently broke our AWS
# deploy: the Lambda sets RETURNS_DB_PATH so the servers can find the database in
# the container's flattened layout, the child processes never saw it, fell back
# to their `__file__`-relative guess, resolved to /var, and every order lookup
# failed in production. Verified directly: a child spawned without this printed
# `RETURNS_DB_PATH: None`. See DECISIONS #35.
#
# We forward the full environment because both servers are OUR code running in
# OUR container — this is ordinary subprocess inheritance, restored. No secret is
# introduced here: on AWS the credential is the Lambda execution role, not an env
# var (CLAUDE.md forbids secrets in env), so there is nothing sensitive to leak
# into a child that could not already read the role.
#   https://modelcontextprotocol.io/docs/concepts/transports
_SERVER_ENV = dict(os.environ)

# One persistent client per server, spawned with THIS interpreter so the child
# resolves the editable-installed server packages regardless of cwd.
_order_client = Client(
    StdioTransport(
        command=sys.executable, args=["-m", "order_store.main"], env=_SERVER_ENV
    )
)
_policy_client = Client(
    StdioTransport(
        command=sys.executable, args=["-m", "policy_store.main"], env=_SERVER_ENV
    )
)

# Single reused event loop; sessions are opened lazily on first tool call.
_loop = asyncio.new_event_loop()
_session_open = False


def _ensure_sessions() -> None:
    """Open both client sessions once (spawns the two server subprocesses)."""
    global _session_open
    if _session_open:
        return
    _loop.run_until_complete(_order_client.__aenter__())
    _loop.run_until_complete(_policy_client.__aenter__())
    _session_open = True


def _call(client: Client, tool: str, arguments: dict):
    """Synchronous wrapper: run one tool call on the persistent session/loop."""
    _ensure_sessions()

    async def _run():
        result = await client.call_tool(tool, arguments)
        return result.structured_content

    return _loop.run_until_complete(_run())


# ---------------------------------------------------------------------------
# order-store tool wrappers.
# ---------------------------------------------------------------------------
def get_order(order_id: str) -> Order | None:
    """MCP get_order: fetch an order via the order-store server, or None."""
    sc = _call(_order_client, "get_order", {"order_id": order_id})
    raw = sc["result"]  # Optional return -> FastMCP wraps it under "result"
    return Order.model_validate(raw) if raw is not None else None


def get_customer_history(customer_id: str) -> CustomerHistory | None:
    """MCP get_customer_history: fraud-scoring inputs via order-store, or None."""
    sc = _call(_order_client, "get_customer_history", {"customer_id": customer_id})
    raw = sc["result"]
    return CustomerHistory.model_validate(raw) if raw is not None else None


def create_refund(order_id: str, amount: float, currency: str, reason: str) -> RefundResult:
    """MCP create_refund: the single WRITE, via the order-store server."""
    sc = _call(
        _order_client,
        "create_refund",
        {"order_id": order_id, "amount": amount, "currency": currency, "reason": reason},
    )
    return RefundResult.model_validate(sc)  # plain object return -> unwrapped dict


# ---------------------------------------------------------------------------
# policy-store tool wrappers.
# ---------------------------------------------------------------------------
def get_policy(category: str) -> Policy | None:
    """MCP get_policy: the typed category policy via policy-store, or None."""
    sc = _call(_policy_client, "get_policy", {"category": category})
    raw = sc["result"]
    return Policy.model_validate(raw) if raw is not None else None


def evaluate_policy(order: Order, request: ReturnRequest) -> PolicyEvaluation:
    """MCP evaluate_policy: the deterministic eligibility verdict, via policy-store.

    NOTE the server's parameter is named `return_request` (design/DESIGN.md §3b),
    so the argument key must match exactly.
    """
    sc = _call(
        _policy_client,
        "evaluate_policy",
        {
            "order": order.model_dump(mode="json"),
            "return_request": request.model_dump(mode="json"),
        },
    )
    return PolicyEvaluation.model_validate(sc)


def shutdown() -> None:
    """Close both persistent sessions (terminating the server subprocesses).

    Idempotent; always call at end of run so no child process is leaked. We
    deliberately do NOT close the event loop itself — see langgraph_app's
    mcp_client.shutdown() for why (a noisy but harmless __del__ race at
    interpreter shutdown otherwise).
    """
    global _session_open
    if _session_open:
        _loop.run_until_complete(_policy_client.__aexit__(None, None, None))
        _loop.run_until_complete(_order_client.__aexit__(None, None, None))
        _session_open = False


def iter_return_requests() -> list[ReturnRequest]:
    """Load all synthetic return requests (the local dataset), same as langgraph_app.

    Not an MCP tool — this is the batch runner's INPUT stream, read directly
    from the seeded SQLite DB (stdlib sqlite3, no cloud/framework dependency).
    """
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM return_requests ORDER BY request_id").fetchall()
    finally:
        conn.close()
    return [
        ReturnRequest(
            request_id=r["request_id"],
            order_id=r["order_id"],
            customer_id=r["customer_id"],
            item_sku=r["item_sku"],
            category=r["category"],
            reason=r["reason"],
            request_date=date.fromisoformat(r["request_date"]),
            label=r["label"],
        )
        for r in rows
    ]
