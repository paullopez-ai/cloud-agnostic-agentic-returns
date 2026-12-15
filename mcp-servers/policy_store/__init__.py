# ============================================================================
# mcp-servers/policy_store/__init__.py — marks this directory as the `policy_store`
# import package.
# ----------------------------------------------------------------------------
# Kept empty on purpose. The package-dir mapping in pyproject.toml aliases this
# folder to the import name `policy_store`, so `from policy_store.server import mcp`
# and `python -m policy_store.main` resolve here. We do NOT import server.py at
# package-import time so importing the package has no side effects — import the
# submodule explicitly where needed.
# ============================================================================
