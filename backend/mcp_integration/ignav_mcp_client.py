from fastmcp import Client

from mcp_integration.clients import IGNAV_SERVER, create_mcp_client


def _create_client() -> Client:
    return create_mcp_client(IGNAV_SERVER)


async def call_ignav_tool(name: str, arguments: dict):
    """Compatibility entry point; all provider calls use the shared MCP runtime."""
    from mcp_integration.runtime import mcp_runtime

    return await mcp_runtime.call_tool(f"ignav__{name}", arguments)
