"""Entry point for the CrewAI orchestration of the Returns & Refunds agent.

Launched by ``python -m crewai_app.main``. Intentional stub until the CrewAI
build day. Implements the SAME state machine as every other orchestration (see
design/DESIGN.md); only the framework differs.

WHAT WILL LIVE HERE (later):
    - Define a CrewAI "crew" whose tasks map to the DESIGN.md state machine.
    - Call ``returns-core`` for logic; reach data via the MCP servers only.

Docs: https://docs.crewai.com/
"""


def main() -> None:
    """Start the CrewAI crew. Stub until the CrewAI build day."""
    raise NotImplementedError("CrewAI orchestration not built yet — contributions welcome.")


if __name__ == "__main__":  # runs only on direct execution, not on import
    main()
