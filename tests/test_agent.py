"""Agentic integration tests — an LLM agent drives MCP tools end-to-end.

Each test fires a natural-language query through Agno's MCP client, connected
to an in-memory just-prs MCP server. This covers registered schemas, tool
annotations, and handlers rather than direct Python wrappers around just-prs.

Requirements:
- ``uv sync --dev`` (installs agno + model backend).
- An OpenRouter API key in ``PRS_MCP_AGENT_API_KEY``. Tests skip when no key is found.
- Network access to the PGS Catalog REST API and (for the heavy tests) Zenodo.

Run:
    uv run pytest tests/test_agent.py -m integration
    uv run pytest tests/test_agent.py -m "integration and slow"
"""

from __future__ import annotations

from typing import Any

import pytest

from just_prs_mcp.agent import get_agent_api_key, run_agent_turn
from just_prs_mcp.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def agent_settings() -> Settings:
    return Settings()


def _require_agent_key(settings: Settings) -> None:
    if get_agent_api_key(settings) is None:
        pytest.skip("Set PRS_MCP_AGENT_API_KEY to run agent integration tests.")


def _args_for(turn: Any, tool_name: str) -> list[dict[str, Any]]:
    return [args for name, args in turn.tool_calls if name == tool_name]


def _require_tools(turn: Any, *names: str) -> None:
    missing = [name for name in names if name not in turn.tool_names]
    assert not missing, f"Agent did not call {missing}; called {turn.tool_names}"


# ------------------------------------------------------------------
# Lightweight tests (catalog/REST only — no genome files needed)
# ------------------------------------------------------------------


def test_agent_searches_traits(agent_settings: Settings) -> None:
    """Agent can discover trait IDs from a natural-language query."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "What PGS Catalog traits are available for intelligence? "
        "List the trait IDs and their labels.",
        agent_settings,
    )

    _require_tools(turn, "search_traits")
    assert "intelligence" in turn.content.lower() or "cognitive" in turn.content.lower()


def test_agent_looks_up_score(agent_settings: Settings) -> None:
    """Agent can retrieve metadata for a specific PGS ID."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "What trait does PGS000001 measure? Give me its name and how many variants it has.",
        agent_settings,
    )

    _require_tools(turn, "score_info")
    assert "PGS000001" in turn.content


def test_agent_lists_available_genomes(agent_settings: Settings) -> None:
    """Agent can report which sample genomes are available."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "What sample genomes are available for PRS analysis? "
        "List their names and whether they are already downloaded.",
        agent_settings,
    )

    _require_tools(turn, "list_genomes")
    lower = turn.content.lower()
    assert "anton" in lower or "livia" in lower


def test_agent_describes_multi_genome_workflow(agent_settings: Settings) -> None:
    """Agent names the list-based tools for a two-person comparison."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "How do I compare Anton and Livia on intelligence with this server? "
        "Name the exact tools and arguments. Do not download or score anything — "
        "just describe the workflow.",
        agent_settings,
    )

    lower = turn.content.lower()
    assert "samples" in lower
    assert "result_paths" in lower
    assert "compute_prs_by_trait" in lower
    assert "compare_genomes" in lower
    assert "build_prs_prompt" in lower


