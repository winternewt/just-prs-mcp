"""Typed configuration for the just-prs MCP server.

Everything has a safe default, so the server boots with no environment set
(important for Smithery's immutable-server model and for casual local users).
Values are read from ``PRS_MCP_*`` environment variables and an optional ``.env``.

Note: the underlying ``just-prs`` library reads its own ``PRS_CACHE_DIR``,
``PRS_DUCKDB_MEMORY_LIMIT`` and ``HF_TOKEN`` env vars natively. The settings here
use the ``PRS_MCP_`` prefix so server config never collides with those; where a
value maps onto a just-prs concept (cache dir, DuckDB memory limit, HF token) it
is passed through explicitly by the tools.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

Mode = Literal["essentials", "extended"]


class Settings(BaseSettings):
    """Server settings sourced from ``PRS_MCP_*`` env vars / ``.env`` (all optional)."""

    model_config = SettingsConfigDict(
        env_prefix="PRS_MCP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Tool surface. "essentials" keeps the default tool count small to avoid
    # polluting an agent's context; "extended" exposes the full surface
    # (batch scoring, bulk downloads, reference-panel / pgen tools, HF upload).
    mode: Mode = "essentials"

    # just-prs domain defaults.
    # cache_dir: root for cached catalog metadata, scoring files, reference panels.
    # None -> just-prs resolves its own (PRS_CACHE_DIR / platformdirs).
    cache_dir: str | None = None
    default_genome_build: str = "GRCh38"
    default_panel: str = "1000g"
    # Multi-score tools transparently normalize raw VCF input once into a
    # collision-safe, freshness-checked Parquet cache. Disable to stream VCFs.
    auto_cache_vcf_for_batch: bool = True
    # Run native VCF normalization and DuckDB/Polars multi-score work outside
    # the MCP process. A child segfault becomes a failed tool result instead of
    # a dead stdio connection.
    isolate_native_scoring: bool = True
    # How long a submitting tools/call waits for a fast job before returning
    # a running PRSJob. Unit tests finish inside this window; real scoring does not.
    job_grace_seconds: float = Field(default=2.0, ge=0.0)

    # DuckDB memory limit for batch PRS (e.g. "8GB"). None -> just-prs default.
    duckdb_memory_limit: str | None = None

    # HuggingFace token for the catalog-upload tool. None -> just-prs falls back
    # to its own HF_TOKEN env / .env resolution.
    hf_token: str | None = None

    # Transport / network (used by the CLI; overridable per command).
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 3011
    # Public origin for Streamable HTTP (no trailing slash). Trait HTML reports
    # return ``html_url`` at ``{public_base_url}/reports/<file>``. The ``http`` /
    # ``sse`` CLI commands fill this from the bind address — no extra config.
    # Set explicitly only behind a reverse proxy.
    public_base_url: str | None = None

    # Agno agent (dev-only; the MCP server itself needs none of these).
    agent_api_key: str | None = None
    agent_model_id: str = "z-ai/glm-5.2"
    agent_base_url: str | None = "https://openrouter.ai/api/v1"
    agent_timeout: float = 120.0

    # Native Polars/DataFusion/DuckDB workloads are serialized by default.
    # Long tools return a PRSJob and take this slot inside JobStore; remaining
    # blocking native tools share the same semaphore.
    max_concurrent_scoring_jobs: int = Field(default=1, ge=1)

    # Logging (stdlib logging -> stderr + rotating file; stdout stays JSON-RPC).
    log_level: str = "INFO"
    # None -> <cache>/logs/mcp.log. Set to "off" (or "-" / "none") to disable the file.
    log_file: str | None = None
