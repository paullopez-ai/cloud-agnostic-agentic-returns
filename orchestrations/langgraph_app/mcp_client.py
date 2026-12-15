# ============================================================================
# orchestrations/langgraph_app/mcp_client.py — the LangGraph app's MCP tool client
# ----------------------------------------------------------------------------
# WHAT THIS IS  (and what it replaces)
#   This module is the Day-4 replacement for the deleted Day-3 `data_access.py`
#   bridge. It exposes the SAME function names the graph's nodes already call
#   (get_order, get_customer_history, get_policy, evaluate_policy, create_refund),
#   but instead of reading SQLite directly, each call now goes OUT to one of the
#   two MCP servers over the Model Context Protocol. Because the names/signatures
#   match the bridge, `build_graph(provider, data=mcp_client)` is a drop-in swap
#   and `nodes.py` did NOT change — the whole point of shaping the Day-3 call sites
#   like MCP calls.
#
# TRANSPORT: subprocess stdio
#   Each server is launched as a CHILD PROCESS (`python -m order_store.main` /
#   `policy_store.main`) and we talk JSON-RPC over its stdin/stdout — the standard
#   way an MCP client runs a local server. We spawn with `sys.executable` so the
#   child uses THIS venv's interpreter (where the server packages are installed
#   editable), which means the spawn works regardless of the current directory.
#   FastMCP's StdioTransport keeps the subprocess alive across calls
#   (`keep_alive=True` by default), so all 60 requests reuse the same two server
#   processes rather than paying a spawn per call.
#     FastMCP transports: https://gofastmcp.com/clients/transports
#     MCP stdio:          https://modelcontextprotocol.io/docs/concepts/transports
#
# SYNC over ASYNC (and why we keep ONE persistent session)
#   The MCP client API is async, but LangGraph nodes call these functions
#   synchronously (`data.get_order(...)`). So we keep a single long-lived asyncio
#   event loop and, on first use, OPEN each client session once and leave it open.
#   Every tool call is then driven with `loop.run_until_complete(...)` on that same
#   loop against the already-open session.
#
#   WHY NOT `asyncio.run(...)` per call: `asyncio.run` creates and tears down a new
#   loop each time, and re-entering `async with client:` per call re-runs the MCP
#   *initialize* handshake — hundreds of handshakes across a 60-request batch (that
#   made the end-to-end run take minutes). One persistent session pays the
#   handshake once per server. GOTCHA: `run_until_complete` must NOT be called from
#   a thread that already has a running loop; the synchronous LangGraph `.invoke`
#   path satisfies that (nodes run with no active loop).
#
# WHY re-validate results into core types (and the "result" wrapper gotcha)
#   We read `call_tool(...).structured_content` — the raw JSON dict — and pass it
#   through the matching `core.domain` model's `model_validate`, so downstream code
#   always sees the exact same Pydantic types it saw with the Day-3 bridge (no
#   behavioral drift). GOTCHA: FastMCP wraps the output of a tool whose return type
#   is NOT a plain object (e.g. `Order | None`) under a single `{"result": ...}`
#   key, while a tool returning a plain model (e.g. `RefundResult`) yields the
#   model's dict directly. So the Optional wrappers below unwrap `["result"]`
#   (which is `None` for a missing row -> fail-safe Deny upstream), and the
#   object wrappers validate the dict as-is. We deliberately do NOT use `.data`:
#   on this FastMCP version it hands back a dynamically generated model type that
#   our `core` model's `model_validate` rejects.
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

# Repo root is three levels up (orchestrations/langgraph_app/mcp_client.py).
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DB_PATH = _REPO_ROOT / "data" / "synthetic" / "returns.db"


# ---------------------------------------------------------------------------
# One persistent client per server. StdioTransport spawns the server with THIS
# interpreter (`sys.executable`) so the child resolves the installed package.
# ---------------------------------------------------------------------------
# --- Environment for the spawned servers -------------------------------------
# MUST be passed explicitly. The MCP stdio transport does NOT inherit the parent
# environment — it builds a SANITIZED one with only a small safe subset. That is
# a sound default for a protocol that launches third-party servers, and it broke
# the Day 7 AWS deploy silently: the container sets RETURNS_DB_PATH so the servers
# can find the database in the image's flattened layout, the children never saw
# it, fell back to their `__file__`-relative guess, and every lookup failed in
# production while passing every local test. Locally the fallback happens to be
# right, which is exactly why this stayed hidden. See DECISIONS #35 and the
# fuller note in strands_app/mcp_client.py.
_SERVER_ENV = dict(os.environ)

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

