#!/bin/bash
# ============================================================================
# deploy/aws/create-iam-user.sh — create the Day-7 deployment identity
# ----------------------------------------------------------------------------
# WHAT THIS DOES
#   Creates one IAM user (`returns-agent-cli`) carrying exactly the permissions
#   the Day-7 AWS build needs: call Amazon Bedrock, and let AWS SAM deploy the
#   Strands agent (ECR + Lambda + CloudFormation + DynamoDB + Logs), including
#   the IAM roles SAM creates on the stack's behalf.
#
# WHY A NEW USER INSTEAD OF BROADENING AN EXISTING ONE
#   Most accounts already have a narrow CLI identity for some other job (e.g. S3
#   access). Broadening it would turn a well-understood identity into a
#   general-purpose one, and any future audit of "what can that user do?" would
#   then have to reason about Bedrock and CloudFormation too. A separate identity
#   per workload keeps the blast radius of a leaked key proportional to that
#   workload, and teardown is a single deletion.
#
# WHO CAN RUN THIS
#   Credentials with IAM admin rights (create users, policies, access keys). A
#   narrow day-to-day CLI user will fail every call below with AccessDenied. See
#   iam-instructions.md §2 for how to get admin credentials without using root
#   access keys (which AWS advises against creating at all:
#   https://docs.aws.amazon.com/IAM/latest/UserGuide/id_root-user.html).
#
# COST / BUSINESS CONSEQUENCE
#   Creating IAM users, policies and access keys is free. What this unlocks is
#   not: the Bedrock permissions granted here allow per-token charges against
#   your account, and the deploy permissions allow creating Lambda, ECR
#   and DynamoDB resources that bill. Nothing here spends money on its own — it
#   removes the barrier that currently prevents spending.
#
# SAFETY
#   Idempotent: every create is guarded, so a re-run after a partial failure is
#   safe. The ONE exception is access-key creation (§5), which is deliberately
#   skipped if a key already exists — AWS allows two keys per user and silently
#   creating a second one is how orphaned credentials happen.
#
#   IAM docs: https://docs.aws.amazon.com/IAM/latest/UserGuide/
#   SAM permissions: https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/sam-permissions.html
# ============================================================================
set -euo pipefail
# -e stop on first error · -u error on unset variable (catches typo'd names
# before they expand to empty and widen a policy) · -o pipefail so a failure
# inside a pipeline is not masked by a successful last command.

# --- Configuration -----------------------------------------------------------
# REGION: defaults to us-east-1 and MUST match deploy/aws/deploy.sh. If your
# AWS CLI default region differs from the deploy region you get a
# mismatch that produces "model not found" errors that look like access
# problems. us-east-1 wins because it consistently has the broadest and earliest
# Bedrock model availability (deploy/aws/README.md §1.2).
REGION="${AWS_DEPLOY_REGION:-us-east-1}"   # override via env; keep in sync with deploy.sh
USER_NAME="returns-agent-cli"
STACK_NAME="returns-agent"          # must match deploy.sh's --stack-name
BEDROCK_POLICY="ReturnsAgentBedrockInvoke"
DEPLOY_POLICY="ReturnsAgentDeploy"

# Account ID is read from whoever is running this, NOT hardcoded — that way the
# script fails loudly if you are authenticated to the wrong account rather than
# writing policies that silently reference someone else's ARNs.
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
CALLER=$(aws sts get-caller-identity --query Arn --output text)
echo "Running as: $CALLER  (account $ACCOUNT, region $REGION)"

# Guard: refuse to run as the very user we are creating. That user has no IAM
# rights, so without this the script fails 8 calls deep with a confusing
# AccessDenied.
case "$CALLER" in
  *:user/"$USER_NAME")
    echo "ERROR: $USER_NAME cannot create IAM users; run this with admin credentials." >&2
    echo "       See deploy/aws/iam-instructions.md §2." >&2
    exit 1 ;;
esac

# --- 1. The Bedrock policy ---------------------------------------------------
# WHY NOT the AWS-managed `AmazonBedrockFullAccess`: that grants provisioned
# throughput purchase, model customization (training jobs), and knowledge-base
# management — all of which can commit real money, and none of which this
# project does. We call models and list them. That is the whole surface.
#
# Resource "*" on InvokeModel is deliberate and NOT laziness: foundation-model
# ARNs are regional and versioned (arn:aws:bedrock:us-east-1::foundation-model/
# anthropic.claude-...), so pinning them means editing IAM every time a model ID
# changes. The narrowing that actually matters here is on ACTIONS.
#   Bedrock IAM reference: https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonbedrock.html
cat > /tmp/returns-bedrock-policy.json <<'JSON'
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "InvokeAndDiscoverModels",
      "Effect": "Allow",
      "Action": [
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream",
        "bedrock:Converse",
        "bedrock:ConverseStream",
        "bedrock:ListFoundationModels",
        "bedrock:GetFoundationModel",
        "bedrock:ListInferenceProfiles",
        "bedrock:GetInferenceProfile"
      ],
      "Resource": "*"
    }
  ]
}
JSON

