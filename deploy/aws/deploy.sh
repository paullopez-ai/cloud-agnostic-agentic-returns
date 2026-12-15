#!/bin/bash
# ============================================================================
# AWS deployment script — builds the Lambda container image and deploys the
# SAM stack (Lambda + HTTP API + DynamoDB audit table).
# ----------------------------------------------------------------------------
# Run from the REPO ROOT:  ./deploy/aws/deploy.sh
#
# Prereqs (see deploy/aws/README.md and iam-instructions.md):
#   - AWS credentials with the ReturnsAgentDeploy policy (profile returns-agent)
#   - Docker running
#   - SAM CLI installed
#
#   ECR: https://docs.aws.amazon.com/ecr/
#   SAM: https://docs.aws.amazon.com/serverless-application-model/
#
# REWRITTEN 2026-08-05 alongside template.yaml. The previous
# version ran `docker build` + `docker push` by hand and then `sam deploy`. That
# sequence cannot work with a PackageType: Image function: `sam deploy` needs an
# ImageUri produced by `sam build`, and a hand-pushed image is invisible to it.
# `sam build` reads the Metadata block in template.yaml and runs the same
# Dockerfile, so the manual steps are not just unnecessary — they were wrong.
# ============================================================================

# -e  : stop on first error
# -u  : treat an unset variable as an error — catches a typo'd name before it
#       expands to empty and silently deploys to the wrong place
# -o pipefail : a failing command in a pipeline fails the whole pipeline,
#       instead of being masked by the exit status of the last command
set -euo pipefail

# --- Configuration -----------------------------------------------------------
REGION="${AWS_DEPLOY_REGION:-us-east-1}"  # must match create-iam-user.sh; see iam-instructions.md §4
STACK_NAME="returns-agent"  # MUST match the stack/... scope in ReturnsAgentDeploy
ECR_REPO="returns/strands"

# --- Docker socket discovery (macOS / Docker Desktop) -------------------------
# WHY THIS EXISTS: `docker` and `sam` find the daemon in DIFFERENT ways, so
# `docker info` can succeed while `sam build` fails with the misleading message
# "requires a container runtime. Do you have Docker or Finch installed and
# running?" — which sounds like Docker is not installed when it is running fine.
#
#   - The `docker` CLI reads the active CONTEXT (`docker context ls`). Docker
#     Desktop's default context, `desktop-linux`, points at a per-user socket
#     under ~/.docker/run/docker.sock.
#   - SAM uses the docker-py library, which does NOT read contexts. It honors
#     $DOCKER_HOST and otherwise falls back to the legacy /var/run/docker.sock —
#     a path recent Docker Desktop installs no longer create unless the
#     "Allow the default Docker socket to be used" setting is enabled.
#
# So: if DOCKER_HOST is unset AND the legacy path is missing AND the Desktop
# socket exists, point SAM at the Desktop socket. Each condition is checked so
# this never overrides a deliberate DOCKER_HOST (e.g. a remote builder) and is a
# no-op on Linux, where /var/run/docker.sock is the real thing.
#   docs: https://docs.docker.com/desktop/settings/mac/
if [ -z "${DOCKER_HOST:-}" ] && [ ! -S /var/run/docker.sock ] \
   && [ -S "$HOME/.docker/run/docker.sock" ]; then
  export DOCKER_HOST="unix://$HOME/.docker/run/docker.sock"
  echo "Docker      : using Desktop socket $DOCKER_HOST"
fi

# `$(...)` is command substitution: run the command, capture stdout. This also
# doubles as a credentials check — it fails fast and clearly if the profile is
# missing or expired, before anything is built.
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
CALLER=$(aws sts get-caller-identity --query Arn --output text)
ECR_URL="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"

echo "Deploying as : $CALLER"
echo "Account/Region: $ACCOUNT / $REGION"
echo "Stack         : $STACK_NAME"
echo

# --- Authenticate Docker to ECR ----------------------------------------------
# Pipe (|) the temporary login password straight into `docker login` so the
# credential is never written to disk or shell history.
aws ecr get-login-password --region "$REGION" \
  | docker login --username AWS --password-stdin "$ECR_URL"

# --- Create the image repository (idempotent) --------------------------------
# ECR needs a repo before the first push. `2>/dev/null || true` swallows the
# "already exists" error so re-running the script is safe.
#
# NOTE: the previous version also created `returns/order-store`. That repo is NOT
# needed: the MCP servers use a stdio SUBPROCESS transport, so they ship INSIDE
# the strands image (see Dockerfile.strands) rather than running as separate
# services. Creating an unused repo invites someone to deploy a second, wrong
# copy of the tool logic — which CLAUDE.md forbids ("always go through MCP", one
# shared implementation).
aws ecr create-repository --repository-name "$ECR_REPO" --region "$REGION" \
  2>/dev/null || true

