# ============================================================================
# core/providers.py — the provider abstraction
# ----------------------------------------------------------------------------
# ONE interface, four cloud implementations. Every orchestration calls
# `provider.generate(prompt, schema)` and gets back a validated Pydantic object
# plus cost/latency provenance — never branching on which cloud is behind it.
# Switching Anthropic <-> Azure OpenAI <-> Vertex Gemini <-> AWS Bedrock is a
# CONFIG change (a ProviderConfig / env var), not a code change. That is the
# whole point.
#
# *** THIS IS THE ONLY FILE IN core/ ALLOWED TO IMPORT A CLOUD SDK. ***
# And even here the SDK imports are LAZY (inside each provider's _raw_generate),
# so:
#   - `import core.providers` does NOT drag in three heavy SDKs, and
#   - tests can exercise the whole pipeline by overriding _raw_generate, with no
#     SDK installed and no network — satisfying "LLM mocked in tests".
#
# NOTE the abstraction is NOT perfectly uniform underneath, and pretending
# otherwise would be the lie that breaks a client's deployment:
#   - anthropic / azure_openai take an API KEY in config.api_key
#   - vertex_gemini takes a GCP PROJECT there and uses ADC
#   - bedrock takes NOTHING there and uses the AWS credential chain / IAM role
# The uniform part is the CALL SITE (`generate(prompt, schema)`), which is what
# orchestrations depend on. Credential acquisition is genuinely cloud-specific.
#
# DEVIATION FROM THE ORIGINAL SPEC: the original sketch showed
# `generate(...) -> BaseModel`. We return a small `LLMResult(data, audit)`
# instead, because capturing per-call tokens/cost/latency in an AuditMeta is a
# stated Day-2 goal (needed for Day 6's cost-per-determination table). The
# normalized structured output is `result.data`; the provenance is `result.audit`.
#
# ARCHITECTURE RULE (CLAUDE.md): no orchestration-framework imports here either.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

import os
import time
from abc import ABC, abstractmethod
from typing import Protocol, runtime_checkable

from pydantic import BaseModel
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from core.domain import AuditMeta


# ---------------------------------------------------------------------------
# Configuration — the "switching clouds is config, not code" object.
# ---------------------------------------------------------------------------
class ProviderConfig(BaseModel):
    """Everything needed to select and call a provider, injected at runtime.

    Credentials are passed in (from the environment or, in real deployments, a
    cloud secret manager — never hard-coded; see CLAUDE.md). Tests pass a dummy
    config since the network call is overridden.
    """

    provider: str                 # "anthropic"|"azure_openai"|"vertex_gemini"|"bedrock"
    model: str                    # concrete model id, e.g. "claude-opus-5-5"
    api_key: str | None = None    # secret, injected at runtime (mocked in tests)
    endpoint: str | None = None   # Azure/Vertex need an endpoint/region
    max_tokens: int = 1024
    # TEMPERATURE IS A REQUEST, NOT A GUARANTEE (verified 2026-08-04 against live
    # endpoints). This used to be commented "deterministic-ish"; that is no longer
    # true on ANY of our three providers, so do not rely on it:
    #   - Anthropic claude-opus-4-8 -> HTTP 400, "`temperature` is deprecated for
    #     this model" (no value is accepted at all)
    #   - Azure gpt-5 family        -> HTTP 400, "does not support 0.0 with this
    #     model. Only the default (1) value is supported."
    #   - Vertex Gemini 3           -> ACCEPTED but harmful; Google documents
    #     looping and degraded reasoning below 1.0 (the dangerous case: it fails
    #     silently rather than loudly). https://ai.google.dev/gemini-api/docs/gemini-3
    # Each provider therefore OMITS this parameter when its model family rejects or
    # dislikes it (see `_supports_temperature` on each provider). The consequence
    # worth internalizing: scoring is now SAMPLED, so the same request can produce
    # different confidence values across runs, and a request near the 0.85/0.60
    # routing thresholds can flip outcomes. An eval harness must MEASURE that
    # variance, not assume repeatability.
    temperature: float = 0.0
    timeout_s: float = 30.0


class LLMResult(BaseModel):
    """A provider's normalized answer: the validated schema instance + provenance."""

    data: BaseModel               # an instance of the schema the caller asked for
    audit: AuditMeta              # provider, model, tokens, cost, latency

    # `data` is an arbitrary BaseModel subclass; allow it through validation.
    model_config = {"arbitrary_types_allowed": True}