# CHANGING THIS POLICY AFTER THE FIRST RUN: `create-policy` below is guarded with
# `|| true`, so re-running this script does NOT pick up edits to the JSON — it
# hits EntityAlreadyExists and silently keeps the OLD policy. IAM policies are
# versioned; to publish an edit you must create a new version and make it the
# default (run as an admin profile, from the repo root):
#
#   aws iam create-policy-version --profile admin \
#     --policy-arn arn:aws:iam::<ACCOUNT>:policy/ReturnsAgentDeploy \
#     --policy-document file:///tmp/returns-deploy-policy.json \
#     --set-as-default
#
# A managed policy holds at most 5 versions; delete an old one with
# `aws iam delete-policy-version` if that limit is hit.
#   https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies_managed-versioning.html
#
# `|| true` on create-policy: a second run hits EntityAlreadyExists, which is
# the desired end state, not an error. We re-read the ARN afterwards either way.
aws iam create-policy \
  --policy-name "$BEDROCK_POLICY" \
  --policy-document file:///tmp/returns-bedrock-policy.json \
  --description "Invoke and list Bedrock foundation models for returns-agent" \
  >/dev/null 2>&1 || echo "  (policy $BEDROCK_POLICY already exists — reusing)"

# --- 2. The deployment policy ------------------------------------------------
# This is what SAM needs to turn deploy/aws/template.yaml into running
# infrastructure. Each block below maps to a step in deploy.sh.
#
# THE IAM BLOCK IS THE SECURITY-RELEVANT ONE. SAM creates execution roles for
# the Lambda functions in the stack, so this user must be able to create roles
# and attach policies to them. That is a privilege-escalation vector in general
# (create a role with AdministratorAccess, pass it to a Lambda, run anything),
# which is why it is scoped by RESOURCE to role names CloudFormation generates
# for this stack only: "returns-agent-*". A role named anything else cannot be
# created, modified, or passed by this user.
#   Escalation background: https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies_create-console.html
#   PassRole: https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_passrole.html
cat > /tmp/returns-deploy-policy.json <<JSON
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "EcrPushImages",
      "Effect": "Allow",
      "Action": [
        "ecr:GetAuthorizationToken",
        "ecr:CreateRepository",
        "ecr:DescribeRepositories",
        "ecr:DeleteRepository",
        "ecr:BatchCheckLayerAvailability",
        "ecr:InitiateLayerUpload",
        "ecr:UploadLayerPart",
        "ecr:CompleteLayerUpload",
        "ecr:PutImage",
        "ecr:BatchGetImage",
        "ecr:GetDownloadUrlForLayer",
        "ecr:SetRepositoryPolicy",
        "ecr:GetRepositoryPolicy",
        "ecr:PutLifecyclePolicy",
        "ecr:GetLifecyclePolicy"
      ],
      "Resource": "*"
    },
    {
      "Sid": "CloudFormationStack",
      "Effect": "Allow",
      "Action": "cloudformation:*",
      "Resource": [
        "arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/${STACK_NAME}/*",
        "arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/${STACK_NAME}-*/*",
        "arn:aws:cloudformation:${REGION}:aws:transform/Serverless-2016-10-31"
      ]
    },
    {
      "Sid": "SamArtifactBuckets",
      "Effect": "Allow",
      "Action": [
        "s3:CreateBucket",
        "s3:GetBucketLocation",
        "s3:ListBucket",
        "s3:PutObject",
        "s3:GetObject",
        "s3:DeleteObject",
        "s3:PutBucketPolicy",
        "s3:GetBucketPolicy",
        "s3:PutEncryptionConfiguration",
        "s3:PutBucketVersioning",
        "s3:PutBucketPublicAccessBlock"
      ],
      "Resource": [
        "arn:aws:s3:::aws-sam-cli-managed-*",
        "arn:aws:s3:::aws-sam-cli-managed-*/*"
      ]
    },
    {
      "Sid": "LambdaAndApi",
      "Effect": "Allow",
      "Action": [
        "lambda:*",
        "apigateway:*",
        "logs:*"
      ],
      "Resource": "*"
    },
    {
      "Sid": "DynamoDbAuditTable",
      "Effect": "Allow",
      "Action": "dynamodb:*",
      "Resource": [
        "arn:aws:dynamodb:${REGION}:${ACCOUNT}:table/returns-*",
        "arn:aws:dynamodb:${REGION}:${ACCOUNT}:table/returns-*/index/*"
      ]
    },
    {
      "Sid": "SecretsForRuntimeConfig",
      "Effect": "Allow",
      "Action": [
        "secretsmanager:GetSecretValue",
        "secretsmanager:DescribeSecret",
        "secretsmanager:CreateSecret",
        "secretsmanager:PutSecretValue",
        "secretsmanager:TagResource"
      ],
      "Resource": "arn:aws:secretsmanager:${REGION}:${ACCOUNT}:secret:returns-*"
    },
    {
      "Sid": "SamRolesForThisStackOnly",
      "Effect": "Allow",
      "Action": [
        "iam:CreateRole",
        "iam:DeleteRole",
        "iam:GetRole",
        "iam:PassRole",
        "iam:AttachRolePolicy",
        "iam:DetachRolePolicy",
        "iam:PutRolePolicy",
        "iam:DeleteRolePolicy",
        "iam:GetRolePolicy",
        "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies",
        "iam:TagRole",
        "iam:UpdateAssumeRolePolicy"
      ],
      "Resource": "arn:aws:iam::${ACCOUNT}:role/${STACK_NAME}-*"
    },
    {
      "Sid": "ReadOwnIdentity",
      "Effect": "Allow",
      "Action": [
        "sts:GetCallerIdentity",
        "iam:ListAttachedUserPolicies",
        "iam:GetUser"
      ],
      "Resource": "*"
    }
  ]
}
JSON

