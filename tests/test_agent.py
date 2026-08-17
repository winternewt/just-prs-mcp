"""Agentic integration tests — an LLM resolves user questions via MCP tools.

Each test sends a citizen-scientist question (not a tool script) through Agno
to the just-prs MCP server. Most turns use in-memory FastMCP. The Cursor-path
test spawns ``just-prs-mcp stdio`` so jobs and native isolation match a real
client. A pass means the agent both called the right tools and wrote an answer
a user could use. Scripting tool names, argument lists, or poll instructions
in the query is not a valid test.

Requirements:
- ``uv sync --dev`` (installs agno + model backend).
- An OpenRouter API key in ``PRS_MCP_AGENT_API_KEY``. Tests skip when no key is found.
- Network access to the PGS Catalog REST API and (for the heavy tests) Zenodo.

Run:
    uv run pytest tests/test_agent.py -m "integration and not slow"
    uv run pytest tests/test_agent.py -m "integration and slow"
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from just_prs_mcp.agent import get_agent_api_key, run_agent_turn, run_agent_turn_stdio
from just_prs_mcp.settings import Settings

pytestmark = pytest.mark.integration

_TRAIT_ID = re.compile(r"\b(?:EFO|MONDO|HP|OBA)_\d+\b", re.IGNORECASE)
_REPORT_LINK = re.compile(r"\[.+\]\((?:file://|https?://)[^)]+\)")
_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")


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


def _require_answer(turn: Any, *, min_chars: int = 80) -> str:
    text = (turn.content or "").strip()
    assert text, "Agent returned an empty reply"
    assert len(text) >= min_chars, f"Reply is too short to be a user answer: {text!r}"
    return text


# ------------------------------------------------------------------
# Lightweight tests (catalog/REST only — no genome files needed)
# ------------------------------------------------------------------


def test_agent_searches_traits(agent_settings: Settings) -> None:
    """A user asking about intelligence PRS gets real catalog trait IDs back."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "What polygenic risk scores are there for intelligence? "
        "I want the trait names and catalog IDs.",
        agent_settings,
    )

    _require_tools(turn, "search_traits")
    reply = _require_answer(turn)
    lower = reply.lower()
    assert "intelligence" in lower or "cognitive" in lower
    assert _TRAIT_ID.search(reply), f"Expected an ontology trait ID in the answer: {reply}"


def test_agent_looks_up_score(agent_settings: Settings) -> None:
    """A user asking about one PGS ID gets the measured trait, not just the ID."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "What does PGS000001 actually measure, and how big is that model?",
        agent_settings,
    )

    _require_tools(turn, "score_info")
    reply = _require_answer(turn)
    assert "PGS000001" in reply
    assert "breast" in reply.lower() or "cancer" in reply.lower()
    assert _NUMBER.search(reply), f"Expected a variant/size number in the answer: {reply}"


def test_agent_lists_available_genomes(agent_settings: Settings) -> None:
    """A user asking what they can try gets the public genomes and download state."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "Which public genomes can I try PRS on here, and are they already downloaded?",
        agent_settings,
    )

    _require_tools(turn, "list_genomes")
    reply = _require_answer(turn)
    lower = reply.lower()
    assert "anton" in lower
    assert "livia" in lower


def test_agent_explains_two_person_comparison(agent_settings: Settings) -> None:
    """A user can ask whether a two-person intelligence comparison is possible."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "I have Anton and Livia's public genomes. Before we score anything: "
        "can you compare their intelligence risk with this server, and what "
        "do you need from me?",
        agent_settings,
    )

    reply = _require_answer(turn, min_chars=120)
    lower = reply.lower()
    assert "anton" in lower and "livia" in lower
    assert "intelligence" in lower or "cognitive" in lower
    assert "sample" in lower or "vcf" in lower or "genome" in lower


# ------------------------------------------------------------------
# Full end-to-end comparison (requires genome downloads + network)
# ------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.network
def test_agent_compares_intelligence_and_thrombosis(agent_settings: Settings) -> None:
    """A user comparison question is scored and answered for both people and traits."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "Compare Anton and Livia on intelligence and on deep vein thrombosis. "
        "Who looks higher on each, and is higher good or bad?",
        agent_settings,
    )

    _require_tools(turn, "compute_prs_by_trait", "compare_genomes")
    assert not _args_for(turn, "normalize_vcf")
    for args in _args_for(turn, "compute_prs_by_trait"):
        assert "samples" in args, f"compute_prs_by_trait must use samples: {args}"
        assert "vcf_path" not in args
        assert isinstance(args["samples"], list) and len(args["samples"]) >= 2
    for args in _args_for(turn, "compare_genomes"):
        paths = args.get("result_paths") or []
        assert isinstance(paths, list) and len(paths) >= 2

    reply = _require_answer(turn, min_chars=200)
    lower = reply.lower()
    assert "anton" in lower
    assert "livia" in lower
    assert "intelligence" in lower or "cognitive" in lower
    assert "thrombosis" in lower or "dvt" in lower or "venous" in lower
    assert "percentile" in lower or "median" in lower or _NUMBER.search(reply)
    assert "risk" in lower or "favor" in lower or "higher" in lower


