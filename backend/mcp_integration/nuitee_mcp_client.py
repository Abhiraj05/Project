"""Nuitee MCP client factory and compatibility tool-call entry point."""

from fastmcp import Client

from mcp_integration.clients import NUITEE_SERVER, create_mcp_client


def _create_client() -> Client:
    """Create an authenticated Streamable HTTP client for Nuitee MCP."""
    return create_mcp_client(NUITEE_SERVER)


async def call_nuitee_tool(name: str, arguments: dict):
    """Call a discovered Nuitee MCP tool through the shared guarded runtime."""
    from mcp_integration.runtime import mcp_runtime

    return await mcp_runtime.call_tool(f"nuitee__{name}", arguments)
