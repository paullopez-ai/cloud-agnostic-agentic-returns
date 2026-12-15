# ============================================================================
# tests/test_aws_lambda.py — the AWS Lambda entry point (Day 7, follow-up A5)
# ----------------------------------------------------------------------------
# These tests run OFFLINE and cost nothing: `run_return_agent` is monkeypatched,
# so no Bedrock call, no MCP subprocess, no AWS credentials. The live path was
# verified separately on 2026-08-05 (RET-00017 -> auto_approve, $0.004083).
#
# WHAT THESE PIN, in order of importance:
#   1. A violated audit invariant WITHHOLDS the determination. This is the money
#      guard: it is what stops an "auto_approve" of unverified provenance from
#      reaching a caller and moving real funds.
#   2. Bad input is a 400, not a 500 — retrying it unchanged cannot succeed.
#   3. The API Gateway contract: the body arrives as a STRING, not a dict.
# ============================================================================
from __future__ import annotations

import json

import pytest

VALID_BODY = {
    "request_id": "RET-00017", "order_id": "ORD-00108", "customer_id": "CUST-0149",
    "item_sku": "SKU-00108-0", "category": "holiday-extended",
    "reason": "damaged in transit", "request_date": "2026-07-25",
}


@pytest.fixture
def lam(monkeypatch):
    """Import the handler with cold-start side effects neutralized.

    The module builds a provider and a strands model at import time (Lambda cold
    start). Neither touches the network when constructed, so import is safe — but
    AUDIT_TABLE must stay unset or it would build a real DynamoDB resource.
    """
    monkeypatch.delenv("AUDIT_TABLE", raising=False)
    from strands_app import aws_lambda

    return aws_lambda


def _event(body):
    """An API Gateway HTTP API v2.0 event. Note `body` is a STRING."""
    return {"body": body if isinstance(body, str) else json.dumps(body)}


class TestInputValidation:
    def test_malformed_json_is_400(self, lam):
        r = lam.handler(_event("{not json"), None)
        assert r["statusCode"] == 400
        assert "not valid JSON" in json.loads(r["body"])["error"]

    def test_schema_violation_is_400_not_500(self, lam):
        """A caller error must not be reported as a server error.

        Same classification discipline core/providers.py applies to provider
        failures: 4xx means "your request is wrong", and retrying it identically
        cannot help. Mislabelling it 500 sends the caller into a retry loop.
        """
        r = lam.handler(_event({"request_id": "only-this-field"}), None)
        assert r["statusCode"] == 400
        assert json.loads(r["body"])["error"] == "invalid ReturnRequest"

    def test_missing_body_is_400(self, lam):
        assert lam.handler({}, None)["statusCode"] == 400


class TestAuditInvariantIsEnforcedAtTheBoundary:
    """THE money guard. A determination whose outcome does not match
    core.routing.route() is WITHHELD rather than returned.

    Worth being explicit about why this is checked here and not only inside the
    agent: this handler is the last code that runs before a determination leaves
    the system. If the invariant fails, something upstream produced an outcome we
    cannot vouch for — and "auto_approve" moves money without a human.
    """

    def test_violation_withholds_the_determination(self, lam, monkeypatch):
        from core.domain import Determination

        # An outcome that routing would never produce for these scores:
        # confidence 0.1 is below the 0.60 deny threshold, yet claims approval.
        bogus = Determination(
            outcome="auto_approve", confidence=0.1, fraud_score=0.99,
            reasons=["fabricated"], refund_amount=999.0, currency="USD",
        )
        monkeypatch.setattr(lam, "run_return_agent", lambda *a, **k: bogus)

        r = lam.handler(_event(VALID_BODY), None)
        assert r["statusCode"] == 500
        body = json.loads(r["body"])
        assert "audit invariant" in body["error"]
        # The refund amount must NOT be echoed back to the caller.
        assert "999" not in r["body"]

    def test_consistent_determination_is_returned(self, lam, monkeypatch):
        from core.domain import Determination
        from core.routing import route

        # Build one that satisfies the invariant by construction.
        confidence, fraud = 0.95, 0.0
        good = Determination(
            outcome=route(confidence, fraud), confidence=confidence,
            fraud_score=fraud, reasons=["within window"],
            refund_amount=144.0, currency="USD",
        )
        monkeypatch.setattr(lam, "run_return_agent", lambda *a, **k: good)

        r = lam.handler(_event(VALID_BODY), None)
        assert r["statusCode"] == 200
        assert json.loads(r["body"])["refund_amount"] == 144.0


