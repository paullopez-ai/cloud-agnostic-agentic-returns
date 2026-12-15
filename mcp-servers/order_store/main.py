"""Entry point for the order-store MCP server.

Launched by ``python -m order_store.main`` (folder uses an underscore so it is a
valid, importable Python module name — the Docker image tag stays "order-store").
The three tools it serves are defined in ``order_store.server``; this module just
starts the server's stdio transport so an MCP client can spawn and talk to it.

TOOLS (see design/DESIGN.md §3a):
    - get_order(order_id)                  -> Order | None
    - get_customer_history(customer_id)    -> CustomerHistory | None   (fraud inputs)
    - create_refund(order_id, amount, ...)  -> RefundResult            (the only write)

MCP docs: https://modelcontextprotocol.io/   ·   FastMCP: https://gofastmcp.com/
"""
from __future__ import annotations

from order_store.server import mcp


def main() -> None:
    """Start the order-store MCP server over stdio (the default transport).

    `mcp.run()` blocks, serving tool calls until the client disconnects. stdio is
    how a local MCP client launches a server as a subprocess and exchanges
    JSON-RPC over stdin/stdout — no ports, no network. Pass e.g.
    `transport="http"` here on a deployment day to serve over HTTP instead.
    """
    mcp.run()


if __name__ == "__main__":  # runs only on direct execution, not on import
    main()
