# ============================================================================
# orchestrations/strands_app/__init__.py — marks this directory as the
# `strands_app` import package.
# ----------------------------------------------------------------------------
# Kept empty on purpose (mirrors langgraph_app/__init__.py). The package-dir
# mapping in pyproject.toml aliases this folder to the import name
# `strands_app`. We do NOT re-export anything here so importing, say, just
# `mcp_client` doesn't eagerly pull in the strands SDK via agent.py.
# ============================================================================
