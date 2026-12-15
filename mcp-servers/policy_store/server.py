# ============================================================================
# mcp-servers/policy_store/server.py — the "policy-store" MCP server
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   A Model Context Protocol (MCP) server that owns return-policy rules and the
#   deterministic eligibility verdict. It exposes three tools (design/DESIGN.md
#   §3b): get_policy, check_return_window, evaluate_policy. Every orchestration
#   reaches policy rules ONLY through these tools — tool logic in exactly one
#   place (CLAUDE.md: "always go through MCP; never duplicate tool logic").
#
#   This file replaces the Day-3 `data_access.py` bridge's policy-store half. The
#   window math and hard-block/discretionary logic below are the SAME rules, moved
#   here unchanged in behavior; the bridge is deleted once LangGraph talks to MCP.
#
# WHY the deterministic verdict lives in a TOOL (not in core/, not in a node)
#   `evaluate_policy` is the NON-negotiable half of a determination — final-sale
#   and window-closed are hard denials that must never be overridden by a
#   confident model. Keeping it behind the policy-store tool means every framework
#   gets the identical rule engine, and the LLM confidence step only ever sees
#   cases the rules already marked `discretionary` (a judgement call).
#
# WHY read the SQLite `policies` table (not the markdown policy docs)
#   data/synthetic/returns.db has a structured `policies` table — ideal for the
#   deterministic window/fee math here. The markdown docs under
#   data/synthetic/policies/ are for a possible future semantic search; typed rows
#   are what deterministic logic wants.
#     FastMCP docs: https://gofastmcp.com/   ·   MCP spec: https://modelcontextprotocol.io/
#     sqlite3 docs: https://docs.python.org/3/library/sqlite3.html
# ============================================================================
from __future__ import annotations  # annotations-as-strings (PEP 563); see core/domain.py

import json
import os
import sqlite3
from datetime import date
from pathlib import Path

from fastmcp import FastMCP

from core.domain import (
    Order,
    Policy,
    PolicyEvaluation,
    ReturnRequest,
    WindowResult,
)

# --- Locate the synthetic DB --------------------------------------------------
# Repo root is three levels up from this file (mcp-servers/policy_store/server.py)
# — but ONLY in the repo. The Lambda image flattens this to /var/task/policy_store/,
# one level shallower, so parents[2] lands on /var and every policy lookup fails in
# production while passing every local test. `RETURNS_DB_PATH` lets the deployment
# state the location outright. Identical reasoning to order_store; see DECISIONS #35.
_ENV_DB_PATH = os.environ.get("RETURNS_DB_PATH")
if _ENV_DB_PATH:
    _DB_PATH = Path(_ENV_DB_PATH)
else:
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    _DB_PATH = _REPO_ROOT / "data" / "synthetic" / "returns.db"

mcp = FastMCP(name="policy-store")


