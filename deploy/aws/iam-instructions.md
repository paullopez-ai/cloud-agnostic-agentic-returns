# AWS IAM Setup — a least-privilege deployment identity

**Script:** [`create-iam-user.sh`](create-iam-user.sh). Read it before you run it. Every policy
statement has a comment saying what it unlocks.

This guide creates a dedicated IAM user, `returns-agent-cli`, that can do two things: call Amazon
Bedrock and deploy this project's SAM stack. Nothing else. Follow it once per AWS account.

> **Two failures that look alike.** Permission to *call* Bedrock (this guide) and account-level
> *model access* (enabled in the Bedrock console, see [`README.md`](README.md) §1.4) are
> separate gates, and their error messages are similar. If a call still fails after you finish
> this guide, check model access before you re-read the policy.

---

## 1. Why a dedicated user rather than your existing CLI identity

Most accounts already have a CLI identity for some other job. Adding Bedrock, Lambda,
CloudFormation and IAM role creation to it would mean that "what can that user do?" could only
be answered by reading this repo. A separate identity per workload keeps a leaked key's damage
limited to that workload. It also makes teardown one deletion.

**The trade-off:** one more set of credentials to rotate, and you must remember to pass
`--profile returns-agent` (§5).

> **The better long-term option is a role.** A role assumed with `sts:AssumeRole`, or OIDC
> federation from CI, leaves no static key to leak. A named-profile user is used here because the
> deploy path is a developer laptop running `deploy.sh`. If the pipeline moves to CI, switch.

---

## 2. Get admin credentials (console)

You need a principal that can create IAM users and policies. Use an admin IAM user, not root
access keys.

