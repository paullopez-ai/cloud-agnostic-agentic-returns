# ============================================================================
# mcp-servers/order_store/__init__.py — marks this directory as the `order_store`
# import package.
# ----------------------------------------------------------------------------
# Kept empty on purpose. The package-dir mapping in pyproject.toml aliases this
# folder to the import name `order_store`, so `from order_store.server import mcp`
# and `python -m order_store.main` resolve here. We do NOT import server.py at
# package-import time so that merely importing the package doesn't construct the
# FastMCP server as a side effect — import the submodule explicitly where needed.
# ============================================================================
