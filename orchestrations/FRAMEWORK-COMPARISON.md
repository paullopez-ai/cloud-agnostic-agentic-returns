# Framework comparison — LangGraph vs Strands vs ADK

**Same use case, same `core/` logic, same two MCP servers, same synthetic data.**
Written 2026-08-04 at the end of Day 8, covering the three orchestrations built so far.
CrewAI and AutoGen arrive on Day 10, when `evals/run_evals.py` produces the full five-framework
table with accuracy, latency and cost.

This note answers one question: **what does each framework actually guarantee, and what do you
have to build yourself to make up the difference?**

---

## 1. The headline: where the confidence gate lives

The pipeline's non-negotiable rule is that the outcome comes from `core.routing.route()` — the
locked thresholds in CLAUDE.md — and never from a model's own judgment. How each framework
enforces that is the sharpest difference between them.

| | Mechanism | Can the gate be skipped? | Compensation needed |
|---|---|---|---|
| **LangGraph** | A graph **edge** runs `route` → outcome node | No — the runtime cannot skip a node | None |
| **Strands** | A **prompt instruction** to call the `route()` tool | **Yes** — the model can simply not call it | Mandatory-tool prompt + post-hoc audit invariant + a loud `RuntimeError` when it was skipped |
| **ADK** | A **non-LLM sub-agent** inside a `SequentialAgent` | No — `SequentialAgent` guarantees the step runs, and there is no model in it to forget | None |

**LangGraph and ADK arrive at the same guarantee by different routes:** LangGraph enforces order
through graph *topology*, ADK through pipeline *composition*. Strands is the outlier — its agent
loop is model-driven by design, which is its strength for open-ended work and its weakness here.

Day 6 spent most of its effort buying back a guarantee the other two get for free. That is not a
criticism of Strands; it is the cost of choosing a model-driven loop for a decision pipeline with
a hard compliance rule in the middle of it.

**How ADK's guarantee is pinned:** `adk_app/tests/test_agents.py::TestGateIsStructural` asserts
that the routing step is *not* an `LlmAgent`, that the sub-agent order matches the design, and
that exactly one sub-agent can reach a model. Those tests fail if someone later "modernizes" the
routing step into a model call.

---

## 2. Cost profile

| | Model calls per request | Notes |
|---|---|---|
| **LangGraph** | 1 | one `score_confidence` call |
| **ADK** | 1, and **0 on short-circuit paths** | the `ConfidenceAgent` is skipped entirely for invalid orders and hard blocks |
| **Strands** | ~5–6 | a tool-calling loop, each turn carrying the accumulated conversation |

ADK is the only one of the three that spends **nothing** on a request that was denied on arrival —
a hard-blocked return never reaches the model at all. `TestShortCircuits` asserts this
(`provider.calls == 0`), because a regression here would be invisible in the outcomes and show up
only on the bill.

⚠️ **The Strands number is still not measured.** Its `AuditMeta` captures only the single
`score_confidence` call, not the 5–6 agent round-trips, so the three are **not yet cost-comparable**.
This is an open item and must be fixed before the cost comparison means anything.

---

## 3. Ergonomics and friction