aws iam create-policy \
  --policy-name "$DEPLOY_POLICY" \
  --policy-document file:///tmp/returns-deploy-policy.json \
  --description "SAM deploy permissions for the returns-agent stack" \
  >/dev/null 2>&1 || echo "  (policy $DEPLOY_POLICY already exists — reusing)"

# --- 3. The user -------------------------------------------------------------
# Tags are not cosmetic: six months from now "why does this user exist and can I
# delete it?" is answerable from the console without reading this repo.
aws iam create-user \
  --user-name "$USER_NAME" \
  --tags Key=Project,Value=returns-agent Key=ManagedBy,Value=deploy/aws/create-iam-user.sh \
  >/dev/null 2>&1 || echo "  (user $USER_NAME already exists — reusing)"

# --- 4. Attach ---------------------------------------------------------------
# attach-user-policy is idempotent by nature (re-attaching is a no-op), so no
# guard is needed here.
aws iam attach-user-policy --user-name "$USER_NAME" \
  --policy-arn "arn:aws:iam::${ACCOUNT}:policy/${BEDROCK_POLICY}"
aws iam attach-user-policy --user-name "$USER_NAME" \
  --policy-arn "arn:aws:iam::${ACCOUNT}:policy/${DEPLOY_POLICY}"
echo "Attached both policies to $USER_NAME."

# --- 5. Access key -----------------------------------------------------------
# The secret is shown ONCE by AWS and is unrecoverable afterwards. We print it to
# the terminal and never write it to a file — CLAUDE.md forbids secrets in source
# or env files, and `aws configure` stores it in ~/.aws/credentials, outside the
# repo. Do NOT paste this output into a commit, an issue, or a chat window.
EXISTING=$(aws iam list-access-keys --user-name "$USER_NAME" \
  --query 'length(AccessKeyMetadata)' --output text)
if [ "$EXISTING" != "0" ]; then
  echo
  echo "NOTE: $USER_NAME already has $EXISTING access key(s); not creating another."
  echo "      If you lost the secret, delete the old key first:"
  echo "      aws iam list-access-keys --user-name $USER_NAME"
  echo "      aws iam delete-access-key --user-name $USER_NAME --access-key-id <id>"
else
  echo
  echo "=== ACCESS KEY — the secret below is shown ONCE. Copy it now. ==="
  aws iam create-access-key --user-name "$USER_NAME" \
    --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text
  echo "================================================================"
  echo "Configure it as a NAMED PROFILE (leaves your default profile untouched):"
  echo "  aws configure --profile returns-agent"
  echo "  # region: $REGION   output: json"
fi

# Clean up the policy documents — they contain no secrets, but leaving IAM
# policy JSON in /tmp is untidy and invites editing the wrong copy later.
rm -f /tmp/returns-bedrock-policy.json /tmp/returns-deploy-policy.json

echo
echo "Done. Verify with:"
echo "  aws sts get-caller-identity --profile returns-agent"
echo "  aws bedrock list-foundation-models --region $REGION --profile returns-agent \\"
echo "      --by-provider Anthropic --query 'modelSummaries[].modelId' --output table"