# ---------------------------------------------------------------------------
# Pricing — per-1K-token USD, keyed by model, for cost accounting.
# ---------------------------------------------------------------------------
# Kept in one editable table (prices change; this is the single place to update).
# Values are illustrative placeholders for the synthetic project — real numbers
# come from each provider's pricing page. Unknown models fall back to 0.0 so a
# missing entry never crashes a determination, only under-reports cost.
PRICING_PER_1K: dict[str, tuple[float, float]] = {
    # model_id: (input_usd_per_1k, output_usd_per_1k)
    # Anthropic-direct Claude models (list prices, $ per 1M tokens -> per 1K),
    # updated 2026-12-14. PLEASE CHECK AND CONFIRM against the pricing page before
    # relying on cost figures: docs: https://platform.claude.com/docs/en/about-claude/pricing
    #   Opus 5.5   $4 / $20   <- default for langgraph_app and strands_app (Anthropic path)
    #   Opus 4.8   $5 / $25   (was wrongly $15/$75 here, overstating cost ~3x)
    #   Sonnet 5.5 $2 / $10
    #   Haiku 5.5  $0.10 / $0.50 (prompts up to 100K tokens)
    "claude-opus-5-5": (0.004, 0.020),
    "claude-opus-4-8": (0.005, 0.025),
    "claude-sonnet-5-5": (0.002, 0.010),
    "claude-haiku-5-5": (0.0001, 0.0005),
    "gpt-4o": (0.005, 0.015),
    # Vertex Gemini. NOTE (verified 2026-08-04): `gemini-1.5-pro` is NOT offered in
    # the test project — the available families are 2.5.x and 3.x. It is
    # kept only so older configs still price; the models below are the real targets.
    "gemini-1.5-pro": (0.00125, 0.005),
    "gemini-2.5-flash": (0.0003, 0.0025),
    "gemini-2.5-pro": (0.00125, 0.010),
    # Day-5 Azure OpenAI deployment. The KEY is the Azure *deployment name* we call
    # (self.config.model), not the underlying model id, because estimate_cost() is
    # keyed on whatever string we pass as `model`. Illustrative placeholder rates.
    "gpt-5-chat": (0.00125, 0.010),
    # --- Day-7 AWS Bedrock -------------------------------------------------
    # KEYS MUST INCLUDE THE "us." INFERENCE-PROFILE PREFIX, because estimate_cost
    # is keyed on whatever string is passed as `model`, and BedrockProvider
    # requires the prefixed form (see BedrockProvider._check_model_id). Adding the
    # bare id here instead would price every Bedrock call at $0.00 — silently, per
    # the fallback below. Both forms are listed for exactly that reason.
    # Rates from https://aws.amazon.com/bedrock/pricing/ (us-east-1, on-demand,
    # per 1K tokens). Bedrock's headline rates track Anthropic's direct API for
    # the same model, but REGIONAL (`us.`) inference profiles on Claude 4.5+ carry
    # a 10% premium over global ones. Keep that in mind in Day 10's cross-cloud
    # cost comparison: a small, known vendor gap, not an orchestration difference.
    #
    # CURRENT GENERATION (updated 2026-12-14): Claude Sonnet 5.5 and Haiku 5.5.
    # Bedrock IDs from Anthropic's bedrock-runtime model table:
    #   https://platform.claude.com/docs/en/build-with-claude/claude-on-amazon-bedrock-legacy
    # Rates are DERIVED, not copied from AWS: Anthropic's list price (Sonnet 5.5
    # $2/$10, Haiku 5.5 $0.10/$0.50 per 1M tokens) plus the 10% premium Anthropic
    # documents for REGIONAL (`us.`) inference profiles on Claude 4.5+ models.
    # Bedrock is partner-priced, so confirm against
    # https://aws.amazon.com/bedrock/pricing/ before quoting these numbers to anyone.
    # Haiku 5.5's rate applies to prompts up to 100K tokens; this app's prompts
    # are a few hundred tokens, so the long-prompt rate never applies here.
    "us.anthropic.claude-sonnet-5-5": (0.0022, 0.011),
    "us.anthropic.claude-haiku-5-5": (0.00011, 0.00055),
    # Previous generation, kept so an existing BEDROCK_MODEL_ID override still
    # prices. Sonnet 4.5 is DEPRECATED (Anthropic docs) — migrate off it.
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0": (0.003, 0.015),
    "anthropic.claude-sonnet-4-5-20250929-v1:0": (0.003, 0.015),
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (0.001, 0.005),
    "anthropic.claude-haiku-4-5-20251001-v1:0": (0.001, 0.005),
    "anthropic.claude-3-haiku-20240307-v1:0": (0.00025, 0.00125),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Compute call cost in USD from token counts and the PRICING table.

    Separated out (and pure) so it is unit-testable and reused by all providers.

    NOTE the 0.0 fallback for an unpriced model is INTENTIONAL and is kept: a
    missing price must never crash a determination that has already been paid
    for. The danger it creates — $0.00 being indistinguishable from "this call
    was free" — is handled EARLIER instead, by `_check_model_is_priced` at
    provider construction. See the discussion there.
    """
    in_rate, out_rate = PRICING_PER_1K.get(model, (0.0, 0.0))
    return (input_tokens / 1000.0) * in_rate + (output_tokens / 1000.0) * out_rate


#: Env var to deliberately bypass the pricing check below, for one-off
#: experiments with a model that has no price entry yet.
ALLOW_UNPRICED_ENV = "RETURNS_ALLOW_UNPRICED_MODEL"


def _check_model_is_priced(model: str) -> None:
    """Refuse to build a provider for a model with no entry in PRICING_PER_1K.

    *** WHY THIS EXISTS (follow-up D1) — the failure mode is silent and it
    corrupts a CONCLUSION, not just a number. ***

    `estimate_cost` returns 0.0 for an unknown model. That 0.0 flows into
    AuditMeta.cost_usd and is indistinguishable from a call that genuinely cost
    nothing. Day 10 compares cost-per-determination across five orchestrations;
    a single unpriced model would make one framework look dramatically cheaper
    than the others, and the number would be WRONG IN THE DIRECTION THAT LOOKS
    LIKE GOOD NEWS — the kind of error nobody investigates.

    WHY FAIL AT CONSTRUCTION RATHER THAN AT COSTING TIME. Raising inside
    `estimate_cost` would abort a 60-request eval run partway through, after
    ~40 calls have already been billed, and would turn a bookkeeping gap into a
    lost determination. Checking here fails BEFORE the first call and before any
    spend, with a message naming the exact fix — the same fail-fast reasoning as
    `BedrockProvider._check_model_id` (DECISIONS #31).

    ESCAPE HATCH, deliberately an env var rather than a config field: trying an
    unpriced model is a temporary experiment, not a property of a deployment,
    and putting it in ProviderConfig would let it be committed and forgotten.

        RETURNS_ALLOW_UNPRICED_MODEL=1 python -m strands_app.main

    Cost of that hatch, stated plainly: any run using it produces cost figures
    that UNDER-REPORT, and must not be pasted into a comparison table.
    """
    if model in PRICING_PER_1K:
        return
    if os.environ.get(ALLOW_UNPRICED_ENV):
        return
    raise ValueError(
        f"model {model!r} has no entry in PRICING_PER_1K, so every call would be "
        f"costed at $0.00 — indistinguishable from a free call, which silently "
        f"corrupts any cost comparison. Add its rate to PRICING_PER_1K in "
        f"core/providers.py (see that table for the per-1K USD format), or set "
        f"{ALLOW_UNPRICED_ENV}=1 to proceed with knowingly under-reported cost."
    )


# ---------------------------------------------------------------------------
# The interface every orchestration codes against.
# ---------------------------------------------------------------------------
@runtime_checkable
class LLMProvider(Protocol):
    """Structural type: anything with this `generate` method is a provider.

    Using a Protocol (not a base class) means callers depend on the SHAPE, not on
    inheritance — an orchestration can accept any object that can `generate`.
    docs: https://docs.python.org/3/library/typing.html#typing.Protocol
    """

    def generate(self, prompt: str, schema: type[BaseModel]) -> LLMResult: ...


# A transient error type set is provider-specific; we retry on any Exception the
# provider marks retryable by raising `TransientProviderError`. Providers wrap
# their SDK's rate-limit / 5xx errors in this so retry policy lives in one place.
class TransientProviderError(Exception):
    """A retryable provider failure (rate limit, timeout, 5xx)."""


class PermanentProviderError(Exception):
    """A NON-retryable provider failure (400 bad request, 401/403 auth, 404).

    WHY THIS EXISTS (a real bug this project hit on 2026-08-04): every provider
    used to wrap *every* SDK exception in TransientProviderError. When Anthropic
    returned HTTP 400 "`temperature` is deprecated for this model", tenacity
    dutifully retried a request that could never succeed — 3 attempts with
    exponential backoff — and then the Strands agent, seeing the tool fail,
    retried the tool 3 more times. One bad parameter became ~9 billable API calls
    plus the agent's reasoning tokens between each.

    Retry policy is only correct if error CLASSIFICATION is correct. A 4xx means
    "your request is wrong" — waiting and asking again identically cannot help.
    """


# HTTP status codes that mean "the request itself is wrong; retrying is futile".
# 408 (timeout) and 429 (rate limit) are deliberately EXCLUDED — they are 4xx but
# genuinely worth retrying.
_PERMANENT_STATUS = {400, 401, 403, 404, 405, 409, 413, 422}


def _first_text_block(blocks: list[tuple[str, str | None]], stop_reason: str | None) -> str:
    """Return the text of the first `text` content block in a Claude reply.

    WHY THIS EXISTS (added 2026-12-14 for Claude Sonnet 5.5 / Haiku 5.5). Both
    providers used to read `content[0]`. That held while models answered with a
    single text block, but current Claude models run adaptive thinking BY
    DEFAULT, so the reply usually starts with a `thinking` block (empty text,
    because thinking display defaults to "omitted") and the answer comes after
    it. Reading block 0 would raise KeyError on Bedrock and return an empty
    string on Anthropic-direct.

    `blocks` is (type, text) pairs, so one helper serves both the SDK's objects
    and Bedrock's raw JSON. A block with no type is treated as text, which keeps
    older fakes and older SDK shapes working.

    If no text block exists the call is unusable, and retrying the identical
    request will not change that, so it raises PermanentProviderError naming the
    stop_reason:
      - "max_tokens": thinking used up the token budget before the answer.
        Raise ProviderConfig.max_tokens.
      - "refusal": the model's safety classifier declined the request.
    BUSINESS CONSEQUENCE: no confidence score means no determination is made
    for this request. That is the correct failure — the alternative would be
    routing on a confidence value that was never produced.
      docs: https://platform.claude.com/docs/en/build-with-claude/thinking
    """
    for block_type, text in blocks:
        if block_type == "text" and text is not None:
            return text
    raise PermanentProviderError(
        f"Claude reply contained no text block (stop_reason={stop_reason!r}). "
        "If 'max_tokens', thinking used the whole budget: raise max_tokens. "
        "If 'refusal', the model declined the request."
    )


def _strip_json_fences(text: str) -> str:
    """Return `text` with a surrounding markdown code fence removed, if present.

    WHY THIS EXISTS (observed live on Bedrock, 2026-08-05). Asked to "return ONLY
    valid JSON", claude-sonnet-4-5 on Bedrock replied:

        ```json\\n{ "eligible": true, ... }\\n```

    which is a perfectly reasonable reading of the instruction and completely
    unparseable by `json.loads`. Providers with a NATIVE structured-output mode
    (Vertex's constrained decoding, Azure's JSON mode) cannot produce this;
    Bedrock's Anthropic path has no such mode, so the shape is only ever
    REQUESTED. Prompt wording cannot make this reliably not happen — the fix
    belongs in parsing, not in the prompt.

    Deliberately conservative: it strips a fence and returns the inside
    unchanged. It does NOT hunt for JSON inside arbitrary prose, because that
    would start guessing which braces are the answer, and a wrong guess would be
    routed on as if it were the model's judgment. Anything it cannot confidently
    unwrap is passed through to fail loudly at json.loads.
    """
    t = text.strip()
    if not t.startswith("```"):
        return t
    # Drop the opening fence line (```json / ```JSON / bare ```) and any closing fence.
    first_newline = t.find("\n")
    if first_newline == -1:
        return t
    t = t[first_newline + 1:]
    if t.rstrip().endswith("```"):
        t = t.rstrip()[: -len("```")]
    return t.strip()


def _classify(exc: Exception) -> Exception:
    """Map a raw SDK exception to TransientProviderError or PermanentProviderError.

    Works by DUCK-TYPING the status code rather than importing SDK exception
    classes, because this module's SDK imports must stay lazy (see the file
    header) — importing `anthropic.BadRequestError` here to isinstance-check it
    would drag the SDK into every `import core.providers`. All three SDKs expose
    the HTTP status in one of these attributes:
      - anthropic / openai: `.status_code` on APIStatusError subclasses
      - google.api_core:    `.code` (an int-valued HTTP code on some errors)
      - botocore (Bedrock): NEITHER — see the third branch below

    SAFETY DEFAULT (important): anything we cannot classify is treated as
    TRANSIENT, which is exactly the behavior this codebase had before. So this
    change can only make KNOWN-permanent failures fail faster; it can never
    silently remove a retry from an error type we did not anticipate.
    """
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(exc, "code", None)
    if not isinstance(status, int):
        # botocore's ClientError buries the HTTP status in a nested dict and
        # exposes NO status attribute at all. Without this branch the safety
        # default above silently misfires for every Bedrock 4xx: a
        # ValidationException (400) would be judged transient and retried 3x with
        # backoff — reproducing the exact waste PermanentProviderError was written
        # to stop, through a new door. Found 2026-08-05 while adding
        # BedrockProvider, BEFORE any Bedrock call had been wired up.
        #   docs: https://boto3.amazonaws.com/v1/documentation/api/latest/guide/error-handling.html
        # Still duck-typed (no botocore import) to keep SDK imports lazy; the
        # getattr/isinstance guards mean a non-botocore exception carrying an
        # unrelated `.response` attribute cannot crash the classifier.
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            meta = response.get("ResponseMetadata")
            if isinstance(meta, dict):
                candidate = meta.get("HTTPStatusCode")
                if isinstance(candidate, int):
                    status = candidate
    if isinstance(status, int) and status in _PERMANENT_STATUS:
        return PermanentProviderError(f"HTTP {status}: {exc}")
    return TransientProviderError(str(exc))


# ---------------------------------------------------------------------------
# Base class: the template method that all three providers share.
# ---------------------------------------------------------------------------
class BaseLLMProvider(ABC):
    """Shared plumbing: retry/backoff, timing, validation, and cost accounting.

    Subclasses implement ONLY `_raw_generate` (the actual SDK call + token
    extraction). Everything cross-cutting lives here so it is written and tested
    once, and so behavior is identical across providers.
    """

    #: subclasses set this to their provider key ("anthropic", ...)
    provider_name: str = "base"

    def __init__(self, config: ProviderConfig):
        self.config = config

    # --- the one method subclasses must supply -----------------------------
    @abstractmethod
    def _raw_generate(self, prompt: str, schema: type[BaseModel]) -> tuple[dict, int, int]:
        """Call the cloud SDK and return (parsed_json, input_tokens, output_tokens).

        MUST import its SDK LAZILY (inside this method) and wrap transient SDK
        errors in TransientProviderError so the shared retry policy applies.
        Returns the model's structured output as a plain dict (not yet validated
        against `schema` — the base class does that, so validation is uniform).
        """
        raise NotImplementedError

    # --- the shared, public entry point ------------------------------------
    def generate(self, prompt: str, schema: type[BaseModel]) -> LLMResult:
        """Run one generation: retry+backoff, time it, validate, price it.

        Args:
            prompt: the fully-built prompt (e.g. from policy_engine.build_policy_prompt).
            schema: the Pydantic model the reply must validate against
                (e.g. policy_engine.PolicyReply).

        Returns:
            LLMResult(data=<validated schema instance>, audit=<AuditMeta>).
        """
        # tenacity retry policy, applied to the transient-failure path only.
        # Exponential backoff (1s, 2s, 4s...) capped, up to 3 attempts total.
        #
        # NOTE the retry PREDICATE: it names TransientProviderError specifically,
        # so a PermanentProviderError propagates out on the FIRST attempt with no
        # backoff — that is the whole mechanism by which a 400 now costs one call
        # instead of nine. Providers guarantee this by routing every SDK exception
        # through `_classify` (see PermanentProviderError's docstring).
        # docs: https://tenacity.readthedocs.io/en/latest/#waiting-before-retrying
        @retry(
            retry=retry_if_exception_type(TransientProviderError),
            wait=wait_exponential(multiplier=1, min=1, max=8),
            stop=stop_after_attempt(3),
            reraise=True,  # surface the real error after the last attempt
        )
        def _attempt() -> tuple[dict, int, int]:
            return self._raw_generate(prompt, schema)

        start = time.perf_counter()
        parsed, input_tokens, output_tokens = _attempt()
        latency_ms = (time.perf_counter() - start) * 1000.0

        # Validate the model's raw dict into the requested schema. A bad reply
        # raises pydantic.ValidationError here — we never route on unvalidated data.
        data = schema.model_validate(parsed)

        audit = AuditMeta(
            provider=self.provider_name,
            model=self.config.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=estimate_cost(self.config.model, input_tokens, output_tokens),
            latency_ms=latency_ms,
        )
        return LLMResult(data=data, audit=audit)


# ---------------------------------------------------------------------------
# The three concrete providers. SDK imports are LAZY (inside _raw_generate).
# Each translates its SDK's native structured-output call + token usage into the
# uniform (dict, in_tokens, out_tokens) shape the base class expects.
# ---------------------------------------------------------------------------
class AnthropicProvider(BaseLLMProvider):
    """Anthropic Claude via the `anthropic` SDK (tool/JSON structured output).

    docs: https://docs.anthropic.com/en/api/client-sdks
    """

    provider_name = "anthropic"

    @staticmethod
    def _supports_temperature(model: str) -> bool:
        """False for model families that REJECT `temperature` outright.

        Verified live 2026-08-04: claude-opus-4-8 returns HTTP 400
        "`temperature` is deprecated for this model" for ANY value, including the
        default. Newer Claude generations follow suit, so we match on the family
        prefix rather than listing exact ids that will keep changing.

        ALLOWLIST, NOT DENYLIST (changed 2026-12-14). This used to deny only the
        Opus families, which would have sent `temperature` to Claude Sonnet 5.5
        and Haiku 5.5 — both reject non-default sampling values with a 400. Every
        Claude generation since Opus 4.7 has dropped sampling control, so the safe
        default for an UNKNOWN (i.e. newer) model is to omit it. Only the older
        families that still honour it are allowed through. Omitting is never
        wrong: an absent key means "model default".
          docs: https://docs.anthropic.com/en/api/messages
        """
        m = model.lower()
        return m.startswith(("claude-3", "claude-sonnet-4", "claude-haiku-4"))

    def _raw_generate(self, prompt: str, schema: type[BaseModel]) -> tuple[dict, int, int]:
        import json

        import anthropic  # lazy: only imported when actually calling Anthropic

        client = anthropic.Anthropic(api_key=self.config.api_key, timeout=self.config.timeout_s)

        # Assemble kwargs so `temperature` can be OMITTED entirely (sending it as
        # None would still be a 400 — the key must be absent). Same pattern as
        # AzureOpenAIProvider's max_tokens/max_completion_tokens split below.
        create_kwargs: dict = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "messages": [{
                "role": "user",
                # We ask for JSON matching `schema` and parse the text block.
                # (Tool-use structured output is an alternative; JSON keeps this
                # SDK-agnostic.)
                "content": prompt
                + "\n\nReturn ONLY valid JSON matching this schema: "
                + json.dumps(schema.model_json_schema()),
            }],
        }
        if self._supports_temperature(self.config.model):
            create_kwargs["temperature"] = self.config.temperature

        try:
            msg = client.messages.create(**create_kwargs)
        except Exception as e:  # noqa: BLE001 — normalize SDK errors to our retry types
            raise _classify(e) from e

        # NOT msg.content[0]: current Claude models think by default, so block 0
        # can be a `thinking` block. Take the first TEXT block instead.
        text = _first_text_block(
            [(getattr(b, "type", "text"), getattr(b, "text", None)) for b in msg.content],
            getattr(msg, "stop_reason", None),
        )
        # Anthropic-direct has NO native structured-output mode here (we ask for
        # JSON in the prompt), so a markdown-fenced reply is always possible even
        # though it has not been observed on this path. Added 2026-08-05 after
        # Bedrock — the same model family, same prompt — did exactly that.
        #
        # This is behavior-PRESERVING, not a change: _strip_json_fences returns
        # unfenced text unchanged apart from whitespace, which json.loads already
        # tolerates. It can only rescue input that currently raises. Worth having
        # because since DECISIONS #25 every provider samples at default
        # temperature, so "has not fenced so far" is an observation, not a
        # guarantee — and an intermittent JSONDecodeError on a refund path is a
        # bad thing to debug from a production log.
        parsed = json.loads(_strip_json_fences(text))
        return parsed, msg.usage.input_tokens, msg.usage.output_tokens


class AzureOpenAIProvider(BaseLLMProvider):
    """Azure OpenAI via the `openai` SDK's AzureOpenAI client (JSON mode).

    docs: https://learn.microsoft.com/azure/ai-services/openai/
    """

    provider_name = "azure_openai"

    # --- api-version pin ------------------------------------------------------
    # Azure OpenAI is versioned by a DATED api-version string (not a semver). The
    # value must be recent enough to know the parameters we send below. We pin
    # 2024-10-21 (a GA version) because it is the one verified live against the
    # `gpt-5-chat` deployment during the Day-5 pre-flight; the previous pin
    # (2024-06-01) predates the `max_completion_tokens` parameter GPT-5 requires.
    #   api-version reference:
    #   https://learn.microsoft.com/azure/ai-services/openai/reference
    API_VERSION = "2024-10-21"

    @staticmethod
    def _uses_completion_tokens(model: str) -> bool:
        """True for model families that REQUIRE `max_completion_tokens`.

        THE GOTCHA (why this method exists): the Chat Completions API historically
        capped output length with `max_tokens`. The newer reasoning / GPT-5-family
        models **reject** `max_tokens` outright (HTTP 400 "Unsupported parameter:
        'max_tokens' is not supported with this model. Use 'max_completion_tokens'
        instead."). So the SAME abstract "limit the output" intent maps to a
        DIFFERENT parameter name depending on the deployed model, and we cannot send
        both. We branch on the model/deployment id here rather than try-and-retry so
        the one network call is correct the first time.

        Matching is a substring test on the deployment name because Azure deployment
        names are user-chosen (the default here is `gpt-5-chat`), so we look for the model
        family tokens that can appear inside them.
          docs: https://learn.microsoft.com/azure/ai-services/openai/reference
        """
        m = model.lower()
        # gpt-5 family + the o-series reasoning models all require the new param.
        return "gpt-5" in m or m.startswith("o1") or m.startswith("o3") or "-o1" in m or "-o3" in m

    @classmethod
    def _supports_temperature(cls, model: str) -> bool:
        """False for model families that reject a non-default `temperature`.

        Verified live 2026-08-04 against the `gpt-5-chat` deployment:
        HTTP 400 "Unsupported value: 'temperature' does not support 0.0 with this
        model. Only the default (1) value is supported." (temperature=1.0 passes,
        but sending the default explicitly buys nothing, so we omit it.)

        The SAME model families that require `max_completion_tokens` are the ones
        that lock temperature, so we reuse that predicate rather than maintaining
        a second list that could drift out of sync with it.
        """
        return not cls._uses_completion_tokens(model)

    def _raw_generate(self, prompt: str, schema: type[BaseModel]) -> tuple[dict, int, int]:
        import json

        from openai import AzureOpenAI  # lazy

        client = AzureOpenAI(
            api_key=self.config.api_key,
            azure_endpoint=self.config.endpoint or "",
            api_version=self.API_VERSION,
            timeout=self.config.timeout_s,
        )

        # Build the kwargs, choosing the correct output-limit parameter for this
        # model family (see _uses_completion_tokens above). Assembling a dict and
        # splatting it (**kwargs) lets us include exactly ONE of the two mutually
        # exclusive parameters — sending both would itself be a 400.
        create_kwargs: dict = {
            "model": self.config.model,  # Azure "deployment name", e.g. gpt-5-chat
            "response_format": {"type": "json_object"},  # force JSON output
            "messages": [{
                "role": "user",
                "content": prompt
                + "\n\nReturn ONLY valid JSON matching this schema: "
                + json.dumps(schema.model_json_schema()),
            }],
        }
        if self._uses_completion_tokens(self.config.model):
            create_kwargs["max_completion_tokens"] = self.config.max_tokens
        else:
            create_kwargs["max_tokens"] = self.config.max_tokens
        if self._supports_temperature(self.config.model):
            create_kwargs["temperature"] = self.config.temperature

        try:
            resp = client.chat.completions.create(**create_kwargs)
        except Exception as e:  # noqa: BLE001
            raise _classify(e) from e

        parsed = json.loads(resp.choices[0].message.content)
        usage = resp.usage
        return parsed, usage.prompt_tokens, usage.completion_tokens


class VertexGeminiProvider(BaseLLMProvider):
    """Google Vertex AI Gemini via the `google-genai` SDK (JSON response).

    docs: https://googleapis.github.io/python-genai/
          https://cloud.google.com/vertex-ai/generative-ai/docs

    MIGRATED 2026-08-04 (Day 8) off `vertexai.generative_models`, whose removal
    Google announced for June 24 2026 — a date already past. It still imported on
    google-cloud-aiplatform 1.163.0, so this provider was running on borrowed
    time. Two reasons the swap happened before the ADK build rather than after:
      1. `google-adk` (2.6.2) depends on `google-genai` DIRECTLY and does not
         depend on google-cloud-aiplatform at all. Migrating consolidates core/
         and the ADK app onto one Google SDK instead of two generations.
      2. Building an orchestration on a retired SDK and swapping underneath it
         would mean re-verifying every result twice.
    Verified live against a test project in us-central1 on
    gemini-2.5-flash. See DECISIONS.md #27.
      migration guide:
      https://docs.cloud.google.com/vertex-ai/generative-ai/docs/deprecations/genai-vertexai-sdk

    ERROR SHAPE (why `_classify` needed no change — verified, not assumed):
    google-genai raises `google.genai.errors.ClientError` / `ServerError`, which
    expose the HTTP status as an INT on `.code` (not `.status_code`). `_classify`
    already falls back to `.code`, so a 400/403/404 still maps to
    PermanentProviderError and is not retried. Pinned by a test — if a future SDK
    version renames that attribute, permanent errors would silently start being
    retried again, which is exactly the cost bug DECISIONS #25 fixed.
    """

    provider_name = "vertex_gemini"

    @staticmethod
    def _supports_temperature(model: str) -> bool:
        """False for Gemini 3+, which ACCEPTS a low temperature but misbehaves on it.

        THE DANGEROUS CASE, and the reason this predicate exists even though no
        error is raised: Anthropic and Azure reject a bad temperature LOUDLY with
        an HTTP 400. Gemini 3 accepts it and then degrades — Google documents
        "unexpected behavior, such as looping or degraded performance, particularly
        in complex mathematical or reasoning tasks" below the default of 1.0.
        For a policy-ELIGIBILITY judgment whose confidence feeds our routing
        thresholds, silently worse reasoning is far more damaging than a crash:
        nothing surfaces, and the bad scores just flow into refund decisions.
          docs: https://ai.google.dev/gemini-api/docs/gemini-3
        """
        return not model.lower().startswith(("gemini-3", "gemini-4"))

    def _raw_generate(self, prompt: str, schema: type[BaseModel]) -> tuple[dict, int, int]:
        import json

        from google import genai  # lazy — see the module header on SDK imports
        from google.genai import types

        # Auth comes from Application Default Credentials (ADC), NOT an api key —
        # which is why `config.api_key` carries the GCP PROJECT here and
        # `config.endpoint` carries the region. That reuse is a wart inherited
        # from the single-shape ProviderConfig; flagged rather than widened.
        #   ADC: https://cloud.google.com/docs/authentication/application-default-credentials
        # `vertexai=True` selects the Vertex backend over the Gemini Developer API;
        # the two accept the same calls but differ in auth and model availability.
        client = genai.Client(
            vertexai=True,
            project=self.config.api_key,
            location=self.config.endpoint,
        )

        # Same omit-don't-send pattern as the other two providers: an ABSENT key
        # means "use the model default", whereas passing None explicitly is not
        # equivalent and can be rejected outright.
        gen_kwargs: dict = {
            "max_output_tokens": self.config.max_tokens,
            "response_mime_type": "application/json",  # ask for JSON back
            # *** response_schema IS NOT OPTIONAL — verified live 2026-08-04 ***
            # response_mime_type alone only promises SYNTACTICALLY VALID JSON. It
            # does not constrain the SHAPE. Running without this against
            # gemini-2.5-flash, every one of 10 requests failed validation: the
            # model invented field names (`eligibility`, `is_eligible` instead of
            # `eligible`) and returned `"high"` / `"Medium"` where PolicyReply
            # requires a float in [0,1]. Passing the pydantic class here puts the
            # API in CONSTRAINED DECODING mode, so the shape is enforced by the
            # service rather than hoped for in a prompt.
            #   docs: https://ai.google.dev/gemini-api/docs/structured-output
            # Note this also finally USES the `schema` argument, which the old
            # vertexai implementation accepted and silently ignored — the bug
            # predates the migration; the first live run is simply what exposed it.
            "response_schema": schema,
            # Gemini 2.5+ spends "thinking" tokens from the SAME max_output_tokens
            # budget as the answer. With thinking on and a 1024-token cap, replies
            # came back truncated mid-string (JSONDecodeError: Unterminated
            # string). This is a short structured judgment, not a reasoning task,
            # so thinking is disabled rather than paid for. thinking_budget=0
            # turns it off; -1 would let the model choose.
            #   docs: https://ai.google.dev/gemini-api/docs/thinking
            "thinking_config": types.ThinkingConfig(thinking_budget=0),
        }
        if self._supports_temperature(self.config.model):
            gen_kwargs["temperature"] = self.config.temperature

        try:
            resp = client.models.generate_content(
                model=self.config.model,
                contents=prompt,
                config=types.GenerateContentConfig(**gen_kwargs),
            )
        except Exception as e:  # noqa: BLE001
            raise _classify(e) from e

        parsed = json.loads(resp.text)
        # Field names are unchanged from the old SDK, so cost accounting and the
        # audit trail keep reporting the same numbers across the migration.
        usage = resp.usage_metadata
        return parsed, usage.prompt_token_count, usage.candidates_token_count


class BedrockProvider(BaseLLMProvider):
    """Anthropic Claude on AWS Bedrock via `boto3`'s `bedrock-runtime` client.

    This is the AWS leg of the provider abstraction (Day 7). It talks to the SAME
    Claude models as AnthropicProvider, but through AWS: different auth, different
    model ids, different error shapes, identical `generate()` contract.

    docs: https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/bedrock-runtime.html
          https://docs.aws.amazon.com/bedrock/latest/userguide/inference-invoke.html

    AUTH IS UNLIKE THE OTHER THREE PROVIDERS. There is no API key. boto3 resolves
    credentials from the standard AWS chain — env vars, `AWS_PROFILE`
    (`~/.aws/credentials`), or, in a deployed Lambda, the execution role. So
    `config.api_key` is IGNORED here, and `config.endpoint` carries the REGION.
      chain: https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html
    The consequence worth knowing: in production nothing secret is injected at
    all — the Lambda's IAM role IS the credential, which is the outcome
    CLAUDE.md's "secrets via each cloud's secret manager only" rule is aiming at.
    Locally it is the `returns-agent` profile created by
    `deploy/aws/create-iam-user.sh` (see `deploy/aws/iam-instructions.md`).
    """

    provider_name = "bedrock"

    #: Region used when `config.endpoint` is not set. Matches deploy/aws/deploy.sh
    #: and the IAM runbook; changing it means changing both (DECISIONS #30).
    default_region = "us-east-1"

    #: Bedrock's own API version string for Anthropic models. NOT a model version
    #: and NOT the Anthropic SDK version — it is a fixed literal Bedrock requires
    #: in the request body, and it has not changed since 2023.
    #: docs: https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-anthropic.html
    anthropic_version = "bedrock-2023-05-31"

    #: Inference-profile prefixes Bedrock accepts. See _check_model_id.
    _PROFILE_PREFIXES = ("us.", "eu.", "apac.", "us-gov.")

    @staticmethod
    def _supports_temperature(model: str) -> bool:
        """False for Claude families that reject `temperature` outright.

        Same rule as AnthropicProvider._supports_temperature and for the same
        reason — it is a property of the MODEL, not of the cloud serving it.
        Deliberately duplicated rather than shared: if AWS ever lags Anthropic in
        adopting a model change, these two need to diverge, and a shared helper
        would make that divergence a refactor instead of a one-line edit.
        """
        m = model.lower()
        # Strip any inference-profile prefix first, or "us.anthropic.claude-opus-5"
        # would not match the family test below.
        for prefix in BedrockProvider._PROFILE_PREFIXES:
            if m.startswith(prefix):
                m = m[len(prefix):]
                break
        m = m.removeprefix("anthropic.")
        # Allowlist of older families, same rule and reasoning as
        # AnthropicProvider._supports_temperature (Sonnet/Haiku 5.5 reject it).
        return m.startswith(("claude-3", "claude-sonnet-4", "claude-haiku-4"))

    @classmethod
    def _check_model_id(cls, model: str) -> None:
        """Fail fast, with instructions, on a model id Bedrock cannot invoke directly.

        *** VERIFIED LIVE 2026-08-05 — the single most likely way this provider
        breaks in production. ***

        Newer Claude models on Bedrock have NO on-demand throughput. They are
        invokable only through a cross-region INFERENCE PROFILE, whose id is the
        model id with a region prefix. The trap is that the bare id is still
        listed by `bedrock:ListFoundationModels`, so it looks available:

            anthropic.claude-sonnet-4-5-20250929-v1:0
              -> ValidationException: "Invocation of model ID ... with on-demand
                 throughput isn't supported. Retry your request with the ID or ARN
                 of an inference profile that contains this model."
            us.anthropic.claude-sonnet-4-5-20250929-v1:0
              -> works.

        WHY THIS RAISES INSTEAD OF SILENTLY ADDING THE PREFIX. Auto-prefixing
        would make the happy path seamless, and it was the first design. It is
        rejected because "us." is not a formatting detail — it selects
        CROSS-REGION inference, meaning a request may be served from any US
        region. That is a DATA RESIDENCY decision, and a provider library must
        never make one on a client's behalf as a side effect of a convenience. A
        governed constraint (which regions may process return-request data) has to
        be visible in config, not buried in a string manipulation here.
          docs: https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html

        Cost of that choice, stated honestly: a misconfigured deployment fails on
        its first call rather than working. The error below is written to make
        that failure self-service — it names the exact id to use.
        """
        if model.startswith(cls._PROFILE_PREFIXES):
            return
        # Only Claude 3.x-era ids still support bare on-demand invocation. Rather
        # than maintain a list of which do (it shrinks with every release), allow
        # the known-good legacy families through and require an explicit decision
        # for everything else.
        legacy_ok = ("anthropic.claude-3-haiku", "anthropic.claude-3-5-", "anthropic.claude-3-opus")
        if model.startswith(legacy_ok):
            return
        raise PermanentProviderError(
            f"Bedrock model id {model!r} has no on-demand throughput and needs an "
            f"inference profile. Set the model to 'us.{model}' (or the profile for "
            f"your region) — note this selects CROSS-REGION inference, so confirm "
            f"it is acceptable for your data-residency requirements. "
            f"See deploy/aws/iam-instructions.md §5."
        )

    def _raw_generate(self, prompt: str, schema: type[BaseModel]) -> tuple[dict, int, int]:
        import json

        import boto3  # lazy — see the module header on SDK imports
        from botocore.config import Config as BotoConfig

        model_id = self.config.model
        # Checked BEFORE the network call so a misconfiguration costs nothing.
        self._check_model_id(model_id)

        # `read_timeout` is the one that matters for generation; boto3's default
        # is 60s and retries={"max_attempts": 0} disables BOTOCORE's own retry
        # layer. That is deliberate: BaseLLMProvider.generate already applies
        # tenacity retries, and leaving both on multiplies them (3 x 3 = 9
        # billable calls for one logical request) — the same compounding this
        # codebase already paid for once, documented on PermanentProviderError.
        #   docs: https://boto3.amazonaws.com/v1/documentation/api/latest/guide/retries.html
        client = boto3.client(
            "bedrock-runtime",
            region_name=self.config.endpoint or self.default_region,
            config=BotoConfig(
                read_timeout=self.config.timeout_s,
                connect_timeout=self.config.timeout_s,
                retries={"max_attempts": 0},
            ),
        )

        # Bedrock's Anthropic body is the Anthropic Messages API payload minus the
        # model field (that travels as modelId) plus anthropic_version. There is
        # no native structured-output mode here, so we ask for JSON in the prompt
        # exactly as AnthropicProvider does. NOTE this is weaker than Vertex's
        # constrained decoding (see VertexGeminiProvider._raw_generate): the shape
        # is REQUESTED, not enforced, so schema validation in the base class is
        # the real guard, and a malformed reply surfaces as a ValidationError.
        body: dict = {
            "anthropic_version": self.anthropic_version,
            "max_tokens": self.config.max_tokens,
            "messages": [{
                "role": "user",
                "content": prompt
                + "\n\nReturn ONLY valid JSON matching this schema: "
                + json.dumps(schema.model_json_schema()),
            }],
        }
        # Same omit-don't-send pattern as the other three providers: an ABSENT key
        # means "model default", whereas an explicit None is rejected.
        if self._supports_temperature(model_id):
            body["temperature"] = self.config.temperature

        try:
            resp = client.invoke_model(modelId=model_id, body=json.dumps(body))
        except Exception as e:  # noqa: BLE001 — normalize SDK errors to our retry types
            # _classify grew a botocore branch for this call site: ClientError
            # carries its status in .response["ResponseMetadata"], not
            # .status_code, so without it every Bedrock 4xx would be retried.
            raise _classify(e) from e

        # invoke_model returns a StreamingBody, not parsed JSON — .read() it once.
        payload = json.loads(resp["body"].read())
        # NOT payload["content"][0]: Sonnet 5.5 / Haiku 5.5 think by default, so
        # block 0 is often a `thinking` block with no "text" key (KeyError).
        text = _first_text_block(
            [(b.get("type", "text"), b.get("text")) for b in payload["content"]],
            payload.get("stop_reason"),
        )
        # Bedrock has no constrained-decoding mode for Anthropic models, so the
        # model routinely wraps its JSON in a markdown fence. See _strip_json_fences.
        parsed = json.loads(_strip_json_fences(text))
        usage = payload["usage"]
        return parsed, usage["input_tokens"], usage["output_tokens"]


# ---------------------------------------------------------------------------
# Factory: config in -> provider out. This is the "switch clouds via config".
# ---------------------------------------------------------------------------
_PROVIDERS: dict[str, type[BaseLLMProvider]] = {
    "anthropic": AnthropicProvider,
    "azure_openai": AzureOpenAIProvider,
    "vertex_gemini": VertexGeminiProvider,
    "bedrock": BedrockProvider,
}


def get_provider(config: ProviderConfig) -> BaseLLMProvider:
    """Return the provider implementation named by `config.provider`.

    Callers do `get_provider(cfg).generate(prompt, schema)` and never import a
    concrete provider class — so adding/swapping a provider is a table + config
    change, nothing else.
    """
    try:
        cls = _PROVIDERS[config.provider]
    except KeyError:
        raise ValueError(
            f"unknown provider {config.provider!r}; "
            f"known: {sorted(_PROVIDERS)}"
        ) from None
    # Checked HERE, at the single choke point every orchestration goes through,
    # rather than in each provider's __init__ — so a new provider cannot forget
    # it. Runs before any network call and before any spend (follow-up D1).
    _check_model_is_priced(config.model)
    return cls(config)
