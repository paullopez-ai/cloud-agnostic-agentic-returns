# ============================================================================
# orchestrations/adk_app/main.py — run the ADK returns pipeline locally
# ----------------------------------------------------------------------------
# Launched by `python -m adk_app.main`. Deliberately the same shape as
# langgraph_app/main.py and strands_app/main.py — same --limit flag, same tally,
# same audit-validation invariant, same label-band proxy — because Day 10
# compares all five frameworks and a comparison is only fair if the harness
# around them is identical.
#
# PROVIDER SELECTION:
#   RETURNS_MOCK_LLM=1           -> offline StubProvider (no network, no spend)
#   GOOGLE_CLOUD_PROJECT present -> Vertex Gemini via core.providers
#   neither set                  -> offline StubProvider (safe default)
#
# COST NOTE (why --limit matters here too): this pipeline makes exactly ONE model
# call per request — the ConfidenceAgent — and none at all on the two
# short-circuit paths. That puts its cost profile alongside LangGraph's rather
# than Strands' 5-6 round-trip agent loop. Still, 60 requests is 60 billable
# calls; use --limit 10 to sanity-check first.
# ============================================================================
from __future__ import annotations

import argparse
import hashlib
import os
from collections import Counter

from pydantic import BaseModel

from core.domain import AuditMeta
from core.policy_engine import PolicyReply
from core.providers import LLMProvider, LLMResult, ProviderConfig, get_provider

from adk_app import mcp_client
from adk_app.agents import audit_invariant_holds
from adk_app.runner import run_return_request

# Default Vertex model + region. gemini-2.5-flash chosen over 2.5-pro for a batch
# smoke test: same JSON-mode behavior at roughly a quarter the input cost. Both
# are priced in core.providers.PRICING_PER_1K, so cost_usd is real either way.
DEFAULT_MODEL = "gemini-2.5-flash"
DEFAULT_LOCATION = "us-central1"


class StubProvider:
    """Deterministic offline stand-in for the ConfidenceAgent's LLM call.

    Same fixture as langgraph_app's and strands_app's, duplicated (not imported)
    because each orchestration installs into its own venv and must not depend on
    a sibling app's package (CLAUDE.md). Hashing the prompt gives a reproducible
    confidence in [0,1] with no network call and no spend. It is a DEV DOUBLE,
    not a judgement of eligibility.
    """

    def generate(self, prompt: str, schema: type[BaseModel]) -> LLMResult:
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        confidence = (int(digest[:8], 16) % 1001) / 1000.0
        reply = PolicyReply(
            eligible=True,
            confidence=confidence,
            reasons=[f"[stub] deterministic confidence {confidence:.2f}"],
            suggested_refund_amount=None,
        )
        return LLMResult(data=reply, audit=AuditMeta(provider="stub", model="offline-stub"))


def _select_provider() -> LLMProvider:
    """Choose the confidence provider from the environment — CONFIG, not code.

    The Vertex branch passes the GCP project as `api_key` and the region as
    `endpoint`. That is not a typo: ProviderConfig has one shape for all
    providers, and Vertex authenticates via Application Default Credentials
    rather than a key, so those two fields carry project/region instead. The
    wart is documented in core/providers.py's VertexGeminiProvider.
    """
    if os.environ.get("RETURNS_MOCK_LLM") == "1":
        print("[provider] offline StubProvider (RETURNS_MOCK_LLM=1)")
        return StubProvider()

    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if project:
        model = os.environ.get("GOOGLE_GENAI_MODEL", DEFAULT_MODEL)
        location = os.environ.get("GOOGLE_CLOUD_LOCATION", DEFAULT_LOCATION)
        print(f"[provider] Vertex Gemini ({model}) project={project} location={location}")
        return get_provider(
            ProviderConfig(
                provider="vertex_gemini", model=model, api_key=project, endpoint=location
            )
        )

    print("[provider] offline StubProvider (no GOOGLE_CLOUD_PROJECT set)")
    return StubProvider()


# Same coarse label-band proxy the other apps use. NOTE (honest gap, flagged not
# hidden): CLAUDE.md names evals/golden_set.jsonl as the source of truth for
# accuracy, and that file still does not exist (an open
# item). Until it does, this maps each request's synthetic label to its expected
# outcome BAND as a directional signal only — not an accuracy gate.
_EXPECTED_OUTCOME_BAND = {
    "clean": {"auto_approve", "human_review"},
    "violation": {"human_review", "deny"},
    "fraud": {"human_review"},
}


