"""Agno-powered natural-language tests that exercise the MCP server itself.

Default turns connect to a fresh in-memory FastMCP server. The Cursor-path
helper spawns ``just-prs-mcp stdio`` so job polling and native isolation match
a real MCP client. It deliberately does not wrap :mod:`just_prs` functions
directly: human-query tests must validate the registered tool schemas,
annotations, and handlers.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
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


def stdio_mcp_argv() -> list[str]:
    """Argv that starts this server the way Cursor does (stdio)."""
    script = Path(sys.executable).parent / "just-prs-mcp"
    if script.is_file():
        return [str(script), "stdio"]
    found = shutil.which("just-prs-mcp")
    if found:
        return [found, "stdio"]
    return [sys.executable, "-c", "from just_prs_mcp.server import app; app(['stdio'])"]


def stdio_mcp_command() -> str:
    """Shell form of :func:`stdio_mcp_argv` (for logs and assertions)."""
    return shlex.join(stdio_mcp_argv())


def stdio_mcp_server_params(settings: Settings) -> Any:
    """Agno/MCP stdio parameters for a Cursor-like child process."""
    from mcp import StdioServerParameters
    from mcp.client.stdio import get_default_environment

    argv = stdio_mcp_argv()
    return StdioServerParameters(
        command=argv[0],
        args=argv[1:],
        env={**get_default_environment(), **stdio_mcp_env(settings)},
    )


def stdio_mcp_env(settings: Settings) -> dict[str, str]:
    """Env for a Cursor-like stdio child (isolation on, jobs return immediately)."""
    env: dict[str, str] = {
        "PRS_MCP_MODE": settings.mode,
        "PRS_MCP_ISOLATE_NATIVE_SCORING": ("true" if settings.isolate_native_scoring else "false"),
        "PRS_MCP_JOB_GRACE_SECONDS": str(settings.job_grace_seconds),
    }
    if settings.cache_dir:
        env["PRS_MCP_CACHE_DIR"] = settings.cache_dir
        env["PRS_CACHE_DIR"] = settings.cache_dir
    if settings.log_file:
        env["PRS_MCP_LOG_FILE"] = settings.log_file
    return env


def create_agent(
    settings: Settings,
    mcp_tools: Any,
    *,
    tool_call_limit: int = 40,
) -> Any:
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
            "Pass raw VCF paths directly in samples. Never call normalize_vcf as "
            "a prerequisite for scoring; it is only an optional reuse optimization. "
            "If list_genomes already exposes a normalized Parquet, use that cached path.",
            "Then call compare_genomes / build_prs_prompt / plot_trait_panel on "
            "the returned result_paths list. Never pass a singular result_path. "
            "When a done by-trait job has 2+ result_paths, you MUST call "
            "compare_genomes(result_paths=...) before saying who is higher. "
            "Do not treat include_prompt, html_link, or the raw job result as a "
            "substitute for that comparison tool.",
            "When compute_prs_by_trait or plot_trait_panel returns html_link, "
            "your reply MUST include that exact target as a markdown link and tell "
            "the user to open the interactive report. Do not skip the link or merely "
            "say the report was written. Never fetch or paste the HTML.",
            "compute_prs_by_trait, compute_prs_batch, normalize_vcf, and "
            "download_sample_genome return a PRSJob. If status is queued or running, "
            "poll prs_job_status(job_id, wait_seconds=25) until done or failed. "
            "Do not start a second identical compute; the server reuses the job. "
            "When done, read html_link and result.",
            "When a write-up is requested, call build_prs_prompt(result_paths=...) "
            "and follow that prompt. Compare people by median in-scope percentile; "
            "check trait directionality before saying who wins.",
        ],
        markdown=True,
        tool_call_limit=tool_call_limit,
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


async def run_agent_turn_stdio_async(query: str, settings: Settings | None = None) -> AgentTurn:
    """Run a query through Agno against a real ``just-prs-mcp stdio`` child.

    This is the Cursor path: a separate MCP process, native isolation on, and
    long tools returning a ``PRSJob`` that the agent must poll.
    """
    from agno.tools.mcp import MCPTools

    resolved_settings = settings or Settings()
    timeout_seconds = max(60, int(resolved_settings.agent_timeout))
    async with MCPTools(
        server_params=stdio_mcp_server_params(resolved_settings),
        transport="stdio",
        timeout_seconds=timeout_seconds,
    ) as mcp_tools:
        response = await create_agent(
            resolved_settings,
            mcp_tools,
            tool_call_limit=80,
        ).arun(query)
    return agent_turn_from_response(response)


def run_agent_turn_stdio(query: str, settings: Settings | None = None) -> AgentTurn:
    """Synchronously run :func:`run_agent_turn_stdio_async`."""
    return asyncio.run(run_agent_turn_stdio_async(query, settings))