1. Sign in to the [IAM console](https://console.aws.amazon.com/iam/) with an identity that can
   create users. Use the root user only if nothing else exists.
2. **Users → Create user** → for example `admin-cli`. Leave console access unchecked. This user
   only needs an access key.
3. **Attach policies directly → `AdministratorAccess`**.
4. Open the user → **Security credentials → Create access key → Command Line Interface (CLI)**.
5. Configure it locally as a named profile:

```bash
aws configure --profile admin
# Default region name:   us-east-1
# Default output format: json

aws sts get-caller-identity --profile admin   # should show .../user/admin-cli
```

> **Keep the admin profile until teardown.** §7 needs admin rights too, because
> `returns-agent-cli` cannot delete itself. You can deactivate its key between uses instead.

**Avoid root access keys.** AWS recommends against creating them
([docs](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_root-user.html)). Policies can't scope
or deny them. If you do use them, delete them as soon as §3 is done. Make sure MFA is enabled on
the root user.

---

## 3. Run the script

From the repo root:

```bash
AWS_PROFILE=admin ./deploy/aws/create-iam-user.sh
# optional: AWS_DEPLOY_REGION=us-west-2 AWS_PROFILE=admin ./deploy/aws/create-iam-user.sh
```

It will:

1. Print the identity it is running as, and refuse to run as `returns-agent-cli` itself.
2. Create the customer-managed policy **`ReturnsAgentBedrockInvoke`**, which can only invoke
   and list models.
3. Create the customer-managed policy **`ReturnsAgentDeploy`**: ECR, CloudFormation, Lambda,
   API Gateway, Logs, DynamoDB, Secrets Manager, and IAM role creation scoped to this project.
4. Create the user **`returns-agent-cli`**, tagged `Project=returns-agent`.
5. Attach both policies.
6. Print an access key **once**.

The script is idempotent, so you can re-run it after a partial failure. The access key is the
exception. If the user already has a key, the script says so and creates nothing. AWS allows
two keys per user, and silently creating a second one is how orphaned credentials happen.

The account ID is read from your credentials at run time. Nothing in the repo hardcodes it.

### What the policies deliberately do *not* grant

| Not granted | Why |
|---|---|
| `AmazonBedrockFullAccess` | It includes provisioned-throughput purchase and model customization. Both can commit real money, and this project uses neither. |
| `PowerUserAccess` | It works, but it grants every service in the account. The two policies here name only what the deploy touches. |
| IAM role creation for arbitrary names | Scoped to `arn:aws:iam::<ACCOUNT_ID>:role/returns-agent-*`. Unscoped `iam:CreateRole` plus `iam:PassRole` is a **privilege-escalation path**: create an admin role, attach it to a Lambda, run anything. |
| S3 outside SAM's buckets | Limited to `aws-sam-cli-managed-*`. Your other S3 data stays out of reach. |

⚠️ **`lambda:*`, `logs:*` and `apigateway:*` are account-wide**, because CloudFormation
generates those resource names and they can't be known before the stack exists. This is the
one real over-grant. Once the stack has run, narrow these against the real ARNs.

---

## 4. Region

`create-iam-user.sh` and `deploy.sh` both default to **`us-east-1`**, which usually has the
broadest and earliest Bedrock model availability. To use a different region, set
`AWS_DEPLOY_REGION` to the same value for **both** scripts. If the deploy region and your CLI
default region differ, you get "model not found" errors that look like access problems.

---

## 5. Configure and verify

```bash
aws configure --profile returns-agent
# Access key / secret: from the script output
# Default region name:   us-east-1
# Default output format: json
```

Verify with a live call, not a policy read. A policy that *looks* right and a call that *works*
are different claims, and only the second is evidence.

```bash
# 1. Identity resolves. READ THE ARN, not just the exit code (see the trap below).
aws sts get-caller-identity --profile returns-agent
# expect .../user/returns-agent-cli

# 2. Bedrock is reachable
aws bedrock list-foundation-models --region us-east-1 --profile returns-agent \
  --by-provider Anthropic --query 'modelSummaries[].modelId' --output table

# 3. Model access is real, not just permitted. This is a billable call that costs well
#    under a cent. Note the mandatory "us." prefix (explained below).
aws bedrock-runtime invoke-model --region us-east-1 --profile returns-agent \
  --model-id us.anthropic.claude-sonnet-4-5-20250929-v1:0 \
  --body '{"anthropic_version":"bedrock-2023-05-31","max_tokens":10,"messages":[{"role":"user","content":"say ok"}]}' \
  --cli-binary-format raw-in-base64-out \
  /dev/stdout
```

> **Trap: verifying as the wrong principal.** If you paste the *admin* key into the
> `returns-agent` profile by mistake, every check above passes, because `AdministratorAccess`
> permits everything. That "confirms" a policy that was never exercised. A successful call is
> evidence only if it ran as the intended principal.

**Reading the failure modes:**

| Error | Meaning | Fix |
|---|---|---|
| `AccessDeniedException ... not authorized to perform: bedrock:*` | IAM problem | Re-run §3 and confirm `--profile returns-agent` |
| `AccessDeniedException ... You don't have access to the model` | Model access, not IAM | Bedrock console → **Model access** → enable the model in your region |
| `ValidationException ... on-demand throughput isn't supported` | The model needs an inference profile | Prefix the model ID with `us.` (or `eu.` / `apac.`) |
| `Could not connect to the endpoint URL` | Wrong region | Pass `--region` explicitly |

> ⚠️ **The `us.` inference-profile prefix is required.** `list-foundation-models` lists
> `anthropic.claude-sonnet-4-5-20250929-v1:0`, but you can't invoke it directly. Only
> `us.anthropic.claude-sonnet-4-5-20250929-v1:0` works. `core/providers.py`'s `BedrockProvider`
> accounts for this. The prefix means a *cross-region* inference profile: requests may be served
> from any US region. Keep that in mind if data residency matters to you.

---

## 6. Using it from the project

`boto3` reads the same profiles the CLI does, so no code changes are needed:

```bash
export AWS_PROFILE=returns-agent
./deploy/aws/deploy.sh
```

`aws configure` writes credentials to `~/.aws/credentials`, outside the project tree. Never put
the secret access key in a file in this repo, a commit message or a chat window.

---

## 7. Teardown

Remove the identity so a stale key can't outlive the project:

```bash
ACCT=$(aws sts get-caller-identity --query Account --output text --profile admin)
for k in $(aws iam list-access-keys --user-name returns-agent-cli \
             --query 'AccessKeyMetadata[].AccessKeyId' --output text --profile admin); do
  aws iam delete-access-key --user-name returns-agent-cli --access-key-id "$k" --profile admin
done
aws iam detach-user-policy --user-name returns-agent-cli \
  --policy-arn arn:aws:iam::$ACCT:policy/ReturnsAgentBedrockInvoke --profile admin
aws iam detach-user-policy --user-name returns-agent-cli \
  --policy-arn arn:aws:iam::$ACCT:policy/ReturnsAgentDeploy --profile admin
aws iam delete-user --user-name returns-agent-cli --profile admin
aws iam delete-policy --policy-arn arn:aws:iam::$ACCT:policy/ReturnsAgentBedrockInvoke --profile admin
aws iam delete-policy --policy-arn arn:aws:iam::$ACCT:policy/ReturnsAgentDeploy --profile admin
```

Order matters. AWS won't delete a user that still has keys or attached policies, and won't delete
a policy that is still attached to anything.

---

## 8. Checklist

- [ ] Admin profile works: `aws sts get-caller-identity --profile admin`
- [ ] `AWS_PROFILE=admin ./deploy/aws/create-iam-user.sh` completed
- [ ] Access key configured as profile `returns-agent` in your deploy region
- [ ] `aws sts get-caller-identity --profile returns-agent` shows `returns-agent-cli`
- [ ] `list-foundation-models` returns Anthropic model IDs
- [ ] `invoke-model` returns a completion
- [ ] Root access keys deleted, if you created any