def _label_band_match(label: str | None, outcome_value: str) -> bool | None:
    """True/False when the label has a known band, else None (unlabeled/unknown)."""
    band = _EXPECTED_OUTCOME_BAND.get(label) if label else None
    return None if band is None else outcome_value in band


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments. Mirrors the other two apps' --limit exactly.

    docs: https://docs.python.org/3/library/argparse.html
    """
    parser = argparse.ArgumentParser(
        prog="python -m adk_app.main",
        description=(
            "Run the ADK returns pipeline over the synthetic return requests. "
            "Offline by default; set GOOGLE_CLOUD_PROJECT for a real Vertex run."
        ),
    )
    parser.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="process only the first N requests (one model call each).",
    )
    parser.add_argument(
        "--start", type=int, default=0, metavar="N",
        help=(
            "skip the first N requests. Exists because the synthetic set's "
            "hard-blocked cases begin at RET-00025, so --limit alone can never "
            "reach the policy short-circuit path."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Process the synthetic return requests through the ADK pipeline, printing a tally."""
    args = _parse_args(argv)
    # Validate BEFORE building the provider: on a real run _select_provider()
    # constructs an API-backed client, so bad args should be rejected first.
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be >= 1")
    if args.start < 0:
        raise SystemExit("--start must be >= 0")

    provider = _select_provider()

    requests = mcp_client.iter_return_requests()
    total_available = len(requests)
    requests = requests[args.start :]
    if args.limit is not None:
        # Slicing past the end is safe in Python (no IndexError), so an oversized
        # --limit simply processes everything remaining.
        requests = requests[: args.limit]

    if len(requests) < total_available:
        print(
            f"[run] processing {len(requests)} of {total_available} requests "
            f"(--start {args.start}, --limit {args.limit})\n"
        )
    else:
        print(f"[run] processing {len(requests)} return requests\n")

    tally: Counter[str] = Counter()
    invariant_failures: list[str] = []
    errors: list[tuple[str, str]] = []
    band_hits = band_total = 0

    try:
        for req in requests:
            # PER-REQUEST ISOLATION (the Day 6 lesson): one failure must not
            # abort the batch. A failed request is reported separately and is
            # never counted as an outcome.
            try:
                determination = run_return_request(req, provider)
            except Exception as exc:  # noqa: BLE001 — batch resilience, reported below
                errors.append((req.request_id, f"{type(exc).__name__}: {exc}"))
                print(
                    f"  {req.request_id}  {req.category:<18}  -> ERROR         "
                    f"({type(exc).__name__})"
                )
                continue

            outcome = determination.outcome.value
            tally[outcome] += 1
            if not audit_invariant_holds(determination):
                invariant_failures.append(req.request_id)
            match = _label_band_match(req.label, outcome)
            if match is not None:
                band_total += 1
                band_hits += int(match)

            print(
                f"  {req.request_id}  {req.category:<18}  -> {outcome:<13}  "
                f"(label={req.label})"
            )
    finally:
        mcp_client.shutdown()  # always tear down the two MCP server subprocesses

    print("\n[summary] outcomes:")
    for outcome, count in sorted(tally.items()):
        print(f"  {outcome:<13} {count}")
    print(f"  {'total':<13} {sum(tally.values())}")

    if errors:
        print(f"\n[errors] {len(errors)}/{len(requests)} requests failed and were skipped:")
        for request_id, message in errors:
            print(f"  {request_id}  {message}")

    # Denominator is requests that actually produced a determination, not those
    # attempted — otherwise failures would depress the invariant hold rate.
    decided = sum(tally.values())
    print("\n[audit-validation invariant] outcome == core.routing.route(confidence, fraud_score)")
    if not decided:
        print("  no determinations produced — nothing to check")
    elif invariant_failures:
        print(f"  FAILED for {len(invariant_failures)}/{decided}: {invariant_failures}")
    else:
        print(f"  held for {decided}/{decided} determinations (100%)")

    if band_total:
        print(
            f"\n[label-band proxy accuracy] {band_hits}/{band_total} "
            f"({band_hits / band_total:.0%}) — proxy only, "
            "evals/golden_set.jsonl does not exist yet"
        )


# Runs only on direct execution, not on import.
if __name__ == "__main__":
    main()
