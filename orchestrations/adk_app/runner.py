# ============================================================================
# orchestrations/adk_app/runner.py — execute one pipeline through ADK's Runner
# ----------------------------------------------------------------------------
# WHY A SEPARATE FILE
#   agents.py defines WHAT the pipeline is; this file defines HOW one run is
#   driven. ADK does not execute an agent directly — you hand it to a `Runner`
#   together with a session service, and consume the async event stream it
#   produces. That plumbing is mechanical, unrelated to the returns logic, and
#   would bury agents.py's actual content if inlined there.
#     docs: https://google.github.io/adk-docs/runtime/
#
# THE ASYNC/SYNC BOUNDARY (the one genuinely awkward part of ADK here)
#   ADK's Runner is async-only: `run_async` is an async generator. Our batch
#   runner (main.py) is synchronous, like langgraph_app's and strands_app's, so
#   the frameworks stay comparable and the CLI stays simple. We therefore bridge
#   with `asyncio.run()` per request. That is the honest, boring option; the
#   alternative — making the whole batch async — would change main.py's shape for
#   no benefit, since our requests are processed sequentially by design (each is
#   an independent decision, and running them concurrently would make the cost
#   and latency numbers in Day 10's comparison incomparable).
# ============================================================================
from __future__ import annotations

import asyncio
from types import ModuleType

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from core.domain import Determination, ReturnRequest
from core.providers import LLMProvider

from adk_app import mcp_client
from adk_app.agents import build_pipeline, determination_from_state

APP_NAME = "returns_adk"
USER_ID = "batch"


async def _run_pipeline_async(pipeline, session_service, session_id: str) -> None:
    """Drive one pipeline to completion, discarding the event stream.

    We must CONSUME the generator for the agents to run at all — an async
    generator that is never iterated does nothing. A beginner-facing gotcha: the
    loop body is empty on purpose. Our sub-agents communicate through the closed-
    over `state` dict (see agents.py), not through event content, so there is
    nothing to read out of the events themselves.
    """
    runner = Runner(
        app_name=APP_NAME,
        agent=pipeline,
        session_service=session_service,
    )
    async for _event in runner.run_async(
        user_id=USER_ID,
        session_id=session_id,
        new_message=types.Content(role="user", parts=[types.Part(text="decide")]),
    ):
        pass


def run_return_request(
    request: ReturnRequest,
    provider: LLMProvider,
    *,
    data: ModuleType = mcp_client,
) -> Determination:
    """Run ONE return request through the ADK pipeline to a Determination.

    Args:
        request: the return request to decide.
        provider: a core.providers LLMProvider for the confidence signal.
        data: MCP data-access module (tests inject a fake with the same functions).

    Returns:
        The Determination assembled from the finished pipeline state.
    """
    pipeline, state = build_pipeline(request, provider, data=data)

    async def _go() -> None:
        # A fresh session per request keeps runs independent, mirroring
        # langgraph_app's use of the request id as the checkpointer thread id.
        session_service = InMemorySessionService()
        await session_service.create_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=request.request_id
        )
        await _run_pipeline_async(pipeline, session_service, request.request_id)

    asyncio.run(_go())
    return determination_from_state(state, request)
