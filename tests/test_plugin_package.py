"""Tests for the Claude, Codex, and MCPB plugin surfaces."""

import json
from pathlib import Path
from zipfile import ZipFile

from just_prs_mcp.plugin_package import (
    MCPB_FILES,
    PLUGIN_FILES,
    build_mcpb_archive,
    build_plugin_archive,
)


def test_plugin_archive_contains_only_runtime_metadata(tmp_path: Path) -> None:
    source_dir = Path(__file__).parents[1]
    output = tmp_path / "just-prs-plugin.zip"

    archive_path = build_plugin_archive(source_dir, output)

    with ZipFile(archive_path) as archive:
        names = set(archive.namelist())

    assert {path.as_posix() for path in PLUGIN_FILES} <= names
    assert ".claude/skills/prs-trait-interpretation/SKILL.md" in names
    assert not any(name.startswith(("src/", "tests/", ".git/", ".venv/")) for name in names)
    assert archive_path.stat().st_size < 1_000_000


def test_claude_plugin_declares_runtime_components() -> None:
    source_dir = Path(__file__).parents[1]
    manifest = json.loads(
        (source_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
    )

    assert manifest["skills"] == "./.claude/skills/"
    assert manifest["mcpServers"] == "./.mcp.json"
    assert (source_dir / manifest["skills"].removeprefix("./")).is_dir()
    assert (source_dir / manifest["mcpServers"].removeprefix("./")).is_file()


def test_codex_plugin_points_to_reusable_components() -> None:
    source_dir = Path(__file__).parents[1]
    manifest = json.loads(
        (source_dir / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    mcp_config = json.loads(
        (source_dir / manifest["mcpServers"].removeprefix("./")).read_text(encoding="utf-8")
    )

    assert manifest["name"] == "just-prs"
    assert manifest["version"] == "0.4.0"
    assert (source_dir / manifest["skills"].removeprefix("./")).is_dir()
    assert mcp_config["mcp_servers"]["just-prs"] == {
        "command": "uvx",
        "args": ["--from", "just-prs-mcp>=0.4", "just-prs-mcp", "stdio"],
        "env": {"PRS_MCP_MODE": "essentials"},
    }


def test_mcpb_archive_contains_server_source(tmp_path: Path) -> None:
    source_dir = Path(__file__).parents[1]
    output = tmp_path / "just-prs.mcpb"

    archive_path = build_mcpb_archive(source_dir, output)

    with ZipFile(archive_path) as archive:
        names = set(archive.namelist())

    assert {path.as_posix() for path in MCPB_FILES} <= names
    assert any(name.startswith("src/just_prs_mcp/") for name in names)
    assert "src/just_prs_mcp/server.py" in names
    assert not any(name.startswith(("tests/", ".git/", ".venv/")) for name in names)
    assert not any(name.endswith(".pyc") for name in names)
    assert archive_path.stat().st_size < 1_000_000
