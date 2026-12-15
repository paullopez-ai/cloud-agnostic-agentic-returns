# ============================================================================
# orchestrations/langgraph_app/main.py — run the LangGraph returns agent locally
# ----------------------------------------------------------------------------
# Launched by `python -m langgraph_app.main` (and by the deploy Dockerfiles later).
# It builds the graph (graph.py), then streams all 60 synthetic return requests
# through it and prints a per-request outcome plus a summary tally — the Day-3
# deliverable: "a working LangGraph agent processing all 60 return requests."
#
# PROVIDER SELECTION (why a stub exists):
#   ScoreConfidence needs an LLM. To let this run offline — no API key, no spend,
#   fully reproducible — we default to a deterministic StubProvider when no
#   Anthropic key is present (or when RETURNS_MOCK_LLM=1). With a real key and
#   RETURNS_MOCK_LLM unset, it uses the actual Anthropic provider from core. The
#   stub is a DEV DOUBLE, not business logic: it fabricates a confidence so the
#   pipeline exercises every routing branch; it does not "judge" anything.
#
# HUMAN-IN-THE-LOOP IN A BATCH:
#   The graph pauses (interrupt_before) at human_review. In an interactive system
#   a person decides; in this batch demo we auto-resume with a simulated decision
#   so all 60 requests reach a terminal. The simulated policy is spelled out below.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

import argparse
import hashlib
import os
from collections import Counter

from pydantic import BaseModel

from core.domain import AuditMeta
from core.policy_engine import PolicyReply
from core.providers import LLMProvider, LLMResult, ProviderConfig, get_provider

from langgraph_app import mcp_client
from langgraph_app.graph import build_graph


# ---------------------------------------------------------------------------
# Offline provider double. Satisfies core.providers.LLMProvider structurally
# (it has a matching `generate`), so the graph accepts it with no special-casing.
# ---------------------------------------------------------------------------
class StubProvider:
    """Deterministic offline stand-in for a real LLM eligibility call.

    Produces a *reproducible* pseudo-confidence by hashing the prompt, so the same
    request always yields the same number and the 60-run exercises the full
    confidence range (auto-approve / human-review / deny bands) without a network
    call. This is NOT a judgement of eligibility — it is a fixture that lets us
    demonstrate the graph end-to-end offline.
    """

    def generate(self, prompt: str, schema: type[BaseModel]) -> LLMResult:
        # Hash -> integer -> float in [0,1]. sha256 is overkill but deterministic
        # and dependency-free; we only need a stable spread, not cryptography.
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        confidence = (int(digest[:8], 16) % 1001) / 1000.0  # 0.000 .. 1.000
        reply = PolicyReply(
            # `eligible` is the model's own flag; ROUTING ignores it (routing uses
            # confidence + fraud_score only), so this is cosmetic for the stub.
            # Deliberately NOT reusing a routing threshold number here.
            eligible=True,
            confidence=confidence,
            reasons=[f"[stub] deterministic confidence {confidence:.2f}"],
            suggested_refund_amount=None,
        )
        # Zero-cost provenance: a stub made no real (paid) call.
        audit = AuditMeta(provider="stub", model="offline-stub")
        return LLMResult(data=reply, audit=audit)


def _select_provider() -> LLMProvider:
    """Choose the LLM provider from the environment — CONFIG, not code.

    Precedence (first match wins):
      1. RETURNS_MOCK_LLM=1        -> offline StubProvider (no network, no spend)
      2. AZURE_OPENAI_* present    -> Azure OpenAI (the Day-5 deployed path)
      3. ANTHROPIC_API_KEY present -> Anthropic (the Day-3/4 local real path)
      4. nothing set               -> offline StubProvider (safe default)

    The Azure branch builds the SAME `core.providers` abstraction the other clouds
    use — there is no Azure-specific provider class here. Swapping Anthropic for
    Azure OpenAI is purely which env vars are set, which is the whole point of the
    provider abstraction: switching clouds is configuration, not a code change.
    """
    use_mock = os.environ.get("RETURNS_MOCK_LLM") == "1"
    if use_mock:
        print("[provider] using offline StubProvider (RETURNS_MOCK_LLM=1)")
        return StubProvider()

    # --- Azure OpenAI (Day 5) ---------------------------------------------------
    # We key off the endpoint: if it's set we're running against Azure OpenAI. The
    # `model` we pass is the Azure *deployment name* (e.g. "gpt-5-chat"),
    # NOT a bare model id like "gpt-5" — Azure routes by deployment. The key is
    # supplied at runtime as a Container Apps secret (never in source); see deploy.sh.
    azure_endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT")
    if azure_endpoint:
        deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-5-chat")
        azure_key = os.environ.get("AZURE_OPENAI_API_KEY")
        print(f"[provider] using Azure OpenAI ({deployment})")
        return get_provider(
            ProviderConfig(
                provider="azure_openai",
                model=deployment,
                api_key=azure_key,
                endpoint=azure_endpoint,
            )
        )

    # --- Anthropic (local real path) -------------------------------------------
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key:
        # Claude Opus 5.5 (updated 2026-12-14 from Opus 4.8). Thinking is always on
        # for this model, and thinking tokens count against max_tokens, so 4096
        # (not the 1024 default) leaves room for the JSON answer. Only tokens
        # actually generated are billed.
        print("[provider] using Anthropic (claude-opus-5-5)")
        return get_provider(
            ProviderConfig(
                provider="anthropic", model="claude-opus-5-5", api_key=api_key, max_tokens=4096
            )
        )

    # --- Safe default -----------------------------------------------------------
    print("[provider] using offline StubProvider (no provider env vars set)")
    return StubProvider()


