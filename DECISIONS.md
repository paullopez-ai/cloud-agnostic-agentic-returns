# DECISIONS.md — Architecture and Design Record

**Project:** cloud-agnostic-agentic-returns
**Purpose:** A running record of the significant architecture and design decisions made while
building this project: what was built, why, what was rejected, and what breaks if the decision
is wrong. Entries are in the order they were made; "Day N" refers to the build sequence.

---

## Decision: State machine + fraud-first routing for return determinations

**Date:** 2026-07-27

### What Was Built
A single canonical state machine (Intake → ValidateOrder → CheckPolicy → FraudCheck → ScoreConfidence → Route → terminal outcome) that all five orchestration frameworks implement identically, plus the locked routing logic that turns a confidence score and a fraud score into one of three outcomes: auto-approve, human review, or deny.

### Why This Approach
Separating *what is computed* (the states, owned by `core/`) from *how the graph is expressed* (the framework) is what makes "one use case, five frameworks" a real comparison rather than five different agents. Fraud is evaluated **first** and overrides confidence, because a high-confidence-but-fraudulent approval is the most expensive failure mode — better to route a confident-looking fraud case to a human than auto-approve it.

### Alternatives Considered
- **Confidence-first, fraud as a tiebreaker:** rejected — a confident determination could auto-approve before fraud is ever consulted, defeating the control.
- **Merge fraud into a single blended score:** rejected — collapsing two independent signals into one number destroys the ability to explain *why* a case went to a human, which matters for audit and for the CTO conversation.

### Blast Radius
If the state ordering or the fraud-first precedence is wrong, every orchestration inherits the same flaw (they all implement this machine). The routing thresholds are the load-bearing assumption; they're locked in CLAUDE.md and the eval golden set is the check that they behave. Resolved a plan ambiguity: the human-review band is **[0.60, 0.85)** — `>= 0.85` auto-approves, so there's no 0.84/0.85 gap.

### Plain-Language Summary
"Every return runs through the same decision pipeline no matter which framework powers it. We check for fraud signals before anything else — a suspicious request goes to a human even if the system is otherwise confident — and only clearly-safe, high-confidence cases get auto-approved. Everything in the middle goes to a person. That's a deliberate bias toward human review when money and trust are at stake."

---

## Decision: 6-tool MCP contract as the interface core/ is built against

**Date:** 2026-07-27

### What Was Built
A frozen contract of 6 MCP tools split across two servers — `order-store` (`get_order`, `get_customer_history`, `create_refund`) and `policy-store` (`get_policy`, `check_return_window`, `evaluate_policy`) — with explicit input/output shapes that become the Pydantic models in `core/` on Day 2.

### Why This Approach
Defining the tool signatures *before* writing `core/` means `core/` is built against a fixed interface rather than the interface emerging accidentally from implementation. The 3+3 split maps cleanly to the two data domains (order/customer facts vs. policy rules), and every orchestration reaches this logic only through MCP — so there's exactly one implementation of each tool, shared by all five frameworks.

### Alternatives Considered
- **Fewer, coarser tools (e.g. one `evaluate_return` mega-tool):** rejected — it hides the fraud inputs and eligibility reasoning inside one opaque call, which kills explainability and makes the confidence/fraud split impossible to compute in `core/`.
- **Inlining order/policy lookups directly in each orchestration:** rejected — violates the "always go through MCP" constraint and would duplicate logic five times.

### Blast Radius
These signatures are load-bearing: `core/`'s Pydantic models, the MCP server implementations, and all five orchestrations depend on them. Changing a signature later is a breaking change across the repo. `create_refund` is the only state-changing tool — the entire write/security boundary concentrates there on later days.

### Plain-Language Summary
"All five agent frameworks share exactly six tools behind a standard protocol — three for order and customer data, three for policy rules. We wrote those tool contracts first, so the core business logic is built against a stable interface instead of being tangled up with any one framework or cloud. That's what lets us swap frameworks or clouds without rewriting the logic."

---

## Decision: Synthetic dataset design — schema, label mix, and determinism

**Date:** 2026-07-28

### What Was Built
`data/generate_synthetic.py`, a stdlib-only generator that builds a SQLite store (200 customers, 500 orders, 1,261 line items, 60 return requests, 10 policies) plus 10 Markdown policy documents. The table shapes mirror the `design/DESIGN.md` §3 MCP tool contract 1:1, so the two MCP servers map rows straight onto their Pydantic models on Day 4 with no reshaping.

### Why This Approach
The dataset is the single source of sample data for the whole project, so it was designed for *coverage and reproducibility*, not realism for its own sake. A fixed RNG seed (`42`) and an anchored `TODAY` (2026-07-27) make every run byte-identical — that is why the `.db` is gitignored and rebuilt on demand rather than versioned, and why return-window math stays stable regardless of when the script runs. The 60 return requests carry a deliberately planted ground-truth `label` (24 clean / 18 violation / 18 fraud) so downstream evals have guaranteed coverage of each routing path instead of relying on random luck.

### Alternatives Considered
- **Faker / factory-boy for data generation:** rejected — adds a dependency for no gain over stdlib `random`; keeping `data/` venv-free means anyone can run it with bare `python3`.
- **Committing the generated `.db` to git:** rejected — it is fully regenerable from the seed, so versioning it only bloats the repo and invites merge noise.
- **Fully random request labels:** rejected — gives no guarantee that each routing path (auto-approve, hard policy deny, fraud-override) is exercised.

### Blast Radius
Consumed by both MCP servers and, indirectly, all five orchestrations. Any schema change here ripples to the Day 4 MCP Pydantic models. Note the 60 planted labels are **not** the eval golden set — that is the separate `evals/golden_set.jsonl` (still to be built) and remains the locked correctness source of truth.

### Plain-Language Summary
"The sample data isn't just random noise — it's engineered so every decision path has labeled test cases: clean approvals, hard policy violations, and fraud patterns that pass policy but should still be escalated. And it's fully reproducible from a seed, so we regenerate the exact same dataset instead of checking a database into source control."

---

## Decision: `core/domain.py` — Pydantic v2 models as the project's shared vocabulary

**Date:** 2026-07-28

### What Was Built
The DESIGN §3 MCP contract transcribed 1:1 into Pydantic v2 models (`Order`, `OrderItem`, `CustomerHistory`, `RefundResult`, `Policy`, `WindowResult`, `PolicyEvaluation`, `ReturnRequest`), plus two result types: `AuditMeta` (per-call provenance/cost) and `Determination` (the normalized final answer every provider and orchestration returns). `Outcome` is a `str`-enum. Also settled the package-import convention: `core/pyproject.toml` maps import package `core` onto the project dir (`package-dir core = "."`), so files stay at `core/domain.py` but consumers write `from core.domain import Order`.

### Why This Approach
Models validate at the boundary — a malformed MCP row fails loudly here, not three layers away — and double as the JSON schema handed to the LLM for structured output. `confidence` and `fraud_score` are kept as two independent fields on `Determination` — never blended — preserving the auditable fraud override. `audit` defaults to `None` so a Determination is valid before an LLM call attaches provenance.

### Alternatives Considered
- **dataclasses / dicts:** rejected — no boundary validation, no free JSON schema for structured output.
- **Top-level flat modules (`import domain`):** rejected — generic names, no namespace; the `package-dir` map keeps both clean imports and the `core/` file layout.

### Blast Radius
Load-bearing: all five orchestrations, both MCP servers, and providers.py depend on these shapes. A field change here is a breaking change repo-wide. Shapes deliberately mirror the `data/generate_synthetic.py` tables so Day 4 maps rows on with no reshaping.

### Plain-Language Summary
"The whole system shares one typed vocabulary. Data is validated the moment it enters the core, and the final decision always carries two separate signals — how confident we are and how risky the customer looks — so we can always explain why a case went to a human."

---

## Decision: `core/routing.py` — the locked thresholds as one pure function

**Date:** 2026-07-28

### What Was Built
`route(confidence, fraud_score) -> Outcome`, the single implementation of the DESIGN §2 ladder (fraud override first, then the half-open `[0.60, 0.85)` band). Thresholds are named constants. Boundary unit tests pin the exact edges: `0.85` auto-approves, `0.8499` reviews, fraud `0.70` does **not** override (strict `>`), `0.7001` does.

### Why This Approach
One pure, side-effect-free function that every framework calls means all five route identically by construction — impossible for one orchestration to drift. Boundary tests turn the locked thresholds into executable guarantees, so a refactor can't silently move `0.85 -> 0.84`. Note a deliberate property: DENY is reachable only when `fraud_score <= 0.70 AND confidence < 0.60` — a high-fraud case is never auto-denied, it escalates to a human.

### Alternatives Considered
- **Reimplementing the ladder inside each orchestration:** rejected — five copies guarantee eventual drift and defeat the "one use case, five frameworks" comparison.

### Blast Radius
Changing any constant changes every framework's decisions and requires a threshold checkpoint. The boundary tests are the guardrail.

### Plain-Language Summary
"The rule that decides approve/review/deny is written once and reused everywhere, with tests nailing down every boundary — so the policy is provably identical no matter which framework runs it."

---

## Decision: `core/fraud_scoring.py` — weighted-sum fraud scorer with reason codes

**Date:** 2026-07-28

### What Was Built
A deterministic, pure-Python scorer (`assess_fraud` → `FraudAssessment{score, reasons, components}`, plus a thin `fraud_score() -> float` wrapper). Five behavioral signals — `prior_flags` (0.30), `return_rate` (0.25), `velocity` (0.20), `new_account` (0.15), `high_value` (0.10) — each normalized to a `[0,1]` sub-score via a linear ramp, combined as a weighted sum (weights sum to 1.0, asserted at import), clamped as a guardrail. A `SIGNAL_EPSILON` noise floor suppresses negligible sub-scores so the reason list stays meaningful. All thresholds are named, tunable constants. 13 unit tests cover each signal path, determinism, range, and the routing-critical property that a risky customer clears 0.70 while a lone moderate signal does not.

### Why This Approach
Fraud decisions get audited, disputed, and sometimes regulated, so this was designed for explainability and reproducibility over raw accuracy. **"Option A" (weighted sum) was chosen** because real fraud is usually several moderate signals co-occurring, not one giant flag — the weighted sum rewards corroboration, where a max-of-signals rule would miss it. Deviation from the original spec noted: the primary function returns a `FraudAssessment` (score **plus** reason codes and per-signal breakdown), not a bare float, because a lone number is unusable to a human reviewer; the float wrapper preserves the build spec contract.