# --- Stop the image repo growing without bound -------------------------------
# COST + ORPHAN CONTROL. Two facts combine badly:
#   1. Every `sam deploy` pushes a NEW image (~1-2 GB here — the Anthropic,
#      OpenAI, Vertex, boto3 and Strands SDKs are all in it). The image it
#      replaces is not deleted; it just loses its tag and stays, billable at
#      ~$0.10/GB-month.
#   2. This repository is created HERE, not in template.yaml, so it is NOT part
#      of the CloudFormation stack. `sam delete` removes the Lambda, API, table
#      and role — and leaves this repo and every image in it behind. That is the
#      one resource in this project that survives teardown, so it is the one that
#      needs a self-cleaning rule.
#
# The policy below is evaluated by ECR itself on a schedule, so it keeps working
# whether or not anyone remembers to run cleanup. Rules apply in priority order:
#   10: expire untagged images older than 7 days — the direct fix for (1). The
#       7-day grace means a rollback to the previous image is still possible.
#   20: keep only the 10 most recent tagged images, as a backstop.
# Adjust the numbers rather than removing the policy; deleting it reintroduces
# unbounded growth silently.
#   https://docs.aws.amazon.com/AmazonECR/latest/userguide/LifecyclePolicies.html
aws ecr put-lifecycle-policy --repository-name "$ECR_REPO" --region "$REGION" \
  --lifecycle-policy-text '{
    "rules": [
      {
        "rulePriority": 10,
        "description": "Expire untagged images after 7 days",
        "selection": {
          "tagStatus": "untagged",
          "countType": "sinceImagePushed",
          "countUnit": "days",
          "countNumber": 7
        },
        "action": {"type": "expire"}
      },
      {
        "rulePriority": 20,
        "description": "Keep only the 10 most recent tagged images",
        "selection": {
          "tagStatus": "any",
          "countType": "imageCountMoreThan",
          "countNumber": 10
        },
        "action": {"type": "expire"}
      }
    ]
  }' >/dev/null

# --- Build --------------------------------------------------------------------
# `sam build` reads template.yaml's Metadata (DockerContext: ../.. = repo root,
# per CLAUDE.md) and builds the image itself. Run from deploy/aws so SAM finds
# the template.
cd "$(dirname "$0")"
sam build

# --- Deploy -------------------------------------------------------------------
# --image-repository tells SAM where to push the built image.
# --capabilities CAPABILITY_IAM acknowledges that the stack creates an IAM role
#   (the Lambda execution role). Note this role is named "$STACK_NAME-*", which
#   is exactly the scope ReturnsAgentDeploy allows — renaming the stack breaks
#   the deploy with AccessDenied. See DECISIONS #30.
# --no-confirm-changeset keeps the script non-interactive; drop it if you want
#   to review the changeset before it applies.
sam deploy \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --image-repository "$ECR_URL/$ECR_REPO" \
  --capabilities CAPABILITY_IAM \
  --no-confirm-changeset \
  --parameter-overrides "BedrockRegion=$REGION"

# --- Report the endpoint ------------------------------------------------------
# Printed rather than left for the reader to dig out of the console, so the
# smoke test below is copy-pasteable.
API=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" \
        --query "Stacks[0].Outputs[?OutputKey=='ApiEndpoint'].OutputValue" --output text)

cat <<EOF

Deployed. Smoke test — this makes a REAL Bedrock call and writes a real audit row:

  curl -s -X POST "$API" -H 'content-type: application/json' -d '{
    "request_id":"RET-SMOKE-001","order_id":"ORD-00278","customer_id":"CUST-0093",
    "item_sku":"SKU-00278-3","category":"footwear","reason":"too small",
    "request_date":"2026-08-05"}' | python3 -m json.tool

  # THESE IDS ARE REAL ROWS in data/synthetic/returns.db, and that matters.
  # The original payload here used invented ids (ORD-1007 / CUST-007 / SKU-77)
  # that match nothing, so the smoke test could only ever exercise the
  # "order not found" path — it would have reported a hard-block DENIAL as a
  # successful deploy, forever. Verify with:
  #   sqlite3 data/synthetic/returns.db \\
  #     "select o.order_id,o.customer_id,i.sku,i.category,o.order_date
  #      from orders o join order_items i on o.order_id=i.order_id
  #      where o.order_id='ORD-00278';"
  #
  # Why THIS case: footwear has a 45-day window and the order is dated
  # 2026-07-26, so a request on 2026-08-05 is 10 days in — inside the window and
  # therefore DISCRETIONARY. That is the path that actually calls the model and
  # produces a confidence score. A hard-blocked case would short-circuit before
  # Bedrock and prove much less.

Logs:   aws logs tail /aws/lambda/\$(aws cloudformation describe-stacks \\
          --stack-name $STACK_NAME --region $REGION \\
          --query "Stacks[0].Outputs[?OutputKey=='FunctionName'].OutputValue" \\
          --output text) --follow --region $REGION
Audit:  aws dynamodb scan --table-name returns-audit --region $REGION --max-items 5
EOF
