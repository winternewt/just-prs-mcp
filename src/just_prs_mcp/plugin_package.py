"""Build minimal, deterministic ZIP archives for Claude plugin and MCPB desktop extension."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import typer

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_SKIP_DIRS = {"__pycache__", ".venv", ".git", ".ruff_cache", ".mypy_cache", ".pytest_cache"}


def _zip_paths(source_dir: Path, files: list[Path], dirs: list[Path]) -> list[Path]:
    """Collect explicit files + directory trees, skipping dev artifacts."""
    missing = [p for p in files if not (source_dir / p).exists()]
    missing.extend(p for p in dirs if not (source_dir / p).is_dir())
    if missing:
        names = ", ".join(p.as_posix() for p in missing)
        raise FileNotFoundError(f"Missing required paths: {names}")

    result = [p for p in files if (source_dir / p).is_file()]
    for d in dirs:
        result.extend(
            p.relative_to(source_dir)
            for p in (source_dir / d).rglob("*")
            if p.is_file() and not (_SKIP_DIRS & set(p.parts))
        )
    return sorted(set(result), key=lambda p: p.as_posix())


def _write_zip(source_dir: Path, destination: Path, paths: list[Path]) -> Path:
    """Write a deterministic ZIP from *paths* relative to *source_dir*."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(destination, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for rel in paths:
            info = ZipInfo(rel.as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (source_dir / rel).read_bytes(), compresslevel=9)
    return destination


# ---------------------------------------------------------------------------
# Claude Code plugin archive
# ---------------------------------------------------------------------------

PLUGIN_FILES = [
    Path(".claude-plugin/plugin.json"),
    Path(".mcp.json"),
    Path("README.md"),
    Path("LICENSE"),
]
PLUGIN_DIRECTORIES = [Path(".claude/skills")]


def build_plugin_archive(source_dir: Path, output: Path | None = None) -> Path:
    """Package only files needed by the Claude Code plugin."""
    source_dir = source_dir.resolve()
    manifest = json.loads((source_dir / ".claude-plugin/plugin.json").read_text())
    version = manifest["version"]
    destination = (
        output or source_dir / "dist" / f"just-prs-claude-plugin-{version}.zip"
    ).resolve()
    paths = _zip_paths(source_dir, PLUGIN_FILES, PLUGIN_DIRECTORIES)
    return _write_zip(source_dir, destination, paths)


# ---------------------------------------------------------------------------
# MCPB desktop extension archive
# ---------------------------------------------------------------------------

MCPB_FILES = [
    Path("manifest.json"),
    Path("pyproject.toml"),
    Path("uv.lock"),
    Path("README.md"),
    Path("LICENSE"),
]
MCPB_DIRECTORIES = [Path("src"), Path("images")]


def build_mcpb_archive(source_dir: Path, output: Path | None = None) -> Path:
    """Package the MCPB desktop extension bundle (.mcpb).

    Includes only the server source, dependency spec, manifest, and assets —
    no .venv, .git, tests, or dev config.
    """
    source_dir = source_dir.resolve()
    manifest = json.loads((source_dir / "manifest.json").read_text())
    version = manifest["version"]
    destination = (output or source_dir / "dist" / f"just-prs-mcp-{version}.mcpb").resolve()
    paths = _zip_paths(source_dir, MCPB_FILES, MCPB_DIRECTORIES)
    return _write_zip(source_dir, destination, paths)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

app = typer.Typer(add_completion=False, help="Package just-prs-mcp for distribution.")


@app.command()
def plugin(
    source_dir: Annotated[
        Path,
        typer.Option("--source-dir", help="Repository root."),
    ] = Path("."),
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Output ZIP path."),
    ] = None,
) -> None:
    """Build the Claude Code plugin ZIP."""
    archive = build_plugin_archive(source_dir, output)
    typer.echo(f"Built {archive} ({archive.stat().st_size:,} bytes)")


@app.command()
def mcpb(
    source_dir: Annotated[
        Path,
        typer.Option("--source-dir", help="Repository root."),
    ] = Path("."),
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Output .mcpb path."),
    ] = None,
) -> None:
    """Build the MCPB desktop extension bundle."""
    archive = build_mcpb_archive(source_dir, output)
    typer.echo(f"Built {archive} ({archive.stat().st_size:,} bytes)")


def cli() -> None:
    """Console-script entrypoint."""
    app()
