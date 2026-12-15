# ============================================================================
# orchestrations/strands_app/main.py — run the Strands returns agent locally
# ----------------------------------------------------------------------------
# Launched by `python -m strands_app.main`. Mirrors langgraph_app/main.py's
# shape (provider selection -> process all synthetic requests -> tally), but
# additionally runs the POST-HOC AUDIT-VALIDATION INVARIANT after
# every determination and reports it alongside the outcome tally — that
# invariant, not case-for-case parity with LangGraph, is Day 6's real gate.
#
# PROVIDER/MODEL SELECTION (first match wins):
#   RETURNS_MOCK_LLM=1             -> offline scripted stand-in (agent._run_scripted)
#   RETURNS_LLM_PROVIDER=bedrock   -> real strands.Agent bound to BedrockModel, and
#                                     the confidence call via core's BedrockProvider
#                                     (same wiring as the deployed aws_lambda.py)
#   ANTHROPIC_API_KEY present      -> real strands.Agent bound to AnthropicModel
#   none of the above              -> offline stand-in (safe default, matches
#                                     langgraph_app's precedence)
#
# WHY BEDROCK IS OPT-IN BY NAME, NOT AUTO-DETECTED:
#   Bedrock has no API key; boto3 finds credentials through its default chain
#   (AWS_PROFILE, ~/.aws/credentials, SSO, env vars). Many developer machines
#   have AWS credentials lying around for unrelated work, so "credentials
#   exist" is not evidence the user wants to spend money on Bedrock. Requiring
#   an explicit RETURNS_LLM_PROVIDER=bedrock means a local run never starts
#   billing an AWS account by accident. It also satisfies CLAUDE.md's secrets
#   rule: no key is read from an env file or source; the AWS credential chain
#   (ideally an SSO / named profile) is the credential.
#     boto3 credential chain: https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html
#
#   BEDROCK_MODEL_ID / BEDROCK_REGION mirror aws_lambda.py's defaults exactly,
#   so a local Bedrock run exercises the same model and region as the deployment.
#
# WHY --limit EXISTS (cost control on the real-LLM path):
#   The offline path is free, but a real strands.Agent run is NOT comparable to
#   LangGraph's cost profile: LangGraph makes exactly ONE structured model call
#   per request (score_confidence), whereas a Strands agent runs a multi-turn
#   TOOL-CALLING LOOP — roughly 5-6 model round-trips per request, each carrying
#   the accumulated conversation. Across 60 requests that is a meaningful bill
#   for a smoke test. `--limit N` runs only the first N requests so you can
#   verify the loop behaves on ~10 before committing to the full set.
#     python -m strands_app.main --limit 10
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

from strands_app import mcp_client
from strands_app.agent import audit_invariant_holds, build_anthropic_model, run_return_agent


