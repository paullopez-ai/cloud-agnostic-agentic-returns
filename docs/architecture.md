# Architecture

A high-level block diagram of the solution. A request enters through a **cloud-specific
interface layer** (①). It's handled by an **orchestration framework** (②); LangGraph is shown
expanded as its state machine. Every framework shares the same **business logic** (③) and
**MCP tools** (④). The one LLM call goes through a **provider abstraction** (⑤), and every
determination leaves an **audit record** (⑥).

> Diagram source: [`architecture.mmd`](architecture.mmd) (the same code; paste it into
> [mermaid.live](https://mermaid.live) to edit). If you change the diagram, update both files.

```mermaid
flowchart TB
    caller(["Caller<br/>return request JSON"])

    %% ---------------- Hyperscaler interface layer ----------------
    subgraph IFACE["① Hyperscaler interface layer"]
        direction LR
        subgraph AZ["Azure"]
            direction TB
            az_in["Container Apps ingress<br/>POST /returns · GET /health"]
            az_app["FastAPI on uvicorn :8080<br/>langgraph_app.server"]
            az_in --> az_app
        end
        subgraph AWS["AWS"]
            direction TB
            aws_in["API Gateway HTTP API<br/>POST /determine"]
            aws_fn["Lambda, container image<br/>strands_app.aws_lambda.handler"]
            aws_in --> aws_fn
        end
        subgraph GCP["Google Cloud"]
            direction TB
            gcp_in["Cloud Run Job<br/>gcloud run jobs execute"]
            gcp_cli["Batch CLI<br/>python -m adk_app.main --limit N"]
            gcp_in --> gcp_cli
        end
    end

    caller --> az_in
    caller --> aws_in
    caller -.->|"batch trigger"| gcp_in

    %% ---------------- Orchestration layer ----------------
    subgraph ORCH["② Orchestration layer: the same pipeline, one framework per cloud"]
        direction LR
        subgraph LG["LangGraph state machine (langgraph_app)"]
            direction TB
            lg_start(("START")) --> intake["Intake"]
            intake --> validate["ValidateOrder"]
            validate -->|"order found"| policy["CheckPolicy"]
            validate -->|"not found"| deny["Deny"]
            policy -->|"allowed or discretionary"| fraud["FraudCheck"]
            policy -->|"hard block"| deny
            fraud --> score["ScoreConfidence<br/>(the one LLM call)"]
            score --> route{"Route<br/>locked thresholds"}
            route -->|"fraud > 0.70"| human["HumanReview<br/>interrupt_before: pause for a person"]
            route -->|"confidence ≥ 0.85"| approve["AutoApprove"]
            route -->|"0.60 ≤ confidence < 0.85"| human
            route -->|"confidence < 0.60"| deny
            human -->|"approved"| refund["IssueRefund"]
            human -->|"rejected"| deny
            approve --> refund
            refund --> notify["Notify<br/>emit audit record"]
            deny --> notify
            notify --> lg_end(("END"))
        end
        strands["Strands agent (strands_app)<br/>model-driven tool loop<br/>mandatory route() tool<br/>+ post-hoc audit invariant"]
        adk["Google ADK (adk_app)<br/>SequentialAgent of sub-agents<br/>routing step has no LLM"]
        stubs["CrewAI · AutoGen<br/>(stubs)"]
    end

    az_app --> lg_start
    aws_fn --> strands
    gcp_cli --> adk

    %% ---------------- Shared core ----------------
    subgraph CORE["③ core/: cloud- and framework-agnostic business logic"]
        direction LR
        c_fraud["fraud_scoring<br/>deterministic, explainable"]
        c_policy["policy_engine<br/>prompt + reply schema"]
        c_route["routing<br/>fraud first, then confidence"]
        c_audit["domain · audit<br/>Pydantic models"]
        c_prov["providers.py<br/>the ONLY place LLM/cloud SDKs are imported"]
    end

    %% ---------------- MCP tool layer ----------------
    subgraph MCP["④ MCP tool layer: stdio subprocesses shared by every orchestration"]
        direction LR
        m_order["order-store<br/>get_order · get_customer_history<br/>create_refund (only write)"]
        m_policy["policy-store<br/>get_policy · check_return_window<br/>evaluate_policy"]
        db[("SQLite<br/>synthetic data")]
        m_order --> db
        m_policy --> db
    end

    %% LangGraph nodes -> the core module or MCP tool each one calls
    validate -.-> m_order
    policy -.-> m_policy
    fraud -.-> m_order
    fraud -.-> c_fraud
    score -.-> c_policy
    route -.-> c_route
    refund -.-> m_order
    notify -.-> c_audit

    %% The other orchestrations use the same core and the same MCP servers
    strands -.-> CORE
    strands -.-> MCP
    adk -.-> CORE
    adk -.-> MCP

    %% ---------------- LLM providers ----------------
    subgraph LLM["⑤ LLM providers: chosen by environment variables, not code"]
        direction LR
        aoai["Azure OpenAI<br/>GPT deployment"]
        bedrock["Amazon Bedrock<br/>Claude, us.* inference profile"]
        vertex["Vertex AI<br/>Gemini"]
        anthropic["Anthropic API<br/>local development"]
        stub["Offline stub<br/>RETURNS_MOCK_LLM=1"]
    end

    c_prov -->|"key held as a Container Apps secret"| aoai
    c_prov -->|"Lambda IAM execution role"| bedrock
    c_prov -->|"service account via ADC"| vertex
    c_prov -.-> anthropic
    c_prov -.-> stub

    %% ---------------- Audit sinks ----------------
    subgraph AUDIT["⑥ Audit trail"]
        direction LR
        tbl[("Azure Table Storage<br/>determinations")]
        ddb[("DynamoDB<br/>returns-audit")]
        logs[("Cloud Logging<br/>job output")]
    end

    notify --> tbl
    strands --> ddb
    adk --> logs

    %% ---------------- Styling: one colour per cloud ----------------
    classDef azure fill:#e6f2fb,stroke:#0078d4,color:#0b3a5e
    classDef aws fill:#fff4e5,stroke:#ff9900,color:#5c3700
    classDef gcp fill:#e8f5ec,stroke:#34a853,color:#173d22
    classDef neutral fill:#f4f4f5,stroke:#71717a,color:#27272a
    classDef gate fill:#fdecec,stroke:#d93025,color:#5f1410

    class az_in,az_app,aoai,tbl azure
    class aws_in,aws_fn,strands,bedrock,ddb aws
    class gcp_in,gcp_cli,adk,vertex,logs gcp
    class anthropic,stub,stubs neutral
    class route,human gate
```

**Legend:** blue = Azure, orange = AWS, green = Google Cloud, red = the routing gate and the
human-review pause, grey = local or offline. Solid arrows are the request path. Dotted arrows are
calls into `core/`, the MCP tools, or the local-only LLM options.

---

## The layers

### ① Hyperscaler interface layer

Each cloud hosts one orchestration, so the comparison varies one framework per cloud:

| Cloud | Entry point | Compute | Runs |
|---|---|---|---|
| **Azure** | Container Apps ingress: `POST /returns`, `GET /health` | Container App (FastAPI) | LangGraph |
| **AWS** | API Gateway HTTP API: `POST /determine` | Lambda (container image) | Strands |
| **GCP** | `gcloud run jobs execute` (batch) | Cloud Run Job | Google ADK |

The ADK app is a batch CLI that processes N requests and exits, so on GCP it runs as a **Job**,
not an HTTP service. Setup for each cloud: [`deploy/azure`](../deploy/azure/README.md) ·
[`deploy/aws`](../deploy/aws/README.md) · [`deploy/gcp`](../deploy/gcp/README.md).

### ② Orchestration layer

Every framework runs the **same state machine** defined in [`design/DESIGN.md`](../design/DESIGN.md).
Only how it's expressed changes:

- **LangGraph** uses graph nodes and conditional edges. The `Route` step is an edge the runtime
  can't skip. `HumanReview` uses `interrupt_before`, so the run pauses at a checkpoint until a
  person approves or rejects.
- **Strands** uses a model-driven tool loop. The model *could* skip routing, so a mandatory
  `route()` tool and a post-hoc audit invariant enforce it.
- **Google ADK** uses a `SequentialAgent` whose routing sub-agent contains no LLM, so there's
  nothing in that step that could forget it.

Comparison write-up: [`orchestrations/FRAMEWORK-COMPARISON.md`](../orchestrations/FRAMEWORK-COMPARISON.md).

### ③ `core/`: shared business logic

`core/` has no cloud SDK or framework imports. Fraud scoring is deterministic and explainable.
Routing applies the locked thresholds: **fraud > 0.70 forces human review; otherwise
≥ 0.85 auto-approves, 0.60–0.85 goes to a human, and < 0.60 is denied.** The model supplies a
confidence score but never chooses the outcome.

### ④ MCP tool layer

Two MCP servers expose six tools and run as **stdio subprocesses** inside each agent's
container, so each cloud deploys one unit. `create_refund` is the only tool that writes, so the
security boundary is concentrated there.

### ⑤ LLM providers

`core/providers.py` is the only module that imports LLM or cloud SDKs. **Which provider is used
is set by environment variables, not code**, and credentials come from each cloud's native
identity: a Container Apps secret on Azure, an IAM execution role on AWS, and a service account
through Application Default Credentials on GCP. `RETURNS_MOCK_LLM=1` runs everything offline.

### ⑥ Audit trail

Every determination records its outcome, scores, provider, model, tokens and cost. That goes to
Azure Table Storage, DynamoDB, or (for the batch job) Cloud Logging.
