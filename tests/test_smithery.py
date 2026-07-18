"""Smithery GitHub-connect entrypoint wiring (no network)."""

from __future__ import annotations


def test_smithery_entrypoint_builds_server() -> None:
    from just_prs_mcp.server import start_mcp_smithery

    server = start_mcp_smithery()
    assert hasattr(server, "run")
    # Decorator wraps FastMCP with session-config / CORS patches.
    assert getattr(start_mcp_smithery, "_smithery_decorator", False) is True


def test_smithery_config_schema_exposed() -> None:
    from just_prs_mcp.server import start_mcp_smithery

    schema = getattr(start_mcp_smithery, "_smithery_config_schema", None)
    assert schema is not None
    fields = schema.model_fields
    assert "mode" in fields
    assert "cache_dir" in fields
