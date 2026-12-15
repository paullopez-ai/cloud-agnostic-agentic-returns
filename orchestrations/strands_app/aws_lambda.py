# ============================================================================
# orchestrations/strands_app/aws_lambda.py — the AWS Lambda entry point (Day 7)
# ----------------------------------------------------------------------------
# Turns the Strands returns agent into an HTTP service: one POST = one return
# request = one Determination. Fronted by API Gateway HTTP API and deployed as a
# container image by `deploy/aws/template.yaml`.
#
#   POST /determine
#     {"request_id":"RET-00007","order_id":"ORD-...","customer_id":"CUST-...",
#      "item_sku":"SKU-...","category":"footwear","reason":"too small",
#      "request_date":"2026-03-01"}
#   -> 200 {"outcome":"human_review","confidence":0.72,"fraud_score":0.31,
#           "reasons":[...],"refund_amount":60.0,"audit":{...}}
#
# WHY THIS FILE LIVES IN THE APP, NOT IN core/:
#   It imports boto3 and knows about Lambda, DynamoDB and API Gateway. CLAUDE.md
#   allows cloud SDKs in `core/providers.py` ONLY. The audit persistence seam
#   (core/audit.py's `set_audit_sink`) exists precisely so the cloud-specific
#   adapter can live out here — see DynamoDbAuditSink below.
#
# WHY A SEPARATE FILE FROM main.py:
#   `main.py` is a BATCH runner: it loops all 60 synthetic requests and exits.
#   That shape is right for local comparison runs and wrong for a request/response
#   service. Keeping them separate means the Day-10 eval harness and the deployed
#   service cannot drift into each other's assumptions.
#
# BUSINESS CONSEQUENCE — READ THIS BEFORE CHANGING THE HANDLER:
#   The `outcome` this returns decides whether a refund is auto-approved (money
#   moves without a human), sent to human review (a person is paid to look), or
#   denied (the customer is refused). The outcome is NEVER taken from the model:
#   it comes from `core.routing.route()` via `run_return_agent`, using the
#   thresholds locked in CLAUDE.md. This handler must not post-process, override,
#   or "sanity check" that outcome — doing so would move the compliance decision
#   out of the audited path and into an unreviewed HTTP layer.
#
#   Lambda:   https://docs.aws.amazon.com/lambda/latest/dg/python-handler.html
#   HTTP API: https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-develop-integrations-lambda.html
# ============================================================================
from __future__ import annotations

import json
import os
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from core.audit import set_audit_sink, set_run_context
from core.domain import ReturnRequest
from core.providers import ProviderConfig, get_provider
from strands_app.agent import audit_invariant_holds, run_return_agent

# ---------------------------------------------------------------------------
# Configuration, read once at COLD START (module import), not per request.
# ---------------------------------------------------------------------------
# Lambda reuses a warm container across invocations, so module-level work is
# amortized. These are plain env vars set by template.yaml — NOT secrets. There
# is deliberately no API key here: on AWS the Lambda's IAM ROLE is the
# credential (boto3 picks it up automatically), which is how this deployment
# satisfies CLAUDE.md's "secrets via each cloud's secret manager only" rule by
# having no secret to manage at all.
BEDROCK_REGION = os.environ.get("BEDROCK_REGION", "us-east-1")

# The `us.` prefix is MANDATORY and is not decoration — it selects a CROSS-REGION
# inference profile, so requests may be served from any US region. That is a data
# residency decision; it is spelled out here and in template.yaml rather than
# hidden, and BedrockProvider refuses a bare model id rather than adding the
# prefix silently (DECISIONS #31).
#
# Default is Claude Sonnet 5.5 (updated 2026-12-14 from the deprecated Sonnet 4.5).
# For a cheaper run, set BEDROCK_MODEL_ID=us.anthropic.claude-haiku-5-5.
#   IDs: https://platform.claude.com/docs/en/build-with-claude/claude-on-amazon-bedrock-legacy
# In production the template.yaml BedrockModelId parameter sets this env var, so
# that default must be kept in step with this one.
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-5-5")

