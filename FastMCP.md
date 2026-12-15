# FastMCP — capability notes, patterns, and trade-offs

> A reference/teaching writeup for the `returns-agent` project. Grounded in what we
> actually built and verified on Day 4 (two MCP servers + the LangGraph MCP client),
> not the marketing version. Version pinned/observed: **FastMCP 3.4.5**, Python 3.12+.
>
> See also: `design/DESIGN.md` §3 (the six-tool contract), `mcp-servers/{order_store,
> policy_store}/server.py` (the servers), `orchestrations/langgraph_app/mcp_client.py`
> (the client), and the four Day-4 entries in `DECISIONS.md`.
>
> Official docs: FastMCP <https://gofastmcp.com/> · MCP spec <https://modelcontextprotocol.io/>

---

## 1. What FastMCP is (and where it sits)

The **Model Context Protocol (MCP)** is an open standard (originally from Anthropic)
for exposing **tools, resources, and prompts** to an LLM agent over a well-defined
JSON-RPC interface. It is the contract boundary between an agent and the systems it
acts on.

> **Mental model:** MCP is to agent tools what OpenAPI/REST is to microservices. It
> standardizes *how* an agent discovers and calls capabilities, so any MCP-speaking
> client can use any MCP server.

Two layers exist in the Python ecosystem:

| Layer | Package | You manage… |
|---|---|---|
| Low-level SDK | `mcp` | Protocol types, capability negotiation, transport plumbing, schemas by hand |
| High-level framework | `fastmcp` | Almost nothing — decorate a function; it does schema-gen, validation, serialization, transport |

FastMCP is **both a server framework and a client framework** — symmetric, which
matters for testing and for the agent side.

In this project every orchestration reaches order/customer/policy data **only**
through two FastMCP servers (`order-store`, `policy-store`). That satisfies the
CLAUDE.md rule: *"always go through MCP; never duplicate tool logic in an
orchestration."* Tool logic lives in exactly one place.

---

## 2. Capabilities we actually used

### 2.1 Schema generation from type hints (the headline feature)

```python
from fastmcp import FastMCP
from core.domain import Order

mcp = FastMCP(name="order-store")

@mcp.tool
def get_order(order_id: str) -> Order | None:
    """Fetch a single order by id, or None if not found."""
    ...
```

FastMCP introspects the signature + the Pydantic return type + the docstring and
**auto-generates the tool's JSON Schema** (inputs, output shape, descriptions). The
agent/client sees a fully typed, self-describing tool with zero hand-written schema.
Consequence: our server files are *almost pure business logic* (SQL + domain
mapping), which is exactly what you want in a teaching artifact.

### 2.2 Pydantic in and out — including nested models as inputs

```python
@mcp.tool
def evaluate_policy(order: Order, return_request: ReturnRequest) -> PolicyEvaluation:
    ...
```

`Order` and `ReturnRequest` are **nested Pydantic models passed as arguments**. Over
the wire they arrive as JSON dicts; FastMCP rebuilds them into the typed models from
the hints *before your function runs*. Your tool body never touches raw JSON.

### 2.3 Transport is decoupled from tool logic

The same `mcp` object can be served three ways — you choose at the edge, the tools
don't change:

```python
mcp.run()                    # stdio  (client spawns server as a subprocess)
mcp.run(transport="http")    # HTTP   (networked service)
Client(mcp)                  # in-memory (no process boundary; full protocol still runs)
```

This is why our Day-5 cloud move is a **one-line transport change**. The decoupling
is the architecturally important property, more than any single convenience.

### 2.4 The client + runtime capability discovery

```python
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

client = Client(StdioTransport(command="python", args=["-m", "order_store.main"]))

async with client:
    tools = await client.list_tools()               # dynamic discovery
    result = await client.call_tool("get_order", {"order_id": "ORD-00001"})
    order = result.structured_content               # raw JSON dict (see §4.2)
```

`list_tools()` is genuine capability discovery — an agent can enumerate what a server
offers **at runtime**. That's the heart of MCP as a *dynamic* tool interface (vs.
hard-wiring function calls). Our server tests assert the tool names come back from
`list_tools()`, proving they're real MCP tools, not just Python functions.

### 2.5 In-memory transport for tests

`Client(mcp)` runs the **full protocol** (schema + (de)serialization) with **no
subprocess and no network**. Ideal for fast, deterministic tests that still exercise
the real MCP path. We use it in both server test suites.

### 2.6 Session persistence (`keep_alive`)

stdio transports reuse the same subprocess across client contexts by default
(`keep_alive=True`). This is the hook behind our performance fix (§5).

---

## 3. Transports — the trade-off table