def _simulated_human_decision(state: dict) -> bool:
    """Batch stand-in for a human reviewer's approve/reject.

    Deterministic policy for the demo: approve unless the fraud score is very high,
    i.e. a human would likely reject the most suspicious cases. The 0.90 cutoff is
    an arbitrary DEMO reviewer heuristic — NOT one of the locked routing thresholds
    (those live only in core.routing) — chosen distinct from them to avoid confusion.
    Real human-in-the-loop resume is driven interactively / by the API on later days.
    """
    return state.get("fraud_score", 0.0) < 0.90


def run_one(app, request) -> str:
    """Run a single request to a terminal outcome, resuming any human-review pause.

    Returns the final outcome value (e.g. "auto_approve"). Uses the request id as
    the checkpointer thread id so each request's run is tracked independently.
    """
    config = {"configurable": {"thread_id": request.request_id}}
    app.invoke({"request": request}, config)

    # If the graph paused before human_review, `snapshot.next` names the pending
    # node(s). We inject the (simulated) human decision and resume with invoke(None).
    snapshot = app.get_state(config)
    if "human_review" in snapshot.next:
        decision = _simulated_human_decision(snapshot.values)
        app.update_state(config, {"human_approved": decision})
        app.invoke(None, config)  # resume from the interrupt
        snapshot = app.get_state(config)

    return snapshot.values["determination"].outcome.value


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the batch runner.

    Mirrors strands_app.main's flag so the two frameworks are driven identically —
    important because Day 6+ compares them, and a comparison is only fair if you
    can run both over the same subset.
      docs: https://docs.python.org/3/library/argparse.html
    """
    parser = argparse.ArgumentParser(
        prog="python -m langgraph_app.main",
        description=(
            "Run the LangGraph returns agent over the synthetic return requests. "
            "Offline by default; set AZURE_OPENAI_* or ANTHROPIC_API_KEY for a real run."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,  # None = no cap, process everything (previous behavior)
        metavar="N",
        help=(
            "process only the first N requests. Recommended on any real-provider "
            "run: this graph makes one model call per request, so 60 requests is "
            "60 billable calls (e.g. --limit 10 to sanity-check first)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Build the graph and process the synthetic return requests, printing a tally.

    Args:
        argv: CLI arguments; None means read from sys.argv (the normal path).
            Passing a list explicitly is what makes this testable.
    """
    args = _parse_args(argv)
    # Validate BEFORE building the provider: on a real-provider run _select_provider()
    # constructs an API-backed client, so a bad --limit should be rejected first.
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be >= 1")

    provider = _select_provider()
    app = build_graph(provider)

    requests = mcp_client.iter_return_requests()
    total_available = len(requests)
    if args.limit is not None:
        # Slicing past the end is safe in Python (no IndexError), so a --limit
        # larger than the dataset simply processes everything.
        requests = requests[: args.limit]

    if len(requests) < total_available:
        print(f"[run] processing {len(requests)} of {total_available} return requests (--limit)\n")
    else:
        print(f"[run] processing {len(requests)} return requests\n")

    tally: Counter[str] = Counter()
    try:
        for req in requests:
            outcome = run_one(app, req)
            tally[outcome] += 1
            # Show the ground-truth label alongside the decision for a quick eyeball.
            print(f"  {req.request_id}  {req.category:<18}  -> {outcome:<13}  (label={req.label})")
    finally:
        # Always tear down the two MCP server subprocesses, even on error, so we
        # never leak child processes. (Day 4: the tools now run as separate
        # processes reached over MCP; Day 3's in-process bridge needed no cleanup.)
        mcp_client.shutdown()

    print("\n[summary] outcomes:")
    for outcome, count in sorted(tally.items()):
        print(f"  {outcome:<13} {count}")
    print(f"  {'total':<13} {sum(tally.values())}")


# Runs only on direct execution (python -m langgraph_app.main), not on import.
# docs: https://docs.python.org/3/library/__main__.html
if __name__ == "__main__":
    main()
