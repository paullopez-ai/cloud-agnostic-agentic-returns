<!--
================================================================================
deploy/gcp/README.md — Google Cloud setup and deployment runbook
--------------------------------------------------------------------------------
WHAT THIS IS
  The zero-to-live runbook for the Google ADK orchestration on GCP: a Cloud Run
  Job whose confidence step calls Gemini on Vertex AI, authenticated by a
  least-privilege service account (no keys or secrets to manage).

STATUS
  The ADK pipeline itself has been verified live against Vertex AI Gemini
  (gemini-2.5-flash, us-central1) from a workstation. The container/Cloud Run
  Job path in this folder follows the same pattern as the verified Azure and
  AWS images, but has NOT yet been run end to end. Treat the first run as a
  verification run.
================================================================================
-->

# GCP: Google ADK on Cloud Run Jobs + Vertex AI Gemini

Runs the **Google ADK** returns pipeline as a **Cloud Run Job**. The confidence step calls
**Gemini on Vertex AI**. Both MCP servers ship *inside* the image and run as stdio subprocesses.

> **Status:** the ADK pipeline has been verified against Vertex AI from a workstation (§0, Tier 2).
> The Cloud Run Job deploy (§2) hasn't been run end to end yet. Treat your first run as a
> verification run, and please open an issue if anything here is wrong.

| File | Purpose |
|---|---|
| `Dockerfile.adk` | Job image: ADK app + core + both MCP servers + generated synthetic DB |
| `cloudbuild.adk.yaml` | Cloud Build config (repo-root build context, pushes to Artifact Registry) |
| `deploy.sh` | One-shot: APIs → service account → Artifact Registry → Cloud Build → Cloud Run Job → run once |
| `Dockerfile.order-store`, `Dockerfile.policy-store` | Standalone MCP server images (not used by this topology) |

```
Cloud Run Job: adk-returns-job   (python -m adk_app.main --limit N)
  ├─ spawns order_store  (stdio MCP)
  ├─ spawns policy_store (stdio MCP)
  └─▶ Vertex AI Gemini   (as service account returns-adk-runner, roles/aiplatform.user)
```

**Why a Job and not a Service:** `adk_app.main` is a batch CLI. It processes requests, prints a
tally and exits. It never listens on a port, so a Cloud Run *service* would fail its health
check. Jobs run to completion and bill only while running.

---

## 0. Test without GCP first

| Tier | Command | Needs | Cost |
|---|---|---|---|
| **1. Offline stub** | `RETURNS_MOCK_LLM=1 python -m adk_app.main` | nothing | $0 |
| **2. Vertex from your laptop** | `GOOGLE_CLOUD_PROJECT=<id> python -m adk_app.main --limit 10` | §1 done + ADC login | cents |
| **3. Cloud Run Job** | `./deploy/gcp/deploy.sh` | §1 done | cents + storage |

```bash
cd orchestrations/adk_app
uv venv .venv && source .venv/bin/activate
uv pip install -e . -e ../../core \
  -e ../../mcp-servers/order_store -e ../../mcp-servers/policy_store pytest pytest-asyncio

python3 ../../data/generate_synthetic.py
RETURNS_MOCK_LLM=1 python -m adk_app.main           # offline, all 60 requests
pytest tests/ -v
```

For Tier 2, authenticate your laptop with Application Default Credentials (one time), then:

```bash
gcloud auth application-default login
GOOGLE_CLOUD_PROJECT=<your-project-id> GOOGLE_CLOUD_LOCATION=us-central1 \
  python -m adk_app.main --limit 10
```

The synthetic set's hard-blocked cases start at `RET-00025`. Use `--start 24 --limit 10` to
exercise the policy short-circuit path.

---

## 1. Prerequisites

### 1.1 Install the gcloud CLI and log in

```bash
# macOS: brew install --cask google-cloud-sdk
# Other platforms: https://cloud.google.com/sdk/docs/install
gcloud version
gcloud auth login                       # opens a browser
```

### 1.2 Create (or pick) a project and link billing

Vertex AI, Cloud Build and Cloud Run all need a project with **billing enabled**.

```bash
gcloud projects create <your-project-id>            # skip if reusing a project
gcloud billing accounts list                         # find your billing account id
gcloud billing projects link <your-project-id> --billing-account <BILLING_ACCOUNT_ID>
gcloud config set project <your-project-id>
```

Docs: https://cloud.google.com/resource-manager/docs/creating-managing-projects ·
https://cloud.google.com/billing/docs/how-to/modify-project

> Use a **dedicated project** for this demo. Teardown is then a single
> `gcloud projects delete`, and nothing here can touch your other workloads.

### 1.3 Your own permissions

