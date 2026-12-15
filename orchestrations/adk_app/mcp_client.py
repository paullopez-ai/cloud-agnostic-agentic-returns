# ============================================================================
# orchestrations/adk_app/mcp_client.py — the ADK app's MCP tool client
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   Reaches the SAME two MCP servers (order-store, policy-store) the LangGraph
#   app uses — CLAUDE.md forbids duplicating tool logic per orchestration, so
#   both apps go through the identical MCP tool contract (design/DESIGN.md §3).
#   This file exposes plain Python functions (get_order, get_customer_history,
#   get_policy, evaluate_policy, create_refund, iter_return_requests) that the
#   deterministic sub-agents in agents.py call.
#
# WHY NOT ADK'S NATIVE MCPToolset
#   ADK ships `MCPToolset`, which registers an MCP server's tools directly onto
#   an LlmAgent. We deliberately do not use it, for the same reason Day 6 avoided
#   Strands' native MCPClient: it hands the RAW tools to a model, so nothing
#   stands between the model and `create_refund` with an amount it invented. In
#   this pipeline the MCP calls are made by deterministic sub-agents that a model
#   never drives (see agents.py), which is a stronger guarantee than any prompt.
#   Using the same plain client in all three apps also keeps the frameworks
#   comparable — the data path is identical, so Day 10 measures orchestration
#   differences and not transport differences.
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
import threading
from concurrent import futures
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

# Repo root is three levels up (orchestrations/adk_app/mcp_client.py).
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DB_PATH = _REPO_ROOT / "data" / "synthetic" / "returns.db"

# One persistent client per server, spawned with THIS interpreter so the child
# resolves the editable-installed server packages regardless of cwd.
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

# ---------------------------------------------------------------------------
# THE ONE REAL DIVERGENCE FROM langgraph_app / strands_app's copy of this file.
# ---------------------------------------------------------------------------
# Those two apps are synchronous all the way down, so they can own an event loop
# and drive it with `_loop.run_until_complete(...)` on the main thread. ADK
# cannot: its Runner is async-only, so by the time a sub-agent calls get_order()
# we are ALREADY INSIDE a running event loop on this thread. Calling
# `run_until_complete` there fails hard:
#     RuntimeError: Cannot run the event loop while another loop is running
# (Observed on the first batch run, 2026-08-04 — all 8 requests failed this way.)
#
# The fix is to stop competing for the current thread. We run OUR loop forever on
# a dedicated daemon thread and hand it work with `run_coroutine_threadsafe`,
# which is the supported way to call into a loop from a different thread and
# block for the result. ADK's loop and the MCP loop then never touch: each owns
# its own thread, and the sync/async boundary is crossed exactly once, here.
#   docs: https://docs.python.org/3/library/asyncio-task.html#asyncio.run_coroutine_threadsafe
#         https://docs.python.org/3/library/asyncio-eventloop.html
#
# WHY NOT nest_asyncio (the popular one-line answer): it monkey-patches the
# event loop to allow re-entrancy, which is unsupported by CPython's asyncio and
# has a habit of producing deadlocks under exactly the subprocess-stdio transport
# we use here. A dedicated thread is boring and correct.
#
# `daemon=True` means this thread never blocks interpreter exit — shutdown()
# below is the orderly path, and the daemon flag is the safety net if a caller
# forgets it.
# SECOND TRAP, hit right after fixing the first (2026-08-04): submitting
# `__aenter__` as its own coroutine and later calling tools as separate
# coroutines fails with `McpError: Connection closed`. The reason is anyio, which
# fastmcp uses underneath: an `async with` session owns a TASK GROUP and a cancel
# scope, and those must be entered and exited by the SAME task. Entering in one
# task and calling from another tears the session down as soon as the entering
# task finishes.
#   anyio cancel scopes: https://anyio.readthedocs.io/en/stable/cancellation.html
#
# So the session cannot merely live on this loop — it must live inside ONE
# long-running task. `_session_main` below is that task: it opens both clients
# with `async with`, then serves work items off a queue for the rest of the
# process's life, never exiting the `async with` until shutdown. Every MCP call
# is executed BY that task, satisfying anyio's same-task requirement.
_loop = asyncio.new_event_loop()
_loop_thread = threading.Thread(target=_loop.run_forever, daemon=True, name="mcp-client-loop")
_loop_thread.start()
_session_open = False
_work_q: asyncio.Queue | None = None
_ready = threading.Event()  # set once both sessions are open and serving


async def _session_main() -> None:
    """Own both MCP sessions for the process lifetime and serve queued calls.

    Runs as a single task on the background loop. The `async with` block stays
    open for every request in the batch, so the two server subprocesses pay the
    MCP `initialize` handshake ONCE rather than per request — the same
    persistent-session property langgraph_app gets, preserved across the
    threading change.
    """
    global _work_q
    _work_q = asyncio.Queue()
    async with _order_client, _policy_client:
        _ready.set()
        while True:
            job = await _work_q.get()
            if job is None:  # shutdown sentinel
                return
            make_coro, future = job
            try:
                future.set_result(await make_coro())
            except Exception as exc:  # noqa: BLE001 — marshalled to the caller's thread
                future.set_exception(exc)


def _ensure_sessions() -> None:
    """Start the session task once, and wait until it is serving."""
    global _session_open
    if _session_open:
        return
    asyncio.run_coroutine_threadsafe(_session_main(), _loop)
    # Block until the `async with` is actually open; without this, the first
    # _submit could enqueue work before _work_q exists.
    _ready.wait(timeout=30)
    _session_open = True


def _submit(make_coro):
    """Hand a coroutine FACTORY to the session task and block for its result.

    Takes a zero-argument callable returning a coroutine, not a coroutine
    object — a coroutine must be awaited by the task that will run it, and
    creating it here (on the caller's thread) then awaiting it there is exactly
    the cross-task mistake described above.

    Uses a `concurrent.futures.Future` rather than an asyncio one because the
    result crosses a THREAD boundary; `.result()` blocks this thread and
    re-raises any exception from the session task, so callers see ordinary
    Python errors.
      docs: https://docs.python.org/3/library/concurrent.futures.html
    """
    _ensure_sessions()
    future: futures.Future = futures.Future()
    _loop.call_soon_threadsafe(_work_q.put_nowait, (make_coro, future))
    return future.result()


def _call(client: Client, tool: str, arguments: dict):
    """Synchronous wrapper: run one tool call on the persistent session/loop."""

    async def _run():
        result = await client.call_tool(tool, arguments)
        return result.structured_content

    return _submit(_run)  # note: the FUNCTION, not _run() — see _submit's docstring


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
        # Sentinel tells _session_main to leave its `async with`, which closes
        # both sessions and reaps the two server subprocesses in the same task
        # that opened them (anyio's requirement — see the note above).
        _loop.call_soon_threadsafe(_work_q.put_nowait, None)
        _session_open = False
    # Stop the background loop so the daemon thread can exit cleanly. Scheduled
    # via call_soon_threadsafe because stop() must be invoked FROM the loop's
    # own thread — calling _loop.stop() directly from here is a race.
    _loop.call_soon_threadsafe(_loop.stop)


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
