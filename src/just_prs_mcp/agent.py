"""Agno-powered natural-language tests that exercise the MCP server itself.

The agent connects to a fresh in-memory FastMCP server through the MCP protocol.
It deliberately does not wrap :mod:`just_prs` functions directly: human-query
tests must validate the registered tool schemas, annotations, and handlers.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from just_prs_mcp.settings import Settings


def _load_agent() -> type[Any]:
    try:
        from agno.agent import Agent
    except ImportError as error:
        raise RuntimeError(
            "The natural-language agent requires dev dependencies. "
            "Install them with `uv sync --dev`."
        ) from error
    return Agent


def _is_gemini_model(model_id: str) -> bool:
    return model_id.lower().startswith("gemini")


def get_agent_api_key(settings: Settings) -> str | None:
    """Return the configured model API key, or ``None`` when absent."""
    explicit = (settings.agent_api_key or "").strip()
    if explicit:
        return explicit
    if _is_gemini_model(settings.agent_model_id):
        return (
            os.getenv("GEMINI_API_KEY", "").strip()
            or os.getenv("GOOGLE_API_KEY", "").strip()
            or None
        )
    return None


def _create_model(settings: Settings, api_key: str) -> Any:
    try:
        if _is_gemini_model(settings.agent_model_id):
            from agno.models.google import Gemini

            return Gemini(
                id=settings.agent_model_id,
                api_key=api_key,
                timeout=settings.agent_timeout,
            )
        from agno.models.openai import OpenAIChat

        return OpenAIChat(
            id=settings.agent_model_id,
            api_key=api_key,
            base_url=settings.agent_base_url or None,
            timeout=settings.agent_timeout,
        )
    except ImportError as error:
        raise RuntimeError(
            "The configured agent model requires missing dev dependencies. "
            "Install them with `uv sync --dev`."
        ) from error


def create_agent(settings: Settings, mcp_tools: Any) -> Any:
    """Create an agent whose tools are the server's MCP tools."""
    api_key = get_agent_api_key(settings)
    if not api_key:
        raise ValueError(
            "Set PRS_MCP_AGENT_API_KEY (an OpenRouter key by default) in .env "
            "or the environment to use the agent."
        )

    agent_cls = _load_agent()
    return agent_cls(
        name="PRS MCP Agent",
        model=_create_model(settings, api_key),
        tools=[mcp_tools],
        instructions=[
            "You are a polygenic risk score (PRS) analysis agent.",
            "Use the available MCP tools to answer questions; never invent tool results.",
            "For PRS results, cite PGS IDs and explain limitations plainly for a citizen "
            "scientist.",
            "When a chart is requested, call plot_trait_panel after obtaining its result_path, "
            "then report that you created a Plotly figure specification.",
        ],
        markdown=True,
        tool_call_limit=30,
    )


async def run_agent_query_async(query: str, settings: Settings | None = None) -> str:
    """Run a natural-language query through an in-memory MCP-connected agent."""
    from agno.tools.mcp import MCPTools
    from fastmcp.client.transports import FastMCPTransport

    from just_prs_mcp.server import build_server

    resolved_settings = settings or Settings()
    server = build_server(mode=resolved_settings.mode, settings=resolved_settings)
    transport = FastMCPTransport(server)
    async with (
        transport.connect_session() as session,
        MCPTools(
            session=session,
            timeout_seconds=int(resolved_settings.agent_timeout),
        ) as mcp_tools,
    ):
        response = await create_agent(resolved_settings, mcp_tools).arun(query)

    if hasattr(response, "get_content_as_string"):
        return response.get_content_as_string()
    return str(getattr(response, "content", response))


def run_agent_query(query: str, settings: Settings | None = None) -> str:
    """Synchronously run :func:`run_agent_query_async` for pytest integration tests."""
    return asyncio.run(run_agent_query_async(query, settings))