The account running `deploy.sh` needs to enable APIs, create a service account, grant it a
role, create an Artifact Registry repo, submit builds and deploy Cloud Run jobs. **Project
Owner** covers all of that on a dedicated demo project. On a shared project, ask for these
instead: `roles/serviceusage.serviceUsageAdmin`, `roles/iam.serviceAccountAdmin`,
`roles/resourcemanager.projectIamAdmin`, `roles/artifactregistry.admin`,
`roles/cloudbuild.builds.editor`, `roles/run.admin` and `roles/iam.serviceAccountUser`.

### 1.4 Vertex AI model availability

Gemini is available on Vertex AI without a separate access request, but models vary by region.
The default is `gemini-2.5-flash` in `us-central1`. If you pick another model, it must also be
listed in `PRICING_PER_1K` in `core/providers.py`. The provider refuses unpriced models rather
than report a cost of $0.00.

Model availability: https://cloud.google.com/vertex-ai/generative-ai/docs/learn/locations

### "Am I ready?" checklist

```bash
gcloud config get-value project                                  # your project
gcloud billing projects describe "$(gcloud config get-value project)" \
  --format 'value(billingEnabled)'                               # True
gcloud auth list --filter=status:ACTIVE --format 'value(account)' # you
```

---

## 2. Deploy

From the **repo root**:

```bash
PROJECT_ID=<your-project-id> ./deploy/gcp/deploy.sh
# optional: REGION=europe-west4 MODEL=gemini-2.5-pro LIMIT=5 EXECUTE=0
```

`deploy.sh` (idempotent, safe to re-run):

1. Enables `run`, `artifactregistry`, `cloudbuild` and `aiplatform` APIs.
2. Creates the service account **`returns-adk-runner`** with only **`roles/aiplatform.user`**,
   so the job doesn't run as the broad default compute account.
3. Creates the Artifact Registry repo `returns-agent`.
4. Builds the image in **Cloud Build**. No local Docker is needed.
5. Deploys the Cloud Run Job `adk-returns-job` with `--limit 10`, then runs it once and waits.

There are **no secrets**. The job authenticates to Vertex through its service account using
Application Default Credentials.

> **First Cloud Build in a new project:** if the build fails with a permissions error on the
> Cloud Build or compute service account, grant it `roles/artifactregistry.writer` and
> `roles/logging.logWriter`, then re-run. Default service-account permissions for new projects
> have changed over time. See
> https://cloud.google.com/build/docs/cloud-build-service-account-updates

---

## 3. Read the results

```bash
gcloud logging read \
  'resource.type="cloud_run_job" AND resource.labels.job_name="adk-returns-job"' \
  --limit 100 --format 'value(textPayload)'
```

Look for a `[provider] Vertex Gemini (...)` line, one line per request, the outcome tally, and
the **audit-validation invariant** holding for 100% of determinations. Outcomes will differ from
the offline stub, because a real model gives real confidences. The invariant is what's checked,
not parity.

Run it again, or with a different size:

```bash
gcloud run jobs execute adk-returns-job --region us-central1 --wait
gcloud run jobs update adk-returns-job --region us-central1 --args="--limit,60"
```

---

## 4. Troubleshooting

| Symptom | Likely cause |
|---|---|
| `PERMISSION_DENIED ... aiplatform.endpoints.predict` | The job isn't running as `returns-adk-runner`, or the role binding hasn't propagated yet (wait a minute) |
| `404 ... Publisher Model ... not found` | The model isn't offered in `REGION`. Change `REGION` or `MODEL` |
| `ValueError: model ... has no entry in PRICING_PER_1K` | Add the model's rates to `PRICING_PER_1K` in `core/providers.py` |
| `[provider] offline StubProvider` in a cloud run | `GOOGLE_CLOUD_PROJECT` didn't reach the container. Check `gcloud run jobs describe` |
| Every order lookup fails | The DB wasn't generated in the image. Check the `generate_synthetic.py` step in the build log |

---

## 5. Teardown

A dedicated project is the cleanest option:

```bash
gcloud projects delete <your-project-id>
```

Or remove only what `deploy.sh` created:

```bash
gcloud run jobs delete adk-returns-job --region us-central1 --quiet
gcloud artifacts repositories delete returns-agent --location us-central1 --quiet
gcloud iam service-accounts delete \
  returns-adk-runner@<your-project-id>.iam.gserviceaccount.com --quiet
```

### Cost posture

- **Cloud Run Jobs** bill only while an execution is running.
- **Vertex AI Gemini** is billed per token. That's one call per processed request, and none on
  the hard-block paths.
- **Artifact Registry** storage is billed per GB-month until you delete the repo.
- **Cloud Build** has a free daily build-minute allowance.
