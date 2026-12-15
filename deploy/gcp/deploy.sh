#!/bin/bash
# ============================================================================
# deploy/gcp/deploy.sh — build the ADK agent and run it as a Cloud Run Job
# ----------------------------------------------------------------------------
# WHAT IT DOES (idempotent; safe to re-run)
#   1. Enables the APIs the deploy needs (Cloud Run, Artifact Registry, Cloud
#      Build, Vertex AI).
#   2. Creates a dedicated runtime service account with ONLY roles/aiplatform.user
#      (call Vertex AI models), so the job does not run as the broad default
#      compute service account.
#   3. Creates an Artifact Registry Docker repo.
#   4. Builds the image in Cloud Build (cloudbuild.adk.yaml, repo-root context).
#   5. Deploys a Cloud Run JOB and (unless EXECUTE=0) runs it once.
#
# WHY A JOB: adk_app.main is a batch CLI (process N requests, print a tally,
# exit). It never listens on a port, so a Cloud Run SERVICE would fail its
# health check. Jobs run to completion and bill only while running.
#
# Run from the REPO ROOT:
#   PROJECT_ID=<your-project-id> ./deploy/gcp/deploy.sh
# Optional overrides: REGION, REPO, JOB, MODEL, LIMIT, EXECUTE=0
# Prereqs: see deploy/gcp/README.md (gcloud installed, `gcloud auth login`,
# billing enabled on the project).
#
#   Cloud Run jobs:     https://cloud.google.com/run/docs/create-jobs
#   Artifact Registry:  https://cloud.google.com/artifact-registry/docs
#   Cloud Build:        https://cloud.google.com/build/docs
#   Vertex AI IAM:      https://cloud.google.com/vertex-ai/docs/general/access-control
#
# COST: each execution makes one Vertex Gemini call per processed request
# (none on the hard-block short-circuit paths). LIMIT defaults to 10 for that
# reason. Artifact Registry storage is billed per GB-month until you tear down.
# ============================================================================

# -e stop on first error · -u error on unset variable (a typo'd name must not
# expand to empty and deploy somewhere unexpected) · -o pipefail so a failure
# inside a pipeline is not masked by a successful last command.
set -euo pipefail

# --- Configuration -----------------------------------------------------------
# `${VAR:?msg}` aborts with msg if unset; `${VAR:-default}` supplies a default.
PROJECT_ID="${PROJECT_ID:?set PROJECT_ID to your GCP project id}"
REGION="${REGION:-us-central1}"          # must offer your Gemini model on Vertex
REPO="${REPO:-returns-agent}"            # Artifact Registry repository name
JOB="${JOB:-adk-returns-job}"            # Cloud Run job name
MODEL="${MODEL:-gemini-2.5-flash}"       # must be priced in core/providers.py
LIMIT="${LIMIT:-10}"                     # requests per execution (cost control)
EXECUTE="${EXECUTE:-1}"                  # 1 = run the job once after deploying
SA_NAME="returns-adk-runner"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/adk:latest"

echo "Project: $PROJECT_ID   Region: $REGION   Image: $IMAGE"

# --- 1. Enable APIs ---------------------------------------------------------
# GCP APIs are off by default in a new project. Enabling is idempotent.
gcloud services enable \
  run.googleapis.com artifactregistry.googleapis.com \
  cloudbuild.googleapis.com aiplatform.googleapis.com \
  --project "$PROJECT_ID"

# --- 2. Runtime service account (least privilege) ---------------------------
# SECURITY BOUNDARY: the job's identity can call Vertex AI models and nothing
# else. The default compute service account often has broad Editor rights,
# which is far more than a model call needs.
if ! gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$SA_NAME" \
    --display-name "Returns agent ADK job runner" --project "$PROJECT_ID"
fi
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member "serviceAccount:${SA_EMAIL}" --role roles/aiplatform.user \
  --condition None >/dev/null

# --- 3. Artifact Registry repo (idempotent) --------------------------------
if ! gcloud artifacts repositories describe "$REPO" --location "$REGION" \
     --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud artifacts repositories create "$REPO" --repository-format docker \
    --location "$REGION" --project "$PROJECT_ID"
fi

# --- 4. Build in Cloud Build (trailing "." = repo root context) -------------
# No local Docker needed. Uploads the source (minus .gitignore'd files such as
# virtualenvs) and builds there.
gcloud builds submit \
  --config deploy/gcp/cloudbuild.adk.yaml \
  --substitutions "_IMAGE=${IMAGE}" \
  --project "$PROJECT_ID" .

# --- 5. Deploy the Cloud Run job ---------------------------------------------
# `deploy` creates or updates. GOOGLE_CLOUD_PROJECT switches adk_app from the
# offline stub to Vertex AI Gemini (config, not code; see adk_app/main.py).
# Credentials come from the attached service account via Application Default
# Credentials, so there is NO key or secret to manage.
# --max-retries 0: a failed run is a finding to read, not something to retry
# (a retry would just make the same billable calls again).
gcloud run jobs deploy "$JOB" \
  --image "$IMAGE" \
  --region "$REGION" --project "$PROJECT_ID" \
  --service-account "$SA_EMAIL" \
  --set-env-vars "GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${REGION},GOOGLE_GENAI_MODEL=${MODEL}" \
  --args="--limit,${LIMIT}" \
  --task-timeout 15m --max-retries 0 \
  --memory 1Gi

if [ "$EXECUTE" = "1" ]; then
  # --wait blocks until the execution finishes and returns non-zero on failure.
  gcloud run jobs execute "$JOB" --region "$REGION" --project "$PROJECT_ID" --wait
fi

cat <<EOF

Done. Read the run's output (the per-request lines and the final tally):
  gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="${JOB}"' \\
    --project ${PROJECT_ID} --limit 100 --format 'value(textPayload)'

Run again:   gcloud run jobs execute ${JOB} --region ${REGION} --project ${PROJECT_ID} --wait
Teardown:    see deploy/gcp/README.md §5
EOF
