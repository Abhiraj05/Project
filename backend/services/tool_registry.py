from langchain_core.tools import BaseTool

from mcp_integration.runtime import mcp_runtime


async def get_all_tools() -> list[BaseTool]:
    """Return cached, guarded read-only tools from available travel MCP servers."""
    return await mcp_runtime.get_tools()
