"""Build authenticated Streamable HTTP clients for configured travel MCP servers."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from mcp_integration.config import settings

load_dotenv()


@dataclass(frozen=True)
class MCPServerConfig:
    """Describe one remote MCP endpoint and its private environment credentials."""

    name: str
    url_env: str
    key_env: str
    header_name: str
    allowed_tools: frozenset[str] | None = None


IGNAV_SERVER = MCPServerConfig(
    name="ignav",
    url_env="IGNAV_MCP_URL",
    key_env="IGNAV_API_KEY",
    header_name="X-Api-Key",
    allowed_tools=frozenset({"search_airports", "search_flights", "search_hotels", "search_restaurants"}),
)
NUITEE_SERVER = MCPServerConfig(
    name="nuitee",
    url_env="NUITEE_MCP_URL",
    key_env="NUITEE_API_KEY",
    header_name="X-API-Key",
)
GEOAPIFY_SERVER = MCPServerConfig(
    name="geoapify",
    url_env="GEOAPIFY_MCP_URL",
    key_env="GEOAPIFY_API_KEY",
    header_name="x-api-key",
)
MCP_SERVERS = (IGNAV_SERVER, NUITEE_SERVER, GEOAPIFY_SERVER)


def configured_servers() -> tuple[MCPServerConfig, ...]:
    """Return remote MCP servers with both endpoint and credential configured."""
    return tuple(
        server
        for server in MCP_SERVERS
        if os.getenv(server.url_env) and os.getenv(server.key_env)
    )


def create_mcp_client(server: MCPServerConfig) -> Client:
    """Create a time-bounded MCP client without exposing credentials in logs."""
    server_url = os.getenv(server.url_env)
    api_key = os.getenv(server.key_env)
    if not server_url or not api_key:
        raise RuntimeError(f"{server.url_env} and {server.key_env} must be configured")

    transport = StreamableHttpTransport(
        url=server_url,
        headers={server.header_name: api_key},
    )
    return Client(
        transport,
        timeout=settings.tool_timeout,
        init_timeout=min(settings.tool_timeout, 15.0),
    )
