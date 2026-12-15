<!--
================================================================================
deploy/aws/README.md — AWS setup and deployment runbook
--------------------------------------------------------------------------------
WHAT THIS IS
  The zero-to-live runbook for the Strands orchestration on AWS: one Lambda
  (container image) behind an HTTP API, Claude served by Amazon Bedrock, and
  audit rows written to DynamoDB. Every command is explained, not just listed,
  so a capable engineer new to AWS can follow it end to end.
================================================================================
-->

# AWS: Strands on Lambda + Amazon Bedrock

Deploys the **Strands** returns agent to **AWS Lambda** as a container image behind an
**API Gateway HTTP API**. The LLM is **Claude on Amazon Bedrock**, and every determination writes
an audit row to **DynamoDB**. Both MCP servers ship *inside* the image and run as stdio
subprocesses, so there is one function to deploy, not three.

| File | Purpose |
|---|---|
| `template.yaml` | AWS SAM template: Lambda, HTTP API, DynamoDB table, log group, execution role |
| `Dockerfile.strands` | Lambda-capable image (agent + core + both MCP servers + synthetic data) |
| `deploy.sh` | One-shot: ECR repo + lifecycle policy → `sam build` → `sam deploy` → print endpoint |
| `create-iam-user.sh` | Creates a least-privilege deployment identity (see [`iam-instructions.md`](iam-instructions.md)) |
| `Dockerfile.order-store`, `Dockerfile.policy-store` | Standalone MCP server images (not used by the single-function topology) |

```
POST /determine ─▶ API Gateway (HTTP API) ─▶ Lambda: strands_app.aws_lambda.handler
                                                ├─ spawns order_store  (stdio MCP)
                                                ├─ spawns policy_store (stdio MCP)
                                                ├─▶ Amazon Bedrock (Claude, us.* inference profile)
                                                └─▶ DynamoDB  returns-audit
```

---

## 0. Test without AWS first

You don't need an AWS account to check that the agent works. Run this first. It separates
"is my agent correct?" from "is my cloud configured?", and those two failures are miserable to
debug at the same time.

| Tier | Command | Needs | Cost |
|---|---|---|---|
| **1. Offline stub** | `RETURNS_MOCK_LLM=1 python -m strands_app.main` | nothing | $0 |
| **2. Real LLM, no AWS** | `ANTHROPIC_API_KEY=... python -m strands_app.main --limit 10` | Anthropic API key | cents |
| **3. Bedrock, local** | `RETURNS_LLM_PROVIDER=bedrock AWS_PROFILE=returns-agent python -m strands_app.main --limit 10` | AWS credentials + Bedrock model access (§1.3–1.4) | per token |
| **4. Bedrock, deployed** | deploy (below) | AWS + Bedrock model access | per token |

Tier 3 uses the same Bedrock provider, model and region defaults as the deployed Lambda
(`BEDROCK_MODEL_ID`, `BEDROCK_REGION`), but authenticates with your local AWS profile instead of
the Lambda's execution role. It's the cheapest way to confirm Bedrock access before you deploy
anything.

```bash
cd orchestrations/strands_app
uv venv .venv && source .venv/bin/activate
uv pip install -e . -e ../../core \
  -e ../../mcp-servers/order_store -e ../../mcp-servers/policy_store pytest pytest-asyncio

python3 ../../data/generate_synthetic.py             # creates the gitignored SQLite DB
RETURNS_MOCK_LLM=1 python -m strands_app.main        # all 60 requests, offline
pytest tests/ -v
```

Tier 1 runs the tools in a fixed, scripted order. **Tier 2 is the meaningful test**: a real
`strands.Agent` whose model decides, turn by turn, which tool to call. It's the only way to check
that a real model obeys the routing policy. Start with `--limit 10`. A Strands agent makes about
5–6 model round-trips per request, where LangGraph makes one.

> **Why Strands tutorials detour through the AWS console:** `Agent(tools=[...])` with no
> `model=` silently defaults to a `BedrockModel`. This project always passes an explicit model,
> so local runs only touch AWS when you opt in with `RETURNS_LLM_PROVIDER=bedrock` (Tier 3).

| Symptom in a Tier 2 run | Meaning |
|---|---|
| `RuntimeError: ... never called route()` | The model ignored the mandatory routing tool |
| `RuntimeError: ... must always terminate in DENY` | The model routed around a hard policy block |
| `[audit-validation invariant] FAILED for N` | The model passed `route()` numbers that don't match the tool outputs |
| Outcomes differ from Tier 1 | **Expected.** A real model produces real confidences. The invariant is what's checked, not parity. |

---

## 1. Prerequisites

### 1.1 Tools

```bash
aws --version          # AWS CLI v2   https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html
sam --version          # SAM CLI      https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html
docker info            # Docker daemon running (SAM builds the image locally)
```

On macOS: `brew install awscli aws-sam-cli`, plus Docker Desktop.

