"""FastMCP server: assembly, CLI, and deployment entrypoints.

The registration pattern lives in ``build_server``:

* ``register_catalog``   — always (PGS Catalog lookup; read-only essentials).
* ``register_compute``   — always (normalize + single/batch/by-trait PRS + analysis).
* ``register_extended``  — ONLY when mode == "extended" (downloads, arrays, HF,
  prevalence priors, multi-method absolute risk).
* ``register_reference`` — ONLY when mode == "extended" (reference / pgen scoring).

No authentication tier: just-prs needs no API key for its core work. The
HuggingFace upload tool resolves a token from ``PRS_MCP_HF_TOKEN`` / ``HF_TOKEN``
per call and returns a friendly result if none is set. The server NEVER raises at
startup for missing configuration.
"""

from __future__ import annotations

import signal
import sys
from typing import Any

import typer
from anyio import Semaphore
from fastmcp import FastMCP

from just_prs_mcp import __version__
from just_prs_mcp.jobs import JobStore
from just_prs_mcp.logging_setup import (
    ScoringWorkloadMiddleware,
    ToolCallLogMiddleware,
    get_logger,
    resolve_log_file,
    setup_logging,
)
from just_prs_mcp.settings import Mode, Settings
from just_prs_mcp.tools.catalog import register_catalog
from just_prs_mcp.tools.compute import register_compute
from just_prs_mcp.tools.extended import register_extended
from just_prs_mcp.tools.reference import register_reference

log = get_logger()


