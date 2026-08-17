"""ESSENTIALS — PRS computation and analysis tools.

The core workflow accepts a raw VCF directly: score one genome (or several via
``compute_prs_by_trait(..., samples=...)``), then interpret — percentile,
absolute risk, quality, and (for 2+ genomes) ``compare_genomes`` /
``build_prs_prompt``. ``normalize_vcf`` is optional preprocessing for repeated
reuse, not a required separate step. Computation tools take **local file paths**
on the server's filesystem (VCF / normalized Parquet); the analysis tools
(``percentile``, ``absolute_risk``, ``assess_quality``) need no files.

Bad/missing input paths raise ``ToolError`` (the template's sanctioned channel
for malformed input); everything else returns a typed model.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from textwrap import dedent
from typing import Any

from anyio import create_task_group, sleep
from anyio.to_thread import run_sync
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from just_prs_mcp import client
from just_prs_mcp.jobs import JobStore
from just_prs_mcp.logging_setup import get_logger
from just_prs_mcp.models import (
    AbsoluteRisk,
    GenomeCatalog,
    GenomeComparison,
    GenomeEntry,
    GenomeRanking,
    NormalizeResult,
    OpResult,
    PercentileResult,
    PRSJob,
    PRSJobList,
    PRSPrompt,
    PRSResult,
    QualityAssessment,
    TraitComparison,
    TraitPanelPlot,
    TraitPRSReport,
    TraitPRSReports,
    TraitScoreRow,
    VcfMetaInfo,
)
from just_prs_mcp.native_worker import (
    DEFAULT_HEARTBEAT_SECONDS,
    NativeWorkerError,
    WorkerKind,
    dump_restoration,
    log_native_worker_error,
    run_native_workload,
)
from just_prs_mcp.settings import Settings

log = get_logger()

_HEARTBEAT_SECONDS = DEFAULT_HEARTBEAT_SECONDS

_CACHE_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
}
_LOCAL_WRITE = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
}

# Shown in tool descriptions so hosts/LLMs cannot "forget" the HTML report.
_HTML_REPORT_DELIVERY = (
    "REQUIRED REPORT DELIVERY: when html_link is set, your reply MUST include it "
    "as a markdown link (for example [Open the interactive trait report](<html_link>)) "
    "and explicitly tell the user to open it. This is the primary user-facing "
    "result, not an implementation detail. Do not skip the link, merely say the "
    "report was saved, fetch it, or paste the HTML. html_link is an HTTP URL when "
    "available and a file:// URI on local stdio."
)
_DIRECT_VCF_INPUT = (
    "Pass a raw .vcf/.vcf.gz path directly. Do NOT call normalize_vcf first as a "
    "prerequisite: multi-score tools transparently create or reuse a safe normalized "
    "cache, and single-score tools read the VCF directly. normalize_vcf is only an "
    "optional explicit step for custom filters. If list_genomes already shows a "
    "normalized Parquet, it can be passed directly."
)
_LONG_TASK_RETRY = (
    "This tool returns a PRSJob immediately. If status is queued or running, "
    "call prs_job_status(job_id, wait_seconds=25) until done or failed. Do not "
    "start a second identical compute — the server reuses the in-flight job. "
    "When done, html_link and result (TraitPRSReports) are on the job. Native "
    "multi-score work is isolated in a child process so a DuckDB/Polars crash "
    "fails the batch without killing the MCP transport."
)


def _tool_description(lead: str, body: str) -> str:
    """Lead + hard html_url rule + the rest of the tool description."""
    return f"{lead.strip()}\n\n{_HTML_REPORT_DELIVERY}\n\n{dedent(body).strip()}"


# Public sample genomes open-sourced by the just-dna-lite authors (see that
# project's README). For users who want to try PRS but have no VCF of their own.
_SAMPLE_GENOMES: dict[str, dict[str, str]] = {
    "anton": {
        "record": "18370498",
        "who": "Anton Kulaga",
        "license": "CC0 (public domain)",
        "vcf_filename": "antonkulaga.vcf",
        "size_approx": "~482 MB",
        "description": "Whole-genome sequencing (WGS), open-sourced by the just-dna-lite project.",
    },
    "livia": {
        "record": "19487816",
        "who": "Livia Zaharia",
        "license": "CC-BY-4.0",
        "vcf_filename": "SIMHIFQTILQ.hard-filtered.vcf.gz",
        "size_approx": "~349 MB",
        "description": "WGS, hard-filtered, from the just-dna-lite project.",
    },
}

_VCF_SUFFIXES = (".vcf", ".vcf.gz", ".vcf.bgz")
_PROMPT_KINDS = ("score", "trait_summary", "trait_results")
_PROMPT_ASSISTANTS = ("claude", "chatgpt", "perplexity", "grok", "other")
_MODEL_SCOPES = ("usable", "all", "high_quality", "high_moderate")
_SUPERPOPS = ("AFR", "AMR", "EAS", "EUR", "SAS")


async def _run_sync_with_heartbeat[T](
    func: Callable[[], T],
    *,
    ctx: Context,
    message: str,
    interval: float = _HEARTBEAT_SECONDS,
) -> T:
    """Run blocking work while keeping MCP clients' idle timers alive."""
    results: list[T] = []
    errors: list[BaseException] = []

    async with create_task_group() as task_group:

        async def worker() -> None:
            try:
                results.append(await run_sync(func))
            except BaseException as exc:  # preserve the worker's original exception
                errors.append(exc)
            finally:
                task_group.cancel_scope.cancel()

        async def heartbeat() -> None:
            while True:
                await sleep(interval)
                await ctx.info(message)

        task_group.start_soon(worker)
        task_group.start_soon(heartbeat)

    if errors:
        raise errors[0]
    if not results:
        raise RuntimeError("Blocking MCP work ended without a result.")
    return results[0]


async def _run_isolated_normalize(
    source: Path,
    output: Path,
    config_values: dict[str, Any] | None,
    *,
    ctx: Context,
    message: str,
) -> str:
    """Normalize a VCF in the observable one-shot worker."""
    return str(
        await run_native_workload(
            WorkerKind.NORMALIZE_VCF,
            {"source": str(source), "output": str(output), "config": config_values},
            ctx=ctx,
            message=message,
        )
    )


def _failed_catalog_batch(pgs_ids: list[str], error: str) -> Any:
    from just_prs.models import PRSBatchOutcome, PRSBatchResult

    return PRSBatchResult(
        results=[],
        outcomes=[
            PRSBatchOutcome(pgs_id=pgs_id, status="failed", error=error, attempts=1)
            for pgs_id in pgs_ids
        ],
        n_total=len(pgs_ids),
        n_ok=0,
        n_failed=len(pgs_ids),
        failed_ids=list(pgs_ids),
    )


async def _compute_catalog_batch(
    settings: Settings,
    *,
    vcf_path: str,
    genotypes_path: str | None,
    pgs_ids: list[str],
    genome_build: str,
    genotype_input_mode: str,
    attach_performance: bool,
    reference_restoration: Any,
    ctx: Context,
    heartbeat_message: str,
) -> Any:
    """Compute a catalog batch in-process for tests or isolated in production."""
    if settings.isolate_native_scoring:
        from just_prs.models import PRSBatchResult

        try:
            raw = await run_native_workload(
                WorkerKind.CATALOG_BATCH,
                {
                    "settings": settings.model_dump(mode="json"),
                    "vcf_path": vcf_path,
                    "genotypes_path": genotypes_path,
                    "pgs_ids": pgs_ids,
                    "genome_build": genome_build,
                    "genotype_input_mode": genotype_input_mode,
                    "attach_performance": attach_performance,
                    "reference_restoration": dump_restoration(reference_restoration),
                },
                ctx=ctx,
                message=heartbeat_message,
            )
            return PRSBatchResult.model_validate(raw)
        except NativeWorkerError as exc:
            log_native_worker_error(exc)
            if exc.is_native_crash and len(pgs_ids) > 1:
                midpoint = len(pgs_ids) // 2
                await ctx.info(
                    f"Native scoring worker crashed for a {len(pgs_ids)}-score batch; "
                    "splitting it to isolate the bad PGS ID(s) without losing the trait analysis"
                )
                left = await _compute_catalog_batch(
                    settings,
                    vcf_path=vcf_path,
                    genotypes_path=genotypes_path,
                    pgs_ids=pgs_ids[:midpoint],
                    genome_build=genome_build,
                    genotype_input_mode=genotype_input_mode,
                    attach_performance=attach_performance,
                    reference_restoration=reference_restoration,
                    ctx=ctx,
                    heartbeat_message=heartbeat_message,
                )
                right = await _compute_catalog_batch(
                    settings,
                    vcf_path=vcf_path,
                    genotypes_path=genotypes_path,
                    pgs_ids=pgs_ids[midpoint:],
                    genome_build=genome_build,
                    genotype_input_mode=genotype_input_mode,
                    attach_performance=attach_performance,
                    reference_restoration=reference_restoration,
                    ctx=ctx,
                    heartbeat_message=heartbeat_message,
                )
                return PRSBatchResult(
                    results=[*left.results, *right.results],
                    outcomes=[*left.outcomes, *right.outcomes],
                    n_total=left.n_total + right.n_total,
                    n_ok=left.n_ok + right.n_ok,
                    n_failed=left.n_failed + right.n_failed,
                    failed_ids=[*left.failed_ids, *right.failed_ids],
                )
            return _failed_catalog_batch(pgs_ids, str(exc))

    import polars as pl

    genotypes_lf = pl.scan_parquet(genotypes_path) if genotypes_path else None

    def _run_in_process() -> Any:
        kwargs: dict[str, Any] = {}
        if settings.duckdb_memory_limit:
            kwargs["memory_limit"] = settings.duckdb_memory_limit
        return client.make_catalog(settings).compute_prs_batch(
            vcf_path=vcf_path,
            pgs_ids=pgs_ids,
            genome_build=genome_build,
            genotype_input_mode=genotype_input_mode,
            genotypes_lf=genotypes_lf,
            attach_performance=attach_performance,
            reference_restoration=reference_restoration,
            **kwargs,
        )

    return await _run_sync_with_heartbeat(
        _run_in_process,
        ctx=ctx,
        message=heartbeat_message,
    )


def _require_file(path: str, kind: str) -> Path:
    p = Path(path).expanduser()
    if not p.exists():
        raise ToolError(f"{kind} not found: {path}")
    return p


def _count_rows(parquet_path: Path) -> int:
    import polars as pl

    return int(pl.scan_parquet(parquet_path).select(pl.len()).collect().item())


# Input-type thresholds (variant/marker count). A full WGS variant-only callset is
# millions of rows; consumer genotyping arrays are ~50k–1.2M markers; below that we
# cannot tell WGS from a targeted panel / exome subset, so restoration stays off.
_WGS_MIN_VARIANTS = 1_200_000
_ARRAY_MIN_VARIANTS = 50_000


def _genotypes_lf(vcf_path: str | None, genotypes_path: str | None):
    """Build a genotypes LazyFrame from a normalized Parquet (preferred) or a VCF.

    Uses just-prs's own reader (``just_prs.vcf.read_genotypes``) so the rows match
    exactly what ``compute_prs`` would read. Returns ``(lazyframe, source_path)``;
    the Parquet path wins when both are given.
    """
    from just_prs.vcf import read_genotypes

    if genotypes_path:
        source = _require_file(genotypes_path, "Genotypes Parquet")
    else:
        source = _require_file(vcf_path or "", "VCF")
    return read_genotypes(source), source


def _detect_genotype_input_mode(genotypes_lf) -> str:
    """Best-effort genotype-input-mode string from normalized rows.

    Replicates ``just_prs.prs._infer_genotype_input_mode`` (kept private upstream):
    gVCF / all-sites inputs carry ``<NON_REF>`` alt alleles or ``RefCall`` filters;
    anything else is treated as variant-only. Returns a ``GenotypeInputMode`` value.
    """
    import polars as pl
    from just_prs.prs import GenotypeInputMode

    cols = genotypes_lf.collect_schema().names()
    exprs = []
    if "alt" in cols:
        exprs.append(
            pl.col("alt").cast(pl.Utf8).str.contains("NON_REF", literal=True).any().alias("nonref")
        )
    if "filter" in cols:
        exprs.append(
            pl.col("filter")
            .cast(pl.Utf8)
            .str.contains("RefCall", literal=True)
            .any()
            .alias("refcall")
        )
    if not exprs:
        return GenotypeInputMode.VARIANT_ONLY.value
    sample = genotypes_lf.select(exprs).limit(1).collect()
    if any(bool(sample[c][0]) for c in sample.columns):
        return GenotypeInputMode.ALL_SITES.value
    return GenotypeInputMode.VARIANT_ONLY.value


def _classify_input_type(n_variants: int) -> str:
    """Classify a genotype set as 'wgs', 'genotyping_array', or 'unknown' by size."""
    if n_variants >= _WGS_MIN_VARIANTS:
        return "wgs"
    if n_variants >= _ARRAY_MIN_VARIANTS:
        return "genotyping_array"
    return "unknown"


def _detect_chip(source_path: Path, genotypes_lf):
    """Return a just-prs ``ChipGeneration`` for array-range input (marker-count based)."""
    from just_prs.arrays import detect_chip_generation

    if source_path.suffix == ".parquet":
        return detect_chip_generation(source_path)
    # detect_chip_generation(Path) assumes Parquet; for a VCF pass a materialized frame.
    return detect_chip_generation(genotypes_lf.collect())


def _resolve_restoration_scope(value: str | bool | None, input_type: str, chip_id: str | None):
    """Resolve the MCP ``reference_restoration`` argument to a just-prs ``RestorationScope``.

    ``None``/``"auto"`` picks the scope from the detected ``input_type``: WGS → the
    whole reference universe (``True``), a genotyping array → its ``Chip`` (when
    resolvable, else off), unknown → off. Explicit ``off``/``wgs``/chip-id always
    wins over detection. Mirrors the ``just_prs`` CLI vocabulary.
    """
    from just_prs.chip_coverage import Chip

    if isinstance(value, bool):
        return value
    choice = "auto" if value is None else str(value).strip().lower()
    if choice in ("off", "false", "none", ""):
        return False
    if choice in ("wgs", "true", "universe"):
        return True
    if choice == "auto":
        if input_type == "wgs":
            return True
        if input_type == "genotyping_array" and chip_id:
            try:
                return Chip(chip_id)
            except ValueError:
                return False
        return False
    try:
        return Chip(choice)
    except ValueError as exc:
        valid = ", ".join(c.value for c in Chip)
        raise ToolError(
            f"reference_restoration must be 'off', 'auto', 'wgs', or a chip id ({valid}); "
            f"got {value!r}"
        ) from exc