> **macOS + Docker Desktop:** `sam build` can fail with *"requires a container runtime"* even
> when `docker info` works, because SAM doesn't read Docker contexts. `deploy.sh` detects this
> and sets `DOCKER_HOST` to the Docker Desktop socket for you.

### 1.2 An AWS account and a region

Pick one region and use it everywhere. The default is **`us-east-1`**, which usually has the
broadest Bedrock model availability. To change it, export `AWS_DEPLOY_REGION=<region>` before
you run both `create-iam-user.sh` and `deploy.sh`.

### 1.3 A deployment identity

Follow **[`iam-instructions.md`](iam-instructions.md)**. It creates `returns-agent-cli` with two
hand-written least-privilege policies (Bedrock invoke, SAM deploy) and walks you through checking
them with live calls. Then:

```bash
export AWS_PROFILE=returns-agent
aws sts get-caller-identity          # must show .../user/returns-agent-cli
```

### 1.4 Enable Bedrock model access

IAM permission to *call* Bedrock is not the same as access to a *model*. You enable each model
per region in the console:

1. Console → **Amazon Bedrock** → **Model access** (in your deploy region)
2. **Modify model access** → enable the Anthropic Claude model(s) you want
3. Some models ask for a short use-case form. Approval is usually quick but can take longer, so
   request it early.

Docs: https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html

> **Model IDs:** Bedrock IDs are namespaced (`anthropic.claude-...`), and current Claude models
> must be called through a **cross-region inference profile** with a region prefix
> (`us.anthropic.claude-...`). The template's default is
> `us.anthropic.claude-sonnet-5-5` (Claude Sonnet 5.5). Override it with the `BedrockModelId`
> parameter, using an ID from `aws bedrock list-foundation-models`.

### "Am I ready?" checklist

```bash
aws --version && sam --version
aws sts get-caller-identity --query Arn --output text
aws bedrock list-foundation-models --region us-east-1 --by-provider Anthropic \
  --query "modelSummaries[0].modelId" --output text
docker info >/dev/null 2>&1 && echo "docker: ok"
```

---

## 2. Deploy

Run from the **repo root**:

```bash
export AWS_PROFILE=returns-agent
./deploy/aws/deploy.sh
```

`deploy.sh`:

1. Reads your account ID from `sts get-caller-identity`. Nothing is hardcoded.
2. Logs Docker in to ECR, creates the `returns/strands` repository if it's missing, and applies
   a **lifecycle policy**: untagged images expire after 7 days, and at most 10 tagged images
   are kept.
3. `sam build` builds `Dockerfile.strands` with the repo root as build context.
4. `sam deploy` creates or updates the `returns-agent` stack. Don't rename the stack: the
   deploy policy only allows IAM roles named `returns-agent-*`.
5. Prints the API endpoint and a ready-to-paste smoke test.

To use a different model, add a parameter override to the `sam deploy` call in `deploy.sh`,
for example `BedrockModelId=us.anthropic.claude-haiku-5-5` (Claude Haiku 5.5, the cheaper option).

---

## 3. Smoke test

`deploy.sh` prints this with your real endpoint filled in:

```bash
curl -s -X POST "https://<api-id>.execute-api.us-east-1.amazonaws.com/determine" \
  -H 'content-type: application/json' -d '{
    "request_id":"RET-SMOKE-001","order_id":"ORD-00278","customer_id":"CUST-0093",
    "item_sku":"SKU-00278-3","category":"footwear","reason":"too small",
    "request_date":"2026-08-05"}' | python3 -m json.tool
```

The IDs are real rows in the synthetic dataset. The request falls inside footwear's 45-day
window, so it takes the *discretionary* path, which calls the model and produces a confidence
score. A made-up order ID would only exercise "order not found" and would prove nothing.

```bash
# Logs and audit rows
aws logs tail /aws/lambda/<FunctionName> --follow --region us-east-1
aws dynamodb scan --table-name returns-audit --region us-east-1 --max-items 5
```

> ⚠️ **The HTTP API has no auth.** Send it synthetic data only. Before any real use, add an
> authorizer (IAM, JWT or Lambda) or put it behind a private network.

---

## 4. Teardown

```bash
sam delete --stack-name returns-agent --region us-east-1          # Lambda, API, table, role, logs
aws ecr delete-repository --repository-name returns/strands --force --region us-east-1
```

The ECR repository is created by `deploy.sh`, not by the stack, so **`sam delete` leaves it
behind**. Delete it explicitly. To remove the deployment identity too, see
[`iam-instructions.md`](iam-instructions.md) §7.

### Cost posture

- **Lambda scales to zero.** It costs close to nothing while idle.
- **Bedrock** is billed per token, only when called.
- **DynamoDB on-demand** is effectively free at this volume.
- **ECR** storage costs about $0.10 per GB-month, and the image is around 1–2 GB. It's the one
  thing that outlives `sam delete`.
