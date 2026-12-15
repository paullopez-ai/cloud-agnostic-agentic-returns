# ============================================================================
# orchestrations/langgraph_app/__init__.py — marks this directory as the
# `langgraph_app` import package.
# ----------------------------------------------------------------------------
# Kept empty on purpose. The package-dir mapping in pyproject.toml aliases this
# folder to the import name `langgraph_app`, so `from langgraph_app import graph`
# and `python -m langgraph_app.main` resolve here. We do NOT re-export anything
# at package import time (unlike core/__init__.py) because importing graph.py
# would pull in LangGraph eagerly — fine at runtime, but needless for callers who
# only want, say, the MCP client. Import submodules explicitly where needed.
# ============================================================================