def _scope_label(scope) -> str:
    """Human/echo label for a resolved restoration scope."""
    if scope is False:
        return "off"
    if scope is True:
        return "wgs"
    return getattr(scope, "value", str(scope))


def _auto_scope(reference_restoration: str | bool | None, vcf_path: str | None, genotypes_path):
    """Resolve the restoration scope, reading the genotype source only when needed.

    Explicit (non-``auto``) values skip the read entirely. ``auto``/``None`` classifies
    the input by its variant count (and, for array-range inputs,
    ``detect_chip_generation``). Reading is best-effort: if the genotype source can't
    be read here, restoration falls back to off and the real error surfaces from the
    actual compute call.
    """
    choice = None if reference_restoration is None else str(reference_restoration).strip().lower()
    if choice not in (None, "auto"):
        return _resolve_restoration_scope(reference_restoration, "unknown", None)
    try:
        import polars as pl

        lf, source = _genotypes_lf(vcf_path, genotypes_path)
        n = int(lf.select(pl.len()).collect().item())
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:  # noqa: BLE001 — polars raises pyo3 PanicException on bad input
        # Classification is best-effort; on any read failure disable restoration and let
        # the real error (if any) surface from the actual compute call.
        return False
    input_type = _classify_input_type(n)
    chip_id = None
    if input_type == "genotyping_array":
        try:
            chip_id = _detect_chip(source, lf).chip_id
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException:  # noqa: BLE001 — chip naming is best-effort; fall back to off
            chip_id = None
    return _resolve_restoration_scope("auto", input_type, chip_id)


def _percentile_result(
    settings: Settings,
    prs_score: float,
    pgs_id: str,
    superpopulation: str,
    panel: str | None,
    weight_mass_coverage: float | None = None,
) -> PercentileResult:
    """Wrap just-prs ``percentile_full`` — the library owns the reliability verdict.

    Passing ``weight_mass_coverage`` (C_wt) lets the library flag a deflated
    low-coverage percentile as ``reliable=False`` with a caveat (gate is C_wt, not
    the old match-rate heuristic). The true z-score / reference mean+std it used are
    surfaced so callers can feed absolute risk without inverting the percentile.
    """
    res = client.make_catalog(settings).percentile_full(
        prs_score=prs_score,
        pgs_id=pgs_id,
        ancestry=superpopulation,
        panel=client.panel(settings, panel),
        weight_mass_coverage=weight_mass_coverage,
    )
    reliable = res.reliable
    caveat = res.caveat or None
    # When no coverage signal is supplied the library cannot judge reliability, so keep a
    # lightweight guard so a bare extreme percentile is not read as authoritative.
    if reliable and weight_mass_coverage is None and res.percentile in (0, 100):
        reliable = False
        caveat = (
            "Extreme percentile (0/100) returned with no coverage signal. Pass "
            "weight_mass_coverage (C_wt from compute_prs) to confirm this is not a "
            "low-coverage artifact."
        )
    return PercentileResult(
        pgs_id=pgs_id,
        prs_score=prs_score,
        percentile=res.percentile,
        method=res.method,
        ancestry=superpopulation,
        reliable=reliable,
        caveat=caveat,
        z_score=res.z_score,
        reference_mean=res.reference_mean,
        reference_std=res.reference_std,
        reference_panel_ancestry=res.ancestry,
        reference_panel=res.panel,
    )


def _auroc_from_performance(performance) -> float | None:
    """Pull the AUROC estimate out of a library ``PerformanceInfo`` (else None)."""
    if performance is None:
        return None
    for metric in performance.class_acc:
        if metric.name_short == "AUROC":
            return metric.estimate
    return None


def _format_effect_size(performance) -> str | None:
    """Format the primary effect size of a ``PerformanceInfo``, e.g. 'OR=1.55 [1.52-1.58]'."""
    if performance is None or not performance.effect_sizes:
        return None
    e = performance.effect_sizes[0]
    text = f"{e.name_short}={e.estimate:.2f}"
    if e.ci_lower is not None and e.ci_upper is not None:
        text += f" [{e.ci_lower:.2f}-{e.ci_upper:.2f}]"
    return text


def _trait_score_row(
    settings: Settings,
    result: PRSResult,
    interpret: bool,
    superpopulation: str,
    panel: str | None,
    meta: dict | None = None,
) -> TraitScoreRow:
    percentile_result = None
    quality = None
    auroc = None
    effect_size = None
    if interpret:
        try:
            percentile_result = _percentile_result(
                settings=settings,
                prs_score=result.score,
                pgs_id=result.pgs_id,
                superpopulation=superpopulation,
                panel=panel,
                weight_mass_coverage=result.weight_mass_coverage,
            )
        except Exception:  # noqa: BLE001 - interpretation is best-effort in aggregate reports
            percentile_result = None
        try:
            # Performance is embedded by the batch (attach_performance=True) on both the
            # VCF and genotypes-reuse paths now that compute_prs_batch takes genotypes_lf
            # (F23) — no per-score best_performance round-trip.
            if result.performance is not None:
                auroc = _auroc_from_performance(result.performance)
                effect_size = _format_effect_size(result.performance)
        except Exception:  # noqa: BLE001 - interpretation is best-effort in aggregate reports
            auroc, effect_size = None, None
        quality = _quality_assessment(
            match_rate=result.match_rate,
            auroc=auroc,
            percentile=percentile_result.percentile if percentile_result else result.percentile,
            percentile_method=(
                percentile_result.method if percentile_result else result.percentile_method
            ),
            reliable=percentile_result.reliable if percentile_result else True,
            caveat=(percentile_result.caveat or "") if percentile_result else "",
        )

    meta = meta or {}
    return TraitScoreRow(
        pgs_id=result.pgs_id,
        status="scored",
        score=result.score,
        genome_build=meta.get("genome_build"),
        # ``n_variants`` is the cleaned-scores column name (see catalog._score_summary).
        variants_number=meta.get("n_variants"),
        weight_type=meta.get("weight_type"),
        variants_matched=result.variants_matched,
        variants_total=result.variants_total,
        match_rate=result.match_rate,
        weight_mass_coverage=result.weight_mass_coverage,
        percentile=percentile_result.percentile if percentile_result else result.percentile,
        percentile_method=(
            percentile_result.method if percentile_result else result.percentile_method
        ),
        percentile_reliable=percentile_result.reliable if percentile_result else None,
        percentile_caveat=percentile_result.caveat if percentile_result else None,
        reference_panel_ancestry=(
            percentile_result.reference_panel_ancestry if percentile_result else None
        ),
        quality_label=quality.quality_label if quality else None,
        quality_summary=quality.summary if quality else None,
        effect_size=effect_size,
        auroc_estimate=auroc,
    )


def _scan_genome_catalog(settings: Settings) -> GenomeCatalog:
    """Scan the cache dir for downloaded/normalized genomes (no network).

    Shared by the ``list_genomes`` tool and the ``resource://prs/genomes``
    resource so the inventory is computed exactly once, one way.
    """
    root = client.resolved_cache_dir(settings)
    samples_dir = root / "samples"
    normalized_dir = root / "normalized"

    known_vcf_filenames = {
        v["vcf_filename"]: k for k, v in _SAMPLE_GENOMES.items() if "vcf_filename" in v
    }

    downloaded: list[GenomeEntry] = []
    if samples_dir.is_dir():
        for f in sorted(samples_dir.iterdir()):
            if f.is_file() and f.name.lower().endswith(_VCF_SUFFIXES):
                downloaded.append(
                    GenomeEntry(
                        filename=f.name,
                        path=str(f),
                        size_bytes=f.stat().st_size,
                        stage="downloaded",
                        sample_alias=known_vcf_filenames.get(f.name),
                    )
                )

    normalized: list[GenomeEntry] = []
    if normalized_dir.is_dir():
        for f in sorted(normalized_dir.iterdir()):
            if f.is_file() and f.suffix == ".parquet":
                stem = f.stem
                alias = next(
                    (
                        k
                        for k, v in _SAMPLE_GENOMES.items()
                        if "vcf_filename" in v and v["vcf_filename"].split(".")[0] == stem
                    ),
                    None,
                )
                normalized.append(
                    GenomeEntry(
                        filename=f.name,
                        path=str(f),
                        size_bytes=f.stat().st_size,
                        stage="normalized",
                        sample_alias=alias,
                    )
                )

    available_samples = [
        {
            "name": k,
            "who": v["who"],
            "license": v["license"],
            "size_approx": v.get("size_approx", "unknown"),
            "description": v.get("description", ""),
            "zenodo_record": v["record"],
            "already_downloaded": any(e.sample_alias == k for e in downloaded),
            "already_normalized": any(e.sample_alias == k for e in normalized),
        }
        for k, v in _SAMPLE_GENOMES.items()
    ]

    parts = []
    n_dl, n_nr = len(downloaded), len(normalized)
    parts.append(f"{n_dl} downloaded VCF(s), {n_nr} normalized Parquet(s)")
    not_downloaded = [s["name"] for s in available_samples if not s["already_downloaded"]]
    if not_downloaded:
        parts.append(
            f"Available for download: {', '.join(not_downloaded)} (use download_sample_genome)"
        )
    not_normalized = [
        e.filename
        for e in downloaded
        if not any(
            n.sample_alias == e.sample_alias or n.filename.startswith(e.filename.split(".")[0])
            for n in normalized
        )
    ]
    if not_normalized:
        parts.append(
            "Raw VCFs ready for direct scoring; optional reusable Parquet not present for: "
            f"{', '.join(not_normalized)}"
        )

    return GenomeCatalog(
        cache_dir=str(root),
        downloaded=downloaded,
        normalized=normalized,
        available_samples=available_samples,
        message=". ".join(parts) + ".",
    )


def _zenodo_api_url(sample: str | None, record_url: str | None) -> tuple[str, str]:
    """Resolve a sample alias or Zenodo record URL/ID to its API URL + a label.

    Raises ``ToolError`` for an unknown alias so the no-network failure path is
    deterministic and testable.
    """
    if record_url:
        token = record_url.rstrip("/").rsplit("/", 1)[-1]
        if not token.isdigit():
            raise ToolError(
                f"Could not parse a Zenodo record id from '{record_url}'. "
                "Pass a records URL like 'https://zenodo.org/records/18370498'."
            )
        return f"https://zenodo.org/api/records/{token}", f"Zenodo record {token}"

    key = (sample or "").strip().lower()
    entry = _SAMPLE_GENOMES.get(key)
    if entry is None:
        known = ", ".join(sorted(_SAMPLE_GENOMES))
        raise ToolError(f"Unknown sample '{sample}'. Known samples: {known}; or pass record_url.")
    label = f"{entry['who']} ({entry['license']})"
    return f"https://zenodo.org/api/records/{entry['record']}", label


def _pick_vcf_file(files: list[dict], filename: str | None) -> dict | None:
    """Choose the VCF entry from a Zenodo record's ``files`` list.

    With ``filename`` set, match it exactly; otherwise pick the largest file whose
    key looks like a VCF. Returns ``None`` when nothing matches.
    """
    if filename:
        return next((f for f in files if f.get("key") == filename), None)
    vcfs = [f for f in files if str(f.get("key", "")).lower().endswith(_VCF_SUFFIXES)]
    if not vcfs:
        return None
    return max(vcfs, key=lambda f: f.get("size") or 0)


def _zenodo_download_url(file_entry: dict) -> str | None:
    """Extract a content download URL from a Zenodo file entry (API shape varies)."""
    links = file_entry.get("links") or {}
    return links.get("content") or links.get("download") or links.get("self")


def _row_rank_key(row: TraitScoreRow) -> tuple[bool, bool, float, float]:
    """Rank rows best-coverage first for ``top_n`` trimming (sorted reverse=True).

    Scored rows outrank failed ones, reliable percentiles outrank unreliable, then
    higher weight-mass coverage (C_wt, the scale-free signal) wins, with match rate
    as the final tiebreak — so a trimmed report keeps the most trustworthy scores
    rather than an arbitrary prefix.
    """
    return (
        row.status == "scored",
        bool(row.percentile_reliable),
        row.weight_mass_coverage if row.weight_mass_coverage is not None else -1.0,
        row.match_rate if row.match_rate is not None else -1.0,
    )


# Curation thresholds for profile="curated" (criteria, not a hard-coded ID list).
_CURATE_MIN_VARIANTS = 10  # below this a score is a "toy" model — drop (F20/no-toy guard)
_CURATE_MIN_WEIGHT_MASS_COVERAGE = 0.20  # just-prs MIN_RELIABLE_WEIGHT_MASS_COVERAGE (F20, C_wt)
_NEEDS_EXTENDED_HINT = (
    "Raw curation knobs (min_match_rate / min_auroc and the full granular filter "
    "surface) are an extended-mode capability — relaunch with PRS_MCP_MODE=extended "
    "(or --mode extended) for explicit PGS-ID batches, reference-panel scoring, and "
    "raw match-rate / method tuning."
)


def _score_metadata_map(settings: Settings, pgs_ids: list[str]) -> dict[str, dict]:
    """Look up cleaned catalog metadata for each PGS ID once (local cache reads).

    Returns ``{pgs_id: row_dict}``; missing IDs are simply absent. Used to join
    genome_build / n_variants / weight_type / pgp_id onto trait-report rows
    without a per-score REST round-trip (F21).
    """
    cat = client.make_catalog(settings)
    out: dict[str, dict] = {}
    for pid in pgs_ids:
        try:
            row = cat.score_info_row(pid)
        except Exception:  # noqa: BLE001 — metadata join is best-effort
            row = None
        if row is not None:
            out[pid] = row
    return out


