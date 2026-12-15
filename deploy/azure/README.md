<!--
================================================================================
deploy/azure/README.md — Azure setup and deployment runbook
--------------------------------------------------------------------------------
WHAT THIS IS
  The zero-to-live runbook for the LangGraph orchestration on Azure: one
  Container App (FastAPI) that spawns both MCP servers in-process, an Azure
  OpenAI deployment for the confidence step, and Azure Table Storage for audit
  rows. Every command is explained, not just listed.
================================================================================
-->

# Azure: LangGraph on Container Apps + Azure OpenAI

Deploys the **LangGraph** returns agent to **Azure Container Apps** as an HTTP service. The LLM is
**Azure OpenAI**, and every determination writes an audit row to **Azure Table Storage**. Both
MCP servers ship *inside* the image and run as stdio subprocesses, so there is one app to manage.

| File | Purpose |
|---|---|
| `main.bicep` | Log Analytics, Container Apps environment, Storage + `determinations` table, the agent app |
| `Dockerfile.langgraph` | Agent image (FastAPI + core + both MCP servers + generated synthetic DB) |
| `deploy.sh` | One-shot: resource group + ACR → `az acr build` → read OpenAI endpoint/key → apply Bicep → print URL |
| `smoke_test.sh` | Health check + 10 live requests + the command to inspect audit rows |
| `Dockerfile.order-store`, `Dockerfile.policy-store` | Standalone MCP server images (not used by this topology) |

```
Container App: langgraph-agent  (uvicorn :8080)
  ├─ POST /returns, GET /health          (FastAPI)
  ├─ spawns: python -m order_store.main  (stdio MCP)
  ├─ spawns: python -m policy_store.main (stdio MCP)
  ├─▶ Azure OpenAI  <your deployment>     (EXISTING, referenced, never created)
  └─▶ Azure Table Storage  determinations (audit rows)
```

---

## 0. Test without Azure first

```bash
cd orchestrations/langgraph_app
uv venv .venv && source .venv/bin/activate
uv pip install -e . -e ../../core \
  -e ../../mcp-servers/order_store -e ../../mcp-servers/policy_store pytest pytest-asyncio
python3 ../../data/generate_synthetic.py

RETURNS_MOCK_LLM=1 python -m langgraph_app.main          # batch run, offline stub
pytest tests/ -v

# The same HTTP entry point the container runs:
RETURNS_MOCK_LLM=1 uvicorn langgraph_app.server:app --port 8080 &
curl -fsS localhost:8080/health                           # {"status":"ok"}
kill %1
```

Provider selection is configuration, not code: `RETURNS_MOCK_LLM=1` → offline stub;
`AZURE_OPENAI_ENDPOINT` + `AZURE_OPENAI_API_KEY` + `AZURE_OPENAI_DEPLOYMENT` → Azure OpenAI;
`ANTHROPIC_API_KEY` → Anthropic.

---

## 1. Prerequisites

### 1.1 Tools

```bash
az version          # Azure CLI   https://learn.microsoft.com/cli/azure/install-azure-cli
az bicep install    # Bicep compiler, managed by the CLI
az bicep version
```

On macOS: `brew install azure-cli`. You don't need local Docker, because `az acr build` builds
in the cloud.

### 1.2 Log in and pick a subscription

```bash
az login
az account list --output table
az account set --subscription "<subscription-name-or-id>"
az account show --query name -o tsv
```

### 1.3 Add the Container Apps extension and register resource providers

Each resource provider must be registered on the subscription once. It's idempotent and can
take a minute or two. Skipping this step causes confusing `MissingSubscriptionRegistration`
errors later.

```bash
az extension add --name containerapp --upgrade

az provider register --namespace Microsoft.App                  # Container Apps
az provider register --namespace Microsoft.ContainerRegistry    # ACR
az provider register --namespace Microsoft.CognitiveServices    # Azure OpenAI
az provider register --namespace Microsoft.OperationalInsights  # Log Analytics
az provider register --namespace Microsoft.Storage              # Table Storage (audit)

az provider show --namespace Microsoft.App --query registrationState -o tsv   # "Registered"
```

### 1.4 An Azure OpenAI deployment

The stack **references an existing Azure OpenAI deployment and never creates one**. Keep it in a
**separate resource group** from the app stack, so tearing down the app can never delete it.

**Option A: you already have one.** Find the three values `deploy.sh` needs:

```bash
az cognitiveservices account list --query "[?kind=='OpenAI'].{name:name, rg:resourceGroup, region:location}" -o table
az cognitiveservices account deployment list -n <account> -g <account-rg> \
  --query "[].{deployment:name, model:properties.model.name}" -o table
```

**Option B: create one.** Azure OpenAI capacity is subject to quota, and model availability
varies by region. Check before you pick one:

