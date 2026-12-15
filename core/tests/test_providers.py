# ============================================================================
# core/tests/test_providers.py — the provider abstraction, LLM fully mocked.
# ----------------------------------------------------------------------------
# We never hit a real cloud (no keys, no network in CI). Instead we
# override each provider's _raw_generate (the only method that touches an SDK)
# to return a canned (dict, in_tokens, out_tokens). That proves the shared
# machinery — retry, timing, validation, cost, and normalization — behaves
# identically no matter which provider is behind the interface.
# ============================================================================
import json
import sys
import types

import pytest

from core.policy_engine import PolicyReply
from core.providers import (
    PRICING_PER_1K,
    AnthropicProvider,
    AzureOpenAIProvider,
    BaseLLMProvider,
    BedrockProvider,
    LLMProvider,
    PermanentProviderError,
    ProviderConfig,
    TransientProviderError,
    VertexGeminiProvider,
    _classify,
    _first_text_block,
    _strip_json_fences,
    estimate_cost,
    get_provider,
)

# A canned structured reply every mocked provider will "return".
CANNED_REPLY = {"eligible": True, "confidence": 0.9, "reasons": ["within window"]}


def _cfg(provider: str, model: str = "claude-opus-4-8") -> ProviderConfig:
    return ProviderConfig(provider=provider, model=model, api_key="dummy")


@pytest.mark.parametrize(
    "cls,name",
    [
        (AnthropicProvider, "anthropic"),
        (AzureOpenAIProvider, "azure_openai"),
        (VertexGeminiProvider, "vertex_gemini"),
        (BedrockProvider, "bedrock"),
    ],
)
def test_all_providers_normalize_to_same_validated_object(cls, name, monkeypatch):
    """Same prompt + schema -> a validated PolicyReply from every provider,
    with provider-tagged audit provenance. This is the provider abstraction proven in a test."""
    provider = cls(_cfg(name))
    # Replace the only SDK-touching method with a canned response.
    monkeypatch.setattr(provider, "_raw_generate", lambda p, s: (CANNED_REPLY, 120, 30))

    result = provider.generate("some prompt", PolicyReply)

    assert isinstance(result.data, PolicyReply)     # normalized + validated
    assert result.data.eligible is True
    assert result.data.confidence == 0.9
    assert result.audit.provider == name            # provenance tagged per provider
    assert result.audit.input_tokens == 120
    assert result.audit.output_tokens == 30
    assert result.audit.latency_ms >= 0.0


def test_provider_satisfies_protocol():
    """A concrete provider is structurally an LLMProvider (runtime_checkable)."""
    assert isinstance(AnthropicProvider(_cfg("anthropic")), LLMProvider)


def test_invalid_reply_raises_validation_error(monkeypatch):
    """A malformed model reply is rejected at validation — we never route on garbage."""
    provider = AnthropicProvider(_cfg("anthropic"))
    # confidence 1.5 violates the PolicyReply [0,1] bound.
    bad = {"eligible": True, "confidence": 1.5, "reasons": []}
    monkeypatch.setattr(provider, "_raw_generate", lambda p, s: (bad, 1, 1))
    with pytest.raises(Exception):  # pydantic.ValidationError
        provider.generate("p", PolicyReply)


def test_transient_error_is_retried_then_succeeds(monkeypatch):
    """tenacity retries a TransientProviderError and succeeds on a later attempt."""
    calls = {"n": 0}

    def flaky(prompt, schema):
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientProviderError("rate limited")
        return CANNED_REPLY, 10, 5

    provider = AnthropicProvider(_cfg("anthropic"))
    monkeypatch.setattr(provider, "_raw_generate", flaky)
    # Neutralize backoff sleeps so the test is fast.
    monkeypatch.setattr("core.providers.time.sleep", lambda *_a, **_k: None, raising=False)

    result = provider.generate("p", PolicyReply)
    assert result.data.eligible is True
    assert calls["n"] == 3           # failed twice, succeeded on the third