**LangGraph** — most explicit. Nodes and edges are separate from the logic, so the control flow is
readable in one file (`graph.py`). Cost: you write the wiring by hand, and the checkpointer needs
a deserialization allowlist to be safe (DECISIONS #26).

**Strands** — least code to get running, and the only one where the model can adapt its path.
Cost: everything you want guaranteed, you must build and then test for.

**ADK** — the most structure per line of code, but the least forgiving integration:

- `BaseAgent` is a **pydantic model**, so field annotations are enforced at construction. Typing
  the shared state as `dict` made pydantic hand each sub-agent its own **copy**, silently breaking
  the pipeline with no error anywhere. Annotating `Any` fixed it. (Same family of bug as the
  msgpack degradation in DECISIONS #26: validation quietly returns a *different object*.)
- ADK's `Runner` is **async-only**, while the MCP client is synchronous. Bridging them required
  moving the MCP event loop onto a dedicated thread and serving calls from a single long-lived
  task — because `anyio` requires a session's `async with` to be entered and exited by the same
  task. Two consecutive runtime failures (`Cannot run the event loop while another loop is
  running`, then `McpError: Connection closed`) before it worked. See `adk_app/mcp_client.py`.

None of that is visible in ADK's documentation examples, which are async end-to-end.

---

## 4. Results on the same requests

Requests 1–10, each framework on its own provider:

| | LangGraph (Azure GPT-5) | Strands (Claude) | ADK (Gemini 2.5 Flash) |
|---|---|---|---|
| auto_approve | 5 | 5 | 10 |
| human_review | 5 | 5 | 0 |
| Audit invariant | — | 10/10 | 10/10 |
| Label-band proxy | — | 10/10 | 10/10 |

**Read this as a provider difference, not a framework difference.** All ten requests are labeled
`clean`, and all three results sit inside the acceptable band for that label — Gemini is simply
more confident on clean cases than GPT-5 or Claude, pushing more of them over the 0.85
auto-approve threshold. LangGraph and Strands already disagreed with *each other* on RET-00005 and
RET-00010 for the same reason (DECISIONS #25: all three providers now sample at default
temperature, so confidence varies run to run and cases near a threshold can flip).

This is exactly why `evals/golden_set.jsonl` must measure **variance**, not just accuracy, and why
the label-band proxy above is directional only — it is not an accuracy gate.

**Short-circuit paths (ADK, requests 25–29, all labeled `violation`):** 5/5 deny, invariant 5/5,
zero model calls. This is the first time the hard-block path has been verified against a live
model in any framework — `--limit` alone can never reach it, since the synthetic set's hard blocks
begin at RET-00025 (use `--start 24`).

---

## 5. Where the model actually gets called (and why ADK has no `LlmAgent`)

A fair comparison has to be clear about which framework features are actually in use. Verified
against the code:

| | Framework-native model object | Model call site |
|---|---|---|
| **LangGraph** | none | `nodes.py:179` — `provider.generate(prompt, PolicyReply)` |
| **ADK** | none | `agents.py:219` — `self.provider.generate(...)` |
| **Strands** | **yes** — `strands.Agent(model=AnthropicModel(...))` (`agent.py:223`) | `tools.py:191` **plus the agent loop itself** |

**LangGraph and ADK are symmetric; Strands is the outlier.** LangGraph *has* an equivalent to
ADK's `LlmAgent` — `create_react_agent`, and LangChain model objects bound into nodes — and Day 3
used neither. Its `score_confidence` node is a plain function calling `core.providers`,
structurally identical to ADK's `ConfidenceAgent`. Strands uses a framework-native model twice:
once for the confidence signal, and once more for the loop that chooses the next tool — and that
second usage is exactly what created the gate problem it then had to compensate for.

So the model **is** called from inside the ADK pipeline: step 2 of 4, live Gemini, real tokens and
cost. What lives in `core/` is *how* we talk to a model (client construction, retry, error
classification, cost accounting, prompt/schema). What lives in the orchestration is *where that
conversation sits in a decision process* — on what inputs, at what point, and what its answer is
allowed to do.

Adding an `LlmAgent` would make ADK the only app whose confidence signal bypasses
`core.providers`, breaking the provider abstraction and making Day 10's table vary two things
at once. That, more than determinism, is why it stays as it is.

## 6. Which would I choose for a client?

**On guarantees, ADK is better than Strands and EQUIVALENT to LangGraph — not better.** LangGraph's
edges make the routing node unskippable; ADK's pipeline composition does the same. They differ in
mechanism, not in strength. Where they genuinely diverge is ergonomics, and on this session's
evidence LangGraph is ahead: ADK cost three separate integration failures (pydantic silently
copying the shared state dict, the async-only Runner colliding with the synchronous MCP loop, and
anyio's same-task requirement for the MCP session), none of which appear in ADK's documentation.
ADK's compensating advantage is Google Cloud integration, which Day 9 exercises.

- **A decision pipeline with a compliance rule** — LangGraph or ADK. Both make the rule structural.
  Pick LangGraph for explicit control flow and mature tooling; pick ADK if the client is already on
  Google Cloud, since Vertex and Cloud Run integration come free.
- **Open-ended investigation or triage, where the path genuinely varies** — Strands. Its
  model-driven loop is the point, and the compensating controls are a fair price.
- **What I would not do** — use a model-driven loop for a pipeline whose steps are fixed and whose
  middle step decides whether money moves. Day 6 proves it is *possible*; Days 3 and 8 show it is
  unnecessary.