def _apply_curation(
    rows: list[TraitScoreRow],
    profile: str,
    meta_by_id: dict[str, dict],
    min_match_rate: float | None,
    min_auroc: float | None,
    build: str | None,
    ancestry: str | None,
) -> tuple[list[TraitScoreRow], int, str | None]:
    """Filter scored rows by explicit thresholds and (for ``curated``) live criteria.

    Returns ``(kept_rows, n_filtered, filter_summary)``. Failed rows are always kept
    (they carry the error and feed trait-level counts) — only *scored* rows are
    eligible for filtering. ``curated`` layers the no-toy-score, has-performance,
    coverage-adequate, and score-family-dedup criteria on top of the explicit filters;
    ``all`` applies only the explicit filters.
    """
    reasons: dict[str, int] = {}

    def drop(reason: str) -> None:
        reasons[reason] = reasons.get(reason, 0) + 1

    kept: list[TraitScoreRow] = []
    for row in rows:
        if row.status != "scored":
            kept.append(row)
            continue
        # Explicit filters (both profiles).
        if min_match_rate is not None and (
            row.match_rate is None or row.match_rate < min_match_rate
        ):
            drop("below min_match_rate")
            continue
        if min_auroc is not None and (row.auroc_estimate is None or row.auroc_estimate < min_auroc):
            drop("below min_auroc / no AUROC")
            continue
        if build and (row.genome_build or "").upper() != build.upper():
            drop("genome_build mismatch")
            continue
        if ancestry and (row.reference_panel_ancestry or "").upper() != ancestry.upper():
            drop("ancestry mismatch")
            continue
        # Curated-only live criteria.
        if profile == "curated":
            if row.variants_number is not None and row.variants_number < _CURATE_MIN_VARIANTS:
                drop("toy score (<10 variants)")
                continue
            if row.auroc_estimate is None and not row.effect_size:
                drop("no performance evidence")
                continue
            if (
                row.weight_mass_coverage is not None
                and row.weight_mass_coverage < _CURATE_MIN_WEIGHT_MASS_COVERAGE
            ):
                drop("coverage below C_wt floor")
                continue
        kept.append(row)

    # Score-family dedup (curated only): one best row per publication family.
    if profile == "curated":
        best_by_family: dict[str, TraitScoreRow] = {}
        passthrough: list[TraitScoreRow] = []
        for row in kept:
            if row.status != "scored":
                passthrough.append(row)
                continue
            family = (meta_by_id.get(row.pgs_id, {}) or {}).get("pgp_id")
            if not family:
                passthrough.append(row)
                continue
            incumbent = best_by_family.get(family)
            if incumbent is None or _row_rank_key(row) > _row_rank_key(incumbent):
                if incumbent is not None:
                    drop("duplicate score family")
                best_by_family[family] = row
            else:
                drop("duplicate score family")
        kept = passthrough + list(best_by_family.values())

    n_filtered = sum(reasons.values())
    summary = None
    if n_filtered:
        parts = ", ".join(f"{n} {reason}" for reason, n in sorted(reasons.items()))
        summary = f"profile={profile} dropped {n_filtered} scored row(s): {parts}"
    return kept, n_filtered, summary


def results_dir(settings: Settings) -> Path:
    """Directory where by-trait JSON + HTML reports are written."""
    path = Path(client.resolved_cache_dir(settings)) / "results"
    path.mkdir(parents=True, exist_ok=True)
    return path


def normalized_cache_path(settings: Settings, vcf_path: str | Path) -> Path:
    """Return a collision-safe default Parquet path for a source VCF.

    Built-in downloads already live in one unique cache directory and keep their
    historical basename. Arbitrary local VCFs include a hash of the resolved source
    path so unrelated ``mom.vcf`` files cannot poison each other's cache entry.
    """
    source = Path(vcf_path).expanduser().resolve()
    root = client.resolved_cache_dir(settings)
    normalized_dir = root / "normalized"
    normalized_dir.mkdir(parents=True, exist_ok=True)
    stem = source.name.split(".")[0]
    samples_dir = (root / "samples").resolve()
    if source.parent == samples_dir:
        return normalized_dir / f"{stem}.parquet"
    source_key = hashlib.sha256(str(source).encode()).hexdigest()[:12]
    return normalized_dir / f"{stem}-{source_key}.parquet"


def reusable_normalized_cache(settings: Settings, vcf_path: str | Path) -> Path | None:
    """Return a readable, fresh normalized cache for ``vcf_path``, if one exists."""
    source = Path(vcf_path).expanduser().resolve()
    cached = normalized_cache_path(settings, source)
    return cached if _normalized_cache_is_reusable(source, cached) else None


def _normalized_cache_is_reusable(source: Path, cached: Path) -> bool:
    """Whether ``cached`` is readable and no older than its source VCF."""
    from just_prs.scoring import parquet_cache_is_readable

    return (
        parquet_cache_is_readable(cached) and cached.stat().st_mtime_ns >= source.stat().st_mtime_ns
    )


async def _ensure_normalized_cache(
    settings: Settings,
    vcf_path: str | Path,
    ctx: Context,
) -> tuple[Path, bool]:
    """Reuse or transparently create the normalized cache for batch scoring."""
    source = Path(vcf_path).expanduser().resolve()
    cached = reusable_normalized_cache(settings, source)
    if cached is not None:
        await ctx.info(f"Reusing normalized genotype cache {cached.name}")
        return cached, True

    output = normalized_cache_path(settings, source)
    await ctx.info(
        f"Preparing {source.name} once for batch scoring -> {output.name}; "
        "no separate normalize_vcf tool call is needed"
    )
    message = f"{source.name}: still preparing the reusable genotype cache"
    if settings.isolate_native_scoring:
        written = await _run_isolated_normalize(
            source,
            output,
            None,
            ctx=ctx,
            message=message,
        )
    else:
        from just_prs.normalize import normalize_vcf as _normalize_vcf

        written = await _run_sync_with_heartbeat(
            lambda: _normalize_vcf(source, output),
            ctx=ctx,
            message=message,
        )
    written_path = Path(written)
    if not _normalized_cache_is_reusable(source, written_path):
        written_path.unlink(missing_ok=True)
        raise ToolError(f"Normalization did not produce a readable, fresh Parquet for {source}.")
    return written_path, False


def safe_results_html(settings: Settings, filename: str) -> Path | None:
    """Resolve ``filename`` inside the results dir, or None if it is unsafe/missing."""
    if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
        return None
    if not filename.endswith(".html"):
        return None
    root = results_dir(settings).resolve()
    path = (root / filename).resolve()
    if path.parent != root or not path.is_file():
        return None
    return path


def report_html_url(settings: Settings, html_path: str | Path) -> str | None:
    """HTTP URL for a results-dir HTML file, or None on stdio / unknown location."""
    base = (settings.public_base_url or "").rstrip("/")
    if not base:
        return None
    path = Path(html_path).expanduser().resolve()
    root = results_dir(settings).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    if path.suffix.lower() != ".html":
        return None
    return f"{base}/reports/{path.name}"


def report_html_link(settings: Settings, html_path: str | Path) -> str:
    """Return the report's HTTP URL, or a local ``file://`` URI on stdio."""
    return report_html_url(settings, html_path) or Path(html_path).expanduser().resolve().as_uri()


def public_base_url_from_bind(host: str, port: int) -> str:
    """Turn a bind address into a browser-openable origin."""
    display = "127.0.0.1" if host in {"0.0.0.0", "::", "[::]"} else host
    return f"http://{display}:{port}"


def _safe_report_stem(*parts: str) -> str:
    raw = "_".join(part.strip() for part in parts if part.strip()) or "trait_report"
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in raw)
    return cleaned[:160] or "trait_report"


def _placeholder_distributions(pgs_ids: list[str], trait: str, ancestry: str) -> Any:
    """Minimal N(0,1) rows so ``plot_trait_scores`` can run without a percentiles cache."""
    import polars as pl

    return pl.DataFrame(
        {
            "pgs_id": pgs_ids,
            "superpopulation": [ancestry] * len(pgs_ids),
            "mean": [0.0] * len(pgs_ids),
            "std": [1.0] * len(pgs_ids),
            "trait_reported": [trait] * len(pgs_ids),
        }
    )


def _local_reference_distributions(settings: Settings, panel: str, pgs_ids: list[str]) -> Any:
    """Read cached reference distributions only — never pull from HuggingFace."""
    import polars as pl
    from just_prs.hf import distributions_filename
    from just_prs.scoring import parquet_cache_is_readable

    path = client.resolved_cache_dir(settings) / "percentiles" / distributions_filename(panel)
    if not parquet_cache_is_readable(path):
        return None
    df = pl.scan_parquet(path).filter(pl.col("pgs_id").is_in(pgs_ids)).collect()
    return df if df.height else None


def _write_trait_html(
    reports: list[TraitPRSReport],
    output_path: Path,
    *,
    settings: Settings,
    ancestry: str = "EUR",
    model_scope: str = "usable",
    panel: str = "1000g",
) -> Path:
    """Write the just-prs trait HTML report (``prs plot trait -o *.html``)."""
    import polars as pl
    from just_prs.viz import plot_trait_scores, save_trait_report

    if not reports:
        raise ToolError("Need at least one trait report to write HTML.")
    sample_names = [report.genome_label or f"sample_{i + 1}" for i, report in enumerate(reports)]
    multi = {
        name: [row for row in _score_row_dicts(report) if row.get("percentile") is not None]
        for name, report in zip(sample_names, reports, strict=True)
    }
    user_results = next((rows for rows in multi.values() if rows), [])
    pgs_ids = list(dict.fromkeys(row["pgs_id"] for rows in multi.values() for row in rows))
    if not pgs_ids:
        raise ToolError("No models with an interpretable percentile to write a trait HTML report.")

    trait = reports[0].label
    report_ancestries = [
        report.superpopulation for report in reports if report.superpopulation in _SUPERPOPS
    ]
    requested_ancestry = ancestry.strip().upper()
    plot_ancestry = (
        requested_ancestry
        if requested_ancestry in _SUPERPOPS
        else next(iter(report_ancestries), "EUR")
    )
    cached = _local_reference_distributions(settings, panel, pgs_ids)
    if cached is None:
        dists = _placeholder_distributions(pgs_ids, trait, plot_ancestry)
        ancestries = None
        default_visible = None
    else:
        dists = cached
        pops = [pop for pop in _SUPERPOPS if pop in set(cached["superpopulation"].to_list())]
        visible_pops = list(dict.fromkeys([*report_ancestries, plot_ancestry]))
        target_pops = pops or visible_pops
        have_pairs = set(
            zip(
                cached["pgs_id"].to_list(),
                cached["superpopulation"].to_list(),
                strict=True,
            )
        )
        missing_frames = [
            _placeholder_distributions(
                [pgs_id for pgs_id in pgs_ids if (pgs_id, pop) not in have_pairs],
                trait,
                pop,
            )
            for pop in target_pops
            if any((pgs_id, pop) not in have_pairs for pgs_id in pgs_ids)
        ]
        if missing_frames:
            dists = pl.concat(
                [cached, *missing_frames],
                how="diagonal_relaxed",
            )
        available_pops = set(dists["superpopulation"].unique().to_list())
        ancestries = [pop for pop in _SUPERPOPS if pop in available_pops]
        default_visible = [pop for pop in visible_pops if pop in ancestries] or ancestries[:1]
        if len(ancestries) < 2:
            ancestries = None
            default_visible = None

    chart = plot_trait_scores(
        trait=trait,
        distributions_df=dists,
        user_results=user_results,
        ancestry=plot_ancestry,
        ancestries=ancestries,
        default_visible_ancestries=default_visible,
        multi_user_results=multi if len(multi) > 1 else None,
        sample_name=sample_names[0] if len(sample_names) == 1 else None,
        pgs_ids=pgs_ids,
        show_table=False,
    )
    sample_files = {
        name: {"file": report.result_path or "", "build": report.genome_build}
        for name, report in zip(sample_names, reports, strict=True)
    }
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    return save_trait_report(
        chart,
        output_path,
        trait,
        user_results,
        ancestry=plot_ancestry,
        sample_name=sample_names[0] if len(sample_names) == 1 else None,
        multi_user_results=multi if len(multi) > 1 else None,
        model_scope=model_scope,
        sample_files=sample_files if len(sample_files) > 1 else None,
    )


def _quality_assessment(
    match_rate: float,
    auroc: float | None = None,
    percentile: float | None = None,
    percentile_method: str | None = None,
    reliable: bool = True,
    caveat: str = "",
) -> QualityAssessment:
    from just_prs.quality import interpret_prs_result

    # The library now derives the summary from the actual percentile method and
    # appends the caveat when unreliable, so the wrapper no longer patches its text.
    interp = interpret_prs_result(
        percentile=percentile,
        match_rate=match_rate,
        auroc=auroc,
        percentile_method=percentile_method,
        reliable=reliable,
        caveat=caveat,
    )
    return QualityAssessment(
        quality_label=interp.get("quality_label", ""),
        quality_color=interp.get("quality_color", ""),
        summary=interp.get("summary", ""),
    )


def _parse_sample_token(token: str) -> tuple[str, Path]:
    """Parse ``Label=path`` or a bare path into ``(label, path)``."""
    raw = token.strip()
    if not raw:
        raise ToolError("Empty sample spec. Use Label=path or a filesystem path.")
    if "=" in raw:
        label, path_text = raw.split("=", 1)
        label = label.strip()
        path_text = path_text.strip()
        if not label or not path_text:
            raise ToolError(f"Invalid sample spec '{token}'. Use Label=path.")
    else:
        path_text = raw
        label = Path(path_text).name.split(".")[0]
    return label, Path(path_text).expanduser()


def _resolve_genome_samples(samples: list[str]) -> list[tuple[str, str | None, str | None]]:
    """Resolve ``samples`` (``Label=path`` or a bare path) into genome specs.

    Each item is ``(label, vcf_path, genotypes_path)``. ``.parquet`` is a
    normalized genotype source; anything else is a VCF. One genome is just a
    one-element list.
    """
    if not samples:
        raise ToolError("samples must list at least one genome (Label=path or a filesystem path).")
    resolved: list[tuple[str, str | None, str | None]] = []
    seen_paths: set[Path] = set()
    for token in samples:
        label, path = _parse_sample_token(token)
        if not path.exists():
            raise ToolError(f"Sample file not found: {path}")
        canonical = path.resolve()
        if canonical in seen_paths:
            raise ToolError(
                f"Duplicate sample path: {path}. Each genome should appear once in samples."
            )
        seen_paths.add(canonical)
        if path.suffix.lower() == ".parquet":
            resolved.append((label, None, str(path)))
        else:
            resolved.append((label, str(path), None))
    return resolved