```bash
az group create -n returns-openai-rg -l eastus2
az cognitiveservices account create -n <globally-unique-account-name> -g returns-openai-rg \
  -l eastus2 --kind OpenAI --sku S0 --custom-domain <same-account-name>

# List models you can deploy in this account, then deploy one
az cognitiveservices account list-models -n <account> -g returns-openai-rg \
  --query "[].{name:name, version:version}" -o table
az cognitiveservices account deployment create -n <account> -g returns-openai-rg \
  --deployment-name gpt-5-chat \
  --model-name <model-name> --model-version <model-version> --model-format OpenAI \
  --sku-name GlobalStandard --sku-capacity 10
```

Docs: https://learn.microsoft.com/azure/ai-services/openai/how-to/create-resource ·
quotas: https://learn.microsoft.com/azure/ai-services/openai/quotas-limits

> **The deployment name matters for cost tracking.** `core/providers.py` prices calls by the
> string passed as `model`, which for Azure is the **deployment name**. `gpt-5-chat` is already
> in `PRICING_PER_1K`. If you use another name, add it there, or the provider will refuse it
> rather than report $0.00.

> **GPT-5-family models reject `max_tokens`** and require `max_completion_tokens`. They also only
> accept the default temperature. `AzureOpenAIProvider` handles both by checking the model
> family. The included rates are illustrative, so replace them with current prices from Azure's
> pricing page.

Optional: test the deployment directly before you spend anything on the stack.

```bash
EP=$(az cognitiveservices account show -n <account> -g <account-rg> --query properties.endpoint -o tsv)
KEY=$(az cognitiveservices account keys list -n <account> -g <account-rg> --query key1 -o tsv)
curl -s "${EP}openai/deployments/<deployment>/chat/completions?api-version=2024-10-21" \
  -H "Content-Type: application/json" -H "api-key: ${KEY}" \
  -d '{"messages":[{"role":"user","content":"Reply ONLY with JSON: {\"ok\": true}"}],
       "max_completion_tokens":50,"response_format":{"type":"json_object"}}'
```

### "Am I ready?" checklist

```bash
az version && az bicep version
az account show --query name -o tsv
az extension show --name containerapp --query version -o tsv
az cognitiveservices account deployment list -n <account> -g <account-rg> -o table
```

---

## 2. Deploy

From the **repo root**:

```bash
AOAI_ACCOUNT=<account> AOAI_RG=<account-rg> AOAI_DEPLOYMENT=<deployment> \
ACR=<globally-unique-acr-name> \
  ./deploy/azure/deploy.sh
# optional overrides: RG (default returns-rg), LOCATION (default eastus2), APP_ENV
```

`deploy.sh`:

1. Creates resource group `returns-rg` and a Basic **Azure Container Registry**. ACR names must
   be globally unique and 5–50 alphanumeric characters, so set `ACR`.
2. Builds all three images in the cloud with `az acr build`, using the repo root as context.
3. Reads your Azure OpenAI endpoint and key at deploy time. The key goes in as a `@secure()`
   Bicep parameter and is stored as a **Container Apps secret**. It never touches source.
4. Applies `main.bicep`: Log Analytics, the Container Apps environment, Storage and the audit
   table, and the agent app.
5. Prints the live URL and the smoke-test command.

---

## 3. Smoke test

```bash
./deploy/azure/smoke_test.sh https://<agent-fqdn>       # FQDN printed by deploy.sh
```

It checks `/health`, POSTs 10 synthetic requests to `/returns` and prints each outcome. It then
prints the `az storage entity query` command to confirm the audit rows landed in the
`determinations` table. Outcomes differ from the offline stub because a real model is reasoning.
The checks are a valid `Determination` shape and an audit row, not parity.

> ⚠️ **The ingress has no request auth.** Send it synthetic data only. Before any real use, add
> authentication (Container Apps built-in auth / Entra ID) or restrict ingress.

> **Hardening step:** the OpenAI key is a Container Apps secret (`secretref`). A stronger option
> is a **managed identity** with the `Cognitive Services OpenAI User` role, which removes the key
> entirely.

---

## 4. Teardown

```bash
az group delete --name returns-rg --yes --no-wait
```

This deletes **only** `returns-rg`: ACR, Container Apps, Log Analytics and Storage/audit. Your
Azure OpenAI account lives in its own resource group and is untouched. If you created one in
§1.4 Option B and no longer need it:

```bash
az group delete --name returns-openai-rg --yes --no-wait
```

### Cost posture

- The Container App runs with **`minReplicas: 1`**. It's always on and **bills while idle**.
  Tear it down when you're done, or set `minReplicas: 0` in `main.bicep` to scale to zero, at
  the cost of cold starts.
- **ACR Basic** has a small daily charge.
- **Azure OpenAI** is billed per token, only when called.
- **Log Analytics** and **Table Storage** are negligible at this volume.
