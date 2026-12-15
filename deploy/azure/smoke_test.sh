#!/bin/bash
# ============================================================================
# deploy/azure/smoke_test.sh — 10-request smoke test against the LIVE agent
# ----------------------------------------------------------------------------
# Proves the deployed agent (a) is up, and (b) produces a valid Determination for
# real requests driven by Azure OpenAI. Then reminds you how to confirm the audit
# rows landed in Table Storage.
#
# Usage (from repo root):   ./deploy/azure/smoke_test.sh https://<agent-fqdn>
#   deploy.sh prints the exact URL at the end of a successful deploy.
# Deps: curl + python3 (stdlib only — reads 10 requests from the local synthetic DB).
# ============================================================================
set -euo pipefail

# $1 is the first CLI argument (the base URL). ${1:?...} errors with a message if
# it's missing — clearer than a downstream "connection refused".
BASE_URL="${1:?usage: smoke_test.sh https://<agent-fqdn>}"

echo "[1/3] health check -> ${BASE_URL}/health"
# -f = fail (non-zero exit) on HTTP >=400; -s = quiet. So a bad /health aborts here.
curl -fsS "${BASE_URL}/health" && echo ""

# Pull 10 return requests from the local synthetic DB as one JSON array on stdout.
# We run the same generator-seeded DB the image was built from, so the request ids
# exist. `date` is serialized to an ISO string so it's valid JSON for the API.
echo "[2/3] loading 10 sample requests from the local synthetic DB"
REQUESTS_JSON=$(python3 - <<'PY'
import json, sqlite3
from pathlib import Path

db = Path("data/synthetic/returns.db")
conn = sqlite3.connect(db)
conn.row_factory = sqlite3.Row
rows = conn.execute("SELECT * FROM return_requests ORDER BY request_id LIMIT 10").fetchall()
conn.close()
# Emit exactly the fields the ReturnRequest model expects (label is optional).
out = [
    {
        "request_id": r["request_id"],
        "order_id": r["order_id"],
        "customer_id": r["customer_id"],
        "item_sku": r["item_sku"],
        "category": r["category"],
        "reason": r["reason"],
        "request_date": r["request_date"],  # already an ISO "YYYY-MM-DD" string
    }
    for r in rows
]
print(json.dumps(out))
PY
)

echo "[3/3] POSTing 10 requests to ${BASE_URL}/returns"
ok=0
# j-c emits each array element on its own line so the bash `while read` loop can
# iterate them; each line is one complete request body.
echo "$REQUESTS_JSON" | python3 -c 'import json,sys; [print(json.dumps(x)) for x in json.load(sys.stdin)]' \
| while read -r body; do
    # POST one request; -f makes curl exit non-zero on HTTP error.
    resp=$(curl -fsS -X POST "${BASE_URL}/returns" \
             -H "Content-Type: application/json" -d "$body")
    # A valid response has an "outcome" field. Grep is enough for a smoke check.
    outcome=$(printf '%s' "$resp" | python3 -c 'import json,sys; print(json.load(sys.stdin)["outcome"])')
    rid=$(printf '%s' "$body" | python3 -c 'import json,sys; print(json.load(sys.stdin)["request_id"])')
    echo "  ${rid} -> ${outcome}"
done

echo ""
echo "Smoke test complete. Verify audit rows landed in Table Storage:"
echo "  ACC=\$(az deployment group show -g ${RG:-returns-rg} -n main \\"
echo "         --query properties.outputs.auditStorageAccount.value -o tsv)"
echo "  az storage entity query --table-name determinations --account-name \"\$ACC\" \\"
echo "     --auth-mode key --num-results 10 -o table"