def _score_row_dicts(report: TraitPRSReport) -> list[dict]:
    """Convert scored trait rows into the dicts just-prs prompt/summary helpers expect."""
    rows: list[dict] = []
    for row in report.rows:
        if row.status != "scored":
            continue
        rows.append(
            {
                "pgs_id": row.pgs_id,
                "score": row.score,
                "percentile": row.percentile,
                "match_rate": row.match_rate,
                "weight_mass_coverage": row.weight_mass_coverage,
                "quality_label": row.quality_label,
                "auroc": row.auroc_estimate,
                "variants_matched": row.variants_matched,
                "variants_total": row.variants_total,
                "variants_number": row.variants_number,
                "effect_size": row.effect_size,
                "reliable": True if row.percentile_reliable is None else row.percentile_reliable,
                "trait": report.label,
                "trait_reported": report.label,
                "trait_efo_id": report.trait_id,
                "genome_file": report.genome_label,
            }
        )
    return rows


def _load_trait_reports(
    result_paths: list[str],
    genome_labels: list[str] | None = None,
) -> list[TraitPRSReport]:
    reports: list[TraitPRSReport] = []
    for i, raw in enumerate(result_paths):
        fp = _require_file(raw, "Result file")
        try:
            report = TraitPRSReport.model_validate_json(fp.read_text())
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Could not parse a trait report from {raw}: {exc}") from exc
        if genome_labels and i < len(genome_labels):
            report.genome_label = genome_labels[i]
        elif not report.genome_label:
            report.genome_label = fp.stem.split("_")[0]
        reports.append(report)
    return reports


def _build_prs_prompt(
    reports: list[TraitPRSReport],
    *,
    kind: str = "trait_results",
    ancestry: str = "EUR",
    assistant: str = "other",
    limit: int | None = None,
    model_scope: str = "usable",
    include_url: bool = False,
    pgs_id: str | None = None,
) -> PRSPrompt:
    """Wrap just-prs ``build_prs_ai_prompt`` for one or many saved trait reports."""
    from just_prs.viz import (
        AI_ASSISTANTS_BY_KEY,
        ai_prefill_url,
        assistant_char_limit,
        build_prs_ai_prompt,
    )

    if kind not in _PROMPT_KINDS:
        raise ToolError(f"kind must be one of: {', '.join(_PROMPT_KINDS)}")
    assistant_key = assistant.lower().strip()
    if assistant_key not in AI_ASSISTANTS_BY_KEY:
        raise ToolError(f"assistant must be one of: {', '.join(_PROMPT_ASSISTANTS)}")
    if model_scope not in _MODEL_SCOPES:
        raise ToolError(f"model_scope must be one of: {', '.join(_MODEL_SCOPES)}")
    if not reports:
        raise ToolError("build_prs_prompt needs at least one trait report.")

    sample_names = [r.genome_label or f"sample_{i + 1}" for i, r in enumerate(reports)]
    multi = {
        name: _score_row_dicts(report) for name, report in zip(sample_names, reports, strict=True)
    }
    user_results = next(iter(multi.values()), [])
    trait = reports[0].label
    char_limit = assistant_char_limit(assistant_key, limit)
    sample_files = {
        name: {"file": report.result_path or "", "build": report.genome_build}
        for name, report in zip(sample_names, reports, strict=True)
    }

    if kind == "score":
        source_rows = user_results
        if pgs_id:
            source_rows = [row for row in user_results if row.get("pgs_id") == pgs_id]
        if not source_rows:
            target = f" for {pgs_id}" if pgs_id else ""
            raise ToolError(f"No scored row to build a single-score prompt{target}.")
        prompt = build_prs_ai_prompt(
            "score",
            row=source_rows[0],
            ancestry=ancestry,
            limit=char_limit,
            sample_name=sample_names[0],
        )
    elif kind == "trait_summary":
        from just_prs.trait_summary import summarize_trait_rows

        stats = summarize_trait_rows(
            user_results,
            model_scope=model_scope,
            selected_ancestry=ancestry,
            percentile_source="native",
        )
        best = stats.best_row or {}
        prompt = build_prs_ai_prompt(
            "trait_summary",
            row={
                "trait": trait,
                "trait_efo_id": reports[0].trait_id,
                "pgs_ids": ", ".join(row["pgs_id"] for row in user_results),
                "n_models": stats.n_total,
                "usable_models": stats.n_usable,
                "n_scoped": stats.n_scoped,
                "scope_label": stats.scope_label,
                "model_scope": model_scope,
                "best_pgs_id": best.get("pgs_id"),
                "best_model_pctl": stats.best_model_pctl,
                "best_quality": best.get("quality_label"),
                "typical_percentile": stats.median_pct,
                "percentile_range": (
                    f"{stats.min_pct:.1f}-{stats.max_pct:.1f}"
                    if stats.min_pct is not None and stats.max_pct is not None
                    else "N/A"
                ),
                "percentile_std": stats.std_pct,
                "consistency": stats.consistency,
                "overall_signal": stats.overall_signal,
                "reliability": stats.reliability,
                "high_confidence_models": stats.n_high_quality,
                "high_confidence_median": stats.high_quality_median,
                "outlier_ids": ", ".join(stats.outliers),
                "best_absolute_risk": stats.absolute_risk,
                "risk_vs_average": stats.risk_vs_average,
                "population_average": stats.population_average,
                "risk_agreement": stats.risk_agreement,
                "heritability": stats.heritability_text,
                "heritability_detail": stats.heritability_detail,
                "genome_file": sample_names[0],
            },
            ancestry=ancestry,
            limit=char_limit,
            sample_name=sample_names[0],
            model_scope=model_scope,
        )
    else:
        prompt = build_prs_ai_prompt(
            "trait_results",
            user_results=user_results,
            trait=trait,
            ancestry=ancestry,
            limit=char_limit,
            sample_name=", ".join(sample_names),
            model_scope=model_scope,
            multi_user_results=multi if len(multi) > 1 else None,
            sample_files=sample_files if len(multi) > 1 else None,
        )
    if not prompt:
        raise ToolError("Could not build a prompt (no scored models with percentiles).")

    url = None
    if include_url:
        if not AI_ASSISTANTS_BY_KEY[assistant_key].get("url"):
            raise ToolError(
                "include_url needs an assistant with a prefill link "
                "(claude, chatgpt, perplexity, grok). 'other' is paste-only."
            )
        url = ai_prefill_url(assistant_key, prompt)

    who = ", ".join(sample_names)
    summary = (
        f"{kind} prompt for {trait} covering {len(sample_names)} genome(s) ({who}); "
        f"{len(prompt)} chars, assistant={assistant_key}, scope={model_scope}."
    )
    return PRSPrompt(
        kind=kind,
        trait=trait,
        n_samples=len(sample_names),
        sample_names=sample_names,
        model_scope=model_scope,
        assistant=assistant_key,
        char_limit=char_limit,
        prompt_chars=len(prompt),
        prompt=prompt,
        url=url,
        summary=summary,
    )


def _compare_trait_reports(
    reports: list[TraitPRSReport],
    *,
    model_scope: str = "usable",
    include_prompt: bool = True,
    assistant: str = "other",
    ancestry: str = "EUR",
) -> GenomeComparison:
    """Rank genomes per trait using just-prs ``summarize_trait_rows``."""
    from collections import defaultdict

    from just_prs.trait_summary import summarize_trait_rows

    if model_scope not in _MODEL_SCOPES:
        raise ToolError(f"model_scope must be one of: {', '.join(_MODEL_SCOPES)}")
    if len(reports) < 2:
        raise ToolError("compare_genomes requires at least 2 result paths.")

    by_trait: dict[str, list[TraitPRSReport]] = defaultdict(list)
    for report in reports:
        by_trait[report.trait_id].append(report)

    trait_comparisons: list[TraitComparison] = []
    for trait_id, trait_reports in by_trait.items():
        if len(trait_reports) < 2:
            continue
        label = trait_reports[0].label
        rankings: list[GenomeRanking] = []
        for tr in trait_reports:
            stats = summarize_trait_rows(
                _score_row_dicts(tr),
                model_scope=model_scope,
                selected_ancestry=ancestry,
                percentile_source="native",
            )
            reliable_rows = [
                row
                for row in tr.rows
                if row.status == "scored" and row.percentile is not None and row.percentile_reliable
            ]
            best_row = (
                max(reliable_rows, key=lambda r: r.match_rate or 0) if reliable_rows else None
            )
            rankings.append(
                GenomeRanking(
                    genome_label=tr.genome_label or "unknown",
                    best_pgs_id=(
                        str(stats.best_row["pgs_id"])
                        if stats.best_row and stats.best_row.get("pgs_id")
                        else (best_row.pgs_id if best_row else None)
                    ),
                    percentile=(
                        stats.best_model_pctl
                        if stats.best_model_pctl is not None
                        else (best_row.percentile if best_row else None)
                    ),
                    median_percentile=stats.median_pct,
                    scope_label=stats.scope_label,
                    n_models_scored=tr.n_scored,
                    n_reliable=tr.n_reliable,
                    rank=0,
                )
            )

        rankings.sort(
            key=lambda g: (
                g.median_percentile if g.median_percentile is not None else -1,
                g.percentile if g.percentile is not None else -1,
            ),
            reverse=True,
        )
        for idx, genome in enumerate(rankings):
            genome.rank = idx + 1

        medians = [g.median_percentile for g in rankings if g.median_percentile is not None]
        if len(medians) < 2:
            medians = [g.percentile for g in rankings if g.percentile is not None]
        spread = max(medians) - min(medians) if len(medians) >= 2 else None

        consistency = "consistent"
        if len(rankings) >= 2 and all(g.percentile is not None for g in rankings):
            top_label = rankings[0].genome_label
            for tr in trait_reports:
                if tr.genome_label != top_label:
                    continue
                alt_reliable = [
                    row
                    for row in tr.rows
                    if row.status == "scored"
                    and row.percentile is not None
                    and row.percentile_reliable
                    and row.pgs_id != rankings[0].best_pgs_id
                ]
                second_genome = [g for g in rankings if g.genome_label != top_label]
                if alt_reliable and second_genome:
                    for alt_row in alt_reliable:
                        for sg_report in trait_reports:
                            if sg_report.genome_label != second_genome[0].genome_label:
                                continue
                            sg_row = next(
                                (
                                    r
                                    for r in sg_report.rows
                                    if r.pgs_id == alt_row.pgs_id
                                    and r.status == "scored"
                                    and r.percentile is not None
                                ),
                                None,
                            )
                            if (
                                sg_row
                                and sg_row.percentile is not None
                                and alt_row.percentile is not None
                                and sg_row.percentile > alt_row.percentile
                            ):
                                consistency = "mixed"
                                break

        trait_comparisons.append(
            TraitComparison(
                trait_id=trait_id,
                label=label,
                rankings=rankings,
                percentile_spread=spread,
                model_consistency=consistency,
            )
        )

    divergent = sorted(
        [tc for tc in trait_comparisons if tc.percentile_spread is not None],
        key=lambda tc: tc.percentile_spread or 0,
        reverse=True,
    )
    all_labels = list(dict.fromkeys(r.genome_label or "unknown" for r in reports))
    summary_parts = [
        f"Compared {len(all_labels)} genomes across {len(trait_comparisons)} trait(s) "
        f"(scope={model_scope})."
    ]
    if divergent:
        summary_parts.append(
            f"Most divergent: {divergent[0].label} "
            f"(spread {divergent[0].percentile_spread:.1f} percentile points)."
        )

    prompt = None
    if include_prompt:
        same_trait = {r.trait_id for r in reports}
        if len(same_trait) == 1:
            built = _build_prs_prompt(
                reports,
                kind="trait_results",
                ancestry=ancestry,
                assistant=assistant,
                model_scope=model_scope,
            )
            prompt = built.prompt
            summary_parts.append("Interpretation prompt attached.")

    return GenomeComparison(
        genome_labels=all_labels,
        n_traits=len(trait_comparisons),
        traits=trait_comparisons,
        most_divergent_traits=[tc.label for tc in divergent],
        model_scope=model_scope,
        prompt=prompt,
        summary=" ".join(summary_parts),
    )