def build_server(mode: Mode | None = None, settings: Settings | None = None) -> FastMCP:
    """Construct a fresh, fully-wired FastMCP server.

    A factory (not a singleton) so each Smithery session / test gets an isolated
    instance. Pass ``mode`` to override ``settings.mode``.
    """
    settings = settings or Settings()
    resolved_mode: Mode = mode or settings.mode
    setup_logging(settings)
    slots = Semaphore(settings.max_concurrent_scoring_jobs)
    jobs = JobStore(settings, slots)
    log_path = resolve_log_file(settings)
    if log_path is not None:
        log.info("Server log file: %s", log_path)

    mcp = FastMCP(
        name=f"just-prs MCP v{__version__}",
        middleware=[
            ToolCallLogMiddleware(),
            ScoringWorkloadMiddleware(settings.max_concurrent_scoring_jobs, slots),
        ],
        instructions=(
            "An MCP server for polygenic risk scores, wrapping the just-prs library "
            "and the PGS Catalog. Essentials (catalog search/lookup, VCF "
            "normalization, PRS computation, percentile/absolute-risk/quality "
            "analysis, batch scoring, by-trait reports for one or more genomes, "
            "cross-genome comparison, reusable LLM prompts (`build_prs_prompt`), "
            "and a sample-genome download for users without their own VCF) are "
            "always available. "
            "Run in 'extended' mode for bulk catalog downloads, HuggingFace upload, "
            "prevalence-prior inspection, multi-method absolute risk, and "
            "reference-panel / pgen scoring (the last needs the optional pgenlib "
            "dependency on Linux/WSL). Computation tools take local file paths "
            "(VCF / normalized Parquet) on the server's filesystem. **Pass a raw "
            "VCF directly to a compute tool; `normalize_vcf` is an optional "
            "explicit preprocessing step, not a prerequisite.** Multi-score tools "
            "transparently create/reuse a collision-safe normalized cache. If a "
            "reusable normalized Parquet already exists, `list_genomes` exposes "
            "its path.\n\n"
            "## Tool modes (essentials vs extended)\n"
            "The default 'essentials' surface covers the whole common workflow: "
            "catalog search/lookup, VCF normalization, single/batch/by-trait PRS, "
            "percentile / absolute-risk / quality analysis, the by-trait "
            "report (`samples` is always a list of 1+ genomes; `profile` defaults "
            "to `all`), `compare_genomes`, "
            "`build_prs_prompt`, panel plotting, and public sample-genome download. "
            "**Switch to "
            "extended mode** (`PRS_MCP_MODE=extended` env var, or `--mode extended` "
            "on the CLI) only for these capabilities, which are intentionally gated "
            "out of the default surface:\n"
            "- explicit PGS-ID lists / arbitrary batch beyond a trait panel;\n"
            "- raw curation overrides on the by-trait report (preprints, "
            "non-ancestry-matched or toy scores, raw match-rate / method tuning);\n"
            "- reference-panel scoring and PLINK2 pgen scoring (needs pgenlib);\n"
            "- bulk catalog download / metadata export / HuggingFace upload;\n"
            "- prevalence-prior inspection and multi-method absolute-risk bundles.\n"
            "Essentials tools set `data.needs_extended=true` (with the switch name) "
            "in their result when a request would need one of the above, so you can "
            "tell the user to re-launch in extended mode rather than guessing from a "
            "missing tool.\n\n"
            "## Getting genotypes onto the server\n"
            "Computation tools (`compute_prs`, `compute_prs_batch`, "
            "`compute_prs_by_trait`, `normalize_vcf`) take **server-side** file "
            "paths — a path the client can see is not necessarily reachable here. "
            "For a remote/hosted server the only built-in ingest path is "
            "`download_sample_genome` (public Zenodo sample WGS). There is "
            "deliberately **no** tool to upload or fetch a user's own VCF to the "
            "server: persisting personal genomic/medical data server-side is a "
            "privacy/compliance liability we decline. A user with their own genome "
            "should run the server locally (stdio) against their own filesystem. "
            "Enumerate already-cached server paths via `list_genomes` / "
            "`resource://prs/genomes`.\n\n"
            "## Long-running tool safety\n"
            "Scoring, normalization, and sample-genome download return a `PRSJob` "
            "immediately. If `status` is `running`, poll `prs_job_status(job_id, "
            "wait_seconds=25)` until `done` or `failed`. Do not start a second "
            "identical compute; the server reuses the in-flight job. When `done`, "
            "read `html_link` and `result`. Native work is serialized "
            "(`PRS_MCP_MAX_CONCURRENT_SCORING_JOBS=1`) and isolated in a child "
            "process (`PRS_MCP_ISOLATE_NATIVE_SCORING=true`).\n\n"
            "## Methodology\n"
            "Percentiles are computed by scoring the 1000 Genomes Project phase 3 "
            "reference panel (2,504 individuals, 5 superpopulations: AFR, AMR, EAS, "
            "EUR, SAS) on GRCh38 harmonized scoring files from the PGS Catalog. "
            "Each individual's PRS is computed as the sum of effect_weight * dosage "
            "for matched variants, then percentiles are derived per superpopulation. "
            "Each genome's VCF is scored with the same engine and placed on this "
            "distribution. When several genomes are compared, each person is "
            "percentiled independently (same panel / ancestry code unless overridden).\n\n"
            "## Quality scoring\n"
            "Each PGS model gets a synthetic quality score (0-100) based on four "
            "tiers: T1a (AUROC/C-index reported, no penalty), T1b (Beta only, 0.95 "
            "penalty), T2 (OR/HR only, 0.90 penalty), T3 (no metric, 0.6 penalty). "
            "The score also factors cohort size (log-scaled), model coverage, and a "
            "harmonized-score penalty if coordinates were lifted over. Quality labels: "
            "High (>=70), Normal (>=50), Moderate (>=30), Low (<30).\n\n"
            "## Interpreting results for users\n"
            "When presenting PRS results, follow these principles:\n"
            "- A PRS is a genetic predisposition score, NOT a measurement of the "
            "trait itself. It reflects one factor among many (lifestyle, environment, "
            "other genetics).\n"
            "- Do NOT assume health — traits may be behavioral, physical, or "
            "cognitive. Only suggest medical action for health traits.\n"
            "- Be honest about limitations: low model coverage means the score used "
            "only part of the PRS model; low quality tier means limited validation "
            "evidence.\n"
            "- Ancestry matters: the reference panel ancestry should match the "
            "individual's ancestry for the percentile to be meaningful. Flag "
            "mismatches.\n"
            "- Model coverage breakdown: 'variants_matched' includes variants "
            "observed in the genome file plus those safely inferred as "
            "homozygous-reference. Some variants are unscorable (unknown reference "
            "allele) or no-called (present but missing genotype). Low coverage "
            "deflates the score.\n"
            "- When multiple models exist for a trait, look at model agreement "
            "(consistency of percentiles), not just the single best model. Use "
            "just-prs `summarize_trait_rows` medians via `compare_genomes`.\n"
            "- Genomes are always a list: `compute_prs_by_trait(samples=['Anton=...', "
            "'Livia=...'], interpret=True)` (one path is fine). Then "
            "`compare_genomes` + `build_prs_prompt` + `plot_trait_panel` on "
            "`result_paths`. Do not declare a winner until you know whether a high "
            "percentile is favorable.\n"
            "- Trait HTML reports: `compute_prs_by_trait` and `plot_trait_panel` "
            "return `html_link` as the primary delivery target (HTTP URL on "
            "Streamable HTTP; local `file://` URI on stdio). REQUIRED: quote that "
            "exact target as a markdown link and tell the user to open the "
            "interactive report. Do not skip, fetch, or paste the HTML.\n"
            "- Always cite the PGS ID and link to the PGS Catalog page "
            "(https://www.pgscatalog.org/score/{pgs_id}/) so the user can verify.\n"
            "- Target audience is citizen scientists — prioritize clarity and honesty "
            "over length.\n\n"
            "## Absolute risk and trait directionality\n"
            "- After computing a percentile, ALWAYS call ``absolute_risk`` for disease "
            "traits (when a z_score is available from the percentile result). Absolute "
            "risk translates the z-score into a concrete lifetime probability and risk "
            "ratio vs the population average — this is far more actionable than a raw "
            "percentile.\n"
            "- Trait directionality matters when comparing individuals or interpreting "
            "results:\n"
            "  - For disease/risk traits (e.g. DVT, diabetes, cancer): a HIGHER "
            "percentile means MORE genetic risk — this is BAD. When comparing, the "
            "person with LOWER risk 'wins.'\n"
            "  - For positive/ability traits (e.g. intelligence, height, longevity): "
            "a HIGHER percentile means MORE of the trait — this is typically GOOD.\n"
            "  - For neutral traits (e.g. hair color, earwax type): directionality "
            "is not meaningful.\n"
            "- The ``absolute_risk`` tool returns the absolute disease probability and "
            "a risk_ratio (how many times the population average). A risk_ratio of 1.0 "
            "means population-average risk; >1 means elevated; <1 means reduced.\n"
            "- When absolute risk is unavailable (no prevalence data for the trait), "
            "say so explicitly rather than omitting the information silently."
        ),
    )

    register_catalog(mcp, settings)
    register_compute(mcp, settings, jobs)
    if resolved_mode == "extended":
        register_extended(mcp, settings)
        register_reference(mcp, settings)

    log.info("Server built (mode=%s)", resolved_mode)
    return mcp