@pytest.mark.slow
@pytest.mark.network
def test_agent_creates_trait_panel(agent_settings: Settings) -> None:
    """A user asking for Anton's intelligence PRS gets a readable answer plus a report link."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "What's Anton's genetic predisposition for intelligence? "
        "I want the interactive report I can open.",
        agent_settings,
    )

    _require_tools(turn, "compute_prs_by_trait")
    assert not _args_for(turn, "normalize_vcf")
    for args in _args_for(turn, "compute_prs_by_trait"):
        assert "samples" in args
        assert "vcf_path" not in args
        assert isinstance(args["samples"], list) and args["samples"]

    reply = _require_answer(turn, min_chars=160)
    lower = reply.lower()
    assert "anton" in lower
    assert "intelligence" in lower or "cognitive" in lower
    assert _REPORT_LINK.search(reply) or "html" in lower or "file://" in lower or "http" in lower, (
        f"Expected a report the user can open: {reply}"
    )


@pytest.mark.slow
@pytest.mark.network
def test_agent_builds_prompt_and_overlay(agent_settings: Settings) -> None:
    """A user asking for a write-up and chart gets both people compared on intelligence."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn(
        "Write a short comparison of Anton and Livia on intelligence "
        "and put them on one chart I can open.",
        agent_settings,
    )

    _require_tools(turn, "compute_prs_by_trait")
    scored = _args_for(turn, "compute_prs_by_trait")
    assert scored, "Agent never scored the genomes"
    two_person = [
        args
        for args in scored
        if isinstance(args.get("samples"), list) and len(args["samples"]) >= 2
    ]
    assert two_person, f"Expected both genomes in samples; calls were {scored}"
    for args in two_person:
        assert "vcf_path" not in args

    reply = _require_answer(turn, min_chars=200)
    lower = reply.lower()
    assert "anton" in lower and "livia" in lower
    assert "intelligence" in lower or "cognitive" in lower
    assert "percentile" in lower or "median" in lower or _NUMBER.search(reply)
    assert _REPORT_LINK.search(reply) or "file://" in lower or "http" in lower, (
        f"Expected a report the user can open: {reply}"
    )


@pytest.mark.slow
@pytest.mark.network
def test_agent_compares_intelligence_via_stdio(agent_settings: Settings) -> None:
    """Cursor-path: Agno talks stdio MCP and compares Anton vs Livia on intelligence."""
    _require_agent_key(agent_settings)

    turn = run_agent_turn_stdio(
        "Compare Anton and Livia on intelligence. Who looks higher, and is higher good or bad?",
        Settings(
            isolate_native_scoring=True,
            job_grace_seconds=0.0,
            agent_timeout=600.0,
        ),
    )

    _require_tools(turn, "compute_prs_by_trait", "prs_job_status", "compare_genomes")
    assert not _args_for(turn, "normalize_vcf")
    scored = _args_for(turn, "compute_prs_by_trait")
    two_person = [
        args
        for args in scored
        if isinstance(args.get("samples"), list) and len(args["samples"]) >= 2
    ]
    assert two_person, f"Expected both genomes in samples; calls were {scored}"
    for args in two_person:
        assert "vcf_path" not in args
        assert "genotypes_path" not in args
    for args in _args_for(turn, "prs_job_status"):
        assert args.get("job_id"), f"prs_job_status needs a job_id: {args}"
    for args in _args_for(turn, "compare_genomes"):
        paths = args.get("result_paths") or []
        assert isinstance(paths, list) and len(paths) >= 2, (
            f"compare_genomes needs both result_paths: {args}"
        )

    reply = _require_answer(turn, min_chars=200)
    lower = reply.lower()
    assert "anton" in lower and "livia" in lower
    assert "intelligence" in lower or "cognitive" in lower
    assert "percentile" in lower or "median" in lower or _NUMBER.search(reply)
    assert "higher" in lower or "favor" in lower or "good" in lower
    assert _REPORT_LINK.search(reply) or "file://" in lower or "http" in lower, (
        f"Expected a report the user can open: {reply}"
    )