def register_compute(mcp: FastMCP, settings: Settings, jobs: JobStore) -> None:
    """Register the always-on compute + analysis tools, a resource, and a prompt."""

    @mcp.tool(annotations=ToolAnnotations(title="PRS job status", **_CACHE_ONLY))
    async def prs_job_status(job_id: str, wait_seconds: float = 0) -> PRSJob:
        """Poll a long scoring/download job started by this server.

        ``compute_prs_by_trait``, ``compute_prs_batch``, ``normalize_vcf``, and
        ``download_sample_genome`` return a ``PRSJob`` instead of blocking. Call
        this with that ``job_id``. ``wait_seconds=25`` waits inside one call
        (safe for Cursor) and returns as soon as the job finishes. When
        ``status`` is ``done``, read ``html_link`` and ``result``.
        """
        if wait_seconds < 0:
            raise ToolError("wait_seconds must be >= 0.")
        if wait_seconds > 30:
            raise ToolError(
                "wait_seconds must be <= 30 so this poll stays under typical client timeouts."
            )
        try:
            return await jobs.wait(job_id, wait_seconds)
        except KeyError as exc:
            raise ToolError(f"Unknown job_id: {job_id}") from exc

    @mcp.tool(annotations=ToolAnnotations(title="List PRS jobs", **_CACHE_ONLY))
    def list_prs_jobs() -> PRSJobList:
        """List recent scoring/download jobs on this server process.

        Use after a client timeout to recover the ``job_id`` instead of starting
        the same compute again.
        """
        return jobs.list_jobs()

    @mcp.custom_route("/reports/{filename}", methods=["GET"], name="trait_report")
    async def serve_trait_report(request: Any) -> Any:
        """Serve a just-prs HTML report written under the results cache."""
        from starlette.responses import FileResponse, PlainTextResponse

        filename = request.path_params.get("filename", "")
        path = safe_results_html(settings, filename)
        if path is None:
            return PlainTextResponse("Report not found.", status_code=404)
        return FileResponse(path, media_type="text/html; charset=utf-8")

    @mcp.tool(
        annotations=ToolAnnotations(title="Normalize VCF", **_LOCAL_WRITE),
    )
    async def normalize_vcf(
        vcf_path: str,
        output_path: str | None = None,
        pass_filters: list[str] | None = None,
        min_depth: int | None = None,
        min_qual: float | None = None,
        sex: str | None = None,
        genome_build: str | None = None,
        force: bool = False,
    ) -> PRSJob:
        """Normalize a VCF to a quality-filtered genotype Parquet.

        This tool is **optional preprocessing**, not a prerequisite for scoring:
        ``compute_prs``, ``compute_prs_batch``, and ``compute_prs_by_trait`` accept
        raw VCF paths directly. Use normalization when you intentionally want a
        reusable Parquet for many later analyses or custom quality filters. Before
        normalizing, ``list_genomes`` can show whether a cached Parquet already exists.

        Strips the chr prefix, renames id→rsid, computes genotype from GT, applies
        optional quality filters (FILTER allow-list, min DP, min QUAL), and writes
        zstd-compressed Parquet. The output is a drop-in genotype source for
        ``compute_prs`` / ``compute_prs_batch`` (``genotypes_path``) and for
        ``compute_prs_by_trait`` (a ``samples`` entry ending in ``.parquet``), so
        each VCF is normalized once and reused. Normalize every genome you plan
        to compare; scoring still happens per genome.

        Idempotent: if the target Parquet already exists it is reused and the
        (slow) normalization is skipped — ``reused_cache=True`` flags the hit.
        Custom filters (``pass_filters`` / ``min_depth`` / ``min_qual`` / ``sex``)
        always re-run, since the cached Parquet may not reflect them. Pass
        ``force=True`` to re-normalize unconditionally.

        Normalization is the slow step (seconds to minutes depending on VCF size).
        Returns a ``PRSJob`` immediately; poll ``prs_job_status`` when status is
        running. When done, ``result`` is a ``NormalizeResult``.
        """
        from just_prs.normalize import VcfFilterConfig

        src = _require_file(vcf_path, "VCF")
        b = client.build(settings, genome_build)
        if output_path:
            out = Path(output_path).expanduser()
        else:
            out = normalized_cache_path(settings, src)

        config = None
        if any(v is not None for v in (pass_filters, min_depth, min_qual, sex)):
            config = VcfFilterConfig(
                pass_filters=pass_filters, min_depth=min_depth, min_qual=min_qual, sex=sex
            )
            if not output_path:
                config_key = hashlib.sha256(config.model_dump_json().encode()).hexdigest()[:10]
                out = out.with_name(f"{out.stem}-filtered-{config_key}{out.suffix}")

        async def _run(ctx: Any) -> NormalizeResult:
            if not force and config is None and _normalized_cache_is_reusable(src.resolve(), out):
                n = await run_sync(lambda: _count_rows(out))
                log.info("Reused cached Parquet %s (%d variants)", out, n)
                return NormalizeResult(
                    output_path=str(out),
                    n_variants=n,
                    genome_build=b,
                    reused_cache=True,
                    message=(
                        f"Reused cached Parquet {out} ({n} variants). "
                        "Pass force=True to re-normalize."
                    ),
                )

            await ctx.info(f"Normalizing {src.name} -> {out.name}")
            await ctx.report_progress(progress=0, total=1)
            if settings.isolate_native_scoring:
                result_path = Path(
                    await _run_isolated_normalize(
                        src,
                        out,
                        config.model_dump(mode="python") if config is not None else None,
                        ctx=ctx,
                        message=f"{src.name}: still normalizing in an isolated worker",
                    )
                )
            else:
                from just_prs.normalize import normalize_vcf as _normalize_vcf

                result_path = await run_sync(lambda: _normalize_vcf(src, out, config=config))
            n = await run_sync(lambda: _count_rows(result_path))
            await ctx.report_progress(progress=1, total=1)
            log.info("Normalized %s (%d variants) -> %s", src.name, n, result_path)
            return NormalizeResult(
                output_path=str(result_path),
                n_variants=n,
                genome_build=b,
                message=f"Normalized {n} variants to {result_path}.",
            )

        return await jobs.submit(
            "normalize_vcf",
            {
                "vcf_path": str(src),
                "output_path": output_path,
                "pass_filters": pass_filters,
                "min_depth": min_depth,
                "min_qual": min_qual,
                "sex": sex,
                "genome_build": genome_build,
                "force": force,
            },
            _run,
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Download sample genome",
            openWorldHint=True,
            **_LOCAL_WRITE,
        ),
    )
    async def download_sample_genome(
        sample: str = "anton",
        output_dir: str | None = None,
        record_url: str | None = None,
        filename: str | None = None,
        auto_normalize: bool = True,
        force: bool = False,
    ) -> PRSJob:
        """Download a public sample WGS VCF from Zenodo to try PRS without your own data.

        Two whole-genome sequencing (WGS) datasets open-sourced by the
        just-dna-lite project are pre-configured — download both when you want a
        multi-person comparison:

        - ``sample="anton"`` — Anton Kulaga's genome (~482 MB, CC0 public domain,
          Zenodo record 18370498, file: antonkulaga.vcf).
        - ``sample="livia"`` — Livia Zaharia's genome (~349 MB, CC-BY-4.0,
          Zenodo record 19487816, file: SIMHIFQTILQ.hard-filtered.vcf.gz).

        Pass ``record_url`` (e.g. 'https://zenodo.org/records/18370498') to fetch
        any other Zenodo record, and ``filename`` to pick a specific file when a
        record has several.

        The downloaded VCF lands under ``<cache_dir>/samples/`` (or ``output_dir``)
        and is a drop-in path for ``normalize_vcf`` / ``compute_prs`` /
        ``compute_prs_by_trait`` (including ``samples=["Anton=<path>", ...]``).

        ``auto_normalize`` defaults to ``True``: the download is normalized to a
        reusable Parquet in the same call, so ``data`` carries both ``path`` (the
        raw VCF) and ``normalized_path`` — a one-call, compute-ready genotype
        source with no separate ``normalize_vcf`` round-trip. (Normalization is
        idempotent, so a re-download of an already-staged sample is cheap.) Pass
        ``auto_normalize=False`` to fetch the raw VCF only.

        Use ``list_genomes`` to see which genomes have already been downloaded
        and/or normalized.

        Idempotent: if the target VCF already exists with the size Zenodo
        reports, the ~hundreds-of-MB download is skipped and the cached file is
        reused; likewise a present Parquet skips re-normalization. ``data`` echoes
        ``reused_cache`` (download skipped) and ``downloaded_bytes`` (bytes
        actually transferred, 0 on a cache hit) so the caller can tell a cache
        hit from a fresh fetch. Pass ``force=True`` to re-download/re-normalize
        regardless.

        Returns a ``PRSJob`` immediately. When done, ``result`` is an ``OpResult``
        whose ``data`` carries the local ``path``. Poll ``prs_job_status`` if
        status is still running — the download is hundreds of MB.
        """

        async def _run(ctx: Any) -> OpResult:
            import httpx

            try:
                api_url, label = _zenodo_api_url(sample, record_url)
            except ToolError as exc:
                return OpResult(success=False, message=str(exc))

            out_dir = (
                Path(output_dir).expanduser()
                if output_dir
                else client.resolved_cache_dir(settings) / "samples"
            )
            out_dir.mkdir(parents=True, exist_ok=True)

            await ctx.info(f"Resolving {label} on Zenodo ...")
            try:
                timeout = httpx.Timeout(60.0, read=300.0)
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as http:
                    meta_resp = await http.get(api_url)
                    meta_resp.raise_for_status()
                    files = meta_resp.json().get("files", [])
                    chosen = _pick_vcf_file(files, filename)
                    if chosen is None:
                        available = ", ".join(str(f.get("key")) for f in files) or "(none)"
                        return OpResult(
                            success=False,
                            message=(
                                f"No VCF found in {label}. Available files: {available}. "
                                "Pass filename= to pick one explicitly."
                            ),
                        )
                    download_url = _zenodo_download_url(chosen)
                    if not download_url:
                        return OpResult(
                            success=False,
                            message=f"Could not resolve a download URL for '{chosen.get('key')}'.",
                        )

                    dest = out_dir / str(chosen["key"])
                    total = int(chosen.get("size") or 0)
                    downloaded = 0
                    reused_cache = False
                    if dest.exists() and not force and (total == 0 or dest.stat().st_size == total):
                        # Idempotent cache hit — don't re-pull hundreds of MB. list_genomes
                        # already treats this same file as already_downloaded.
                        reused_cache = True
                        await ctx.info(
                            f"{chosen['key']} already cached at {dest} "
                            f"({dest.stat().st_size / 1e9:.2f} GB) — reusing, skipping download."
                        )
                    else:
                        await ctx.info(
                            f"Downloading {chosen['key']} ({total / 1e9:.2f} GB) "
                            f"from {label} -> {dest}"
                        )
                        await ctx.report_progress(progress=0, total=max(1, total))
                        # Write to a temp file + atomic rename so concurrent fetchers of the
                        # same sample don't read or race on a half-written VCF.
                        tmp = dest.with_name(dest.name + ".part")
                        with tmp.open("wb") as fh:
                            async with http.stream("GET", download_url) as resp:
                                resp.raise_for_status()
                                total = int(resp.headers.get("content-length") or total) or total
                                async for chunk in resp.aiter_bytes(chunk_size=1 << 20):
                                    fh.write(chunk)
                                    downloaded += len(chunk)
                                    if total:
                                        await ctx.report_progress(progress=downloaded, total=total)
                        tmp.replace(dest)
            except Exception as exc:  # noqa: BLE001 — download outcome is data, not a protocol error
                return OpResult(success=False, message=f"Sample download failed: {exc}")

            file_bytes = dest.stat().st_size
            if reused_cache:
                log.info(
                    "Reused cached genome %s (%d bytes) at %s",
                    chosen["key"],
                    file_bytes,
                    dest,
                )
            else:
                log.info(
                    "Downloaded sample genome %s (%d bytes) -> %s", chosen["key"], downloaded, dest
                )

            data: dict = {
                "path": str(dest),
                "filename": str(chosen["key"]),
                "bytes": file_bytes,
                "downloaded_bytes": downloaded,
                "reused_cache": reused_cache,
                "source": label,
            }
            verb = "Reused cached" if reused_cache else "Downloaded"
            msg = f"{verb} {chosen['key']} ({file_bytes / 1e9:.2f} GB) from {label}."

            if auto_normalize:
                try:
                    norm_out = normalized_cache_path(settings, dest)
                    cached = None if force else reusable_normalized_cache(settings, dest)
                    if cached is not None:
                        norm_path = cached
                        n = await run_sync(lambda: _count_rows(norm_path))
                        data["normalized_reused"] = True
                        msg += f" Reused cached Parquet {norm_path} ({n} variants)."
                        log.info("Reused cached Parquet %s (%d variants)", norm_path, n)
                    else:
                        await ctx.info(f"Auto-normalizing {dest.name} -> {norm_out.name}")
                        if settings.isolate_native_scoring:
                            norm_path = Path(
                                await _run_isolated_normalize(
                                    dest,
                                    norm_out,
                                    None,
                                    ctx=ctx,
                                    message=f"{dest.name}: still normalizing in an isolated worker",
                                )
                            )
                        else:
                            from just_prs.normalize import normalize_vcf as _normalize_vcf

                            norm_path = await run_sync(lambda: _normalize_vcf(dest, norm_out))
                        n = await run_sync(lambda: _count_rows(norm_path))
                        data["normalized_reused"] = False
                        msg += f" Normalized to {norm_path} ({n} variants)."
                        log.info("Auto-normalized %s (%d variants) -> %s", dest.name, n, norm_path)
                    data["normalized_path"] = str(norm_path)
                    data["n_variants"] = n
                except Exception as exc:  # noqa: BLE001
                    msg += f" Auto-normalization failed: {exc}. You can retry with normalize_vcf."
                    log.warning("Auto-normalization of %s failed: %s", dest.name, exc)
            else:
                msg += " Pass this raw VCF directly to a compute tool; normalization is optional."

            return OpResult(success=True, message=msg, data=data)

        return await jobs.submit(
            "download_sample_genome",
            {
                "sample": sample,
                "output_dir": output_dir,
                "record_url": record_url,
                "filename": filename,
                "auto_normalize": auto_normalize,
                "force": force,
            },
            _run,
        )

    @mcp.tool(
        annotations=ToolAnnotations(title="List genomes", **_CACHE_ONLY),
    )
    def list_genomes() -> GenomeCatalog:
        """List genomes available in the server's cache directory.

        Scans ``<cache_dir>/samples/`` for downloaded raw VCF files and
        ``<cache_dir>/normalized/`` for normalized Parquet files. Also lists
        the pre-configured sample genomes that can be downloaded via
        ``download_sample_genome`` (even if not yet downloaded).

        Use this to discover genomes you can score or **compare** (Anton + Livia
        are the built-in pair):
        - Which genomes have already been downloaded (ready for direct scoring).
        - Which genomes have already been normalized (ready for compute_prs
          / ``compute_prs_by_trait`` as an optional reusable fast path).
        - Which pre-configured samples are available for download.

        No network access required — reads the local filesystem only.
        """
        return _scan_genome_catalog(settings)

    @mcp.tool(
        annotations=ToolAnnotations(title="VCF meta-info", openWorldHint=True, **_CACHE_ONLY),
    )
    async def vcf_metainfo(
        ctx: Context,
        vcf_path: str | None = None,
        genotypes_path: str | None = None,
        genome_build: str | None = None,
        panel: str | None = None,
        resolution: str = "superpop",
        infer_population: bool = True,
    ) -> VcfMetaInfo:
        """Detect a genome's build, input type (WGS/array/gVCF), and genetic ancestry.

        One call that pairs **WGS-vs-array/gVCF detection** with **population
        (super-population) inference**, so before scoring you already know: the
        genome build (read from the VCF header), whether the input is whole-genome
        sequencing, a consumer genotyping array (and which chip), or a gVCF /
        all-sites callset, and the sample's inferred super-population.

        Pass ``genotypes_path`` (a normalized Parquet from ``normalize_vcf`` /
        ``download_sample_genome``) for the fast path, or a raw ``vcf_path``.
        Genome-build detection reads the VCF header, so it is only available on the
        ``vcf_path`` branch.

        The result carries ready-to-use recommendations:
        ``recommended_reference_restoration`` (feed to ``compute_prs`` /
        ``compute_prs_batch`` / ``compute_prs_by_trait`` as ``reference_restoration``
        — though those tools default to ``"auto"`` and derive the same thing) and
        ``recommended_superpopulation`` (feed as ``superpopulation``). Set
        ``infer_population=False`` to skip ancestry inference (it pulls a small model
        from HuggingFace on first use).
        """
        import polars as pl

        if not vcf_path and not genotypes_path:
            raise ToolError("Provide vcf_path or genotypes_path.")

        b = client.build(settings, genome_build)
        warnings: list[str] = []

        # Genome build is read from the VCF header — a normalized Parquet has none.
        detected_build: str | None = None
        if vcf_path:
            src = _require_file(vcf_path, "VCF")
            try:
                from just_prs.vcf import detect_genome_build

                detected_build = await run_sync(lambda: detect_genome_build(src))
            except Exception as exc:  # noqa: BLE001 — detection is best-effort
                warnings.append(f"Genome-build detection failed: {exc}")

        await ctx.info("Reading genotypes ...")
        lf, source = _genotypes_lf(vcf_path, genotypes_path)
        n = await run_sync(lambda: int(lf.select(pl.len()).collect().item()))
        mode = await run_sync(lambda: _detect_genotype_input_mode(lf))
        is_gvcf = mode == "all_sites"

        input_type = _classify_input_type(n)
        chip = None
        if input_type == "genotyping_array":
            try:
                chip = await run_sync(lambda: _detect_chip(source, lf))
            except Exception as exc:  # noqa: BLE001 — chip naming is best-effort
                warnings.append(f"Chip detection failed: {exc}")

        # Recommended restoration scope mirrors the auto default of the compute tools.
        scope = _resolve_restoration_scope("auto", input_type, chip.chip_id if chip else None)
        recommended_restoration = _scope_label(scope)

        # Population / ancestry inference — best-effort (network + HF model pull).
        p = client.panel(settings, panel)
        anc = None
        ancestry_error: str | None = None
        if infer_population:
            await ctx.info(f"Inferring ancestry against panel '{p}' ...")
            try:
                cat = client.make_catalog(settings)
                anc = await run_sync(
                    lambda: cat.infer_ancestry(
                        genotypes_lf=lf,
                        panel=p,
                        sample_build=detected_build or b,
                        resolution=resolution,
                    )
                )
            except Exception as exc:  # noqa: BLE001 — ancestry is best-effort, never fatal
                ancestry_error = str(exc)
                warnings.append(f"Ancestry inference skipped: {exc}")
        else:
            ancestry_error = "infer_population=False"

        superpop = anc.superpopulation if anc else None
        parts = [f"{n:,} variants"]
        if detected_build:
            parts.append(f"build {detected_build}")
        parts.append(f"input={input_type}")
        if is_gvcf:
            parts.append("gVCF/all-sites")
        if chip:
            parts.append(f"chip {chip.chip_id}")
        if superpop:
            conf = f" ({anc.confidence:.0%} conf)" if anc and anc.confidence else ""
            parts.append(f"ancestry {superpop}{conf}")
        parts.append(f"→ reference_restoration='{recommended_restoration}'")

        return VcfMetaInfo(
            path=str(source),
            n_variants=n,
            detected_genome_build=detected_build,
            genotype_input_mode=mode,
            is_gvcf=is_gvcf,
            input_type=input_type,
            marker_count=n,
            chip_id=chip.chip_id if chip else None,
            chip_platform=chip.platform if chip else None,
            chip_generation_label=chip.generation_label if chip else None,
            ancestry_panel=p if anc else None,
            superpopulation=superpop,
            fine_population=anc.fine_population if anc else None,
            ancestry_confidence=anc.confidence if anc else None,
            ancestry_coverage=anc.coverage if anc else None,
            ancestry_probabilities=anc.probabilities if anc else None,
            n_variants_ancestry_used=anc.n_variants_used if anc else None,
            ancestry_error=ancestry_error,
            recommended_reference_restoration=recommended_restoration,
            recommended_superpopulation=superpop,
            summary="; ".join(parts) + ".",
            warnings=warnings,
        )

    @mcp.tool(annotations=ToolAnnotations(title="Compute PRS", openWorldHint=True, **_CACHE_ONLY))
    def compute_prs(
        vcf_path: str,
        pgs_id: str,
        genome_build: str | None = None,
        genotypes_path: str | None = None,
        attach_performance: bool = False,
        reference_restoration: str = "auto",
        genotype_input_mode: str = "auto",
        infer_ancestry: bool = False,
    ) -> PRSResult:
        """Compute a polygenic risk score for one genome against one PGS model.

        Pass the raw VCF directly; a separate ``normalize_vcf`` call is not needed.
        If this VCF has a fresh normalized cache, it is reused automatically;
        ``genotypes_path`` is the explicit Parquet fast path. For a trait panel —
        one genome or several — use
        ``compute_prs_by_trait(samples=[...])``, then
        ``compare_genomes`` / ``build_prs_prompt`` / ``plot_trait_panel``.

        **Reference restoration (F15/F22).** ``reference_restoration`` fills a scoring
        variant's missing reference allele from the precomputed reference-allele
        universe (pulled from HuggingFace on first use) so a locus the sample is
        confidently hom-ref at scores as dose-0 instead of being dropped as
        unscorable-absent — recovering the ~50% coverage gap on genome-wide WGS
        scores. Default ``"auto"`` detects the input: whole-universe restoration for
        WGS, the matching chip scope for a genotyping array, off otherwise. Pass
        ``"off"``, ``"wgs"``, or a chip id (e.g. ``"gsa_v3"``) to force a scope. The
        result's ``variants_ref_resolved_panel`` / ``variants_ref_resolved_fasta``
        counters show how many loci were recovered.

        Set ``infer_ancestry=True`` to also infer and attach the sample's genetic
        ancestry (``sample_ancestry``). ``genotype_input_mode`` (``"auto"`` /
        ``"variant_only"`` / ``"all_sites"``) controls how absent loci are read.

        Set ``attach_performance=True`` to embed the score's best published
        performance (effect sizes, AUROC/C-index, evaluation ancestry) on the
        result in the same call. The result also carries ``detected_genome_build`` /
        ``build_mismatch`` from the VCF (F4).

        **Recommended follow-up:** ``percentile`` then ``absolute_risk`` (disease
        traits), or ``build_prs_prompt(kind='score')`` for a reusable LLM write-up.
        """
        b = client.build(settings, genome_build)
        cat = client.make_catalog(settings)
        try:
            genotypes_lf = None
            if genotypes_path:
                import polars as pl

                gpath = _require_file(genotypes_path, "Genotypes Parquet")
                genotypes_lf = pl.scan_parquet(gpath)
            else:
                source = _require_file(vcf_path, "VCF")
                cached = reusable_normalized_cache(settings, source)
                if cached is not None:
                    import polars as pl

                    log.info("Reusing normalized genotype cache %s", cached)
                    genotypes_lf = pl.scan_parquet(cached)
            scope = _auto_scope(reference_restoration, vcf_path, genotypes_path)
            return cat.compute_prs(
                vcf_path=vcf_path,
                pgs_id=pgs_id,
                genome_build=b,
                genotype_input_mode=genotype_input_mode,
                attach_performance=attach_performance,
                genotypes_lf=genotypes_lf,
                reference_restoration=scope,
                infer_ancestry=infer_ancestry,
            )
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"PRS computation failed for {pgs_id}: {exc}") from exc

    @mcp.tool(
        annotations=ToolAnnotations(title="Compute PRS (batch)", **_CACHE_ONLY),
    )
    async def compute_prs_batch(
        vcf_path: str,
        pgs_ids: list[str],
        genome_build: str | None = None,
        attach_performance: bool = False,
        reference_restoration: str = "auto",
        genotype_input_mode: str = "auto",
    ) -> PRSJob:
        """Compute PRS for one genome against many PGS models.

        Pass the raw VCF directly; a separate normalization call is not required.
        The tool transparently creates or reuses a collision-safe normalized cache,
        then uses the memory-safe DuckDB engine with spill-to-disk. It reuses the
        scoring caches across scores. This is still **one genome × many PGS IDs**.
        For a trait panel across people, use ``compute_prs_by_trait(samples=[...])``
        then ``compare_genomes`` / ``build_prs_prompt``.
        Set ``attach_performance=True`` to embed each score's best published
        performance on its result in the same pass.

        ``reference_restoration`` (default ``"auto"``) recovers absent-hom-ref
        coverage on WGS/array input — see ``compute_prs``; the reference-allele
        universe is resolved once and reused across every score. ``genotype_input_mode``
        (``"auto"`` / ``"variant_only"`` / ``"all_sites"``) controls how absent loci
        are read.

        Returns a ``PRSJob`` immediately. When done, ``result`` is the list of
        successful ``PRSResult`` objects. If status is queued or running, poll
        ``prs_job_status(job_id, wait_seconds=25)``.
        """
        source = _require_file(vcf_path, "VCF")
        if not pgs_ids:
            raise ToolError("pgs_ids must contain at least one PGS ID.")

        async def _run(ctx: Any) -> list[PRSResult]:
            b = client.build(settings, genome_build)
            genotypes_cache: str | None = None
            if settings.auto_cache_vcf_for_batch:
                normalized, _ = await _ensure_normalized_cache(settings, source, ctx)
                genotypes_cache = str(normalized)
            scope = await run_sync(lambda: _auto_scope(reference_restoration, vcf_path, None))

            await ctx.info(
                f"Batch-scoring {len(pgs_ids)} PGS IDs against {Path(vcf_path).name} "
                f"(reference_restoration={_scope_label(scope)})"
            )
            batch = await _compute_catalog_batch(
                settings,
                vcf_path=vcf_path,
                genotypes_path=genotypes_cache,
                pgs_ids=pgs_ids,
                genome_build=b,
                genotype_input_mode=genotype_input_mode,
                attach_performance=attach_performance,
                reference_restoration=scope,
                ctx=ctx,
                heartbeat_message=(
                    f"{Path(vcf_path).name}: still scoring {len(pgs_ids)} PGS ID(s)"
                ),
            )
            await ctx.info(
                f"Computed {batch.n_ok}/{batch.n_total} score(s); {batch.n_failed} failed"
            )
            return batch.results

        return await jobs.submit(
            "compute_prs_batch",
            {
                "vcf_path": str(source),
                "pgs_ids": pgs_ids,
                "genome_build": genome_build,
                "attach_performance": attach_performance,
                "reference_restoration": reference_restoration,
                "genotype_input_mode": genotype_input_mode,
            },
            _run,
        )

    @mcp.tool(
        description=_tool_description(
            "Compute the PRS scores associated with a trait for one or more genomes.",
            f"""
            {_DIRECT_VCF_INPUT}

            ``trait_id`` may be an EFO or MONDO identifier. ``samples`` is always a
            list (one genome is fine): each entry is ``Label=path`` or a bare path;
            ``.parquet`` is a normalized genotype source. Every genome is auto-saved;
            the return carries ``reports``, ``result_paths``, and (when models have
            percentiles) the primary ``html_link`` plus transport-specific
            ``html_url`` / ``html_path`` — the just-prs trait HTML report (same page
            as ``prs plot trait -o *.html``).
            Pass ``result_paths`` to ``compare_genomes`` (2+), ``plot_trait_panel``,
            or ``build_prs_prompt``.

            **Profile (curation):** ``profile="all"`` (default) returns the raw
            associated panel. ``profile="curated"`` is the interpreted *shortlist* —
            it drops toy scores (<10 variants), scores with no performance evidence,
            scores below the C_wt coverage floor, and de-dups score families.

            ``interpret=True`` (default) attaches percentiles/quality per model.
            Set ``interpret=False`` for raw scores only — the report then says so.
            ``reference_restoration`` defaults to ``"auto"``. ``superpopulation``
            may be a 1000G code or ``"auto"``. Set ``include_prompt=True`` to also
            attach the just-prs LLM prompt covering every genome in this call.

            {_LONG_TASK_RETRY}
            """,
        ),
        annotations=ToolAnnotations(
            title="Compute PRS by trait (give user html_link)",
            **_LOCAL_WRITE,
        ),
    )
    async def compute_prs_by_trait(
        trait_id: str,
        samples: list[str],
        genome_build: str | None = None,
        include_children: bool = False,
        limit: int | None = None,
        interpret: bool = True,
        include_prompt: bool = False,
        superpopulation: str = "EUR",
        panel: str | None = None,
        top_n: int | None = None,
        profile: str = "all",
        min_match_rate: float | None = None,
        min_auroc: float | None = None,
        build: str | None = None,
        ancestry: str | None = None,
        reference_restoration: str = "auto",
        genotype_input_mode: str = "auto",
    ) -> PRSJob:
        """Compute the PRS scores associated with a trait for one or more genomes."""
        if profile not in ("curated", "all"):
            raise ToolError("profile must be 'curated' or 'all'.")
        if limit is not None and limit < 1:
            raise ToolError("limit must be at least 1 when provided.")
        if top_n is not None and top_n < 1:
            raise ToolError("top_n must be at least 1 when provided.")
        requested_superpop = superpopulation.strip().upper()
        if requested_superpop != "AUTO" and requested_superpop not in _SUPERPOPS:
            raise ToolError(f"superpopulation must be 'auto' or one of: {', '.join(_SUPERPOPS)}.")
        genome_specs = _resolve_genome_samples(samples)

        async def _run(ctx: Any) -> TraitPRSReports:
            b = client.build(settings, genome_build)
            try:
                with client.make_rest_client() as rest:
                    trait = rest.get_trait(trait_id)
            except Exception as exc:  # noqa: BLE001
                raise ToolError(f"Trait lookup failed for {trait_id}: {exc}") from exc

            pgs_ids = list(dict.fromkeys(trait.associated_pgs_ids))
            if include_children:
                pgs_ids = list(dict.fromkeys([*pgs_ids, *trait.child_associated_pgs_ids]))
            n_total = len(pgs_ids)
            selected_ids = pgs_ids[:limit] if limit is not None and limit >= 0 else pgs_ids
            n_skipped = max(0, n_total - len(selected_ids))
            n_genomes = len(genome_specs)
            work_total = max(1, len(selected_ids) * n_genomes)

            await ctx.info(
                f"Trait {trait.id} has {n_total} candidate PGS ID(s); scoring {len(selected_ids)} "
                f"on {n_genomes} genome(s)"
            )
            await ctx.report_progress(progress=0, total=work_total)

            meta_by_id = await run_sync(lambda: _score_metadata_map(settings, selected_ids))
            out_dir = results_dir(settings)
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_trait = trait.id.replace(":", "_").replace("/", "_")
            reports: list[TraitPRSReport] = []

            for genome_idx, (label, sample_vcf, sample_geno) in enumerate(genome_specs):
                genotypes_cache: str | None = None
                if sample_geno:
                    gpath = _require_file(sample_geno, "Genotypes Parquet")
                    genotypes_cache = str(gpath)
                    batch_vcf = sample_vcf or str(gpath)
                else:
                    source_vcf = _require_file(sample_vcf or "", "VCF")
                    if settings.auto_cache_vcf_for_batch:
                        normalized, _ = await _ensure_normalized_cache(settings, source_vcf, ctx)
                        genotypes_cache = str(normalized)
                    batch_vcf = str(source_vcf)

                scope = await run_sync(
                    lambda vcf=sample_vcf, geno=sample_geno: _auto_scope(
                        reference_restoration, vcf, geno
                    )
                )
                resolved_superpop = requested_superpop
                ancestry_note: str | None = None
                if requested_superpop == "AUTO":
                    anc_source = genotypes_cache or sample_geno or sample_vcf
                    try:
                        anc = await run_sync(
                            lambda src=anc_source: client.make_catalog(settings).infer_ancestry(
                                genotypes_path=src,
                                panel=client.panel(settings, panel),
                                sample_build=b,
                            )
                        )
                        resolved_superpop = anc.superpopulation
                        ancestry_note = (
                            f"inferred ancestry {resolved_superpop} "
                            f"({anc.confidence:.0%} conf) for percentiles"
                        )
                        await ctx.info(f"{label}: {ancestry_note}")
                    except Exception as exc:  # noqa: BLE001 — ancestry is best-effort
                        resolved_superpop = "EUR"
                        ancestry_note = f"ancestry inference failed ({exc}); defaulted to EUR"
                        await ctx.info(f"{label}: {ancestry_note}")

                rows: list[TraitScoreRow] = []
                detected_genome_build: str | None = None
                build_mismatch = False
                try:
                    batch = await _compute_catalog_batch(
                        settings,
                        vcf_path=batch_vcf,
                        genotypes_path=genotypes_cache,
                        pgs_ids=selected_ids,
                        genome_build=b,
                        genotype_input_mode=genotype_input_mode,
                        attach_performance=interpret,
                        reference_restoration=scope,
                        ctx=ctx,
                        heartbeat_message=(
                            f"{label}: still scoring {len(selected_ids)} PGS ID(s); "
                            "the MCP server remains responsive"
                        ),
                    )
                    by_id = {result.pgs_id: result for result in batch.results}
                    errors = {o.pgs_id: o.error for o in batch.outcomes if o.status != "ok"}
                    for pgs_id in selected_ids:
                        result = by_id.get(pgs_id)
                        if result is None:
                            rows.append(
                                TraitScoreRow(
                                    pgs_id=pgs_id,
                                    status="failed",
                                    error=errors.get(pgs_id)
                                    or "No result returned by batch scoring.",
                                )
                            )
                            continue
                        if detected_genome_build is None and result.detected_genome_build:
                            detected_genome_build = result.detected_genome_build
                        build_mismatch = build_mismatch or bool(result.build_mismatch)
                        try:
                            row = _trait_score_row(
                                settings=settings,
                                result=result,
                                interpret=interpret,
                                superpopulation=resolved_superpop,
                                panel=panel,
                                meta=meta_by_id.get(pgs_id),
                            )
                        except Exception as exc:  # noqa: BLE001 — isolate one broken PGS
                            log.exception("%s: interpretation failed for %s", label, pgs_id)
                            row = _trait_score_row(
                                settings=settings,
                                result=result,
                                interpret=False,
                                superpopulation=resolved_superpop,
                                panel=panel,
                                meta=meta_by_id.get(pgs_id),
                            )
                            row.error = f"Interpretation failed; raw PRS retained: {exc}"
                        rows.append(row)
                except Exception as exc:  # noqa: BLE001
                    rows = [
                        TraitScoreRow(pgs_id=pgs_id, status="failed", error=str(exc))
                        for pgs_id in selected_ids
                    ]

                n_scored = sum(1 for row in rows if row.status == "scored")
                n_failed = sum(1 for row in rows if row.status == "failed")
                n_reliable = sum(1 for row in rows if row.percentile_reliable)
                match_rates = [row.match_rate for row in rows if row.match_rate is not None]
                mean_match_rate = sum(match_rates) / len(match_rates) if match_rates else None
                curated_rows, n_filtered, filter_summary = _apply_curation(
                    rows,
                    profile=profile,
                    meta_by_id=meta_by_id,
                    min_match_rate=min_match_rate,
                    min_auroc=min_auroc,
                    build=build,
                    ancestry=ancestry,
                )
                ranked = sorted(curated_rows, key=_row_rank_key, reverse=True)
                returned = ranked if top_n is None else ranked[: max(0, top_n)]
                n_omitted = len(curated_rows) - len(returned)
                needs_extended = min_match_rate is not None or min_auroc is not None

                summary = (
                    f"Scored {n_scored}/{len(selected_ids)} PGS ID(s) for "
                    f"{trait.label or trait.id} "
                    f"on {label} ({b}); {n_failed} failed, {n_skipped} skipped by limit"
                )
                if n_genomes > 1:
                    summary += f"; {n_genomes} genomes in this call"
                if mean_match_rate is not None:
                    summary += (
                        f"; mean coverage {mean_match_rate:.0%}, "
                        f"{n_reliable} reliable percentile(s)"
                    )
                summary += f"; reference_restoration={_scope_label(scope)}"
                if not interpret and n_scored:
                    summary += (
                        "; percentiles omitted (interpret=False) — re-run with "
                        "interpret=True to place each score on the population "
                        "distribution and get reliability/quality"
                    )
                if ancestry_note:
                    summary += f"; {ancestry_note}"
                if filter_summary:
                    summary += f"; {filter_summary}"
                if n_omitted:
                    summary += f"; {n_omitted} row(s) trimmed from response by top_n={top_n}"
                if build_mismatch:
                    summary += (
                        f"; WARNING: VCF build detected as {detected_genome_build} "
                        f"but scored on {b} "
                        "— coverage/percentiles are unreliable until resolved"
                    )

                report = TraitPRSReport(
                    trait_id=trait.id,
                    label=trait.label or trait.id,
                    genome_build=b,
                    detected_genome_build=detected_genome_build,
                    build_mismatch=build_mismatch,
                    n_requested=len(selected_ids),
                    n_scored=n_scored,
                    n_failed=n_failed,
                    n_skipped=n_skipped,
                    n_reliable=n_reliable,
                    mean_match_rate=mean_match_rate,
                    n_returned=len(returned),
                    n_omitted=n_omitted,
                    profile=profile,
                    n_filtered=n_filtered,
                    filter_summary=filter_summary,
                    needs_extended=needs_extended,
                    needs_extended_hint=_NEEDS_EXTENDED_HINT if needs_extended else None,
                    rows=returned,
                    summary=summary + ".",
                    genome_label=label,
                    superpopulation=resolved_superpop,
                )
                save_path = out_dir / f"{label}_{safe_trait}.json"
                report.result_path = str(save_path)
                save_path.write_text(report.model_dump_json(indent=2))
                reports.append(report)
                await ctx.report_progress(
                    progress=min(work_total, (genome_idx + 1) * len(selected_ids)),
                    total=work_total,
                )

            labels = [r.genome_label or f"sample_{i + 1}" for i, r in enumerate(reports)]
            paths = [r.result_path for r in reports if r.result_path]
            prompt = None
            if include_prompt:
                try:
                    prompt_ancestry = reports[0].superpopulation if reports else None
                    prompt = _build_prs_prompt(
                        reports,
                        kind="trait_results",
                        ancestry=prompt_ancestry or "EUR",
                        model_scope="usable" if profile == "curated" else "all",
                    ).prompt
                except ToolError:
                    prompt = None
            html_path = None
            html_error = None
            if any(row.percentile is not None for report in reports for row in report.rows):
                html_file = out_dir / f"{_safe_report_stem(*labels, safe_trait)}.html"
                try:
                    html_path = str(
                        _write_trait_html(
                            reports,
                            html_file,
                            settings=settings,
                            ancestry=requested_superpop,
                            model_scope="usable" if profile == "curated" else "all",
                            panel=client.panel(settings, panel),
                        )
                    )
                except Exception as exc:  # noqa: BLE001 — HTML is optional, scores are primary
                    html_error = str(exc)
                    log.exception("Trait scores succeeded but the optional HTML report failed")
            who = ", ".join(labels)
            batch_summary = (
                f"Scored {trait.label or trait.id} on {n_genomes} genome(s) ({who}); "
                f"saved {len(paths)} report(s)"
            )
            html_url = report_html_url(settings, html_path) if html_path else None
            html_link = report_html_link(settings, html_path) if html_path else None
            if html_link:
                batch_summary += f"; OPEN the interactive HTML report: {html_link}"
            elif html_error:
                batch_summary += (
                    f"; scores and JSON reports succeeded, but optional HTML failed: {html_error}"
                )
            return TraitPRSReports(
                trait_id=trait.id,
                label=trait.label or trait.id,
                n_samples=n_genomes,
                sample_labels=labels,
                result_paths=paths,
                html_path=html_path,
                html_url=html_url,
                html_link=html_link,
                html_error=html_error,
                reports=reports,
                prompt=prompt,
                summary=batch_summary + ".",
            )

        return await jobs.submit(
            "compute_prs_by_trait",
            {
                "trait_id": trait_id,
                "samples": samples,
                "genome_build": genome_build,
                "include_children": include_children,
                "limit": limit,
                "interpret": interpret,
                "include_prompt": include_prompt,
                "superpopulation": superpopulation,
                "panel": panel,
                "top_n": top_n,
                "profile": profile,
                "min_match_rate": min_match_rate,
                "min_auroc": min_auroc,
                "build": build,
                "ancestry": ancestry,
                "reference_restoration": reference_restoration,
                "genotype_input_mode": genotype_input_mode,
            },
            _run,
        )

    @mcp.tool(
        annotations=ToolAnnotations(title="PRS percentile", openWorldHint=True, **_CACHE_ONLY)
    )
    def percentile(
        prs_score: float,
        pgs_id: str,
        superpopulation: str = "EUR",
        panel: str | None = None,
        weight_mass_coverage: float | None = None,
    ) -> PercentileResult:
        """Estimate the population percentile (0-100) for a computed PRS value.

        Uses the 3-tier fallback: precomputed reference-panel distributions
        (best), then a theoretical distribution, then an AUROC approximation.
        ``superpopulation`` is a 1000G code (AFR/AMR/EAS/EUR/SAS) and should
        match **that genome's** ancestry — when comparing people, call this
        once per score×genome (or rely on ``compute_prs_by_trait(interpret=True)``).
        Pass ``weight_mass_coverage`` (C_wt) from ``compute_prs`` so a deflated
        low-coverage percentile is flagged ``reliable=False`` with a caveat
        instead of presented as authoritative. Also returns the true z-score and
        reference mean/std used, so absolute risk can be computed without
        inverting the percentile.

        **Important next step:** for disease traits, feed the returned
        ``z_score`` directly into ``absolute_risk`` to get the concrete
        lifetime probability and risk ratio vs the population average. This is
        more informative than the percentile alone.
        """
        try:
            return _percentile_result(
                settings=settings,
                prs_score=prs_score,
                pgs_id=pgs_id,
                superpopulation=superpopulation,
                panel=panel,
                weight_mass_coverage=weight_mass_coverage,
            )
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Percentile estimation failed for {pgs_id}: {exc}") from exc

    @mcp.tool(annotations=ToolAnnotations(title="Absolute risk", openWorldHint=True, **_CACHE_ONLY))
    def absolute_risk(pgs_id: str, z_score: float, sex: str | None = None) -> AbsoluteRisk:
        """Estimate absolute disease risk from a PRS z-score and population prevalence.

        Joins the score's trait to prevalence + effect-size data. ``z_score`` is
        the PRS in standard deviations from the population mean. Raises if the
        required prevalence / effect-size data is unavailable for this score.
        """
        try:
            risk = client.make_catalog(settings).absolute_risk(pgs_id, z_score, sex=sex)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Absolute-risk estimation failed for {pgs_id}: {exc}") from exc
        if risk is None:
            raise ToolError(
                f"No absolute-risk estimate available for {pgs_id} "
                "(missing prevalence or effect-size data)."
            )
        return risk

    @mcp.tool(annotations=ToolAnnotations(title="Assess quality", **_CACHE_ONLY))
    def assess_quality(
        match_rate: float,
        auroc: float | None = None,
        percentile: float | None = None,
        percentile_method: str | None = None,
        reliable: bool = True,
        caveat: str = "",
    ) -> QualityAssessment:
        """Classify and interpret a PRS result's quality (pure logic — no I/O).

        ``match_rate`` is the fraction of scoring variants matched (0-1). Returns
        a quality label/color and a human-readable interpretation combining match
        rate, AUROC, and (optionally) the result percentile. Pass
        ``percentile_method`` / ``reliable`` / ``caveat`` from the ``percentile``
        tool so the summary describes how the percentile was actually derived and
        echoes any low-coverage caveat.
        """
        return _quality_assessment(
            match_rate=match_rate,
            auroc=auroc,
            percentile=percentile,
            percentile_method=percentile_method,
            reliable=reliable,
            caveat=caveat,
        )

    @mcp.tool(
        annotations=ToolAnnotations(title="Compare genomes", **_CACHE_ONLY),
    )
    def compare_genomes(
        result_paths: list[str],
        genome_labels: list[str] | None = None,
        model_scope: str = "usable",
        include_prompt: bool = True,
        assistant: str = "other",
        ancestry: str = "EUR",
    ) -> GenomeComparison:
        """Compare saved by-trait PRS reports across two or more genomes.

        ``result_paths`` — the ``result_paths`` list from ``compute_prs_by_trait``
        (or any saved report JSONs). At least two paths are required. Files are
        grouped by trait, so a family comparison across several traits is one call.

        Rankings use just-prs ``summarize_trait_rows``: the **median** in-scope
        percentile is the headline (not a single "best" model). High percentile is
        not automatically good or bad — interpret direction from the trait.

        When every path is the same trait, ``include_prompt=True`` (default) attaches
        the same multi-sample LLM prompt as ``prs prompt`` / the UI Ask-AI buttons.
        """
        reports = _load_trait_reports(result_paths, genome_labels)
        return _compare_trait_reports(
            reports,
            model_scope=model_scope,
            include_prompt=include_prompt,
            assistant=assistant,
            ancestry=ancestry,
        )

    @mcp.tool(
        annotations=ToolAnnotations(title="Build PRS prompt", **_CACHE_ONLY),
    )
    def build_prs_prompt(
        result_paths: list[str],
        kind: str = "trait_results",
        genome_labels: list[str] | None = None,
        ancestry: str = "EUR",
        assistant: str = "other",
        limit: int | None = None,
        model_scope: str = "usable",
        include_url: bool = False,
        pgs_id: str | None = None,
    ) -> PRSPrompt:
        """Build the reusable just-prs LLM prompt from saved by-trait results.

        This is the MCP equivalent of ``prs prompt`` / the UI Ask-AI buttons.
        ``result_paths`` is always a list (one genome is fine; two or more
        becomes a comparison-first prompt). The returned ``prompt`` can be
        followed in this conversation or pasted into another assistant. Set
        ``include_url=True`` with ``assistant`` claude/chatgpt/perplexity/grok
        for a prefilled link.

        ``kind``: ``trait_results`` (default, full per-model panel),
        ``trait_summary`` (aggregated cards), or ``score`` (one PGS ID; pass
        ``pgs_id`` or the first scored row is used).
        """
        if not result_paths:
            raise ToolError("build_prs_prompt requires at least one result_path.")
        reports = _load_trait_reports(result_paths, genome_labels)
        return _build_prs_prompt(
            reports,
            kind=kind,
            ancestry=ancestry,
            assistant=assistant,
            limit=limit,
            model_scope=model_scope,
            include_url=include_url,
            pgs_id=pgs_id,
        )

    @mcp.tool(
        description=_tool_description(
            "Write the just-prs trait HTML report and return a URL or file path.",
            """
            This is the MCP equivalent of ``prs plot trait ... -o intel_o_family.html``:
            ``just_prs.viz.plot_trait_scores`` + ``save_trait_report``. The page has
            the Vega-Lite panel, median cards, model table, and Ask-AI buttons.
            ``result_paths`` is always a list (one genome is fine; two or more
            overlay people). On Streamable HTTP ``html_url`` is served from this
            same origin at ``/reports/<file>`` with no extra config.
            """,
        ),
        annotations=ToolAnnotations(
            title="Plot trait panel (give user html_link)",
            **_LOCAL_WRITE,
        ),
    )
    def plot_trait_panel(
        result_paths: list[str],
        output_path: str | None = None,
        genome_labels: list[str] | None = None,
        ancestry: str = "EUR",
        model_scope: str = "usable",
        panel: str | None = None,
    ) -> TraitPanelPlot:
        """Write the just-prs trait HTML report and return a URL or file path."""
        if not result_paths:
            raise ToolError("plot_trait_panel needs at least one result path.")
        if model_scope not in _MODEL_SCOPES:
            raise ToolError(f"model_scope must be one of: {', '.join(_MODEL_SCOPES)}")
        reports = _load_trait_reports(result_paths, genome_labels)
        primary = reports[0]
        labels = [r.genome_label or f"sample_{i + 1}" for i, r in enumerate(reports)]
        n_markers = sum(
            1
            for report in reports
            for row in report.rows
            if row.status == "scored" and row.percentile is not None
        )
        if output_path:
            html_file = Path(output_path).expanduser()
        else:
            stem = _safe_report_stem(*labels, primary.trait_id)
            html_file = results_dir(settings) / f"{stem}.html"
        written = _write_trait_html(
            reports,
            html_file,
            settings=settings,
            ancestry=ancestry,
            model_scope=model_scope,
            panel=client.panel(settings, panel),
        )
        html_url = report_html_url(settings, written)
        html_link = report_html_link(settings, written)
        summary = (
            f"just-prs HTML report for {primary.label} ({primary.trait_id}): "
            f"{n_markers} model marker(s) across {len(reports)} genome(s). "
            f"OPEN the interactive report: {html_link}"
        )
        if n_markers == 0:
            summary += " — no scored model had a percentile (compute with interpret=True)"
        return TraitPanelPlot(
            trait_id=primary.trait_id,
            label=primary.label,
            html_path=str(written),
            html_url=html_url,
            html_link=html_link,
            n_markers=n_markers,
            n_samples=len(reports),
            sample_labels=labels,
            summary=summary + ".",
        )

    @mcp.resource("resource://prs/panels")
    def panels() -> str:
        """Reference panels, supported genome builds, and the active cache directory."""
        from just_prs.reference import REFERENCE_PANELS

        lines = ["# just-prs server", ""]
        lines.append(f"- default genome build: **{settings.default_genome_build}**")
        lines.append(f"- default reference panel: **{settings.default_panel}**")
        lines.append(f"- cache dir: `{client.resolved_cache_dir(settings)}`")
        lines.append("")
        lines.append("## Reference panels")
        for name in REFERENCE_PANELS:
            lines.append(f"- `{name}`")
        return "\n".join(lines)

    @mcp.resource(
        "resource://prs/genomes",
        mime_type="application/json",
    )
    def genomes() -> str:
        """Genomes cached on the server: downloaded VCFs and normalized Parquets.

        Resource mirror of the ``list_genomes`` tool — the discovery surface a
        client enumerates to find the server-side paths it may pass as
        ``compute_prs`` / a ``compute_prs_by_trait`` ``samples`` entry, plus the
        pre-configured genomes it can fetch via ``download_sample_genome``. JSON,
        no network access.
        """
        return _scan_genome_catalog(settings).model_dump_json(indent=2)

    @mcp.prompt
    def compute_prs_for_trait(
        trait: str,
        samples: str = "Label=<path>",
    ) -> str:
        """Prompt template: find and compute PRS for a trait against one or more genomes.

        ``samples`` is a comma-separated ``Label=path`` list (one genome is fine).
        """
        return (
            f"I want to compute polygenic risk scores for '{trait}' on these genomes: "
            f"{samples}. Search the PGS Catalog for the trait ID. Pass each raw VCF "
            "directly to `compute_prs_by_trait`; do not call `normalize_vcf` as a "
            "prerequisite. If `list_genomes` already exposes a normalized Parquet, "
            "that cached path is an optional fast path. Call "
            "`compute_prs_by_trait(trait_id, samples=[...], "
            "interpret=True)`, then `build_prs_prompt(result_paths=...)` for a "
            "reusable write-up. If two or more genomes were scored, also call "
            "`compare_genomes(result_paths=...)` and say who is higher/lower only "
            "after checking trait directionality. REQUIRED: if the compute or "
            "plot result has `html_link`, put that exact target in your reply as "
            "a markdown link and tell the user to open the interactive report. "
            "Never paste the HTML. `compute_prs_by_trait` returns a PRSJob: if "
            "status is running, poll `prs_job_status(job_id, wait_seconds=25)` "
            "until done. Do not start a second identical compute."
        )

    @mcp.prompt
    def interpret_prs_for_trait(
        trait: str,
        samples: str = "Label=<path>",
    ) -> str:
        """Prompt template: interpretable by-trait PRS for one or more genomes.

        Encodes the recipe (resolve → ancestry → by-trait compute → concordance →
        compare when 2+ → caveats). ``samples`` is a comma-separated
        ``Label=path`` list (one genome is fine).
        """
        return (
            f"Produce an interpretable polygenic-risk read for '{trait}' from these "
            f"genomes: {samples}. A raw by-trait panel can be 100+ scores spanning "
            "the full 0–100 percentile range — report the full panel by default, "
            "then the consensus (and the between-person difference, if several "
            "genomes). Follow this method:\n\n"
            "1. **Resolve the trait.** Use `search_traits` / `trait_info` to get the "
            "ontology ID (EFO or MONDO). If several traits match, confirm which one.\n"
            "2. **Confirm ancestry.** Percentiles are only meaningful when the "
            "reference panel matches each person's genetic ancestry. Ask (or note the "
            "default EUR assumption) and pass it as `superpopulation`. Flag mismatches.\n"
            "3. **By-trait computation.** Pass raw VCF paths directly; "
            "`normalize_vcf` is optional and must not be inserted as a prerequisite. "
            "Call `compute_prs_by_trait(trait_id, "
            "samples=[...], interpret=True, "
            "superpopulation=<ancestry>)`. Default `profile` is `'all'` (every "
            "associated score). Read each report's `filter_summary` / `n_filtered`. "
            "Pass `profile='curated'` only if asked for a shortlist.\n"
            "4. **Compare when there are 2+ genomes.** Pass the returned "
            "`result_paths` to `compare_genomes`. The headline is the median "
            "in-scope percentile. Do not declare a winner until you know whether a "
            "high percentile is favorable for this trait.\n"
            "5. **Read shortlist concordance.** Do the surviving high-quality models "
            "AGREE? Note `weight_mass_coverage` (C_wt) and `percentile_reliable`.\n"
            "6. **Reusable write-up.** Call `build_prs_prompt(result_paths=...)` and "
            "follow that prompt (or `interpret_trait_results`).\n"
            "7. **Give the user the HTML report.** If `compute_prs_by_trait` or "
            "`plot_trait_panel` returned `html_link`, your reply MUST include that "
            "exact target as a markdown link and explicitly tell the user to open "
            "the interactive report. Never paste the HTML.\n"
            "8. **Poll, do not retry.** `compute_prs_by_trait` returns a PRSJob. "
            "If status is queued or running, call `prs_job_status(job_id, "
            "wait_seconds=25)` until done or failed. Never start a second identical "
            "compute — the server reuses the in-flight job.\n"
            "9. **State caveats.** Coverage, ancestry match, quality tier, and that a "
            "PRS is one predisposition factor among many — not a diagnosis. For "
            "disease traits with a z-score, call `absolute_risk`.\n"
        )

    @mcp.prompt
    def interpret_prs_result(pgs_id: str, trait: str, percentile: str = "", score: str = "") -> str:
        """Prompt template: interpret one PGS result for one genome.

        Prefer ``build_prs_prompt(kind='score')`` when you have a saved report.
        For several people, interpret each genome separately or use
        ``build_prs_prompt`` / ``compare_genomes`` on the full set.
        """
        header = (
            f"Interpret this Polygenic Risk Score (PRS) result for a citizen scientist.\n\n"
            f"Trait: {trait}\n"
            f"PGS ID: {pgs_id}  https://www.pgscatalog.org/score/{pgs_id}/\n"
        )
        if percentile:
            header += f"Percentile: {percentile}\n"
        if score:
            header += f"Raw PRS value: {score}\n"
        return (
            header + "\n"
            "Please try to use the PGS Catalog page link above for extra context. "
            "If you cannot access it, say that clearly instead of inventing details.\n\n"
            "Structure your response as follows (under 250 words):\n"
            "1. **Verdict** — one bold sentence naming the person if several genomes "
            "are in play (e.g. 'This genome's genetic score for [trait] is moderately "
            "elevated (74th percentile) with moderate confidence.')\n"
            "2. **Key numbers** — 2-4 bullet points: percentile meaning, match "
            "quality, model confidence in plain language.\n"
            "3. **Context** — 1-2 sentences: what this trait IS (health, behavioral, "
            "physical, cognitive — do NOT assume health), how much genetics vs "
            "environment matters, why PRS is one factor among many.\n"
            "4. **What to do** — 1-2 sentences: only if actionable (screening for "
            "health traits). For non-health traits, say no action is needed and why.\n"
            "Citizen scientist audience — clarity and honesty over length.\n\n"
            "After the main section, you MAY add a clearly separated section "
            "(use a horizontal rule ---) with additional commentary: caveats, "
            "ancestry considerations, trait-specific biology, or links to further "
            "reading. This optional section has no word limit but should earn its "
            "length — only include it if you have genuinely useful additional context."
        )

    @mcp.prompt
    def interpret_trait_results(trait: str, n_models: str = "", best_pgs_id: str = "") -> str:
        """Prompt template: interpret one trait across models, for one genome or several.

        Prefer ``build_prs_prompt`` (and ``compare_genomes`` when 2+ reports exist)
        — those produce the same write-up as ``prs prompt`` / the UI Ask-AI buttons.
        """
        header = f'Interpret these combined Polygenic Risk Score (PRS) results for "{trait}".\n\n'
        if n_models:
            header += f"Models computed: {n_models}\n"
        if best_pgs_id:
            header += (
                f"Most reliable model: {best_pgs_id}  "
                f"https://www.pgscatalog.org/score/{best_pgs_id}/\n"
            )
        return (
            header + "\n"
            "Please try to use the PGS Catalog page link above for extra context. "
            "If you cannot access it, say that clearly instead of inventing details.\n\n"
            "If several genomes were scored, lead with the between-person comparison "
            "(median in-scope percentile per person via `compare_genomes`); do not "
            "collapse them into one 'your score'. Check trait directionality before "
            "calling anyone higher or lower.\n\n"
            "Structure your response as follows (under 300 words):\n"
            "1. **Verdict** — one bold sentence (e.g. 'Five models consistently "
            "place this genome's [trait] score in the top 10% with moderate "
            "confidence.' or, for a comparison, 'Anton is higher than Livia on the "
            "median usable models.').\n"
            "2. **Model agreement** — 2-3 bullet points: do models agree, percentile "
            "spread, which model is most reliable and why. Never say 'best of' on "
            "direction-dependent traits.\n"
            "3. **What the percentile means** — 1-2 sentences in plain language. "
            "This is a genetic predisposition score, not a measurement of the trait "
            "itself.\n"
            "4. **Confidence** — 1-2 sentences: combine model coverage, quality "
            "tier, and number of high-quality models into an honest statement.\n"
            "5. **Context & actions** — 1-2 sentences: what this trait IS (health, "
            "behavioral, physical, cognitive — do NOT assume health), and whether "
            "any action makes sense. For non-health traits, say no action is needed.\n"
            "Citizen scientist audience — clarity and honesty over length.\n\n"
            "After the main section, you MAY add a clearly separated section "
            "(use a horizontal rule ---) with additional commentary: caveats, "
            "ancestry considerations, trait-specific biology, or links to further "
            "reading. This optional section has no word limit but should earn its "
            "length — only include it if you have genuinely useful additional context."
        )