def _connect() -> sqlite3.Connection:
    """Fresh read-only-ish connection per call with name-based row access.

    New connection per call for thread-safety (sqlite3 connections aren't meant to
    be shared across threads); `row_factory = sqlite3.Row` enables `row["col"]`.

    `mode=rw` opens an EXISTING database only. A bare path would silently CREATE
    an empty one if the file were missing, and every policy lookup would then
    return "no policy" — which this system treats as grounds to refuse a refund.
    A misconfiguration must raise, not quietly deny customers. See order_store's
    `_connect` for the full note.
      https://docs.python.org/3/library/sqlite3.html#sqlite3-uri-tricks
    """
    conn = sqlite3.connect(f"file:{_DB_PATH}?mode=rw", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Tool 4: get_policy (DESIGN §3b #4)
# ---------------------------------------------------------------------------
@mcp.tool
def get_policy(category: str) -> Policy | None:
    """Fetch the typed policy row for a product category, or None if none exists."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM policies WHERE category = ?", (category,)
        ).fetchone()
    if row is None:
        return None
    return Policy(
        category=row["category"],
        window_days=row["window_days"],
        restocking_fee_pct=row["restocking_fee_pct"],
        # SQLite has no bool type — it stores 0/1 as INTEGER. `bool(...)` converts
        # back; comparing the raw int (e.g. `if row["final_sale"]`) would work but
        # bury the type, so we convert explicitly.
        final_sale=bool(row["final_sale"]),
        # `conditions` is stored as a JSON array string; parse it back to list[str].
        conditions=json.loads(row["conditions"]),
        version=row["version"],
    )


# ---------------------------------------------------------------------------
# Tool 5: check_return_window (DESIGN §3b #5)
# ---------------------------------------------------------------------------
@mcp.tool
def check_return_window(
    order_date: date, request_date: date, category: str
) -> WindowResult:
    """Is the request inside the category's return window? Pure date math.

    `days_remaining` goes negative once the window has closed, which the caller
    can surface verbatim in a denial reason.
    """
    # NOTE: FastMCP's `@mcp.tool` REGISTERS the function as a tool but returns the
    # ORIGINAL function unchanged, so `get_policy` here is still a plain callable —
    # one tool can reuse another's logic in-process by calling it directly, no
    # protocol round-trip. (In some FastMCP versions the decorator returns a Tool
    # wrapper and you'd use `get_policy.fn(...)`; on 3.x it's the bare function.)
    policy = get_policy(category)
    window_days = policy.window_days if policy is not None else 0
    days_elapsed = (request_date - order_date).days
    days_remaining = window_days - days_elapsed
    return WindowResult(
        within_window=days_elapsed <= window_days and window_days > 0,
        days_elapsed=days_elapsed,
        window_days=window_days,
        days_remaining=days_remaining,
    )


# ---------------------------------------------------------------------------
# Tool 6: evaluate_policy (DESIGN §3b #6) — the eligibility verdict CheckPolicy routes on
# ---------------------------------------------------------------------------
@mcp.tool
def evaluate_policy(order: Order, return_request: ReturnRequest) -> PolicyEvaluation:
    """Deterministic eligibility verdict: hard block, or discretionary + refund math.

    The NON-negotiable rules that need no model and no confidence:
      * final-sale category  -> hard block (never returnable)
      * return window closed  -> hard block (too late)
      * no policy on file     -> hard block (fail safe: can't justify a refund)
    Anything passing all three is `discretionary=True` — allowable on the facts but
    a judgement call — which is exactly what feeds the downstream LLM confidence
    step (design/DESIGN.md §3 contract notes).

    `hard_block=True` drives the CheckPolicy -> Deny edge WITHOUT consulting
    confidence, so a final-sale item can never be auto-approved by a confident model.
    """
    policy = get_policy(return_request.category)  # in-process call; see check_return_window note
    reasons: list[str] = []

    # No policy for the category => cannot justify a refund => hard block (deny),
    # never auto-approve. Unknown policy fails safe.
    if policy is None:
        return PolicyEvaluation(
            eligible=False,
            reasons=[f"no policy on file for category '{return_request.category}'"],
            hard_block=True,
            discretionary=False,
            refund_amount=None,
            restocking_fee=None,
        )

    window = check_return_window(
        order.order_date, return_request.request_date, return_request.category
    )

    # --- The two hard blocks -------------------------------------------------
    hard_block = False
    if policy.final_sale:
        hard_block = True
        reasons.append(f"'{policy.category}' is final sale — no returns")
    if not window.within_window:
        hard_block = True
        reasons.append(
            f"return window closed ({window.days_elapsed} days elapsed of "
            f"{window.window_days}-day window)"
        )

    if hard_block:
        return PolicyEvaluation(
            eligible=False,
            reasons=reasons,
            hard_block=True,
            discretionary=False,
            refund_amount=None,
            restocking_fee=None,
        )

    # --- Discretionary path: eligible on the facts, refund math computed ------
    # Value the SPECIFIC returned line (unit_price * qty), not the whole order.
    item = next((i for i in order.items if i.sku == return_request.item_sku), None)
    item_value = (item.unit_price * item.qty) if item is not None else 0.0
    restocking_fee = round(item_value * policy.restocking_fee_pct, 2)
    refund_amount = round(item_value - restocking_fee, 2)
    reasons.append(
        f"within {policy.window_days}-day window; "
        f"restocking fee {policy.restocking_fee_pct:.0%}"
    )
    return PolicyEvaluation(
        eligible=True,
        reasons=reasons,
        hard_block=False,
        discretionary=True,   # allowable but a judgement call -> feeds confidence
        refund_amount=refund_amount,
        restocking_fee=restocking_fee,
    )