# Lazy module-level instance for `fastmcp run` / `fastmcp.json` discovery.
# Do NOT build at import: `just-prs-mcp stdio` would construct the server twice
# and Cursor's stdio handshake is short.
_mcp: FastMCP | None = None


def __getattr__(name: str) -> Any:
    global _mcp
    if name == "mcp":
        if _mcp is None:
            _mcp = build_server()
        return _mcp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# --------------------------------------------------------------------------- #
# Graceful shutdown (clean SIGINT/SIGTERM handling)
# --------------------------------------------------------------------------- #
class GracefulShutdownHandler:
    """Handle SIGINT/SIGTERM so the server stops cleanly; double-signal forces."""

    def __init__(self) -> None:
        self.shutdown_requested = False
        self._orig_sigint = None
        self._orig_sigterm = None

    def register_handlers(self) -> None:
        self._orig_sigint = signal.signal(signal.SIGINT, self._handle)
        self._orig_sigterm = signal.signal(signal.SIGTERM, self._handle)

    def restore_handlers(self) -> None:
        if self._orig_sigint is not None:
            signal.signal(signal.SIGINT, self._orig_sigint)
        if self._orig_sigterm is not None:
            signal.signal(signal.SIGTERM, self._orig_sigterm)

    def _handle(self, signum: int, frame) -> None:
        if self.shutdown_requested:
            log.warning("Force shutdown requested")
            sys.exit(1)
        self.shutdown_requested = True
        name = "SIGINT" if signum == signal.SIGINT else "SIGTERM"
        log.info("Received %s, shutting down gracefully...", name)
        raise KeyboardInterrupt()


def run_with_graceful_shutdown(server: FastMCP, **run_kwargs) -> None:
    """Run ``server.run(**run_kwargs)`` with graceful shutdown handling."""
    handler = GracefulShutdownHandler()
    try:
        handler.register_handlers()
        run_kwargs.setdefault("show_banner", False)
        log.info("Starting server: %s", run_kwargs or "stdio")
        server.run(**run_kwargs)
    except KeyboardInterrupt:
        log.info("Shutdown signal received, cleaning up...")
    except Exception:
        log.exception("Server error")
        raise
    finally:
        handler.restore_handlers()
        log.info("Server stopped")


