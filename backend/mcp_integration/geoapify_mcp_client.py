"""Geoapify MCP client factory and compatibility tool-call entry point."""

from fastmcp import Client

from mcp_integration.clients import GEOAPIFY_SERVER, create_mcp_client


def _create_client() -> Client:
    """Create an authenticated Streamable HTTP client for Geoapify MCP."""
    return create_mcp_client(GEOAPIFY_SERVER)


async def call_geoapify_tool(name: str, arguments: dict):
    """Call a discovered Geoapify MCP tool through the shared guarded runtime."""
    from mcp_integration.runtime import mcp_runtime

    return await mcp_runtime.call_tool(f"geoapify__{name}", arguments)