**Fraud-prediction best practices this encodes:**
1. **Bias toward review, not silent denial** — asymmetric error costs; a suspicious case escalates to a human (via routing), never auto-denies.
2. **Explainability over raw accuracy** — pure deterministic arithmetic we can defend line-by-line, not an opaque model.
3. **Reason codes, not just a number** — every non-trivial signal emits a human-readable reason; the epsilon floor keeps them honest.
4. **Calibrate/tune thresholds on labeled data** — all knobs are named constants to be tuned against `evals/golden_set.jsonl`, not guessed.
5. **Combine weak signals; don't over-trust any single one** — the weighted sum requires corroboration to cross the override line.
6. **Determinism + auditability** — same inputs → same score, reproducible on seed-42 synthetic data.
7. **Guard against proxy discrimination** — all signals are behavioral (return patterns, account age, value); none is a proxy for a protected class, called out explicitly in the code.

### Alternatives Considered
- **Max-of-signals ("worst wins"):** rejected — ignores corroboration (best practice #5); a fraud case built from several mild signals could slip under 0.70.
- **Hard rules + weighted remainder:** partially deferred — a `prior_fraud_flags > 0` hard floor is defensible, but pure Option A was chosen; the 0.30 weight already makes a confirmed flag the dominant term. Revisit if evals show prior-flag cases under-scoring.
- **Bare `float` return (original spec):** rejected in favor of a richer assessment object for explainability; float wrapper retained.

### Blast Radius
Feeds directly into `route()` — miscalibrated weights shift what escalates to humans. Contained to `core/`; every orchestration consumes it identically. The weights/thresholds are tuning parameters, not locked thresholds, but changing them should be measured on the golden set (and a large change warrants its own note).

### Plain-Language Summary
"The fraud score adds up several behavioral signals — past fraud, how often they return, how fast, how new the account is, how much money's at stake — each weighted by how much it matters, and every point of the score comes with a plain-English reason. It's fully deterministic and explainable, so we can defend any individual decision, and the thresholds are tuned against labeled test cases rather than guessed."

### Anticipated change request: "too many cases go to human review — can we just deny them?"
After a pilot a client may find the human-review queue larger than they want to staff and propose auto-denying some of it. Human review is fed by two different populations that must be handled separately: (1) **ambiguous-but-clean** cases (`fraud_score <= 0.70`, `0.60 <= confidence < 0.85`) — genuine judgement calls; and (2) **fraud-flagged** cases (`fraud_score > 0.70`, any confidence) — escalated on purpose.
- **Safe lever:** raise the human-review *floor* (currently 0.60) to auto-deny more of population #1 — low-confidence, low-fraud cases where a wrong "no" is cheap (the customer can appeal/re-submit).
- **Dangerous lever (refused):** auto-denying population #2. A fraud *score* is a risk signal, not a verdict; auto-denying legitimate-but-risky-looking customers is a CX and potential-discrimination liability, and it inverts the core fraud-first control (fraud → human, not fraud → machine denial).
- **Recommended response:** treat "reduce human review" as threshold *tuning*, measured on `evals/golden_set.jsonl` before any change; raise the confidence floor while keeping the fraud override intact; invest in cheaper triage of fraud cases rather than blanket auto-denial. Any threshold change is itself a DECISIONS.md checkpoint.

---

## Decision: `core/providers.py` — one `generate()` interface, three cloud implementations

**Date:** 2026-07-28

### What Was Built
An `LLMProvider` Protocol (`generate(prompt, schema) -> LLMResult`) with a `BaseLLMProvider` template-method base and three concrete providers (`AnthropicProvider`, `AzureOpenAIProvider`, `VertexGeminiProvider`). A `ProviderConfig` selects provider/model/credentials at runtime; `get_provider(config)` is the factory. Cloud SDK imports are **lazy** (inside each `_raw_generate`), so `import core.providers` pulls in no SDKs and tests mock the one SDK-touching method. Cross-cutting concerns (validation, timing, cost, retry) live once in the base. Verified: all three providers normalize a canned reply into the same validated `PolicyReply` with provider-tagged `AuditMeta`; the SDK boundary is grep-clean (only lazy imports inside providers.py).

### Why This Approach
The provider abstraction made literal: callers never branch on provider, so switching clouds is a `ProviderConfig`/env change, not a code change. Lazy SDK imports keep the "cloud SDKs only in providers.py" boundary *and* make the layer testable with no keys/network. Template-method base means retry/cost/validation are written and tested once, identical across providers.

### Deviation from the original spec
`generate()` returns `LLMResult(data, audit)` not a bare `BaseModel`, because per-call token/cost/latency capture is a stated Day-2 goal (Day 6 cost table). Normalized output is `result.data`.

### Alternatives Considered
- **Eager top-level SDK imports:** rejected — breaks the boundary and forces all three SDKs installed to import the module.
- **Per-provider methods leaking SDK types to callers:** rejected — defeats the abstraction.
- **ABC instead of Protocol for the public type:** kept the ABC for shared code, but exposed a `Protocol` so callers depend on shape, not inheritance.

### Blast Radius
Every orchestration calls `generate()`; a signature change ripples repo-wide. Adding a provider = one table entry + one `_raw_generate`. Real credentials come from cloud secret managers on deployment days — none hard-coded here.

### Plain-Language Summary
"Every framework talks to one interface; which cloud model answers is a config setting. Swapping Anthropic for Azure OpenAI or Google Gemini touches no business logic."

---

## Decision: shared retry/backoff + per-call cost accounting in the provider base

**Date:** 2026-07-28

### What Was Built
Providers wrap transient SDK failures (rate limits, 5xx, timeouts) in a `TransientProviderError`; the base `generate()` retries those via tenacity (exponential backoff 1→8s, 3 attempts, reraise). Every call is timed and priced: `estimate_cost(model, in, out)` reads a single editable `PRICING_PER_1K` table (unknown model → 0.0, never crashes), and the result is stamped into `AuditMeta`. Tested: a flaky call retried twice then succeeds; cost math; unknown-model fallback.

### Why This Approach
Retry logic in *one* place means all providers get identical, tested resilience instead of three ad-hoc versions. Normalizing SDK errors into one retryable type keeps the policy provider-agnostic. Building cost capture in now (not retrofitting) is what makes Day 6's cost-per-determination comparison possible, and gives every decision an auditable price.

### Alternatives Considered
- **Per-provider retry:** rejected — duplication + drift.
- **Retrying every exception:** rejected — would retry non-transient bugs (bad auth, validation); only `TransientProviderError` is retried.
- **Cost computed at report time:** rejected — token counts must be captured at call time or they're lost.

### Blast Radius
Retry counts/backoff and the pricing table are tunable knobs; pricing is illustrative placeholder until real numbers are set on deployment days (under-reports at worst, never crashes).

### Plain-Language Summary
"Flaky calls retry automatically with backoff, and every decision records which model produced it and what it cost — so reliability and spend are both auditable from day one."

---

## Decision: LangGraph baseline is a thin wiring layer over core/

**Date:** 2026-07-30

### What Was Built
The first orchestration: a LangGraph `StateGraph` whose 11 nodes map 1:1 to the DESIGN §1 state machine. State is a `TypedDict` (`ReturnState`) that threads the shared `core/` domain types as values; every node returns a partial state delta and delegates all real work to `core/` (`assess_fraud`, `route`, `build_policy_prompt`, `audit_determination`). Routing edges call `core.routing.route` directly — no thresholds are re-encoded in the app.

### Why This Approach
The five-framework thesis only holds if the framework layer is *just wiring*. Thin nodes over one shared brain make the cross-framework comparison honest, keep the Day-4 MCP swap to a single file, and let the whole graph run offline via dependency injection (`build_graph(provider, data=...)`). A TypedDict state matches LangGraph's per-key channel model with zero overhead while the rich Pydantic validation stays in `core/`.

### Alternatives Considered
Pydantic graph state (heavier and fights LangGraph's reducer/channel model). Fat nodes that embed policy/fraud logic (faster to write, but contaminate the framework comparison and duplicate `core/`). Both rejected to protect the "same logic, different graph expression" story.

### Blast Radius
If `ReturnState`'s keys or the node contract are wrong, the four later frameworks inherit the mistake because they copy this pattern. The design rests on `core/`'s interfaces being stable (locked Day 2). A leaked threshold or fraud calc in a node would silently break the comparison — guarded by a grep acceptance check.

### Plain-Language Summary
"The agent's logic lives in one shared, tested package. Each orchestration framework is just wiring that calls into it — so standing the same agent up on a new framework is a rewrite of the plumbing, not the brains."

---

## Decision: Temporary data_access.py bridge stands in for both MCP servers

**Date:** 2026-07-30

### What Was Built
A loudly-labeled, throwaway `data_access.py` implementing all six DESIGN §3 tool shapes — `get_order`, `get_customer_history`, `create_refund` (order-store) and `get_policy`, `check_return_window`, `evaluate_policy` (policy-store) — over the synthetic SQLite DB. Day 4 deletes this file and rewires the same node call sites to real MCP clients.

### Why This Approach
The MCP servers do not exist until Day 4, but the graph needs order/policy/customer data now. Concentrating *all* tool logic in one file — including the deterministic window/final-sale evaluation — keeps it out of the graph nodes, so CLAUDE.md's "always go through MCP; never duplicate tool logic in an orchestration" is honored the moment MCP exists. Node call sites are shaped like the eventual MCP calls, making Day 4 a swap rather than a rewrite. Unknown order or missing policy fails safe to Deny.

### Alternatives Considered
Inline the window/final-sale math in the `check_policy` node (violates the thin-node principle, duplicates what the policy-store server will own). Add `evaluate_policy`/`check_return_window` to `core/` (pre-empts the policy-store server's job and would need its own `core/` checkpoint). The bridge was chosen.

### Blast Radius
If the bridge's tool shapes drift from the real MCP contract, Day 4 becomes a rewrite instead of a one-file swap. Mitigated by mirroring DESIGN §3 exactly. The bridge reads a fixed synthetic DB, so it is not a production data path.

### Plain-Language Summary
"Before the tool servers existed, we put every data lookup behind one clearly-marked temporary adapter shaped exactly like the real tool contract — so turning it into real MCP servers was a swap, not a rewrite, and no business logic ever leaked into the agent."

---

## Decision: Human-in-the-loop gate via LangGraph interrupt_before

**Date:** 2026-07-30

### What Was Built
The `human_review` node is paused before execution via LangGraph's `interrupt_before`, backed by an in-memory `MemorySaver` checkpointer. On resume, the graph reads a `human_approved` flag injected into state: approve routes to `IssueRefund`, reject routes to `Deny`, and the human's note is appended to the determination's reasons for the audit trail.

### Why This Approach
Money-moving decisions in the ambiguous confidence band — or anything the fraud override flags — should involve a person. `interrupt_before` is LangGraph's native, auditable way to express that pause-and-resume gate, rather than simulating it with ad-hoc control flow. An in-memory checkpointer is sufficient to demonstrate the gate; durable persistence is deliberately deferred to deployment day.

### Alternatives Considered
A boolean flag plus a branch with no real pause (cannot suspend and resume across a process/API boundary, which is the whole point of a review queue). A durable checkpointer now (scope creep into Day 5's deployment concerns).

### Blast Radius
In-memory review state is lost if the process dies mid-review — acceptable for a Day-3 local baseline, but must be replaced with a durable checkpointer before production. Correct resume rests on callers supplying a stable `thread_id` per request.

### Plain-Language Summary
"High-value or suspicious refunds don't get auto-decided — the agent pauses itself and waits for a human, then resumes exactly where it left off and records the reviewer's call. That review gate is a first-class part of the workflow, not an afterthought."

---

## Decision: CI regenerates the synthetic DB instead of committing it

**Date:** 2026-07-30

### What Was Built
A `Generate synthetic data` step in the LangGraph CI workflow runs `data/generate_synthetic.py` before the test job, so the gitignored `returns.db` exists in a fresh checkout — which the end-to-end test (all 60 requests) depends on.

### Why This Approach
The generator is stdlib-only, seeded (`RANDOM_SEED=42`), and anchored to a fixed date, so it reproduces the identical 60-request dataset every run. Regenerating is therefore deterministic and keeps a binary artifact out of version control — exactly what the generator's own header recommends. This closes a CI gap that would otherwise fail the LangGraph suite on a clean runner.

### Alternatives Considered
Commit the `.db` binary (version-control churn on a generated artifact; diverges from the "anyone can rebuild it" design). Skip the end-to-end test when the DB is absent (weakens CI and leaves the day's central acceptance criterion — processing all 60 requests — unverified in CI).

### Blast Radius
If the generator ever becomes non-deterministic (unseeded randomness, wall-clock dates), CI and local runs could diverge and the eval golden set could drift. The fixed seed and fixed `TODAY` date guard against this; a change there must be treated as a data checkpoint.

### Plain-Language Summary
"Test data is rebuilt from a seeded generator in CI rather than checked in — every run gets the same synthetic dataset, and we never version-control a binary that a script can reproduce on demand."

---

## Decision: Two FastMCP servers implement the DESIGN §3 six-tool contract

**Date:** 2026-07-30

### What Was Built
`order-store` (get_order, get_customer_history, create_refund) and `policy-store` (get_policy, check_return_window, evaluate_policy) as FastMCP servers, each in its own `uv` venv and independently launchable over stdio (`python -m order_store.main` / `policy_store.main`). The tool bodies are the Day-3 bridge logic moved unchanged; tools return `core.domain` Pydantic types. Each server has direct-call and over-the-protocol tests (13 total, all green).

### Why This Approach
CLAUDE.md requires "always go through MCP; never duplicate tool logic in an orchestration." FastMCP was chosen over hand-rolling the MCP protocol because its `@mcp.tool` decorator auto-generates the tool schema from type hints, keeping each server almost pure business logic — an idiomatic teaching artifact. Signatures track DESIGN §3 verbatim so `core/` and all five orchestrations bind to one stable contract.

### Alternatives Considered
Hand-rolled MCP server (more boilerplate, easy to drift from spec). One combined server (loses the natural read/write split — order data + the single refund write vs. policy rules). Keeping logic in the bridge (violates the "go through MCP" rule the moment MCP exists).

### Blast Radius
The six signatures are now a hard contract: changing one ripples to `core/`, the LangGraph client, and every future framework. Mitigated by tests asserting the DESIGN §3 shapes. FastMCP is a new third-party dependency in two venvs; pinned `>=2.3`, installed 3.4.5.

### Plain-Language Summary
"The tool layer is two MCP servers — one owns order/customer data and the single refund write, the other owns policy rules and eligibility. Every agent reaches enterprise data only through that contract, so the logic lives in exactly one place and all five frameworks share it."

---

## Decision: `create_refund` is the single write / security boundary

**Date:** 2026-07-30

### What Was Built
Of the six tools, five are read-only; `create_refund` (in order-store) is the only state-changing tool. It mints a `RefundResult` receipt with a fresh id and, deliberately, does NOT write back to the seeded synthetic DB. A test asserts the orders row count is unchanged across a call.

### Why This Approach
Concentrating the only mutation behind one tool on one server gives the deployment days a single, obvious place to add authentication, authorization, idempotency, and a persistent audited write — rather than sprinkling write access across tools. Not mutating the seeded fixture keeps the end-to-end 60-request run deterministic (the eval set depends on stable data).

### Alternatives Considered
Let each server write (diffuse, harder to secure/audit). Persist refunds to the DB now (would make re-runs non-deterministic and drift the golden set — a data checkpoint we don't want yet). Mock refunds inside a node (violates "go through MCP").

### Blast Radius
Until the deploy days, `create_refund` performs no durable write — correct for a synthetic demo, but must be hardened (auth + real persistence + idempotency) before any non-synthetic use. Flagged for the Azure/AWS/GCP days.

### Plain-Language Summary
"Every money-moving action goes through one tool on one server. That's where we put the security and audit boundary — one place to authenticate, authorize, and log, instead of trusting each agent."

---

## Decision: Subprocess-stdio transport with one persistent session per server

**Date:** 2026-07-30

### What Was Built
`langgraph_app/mcp_client.py`: the app spawns each server as a child process (`sys.executable -m <pkg>.main`) and talks JSON-RPC over stdio. The synchronous LangGraph nodes reach the async MCP client through ONE long-lived event loop that opens each session once and reuses it for every call; `shutdown()` closes the sessions (killing the subprocesses) at end of run.

### Why This Approach
Subprocess-stdio was chosen (over in-memory or HTTP) so the app genuinely runs "two MCP servers" — the most honest demonstration and closest to how a real MCP client launches local servers — while keeping the transport a one-line swap to HTTP on deploy days. Spawning with `sys.executable` means the child uses this venv (where the server packages are installed editable), so the spawn is cwd-independent and CI needs one venv per job. The persistent single session was a deliberate fix: an early `asyncio.run`-per-call design re-ran the MCP initialize handshake ~300 times and made the 60-request run take ~5 minutes; opening the session once cut it to ~8 seconds (and the test suite from 321s to 7s).

### Alternatives Considered
In-memory `Client(mcp)` (simplest/fastest but no real separate process — weaker "two running servers" claim). HTTP/localhost (most deploy-like but the local batch must start/stop two web servers and manage ports). `asyncio.run` per call (correct but hundreds of handshakes — too slow). Background-thread event loop (works but adds threading complexity we didn't need since the node caller has no running loop).

### Blast Radius
The sync-over-async bridge assumes the caller has no running event loop (true for LangGraph's sync `.invoke`); an async caller would need a different entry. `structured_content` is unwrapped from a `{"result": ...}` envelope for Optional-returning tools but used directly for object-returning tools — a FastMCP-version-specific shape captured in code comments and tests. The loop is intentionally not closed in `shutdown()` to avoid a noisy transport `__del__` on a closed loop.

### Plain-Language Summary
"The agent launches the two tool servers as separate processes and talks to them over the standard MCP stdio channel, holding the connections open for the batch. Moving to networked servers on a cloud is a one-line transport change."

---

## Decision: Delete the Day-3 bridge; prove parity, not just plumbing

**Date:** 2026-07-30

### What Was Built
`data_access.py` deleted; `graph.py` default `data=` repointed from the bridge to `mcp_client` (a one-line change). `nodes.py` had ZERO logic changes — only stale comments naming "the bridge" were refreshed to name the MCP client (the Commenting Standard requires truthful comments). The full LangGraph suite (19 tests) passes, and `python -m langgraph_app.main` produces the SAME outcome tally as Day 3 — auto_approve 4 / human_review 12 / deny 44 — now entirely over MCP.

### Why This Approach
The Day-3 call sites were shaped like MCP tools precisely so this swap would be one seam. Requiring behavioral parity (identical tally) turns "we changed the plumbing" into a checkable claim: if the counts had moved, the migration would have silently changed a decision — a bug, not a feature.

### Alternatives Considered
Keep the bridge as a fallback (dead code that drifts and re-opens the "duplicate tool logic" hole). Rewrite nodes to call MCP directly (throws away the injection seam and couples every node to the transport). Assert only "it runs" without the tally (would miss a silent behavior change).

### Blast Radius
The LangGraph app now depends on the two server packages being installed in its venv (updated `pyproject.toml` + `ci-langgraph.yml`); a fresh checkout without them fails the subprocess spawn. The 60-request end-to-end test is now a real MCP run (slower than a pure-unit test, but ~7s with the persistent session).

### Plain-Language Summary
"Swapping the temporary local data layer for real MCP servers was a one-line change with no edits to the decision logic — and we proved it by re-running all 60 cases and matching the exact outcomes. The migration changed how tools are reached, not a single decision."

---

## Decision: HTTP entrypoint (FastAPI) + single-container MCP topology for Azure

**Date:** 2026-08-03

### What Was Built
A FastAPI `server.py` (`GET /health`, `POST /returns`) as the Container Apps ingress listener, reusing `build_graph(provider)` + `run_one`. The agent deploys as ONE container that carries both MCP server packages and spawns them as stdio subprocesses in-process — matching local behavior — rather than as three networked apps.

### Why This Approach
`mcp_client` already spoke stdio, so a single container is the simplest CORRECT deploy: no network transport, no extra apps, identical decisions to local runs. FastAPI validates the request body straight into the `ReturnRequest` model and serializes `Determination` back out, keeping the file near-pure wiring (teaching artifact).

### Alternatives Considered
Three Container Apps over HTTP MCP transport (the "real production" variant — noted as the graduation path, but needs mcp_client transport changes and adds moving parts on the highest-risk day). Stdlib `http.server` (zero deps but manual parse/validate boilerplate).

### Blast Radius
`mcp_client` drives one shared asyncio loop that is not concurrent-safe; FastAPI runs sync endpoints in a threadpool, so a process-wide lock serializes `/returns` handling. Fine for a Day-5 smoke test; the 3-app split removes this constraint when throughput matters.

### Plain-Language Summary
"We put the agent online with the smallest reliable footprint: one container that runs the agent and its tool servers together exactly the way they run on a laptop, behind a tiny HTTP endpoint. That kept the first cloud deployment low-risk, and we documented the multi-service split as the next step when scale calls for it."

---

## Decision: Azure OpenAI via config + GPT-5-family provider fix

**Date:** 2026-08-03

### What Was Built
`_select_provider()` gained an Azure branch that builds the existing `AzureOpenAIProvider` from env vars (no new provider class). The one allowed `core/` edit: the provider now sends `max_completion_tokens` for GPT-5/o-series deployments (via `_uses_completion_tokens`) and pins api-version `2024-10-21`.

### Why This Approach
The switch off Anthropic is pure configuration (which env vars are set) — the point of the provider abstraction. The live pre-flight proved GPT-5-chat rejects `max_tokens` (HTTP 400) and requires `max_completion_tokens`, so the abstraction needed one real, provider-specific fix in the sanctioned place.

### Alternatives Considered
Try-`max_tokens`-then-retry-on-400 (wastes a paid call and adds latency). A new provider subclass for GPT-5 (violates the "one provider class per cloud" rule). Both rejected.

### Blast Radius
`_uses_completion_tokens` is a substring match on the deployment name; a future model family we don't pattern-match would fall back to `max_tokens`. The match table is one line to extend, and the failure is a clear 400, not silent corruption.

### Plain-Language Summary
"Moving the agent from one AI provider to another was a configuration change, not a rewrite — the same abstraction layer picked the Azure model from environment settings. The only code we touched was a single, well-documented compatibility fix for a newer model family, made in the one file that's allowed to know provider specifics."

---

## Decision: Reuse existing Azure OpenAI deployment (Option A)

**Date:** 2026-08-03

### What Was Built
`main.bicep` references an existing Azure OpenAI deployment (in a separate resource group) via input parameters — it never creates or manages an OpenAI account. The key is fetched at deploy time and stored as a Container Apps secret.

### Why This Approach
It eliminates the day's biggest historical risk: Azure OpenAI quota/access approval (24–48h lag). Because the account lives in a DIFFERENT resource group, a `returns-rg` teardown cannot delete the shared resource — teardown-safe by construction.

### Alternatives Considered
Option B — Bicep creates its own OpenAI account + `gpt-4.1` deployment: self-contained and single-teardown (cleaner to explain) but requires the quota/access request. Documented in the README as the alternative.

### Blast Radius
The deployment depends on a resource in an RG this project doesn't own; if that shared account is deleted or rotated externally, the agent loses its LLM. Mitigated by passing endpoint/key as deploy-time params (easy to repoint) and by Option B being fully documented.

### Plain-Language Summary
"We reused an AI model deployment the organization already ran, in a separate resource group, so our project's teardown can never touch it and we avoided a multi-day access-approval delay. The self-contained alternative is documented for environments that want everything provisioned in one place."

---

## Decision: Persistent audit via injected adapter to Azure Table Storage

**Date:** 2026-08-03

### What Was Built
A persistence seam in `core/audit.py` (`set_audit_sink(callable)`) plus an app-side `AzureTableAuditSink` that upserts each determination into an Azure Table (`PartitionKey=customer_id`, `RowKey=request_id`). Deployed runs persist; local runs stay log-only.

### Why This Approach
It gives the Day-4 `create_refund` write boundary a durable, queryable audit trail WITHOUT importing a cloud SDK into `core/` — the adapter lives in the app and is injected, honoring the architecture rule. Table Storage is the cheapest fit for append-only audit rows.

### Alternatives Considered
Cosmos DB (richer querying/global distribution but pricier and heavier — overkill for synthetic audit volume). Inline azure SDK import in `core/audit.py` (violates the zero-cloud-SDK-in-core constraint). Both rejected.

### Blast Radius
Sink failures are caught and logged, never raised — audit persistence is best-effort so a storage hiccup can't sink a determination. Trade-off: a silent storage outage could drop audit rows; the structlog event still emits, so nothing is lost from logs.

### Plain-Language Summary
"Every money-touching decision now writes a durable, queryable audit record in cloud storage — but the core decision logic never learned anything cloud-specific; the storage connection is injected at the edge. That keeps the logic portable across clouds while still giving auditors a defensible trail."

---

## Decision: Strands agent as an idiomatic LLM loop, gate compensated by a mandatory route() tool + audit invariant

**Date:** 2026-08-03

### What Was Built
`orchestrations/strands_app/` — a second orchestration for the same returns-decision problem, built on AWS's Strands Agents SDK. Unlike LangGraph's deterministic graph, the model itself decides which tools to call and in what order, driven by a system prompt (`agent.py`) that requires it to end every run by calling a `route()` tool.

### Why This Approach
The whole point of building a second framework is to exercise a genuinely different paradigm, not re-skin the first one. That surfaces a real tradeoff: LangGraph's edges *structurally guarantee* the routing gate can't be skipped or spoofed; a Strands agent has no edges, so it can't. I compensated three ways: (1) `route()` is a `@tool` that wraps `core.routing.route` verbatim and is the ONLY way to obtain an outcome — the system prompt forbids the model from deciding outcomes itself, on every path including the two short-circuits; (2) a post-hoc audit-validation invariant, run in `main.py` after every determination, recomputes `core.routing.route(confidence, fraud_score)` from the tools' own recorded truth and asserts it equals the emitted outcome — this catches a model that calls `route()` but mis-transcribes the numbers it passes in, which mechanism (1) alone can't catch; (3) a **pre-confidence gate** in `_determination_from_state` asserting that an invalid order or a hard policy block always terminates in DENY. Mechanism (3) exists because LangGraph enforces *two* structural gates, not one — `order_valid_edge` and `policy_edge` jump straight to `deny`, so no signal value can ever approve a hard-blocked return. The audit invariant provably cannot catch a violation of that second gate (a disobedient agent that scores a hard-blocked request anyway and routes on high confidence satisfies `outcome == route(inputs)` perfectly), so it needed its own explicit check.

### Alternatives Considered
- **Re-skin LangGraph's graph as a Strands agent with a scripted, hard-coded tool sequence.** Rejected — it would hide the exact tradeoff Day 6 exists to demonstrate, and defeats the "second paradigm" learning goal.
- **Trust the model to decide the outcome itself, with only a system-prompt instruction.** Rejected — no verification is worse than a graph's structural guarantee AND worse than the two-mechanism compensation; a reviewer would immediately ask "how do you know it didn't just say auto_approve"?
- **A fake/stub `strands.Model` that scripts a full fake conversation, so even the offline run exercises the real Strands `Agent` event loop.** Deferred — real integration risk/complexity for a single build day; the build spec's fallback clause explicitly allows "ship a truthful partial." Instead, `RETURNS_MOCK_LLM=1` runs the identical `@tool` functions directly, in the same order the prompt asks a real model to follow (`agent._run_scripted`), which is honestly documented as NOT testing the model's own tool-selection judgment.

### Blast Radius
If `route()` were ever removed from the tool list, or the system prompt stopped requiring it, `_determination_from_state` fails loudly (`RuntimeError`) rather than silently defaulting to a safe-looking outcome — a request that never reached `route()` is a bug to surface, not paper over. If the audit invariant ever failed for a real run, that would mean the model successfully talked its way past the mandatory-tool compensation (e.g. transcribed a different fraud_score than fraud_check computed) — a genuine trust-boundary failure worth halting on, not something `main.py` currently auto-corrects.

### Plain-Language Summary
"I built the same returns agent a second time in a framework where the AI decides its own steps instead of following a fixed flowchart. That's more flexible, but it means the safety net I get for free with a flowchart — 'this decision can only be reached one way' — disappears. So I rebuilt that guarantee by hand: the AI is required to call a locked, deterministic decision function to get its answer, and afterward I independently re-check that the answer it gave matches what that same function would have produced from the facts it gathered. That's a real, auditable safety net, not just a polite request to the AI to behave."

---

## Decision: Confidence signal stays behind core.providers, not Strands' native model layer

**Date:** 2026-08-03

### What Was Built
`tools.py`'s `score_confidence` tool calls `core.policy_engine.build_policy_prompt` + `core.providers`' `LLMProvider.generate(...)` — the exact same call every other orchestration makes — rather than letting the Strands agent's own bound model (the one driving its tool-calling loop) produce the confidence number as a side effect of reasoning.

### Why This Approach
`core/providers.py` is the ONE place cloud/LLM SDKs are allowed (CLAUDE.md), and "switching providers is a config change, not a code change" is the project's central abstraction claim. If Strands' own model layer produced the confidence signal directly, that guarantee would quietly break for this one framework — the confidence-generating call would live outside `core/`'s provider abstraction, and swapping providers would mean touching Strands-specific code. Keeping `score_confidence` behind `core.providers` means the SAME structured prompt/schema and SAME swap-by-env-var behavior holds across all five orchestrations, LangGraph and Strands included.

### Alternatives Considered
- **Let the agent's own model (the one running the tool-calling loop) produce the confidence as part of its reasoning.** Rejected — this was flagged as the open question in the Day 6 build spec specifically because it's "where 'one provider abstraction' meets 'the framework's native model'"; taking it would mean two different confidence-generation paths across the five orchestrations, undermining the cross-framework comparison's honesty.

### Blast Radius
Because `score_confidence` calls `core.providers` exactly like `langgraph_app`'s `score_confidence` node does, the Day-5 Azure OpenAI wiring or a future Bedrock provider slot into Strands with zero code change to this file — only `main.py`'s provider-selection env-var branch changes. If this decision were reversed later, every orchestration's confidence-generation path would need re-auditing for consistency.

### Plain-Language Summary
"Every framework in this project gets its AI judgment through the same narrow door — one function that any cloud provider can sit behind. When I built the second framework, I could have let its own built-in AI connection produce that number instead, which would have been slightly less code. I didn't, because it would have quietly created a second, inconsistent path to the same kind of decision — and 'one provider abstraction, five frameworks' is the whole architectural promise I'm making to a client."

---

## Decision: Mirror LangGraph's stdio MCP client rather than Strands' native MCPClient

**Date:** 2026-08-03

### What Was Built
`strands_app/mcp_client.py` is a near-verbatim copy of `langgraph_app/mcp_client.py`'s subprocess-stdio transport and persistent-session pattern, rather than using `strands.tools.mcp.MCPClient` + `list_tools_sync()` to auto-register the order-store/policy-store tools directly onto the Strands `Agent`.

### Why This Approach
Strands' native MCP integration is designed to hand an MCP server's raw tools straight to the model — e.g. the model could call `create_refund` directly, with no deterministic checkpoint in between. That's the opposite of Day 6's thesis (buy back the routing guarantee, not remove guardrails elsewhere). Mirroring the langgraph client keeps every MCP call behind a thin, deterministic `@tool` wrapper in `tools.py` — the model never talks to MCP directly, and `issue_refund` still only fires with the policy-computed amount, never a model-suggested one. It also de-risked the SDK-integration timebox (the build spec's "past ~hour 3" fallback clause): this transport code was already proven working.

### Alternatives Considered
- **Strands' native `MCPClient`.** Rejected for the security-boundary reason above; would also have coupled the tool-registration mechanism to Strands specifically, making a future graduation to real MCP-over-HTTP (mentioned as a "later" possibility in `deploy/azure/README.md`) a Strands-only concern rather than shared client behavior.

### Blast Radius
This duplicates ~150 lines of transport code between `langgraph_app/mcp_client.py` and `strands_app/mcp_client.py`. That's an accepted cost, not an oversight: CLAUDE.md requires each orchestration to install into its OWN venv with no cross-app package dependency, so sharing this code would require extracting a new shared package — reasonable future work if a third/fourth orchestration wants the same transport, but out of scope for a single build day.

### Plain-Language Summary
"The two 'data tools' this agent uses — look up an order, check a policy — are shared infrastructure both frameworks reach through the identical protocol. The newer framework offers a shortcut that would let its AI call those tools with no checkpoint in between; I didn't take it, because the one write operation in this whole system — issuing a refund — needs to stay behind a deterministic guardrail regardless of which framework is driving."

---

## Decision: Bedrock deferred to Day 7; Day 6 runs Anthropic-direct / offline stub only

**Date:** 2026-08-03

### What Was Built
`strands_app/main.py`'s provider/model selection supports exactly two paths: `RETURNS_MOCK_LLM=1` (offline, zero-spend, scripted tool sequence) and `ANTHROPIC_API_KEY` set (a real `strands.Agent` bound to Anthropic-direct via `AnthropicModel`). No Bedrock code was added anywhere.

### Why This Approach
`core/providers.py` has no Bedrock provider yet, and Bedrock needs AWS credentials that are a Day-7 (AWS deployment day) concern, not a Day-6 (framework-comparison day) concern. Requiring AWS credentials tonight would have blocked the whole session on an unrelated setup step. This was the exact plan committed in the build spec before the build started.

### Alternatives Considered
- **Add a minimal Bedrock provider to `core/providers.py` tonight to unblock a "real" AWS-flavored run.** Rejected — `core/` changes are explicitly out of scope for this session (per the Day 6 scope) and a Bedrock provider deserves its own review, not a rushed addition to hit a Strands SDK integration deadline.

### Blast Radius
Day 7's AWS deployment day now owns adding the Bedrock provider AND wiring Strands to it — both dependencies are named explicitly here so that day's session doesn't discover them by surprise.

### Plain-Language Summary
"Tonight's goal was proving the second AI framework works correctly against the shared decision logic — not proving it can talk to a specific cloud's AI hosting service. Those are two different pieces of work, and conflating them would have put an unrelated cloud-credentials blocker in the way of tonight's actual goal."

---

## Decision: Split permanent from transient provider errors; make `temperature` an opt-out capability

**Date:** 2026-08-04

### What Was Built
`core/providers.py` now distinguishes retryable failures (429/5xx) from permanent ones
(400/auth/404) and retries only the former. `temperature` became an opt-out capability that
each provider omits when its model family does not accept it. `langgraph_app/main.py` gained
the `--limit N` flag Strands already had, and `strands_app/main.py` now isolates per-request
failures so one bad request no longer aborts a batch.

### Why This Approach
The first real Anthropic-backed Strands run failed on `` `temperature` is deprecated for this
model ``. Because every exception was wrapped as `TransientProviderError`, a permanent 400 was
retried 3x by tenacity and then 3x more by the agent itself — roughly 9 billable calls for an
error that could never succeed. A direct probe then confirmed the same failure on Azure
(the GPT-5-chat deployment: "only the default (1) value is supported"), and Google documents that
Gemini 3 accepts a low temperature but degrades — looping and worse reasoning. Three providers,
three behaviors, one root cause: retry policy is only correct if error *classification* is
correct. That belongs in core, not in three copies.

### Alternatives Considered
(a) Drop `temperature` globally — loses control on older models that still honor it.
(b) Send `temperature=1.0` to Azure so it passes — papers over the finding and hides that
sampling is no longer controlled. (c) Catch the specific error strings — brittle across three
SDKs. (d) Let the agent's own retry loop absorb failures — the most expensive option, and it
puts an LLM in charge of infrastructure failure policy.

### Blast Radius
Shared by all five orchestrations. Nothing is deployed yet, so no live traffic is at risk —
this is the cheapest possible moment to change it. Misclassifying a genuinely transient error
as permanent would remove a retry, so unknown exceptions stay transient by default and only
known-permanent SDK types are reclassified. The larger consequence is honesty rather than
breakage: we are giving up the *appearance* of deterministic scoring. All three models now
sample at their default, so confidence values vary run to run and a request sitting near the
0.85 or 0.60 threshold can flip outcomes between runs. Any future eval harness — including
`evals/golden_set.jsonl` — must measure variance instead of assuming reproducibility.
Separately noted: `VertexGeminiProvider` still imports `vertexai.generative_models`, which is
past Google's announced removal date of 2026-06-24 (verified still importable on
google-cloud-aiplatform 1.163.0 today). Migration to `google-genai` is deferred to Day 9 so it
can be written against a real GCP project rather than blind.

### Plain-Language Summary
"Our agent hit a provider error on its first live run and did exactly the right thing — it
refused to invent a number it could not obtain, and stopped rather than approving a refund on
fabricated data. The real problem was underneath: we treated every failure as worth retrying,
including ones that can never succeed, which multiplied one bad parameter into nine wasted API
calls. We fixed it at the shared layer, so the system now retries what is worth retrying and
fails fast on what is not. We also found that the newest models no longer let you turn down
randomness, so we stopped pretending our scoring is perfectly repeatable and will measure that
variation directly instead."

---

## Decision: Explicit checkpoint deserialization allowlist for LangGraph

**Date:** 2026-08-04

### What Was Built
`langgraph_app/graph.py` now builds its `MemorySaver` with a `JsonPlusSerializer` restricted to
an explicit allowlist of the nine `core.domain` types that cross the checkpoint. The allowlist
is expressed as the CLASSES themselves, not string tuples, so renaming or moving a model breaks
the import immediately instead of leaving a stale entry that silently stops matching.

### Why This Approach
The first live Azure run emitted nine warnings that unregistered types "will be blocked in a
future version." Investigating what "blocked" actually does revealed the real risk: it is NOT a
crash. A blocked `Outcome.AUTO_APPROVE` deserializes as the string `'auto_approve'` — so a
future LangGraph upgrade would quietly turn `Determination.outcome` from an Enum into a str,
breaking `.value` and `Outcome.DENY` comparisons far from the cause, in the single field that
decides whether money moves. Separately, LangGraph's own documentation warns that the permissive
default can enable code execution if an attacker can write to the checkpoint store; an explicit
allowlist closes that.

### Alternatives Considered
(a) Suppress the warnings — hides a real future break. (b) Set `LANGGRAPH_STRICT_MSGPACK=true`
alone — blocks our own types and causes exactly the silent degradation described. (c) Defer to
deployment day — the cost is identical now and far higher once Azure state is durable rather
than in-memory.

### Blast Radius
Scoped to `langgraph_app`; `core/` and the other orchestrations are untouched. If a tenth domain
type enters graph state without being allowlisted, it degrades silently — mitigated by a test
asserting the exact expected set. A durable checkpointer on deployment day must pass
`serde=build_checkpoint_serializer()` or it loses the guarantee; noted in the `build_graph`
docstring.

### Plain-Language Summary
"Our workflow engine saves its state between steps, and it warned that a future version would
stop restoring our data types. We checked what that actually does, and it does not fail loudly —
it quietly turns a structured decision value into plain text, which would corrupt the field that
determines whether a refund is issued. We pinned an explicit list of exactly which types are
allowed, which fixes the future break and closes a documented security hole in the same change."

---

## Decision: Run Day 8 (ADK) before Day 7 (AWS); migrate `VertexGeminiProvider` to `google-genai` as a gated prerequisite

**Date:** 2026-08-04

### What Was Built
No code — a resequencing of the remaining plan, a corrected deprecation deadline, and a Day 8 build spec
in which the SDK migration is Phase 1 behind a hard gate.

### Why This Approach
`google-adk` 2.6.2 depends directly on `google-genai` and not on `google-cloud-aiplatform`, so
migrating `core/` first puts the shared provider layer and the new orchestration on a single
Google SDK rather than two generations in one environment. Separately,
`vertexai.generative_models` is six weeks past its announced removal date and still imports only
by grace. Day 9 depends on Day 8 while Day 7 depends on neither, so ADK-first costs nothing in
dependency terms.

### Alternatives Considered
Build ADK on the deprecated SDK and migrate afterward — rejected because every ADK result would
need re-verification twice, and a mid-build SDK swap is exactly the churn deferring the migration
was meant to avoid. Reuse `prior-auth-ambient-agent` — rejected so a healthcare POC and a retail
returns agent don't share an IAM and billing blast radius, given Day 9 provisions real
infrastructure. Keep the original 7→8→9 order — viable, and nearly neutral once the lead-time
argument was withdrawn; ADK-first was retained on the dependency and technical-debt reasons alone.

### Blast Radius
The migration touches shared `core/providers.py`, which all five orchestrations depend on — a
regression breaks LangGraph and Strands, not just ADK. Mitigation: the existing test suite must
stay green with zero test edits, and Phase 2 is gated on that. The sharpest specific risk is
`_classify()`, which duck-types on `.code`/`.status_code`; if `google-genai` differs, permanent
errors silently resume being retried and the DECISIONS #25 cost bug returns with no visible
symptom.

### Plain-Language Summary
Before building the Google agent, we replaced a Google library that had passed its retirement
date. The new toolkit already depends on the replacement, so this consolidated us onto one
supported library instead of carrying two — and it meant we never built new work on something
scheduled to disappear. We sequenced the Google work ahead of the AWS work because the Google
deployment depends on it and the AWS deployment doesn't.

---

## Decision: Migrated `VertexGeminiProvider` from `vertexai.generative_models` to `google-genai`

**Date:** 2026-08-04

### What Was Built
The shared Vertex provider now calls Gemini through `google-genai` 2.16.0 instead of the retired
`vertexai.generative_models`. Public interface unchanged; a dedicated GCP project
(a dedicated GCP project) was created, billed, and Vertex-enabled; two real Gemini models were
added to the pricing table.

### Why This Approach
The old module passed its announced removal date on 2026-06-24 and was importing only by grace.
`google-adk` depends on `google-genai` directly and not on `google-cloud-aiplatform`, so migrating
first put `core/` and the coming ADK app on one Google SDK rather than two generations in one
environment. The migration was gated ahead of any ADK work so the existing test suite — which
knows nothing about ADK — served as the regression net.

### Alternatives Considered
Keep `vertexai` until it actually breaks (rejected: it fails at an unpredictable moment, and by
then more code depends on it). Wrap both SDKs behind a flag (rejected: two code paths to test for
a migration with full feature parity and identical field names).

### Blast Radius
`core/providers.py` is shared by all five orchestrations, so a regression here would surface in
LangGraph and Strands, not just ADK. Verified: core 82, LangGraph 23, Strands 23, all green, with
no test modified. The residual risk is `_classify()`'s duck-typing — it reads `.code`, which
`google-genai` currently provides but does not contract; a rename would silently restore the
retry-on-permanent cost bug. Pinned by test. Also unchanged: `ProviderConfig` still smuggles the
GCP project through `api_key` and the region through `endpoint`, now documented inline rather
than widened.

### Plain-Language Summary
One of the Google libraries we depend on had passed its retirement date, so we replaced it before
building anything new on top of it. The replacement is what Google's own agent toolkit already
uses, so we now carry one supported library instead of two. We checked our error handling against
the new library with a live test rather than assuming it behaved the same, and confirmed our
whole existing test suite still passes untouched.

---

## Decision: Built `adk_app` as a `SequentialAgent` of deterministic sub-agents; ADK enforces the confidence gate structurally

**Date:** 2026-08-04

### What Was Built
A third orchestration of the returns pipeline on Google ADK — four sub-agents (intake →
score_confidence → route → issue_refund) composed into a `SequentialAgent`, reaching the same two
MCP servers and the same `core/` logic as the other two. 26 tests; live Vertex run verified; a
three-framework comparison note (`orchestrations/FRAMEWORK-COMPARISON.md`).

### Why This Approach
Only the eligibility judgment is a model call; every other step is arithmetic or I/O with a single
correct answer. Making those deterministic `BaseAgent`s rather than `LlmAgent`s means the routing
gate cannot be skipped or improvised, which is the guarantee Strands had to buy back with prompts
and post-hoc checks. Keeping the one model signal on `core/`'s provider abstraction preserves the
Day 6 precedent so Day 10 measures orchestration differences rather than provider differences.

### WHERE THE MODEL INTELLIGENCE ACTUALLY LIVES (recorded in full)

**Question 1: is the model intelligence only in `core/`, and not in the ADK pipeline?**

No. `ConfidenceAgent.step()` (`adk_app/agents.py:219`) calls `self.provider.generate(...)`, which
makes a live Gemini call. That happens DURING the ADK run, as step 2 of 4, and the confidence it
returns is what step 3 routes on. The live batch proved it: 10 requests, 10 Gemini calls, real
tokens and real cost.

The split is not "intelligence in core, mechanics in ADK". It is:
  * `core/` owns HOW we talk to a model — SDK client construction, retry/backoff, error
    classification, token accounting, and the prompt/schema pair.
  * The orchestration owns WHERE that conversation sits in a decision process — on what inputs,
    at what point, and what its answer is permitted to do.

**Question 2: do Strands or LangGraph do something equivalent to ADK's `LlmAgent`?**

This is the part worth remembering, because it corrects a framing the agent got wrong first time.
Verified against the code:

| Orchestration | Framework-native model object | Model call site |
|---|---|---|
| LangGraph | **none** | `nodes.py:179` — `provider.generate(prompt, PolicyReply)` |
| ADK       | **none** | `agents.py:219` — `self.provider.generate(...)` |
| Strands   | **yes** — `strands.Agent(model=AnthropicModel(...))` at `agent.py:223` | `tools.py:191` PLUS the agent loop itself |

LangGraph HAS an equivalent to `LlmAgent` — `create_react_agent`, and LangChain model objects
bound into nodes. Day 3 used neither. Its `score_confidence` node is a plain Python function
calling `core.providers`, structurally identical to ADK's `ConfidenceAgent`.

So **ADK and LangGraph are symmetric; Strands is the outlier.** Strands uses a framework-native
model TWICE: once for the confidence signal via `core/`, and once more for the agent loop that
decides which tool to call next. That second usage is precisely what created the gate problem
Day 6 had to compensate for.

This is the real reason not to add an `LlmAgent` to the ADK app: it would make ADK the ONLY
orchestration whose confidence signal bypasses `core.providers`, breaking the provider abstraction
story and making Day 10's comparison table vary two things at once. The original argument (about
determinism) was sound but weaker than this one.

**Question 3: is ADK better than the other two?**

Better than Strands for this use case; EQUIVALENT to LangGraph, not better.
  * vs Strands — genuinely better here. The gate cannot be skipped. Strands needed three
    mechanisms to approximate it: a mandatory-tool system prompt, a post-hoc audit invariant, and
    a loud RuntimeError for when the model skipped route() anyway.
  * vs LangGraph — equivalent. LangGraph's edges make the routing node unskippable; ADK's pipeline
    composition does the same. They differ in MECHANISM (graph topology vs pipeline composition),
    not in STRENGTH. Neither needs compensation.

Where they genuinely diverge is ergonomics, and on this session's evidence LangGraph wins: ADK
cost three separate integration failures (pydantic silently copying the shared state dict; the
async-only Runner colliding with the synchronous MCP loop; anyio's same-task requirement for the
MCP session), none of which appear in ADK's documentation. ADK's compensating advantage is Google
Cloud integration, which Day 9 exercises.

One-line summary for a client: **two of the three frameworks make the compliance rule structural;
choose between them on ecosystem, not on safety.**

### Alternatives Considered
An `LlmAgent` per step would be the more idiomatic-looking ADK build, but it would reintroduce
non-determinism into steps that have one right answer — and, per the analysis above, would make
ADK the only app bypassing the shared provider abstraction. ADK's native `MCPToolset` was rejected
for the same reason Day 6 rejected Strands' native MCP client: it hands raw tools — including
`create_refund` — straight to a model.

### Blast Radius
`adk_app` is self-contained, but this session also changed shared `core/providers.py` twice (the
`google-genai` migration, then `response_schema`/`thinking_config`). All suites verified green
after both: core 82, LangGraph 23, Strands 23, ADK 26, MCP servers 6 + 7. The `response_schema`
change alters what the Vertex provider sends on every call — strictly a correction, since without
it the provider could not produce a valid `PolicyReply` at all, but it is shared-code churn beyond
the migration itself. Residual risk: `thinking_budget=0` is right for a short structured judgment
and would be wrong if this provider were later reused for a reasoning-heavy task.

### Plain-Language Summary
We built the same returns process a third way, on Google's agent toolkit, and it confirmed
something useful: the step that decides whether money moves is enforced by the structure of the
pipeline, not by asking a model nicely. Two of our three implementations now guarantee that
outright; the third can only request it, and needs extra checking to compensate. We also found
that our Google integration had never actually been run against a live model — when we did, it
returned the wrong shape of answer every time, which we fixed by having the service enforce the
format rather than requesting it.

---

## Decision: Dedicated least-privilege IAM user for AWS deployment, over broadening the existing S3 identity

**Date:** 2026-08-05

### What Was Built
A scripted, re-runnable AWS identity (`deploy/aws/create-iam-user.sh`) that creates the user
`returns-agent-cli` with two customer-managed policies: `ReturnsAgentBedrockInvoke` (invoke and
list models only) and `ReturnsAgentDeploy` (ECR, CloudFormation, Lambda, API Gateway, Logs,
DynamoDB, Secrets Manager, and IAM role creation scoped to `role/returns-agent-*`). Accompanied by
`deploy/aws/iam-instructions.md`, a runbook covering bootstrap, verification, failure modes, and
teardown.

### Why This Approach
A typical pre-existing CLI user is a narrow credential for some other purpose (e.g. S3) — often unable to read its own
policies. Adding Bedrock, Lambda, CloudFormation and role-creation rights to it would mean that
"what can the S3 user do?" could never again be answered without reading this repo. A separate
identity per workload keeps the blast radius of a leaked key proportional to that workload and
makes Day-12 teardown a single deletion.

The two AWS-managed shortcuts were both rejected on cost-and-authority grounds, not purity:
`AmazonBedrockFullAccess` permits provisioned-throughput purchase and model customization, which
commit real money for capability this project never uses; `PowerUserAccess` grants every service
in the account.

### Alternatives Considered
- **Attach `AmazonBedrockFullAccess` + `PowerUserAccess` to an existing narrow CLI user** — what `README.md`
  originally advised. Fastest, and it works. Rejected because it permanently entangles two
  unrelated workloads in one credential and grants spend authority not needed.
- **An IAM role with `sts:AssumeRole` instead of a long-lived user** — genuinely better practice:
  no static secret to leak or rotate. Rejected for *this* build because the deploy path is a
  developer laptop running `deploy.sh`, where a named profile is what `boto3` and SAM both read
  with zero code change. **This is the honest weak point of the decision** and the right upgrade if
  the pipeline ever moves to CI, where OIDC federation would remove the static key entirely.

### Blast Radius
The static access key is the standing risk: if leaked, it can invoke Bedrock (metered spend),
create/delete Lambda functions and API Gateway stages account-wide, and read any secret named
`returns-*`. It cannot touch existing S3 data, cannot create IAM roles outside `returns-agent-*`,
and cannot escalate to admin.

This rests on one assumption worth stating: **that `lambda:*`, `logs:*` and `apigateway:*` being
account-wide is acceptable for now.** CloudFormation generates resource names that cannot be known
before the stack exists, so they cannot be scoped ahead of the first deploy. Narrowing them
against real ARNs is Day-12 work. If that never happens, this identity remains over-privileged in
exactly the way it claimed to be avoiding.

### Plain-Language Summary
We gave the deployment pipeline its own identity rather than reusing an existing one, and wrote its
permissions by hand instead of taking AWS's off-the-shelf bundles. That took an extra hour and
bought two things: if that credential ever leaks, the damage is bounded to this project and cannot
reach the rest of the account or spend money on infrastructure we don't use; and when the project
ends, one command removes it. We also closed a specific escalation path — the ability to create a
privileged role and hand it to a function — by restricting role creation to names this project
owns. Where we couldn't achieve least privilege, we wrote down why and scheduled the fix rather
than quietly leaving it broad.

---

## Decision: `BedrockProvider` fails fast on inference-profile model ids rather than auto-correcting them

**Date:** 2026-08-05

### What Was Built
`BedrockProvider` in `core/providers.py` — the fourth provider, Claude on AWS Bedrock via `boto3`.
Verified live as `returns-agent-cli`: a validated `PolicyReply`, 290/94 tokens, $0.00228, 2.9s.
Plus two shared fixes it forced: a botocore branch in `_classify`, and `_strip_json_fences`.

### Why This Approach
Bedrock will not invoke current Claude models by their bare id — they need a `us.`-prefixed
inference profile — but the bare id *is* returned by `ListFoundationModels`, so it looks valid
until the first call.

Auto-prefixing was the first design and was rejected. `us.` is not a formatting detail: it selects
**cross-region inference**, meaning a request may be served from any US region. That is a data
residency decision, and a provider library must not make one on a client's behalf as a side effect
of a convenience. So the provider raises `PermanentProviderError` naming the exact id to use and
the residency consequence.

### Alternatives Considered
- **Auto-prefix the model id** — seamless, but silently decides where client data is processed.
- **Accept it and let AWS reject it** — the raw `ValidationException` does not say what to do.
- **Resolve profiles via `ListInferenceProfiles` at startup** — correct long-term, adds a network
  call and a permission to every cold start. Deferred.

### Blast Radius
A misconfigured deployment fails on its first call rather than working — the stated cost of this
choice. If AWS later grants on-demand throughput to these models, the gate becomes a false
positive; the legacy allowlist would need updating.

`_strip_json_fences` is the softer risk: it only unwraps fences and never hunts for JSON in prose,
because guessing which braces are "the answer" could route a refund on a fragment the model did not
intend as its reply. A crash is visible; a wrong determination is not.

### Plain-Language Summary
Adding AWS meant the same business logic now runs against a fourth model provider with no change to
the decision code. Two things surfaced that would have been expensive in production: AWS reports
failures in a format our retry logic could not read, so failed requests would have been retried
three times each and billed three times; and AWS's model naming has a trap where a model that
appears available cannot actually be called. We chose to make that second one fail immediately with
instructions, rather than silently fixing it, because the fix would have quietly changed which
geographic regions process customer data — not a decision a code library should make for you.

---

## Decision: AWS leg deploys as an HTTP service with the MCP servers inside the app image

**Date:** 2026-08-05

### What Was Built
`deploy/aws/template.yaml` (container-image Lambda + API Gateway HTTP API `POST /determine` +
DynamoDB `returns-audit`), `orchestrations/strands_app/aws_lambda.py` (the handler — none
existed), a rewritten `Dockerfile.strands`, and a rewritten `deploy.sh`. Verified locally against
RET-00017: 6 tools, real Bedrock, confidence 0.95 -> `auto_approve`, $144.00 refund, $0.004083.

### Why This Approach
Three constraints drove it, and two contradicted the original plan:

**The MCP servers ship inside the app image.** `mcp_client.py` spawns them as stdio subprocesses,
not network services. The original plan assumed "MCP servers as a second Lambda/Fargate service";
that would require rewriting them for HTTP transport, for no benefit — a stdio subprocess in the
same container is faster, cheaper, and keeps the "one shared tool implementation" rule intact.

**A handler had to be written.** `main.py` is a batch runner. The HTTP endpoint was chosen over a
batch Lambda, which also makes the AWS leg comparable to Azure's FastAPI path and is the
prerequisite for Day 11's A2A work.

**The audit invariant is enforced at the HTTP boundary.** This handler is the last code that runs
before a determination leaves the system, so it re-derives the outcome from the locked thresholds
and returns 500 rather than a determination it cannot vouch for.

### Alternatives Considered
- **Separate Lambdas per MCP server** — architecturally wrong for a stdio transport, and would
  duplicate tool logic across services.
- **Zip package instead of a container** — Strands plus two MCP servers plus data exceeds the
  250MB unzipped limit, and a container keeps local and deployed runtimes identical.
- **arm64/Graviton** — ~20% cheaper per GB-second, deliberately deferred. Cross-building arm64 on
  this x86 host needs QEMU emulation, and a platform mismatch fails at *invoke* time with
  "exec format error", long after a successful build and deploy. Take the 20% once the deploy is
  proven, not before.

### Blast Radius
**Nothing here has been deployed.** Docker was not running, so the image has never been built and
`sam deploy` has never run. The template validates and the handler is verified locally, but
"validates" and "deploys" are different claims — the same distinction that nearly produced a false
pass on the IAM work earlier the same day.

Names are load-bearing: `returns-agent` (stack) and `returns-audit` (table) must match the scopes
in `ReturnsAgentDeploy` or the deploy fails with AccessDenied. The fix is to update the policy
(DECISIONS #30), not widen it.

One deliberate trade-off: `DynamoDbAuditSink.write` **swallows write failures**. A logging outage
must not stop refunds from processing, and the event still reaches CloudWatch via structlog. A
client under a write-before-act regulatory obligation would need the opposite behavior.

### Plain-Language Summary
The AWS deployment is now a live HTTP service: send a return request, get back a decision with a
full audit trail. Two things we found while building it are worth knowing. The previous container
image would have deployed successfully and then failed on its first real request, for two separate
reasons — it was missing the tool servers entirely, and it was built to run a batch job rather than
answer requests. And the decision service now re-checks its own answer before returning it: if the
outcome does not match the approved decision rules, it refuses to answer rather than return a
decision we cannot defend. For a system that approves refunds without a human in the loop,
refusing is the safe failure.

---

## Decision: Unpriced models are refused at provider construction; fence-tolerant JSON parsing on both free-text providers

**Date:** 2026-08-05

### What Was Built
Two changes to shared `core/providers.py`, both closing silent-failure classes:
1. `_check_model_is_priced`, called from `get_provider()` — refuses to build a provider whose model
   has no `PRICING_PER_1K` entry. Escape hatch: `RETURNS_ALLOW_UNPRICED_MODEL=1`.
2. `_strip_json_fences` applied to `AnthropicProvider` as well as `BedrockProvider`.

### Why This Approach
**On pricing .** The danger was never that unpriced models cost $0.00 — it is that
$0.00 is indistinguishable from a call that was genuinely free. Day 10 compares
cost-per-determination across five orchestrations; one unpriced model makes a framework look
dramatically cheaper than it is, and the number is wrong in the direction that looks like good
news, which is the direction nobody investigates.

The `(0.0, 0.0)` fallback is deliberately KEPT — a missing price must never crash a determination
already paid for. The check moved earlier instead. The original ask was for a warning; a warning
scrolls past, which is the same reason the bug survived long enough to be written down.

**On fences.** Anthropic-direct and Bedrock both parse free text (no native structured-output
mode); Azure's JSON mode and Vertex's constrained decoding enforce shape service-side. Only the
first two were exposed, and only one was protected.

### Alternatives Considered
- **Raise inside `estimate_cost`** — aborts a 60-request eval run after ~40 calls are already
  billed, turning a bookkeeping gap into a lost determination. Construction-time costs nothing
  because nothing has been called yet — same reasoning as `BedrockProvider._check_model_id` (#31).
- **`cost_usd: float | None`, None meaning unknown** — more correct long-term and honest in the
  data model, but changes `AuditMeta` and every consumer for less immediate protection. Worth
  revisiting if audit rows are ever consumed by something that must distinguish the two.
- **Leaving `AnthropicProvider` alone** — the caution that stopped this earlier was overstated:
  `_strip_json_fences` returns unfenced text unchanged apart from whitespace `json.loads` already
  tolerates, so it cannot alter behavior on any input that works today.

### Blast Radius
**Behavior change worth flagging:** all four shipped defaults are priced (verified against each
orchestration's `main.py`, now pinned by a test so a future default cannot silently drift). But an
env override — `GOOGLE_GENAI_MODEL`, `AZURE_OPENAI_DEPLOYMENT`, `BEDROCK_MODEL_ID` — to an unpriced
model now fails at startup instead of running and reporting $0.00. That is the intent, but it will
surprise someone mid-experiment.

The escape hatch is the residual risk: any run using it under-reports cost. It is an env var rather
than a `ProviderConfig` field precisely so it cannot be committed and forgotten.

### Plain-Language Summary
Two ways this system could have lied to us quietly, both now closed. If we pointed it at a model
whose price we had not recorded, every call would have been reported as costing nothing — and since
we use those numbers to compare approaches, one missing price could have made the wrong approach
look like the cheapest. It now refuses to start, before spending anything, and tells you what to
add. Separately, the models sometimes wrap their answers in formatting that our parser rejected;
that path now tolerates it rather than failing intermittently in production.

---

## Decision: Composite audit key (request_id + run_id) to make cross-framework runs non-destructive

**Date:** 2026-08-05

### What Was Built
The DynamoDB audit table gains a composite primary key: `request_id` (partition) + `run_id` (sort).
`core/audit.py` gains a `set_run_context(run_id)` seam mirroring `set_audit_sink`, and stamps
`run_id` on every event. The AWS Lambda sets it at cold start to `bedrock#<aws_request_id>`; the
Day 10 harness will set it to `<framework>#<timestamp>`.

### Why This Approach
`put_item` overwrites by key without error. With `request_id` alone, running the same 60 requests
through five frameworks leaves one row per request — whichever framework ran last — and the table
looks correct. Day 10's entire deliverable is comparing frameworks on the same inputs, so the
storage layer would silently delete the comparison. A sort key makes all five rows for a request
coexist and returns them in a single `query`.

`run_id` lives in `core/audit.py` rather than the AWS sink because Azure Table Storage has the
identical partition/row-key problem; solving it once in core fixes both legs. Core stays
cloud-free — it receives an opaque string and never learns what a framework or a cloud is.

### Alternatives Considered
- **Timestamp as sort key** — rows coexist, but nothing ties a row to the framework that produced
  it; you would reconstruct it from `provider`, which is the same value across frameworks on one
  cloud. Rejected.
- **A table per framework** — clean isolation, but five tables to create, tear down and join by
  hand, and it breaks the `table/returns-*` single-scope IAM story.
- **Overwrite deliberately, write eval results elsewhere** — makes the audit trail a cache rather
  than a record, which contradicts why audit exists.

### Blast Radius
Rests on `run_id` always being set. If an app forgets, every row that run collides on a default
value and overwrites *within* the run — worse than today. Mitigation: the default is not a constant
but a generated per-process id, so forgetting degrades to "correct but hard to label", never to data
loss. Changing this key later requires replacing the table.

### Plain-Language Summary
Our audit table stores one row per decision. Because we test the same cases through five different
agent frameworks, we had to make sure a later test run could not quietly erase an earlier one — the
database would have accepted that without complaint. We changed the record's identity to include
*which run produced it*, so every result is kept and comparable. It is a small change made before
launch rather than after we had lost a day of results.

---

## Decision: A tool ERROR must never be narrated into a business finding

**Date:** 2026-08-05

### What Was Built
The first live invocation of the deployed Lambda exposed three defects that 60 local runs and 175
passing tests never could. Two are now fixed: the synthetic database was absent from the container
image, and both MCP servers located it with `__file__`-relative math that the image's flattened
layout broke. The third — the agent converting an infrastructure failure into a refund denial — is
recorded here as an open finding with a proposed fix, not yet implemented.

### What Actually Happened
CloudWatch, in order:

```
OperationalError: unable to open database file          <- get_order fails
"Let me try again"  -> Tool #2: validate_order          <- retries, fails again
"I'm encountering a database connectivity issue..."     <- correctly diagnoses it
"The policy check indicates there is no valid order,
 which constitutes a hard block."                       <- RESTATES IT AS A FINDING
Tool #4: route                                          <- routes on the fabrication
```

"The database is unreachable" and "this customer has no valid order" are opposite claims. The first
is our outage; the second is grounds to refuse a refund. The agent asserted the second, and the
determination it produced would have denied a real customer for a reason that was never checked.

### Why The Existing Guards Did Not Catch It
The post-hoc audit invariant passed, correctly. It verifies that `outcome` matches `confidence` and
`fraud_score` under the locked thresholds — internal consistency. The scores themselves were
fabricated upstream, and no invariant over the output can detect an input that was invented. This is
the limit of the control, and worth stating plainly rather than discovering again.

`evaluate_policy` also contributed: "no policy on file -> hard block (fail safe: cannot justify a
refund)" is correct when the store answers and finds nothing, and wrong when the store never
answered. The design conflated "absent" with "unavailable".

### Fixes Applied
- `Dockerfile.strands` now runs `data/generate_synthetic.py` inside the image. `.dockerignore`
  excluded the host DB with a comment claiming it was "REGENERATED inside the image" — nothing
  regenerated it. The comment described an intention no code implemented.
- Both MCP servers accept `RETURNS_DB_PATH`, and the image sets it. `Path(__file__).parents[2]` is
  correct for `mcp-servers/order_store/server.py` and resolves to `/var` inside the container.
- Both `_connect()` calls now use `sqlite3.connect("file:...?mode=rw", uri=True)`. A bare path
  CREATES an empty database when the file is missing — verified — which would make every lookup
  return "not found" and every customer eligible for denial, with no error anywhere.
- **MCP stdio does not inherit the environment.** After the two fixes above the deploy STILL failed.
  The transport builds a sanitized environment containing only a small safe subset, so the spawned
  servers never saw `RETURNS_DB_PATH` and fell back to the broken guess. Verified directly: a child
  spawned without it printed `RETURNS_DB_PATH: None`. All three orchestrations now pass `env=`
  explicitly — `adk_app` and `langgraph_app` had the identical latent bug, invisible locally because
  the fallback happens to be correct in the repo, and it would have hit Day 9's GCP deploy.
- **The Strands path never called `audit_determination` at all.** LangGraph audits in its terminal
  `notify` node; Strands has no terminal node and nothing replaced it. The Lambda installed a
  DynamoDB sink at cold start and the table stayed empty through a fully successful live
  determination — a sink with nothing feeding it cannot report that it is idle. Every refund
  decision the AWS deployment made was unrecorded, while the code comments and the deploy script
  both claimed an audit trail existed. Now emitted once at `run_return_agent`'s single exit point,
  with tests asserting it for both an approval and a denial.

### Verified Working
`RET-SMOKE-003` produced `human_review` at 0.75 confidence with reasons citing the real policy row,
$0.00429 of real Bedrock spend, and one DynamoDB audit row keyed
`RET-SMOKE-003 / strands#658fe35a-...`. Five defects separated a "successful" deploy from a system
that actually worked, and none of them were visible from a green test suite.

### Proposed Fix For The Open Finding
Make a tool failure structurally impossible to mistake for a tool result: tools return an explicit
error variant, the agent has no `deny` path reachable from one, and a determination whose inputs
include a failed lookup is refused rather than answered — the same "withhold rather than vouch"
stance the audit invariant already takes. Not yet implemented; scheduled before the Day 10 eval,
which would otherwise score fabricated denials as correct behavior.

### Blast Radius
Until fixed, any outage in the order or policy store can produce confident, well-reasoned, audited
refusals of legitimate refunds. The audit trail would record them as ordinary denials. The failure
is invisible in aggregate metrics because the outcome distribution barely shifts.

### Plain-Language Summary
On our first live run the agent lost its connection to the order database. Instead of stopping, it
described the missing data as "no valid order found" and moved to deny the refund — turning our
outage into a decision against a customer. Nothing in the system flagged it, because the decision
was internally consistent; it was the facts underneath that were invented. We caught it because we
deployed and watched a real request rather than trusting the tests. The fix is to make a failed
lookup structurally different from an empty result, so the agent cannot describe one as the other.

---

## Decision: Move Bedrock to Claude Sonnet 5.5 / Haiku 5.5, and make the providers safe for thinking-by-default models

**Date:** 2026-12-14

### What Was Built
- The AWS default model (`template.yaml`, `aws_lambda.py`, the local `RETURNS_LLM_PROVIDER=bedrock`
  path) moved from the deprecated `us.anthropic.claude-sonnet-4-5-20250929-v1:0` to
  `us.anthropic.claude-sonnet-5-5`. `us.anthropic.claude-haiku-5-5` is the documented cheaper
  override. Both, plus the Anthropic-direct `claude-sonnet-5-5` / `claude-haiku-5-5`, are priced
  in `PRICING_PER_1K`.
- `_supports_temperature` on both Claude providers flipped from a **denylist** (Opus only) to an
  **allowlist** of older families (`claude-3`, `claude-sonnet-4`, `claude-haiku-4`).
- Both Claude providers read the first `text` content block via `_first_text_block`, instead of
  `content[0]`. A reply with no text block raises `PermanentProviderError` naming the
  `stop_reason`.
- Bedrock callers now pass `max_tokens=4096` (was 1024).

### Why This Approach
Swapping the model ID alone would have broken the AWS leg on its first call, three ways: the
5.5 models reject a non-default `temperature` (the old denylist would have sent it), they think by
default so block 0 is a `thinking` block (KeyError on Bedrock's raw JSON), and thinking tokens
count against `max_tokens` (1024 risks running out before the JSON answer). An allowlist fails
safe for every future model: omitting `temperature` is never an error. Treating "no text block" as
permanent stops tenacity from paying three times for the same unusable reply.

### Alternatives Considered
(a) Turn thinking off per model (`between_tools` on Sonnet 5.5, `disabled` on Haiku 5.5) — rejected
for now: the fields differ by model and are unverified on `bedrock-runtime` InvokeModel from this
project. (b) The `global.` inference profile (no 10% regional premium) — rejected: the `us.` prefix
is a deliberate data-residency choice (DECISIONS: fail-fast on inference-profile ids). (c) Keep
Sonnet 4.5 — it is deprecated and still served only on Bedrock's schedule.

### Blast Radius
`core/providers.py` is shared, so every orchestration's CI re-runs. Opus 4.x/5.x behaviour is
unchanged (still no temperature). Older Sonnet/Haiku 4.x models keep receiving temperature. The
5.5 Bedrock rates are DERIVED (Anthropic list price + 10% regional premium) and must be checked
against the AWS pricing page. **Not yet verified with a live Bedrock call.**

### Addendum (same day): Anthropic-direct default moves to Claude Opus 5.5
`langgraph_app` and `strands_app` (Anthropic API path) moved from `claude-opus-4-8` to
`claude-opus-5-5`, with `max_tokens=4096` because Opus 5.5's thinking cannot be turned off. The
Opus 4.8 price was corrected from $15/$75 to $5/$25 per 1M tokens: it had overstated every
Anthropic-path cost about 3x. The Strands agent uses neither forced `tool_choice` nor
`structured_output`, both of which Opus 5.5 rejects. Not yet verified with a live call.

### Plain-Language Summary
The AWS version of the agent now uses Anthropic's current mid-size model instead of one that is
being retired, with the smaller, cheaper model as an option. The newer models work slightly
differently — they "think" before answering and don't accept one old setting — so the code that
talks to them was adjusted to match; otherwise the first real request would have failed.