# --------------------------------------------------------------------------- #
# Typer CLI — `just-prs-mcp [main|stdio|http|sse] --mode ...`
# --------------------------------------------------------------------------- #
app = typer.Typer(add_completion=False, help="just-prs MCP server.")

_MODE_OPT = typer.Option(None, "--mode", help="essentials | extended")


def _run(transport: str, mode: str | None, host: str | None, port: int | None) -> None:
    from just_prs_mcp.tools.compute import public_base_url_from_bind

    settings = Settings()
    kwargs: dict = {"transport": transport}
    if transport != "stdio":
        bind_host = host or settings.host
        bind_port = port or settings.port
        kwargs["host"] = bind_host
        kwargs["port"] = bind_port
        if not settings.public_base_url:
            settings.public_base_url = public_base_url_from_bind(bind_host, bind_port)
        mcp_url = f"{settings.public_base_url}/mcp"
        print(f"MCP URL: {mcp_url}", file=sys.stderr)
        print(f"Trait HTML reports: {settings.public_base_url}/reports/<file>", file=sys.stderr)
        log.info("Trait HTML reports: %s/reports/<file>", settings.public_base_url)
    log_path = resolve_log_file(settings)
    if log_path is not None and transport != "stdio":
        print(f"Log file: {log_path}", file=sys.stderr)
    server = build_server(mode=mode, settings=settings)  # type: ignore[arg-type]
    run_with_graceful_shutdown(server, **kwargs)


@app.command()
def main(
    mode: str = _MODE_OPT,
    transport: str = typer.Option(None, help="stdio | http | sse"),
    host: str = typer.Option(None, help="Host to bind (network transports)."),
    port: int = typer.Option(None, help="Port to bind (network transports)."),
) -> None:
    """Run the server (transport from --transport or PRS_MCP_TRANSPORT)."""
    settings = Settings()
    _run(transport or settings.transport, mode, host, port)


@app.command()
def stdio(mode: str = _MODE_OPT) -> None:
    """Run with the stdio transport (for local MCP clients)."""
    _run("stdio", mode, None, None)


@app.command()
def http(
    mode: str = _MODE_OPT,
    host: str = typer.Option(None),
    port: int = typer.Option(None),
) -> None:
    """Run with the streamable-HTTP transport."""
    _run("http", mode, host, port)


@app.command()
def sse(
    mode: str = _MODE_OPT,
    host: str = typer.Option(None),
    port: int = typer.Option(None),
) -> None:
    """Run with the (legacy) SSE transport."""
    _run("sse", mode, host, port)


def cli_app() -> None:
    """Console-script entrypoint (see [project.scripts])."""
    app()


# --------------------------------------------------------------------------- #
# Smithery cloud deployment (GitHub connect). Factory must be zero-arg —
# `smithery start` / the hosted runtime call ``start_mcp_smithery()`` with no
# arguments. Session config is available inside tools via ``ctx.session_config``;
# tool registration (mode) is decided here from ``Settings`` / ``PRS_MCP_*``.
# --------------------------------------------------------------------------- #
def _smithery_unavailable():  # pragma: no cover - only when smithery missing
    raise RuntimeError(
        "Smithery support requires the 'smithery' package. Install project deps with: uv sync"
    )


try:
    from pydantic import BaseModel, Field
    from smithery.decorators import smithery  # type: ignore[import-not-found]

    class SmitheryConfigSchema(BaseModel):
        """Shown in the Smithery install UI; process-level defaults still come from Settings."""

        mode: Mode = Field(
            default="essentials",
            description="Tool surface (essentials = default; extended = full).",
        )
        cache_dir: str | None = Field(
            default=None,
            description="Optional cache directory for catalog/scoring data.",
        )

    @smithery.server(config_schema=SmitheryConfigSchema)
    def start_mcp_smithery():
        """Smithery entrypoint: return a fresh FastMCP server."""
        settings = Settings()
        return build_server(settings=settings)

except ImportError:  # pragma: no cover - smithery not installed
    start_mcp_smithery = _smithery_unavailable


if __name__ == "__main__":
    app()
