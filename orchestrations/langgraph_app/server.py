# ============================================================================
# orchestrations/langgraph_app/server.py — HTTP entrypoint for Container Apps
# ----------------------------------------------------------------------------
# WHAT THIS IS  (and why it exists)
#   Day 4's app is a BATCH script: main() loops the 60 synthetic requests and
#   exits. But Azure Container Apps ingress needs a long-lived process LISTENING on
#   a port (`--ingress external --target-port 8080`). This module is that listener:
#   a tiny FastAPI app exposing two routes —
#       GET  /health   -> liveness/readiness probe target (returns 200)
#       POST /returns  -> run ONE ReturnRequest through the graph -> Determination
#   It reuses the exact same `build_graph(provider)` + `run_one(...)` the batch path
#   uses, so the deployed agent and the local batch make identical decisions; only
#   the way requests arrive differs (HTTP vs. a loop). main()'s batch mode is kept
#   for local parity.
#
# WHY FastAPI (not stdlib http.server)
#   FastAPI validates the request body straight into our `ReturnRequest` Pydantic
#   model and serializes the `Determination` back to JSON automatically — no manual
#   parse/validate boilerplate — and gives interactive docs at /docs. It keeps this
#   file almost pure wiring, matching the teaching-artifact goal.
#     FastAPI: https://fastapi.tiangolo.com/   Uvicorn (ASGI server): https://www.uvicorn.org/
#
# RUN IT
#   local (stub):  RETURNS_MOCK_LLM=1 uvicorn langgraph_app.server:app --port 8080
#   in the image:  see Dockerfile.langgraph CMD (uvicorn on 0.0.0.0:8080)
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

import os
import threading

from fastapi import FastAPI

import core.audit as audit
from core.domain import Determination, ReturnRequest

from langgraph_app import mcp_client
from langgraph_app.graph import build_graph
from langgraph_app.main import _select_provider, run_one

# ---------------------------------------------------------------------------
# Build the graph ONCE at import/startup, not per request.
# ---------------------------------------------------------------------------
# Provider selection reads the environment (see main._select_provider): in the
# deployed container AZURE_OPENAI_* are set, so this is the live Azure OpenAI path.
# Compiling the graph is comparatively expensive, so we do it once and reuse the
# compiled app for every request.
_provider = _select_provider()
_app_graph = build_graph(_provider)

# ---------------------------------------------------------------------------
# CONCURRENCY GOTCHA — why we serialize graph invocations with a lock.
# ---------------------------------------------------------------------------
# mcp_client drives its two MCP subprocesses through ONE shared asyncio event loop
# via `loop.run_until_complete(...)` (see mcp_client.py). That loop is NOT safe to
# drive from two threads at once, and FastAPI runs sync (`def`) endpoints in a
# threadpool — so two in-flight /returns calls could collide on the loop. We take a
# process-wide lock around run_one so requests are handled one-at-a-time. That's
# fine for a Day-5 smoke test; the "real production" variant (3 Container Apps over
# HTTP MCP transport, per DECISIONS.md) removes this single-loop constraint.
_graph_lock = threading.Lock()


def _install_audit_sink() -> None:
    """Wire the Azure Table Storage audit sink IF a storage connection is provided.

    Reads AZURE_STORAGE_CONNECTION_STRING (a Container Apps secret in the deploy).
    When unset (local dev / tests) we install nothing and core just logs the event.
    Importing the adapter is deferred to here so a missing azure SDK never breaks a
    local `RETURNS_MOCK_LLM=1` run of this server.
    """
    conn = os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
    if not conn:
        print("[audit] no AZURE_STORAGE_CONNECTION_STRING — audit events log-only")
        return
    from langgraph_app.azure_audit import AzureTableAuditSink

    table = os.environ.get("AZURE_AUDIT_TABLE", "determinations")
    sink = AzureTableAuditSink.from_connection_string(conn, table_name=table)
    audit.set_audit_sink(sink.write)
    print(f"[audit] persisting determinations to Azure Table '{table}'")


# The FastAPI application object uvicorn serves (`langgraph_app.server:app`).
app = FastAPI(title="Returns Agent — LangGraph on Azure", version="0.1.0")


@app.on_event("startup")
def _startup() -> None:
    """Startup hook: install the audit sink after the process is up."""
    _install_audit_sink()


@app.on_event("shutdown")
def _shutdown() -> None:
    """Shutdown hook: tear down the two MCP server subprocesses cleanly."""
    mcp_client.shutdown()


@app.get("/health")
def health() -> dict:
    """Liveness/readiness probe. Cheap and dependency-free — just proves we're up."""
    return {"status": "ok"}


@app.post("/returns")
def returns(request: ReturnRequest) -> Determination:
    """Run one return request through the graph and return its Determination.

    FastAPI parses the JSON body into a `ReturnRequest` (validation for free) and
    serializes the returned `Determination` back to JSON. The heavy lifting is the
    same `run_one` the batch path uses, so HTTP and batch decisions are identical.
    """
    with _graph_lock:  # serialize: mcp_client's single event loop isn't concurrent-safe
        # run_one returns the outcome string but also leaves the full Determination
        # in the graph state; re-fetch it so the API returns the rich object.
        config = {"configurable": {"thread_id": request.request_id}}
        run_one(_app_graph, request)
        return _app_graph.get_state(config).values["determination"]