class TestFactoryAndCost:
    def test_get_provider_returns_right_class(self):
        assert isinstance(get_provider(_cfg("azure_openai", "gpt-4o")), AzureOpenAIProvider)

    def test_unknown_provider_raises(self):
        with pytest.raises(ValueError):
            get_provider(_cfg("does_not_exist"))

    def test_estimate_cost_uses_pricing_table(self):
        # gpt-4o = (0.005, 0.015)/1k -> 1000 in + 1000 out = 0.005 + 0.015 = 0.02
        assert estimate_cost("gpt-4o", 1000, 1000) == pytest.approx(0.02)

    def test_estimate_cost_unknown_model_is_zero(self):
        assert estimate_cost("mystery-model", 1000, 1000) == 0.0


# ---------------------------------------------------------------------------
# Error classification + the temperature capability.
# ---------------------------------------------------------------------------
# REGRESSION GUARD for the 2026-08-04 bug: an HTTP 400 ("`temperature` is
# deprecated for this model") was wrapped as TRANSIENT, so tenacity retried a
# request that could never succeed, and the Strands agent retried the failing
# tool on top of that — ~9 billable calls for one bad parameter. These tests
# pin both halves of the fix: correct classification, and no retry on permanent.
# ---------------------------------------------------------------------------
class _FakeStatusError(Exception):
    """Stand-in for anthropic/openai APIStatusError, which expose `.status_code`.

    We duck-type instead of importing a real SDK error so these tests need no
    cloud SDK installed — the same constraint the providers themselves honor.
    """

    def __init__(self, status_code: int, message: str = "boom"):
        super().__init__(message)
        self.status_code = status_code


class TestErrorClassification:
    @pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
    def test_client_errors_are_permanent(self, status):
        assert isinstance(_classify(_FakeStatusError(status)), PermanentProviderError)

    @pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 529])
    def test_rate_limits_timeouts_and_server_errors_stay_transient(self, status):
        # 408/429 are 4xx but genuinely worth retrying — the point of the
        # explicit allow-list rather than a blanket `400 <= status < 500`.
        assert isinstance(_classify(_FakeStatusError(status)), TransientProviderError)

    def test_unclassifiable_errors_default_to_transient(self):
        """THE SAFETY PROPERTY: unknown errors keep the old retry behavior.

        This is what makes the change strictly additive — it can only make
        KNOWN-permanent failures fail faster, never silently drop a retry from
        an error type we did not anticipate.
        """
        assert isinstance(_classify(RuntimeError("who knows")), TransientProviderError)

    def test_google_style_code_attribute_is_read(self):
        """google.api_core errors carry `.code` rather than `.status_code`."""
        exc = type("GoogleErr", (Exception,), {"code": 400})()
        assert isinstance(_classify(exc), PermanentProviderError)

    @pytest.mark.parametrize("status", [400, 403, 404])
    def test_google_genai_client_error_shape_is_classified_permanent(self, status):
        """MIGRATION GUARD (Day 8): google-genai errors must stay non-retryable.

        Verified live 2026-08-04 against Vertex: `google.genai.errors.ClientError`
        exposes the HTTP status as an int on `.code` and has NO `.status_code`
        attribute at all — the opposite of the anthropic/openai shape. `_classify`
        already falls back to `.code`, so the migration needed no change to it.

        This test exists because the failure mode is invisible: if a future SDK
        version renames `.code`, `_classify` silently falls through to TRANSIENT
        and every permanent 4xx gets retried three times again — the exact cost
        bug DECISIONS #25 fixed. Nothing would raise; the bill would just grow.
        Reproduced without importing the SDK, matching the duck-typing rule.
        """
        exc = type("ClientError", (Exception,), {"code": status, "status": "PERMISSION_DENIED"})()
        assert isinstance(_classify(exc), PermanentProviderError)

    def test_google_genai_server_error_stays_transient(self):
        """Contrast: a 5xx from the same SDK shape must still be retried."""
        exc = type("ServerError", (Exception,), {"code": 503})()
        assert isinstance(_classify(exc), TransientProviderError)

    def test_permanent_error_preserves_the_original_message(self):
        # Diagnosis depends on the provider's own words surviving the rewrap.
        err = _classify(_FakeStatusError(400, "`temperature` is deprecated for this model"))
        assert "temperature" in str(err) and "400" in str(err)


