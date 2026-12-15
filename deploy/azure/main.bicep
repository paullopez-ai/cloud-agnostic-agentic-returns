// ============================================================================
// deploy/azure/main.bicep — Infrastructure-as-Code for the returns-agent stack
// ----------------------------------------------------------------------------
// WHAT THIS DEPLOYS (all into the resource group this template is applied to, i.e.
// `returns-rg`): a Log Analytics workspace, a Container Apps managed environment,
// a Storage account with a Table for audit rows, and ONE Container App running the
// LangGraph agent (which spawns both MCP servers in-process — single-container
// topology; see DECISIONS.md). The Azure Container Registry is assumed to already
// exist (deploy.sh creates it and `az acr build`s the image before this runs), so
// we reference it as `existing`.
//
// WHAT THIS DOES *NOT* CREATE: the Azure OpenAI account. It reuses an EXISTING
// Azure OpenAI deployment that you own, which should live in a DIFFERENT resource
// group (see deploy/azure/README.md). We only take its endpoint + deployment
// name + key as inputs — so a `returns-rg` teardown can never delete that shared
// resource.
//
// Bicep is Azure's IaC language (compiles to ARM JSON). `param` = input, `resource`
// = a thing to create, `existing` = a reference to something already there, `output`
// = a value handed back to the caller (deploy.sh reads the FQDN from here).
//   Bicep:          https://learn.microsoft.com/azure/azure-resource-manager/bicep/
//   Container Apps:  https://learn.microsoft.com/azure/container-apps/
// ============================================================================

// --- Parameters (inputs; supplied by deploy.sh) -----------------------------
@description('Azure region. Defaults to eastus2 to match the existing OpenAI resource.')
param location string = 'eastus2'

@description('Name of the EXISTING Azure Container Registry (created by deploy.sh).')
param acrName string

@description('Name for the Container Apps managed environment.')
param envName string = 'returns-env'

@description('Fully-qualified image reference, e.g. myacr.azurecr.io/returns/langgraph:latest')
param agentImage string

// Azure OpenAI is EXISTING and in another RG — passed in, never created here.
@description('Existing Azure OpenAI endpoint, e.g. https://<your-account>.openai.azure.com/')
param openAiEndpoint string

@description('Azure OpenAI DEPLOYMENT name (not the bare model id).')
param openAiDeployment string = 'gpt-5-chat'

// Secret value: marked @secure() so it is never logged or written to deployment
// history in plaintext. deploy.sh pulls it from `az cognitiveservices ... keys list`.
@secure()
@description('Azure OpenAI API key (injected at deploy time; stored as a Container Apps secret).')
param openAiKey string

// --- Names derived once, reused below ---------------------------------------
var logAnalyticsName = 'returns-logs'
// Storage account names must be globally unique, lowercase, 3-24 chars. uniqueString()
// is always 13 chars, so 'returnsaudit' (12) + 13 = 25 would be rejected by ARM;
// take(..., 24) trims it to the limit while keeping it deterministic per resource group.
//   https://learn.microsoft.com/azure/azure-resource-manager/management/resource-name-rules#microsoftstorage
var storageName = take(toLower('returnsaudit${uniqueString(resourceGroup().id)}'), 24)
var auditTableName = 'determinations'
var agentAppName = 'langgraph-agent'

// ---------------------------------------------------------------------------
// Existing Azure Container Registry (created by deploy.sh before this template).
// `existing` means "look it up", not "create it". We read its login server and
// admin credentials so the Container App can pull the image.
// ---------------------------------------------------------------------------
resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: acrName
}

// ---------------------------------------------------------------------------
// Log Analytics workspace — Container Apps environments require one for logs.
//   docs: https://learn.microsoft.com/azure/azure-monitor/logs/log-analytics-workspace-overview
// ---------------------------------------------------------------------------
resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: logAnalyticsName
  location: location
  properties: {
    sku: { name: 'PerGB2018' }   // pay-per-GB ingestion; fine for low audit volume
    retentionInDays: 30
  }
}

