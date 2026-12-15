#!/bin/bash
# ============================================================================
# deploy/azure/deploy.sh — zero-to-live: provision + build + deploy the agent
# ----------------------------------------------------------------------------
# Puts the LangGraph returns agent (single-container topology: it spawns both MCP
# servers in-process) live on Azure Container Apps, driven by an EXISTING Azure
# OpenAI deployment that you supply (no new OpenAI account is created).
#
# Run from the REPO ROOT:
#   AOAI_ACCOUNT=<name> AOAI_RG=<rg> AOAI_DEPLOYMENT=<deployment> ./deploy/azure/deploy.sh
# Prereqs: `az login` done; Bicep installed (`az bicep install`); providers
# registered (see deploy/azure/README.md §0–§4).
#   Azure CLI:      https://learn.microsoft.com/cli/azure/
#   Container Apps:  https://learn.microsoft.com/azure/container-apps/
#   Bicep deploy:    https://learn.microsoft.com/azure/azure-resource-manager/bicep/deploy-cli
# ============================================================================

# `set -euo pipefail` = fail fast and loudly:
#   -e  exit on any command failure       -u  error on unset variable
#   -o pipefail  a pipeline fails if ANY stage fails (not just the last)
# Without these, a failed provisioning step would be ignored and later steps would
# run against half-built infra.
#   https://www.gnu.org/software/bash/manual/html_node/The-Set-Builtin.html
set -euo pipefail

# --- Configuration: the stack we OWN and create in $RG ----------------------
# Every value can be overridden from the environment, e.g.
#   ACR=mycompanyreturnsacr ./deploy/azure/deploy.sh
# `${VAR:-default}` = use $VAR if set and non-empty, otherwise the default.
RG="${RG:-returns-rg}"                # resource group holding everything we create
LOCATION="${LOCATION:-eastus2}"       # should match your Azure OpenAI resource's region
ACR="${ACR:-returnsagentacr}"         # Azure Container Registry — name must be GLOBALLY
                                      # unique (5-50 alphanumerics), so override this
APP_ENV="${APP_ENV:-returns-env}"     # Container Apps environment name

# --- Configuration: the EXISTING Azure OpenAI we REFERENCE ---------------------
# These point at YOUR Azure OpenAI account, ideally in a DIFFERENT resource group;
# we read it, never manage it, so tearing down $RG can't delete it. All three are
# REQUIRED — `${VAR:?message}` aborts with the message if the variable is unset.
# See deploy/azure/README.md §5 for how to create or find these values.
AOAI_ACCOUNT="${AOAI_ACCOUNT:?set AOAI_ACCOUNT to your Azure OpenAI account name}"
AOAI_RG="${AOAI_RG:?set AOAI_RG to the resource group of that account}"
AOAI_DEPLOYMENT="${AOAI_DEPLOYMENT:?set AOAI_DEPLOYMENT to your model deployment name}"

# --- 1. Provision the registry + resource group ------------------------------
# `|| true`-style idempotency: `az group create` is already idempotent (safe to
# re-run). --admin-enabled true lets the Container App pull with username/password
# (main.bicep reads those credentials via listCredentials()).
az group create --name "$RG" --location "$LOCATION"
az acr create --resource-group "$RG" --name "$ACR" --sku Basic --admin-enabled true

# --- 2. Build & push all THREE images (repo root context = trailing ".") ------
# `az acr build` builds in the cloud (no local Docker needed) and pushes to ACR.
# We build all three to prove they build from the shared-core repo-root context;
# the single-container topology only RUNS the langgraph image (it carries the two
# MCP servers itself), but AWS/GCP days reuse the order/policy images standalone.
az acr build --registry "$ACR" --image returns/langgraph:latest \
  --file deploy/azure/Dockerfile.langgraph .
az acr build --registry "$ACR" --image returns/order-store:latest \
  --file deploy/azure/Dockerfile.order-store .
az acr build --registry "$ACR" --image returns/policy-store:latest \
  --file deploy/azure/Dockerfile.policy-store .

# --- 3. Read the EXISTING Azure OpenAI endpoint + key at deploy time ----------
# `$(...)` is command substitution: run the command, capture its stdout into the
# variable. The key is NEVER written to source — it's fetched here and passed as a
# @secure() Bicep param, which lands as a Container Apps secret.
AOAI_ENDPOINT=$(az cognitiveservices account show \
  --name "$AOAI_ACCOUNT" --resource-group "$AOAI_RG" \
  --query "properties.endpoint" -o tsv)
AOAI_KEY=$(az cognitiveservices account keys list \
  --name "$AOAI_ACCOUNT" --resource-group "$AOAI_RG" \
  --query "key1" -o tsv)

# --- 4. Deploy the stack from Bicep ------------------------------------------
# `az deployment group create` compiles main.bicep and applies it to $RG. Outputs
# (agentFqdn, auditStorageAccount) are returned; we pull agentFqdn back out below.
AGENT_IMAGE="${ACR}.azurecr.io/returns/langgraph:latest"
az deployment group create \
  --resource-group "$RG" \
  --template-file deploy/azure/main.bicep \
  --parameters \
      location="$LOCATION" \
      acrName="$ACR" \
      envName="$APP_ENV" \
      agentImage="$AGENT_IMAGE" \
      openAiEndpoint="$AOAI_ENDPOINT" \
      openAiDeployment="$AOAI_DEPLOYMENT" \
      openAiKey="$AOAI_KEY"

# --- 5. Report the live URL ---------------------------------------------------
# Read the FQDN output of the deployment we just ran, then print the smoke-test cmd.
FQDN=$(az deployment group show \
  --resource-group "$RG" --name main \
  --query "properties.outputs.agentFqdn.value" -o tsv 2>/dev/null || true)

echo ""
echo "=================================================================="
echo " Deployed. Agent is live at: https://${FQDN}"
echo "   health:  curl https://${FQDN}/health"
echo "   smoke:   ./deploy/azure/smoke_test.sh https://${FQDN}"
echo " Teardown when done (stops idle spend, keeps the shared OpenAI):"
echo "   az group delete --name ${RG} --yes --no-wait"
echo "=================================================================="
