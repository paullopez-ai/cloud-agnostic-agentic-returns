# CLAUDE.md — cloud-agnostic-agentic-returns

Guidance for AI coding assistants (and humans) working in this repo.

## Project
Retail Returns & Refunds Resolution Agent. One use case, multiple orchestration frameworks
(LangGraph, Strands, Google ADK; CrewAI and AutoGen stubbed), three hyperscaler deployments
(Azure, AWS, GCP), two shared MCP servers. All data is synthetic. All code is Python.

Architecture and the decision record: `design/DESIGN.md` and `DECISIONS.md`.
Per-cloud setup: `deploy/azure/README.md`, `deploy/aws/README.md`, `deploy/gcp/README.md`.

## Code commenting standard (always on)
Write for an engineer who inherits this code, wasn't there for any decision, and has to justify
what they inherited. Comment every file you create or edit (Python, shell, Dockerfile, YAML/CI,
TOML, Bicep) generously:
- a file-level header block
- the *why* behind non-obvious choices
- the business consequence wherever code decides that money moves, a human is pulled in, or
  cost is incurred
- an explicit note wherever a governed constraint (below) is being relied on
- URLs to official docs for any library, tool or service
- docstrings on public functions

Keep comments truthful, and update them when the code changes.

## Architecture constraints (record a DECISIONS.md entry before changing any of these)
- `core/` has zero imports from any cloud SDK or orchestration framework.
- `core/providers.py` is the only place cloud/LLM SDK imports are allowed in core, and they're
  imported lazily.
- Each orchestration and MCP server installs into its own virtualenv via `uv`.
- Dockerfiles always use the repo root as build context.
- Secrets come from each cloud's secret manager or managed identity only, never from env files
  or source.

## Routing thresholds (locked — change requires a DECISIONS.md entry)
- fraud score > 0.70 → force human review regardless of confidence (checked first)
- confidence >= 0.85 → auto-approve
- 0.60 <= confidence < 0.85 → human review
- confidence < 0.60 → deny

## Provider abstraction
Every orchestration uses the same `core/providers.py` interface. Switching LLM/cloud providers
is a config change (env vars), not a code change.

## MCP servers
Both MCP servers (`order-store`, `policy-store`) are shared by every orchestration. Never
duplicate tool logic inside an orchestration. Always go through MCP.

## Decision record
Record significant architecture decisions, third-party integrations, data-model changes and
security boundaries in `DECISIONS.md`, using the existing entry format: What Was Built,
Why This Approach, Alternatives Considered, Blast Radius, Plain-Language Summary.
