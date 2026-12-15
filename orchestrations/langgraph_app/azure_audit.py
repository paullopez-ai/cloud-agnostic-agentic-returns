# ============================================================================
# orchestrations/langgraph_app/azure_audit.py — Azure Table Storage audit sink
# ----------------------------------------------------------------------------
# WHAT THIS IS
#   The APP-SIDE adapter that persists audit events to Azure Table Storage. It is
#   the concrete implementation of the `AuditSink` callable seam that core/audit.py
#   exposes (`set_audit_sink`). It lives HERE, in the orchestration app, and NOT in
#   core/ — precisely because it imports a cloud SDK (`azure-data-tables`), which
#   CLAUDE.md forbids anywhere inside core/. core stays cloud-agnostic; the cloud
#   binding is injected from the edge.
#
# WHY Azure Table Storage (not Cosmos)
#   Audit rows are append-only key/value records we rarely query interactively, so
#   the cheapest durable NoSQL store is the right fit. Table Storage is a feature of
#   an ordinary Storage account — one resource, pennies — versus Cosmos's higher
#   floor. (Decision recorded in DECISIONS.md, Day 5.)
#     Table Storage: https://learn.microsoft.com/azure/storage/tables/
#     Python SDK:    https://learn.microsoft.com/python/api/overview/azure/data-tables-readme
#
# TABLE SHAPE (why PartitionKey / RowKey are what they are)
#   Every Table entity needs a PartitionKey + RowKey; together they are its unique
#   id and primary index. We use:
#       PartitionKey = customer_id   (groups a customer's determinations together)
#       RowKey       = request_id     (unique per return request -> idempotent upsert)
#   So re-processing the same request overwrites its row rather than duplicating it.
# ============================================================================
from __future__ import annotations  # annotations-as-strings; see core/domain.py

import json


class AzureTableAuditSink:
    """Writes audit events to an Azure Table Storage table (one entity per event).

    Construct once at app startup and register its `.write` method as the core
    audit sink:
        sink = AzureTableAuditSink.from_connection_string(conn, table="determinations")
        core.audit.set_audit_sink(sink.write)
    """

    def __init__(self, table_client) -> None:
        # We take an already-built TableClient rather than a connection string so
        # the class is trivially testable with a fake client (no SDK, no network).
        # The classmethod below is the normal construction path in the app.
        self._table = table_client

    @classmethod
    def from_connection_string(
        cls, connection_string: str, table_name: str = "determinations"
    ) -> "AzureTableAuditSink":
        """Build a sink from a Storage account connection string.

        The SDK import is LAZY (inside this method) for the same reason core does it:
        importing this module must not require the azure SDK to be installed (e.g.
        local dev / tests that never persist). The table is created on first use if
        it doesn't exist, so the very first deploy needs no manual setup step.
          docs: https://learn.microsoft.com/python/api/overview/azure/data-tables-readme
        """
        from azure.data.tables import TableServiceClient  # lazy: only when deployed

        service = TableServiceClient.from_connection_string(connection_string)
        # create_table_if_not_exists is idempotent — safe on every cold start.
        table_client = service.create_table_if_not_exists(table_name)
        return cls(table_client)

    def write(self, event: dict) -> None:
        """Upsert one audit event as a Table entity. Matches the AuditSink contract.

        Table Storage entity property values must be simple scalars, so the one
        nested field we carry — `reasons` (a list) — is JSON-encoded into a string.
        Everything else in the event dict is already a primitive.
        """
        entity = dict(event)  # shallow copy so we never mutate the caller's dict

        # Required keys. Fall back to "unknown" so a malformed event still lands
        # somewhere queryable rather than raising inside the (best-effort) sink.
        entity["PartitionKey"] = str(event.get("customer_id") or "unknown")
        entity["RowKey"] = str(event.get("request_id") or "unknown")

        # Flatten the one list field to a JSON string (Table props are scalar-only).
        if isinstance(entity.get("reasons"), list):
            entity["reasons"] = json.dumps(entity["reasons"])

        # upsert = insert-or-replace, keyed by PartitionKey+RowKey -> idempotent, so
        # re-running the same request never creates a duplicate audit row.
        #   docs: https://learn.microsoft.com/python/api/azure-data-tables/azure.data.tables.tableclient#upsert-entity
        self._table.upsert_entity(entity)