class TestPermanentErrorsAreNotRetried:
    def test_permanent_error_is_raised_after_exactly_one_attempt(self):
        """The cost fix, pinned: 1 call, not 3."""
        calls = {"n": 0}

        class P(AnthropicProvider):
            def _raw_generate(self, prompt, schema):
                calls["n"] += 1
                raise PermanentProviderError("HTTP 400: bad parameter")

        with pytest.raises(PermanentProviderError):
            P(_cfg("anthropic")).generate("p", PolicyReply)
        assert calls["n"] == 1, "a permanent error must not be retried"

    def test_transient_error_still_retries(self):
        """Contrast case — the existing retry behavior must be untouched."""
        calls = {"n": 0}

        class P(AnthropicProvider):
            def _raw_generate(self, prompt, schema):
                calls["n"] += 1
                raise TransientProviderError("503")

        with pytest.raises(TransientProviderError):
            P(_cfg("anthropic")).generate("p", PolicyReply)
        assert calls["n"] == 3


class TestTemperatureCapability:
    """`temperature` must be OMITTED for model families that reject or dislike it."""

    @pytest.mark.parametrize(
        "model,supported",
        [
            ("claude-opus-4-8", False),   # verified live: HTTP 400, deprecated
            ("claude-opus-5", False),
            ("claude-opus-5-5", False),   # current Anthropic-direct default
            ("claude-3-5-sonnet", True),  # older family still honors it
            ("claude-sonnet-4-6", True),
            # Current generation rejects non-default sampling (HTTP 400). The rule
            # is an allowlist, so these and any future family default to omitting.
            ("claude-sonnet-5-5", False),
            ("claude-haiku-5-5", False),
        ],
    )
    def test_anthropic(self, model, supported):
        assert AnthropicProvider._supports_temperature(model) is supported

    @pytest.mark.parametrize(
        "model,supported",
        [
            ("gpt-5-chat", False),  # verified live: only default (1) allowed
            ("o3-mini", False),
            ("gpt-4o", True),
        ],
    )
    def test_azure(self, model, supported):
        assert AzureOpenAIProvider._supports_temperature(model) is supported

    def test_azure_temperature_lock_tracks_the_completion_tokens_families(self):
        """The two Azure quirks travel together; guard against the lists drifting."""
        for m in ("gpt-5-chat", "o1-preview", "gpt-4o"):
            assert AzureOpenAIProvider._supports_temperature(m) is not (
                AzureOpenAIProvider._uses_completion_tokens(m)
            )

    @pytest.mark.parametrize(
        "model,supported",
        [
            ("gemini-3-pro", False),   # accepted by the API but degrades (looping)
            ("gemini-1.5-pro", True),
        ],
    )
    def test_vertex(self, model, supported):
        assert VertexGeminiProvider._supports_temperature(model) is supported


def test_base_provider_is_abstract():
    """BaseLLMProvider can't be instantiated directly — _raw_generate is abstract."""
    with pytest.raises(TypeError):
        BaseLLMProvider(_cfg("anthropic"))  # type: ignore[abstract]


# ---------------------------------------------------------------------------
# Bedrock (Day 7). These pin behaviors verified against the live service on
# 2026-08-05 as user `returns-agent-cli` — see deploy/aws/iam-instructions.md.
# No boto3 required: everything here is either pure logic or duck-typed.
# ---------------------------------------------------------------------------
class TestBedrockModelIdGate:
    """The `us.` inference-profile prefix is MANDATORY for current Claude models.

    This is the failure most likely to reach a client's deployment, because the
    bare model id IS returned by ListFoundationModels and therefore looks valid
    right up until the first invoke. Live error, 2026-08-05:
        ValidationException: Invocation of model ID
        anthropic.claude-sonnet-4-5-20250929-v1:0 with on-demand throughput
        isn't supported.
    """

    def test_prefixed_id_is_accepted(self):
        BedrockProvider._check_model_id("us.anthropic.claude-sonnet-4-5-20250929-v1:0")

    def test_bare_modern_id_is_rejected_before_any_network_call(self):
        with pytest.raises(PermanentProviderError) as exc:
            BedrockProvider._check_model_id("anthropic.claude-sonnet-4-5-20250929-v1:0")
        # The message must be self-service: it names the exact id to use, and it
        # surfaces the data-residency consequence rather than hiding it.
        assert "us.anthropic.claude-sonnet-4-5-20250929-v1:0" in str(exc.value)
        assert "CROSS-REGION" in str(exc.value)

    def test_rejection_is_permanent_not_transient(self):
        """Must NOT be retried: 3 attempts with backoff cannot fix a model id."""
        assert not isinstance(
            PermanentProviderError("x"), TransientProviderError
        )
        with pytest.raises(PermanentProviderError):
            BedrockProvider._check_model_id("anthropic.claude-opus-5")

    def test_legacy_claude_3_ids_still_allowed(self):
        """Claude 3-era models do support bare on-demand invocation."""
        BedrockProvider._check_model_id("anthropic.claude-3-haiku-20240307-v1:0")

    @pytest.mark.parametrize("model,supported", [
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", True),
        # The profile prefix must be stripped before the family test, or an
        # opus model would wrongly be sent a `temperature` it rejects with a 400.
        ("us.anthropic.claude-opus-5", False),
        ("anthropic.claude-opus-4-8", False),
        ("us.anthropic.claude-sonnet-5-5", False),   # current Bedrock default
        ("us.anthropic.claude-haiku-5-5", False),
    ])
    def test_temperature_capability_sees_through_the_prefix(self, model, supported):
        assert BedrockProvider._supports_temperature(model) is supported