// ---------------------------------------------------------------------------
// Storage account + Table for audit rows (the Day-5 persistent audit sink).
// The child `tableServices/tables` resource creates the 'determinations' table.
//   Table Storage: https://learn.microsoft.com/azure/storage/tables/
// ---------------------------------------------------------------------------
resource storage 'Microsoft.Storage/storageAccounts@2023-01-01' = {
  name: storageName
  location: location
  sku: { name: 'Standard_LRS' }  // locally-redundant = cheapest; enough for synthetic audit
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'  // reject old TLS — a baseline security hardening
    allowBlobPublicAccess: false
  }
}

resource auditTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-01-01' = {
  name: '${storage.name}/default/${auditTableName}'
}

// Build the Storage connection string from the account's key. listKeys() reads the
// key at deploy time (never hard-coded); we hand this to the app as a SECRET below.
var storageConnString = 'DefaultEndpointsProtocol=https;AccountName=${storage.name};AccountKey=${storage.listKeys().keys[0].value};EndpointSuffix=${environment().suffixes.storage}'

// ---------------------------------------------------------------------------
// Container Apps managed environment — the shared network/logging boundary the
// app runs inside. Wires the Log Analytics workspace for log shipping.
// ---------------------------------------------------------------------------
resource env 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: envName
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalytics.properties.customerId
        sharedKey: logAnalytics.listKeys().primarySharedKey
      }
    }
  }
}

// ---------------------------------------------------------------------------
// The LangGraph agent Container App (single-container topology).
// ---------------------------------------------------------------------------
resource agentApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: agentAppName
  location: location
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      // External ingress on 8080 so the agent is reachable over the internet.
      // NOTE (open-endpoint caveat, see README): no auth on this endpoint yet —
      // Day-5 scope is a smoke test; request auth is a later hardening pass.
      ingress: {
        external: true
        targetPort: 8080
      }
      // Secrets live in the platform's secret store, referenced by name via
      // `secretRef` in env vars below — never baked into the image or this file's
      // plaintext (openAiKey is @secure(); the storage/acr values come from listKeys).
      secrets: [
        { name: 'aoai-key', value: openAiKey }
        { name: 'storage-connection-string', value: storageConnString }
        { name: 'acr-password', value: acr.listCredentials().passwords[0].value }
      ]
      // How the app pulls its image from our private registry (admin creds).
      registries: [
        {
          server: acr.properties.loginServer
          username: acr.listCredentials().username
          passwordSecretRef: 'acr-password'
        }
      ]
    }
    template: {
      containers: [
        {
          name: agentAppName
          image: agentImage
          resources: {
            cpu: json('0.5')   // json() because cpu must be a NUMBER, and Bicep
            memory: '1Gi'      // has no float literal — this is the documented idiom
          }
          // Provider selection is env-driven (main._select_provider). Setting the
          // AZURE_OPENAI_* vars is the ENTIRE switch to Azure OpenAI — config, not
          // code. Secret values arrive via secretRef, not as plaintext.
          env: [
            { name: 'AZURE_OPENAI_ENDPOINT', value: openAiEndpoint }
            { name: 'AZURE_OPENAI_DEPLOYMENT', value: openAiDeployment }
            { name: 'AZURE_OPENAI_API_KEY', secretRef: 'aoai-key' }
            { name: 'AZURE_STORAGE_CONNECTION_STRING', secretRef: 'storage-connection-string' }
            { name: 'AZURE_AUDIT_TABLE', value: auditTableName }
          ]
        }
      ]
      // Keep at least 1 replica so the MCP subprocesses stay warm; cap small for a demo.
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
  // Explicit dependency: the table must exist before the app starts writing to it.
  dependsOn: [ auditTable ]
}

// --- Outputs (read back by deploy.sh) ---------------------------------------
@description('Public FQDN of the deployed agent; smoke test hits https://<this>/health.')
output agentFqdn string = agentApp.properties.configuration.ingress.fqdn

@description('Storage account holding the audit table (for the README verification query).')
output auditStorageAccount string = storage.name