# ------------------------------------------------------------------
# Full end-to-end comparison (requires genome downloads + network)
# ------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.network
def test_agent_compares_intelligence_and_thrombosis(agent_settings: Settings) -> None:
    """Agent compares PRS between two people for two traits via the list APIs.

    Downloads genomes if needed, scores each trait with
    ``compute_prs_by_trait(samples=[...])``, then ``compare_genomes`` on
    ``result_paths``. Subsequent runs reuse the cache.

    Requires network access and may take 10+ minutes on first run (genome
    downloads are ~800 MB total).
    """
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "Compare Anton and Livia on intelligence and on deep vein thrombosis (DVT). "
        "Download and normalize both genomes if needed. For each trait call "
        "compute_prs_by_trait with samples=['Anton=<path>', 'Livia=<path>'] and "
        "interpret=True — do not pass vcf_path. Then call compare_genomes on the "
        "returned result_paths. Report the median in-scope percentile for each "
        "person. Check trait directionality before saying who wins (higher "
        "intelligence is favorable; higher DVT risk is not).",
        agent_settings,
    )

    _require_tools(turn, "compute_prs_by_trait", "compare_genomes")
    for args in _args_for(turn, "compute_prs_by_trait"):
        assert "samples" in args, f"compute_prs_by_trait must use samples: {args}"
        assert "vcf_path" not in args
        assert isinstance(args["samples"], list) and len(args["samples"]) >= 2
    for args in _args_for(turn, "compare_genomes"):
        paths = args.get("result_paths") or []
        assert isinstance(paths, list) and len(paths) >= 2

    lower = turn.content.lower()
    assert "anton" in lower, "Response should mention Anton"
    assert "livia" in lower, "Response should mention Livia"
    assert "intelligence" in lower or "cognitive" in lower, "Response should discuss intelligence"
    assert "thrombosis" in lower or "dvt" in lower or "venous" in lower, (
        "Response should discuss thrombosis/DVT"
    )


@pytest.mark.slow
@pytest.mark.network
def test_agent_creates_trait_panel(agent_settings: Settings) -> None:
    """Agent scores one genome via samples=[] and plots the returned result_paths."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "For Anton, compute a curated PRS report for intelligence. Download and "
        "normalize the genome if required. Pass samples=['Anton=<path>'] to "
        "compute_prs_by_trait (do not pass vcf_path). Then pass the returned "
        "result_paths list to plot_trait_panel. Briefly describe the chart and "
        "report the html_path so the user can open the just-prs HTML report.",
        agent_settings,
    )

    _require_tools(turn, "compute_prs_by_trait", "plot_trait_panel")
    for args in _args_for(turn, "compute_prs_by_trait"):
        assert "samples" in args
        assert "vcf_path" not in args
        assert isinstance(args["samples"], list) and args["samples"]
    for args in _args_for(turn, "plot_trait_panel"):
        assert "result_paths" in args
        assert "result_path" not in args
        assert isinstance(args["result_paths"], list) and args["result_paths"]

    lower = turn.content.lower()
    assert "intelligence" in lower or "cognitive" in lower
    assert "html" in lower


@pytest.mark.slow
@pytest.mark.network
def test_agent_builds_prompt_and_overlay(agent_settings: Settings) -> None:
    """Agent scores both genomes on one trait, then prompts and overlays them."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "Score Anton and Livia together on intelligence. Download and normalize "
        "if needed. Call compute_prs_by_trait once with "
        "samples=['Anton=<path>', 'Livia=<path>'] and interpret=True. Then call "
        "build_prs_prompt(result_paths=...) and plot_trait_panel(result_paths=...) "
        "so both people appear on one chart. Summarize the comparison-first prompt "
        "and confirm the overlay was created. Do not pass vcf_path or result_path.",
        agent_settings,
    )

    _require_tools(turn, "compute_prs_by_trait", "build_prs_prompt", "plot_trait_panel")
    for args in _args_for(turn, "compute_prs_by_trait"):
        assert isinstance(args.get("samples"), list) and len(args["samples"]) >= 2
        assert "vcf_path" not in args
    for args in _args_for(turn, "build_prs_prompt"):
        paths = args.get("result_paths") or []
        assert isinstance(paths, list) and len(paths) >= 2
    for args in _args_for(turn, "plot_trait_panel"):
        paths = args.get("result_paths") or []
        assert isinstance(paths, list) and len(paths) >= 2
        assert "result_path" not in args

    lower = turn.content.lower()
    assert "anton" in lower and "livia" in lower
    assert "intelligence" in lower or "cognitive" in lower
    assert "html" in lower or "overlay" in lower or "panel" in lower
