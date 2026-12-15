# ============================================================================
# core/audit.py — structured audit records for every determination
# ----------------------------------------------------------------------------
# A returns decision that touches money must be explainable AFTER the fact: what
# were the inputs, what fraud/confidence scores came out, which provider/model
# produced it, what did it cost, and what was the final outcome? This module
# writes one structured (JSON-able) audit event per determination so that trail
# exists from Day 1 of the logic rather than being retrofitted later.
#
# WHY structlog (not the bare stdlib logging module):
#   We want machine-parseable key/value events (JSON), not free-text log lines,
#   so audits can be shipped to a log store and queried ("show every human-review
#   caused by fraud > 0.9 last week"). structlog makes structured events the
#   default and stays dependency-light.
#   docs: https://www.structlog.org/en/stable/
#
# WHY THIS LIVES IN core/ (not a cloud logging SDK):
#   Audit is domain behavior shared by all five orchestrations and both MCP
#   servers. It emits structured events to stdlib logging; wiring those to a
#   specific cloud's log sink (CloudWatch / Azure Monitor / Cloud Logging) is a
#   deployment-day concern, not a core concern — so no cloud SDK imports here.
#
# ARCHITECTURE RULE (CLAUDE.md): pure domain logic — stdlib + structlog + core.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

import uuid
from typing import Callable

import structlog

from core.domain import CustomerHistory, Determination, Order, ReturnRequest

# A module-level bound logger. structlog.get_logger() is cheap and the returned
# logger is safe to reuse. We tag every event from this module with
# component="audit" so audit events are filterable apart from ordinary logs.
_log = structlog.get_logger().bind(component="audit")


# ---------------------------------------------------------------------------
# Persistence seam — how core stays cloud-SDK-free while still persisting audits.
# ---------------------------------------------------------------------------
# core/ must import NO cloud SDK (CLAUDE.md). But deployed runs need audit rows in
# a durable store (Day 5: Azure Table Storage). We square that with DEPENDENCY
# INJECTION: core exposes a "sink" — a plain callable `(event: dict) -> None` — and
# the *application* (which is allowed to import a cloud SDK) sets it at startup to
# an adapter that writes to Table Storage / Cosmos / DynamoDB / etc.
#
# Default sink is None: local runs and tests just emit the structlog event and
# persist nothing extra — no behavior change, no new dependency. The seam is a
# single module-level function reference, deliberately tiny.
AuditSink = Callable[[dict], None]
_sink: AuditSink | None = None


def set_audit_sink(sink: AuditSink | None) -> None:
    """Install (or clear with None) the persistence sink for audit events.

    Called once at app startup by the deployment layer, e.g.:
        set_audit_sink(AzureTableAuditSink(conn_str).write)
    Passing None restores the default (structlog only). Keeping this as injection
    means `core/` never imports azure/boto/google — the adapter lives app-side.
    """
    global _sink
    _sink = sink


# ---------------------------------------------------------------------------
# Run context — what makes two audit rows for the SAME request distinguishable.
# ---------------------------------------------------------------------------
# Every audit event carries a `run_id` identifying the execution that produced
# it. This exists because a determination is not a one-off: the Day 10 eval sends
# the SAME 60 requests through five orchestration frameworks, and durable stores
# key rows by identity. DynamoDB's `put_item` and Azure Table's `upsert` both
# OVERWRITE a matching key without raising — so keying on `request_id` alone
# would have let each framework silently erase the previous one's results, in a
# table that still looked complete. See DECISIONS #34.
#
# WHY THE DEFAULT IS GENERATED, NOT A CONSTANT:
#   If an application forgets to call `set_run_context`, a constant default would
#   make every process collide with every other one — the exact data loss this is
#   meant to prevent. A per-process uuid means forgetting degrades to "rows are
#   preserved but hard to label", which is recoverable. Failure modes should get
#   less destructive as they get less deliberate, not more.
#
# Core stays cloud- and framework-free: this is an opaque string. core/ never
# learns what a "framework" or a "cloud" is — the caller decides what it means.
_run_id: str = f"unset#{uuid.uuid4().hex[:12]}"


