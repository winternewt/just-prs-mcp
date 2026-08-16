"""Agno-powered natural-language tests that exercise the MCP server itself.

The agent connects to a fresh in-memory FastMCP server through the MCP protocol.
It deliberately does not wrap :mod:`just_prs` functions directly: human-query
tests must validate the registered tool schemas, annotations, and handlers.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any

from just_prs_mcp.settings import Settings


@dataclass(frozen=True)
class AgentTurn:
    """One natural-language turn against the in-memory MCP server."""

    content: str
    tool_names: list[str] = field(default_factory=list)
    tool_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


def agent_turn_from_response(response: Any) -> AgentTurn:
    """Extract the reply text and MCP tool calls from an Agno ``RunOutput``."""
    if hasattr(response, "get_content_as_string"):
        content = response.get_content_as_string()
    else:
        content = str(getattr(response, "content", response) or "")
    calls: list[tuple[str, dict[str, Any]]] = []
    for execution in getattr(response, "tools", None) or []:
        name = str(getattr(execution, "tool_name", "") or "")
        args = getattr(execution, "tool_args", None) or {}
        if not isinstance(args, dict):
            args = {}
        calls.append((name, args))
    return AgentTurn(
        content=content,
        tool_names=[name for name, _args in calls],
        tool_calls=calls,
    )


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
            "Always pass genomes as a samples list to compute_prs_by_trait "
            "(one genome is a one-element list). Never pass vcf_path or "
            "genotypes_path to that tool.",
            "Then call compare_genomes / build_prs_prompt / plot_trait_panel on "
            "the returned result_paths list. Never pass a singular result_path.",
            "When compute_prs_by_trait or plot_trait_panel returns html_url, "
            "your reply MUST include that exact URL as a markdown link and tell "
            "the user to open it. Do not skip the link. Do not say the report "
            "was written without quoting the URL. If only html_path is set "
            "(stdio), tell the user to open that file. Never paste the HTML.",
            "When a write-up is requested, call build_prs_prompt(result_paths=...) "
            "and follow that prompt. Compare people by median in-scope percentile; "
            "check trait directionality before saying who wins.",
        ],
        markdown=True,
        tool_call_limit=40,
    )


async def run_agent_turn_async(query: str, settings: Settings | None = None) -> AgentTurn:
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
    return agent_turn_from_response(response)


async def run_agent_query_async(query: str, settings: Settings | None = None) -> str:
    """Run a natural-language query and return only the reply text."""
    return (await run_agent_turn_async(query, settings)).content


def run_agent_turn(query: str, settings: Settings | None = None) -> AgentTurn:
    """Synchronously run :func:`run_agent_turn_async` for pytest integration tests."""
    return asyncio.run(run_agent_turn_async(query, settings))


def run_agent_query(query: str, settings: Settings | None = None) -> str:
    """Synchronously run :func:`run_agent_query_async` for pytest integration tests."""
    return run_agent_turn(query, settings).content