class TestUpstreamFailureIsNot500:
    def test_provider_failure_is_502(self, lam, monkeypatch):
        """Bedrock/MCP failing is a BAD UPSTREAM, not a broken handler.

        The distinction is what tells an on-call engineer at 3am whether to look
        at this code or at AWS.
        """
        def boom(*a, **k):
            raise RuntimeError("bedrock unavailable")

        monkeypatch.setattr(lam, "run_return_agent", boom)
        r = lam.handler(_event(VALID_BODY), None)
        assert r["statusCode"] == 502


class TestDynamoDbAuditSink:
    """DynamoDB rejects Python floats; every audit event is full of them."""

    def test_floats_become_decimals_recursively(self, lam):
        from decimal import Decimal

        out = lam.DynamoDbAuditSink._to_dynamo(
            {"confidence": 0.85, "nested": {"cost_usd": 0.004083},
             "list": [1.5, "x"], "kept": "str"}
        )
        assert out["confidence"] == Decimal("0.85")
        assert out["nested"]["cost_usd"] == Decimal("0.004083")
        assert out["list"][0] == Decimal("1.5")
        assert out["kept"] == "str"

    def test_decimal_conversion_avoids_binary_float_noise(self, lam):
        """Decimal(str(0.85)) is exact; Decimal(0.85) is 0.8500000000000000888..."""
        from decimal import Decimal

        assert lam.DynamoDbAuditSink._to_dynamo(0.85) == Decimal("0.85")
        assert str(lam.DynamoDbAuditSink._to_dynamo(0.85)) == "0.85"

    def test_write_failure_never_breaks_the_determination(self, lam):
        """A logging outage must not become a customer-facing failure.

        DELIBERATE trade-off (see the comment on DynamoDbAuditSink.write): the
        determination is already computed and correct, and core/audit.py still
        emits the event to CloudWatch. A client under a write-before-act
        regulatory obligation would need the opposite behavior.
        """
        sink = lam.DynamoDbAuditSink.__new__(lam.DynamoDbAuditSink)

        class _Boom:
            def put_item(self, **kwargs):
                raise RuntimeError("throttled")

        sink._table = _Boom()
        sink.write({"request_id": "RET-1", "confidence": 0.9})  # must not raise


class TestRunContextIsPerInvocation:
    """DECISIONS #34 — the audit sort key must differ between invocations.

    A warm Lambda container serves many requests from one process. If the run id
    were set at cold start, every request that container handled would share it,
    and two invocations for the same request_id would OVERWRITE each other in
    DynamoDB with no error. These tests pin the fix at the handler boundary.
    """

    class _Ctx:
        """Stand-in for the Lambda context object (only the field we use)."""

        def __init__(self, request_id):
            self.aws_request_id = request_id

    def _run(self, lam, monkeypatch, ctx):
        from core.audit import get_run_context

        seen = {}

        def _capture(*_a, **_k):
            seen["run_id"] = get_run_context()
            raise RuntimeError("stop after capturing")  # short-circuit; 502 is fine

        monkeypatch.setattr(lam, "run_return_agent", _capture)
        lam.handler(_event(VALID_BODY), ctx)
        return seen["run_id"]

    def test_run_id_comes_from_the_invocation_not_cold_start(self, lam, monkeypatch):
        first = self._run(lam, monkeypatch, self._Ctx("aaaa-1111"))
        second = self._run(lam, monkeypatch, self._Ctx("bbbb-2222"))
        assert first != second, "warm container reused a run id — rows would overwrite"
        assert "aaaa-1111" in first and "bbbb-2222" in second

    def test_run_id_names_the_framework(self, lam, monkeypatch):
        """The Day 10 table compares frameworks, so the row must say which one."""
        assert self._run(lam, monkeypatch, self._Ctx("cccc-3333")).startswith("strands#")

    def test_missing_context_does_not_crash_the_handler(self, lam, monkeypatch):
        """`sam local invoke` and unit tests may pass None for context."""
        assert self._run(lam, monkeypatch, None).startswith("strands#")