def set_run_context(run_id: str) -> None:
    """Set the run identifier stamped on every subsequent audit event.

    Called once at application startup, alongside `set_audit_sink`, e.g.:
        set_run_context(f"strands#{datetime.now(UTC).isoformat()}")

    Args:
        run_id: an opaque, non-empty identifier for this execution. It becomes
            the DynamoDB sort key, so it must be stable for the run's duration
            and distinct across runs whose results must not overwrite each other.

    Raises:
        ValueError: if `run_id` is empty. Failing here is deliberate: a blank
            sort key is rejected by DynamoDB at WRITE time, which would surface
            as a swallowed audit-sink error long after the run started — the
            failure would be invisible until the results were already lost.
    """
    global _run_id
    if not run_id:
        raise ValueError("run_id must be a non-empty string")
    _run_id = run_id


def get_run_context() -> str:
    """Return the current run identifier (for tests and diagnostics)."""
    return _run_id


def audit_determination(
    determination: Determination,
    request: ReturnRequest,
    order: Order | None = None,
    customer_history: CustomerHistory | None = None,
) -> dict:
    """Emit one structured audit event for a completed determination and return it.

    Returning the event dict (in addition to logging it) makes the function easy
    to unit-test and lets callers attach it to an API response or persist it
    elsewhere without re-deriving the fields.

    We record IDENTIFIERS and SCORES, not full customer records — enough to
    reconstruct and defend the decision without copying PII into the log store.
    (What counts as sensitive is a security-boundary topic for the deployment
    days; this keeps the surface small by default.)

    Args:
        determination: the final Determination being audited.
        request: the return request it answered.
        order: the related order, if available (adds order_id/total context).
        customer_history: the customer's history, if available (adds the fraud
            inputs that justify the fraud_score).

    Returns:
        The audit event as a plain dict (also emitted via structlog).
    """
    # Build the event as a flat dict of primitives so it serializes cleanly to
    # JSON and is easy to query downstream.
    event: dict = {
        "event": "determination",
        "request_id": request.request_id,
        # Half of the durable store's primary key — see the run-context block
        # above. Emitted on EVERY event, including local runs with no sink, so a
        # console log line and a stored row identify the same execution.
        "run_id": _run_id,
        "customer_id": request.customer_id,
        "order_id": request.order_id,
        "category": request.category,
        # --- the decision + the two independent signals behind it ---
        "outcome": determination.outcome.value,   # .value -> plain "auto_approve" etc.
        "confidence": determination.confidence,
        "fraud_score": determination.fraud_score,
        "reasons": determination.reasons,
        "refund_amount": determination.refund_amount,
        "currency": determination.currency,
    }

    # Attach provider/cost provenance when a real LLM call produced this decision.
    if determination.audit is not None:
        a = determination.audit
        event.update(
            {
                "provider": a.provider,
                "model": a.model,
                "input_tokens": a.input_tokens,
                "output_tokens": a.output_tokens,
                "cost_usd": a.cost_usd,
                "latency_ms": a.latency_ms,
            }
        )

    # Optional context that helps defend the decision, when the caller has it.
    if order is not None:
        event["order_total"] = order.total
    if customer_history is not None:
        event["customer_return_rate"] = customer_history.return_rate
        event["customer_prior_fraud_flags"] = customer_history.prior_fraud_flags

    # Emit at info level — audits are normal operations, not warnings. structlog
    # renders the kwargs as structured fields. NOTE: structlog takes the event
    # NAME as its first positional arg, so we must NOT also pass an "event" kwarg
    # (that collides). We use event["event"] as the name and spread the rest.
    _log.info(event["event"], **{k: v for k, v in event.items() if k != "event"})

    # Persist to the durable store IF an app installed a sink (Day-5 deployed runs).
    # A sink failure must never sink a determination: audit is a side effect, so we
    # log and swallow rather than let a storage hiccup take down the decision path.
    if _sink is not None:
        try:
            _sink(event)
        except Exception as exc:  # noqa: BLE001 — audit persistence is best-effort
            _log.warning("audit_sink_failed", error=str(exc))

    return event