class StubProvider:
    """Deterministic offline stand-in for score_confidence's LLM call.

    Identical in spirit to langgraph_app.main.StubProvider — duplicated here
    rather than imported because each orchestration installs into its OWN venv
    and must not depend on a sibling app's package (CLAUDE.md). This is a test
    fixture, not business logic, so duplicating it (unlike core/ logic) does
    not violate the "no duplicated tool logic" rule. Hashes the prompt to a
    reproducible confidence in [0,1] so the same request always yields the
    same number, with zero network calls and zero spend.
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
        audit = AuditMeta(provider="stub", model="offline-stub")
        return LLMResult(data=reply, audit=audit)


def _select_provider_and_model() -> tuple[LLMProvider, object | None]:
    """Choose the score_confidence provider AND the agent's model, from env.

    Returns (provider, model): `model=None` means "run the scripted offline
    stand-in" (see agent.run_return_agent); a real strands Model means "run
    the actual idiomatic Strands agent loop."
    """
    use_mock = os.environ.get("RETURNS_MOCK_LLM") == "1"
    if use_mock:
        print("[provider] offline StubProvider + scripted tool sequence (RETURNS_MOCK_LLM=1)")
        return StubProvider(), None

    if os.environ.get("RETURNS_LLM_PROVIDER", "").lower() == "bedrock":
        return _bedrock_provider_and_model()

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key:
        # Claude Opus 5.5 (updated 2026-12-14 from Opus 4.8). It always thinks, so
        # max_tokens=4096 leaves room for thinking plus the JSON answer.
        model_id = "claude-opus-5-5"
        print(f"[provider] Anthropic-direct ({model_id}) via a real strands.Agent")
        provider = get_provider(
            ProviderConfig(provider="anthropic", model=model_id, api_key=api_key, max_tokens=4096)
        )
        model = build_anthropic_model(api_key, model_id=model_id)
        return provider, model

    print("[provider] no ANTHROPIC_API_KEY set -> offline StubProvider + scripted sequence")
    return StubProvider(), None


def _bedrock_provider_and_model() -> tuple[LLMProvider, object]:
    """Build the Bedrock provider (confidence call) and Bedrock agent model.

    Mirrors aws_lambda._build_provider / _build_strands_model so a local run
    exercises exactly what the deployed Lambda runs, but authenticates with the
    developer's AWS credential chain instead of a Lambda execution role.

    COST: both the confidence call AND the 5-6 turn agent loop bill to the AWS
    account behind those credentials. Use --limit while testing.

    The model id must carry its inference-profile prefix (e.g. `us.`);
    core's BedrockProvider refuses a bare id rather than silently choosing
    cross-region inference — a data-residency decision, see core/providers.py.
      docs: https://strandsagents.com/  (Models: Amazon Bedrock)
      docs: https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html
    """
    # Lazy import: BedrockModel ships in strands-agents' base install (boto3 is
    # a core dependency), but keeping it local means the offline paths never
    # touch it.
    from strands.models import BedrockModel

    # Claude Sonnet 5.5 by default; us.anthropic.claude-haiku-5-5 is the cheaper option.
    model_id = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-5-5")
    region = os.environ.get("BEDROCK_REGION", "us-east-1")
    print(f"[provider] Amazon Bedrock ({model_id}, {region}) via a real strands.Agent")
    # max_tokens=4096 matches aws_lambda.py: room for default thinking plus the answer.
    provider = get_provider(
        ProviderConfig(provider="bedrock", model=model_id, endpoint=region, max_tokens=4096)
    )
    # No credentials passed: boto3's default chain resolves them (AWS_PROFILE etc.).
    model = BedrockModel(model_id=model_id, region_name=region)
    return provider, model


# ---------------------------------------------------------------------------
# Coarse accuracy proxy against the synthetic `label` ground truth.
# ---------------------------------------------------------------------------
# NOTE (honest gap, flagged rather than hidden): CLAUDE.md names
# `evals/golden_set.jsonl` (50 labeled cases) as the source of truth for
# accuracy comparisons, but that file has not been built yet by any prior
# day (LangGraph's Day 3/4/5 sessions never produced it either) — building a
# real eval harness is its own separately-scoped unit of work, not a side effect of
# Day 6. Until it exists, this maps each request's synthetic `label`
# (clean/violation/fraud, set at data-generation time) to its EXPECTED outcome
# BAND, purely as a same-methodology sanity signal you can compare against
# whatever LangGraph reports once it runs the identical proxy. Treat this
# number as directional, not an accuracy gate — the missing golden set is an
# open item; don't treat this number as a measured accuracy.
_EXPECTED_OUTCOME_BAND = {
    "clean": {"auto_approve", "human_review"},   # a clean case should never be denied
    "violation": {"human_review", "deny"},        # a policy violation should not auto-approve
    "fraud": {"human_review"},                    # fraud must always land on a human
}


def _label_band_match(label: str | None, outcome_value: str) -> bool | None:
    """True/False if `label` has a known expected band, else None (unlabeled/unknown)."""
    band = _EXPECTED_OUTCOME_BAND.get(label) if label else None
    if band is None:
        return None
    return outcome_value in band


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the batch runner.

    argparse is the stdlib's arg parser; `type=int` makes it reject a
    non-numeric --limit with a clear usage error instead of failing later.
      docs: https://docs.python.org/3/library/argparse.html
    """
    parser = argparse.ArgumentParser(
        prog="python -m strands_app.main",
        description=(
            "Run the Strands returns agent over the synthetic return requests. "
            "Offline by default (RETURNS_MOCK_LLM=1 or no ANTHROPIC_API_KEY); "
            "set ANTHROPIC_API_KEY for a real agentic tool-calling run."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,  # None = no cap, process everything (previous behavior)
        metavar="N",
        help=(
            "process only the first N requests. Strongly recommended on the "
            "real-LLM path, where each request costs ~5-6 model round-trips "
            "(e.g. --limit 10 to sanity-check before spending on all 60)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Process the synthetic return requests through the Strands agent, printing a tally.

    Args:
        argv: CLI arguments; None means read from sys.argv (the normal path).
            Passing a list explicitly is what makes this testable.
    """
    args = _parse_args(argv)
    # Validate args BEFORE selecting the provider: on the real-LLM path
    # _select_provider_and_model() builds an API-backed model, so a bad --limit
    # should be rejected first rather than after any setup work.
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be >= 1")

    provider, model = _select_provider_and_model()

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
    invariant_failures: list[str] = []
    errors: list[tuple[str, str]] = []
    band_hits = 0
    band_total = 0

    try:
        for req in requests:
            # PER-REQUEST ISOLATION (added 2026-08-04 after a real failure): this
            # loop used to let any exception escape, so ONE bad request aborted the
            # whole batch — a provider error on request 1 of 10 produced zero usable
            # results. A batch runner should surface a failure and keep going: the
            # other 59 determinations are still worth having, and seeing whether a
            # failure is systemic or a one-off is itself the diagnostic signal.
            # We deliberately do NOT swallow this quietly — every error is recorded
            # and reported in the summary, and a failed request is never counted as
            # an outcome.
            try:
                determination = run_return_agent(req, provider, model=model)
            except Exception as exc:  # noqa: BLE001 — batch resilience, reported below
                errors.append((req.request_id, f"{type(exc).__name__}: {exc}"))
                print(f"  {req.request_id}  {req.category:<18}  -> ERROR         ({type(exc).__name__})")
                continue

            outcome = determination.outcome.value
            tally[outcome] += 1

            if not audit_invariant_holds(determination):
                invariant_failures.append(req.request_id)

            match = _label_band_match(req.label, outcome)
            if match is not None:
                band_total += 1
                band_hits += int(match)

            print(f"  {req.request_id}  {req.category:<18}  -> {outcome:<13}  (label={req.label})")
    finally:
        mcp_client.shutdown()  # always tear down the two MCP server subprocesses

    print("\n[summary] outcomes:")
    for outcome, count in sorted(tally.items()):
        print(f"  {outcome:<13} {count}")
    print(f"  {'total':<13} {sum(tally.values())}")

    # Errors are reported LOUDLY and separately, never folded into the tally — a
    # request that failed did not reach an outcome, and counting it as one would
    # quietly corrupt the comparison against LangGraph.
    if errors:
        print(f"\n[errors] {len(errors)}/{len(requests)} requests failed and were skipped:")
        for request_id, message in errors:
            print(f"  {request_id}  {message}")

    # Denominator is the number of requests that actually produced a determination,
    # not the number attempted — otherwise a batch with failures would report a
    # misleadingly low invariant hold rate.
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
            f"({band_hits / band_total:.0%}) — see NOTE in main.py: proxy only, "
            "evals/golden_set.jsonl does not exist yet"
        )


# Runs only on direct execution (python -m strands_app.main), not on import.
if __name__ == "__main__":
    main()