| Transport | "Real" separate process? | Speed (local) | Ops complexity | Best for | Our use |
|---|---|---|---|---|---|
| **stdio (subprocess)** | ✅ yes — child process, JSON-RPC over stdin/stdout | Fast (after 1 handshake) | Low — no ports/network | Local agents launching local tool servers; dev; desktop MCP clients | **LangGraph client → both servers** |
| **in-memory** `Client(mcp)` | ❌ no process boundary | Fastest | None | Unit/integration tests; embedding a server in the same process | **Server test suites** |
| **HTTP / streamable-http** | ✅ yes — networked service on a port | Network-bound | Higher — ports, lifecycle, auth, TLS | Deployed/remote servers; cross-host; cloud | Planned for Day-5 cloud deploy |

**Why we chose subprocess stdio for the client** (Day-4 checkpoint decision):
- It genuinely runs "two MCP servers" — the honest claim and closest to how
  real MCP clients (e.g. desktop apps) launch local servers.
- Transport swaps to HTTP in one line on deploy days.
- Spawning with `sys.executable -m <pkg>.main` makes the child use *this* venv (where
  the server packages are installed editable), so the spawn is cwd-independent and CI
  needs only one venv per job.

**What we gave up:** more moving parts than in-memory (process lifecycle + a sync/async
bridge), and it's slower than in-memory if you re-handshake per call (we don't — see §5).

---

## 4. Gotchas the docs gloss over (the parts that cost real time)

### 4.1 The `@mcp.tool` decorator returns the *plain function* (on 3.x)

On FastMCP 3.x, `@mcp.tool` **registers** the tool as a side effect but hands back the
**original callable**. So one tool can call another in-process just by calling it —
no protocol round-trip:

```python
@mcp.tool
def check_return_window(order_date, request_date, category) -> WindowResult:
    policy = get_policy(category)     # get_policy is still a plain function here
    ...
```

⚠️ On *some other* FastMCP versions the decorator returns a `Tool` wrapper and you'd
call the underlying function via `get_policy.fn(...)`. **This version-sensitivity is a
trap.** Pin your version and verify the decorator's return contract; don't assume.

### 4.2 The `{"result": ...}` output envelope

MCP structured output wants a JSON **object** at the top level. So:

| Tool return type | `result.structured_content` shape |
|---|---|
| A plain object, e.g. `RefundResult` | the object's dict **directly** — `{"refund_id": ..., ...}` |
| An Optional/union, e.g. `Order \| None` | **wrapped**: `{"result": {...}}` or `{"result": None}` |

A nullable/union isn't a bare object, so FastMCP wraps it under a single `result` key.
Our client unwraps `["result"]` for the Optional-returning tools and uses the dict
directly for object-returning tools. If you don't know this, `None`-returns and unions
look broken.

### 4.3 `.data` vs `.structured_content`

`result.data` deserializes to a **dynamically generated model type** (`Root`), which
our own `core` Pydantic model's `model_validate` *rejects* (different class). So we
deliberately read `result.structured_content` (the raw dict) and **re-validate into our
own types**. Rule of thumb: if you want to control the exact type on the client side,
take the raw structured content, not the framework's reconstructed object.

### 4.4 Async-only client + a `__del__` that touches the event loop

The client API is async. `StdioTransport.__del__` signals an anyio event on the loop
during garbage collection at interpreter shutdown. If you **close** the event loop in
your own shutdown, that GC step raises a noisy `RuntimeError: Event loop is closed`.
**Fix:** exit the sessions (which kills the subprocesses) but *don't* close the loop —
let the interpreter reclaim it. Quiet shutdown.

### 4.5 `run_until_complete` / `asyncio.run` and running loops

`asyncio.run()` and `loop.run_until_complete()` must **not** be called from a thread
that already has a running event loop. Our sync bridge is safe because LangGraph's
synchronous `.invoke` path runs nodes with **no** active loop. An async caller would
need a different entry point (await the client directly).

---

## 5. The one genuinely non-trivial pattern: sync → async without a handshake per call

The core tension: **our agent code is synchronous** (LangGraph nodes call
`data.get_order(...)`) but **the MCP client is async**.

**Naive approach (slow):** wrap each call in `asyncio.run(...)`.
- Creates and tears down a fresh event loop every call, and
- re-enters `async with client:` every call → **re-runs the MCP `initialize`
  handshake** every call.
- ~300 handshakes across our 60-request batch → **~5 minutes** (test suite 321s).

**What we did (fast):** keep **one persistent session per server** on a **single reused
event loop**; open each session once, reuse for every call.
- Handshake paid **once per server**.
- 60-request run: **~8 seconds**. Test suite: **321s → 7s**.

Sketch (see `mcp_client.py` for the fully-commented version):

```python
_loop = asyncio.new_event_loop()
_session_open = False

def _ensure_sessions():
    global _session_open
    if _session_open: return
    _loop.run_until_complete(_order_client.__aenter__())   # 1 handshake
    _loop.run_until_complete(_policy_client.__aenter__())
    _session_open = True

def _call(client, tool, arguments):
    _ensure_sessions()
    async def _run():
        return (await client.call_tool(tool, arguments)).structured_content
    return _loop.run_until_complete(_run())

def shutdown():
    # exit sessions (kills subprocesses); do NOT close the loop (see §4.4)
    ...
```

