"""Manual compatibility entry point for MCP tool discovery."""

import asyncio

from mcp_integration.runtime import mcp_runtime


async def main() -> None:
    try:
        tools = await mcp_runtime.get_tools()
        for tool in tools:
            print(f"Tool Name: {tool.name}")
            print(f"Description: {tool.description}")
            print(f"Input Schema: {tool.args_schema}")
            print("-" * 50)
    finally:
        await mcp_runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
