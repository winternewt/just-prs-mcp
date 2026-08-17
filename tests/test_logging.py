"""File-log path resolution and tool-call crash lines (no network)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastmcp import FastMCP
from fastmcp.client import Client

from just_prs_mcp.logging_setup import (
    ScoringWorkloadMiddleware,
    resolve_log_file,
    setup_logging,
)
from just_prs_mcp.server import build_server
from just_prs_mcp.settings import Settings


def test_resolve_log_file_default_under_cache(tmp_path: Path) -> None:
    settings = Settings(cache_dir=str(tmp_path), log_file=None)
    assert resolve_log_file(settings) == tmp_path / "logs" / "mcp.log"


def test_resolve_log_file_can_be_disabled() -> None:
    assert resolve_log_file(Settings(log_file="off")) is None
    assert resolve_log_file(Settings(log_file="-")) is None


def test_resolve_log_file_explicit_path(tmp_path: Path) -> None:
    target = tmp_path / "custom.log"
    assert resolve_log_file(Settings(log_file=str(target))) == target


def test_setup_logging_writes_file(tmp_path: Path) -> None:
    log_path = tmp_path / "mcp.log"
    settings = Settings(log_file=str(log_path), log_level="INFO")
    logger = setup_logging(settings)
    logger.info("hello from test")
    for handler in logger.handlers:
        handler.flush()
    text = log_path.read_text(encoding="utf-8")
    assert "hello from test" in text
    assert "file log:" in text


def test_module_mcp_is_lazy() -> None:
    import just_prs_mcp.server as server_mod

    assert server_mod._mcp is None
    discovered = server_mod.mcp
    assert discovered.name.startswith("just-prs MCP")


async def test_tool_middleware_logs_start_and_done(tmp_path: Path) -> None:
    log_path = tmp_path / "tools.log"
    settings = Settings(log_file=str(log_path), log_level="INFO")
    server = build_server(mode="essentials", settings=settings)
    async with Client(transport=server) as client:
        await client.call_tool("assess_quality", {"match_rate": 0.9})
    text = log_path.read_text(encoding="utf-8")
    assert "tool start assess_quality" in text
    assert "tool done assess_quality" in text


async def test_native_workloads_are_serialized() -> None:
    server = FastMCP(middleware=[ScoringWorkloadMiddleware(max_concurrent=1)])
    active = 0
    max_active = 0

    @server.tool(name="compute_prs")
    async def fake_compute(marker: str) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return marker

    async with Client(transport=server) as first, Client(transport=server) as second:
        results = await asyncio.gather(
            first.call_tool("compute_prs", {"marker": "one"}),
            second.call_tool("compute_prs", {"marker": "two"}),
        )

    assert [result.data for result in results] == ["one", "two"]
    assert max_active == 1


async def test_duplicate_inflight_workload_is_rejected() -> None:
    server = FastMCP(middleware=[ScoringWorkloadMiddleware(max_concurrent=1)])
    started = asyncio.Event()
    release = asyncio.Event()

    @server.tool(name="compute_prs")
    async def fake_compute(pgs_id: str) -> str:
        started.set()
        await release.wait()
        return pgs_id

    async with Client(transport=server) as first, Client(transport=server) as second:
        original = asyncio.create_task(first.call_tool("compute_prs", {"pgs_id": "PGS000001"}))
        await asyncio.wait_for(started.wait(), timeout=1)
        with pytest.raises(Exception, match="already running"):
            await second.call_tool("compute_prs", {"pgs_id": "PGS000001"})
        release.set()
        result = await original

    assert result.data == "PGS000001"