AUDIT_TABLE = os.environ.get("AUDIT_TABLE")


class DynamoDbAuditSink:
    """Persist one audit event per determination to DynamoDB.

    Installed via `core.audit.set_audit_sink` at cold start. This is the AWS
    counterpart to Day 5's Azure Table Storage sink, and the reason `core/` needs
    no `boto3` import: core emits a plain dict, the deployment layer decides where
    it lands.
      docs: https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/dynamodb/table/put_item.html

    GOTCHA — DynamoDB REJECTS Python floats. The SDK requires `Decimal` for
    numeric attributes, and every audit event carries floats (confidence,
    fraud_score, cost_usd, latency_ms). Passing them straight through raises
    `TypeError: Float types are not supported`. `_to_dynamo` converts via `str()`
    rather than `Decimal(float)` because the latter preserves binary
    floating-point noise (Decimal(0.85) -> 0.8500000000000000888...), which would
    make audit rows ugly and comparisons unreliable.
    """

    def __init__(self, table_name: str):
        import boto3  # lazy: only needed when a table is actually configured

        self._table = boto3.resource("dynamodb").Table(table_name)

    @staticmethod
    def _to_dynamo(value: Any) -> Any:
        """Recursively convert floats to Decimal so DynamoDB accepts the item."""
        if isinstance(value, float):
            return Decimal(str(value))
        if isinstance(value, dict):
            return {k: DynamoDbAuditSink._to_dynamo(v) for k, v in value.items()}
        if isinstance(value, list):
            return [DynamoDbAuditSink._to_dynamo(v) for v in value]
        return value

    def write(self, event: dict) -> None:
        """Write one audit event. Never raises — see the comment below."""
        try:
            self._table.put_item(Item=self._to_dynamo(event))
        except Exception as exc:  # noqa: BLE001
            # DELIBERATE: a failed audit WRITE must not fail the determination.
            # The determination itself is already computed and correct; throwing
            # here would turn a logging outage into a customer-facing 500 and
            # into refunds not being processed. The event is still emitted to
            # structlog -> CloudWatch by core/audit.py, so the trail survives in
            # a second place. This is the right trade for THIS system; a client
            # under a regulatory write-before-act obligation would need the
            # opposite, and that is a decision to make explicitly, not inherit.
            print(json.dumps({"event": "audit_sink_write_failed", "error": str(exc)}))


def _build_provider():
    """Return the core LLM provider used for the confidence signal.

    Always Bedrock in this deployment — the whole point of the AWS leg is that
    `core/` talks to AWS with no change to the decision logic.
    """
    return get_provider(
        ProviderConfig(
            provider="bedrock",
            model=BEDROCK_MODEL_ID,
            endpoint=BEDROCK_REGION,
            # 4096, not 1024: Sonnet/Haiku 5.5 think by default and thinking
            # tokens count against this cap. Too low and the reply ends before
            # the JSON answer (stop_reason "max_tokens"), which fails the
            # determination. Only tokens actually generated are billed.
            max_tokens=4096,
        )
    )


def _build_strands_model():
    """Return a strands-native model for the AGENT LOOP, bound to Bedrock.

    WHY TWO MODEL OBJECTS EXIST AT ALL — this is the Strands-specific wrinkle,
    and it is worth understanding before reading the cost numbers:
      - `_build_provider()` above serves the ONE structured confidence call that
        goes through `core.providers` (the same call LangGraph and ADK make).
      - THIS model drives the Strands tool-calling LOOP — roughly 5-6 additional
        round-trips per request as the agent decides which tool to call next.
    See `orchestrations/FRAMEWORK-COMPARISON.md` §2. Both legs must point at
    Bedrock here, or the Lambda would need an Anthropic API key it has no way to
    obtain (the pre-Day-7 code path bound `AnthropicModel` directly).

    Returns None if `strands` is unavailable, which makes `run_return_agent` fall
    back to its offline scripted path — useful for a smoke test that costs
    nothing, and NOT something to rely on in production.
      docs: https://strandsagents.com/  (Models: Amazon Bedrock)
    """
    try:
        from strands.models import BedrockModel
    except ImportError:
        return None
    # No credentials passed: BedrockModel uses boto3's chain, i.e. the Lambda's
    # execution role. Same reasoning as BedrockProvider in core/providers.py.
    return BedrockModel(model_id=BEDROCK_MODEL_ID, region_name=BEDROCK_REGION)


