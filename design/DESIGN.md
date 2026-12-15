# DESIGN — Returns & Refunds Resolution Agent

**Status:** Day 1 design. Routing thresholds are locked (see CLAUDE.md); changing them requires a DECISIONS.md checkpoint.
**Scope:** The determination pipeline every orchestration (LangGraph, Strands, ADK, CrewAI, AutoGen) implements, and the MCP tool contract `core/` is built against.

---

## 1. State Machine

The agent processes one return request from intake to a terminal outcome. Every orchestration
framework wires the *same* states in the *same* order — the framework only differs in *how* the
graph is expressed, not *what* it computes. The computation itself lives in `core/`.

```mermaid
stateDiagram-v2
    [*] --> Intake

    Intake --> ValidateOrder : return request received

    ValidateOrder --> Deny : order not found / not owned by customer
    ValidateOrder --> CheckPolicy : order valid

    CheckPolicy --> Deny : hard policy block (e.g. final-sale, window closed)
    CheckPolicy --> FraudCheck : policy allows (or is discretionary)

    FraudCheck --> ScoreConfidence : fraud_score computed

    ScoreConfidence --> Route : confidence + fraud_score in hand

    Route --> HumanReview : fraud_score > 0.70  (override, any confidence)
    Route --> AutoApprove  : fraud_score <= 0.70 AND confidence >= 0.85
    Route --> HumanReview : fraud_score <= 0.70 AND 0.60 <= confidence < 0.85
    Route --> Deny         : fraud_score <= 0.70 AND confidence < 0.60

    AutoApprove --> IssueRefund
    HumanReview --> IssueRefund : human approves
    HumanReview --> Deny        : human rejects

    IssueRefund --> Notify
    Deny --> Notify

    Notify --> [*]
```

### State responsibilities

| State | Does | MCP tools used |
|---|---|---|
| **Intake** | Parse the return request into a `ReturnRequest`. | — |
| **ValidateOrder** | Confirm the order exists and belongs to the customer. | `get_order` |
| **CheckPolicy** | Retrieve the category policy; determine eligibility and return window. | `get_policy`, `check_return_window`, `evaluate_policy` |
| **FraudCheck** | Compute `fraud_score ∈ [0,1]` from customer return history + request signals. | `get_customer_history` |
| **ScoreConfidence** | Compute `confidence ∈ [0,1]` in the eligibility determination. | — (core logic over prior outputs) |
| **Route** | Apply the locked thresholds to produce a `Determination`. | — |
| **AutoApprove / HumanReview / Deny** | Terminal decision. HumanReview pauses for a person (LangGraph `interrupt_before`, etc.). | — |
| **IssueRefund** | Record the refund on approval. | `create_refund` |
| **Notify** | Emit the outcome + structured audit record. | — |

---

## 2. Routing Thresholds (LOCKED — Day 1)

Evaluated in this exact precedence. **Fraud is checked first and overrides confidence.**

```
if fraud_score > 0.70:
    -> HUMAN_REVIEW          # force human review regardless of confidence
elif confidence >= 0.85:
    -> AUTO_APPROVE
elif confidence >= 0.60:     # i.e. 0.60 <= confidence < 0.85
    -> HUMAN_REVIEW
else:                        # confidence < 0.60
    -> DENY
```

**Boundary resolution (was ambiguous in the plan):** the human-review band is the half-open
interval **[0.60, 0.85)**. `0.85` and above is auto-approve; `0.84999…` is human review. This
removes the 0.84-vs-0.85 wording inconsistency between the plan text and CLAUDE.md — the auto
cutoff is `>= 0.85`, so there is no gap or overlap.

---

## 3. MCP Tool Contract (6 tools, 2 servers)

These signatures are the contract `core/` is built against. Tool logic lives *only* in the MCP
servers; no orchestration duplicates it. Input/output shapes below become Pydantic models in
`core/` (finalized on Day 2).

### 3a. `order-store` server (3 tools) — order & customer data of record

| # | Tool | Input | Output |
|---|---|---|---|
| 1 | `get_order` | `order_id: str` | `Order` — `{order_id, customer_id, order_date, items: [OrderItem], total, currency, status}` where `OrderItem = {sku, category, name, qty, unit_price}` |
| 2 | `get_customer_history` | `customer_id: str` | `CustomerHistory` — `{customer_id, total_orders, total_returns, return_rate, prior_fraud_flags: int, account_age_days}` |
| 3 | `create_refund` | `order_id: str, amount: float, currency: str, reason: str` | `RefundResult` — `{refund_id, order_id, amount, currency, status, created_at}` |

### 3b. `policy-store` server (3 tools) — policy rules & eligibility

| # | Tool | Input | Output |
|---|---|---|---|
| 4 | `get_policy` | `category: str` | `Policy` — `{category, window_days, restocking_fee_pct, final_sale: bool, conditions: [str], version}` |
| 5 | `check_return_window` | `order_date: date, request_date: date, category: str` | `WindowResult` — `{within_window: bool, days_elapsed, window_days, days_remaining}` |
| 6 | `evaluate_policy` | `order: Order, return_request: ReturnRequest` | `PolicyEvaluation` — `{eligible: bool, reasons: [str], hard_block: bool, discretionary: bool, refund_amount, restocking_fee}` |

### Contract notes
- `evaluate_policy` returns `hard_block: true` for non-negotiable denials (final-sale, window
  closed) — this drives the `CheckPolicy -> Deny` edge without consulting confidence.
- `discretionary: true` marks cases the agent must *judge* (feeds `ScoreConfidence`).
- `get_customer_history.return_rate` and `prior_fraud_flags` are the primary inputs to
  `fraud_score`; keeping fraud inputs behind a tool (not inline) preserves the
  "always go through MCP" constraint.
- All 6 tools are read-only except `create_refund`, the single state-changing tool — a natural
  place to concentrate the write/security boundary on later days.
```