class TestBedrockPricingIsNotSilentlyZero:
    """A missing PRICING_PER_1K key does not crash — it reports $0.00 forever.

    That is the documented fallback (follow-up D1), and it is exactly why the
    PREFIXED id must be in the table: BedrockProvider requires `us.`-prefixed
    ids, so pricing keyed only on the bare id would under-report every AWS call
    to zero and quietly invalidate Day 10's cost comparison.
    """

    def test_prefixed_model_id_is_priced(self):
        # 1000 in + 1000 out at (0.003, 0.015) -> 0.018
        cost = estimate_cost("us.anthropic.claude-sonnet-4-5-20250929-v1:0", 1000, 1000)
        assert cost == pytest.approx(0.018)
        assert cost > 0.0, "a priced model must never fall through to the 0.0 default"

    def test_bedrock_provider_is_registered_with_factory(self):
        cfg = ProviderConfig(
            provider="bedrock",
            model="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            endpoint="us-east-1",
        )
        assert isinstance(get_provider(cfg), BedrockProvider)


class TestBotocoreErrorClassification:
    """REGRESSION GUARD for a bug caught before it shipped, 2026-08-05.

    botocore's ClientError exposes NO `.status_code` and NO `.code` — its status
    lives at `.response["ResponseMetadata"]["HTTPStatusCode"]`. Before this
    branch existed, `_classify`'s safety default sent every Bedrock 4xx down the
    TRANSIENT path, so a ValidationException would be retried 3x with backoff:
    the same compounding waste documented on PermanentProviderError, arriving
    through a different SDK.
    """

    class _FakeClientError(Exception):
        """Duck-typed botocore ClientError — no boto3 import needed."""

        def __init__(self, status: int, message: str = "boom"):
            super().__init__(message)
            self.response = {
                "Error": {"Code": "ValidationException", "Message": message},
                "ResponseMetadata": {"HTTPStatusCode": status},
            }

    def test_400_validation_exception_is_permanent(self):
        exc = self._FakeClientError(400, "on-demand throughput isn't supported")
        assert isinstance(_classify(exc), PermanentProviderError)

    def test_403_access_denied_is_permanent(self):
        """An IAM/model-access denial cannot be fixed by waiting."""
        assert isinstance(_classify(self._FakeClientError(403)), PermanentProviderError)

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_throttling_and_5xx_stay_transient(self, status):
        """ThrottlingException (429) and service errors SHOULD be retried."""
        assert isinstance(_classify(self._FakeClientError(status)), TransientProviderError)

    def test_malformed_response_attribute_does_not_crash_the_classifier(self):
        """A non-botocore exception that happens to carry `.response` is safe.

        The classifier must degrade to the TRANSIENT default rather than raising
        while handling an error — an exception thrown inside error handling loses
        the original failure and is disproportionately hard to debug.
        """
        exc = RuntimeError("unrelated")
        exc.response = "not a dict"  # type: ignore[attr-defined]
        assert isinstance(_classify(exc), TransientProviderError)

        exc2 = RuntimeError("unrelated")
        exc2.response = {"ResponseMetadata": None}  # type: ignore[attr-defined]
        assert isinstance(_classify(exc2), TransientProviderError)