# Cold-start wiring. Done at import time so a warm container skips it entirely.
if AUDIT_TABLE:
    set_audit_sink(DynamoDbAuditSink(AUDIT_TABLE).write)

_PROVIDER = _build_provider()
_MODEL = _build_strands_model()


def _response(status: int, body: dict) -> dict:
    """Shape an API Gateway HTTP API (payload format 2.0) response."""
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, default=str),  # default=str handles date/Decimal
    }


def handler(event: dict, context: Any) -> dict:
    """Handle one HTTP request: a ReturnRequest in, a Determination out.

    Args:
        event: API Gateway HTTP API payload v2.0. The JSON body is a string at
            `event["body"]`, NOT a parsed dict — a classic first-deploy trip-up.
        context: Lambda runtime context. Used for `aws_request_id`, which becomes
            the audit run id (see below).

    Returns:
        A `statusCode`/`headers`/`body` dict. 200 with the determination, 400 on
        an invalid request, 502 if the provider fails.
    """
    # Set the audit run id PER INVOCATION, not at cold start. A warm Lambda
    # container serves many requests from one process, so a cold-start value
    # would be shared by every request that container handles — and since it is
    # the DynamoDB sort key, two invocations for the same request_id would
    # overwrite each other. That is precisely the failure DECISIONS #34 exists to
    # prevent, reintroduced one layer up.
    #
    # `context.aws_request_id` is Lambda's own per-invocation uuid, so it is
    # unique by construction and doubles as the join key between an audit row and
    # its CloudWatch log stream — given a suspicious refund, that is how you find
    # the execution that produced it. The `strands#` prefix names the framework,
    # which is what makes rows comparable in the Day 10 table.
    set_run_context(f"strands#{getattr(context, 'aws_request_id', 'local')}")

    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError as exc:
        return _response(400, {"error": "body is not valid JSON", "detail": str(exc)})

    try:
        request = ReturnRequest.model_validate(body)
    except ValidationError as exc:
        # 400, not 500: the caller sent something wrong, and retrying it
        # unchanged cannot succeed — the same classification discipline
        # core/providers.py applies to provider errors.
        return _response(400, {"error": "invalid ReturnRequest", "detail": exc.errors()})

    try:
        determination = run_return_agent(request, _PROVIDER, model=_MODEL)
    except Exception as exc:  # noqa: BLE001
        # 502 (bad upstream) rather than 500: the failure is Bedrock or an MCP
        # tool, not this handler. The distinction matters on a dashboard at 3am.
        return _response(502, {"error": "determination failed", "detail": str(exc)})

    # THE POST-HOC AUDIT INVARIANT. Re-derives the outcome from the
    # locked thresholds and asserts the returned one matches. It is cheap, pure,
    # and it is the last line of defense against a refund being auto-approved by
    # anything other than core.routing.route(). If it ever fails, the correct
    # behavior is to REFUSE to answer rather than return a determination whose
    # provenance we cannot vouch for — a wrong "auto_approve" moves money.
    if not audit_invariant_holds(determination):
        return _response(500, {
            "error": "audit invariant violated; determination withheld",
            "request_id": request.request_id,
        })

    return _response(200, json.loads(determination.model_dump_json()))