# The single reused event loop and the "have we opened the sessions yet?" flag.
# Created eagerly (cheap); the sessions/subprocesses are opened lazily on first call.
_loop = asyncio.new_event_loop()
_session_open = False


def _ensure_sessions() -> None:
    """Open both client sessions once (spawns the two server subprocesses).

    Idempotent: after the first call the sessions stay open for the process
    lifetime and every tool call reuses them. `__aenter__` performs the MCP
    initialize handshake — doing it once here (not per call) is the whole point.
    """
    global _session_open
    if _session_open:
        return
    _loop.run_until_complete(_order_client.__aenter__())
    _loop.run_until_complete(_policy_client.__aenter__())
    _session_open = True


def _call(client: Client, tool: str, arguments: dict):
    """Synchronous wrapper: run one tool call on the persistent session/loop.

    Returns the tool's `structured_content` dict. Opens the sessions on first use.
    """
    _ensure_sessions()

    async def _run():
        result = await client.call_tool(tool, arguments)
        return result.structured_content

    return _loop.run_until_complete(_run())


# ---------------------------------------------------------------------------
# order-store tool wrappers (same names the nodes call).
# ---------------------------------------------------------------------------
def get_order(order_id: str) -> Order | None:
    """MCP get_order: fetch an order via the order-store server, or None."""
    sc = _call(_order_client, "get_order", {"order_id": order_id})
    raw = sc["result"]  # Optional return -> wrapped; None means "no such order"
    return Order.model_validate(raw) if raw is not None else None


def get_customer_history(customer_id: str) -> CustomerHistory | None:
    """MCP get_customer_history: fraud-scoring inputs via order-store, or None."""
    sc = _call(_order_client, "get_customer_history", {"customer_id": customer_id})
    raw = sc["result"]
    return CustomerHistory.model_validate(raw) if raw is not None else None


def create_refund(
    order_id: str, amount: float, currency: str, reason: str
) -> RefundResult:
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

    Nested Pydantic inputs are sent as JSON dicts (`model_dump(mode="json")`); the
    server rebuilds them from its type hints. NOTE the server's parameter is named
    `return_request` (per DESIGN §3b), so the argument key must match exactly.
    """
    sc = _call(
        _policy_client,
        "evaluate_policy",
        {
            "order": order.model_dump(mode="json"),
            "return_request": request.model_dump(mode="json"),
        },
    )
    return PolicyEvaluation.model_validate(sc)  # plain object return -> unwrapped dict


def shutdown() -> None:
    """Close both persistent sessions (terminating the server subprocesses).

    Exits the client contexts we opened in `_ensure_sessions`, then closes the
    loop. Idempotent and safe to call even if no tool was ever invoked (no session
    was opened). Always call this at end of run so we never leak child processes.
    """
    global _session_open
    if _session_open:
        # __aexit__ mirrors the __aenter__ we did at open time; order is not
        # important here since the two servers are independent.
        _loop.run_until_complete(_policy_client.__aexit__(None, None, None))
        _loop.run_until_complete(_order_client.__aexit__(None, None, None))
        _session_open = False
    # NOTE: we deliberately do NOT `_loop.close()` here. FastMCP's StdioTransport
    # has a `__del__` that signals an anyio event on this loop during garbage
    # collection at interpreter shutdown; closing the loop now makes that raise a
    # noisy "Event loop is closed" RuntimeError. Leaving the (now idle) loop open
    # is harmless — the interpreter reclaims it on exit — and keeps shutdown quiet.


# ---------------------------------------------------------------------------
# Intake source (NOT an MCP tool).
# ----------------------------------------------------------------------------
# The 60 synthetic return_requests are the graph's INPUT stream, not a tool the
# agent calls mid-determination — so they are deliberately not part of the MCP
# contract. main.py needs a way to load them; the Day-3 bridge exposed this same
# helper. It reads the seeded DB directly (stdlib sqlite3, no cloud/framework dep).
# On later days the real run streams requests from an intake API instead.
# ---------------------------------------------------------------------------
def iter_return_requests() -> list[ReturnRequest]:
    """Load all synthetic return requests (the 60-case local dataset)."""
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM return_requests ORDER BY request_id"
        ).fetchall()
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
            label=r["label"],  # synthetic ground-truth tag; used by evals, not routing
        )
        for r in rows
    ]