class TestJsonFenceStripping:
    """Bedrock has no constrained-decoding mode, so JSON arrives fenced.

    Observed live 2026-08-05: asked to "return ONLY valid JSON", the model
    replied with ```json ... ``` — a fair reading of the instruction that
    json.loads cannot parse. Verified fixed by a live call in the same session.
    """

    def test_strips_labelled_fence(self):
        assert _strip_json_fences('```json\n{"a": 1}\n```') == '{"a": 1}'

    def test_strips_bare_fence(self):
        assert _strip_json_fences('```\n{"a": 1}\n```') == '{"a": 1}'

    def test_leaves_plain_json_untouched(self):
        assert _strip_json_fences('{"a": 1}') == '{"a": 1}'
        assert _strip_json_fences('  {"a": 1}  ') == '{"a": 1}'

    def test_does_not_hunt_for_json_inside_prose(self):
        """Must NOT try to extract JSON from surrounding commentary.

        Guessing which braces are "the answer" risks routing a refund decision on
        a fragment the model did not intend as its reply. Passing prose straight
        through means json.loads fails loudly instead — the safe direction, since
        a crash is visible and a wrong determination is not.
        """
        prose = 'Sure! Here is the answer: {"a": 1} — hope that helps.'
        assert _strip_json_fences(prose) == prose

    def test_unterminated_fence_is_passed_through_not_guessed(self):
        """A truncated reply (hit max_tokens mid-JSON) must still fail loudly."""
        out = _strip_json_fences('```json\n{"a": 1')
        assert out == '{"a": 1'


class TestUnpricedModelIsRefusedAtConstruction:
    """REGRESSION GUARD for follow-up D1, fixed 2026-08-05.

    `estimate_cost` returns 0.0 for a model with no PRICING_PER_1K entry, and
    that 0.0 is indistinguishable from a call that genuinely cost nothing. Day
    10 compares cost-per-determination across five orchestrations, so one
    unpriced model would make a framework look dramatically cheaper than it is —
    wrong in the direction that looks like good news, which is the direction
    nobody investigates.

    The fix deliberately fires at CONSTRUCTION, not at costing time: raising
    inside estimate_cost would abort an eval run after ~40 of 60 calls had
    already been billed. Failing here costs nothing because nothing has been
    called yet.
    """

    def test_unpriced_model_raises(self, monkeypatch):
        monkeypatch.delenv("RETURNS_ALLOW_UNPRICED_MODEL", raising=False)
        with pytest.raises(ValueError) as exc:
            get_provider(_cfg("anthropic", "claude-not-in-the-table"))
        msg = str(exc.value)
        # Must be self-service: name the table and the escape hatch.
        assert "PRICING_PER_1K" in msg
        assert "RETURNS_ALLOW_UNPRICED_MODEL" in msg

    def test_priced_model_is_fine(self, monkeypatch):
        monkeypatch.delenv("RETURNS_ALLOW_UNPRICED_MODEL", raising=False)
        assert isinstance(get_provider(_cfg("anthropic", "claude-opus-4-8")), AnthropicProvider)

    def test_escape_hatch_allows_an_unpriced_model(self, monkeypatch):
        """The hatch exists for deliberate experiments; runs using it
        under-report cost and must not feed a comparison table."""
        monkeypatch.setenv("RETURNS_ALLOW_UNPRICED_MODEL", "1")
        assert isinstance(get_provider(_cfg("anthropic", "brand-new-model")), AnthropicProvider)

    def test_unknown_provider_still_wins_over_pricing_error(self, monkeypatch):
        """A bad provider name is reported as such, not masked by the price check."""
        monkeypatch.delenv("RETURNS_ALLOW_UNPRICED_MODEL", raising=False)
        with pytest.raises(ValueError) as exc:
            get_provider(_cfg("does_not_exist", "also-unpriced"))
        assert "unknown provider" in str(exc.value)

    @pytest.mark.parametrize("model", [
        "claude-opus-5-5",                                # langgraph + strands default
        "gpt-5-chat",                              # azure deployment name
        "gemini-2.5-flash",                               # adk default
        "us.anthropic.claude-sonnet-5-5",                 # bedrock / lambda default
        "us.anthropic.claude-haiku-5-5",                  # documented cheaper override
    ])
    def test_every_shipped_default_model_is_priced(self, model):
        """The check is only safe if no app's DEFAULT model trips it.

        Verified 2026-08-05 against each orchestration's main.py. NOTE these are
        DEFAULTS — an env override (GOOGLE_GENAI_MODEL, AZURE_OPENAI_DEPLOYMENT,
        BEDROCK_MODEL_ID) to an unpriced model will now fail at startup. That is
        the intended behavior change: previously it ran and reported $0.00.
        """
        assert model in PRICING_PER_1K


