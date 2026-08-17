"""Stateless analysis tools: pure logic, no network — safe in CI."""

from __future__ import annotations


async def test_assess_quality_high(essentials_client):
    result = await essentials_client.call_tool(
        "assess_quality", {"match_rate": 0.98, "auroc": 0.80, "percentile": 95.0}
    )
    assert result.data.quality_label
    assert result.data.summary


async def test_assess_quality_low_match(essentials_client):
    """A poor match rate should not classify as the top quality tier."""
    high = await essentials_client.call_tool("assess_quality", {"match_rate": 0.99, "auroc": 0.85})
    low = await essentials_client.call_tool("assess_quality", {"match_rate": 0.10, "auroc": 0.85})
    assert low.data.quality_label != high.data.quality_label


async def test_assess_quality_minimal_args(essentials_client):
    """auroc/percentile are optional."""
    result = await essentials_client.call_tool("assess_quality", {"match_rate": 0.9})
    assert isinstance(result.data.quality_label, str)


async def test_panels_resource(essentials_client):
    resources = {str(r.uri) for r in await essentials_client.list_resources()}
    assert "resource://prs/panels" in resources


async def test_genomes_resource_listed(essentials_client):
    resources = {str(r.uri) for r in await essentials_client.list_resources()}
    assert "resource://prs/genomes" in resources


async def test_genomes_resource_mirrors_list_genomes(tmp_path):
    """The genomes resource returns the same inventory (JSON) as list_genomes."""
    import json

    from fastmcp.client import Client
    from mcp.types import TextResourceContents

    from just_prs_mcp.server import build_server
    from just_prs_mcp.settings import Settings

    samples_dir = tmp_path / "samples"
    samples_dir.mkdir()
    (samples_dir / "antonkulaga.vcf").write_bytes(b"fake vcf content")

    settings = Settings(cache_dir=str(tmp_path))
    server = build_server(mode="essentials", settings=settings)
    async with Client(transport=server) as client:
        tool_cat = (await client.call_tool("list_genomes", {})).data
        res = await client.read_resource("resource://prs/genomes")
        assert isinstance(res[0], TextResourceContents)
        payload = json.loads(res[0].text)

    assert payload["cache_dir"] == str(tmp_path)
    assert [e["path"] for e in payload["downloaded"]] == [e.path for e in tool_cat.downloaded]
    assert payload["downloaded"][0]["filename"] == "antonkulaga.vcf"
    assert payload["downloaded"][0]["sample_alias"] == "anton"


def test_stdio_mcp_command_starts_this_server():
    """Cursor-path helper must launch the local just-prs-mcp stdio entrypoint."""
    from just_prs_mcp.agent import stdio_mcp_argv, stdio_mcp_command

    argv = stdio_mcp_argv()
    assert argv[-1] == "stdio"
    assert "just-prs-mcp" in argv[0]
    assert "stdio" in stdio_mcp_command()


def test_stdio_mcp_env_matches_cursor_isolation(tmp_path):
    """The stdio child must isolate native scoring and return jobs immediately."""
    from just_prs_mcp.agent import stdio_mcp_env
    from just_prs_mcp.settings import Settings

    cache_dir = str(tmp_path)
    env = stdio_mcp_env(
        Settings(
            isolate_native_scoring=True,
            job_grace_seconds=0.0,
            cache_dir=cache_dir,
            log_file="off",
        )
    )
    assert env["PRS_MCP_ISOLATE_NATIVE_SCORING"] == "true"
    assert env["PRS_MCP_JOB_GRACE_SECONDS"] == "0.0"
    assert env["PRS_MCP_CACHE_DIR"] == cache_dir
    assert env["PRS_CACHE_DIR"] == cache_dir
    assert env["PRS_MCP_LOG_FILE"] == "off"


async def test_agno_mcp_tools_connect_over_stdio():
    """Agno can attach to a real stdio server the same way Cursor does."""
    from agno.tools.mcp import MCPTools

    from just_prs_mcp.agent import stdio_mcp_server_params
    from just_prs_mcp.settings import Settings

    settings = Settings(
        isolate_native_scoring=True,
        job_grace_seconds=0.0,
        log_file="off",
    )
    async with MCPTools(
        server_params=stdio_mcp_server_params(settings),
        transport="stdio",
        timeout_seconds=30,
    ) as mcp_tools:
        names = set(mcp_tools.functions)
    assert {"compute_prs_by_trait", "prs_job_status", "compare_genomes"} <= names


async def test_agno_mcp_tools_connect_to_in_memory_server():
    """Agno discovers the actual FastMCP tool surface without starting a subprocess."""
    from agno.tools.mcp import MCPTools
    from fastmcp.client.transports import FastMCPTransport

    from just_prs_mcp.server import build_server
    from just_prs_mcp.settings import Settings

    transport = FastMCPTransport(build_server(mode="essentials", settings=Settings(log_file="off")))
    async with transport.connect_session() as session, MCPTools(session=session) as mcp_tools:
        assert {
            "search_scores",
            "compute_prs",
            "plot_trait_panel",
            "build_prs_prompt",
            "compare_genomes",
        } <= set(mcp_tools.functions)


def test_agent_turn_from_response_extracts_tool_calls():
    """Pure parser for Agno RunOutput — no LLM, no network."""
    from types import SimpleNamespace

    from just_prs_mcp.agent import agent_turn_from_response

    response = SimpleNamespace(
        content="Anton is higher on the median usable models.",
        tools=[
            SimpleNamespace(
                tool_name="compute_prs_by_trait",
                tool_args={"samples": ["Anton=/tmp/a.parquet", "Livia=/tmp/b.parquet"]},
            ),
            SimpleNamespace(
                tool_name="compare_genomes",
                tool_args={"result_paths": ["/tmp/a.json", "/tmp/b.json"]},
            ),
        ],
    )
    turn = agent_turn_from_response(response)
    assert "median" in turn.content
    assert turn.tool_names == ["compute_prs_by_trait", "compare_genomes"]
    assert turn.tool_calls[0][1]["samples"][0].startswith("Anton=")
