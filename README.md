# cloud-agnostic-agentic-returns

> 📖 **Read the article first:** this reference design is written up in
> [Three Frameworks, One Rule That Was Not Allowed to Bend](https://www.paullopez.ai/articles/three-frameworks-one-rule-that-was-not-allowed-to-bend),
> which walks through the why behind the architecture before you dive into the code.

**A retail returns & refunds agent, built several ways on purpose.** Given a customer's return
request, the agent checks the order, applies the store's return policy, scores the request for
fraud, asks an LLM how confident it is that the return is legitimate, and then makes one of three
decisions: **approve and refund automatically**, **send to a human reviewer**, or **deny**. The
final decision comes from a fixed, auditable rule, not from the model. Every decision is written to
an audit trail with the model used, the token count and the cost.

The same agent is built in three agent-orchestration frameworks and deployed on all three major
clouds:

| Framework | Cloud deployment | LLM |
|---|---|---|
| **LangGraph** (graph state machine with a human-in-the-loop pause) | Azure Container Apps, Table Storage audit | Azure OpenAI |
| **AWS Strands Agents** (model-driven tool-calling loop) | AWS Lambda + API Gateway, DynamoDB audit | Claude on Amazon Bedrock |
| **Google ADK** (sequential multi-agent pipeline) | Google Cloud Run Jobs (verified locally; cloud run in progress) | Gemini on Vertex AI |

CrewAI and AutoGen versions are stubbed for later. All of them share:

- **One framework-free Python core** for the domain model, the fraud scoring, the policy checks
  and the locked routing thresholds. It imports no cloud SDK and no framework.
- **One LLM provider layer**, so switching between Anthropic Claude, Azure OpenAI, Amazon Bedrock
  and Vertex AI Gemini is an environment-variable change, not a code change.
- **Two shared Model Context Protocol (MCP) servers**, built with FastMCP: an order store and a
  policy store. Every framework reaches data only through them.

The returns use case is the vehicle. The point is the architecture around it: how to keep the
business logic, the tools and the guardrails identical while the framework, the LLM and the cloud
change underneath, and to compare honestly what each framework guarantees, what it costs, and
where it needs compensating controls.

> All data is synthetic. All code is Python 3.12.

---

## What it does

Given a customer **return request**, the agent runs a fixed decision pipeline and produces one
of three outcomes: **auto-approve & refund**, **route to a human**, or **deny**.

```
Intake → ValidateOrder → CheckPolicy → FraudCheck → ScoreConfidence → Route → (outcome) → Notify
```

- **Policy** checks (return window, final sale, category rules) are deterministic and served by
  an MCP server.
- **Fraud** scoring is deterministic, explainable Python: weighted, named signals, not an LLM.
- **Confidence** is the one LLM call. It goes through `core/providers.py`, so the same code
  works with Anthropic, Azure OpenAI, Amazon Bedrock or Vertex AI Gemini.
- **Routing** is a locked, deterministic rule. The model never picks the outcome:

```python
if fraud_score > 0.70:      -> HUMAN_REVIEW   # fraud is checked first and overrides confidence
elif confidence >= 0.85:    -> AUTO_APPROVE
elif confidence >= 0.60:    -> HUMAN_REVIEW
else:                       -> DENY
```

---

## Status

| Component | Framework | Cloud | LLM | Status |
|---|---|---|---|---|
| `core/` | none | none | provider abstraction | ✅ built and tested |
| `mcp-servers/order_store`, `policy_store` | FastMCP | none | none | ✅ built and tested |
| `orchestrations/langgraph_app` | LangGraph | **Azure** Container Apps | Azure OpenAI | ✅ deployed and smoke-tested |
| `orchestrations/strands_app` | Strands Agents | **AWS** Lambda + API Gateway | Amazon Bedrock (Claude) | ✅ deployed and smoke-tested |
| `orchestrations/adk_app` | Google ADK | **GCP** Cloud Run Jobs | Vertex AI Gemini | ✅ verified locally against Vertex · ⚠️ Cloud Run path not yet run end to end |
| `orchestrations/crewai_app` | CrewAI | none | none | 🚧 stub |
| `orchestrations/autogen_app` | AutoGen | none | none | 🚧 stub |
| `evals/golden_set.jsonl` | none | none | none | 🚧 planned |
| Cross-cloud A2A | none | none | none | 🚧 planned |

Every orchestration runs **fully offline** with `RETURNS_MOCK_LLM=1`. You don't need a cloud
account or an API key to try it.

---

## Architecture

> 📐 **Full block diagram** (interface layer for each cloud, the LangGraph state machine, core, MCP,
> LLM providers and audit): [`docs/architecture.md`](docs/architecture.md)

```
          ┌─────────────────────────────────────────────────────────┐
          │  orchestrations/  langgraph · strands · adk · (crewai,  │
          │  autogen) — same pipeline, expressed per framework      │
          └──────────────┬──────────────────────────┬───────────────┘
                         │ imports                  │ stdio MCP (subprocesses)
               ┌─────────▼─────────┐      ┌─────────▼──────────────┐
               │      core/        │      │ mcp-servers/           │
               │ domain models     │      │  order-store  (orders, │
               │ fraud scoring     │      │   customers, refunds)  │
               │ routing (locked)  │      │  policy-store (rules,  │
               │ providers.py ─────┼──┐   │   eligibility)         │
               └───────────────────┘  │   └──────────┬─────────────┘
                                      │              │
              Anthropic · Azure OpenAI · Bedrock · Vertex    SQLite (synthetic)
```

The same architecture by deployment: each cloud runs one orchestration with that cloud's LLM and
audit store, and all three share `core/` and the two MCP servers.

<p align="center">
  <img src="docs/returns_agent_architecture.png"
       alt="Architecture: a return request goes to LangGraph on Azure Container Apps (Azure OpenAI, Table Storage audit), Strands on AWS Lambda (Bedrock, DynamoDB audit) or Google ADK on GCP Cloud Run (Vertex Gemini, audit not wired). All three import core/ (domain, routing, fraud scoring, policy engine, audit, providers) and call the shared FastMCP order-store and policy-store servers over stdio, which read SQLite synthetic data. CrewAI and AutoGen are placeholders."
       width="720">
</p>

**Invariants the code relies on:**

- `core/` imports **no** cloud SDK and **no** orchestration framework.
- `core/providers.py` is the **only** place LLM/cloud SDKs are imported, lazily. Switching
  providers means changing environment variables, not code.
- Every orchestration reaches data **only** through the two MCP servers. No orchestration has its
  own copy of the tool logic.
- Each orchestration and MCP server has its **own** `uv` virtualenv.
- Secrets come from each cloud's secret store or a managed identity, never from source or env
  files.

### What the framework comparison shows

The routing gate is non-negotiable, and each framework enforces it differently:

| Framework | How the gate is enforced | Can it be skipped? |
|---|---|---|
| **LangGraph** | A graph edge runs `route` → outcome node | No. The runtime can't skip a node |
| **Google ADK** | A non-LLM sub-agent inside a `SequentialAgent` | No. There's no model in that step to forget it |
| **Strands** | A prompt instruction to call a `route()` tool | **Yes.** It's compensated by a post-hoc audit invariant that fails loudly |

See [`orchestrations/FRAMEWORK-COMPARISON.md`](orchestrations/FRAMEWORK-COMPARISON.md) for the
full write-up, including cost profiles (one model call per request vs. a 5–6 turn agent loop).

### Why LangGraph is the baseline: this workflow detects fraud and moves money

A returns agent is a fraud target. A bad actor wants a refund approved without the checks that
would catch them: return-rate abuse, repeat fraud flags, a brand-new account, a hard policy
block. Every outcome either sends money out or pulls a person in. I wanted the first, reference
implementation to be one where **the safety properties come from the structure of the program,
not from a model following instructions.** LangGraph gives that, for these reasons:

- **The fraud check can't be skipped.** The pipeline is a `StateGraph` with 11 nodes that map
  one-to-one to the state machine in [`design/DESIGN.md`](design/DESIGN.md). `FraudCheck` sits
  on a fixed edge before `ScoreConfidence` and `Route`, so every request that gets past policy is
  fraud-scored. The runtime walks the edges, and no prompt, model output or customer-written
  text in the return reason can reorder or skip them. A prompt-driven agent can only be *asked*
  to run the fraud step. (Strands shows the cost: it needs a post-hoc audit invariant to catch a
  model that skips or mis-reports the routing step.)
- **The fraud override is code, not an LLM decision.** The `route` edge calls
  `core.routing.route` directly. `fraud_score > 0.70` is checked **first** and forces human review
  whatever the confidence, so even a model that is fooled into being 99% confident can't
  auto-approve a high-fraud return. The only LLM call in the graph produces a confidence number.
  It never chooses the outcome.
- **Hard blocks are structural too.** `order_valid_edge` and `policy_edge` jump straight to
  `deny`. An invalid order or a policy-blocked return never reaches confidence scoring, so no
  combination of signals can approve it.
- **Human review is a real pause.** Suspicious and borderline cases stop at the `human_review`
  node via LangGraph's `interrupt_before`, backed by a checkpointer. The run resumes only when a
  person approves (→ `IssueRefund`) or rejects (→ `Deny`), and the reviewer's note goes into the
  determination's audit reasons. That is LangGraph's built-in pause-and-resume mechanism, not
  hand-rolled control flow.
- **The paused state can't be tampered with.** The checkpointer uses an explicit
  deserialization allowlist of the `core.domain` types. That blocks the code-execution risk
  LangGraph's docs warn about if an attacker can write to the checkpoint store. It also stops an
  `Outcome` enum from quietly turning into a string after a library upgrade, in the field that
  decides whether money moves.
- **It's auditable and reproducible.** A fixed graph runs the same steps in the same order for
  every request. That makes each determination easy to explain to a reviewer, disputing customer
  or auditor. It also keeps the test suite deterministic: the 60-request synthetic set gives the
  same outcome tally on every run.

The trade-off: a graph is more rigid than a free-roaming agent, and adding a step means adding
a node and its edges. For a fraud-sensitive, money-moving decision, that rigidity is the point.

> **Current limit:** the checkpointer is the in-memory `MemorySaver`, so a paused review lives
> only as long as the process. Durable checkpoint storage is deferred to a later deployment step
> (see [`DECISIONS.md`](DECISIONS.md), "Human-in-the-loop gate via LangGraph interrupt_before").

---

## Quick start (offline, no cloud, no API key)

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/<you>/cloud-agnostic-agentic-returns.git
cd cloud-agnostic-agentic-returns

# 1. Generate the synthetic SQLite store (deterministic, stdlib only)
python3 data/generate_synthetic.py

# 2. Pick an orchestration, e.g. LangGraph
cd orchestrations/langgraph_app
uv venv .venv && source .venv/bin/activate
uv pip install -e . -e ../../core \
  -e ../../mcp-servers/order_store -e ../../mcp-servers/policy_store pytest pytest-asyncio

RETURNS_MOCK_LLM=1 python -m langgraph_app.main     # runs all 60 synthetic requests
pytest tests/ -v
```

The same pattern works for `strands_app` and `adk_app`. Swap the folder and the module name.

### Using a real LLM locally

| Orchestration | Environment variables |
|---|---|
| LangGraph | `ANTHROPIC_API_KEY`, **or** `AZURE_OPENAI_ENDPOINT` + `AZURE_OPENAI_API_KEY` + `AZURE_OPENAI_DEPLOYMENT` |
| Strands | `ANTHROPIC_API_KEY` (agent loop and confidence), **or** `RETURNS_LLM_PROVIDER=bedrock` + AWS credentials (see below) |
| ADK | `GOOGLE_CLOUD_PROJECT` (+ optional `GOOGLE_CLOUD_LOCATION`, `GOOGLE_GENAI_MODEL`) with `gcloud auth application-default login` |

#### Strands (AWS): Anthropic API key or Amazon Bedrock

The Strands app can call Claude two ways. Both run the same agent, the same MCP tools and the same
locked routing. Only the model endpoint and how you authenticate differ.

| | Anthropic API (direct) | Amazon Bedrock |
|---|---|---|
| **Auth** | `ANTHROPIC_API_KEY` | Your AWS credential chain (`AWS_PROFILE`, SSO, `~/.aws/credentials`). No API key |
| **Switch on with** | Setting the key | `RETURNS_LLM_PROVIDER=bedrock` (explicit, so stray AWS credentials never start billing by accident) |
| **Default model** | `claude-opus-5-5` (Claude Opus 5.5) | `us.anthropic.claude-sonnet-5-5` (Claude Sonnet 5.5; override with `BEDROCK_MODEL_ID`) |
| **Region** | n/a | `us-east-1` (override with `BEDROCK_REGION`) |
| **Billed to** | Your Anthropic account | The AWS account behind your credentials |
| **Matches the deployed Lambda?** | No | **Yes**: same provider, model and region defaults as `aws_lambda.py` |

**Option A: Anthropic API key**

```bash
cd orchestrations/strands_app && source .venv/bin/activate
export ANTHROPIC_API_KEY=...            # from your shell or a secret manager, never a committed file
python -m strands_app.main --limit 10
```

**Option B: Amazon Bedrock**

One-time AWS setup (full detail in [`deploy/aws/README.md`](deploy/aws/README.md) §1):

1. Enable access to the Anthropic Claude model in the Bedrock console for your region
   (Bedrock → **Model access**).
2. Create a least-privilege CLI identity with
   [`deploy/aws/create-iam-user.sh`](deploy/aws/create-iam-user.sh)
   ([walkthrough](deploy/aws/iam-instructions.md)). It grants `bedrock:InvokeModel`,
   `bedrock:Converse` and their streaming variants, and sets up the `returns-agent` profile.
3. Check that you can see the model:
   `aws bedrock list-foundation-models --region us-east-1 --by-provider Anthropic --profile returns-agent`

Then run:

```bash
cd orchestrations/strands_app && source .venv/bin/activate
RETURNS_LLM_PROVIDER=bedrock AWS_PROFILE=returns-agent \
  python -m strands_app.main --limit 10
# optional: BEDROCK_MODEL_ID=us.anthropic.claude-haiku-5-5 BEDROCK_REGION=us-east-1
```

You should see `[provider] Amazon Bedrock (<model>, <region>) via a real strands.Agent`.

Things to know about Bedrock:

- **Use the inference-profile ID, including its `us.` prefix.** Current Claude models on Bedrock
  are only callable through a cross-region inference profile. `core/providers.py` rejects a bare
  `anthropic.…` ID on the first call rather than quietly choosing cross-region routing for you,
  because which regions may process return data is a data-residency decision.
- **Both model calls go to Bedrock.** The agent loop (about 5–6 turns per request) and the single
  confidence call both bill to your AWS account, so keep `--limit` small while testing.
- **If more than one option is set, the first match wins:** `RETURNS_MOCK_LLM=1`, then
  `RETURNS_LLM_PROVIDER=bedrock`, then `ANTHROPIC_API_KEY`, then the offline stub.
- **Common errors:** `AccessDeniedException` means model access isn't enabled in that region, or
  your identity lacks the Bedrock policy. `ValidationException` mentioning on-demand throughput
  means the model ID is missing its inference-profile prefix. `NoCredentialsError` means boto3
  found no AWS credentials, so check `AWS_PROFILE` and run `aws sso login` if you use SSO.

Start with `--limit 10` to keep the spend to cents.

> ⚠️ **Prices: please check and confirm.** Cost figures in the run output come from the
> `PRICING_PER_1K` table in [`core/providers.py`](core/providers.py) (last updated 2026-12-14).
> The Anthropic API rates are list prices: Opus 5.5 $4/$20, Sonnet 5.5 $2/$10 and Haiku 5.5
> $0.10/$0.50 per million input/output tokens. The **Bedrock rates are estimates**: Anthropic's
> list price plus the 10% premium for `us.` regional inference profiles. Before relying on any
> cost number, confirm current rates on the
> [Anthropic pricing page](https://platform.claude.com/docs/en/about-claude/pricing) and the
> [Amazon Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/), and update the table. The provider refuses any model missing from
the pricing table in `core/providers.py` rather than report its cost as $0.00.

---

## Deploying to a hyperscaler

Each cloud has a self-contained runbook covering tools, account setup, IAM/permissions, model
access, deploy, smoke test, teardown and cost:

| Cloud | Runbook | What gets deployed | Command (from repo root) |
|---|---|---|---|
| **Azure** | [`deploy/azure/README.md`](deploy/azure/README.md) | LangGraph on Container Apps, Azure OpenAI, Table Storage audit | `AOAI_ACCOUNT=… AOAI_RG=… AOAI_DEPLOYMENT=… ACR=… ./deploy/azure/deploy.sh` |
| **AWS** | [`deploy/aws/README.md`](deploy/aws/README.md) · [IAM setup](deploy/aws/iam-instructions.md) | Strands on Lambda (container image) + HTTP API, Bedrock, DynamoDB audit | `AWS_PROFILE=returns-agent ./deploy/aws/deploy.sh` |
| **GCP** | [`deploy/gcp/README.md`](deploy/gcp/README.md) | ADK as a Cloud Run Job, Vertex AI Gemini, least-privilege service account | `PROJECT_ID=… ./deploy/gcp/deploy.sh` |

Common patterns across all three:

- **One image per cloud, built with the repo root as context.** Both MCP servers ship inside the
  agent image and run as stdio subprocesses, so there is one deployable unit, not three.
- **The synthetic database is generated during the image build**, so no binary is committed.
- **No secrets in source.** Azure uses a Container Apps secret (managed identity is the
  documented upgrade), AWS uses an IAM execution role, and GCP uses a service account through
  Application Default Credentials.
- **Every runbook ends with a teardown section.** The deployed endpoints have **no request
  auth**, so send them synthetic data only.

---

## Repository layout

```
core/               Cloud- and framework-agnostic domain logic, fraud scoring, routing,
                    and providers.py (Anthropic / Azure OpenAI / Bedrock / Vertex Gemini)
mcp-servers/        order_store/ and policy_store/: FastMCP servers shared by all orchestrations
orchestrations/     langgraph_app, strands_app, adk_app (built); crewai_app, autogen_app (stubs)
deploy/             azure/  aws/  gcp/: Dockerfiles, IaC (Bicep / SAM), deploy scripts, runbooks
data/               Synthetic data generator (orders, customers, policies, 60 return requests)
docs/               architecture.md: Mermaid block diagram of the whole solution;
                    returns_agent_architecture.png: per-cloud deployment diagram
design/DESIGN.md    State machine, locked thresholds, and the 6-tool MCP contract
DECISIONS.md        Architecture decision record: what, why, alternatives, blast radius
FastMCP.md          Notes on building the MCP servers with FastMCP
.github/workflows/  Path-filtered CI per component; a change to core/ re-tests every app
```

---

## Design notes

- **[`design/DESIGN.md`](design/DESIGN.md)** covers the state machine, the state
  responsibilities and the 6-tool MCP contract (`get_order`, `get_customer_history`,
  `create_refund`, `get_policy`, `check_return_window`, `evaluate_policy`).
- **[`DECISIONS.md`](DECISIONS.md)** has 35+ decision entries: why fraud overrides confidence,
  why fraud scoring isn't an LLM, why stdio MCP over HTTP, how Strands' skippable gate is
  compensated, least-privilege IAM on AWS, and the silent-failure bugs only a live deploy
  surfaced. Each entry covers what was built, why, the alternatives, the blast radius and a
  plain-language summary.
- **`create_refund` is the only state-changing tool.** The whole write and security boundary is
  concentrated there, and it records a refund receipt without mutating order data.

---

## Contributing

The CrewAI and AutoGen orchestrations, the labeled eval golden set and cross-cloud
agent-to-agent calls are open. A new orchestration must implement the same state machine,
call `core/` for logic, reach data only through the MCP servers, and keep the routing gate
deterministic. See [`CLAUDE.md`](CLAUDE.md) for the conventions and code-commenting standard.

---

*All data in this repository is synthetic. Cloud resources you deploy from it are billed to
your own accounts. Use the teardown steps in each runbook.*