class TestAnthropicFenceHandling:
    """AnthropicProvider parses free text (no native structured-output mode),
    so it has the same markdown-fence exposure Bedrock demonstrated live.

    Applying _strip_json_fences there is behavior-PRESERVING: it returns
    unfenced text unchanged apart from whitespace, which json.loads already
    tolerates. It can only rescue input that would otherwise raise.
    """

    def test_fence_stripping_is_a_noop_on_the_replies_seen_today(self):
        plain = '{"eligible": true, "confidence": 0.9, "reasons": []}'
        assert json.loads(_strip_json_fences(plain)) == json.loads(plain)

    def test_anthropic_now_survives_a_fenced_reply(self, monkeypatch):
        """The exact shape Bedrock returned on 2026-08-05, through Anthropic."""
        fenced = '```json\n' + json.dumps(CANNED_REPLY) + '\n```'

        class _Msg:
            content = [type("B", (), {"text": fenced})()]
            usage = type("U", (), {"input_tokens": 10, "output_tokens": 5})()

        class _Client:
            class messages:
                @staticmethod
                def create(**kwargs):
                    return _Msg()

        fake = types.SimpleNamespace(Anthropic=lambda **kw: _Client())
        monkeypatch.setitem(sys.modules, "anthropic", fake)

        provider = AnthropicProvider(_cfg("anthropic"))
        result = provider.generate("prompt", PolicyReply)
        assert result.data.confidence == CANNED_REPLY["confidence"]


class TestThinkingFirstReplies:
    """Claude Sonnet 5.5 / Haiku 5.5 think by default, so a reply's FIRST content
    block is usually `thinking`, not `text`. Both providers used to read
    content[0] and would have failed (KeyError on Bedrock, empty text on
    Anthropic-direct). Added 2026-12-14 with the move to the 5.5 models.
    """

    def test_text_block_after_thinking_is_found(self):
        blocks = [("thinking", ""), ("text", '{"a": 1}')]
        assert _first_text_block(blocks, "end_turn") == '{"a": 1}'

    def test_untyped_block_counts_as_text(self):
        """Older SDK shapes and test fakes carry no `type`; callers map them to text."""
        assert _first_text_block([("text", "x")], None) == "x"

    @pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal"])
    def test_no_text_block_is_a_permanent_error_naming_the_reason(self, stop_reason):
        """Retrying the identical request cannot help, so it must not be retried."""
        with pytest.raises(PermanentProviderError) as exc:
            _first_text_block([("thinking", "")], stop_reason)
        assert stop_reason in str(exc.value)

    def test_anthropic_provider_parses_a_thinking_first_reply(self, monkeypatch):
        class _Msg:
            content = [
                types.SimpleNamespace(type="thinking", thinking=""),
                types.SimpleNamespace(type="text", text=json.dumps(CANNED_REPLY)),
            ]
            stop_reason = "end_turn"
            usage = types.SimpleNamespace(input_tokens=10, output_tokens=5)

        class _Client:
            class messages:
                @staticmethod
                def create(**kwargs):
                    assert "temperature" not in kwargs, "5.5 models reject temperature"
                    return _Msg()

        monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=lambda **kw: _Client()))
        result = AnthropicProvider(_cfg("anthropic", "claude-sonnet-5-5")).generate("p", PolicyReply)
        assert result.data.confidence == CANNED_REPLY["confidence"]


def test_opus_list_prices_match_anthropic_pricing_page():
    """Regression guard: Opus 4.8 was once priced at $15/$75 (3x too high), which
    made every Anthropic-path run look ~3x more expensive in the cost comparison.
    Values are per 1K tokens; source https://platform.claude.com/docs/en/about-claude/pricing
    """
    assert PRICING_PER_1K["claude-opus-5-5"] == (0.004, 0.020)
    assert PRICING_PER_1K["claude-opus-4-8"] == (0.005, 0.025)