> **Reusable lesson:** whenever you put an async protocol client behind a sync
> interface, **the session lifecycle is where the performance lives.** Open once,
> reuse, tear down deliberately.

Alternatives we considered for the bridge: a **background-thread event loop** (works,
but adds threading complexity we didn't need since the caller has no running loop) and
`asyncio.run` per call (correct but slow). The single-persistent-loop approach was the
simplest thing that was also fast.

---

## 6. FastMCP vs. the low-level `mcp` SDK — trade-offs

| Dimension | FastMCP | Low-level `mcp` SDK |
|---|---|---|
| Boilerplate | Minimal — decorate a function | High — wire request/response types, schemas |
| Schema | Auto from type hints + docstring | You write/maintain JSON Schema |
| Pydantic in/out | First-class | Manual (de)serialization |
| Control over protocol details | Less (opinionated) | Full |
| Version churn | Faster-moving; API can shift (see §4.1) | More stable, lower-level |
| Teaching clarity | High (reads as business logic) | Low (protocol noise) |
| Right when… | You want idiomatic tools fast | You need custom protocol behavior or minimal deps |

For this project FastMCP is the clear pick: we want the servers to read as *what the
tool does*, and we don't need custom protocol behavior. The cost we accept is
**version-sensitivity** — the decorator-return and envelope quirks above are
version-specific, so we pin (`fastmcp>=2.3`, running 3.4.5) and document them inline.

---

## 7. Trade-offs of *our specific* design choices (Day-4)

| Choice | Benefit | Cost / risk | Where recorded |
|---|---|---|---|
| Two servers split by domain (order vs. policy) | Natural read/write separation; the single refund write is isolated | Two venvs, two processes to manage | DECISIONS: "Two FastMCP servers…" |
| `create_refund` = the only state-changing tool | One place to add auth/audit/idempotency later; deterministic re-runs (no DB mutation now) | No durable write yet — must be hardened before non-synthetic use | DECISIONS: "single write / security boundary" |
| Subprocess stdio transport | Real separate processes; 1-line swap to HTTP; cwd-independent spawn | More moving parts than in-memory; needs the sync/async bridge | DECISIONS: "Subprocess-stdio transport…" |
| One persistent session per server | 5 min → 8 s | Assumes a sync caller with no running loop; deliberate non-close of the loop | DECISIONS + §4.4/§5 |
| Read `structured_content` + re-validate into `core` types | Client always sees our exact Pydantic types (no drift from Day-3 bridge) | Must handle the `{"result": ...}` envelope by hand | §4.2/§4.3 |
| LangGraph venv installs the two server packages | Client can spawn them with `sys.executable`; CI is one venv/job | The app venv is coupled to the server packages being installed | `ci-langgraph.yml`, app `pyproject.toml` |

---

## 8. Not-yet-used MCP capabilities (worth knowing)

MCP is broader than the "tools" we use:

- **Resources** — read-only data the agent can *load* (like GET endpoints / files),
  addressed by URI. We model everything as tools instead; resources would suit static
  policy documents.
- **Prompts** — server-provided, parameterized prompt templates the client can fetch.
- **Sampling** — a server asking the *client's* LLM to complete something mid-tool
  (`ctx.sample(...)`), enabling server-side "call the model" without the server holding
  credentials.
- **Auth** — FastMCP supports transport-level auth (e.g. JWT/OAuth on HTTP). Relevant
  when `create_refund` moves behind a networked server on the cloud days.

We deliberately kept the surface to **six tools, no resources/prompts/sampling** — the
smallest thing that satisfies DESIGN §3 and keeps the cross-framework comparison clean.

---

## 9. Quick reference

```python
# --- SERVER (mcp-servers/order_store/server.py) ---
from fastmcp import FastMCP
mcp = FastMCP(name="order-store")

@mcp.tool
def get_order(order_id: str) -> Order | None:
    """Docstring becomes the tool description."""
    ...

# entry point (main.py): serve over stdio
mcp.run()                       # or mcp.run(transport="http") on deploy days

# --- CLIENT (orchestrations/langgraph_app/mcp_client.py) ---
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

client = Client(StdioTransport(command=sys.executable, args=["-m", "order_store.main"]))
async with client:
    tools  = await client.list_tools()                       # discover
    result = await client.call_tool("get_order", {"order_id": oid})
    raw    = result.structured_content                        # raw dict (see §4.2)
```

**Docs:** FastMCP <https://gofastmcp.com/> · transports
<https://gofastmcp.com/clients/transports> · MCP spec <https://modelcontextprotocol.io/>
