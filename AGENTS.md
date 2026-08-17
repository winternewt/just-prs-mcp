# AGENTS.md

Guidance for coding agents (Claude Code, Cursor, Codex, Antigravity, …) working
in this repository. Humans: see `README.md`.

## What this is

An MCP server wrapping the **just-prs** library (PGS Catalog + polygenic risk
score computation). Built on **uv + FastMCP**. It started life as a generic
FastMCP template; the cake demo has been replaced with real PRS tools, but the
template's patterns (mode gating, structured I/O, in-memory tests) are kept.

## Pre-configured Test Genomes

For testing, benchmarking, or demonstration purposes, two public whole-genome sequencing (WGS) datasets are pre-configured in the server's `download_sample_genome` tool:

- **Anton Kulaga's Genome** (CC0 / Public Domain): [Zenodo Record 18370498](https://zenodo.org/records/18370498)
  - VCF File: `antonkulaga.vcf` (~482 MB)
  - Parameter: `sample="anton"`
- **Livia Zaharia's Genome** (CC-BY-4.0): [Zenodo Record 19487816](https://zenodo.org/records/19487816)
  - VCF File: `SIMHIFQTILQ.hard-filtered.vcf.gz` (~349 MB)
  - Parameter: `sample="livia"`

### Quick Play for Agents:
If you are asked to demonstrate or test any PRS computation or VCF normalization, you can download and use these genomes automatically:
1. Call `download_sample_genome(sample="anton")` or `download_sample_genome(sample="livia")`.
2. The download can take several minutes. It **auto-normalizes by default** (`auto_normalize=True`), so on success `data` carries both `path` (raw VCF) and `normalized_path` (reusable Parquet). Pass `auto_normalize=False` for the raw VCF only.
3. Compute tools accept `data["path"]` directly. The normalized path is only an optional fast path for repeated reuse: pass it to `compute_prs` / `compute_prs_batch` (as `genotypes_path`), or to `compute_prs_by_trait` as `samples=["Label=<normalized_path>"]` (one genome is a one-element list).

Both the download and the normalization are idempotent (size-matched VCF / existing Parquet are reused; `reused_cache` / `normalized_reused` flag the hit). A user's own **local** VCF does **not** need an explicit `normalize_vcf` call: pass it directly to compute. Use `normalize_vcf` only when deliberately creating a reusable Parquet or applying custom normalization filters; check `list_genomes` first for an existing cached Parquet.
Multi-score tools transparently prepare/reuse that cache by default
(`PRS_MCP_AUTO_CACHE_VCF_FOR_BATCH=true`). Arbitrary local VCF cache names include
a hash of the resolved source path, so same-basename files from different
families cannot collide. Reuse requires readable Parquet at least as new as the
VCF; custom filter configurations get distinct suffixed cache paths.

## Commands (prefer these)

```bash
uv sync                              # install deps (incl. dev)
uv sync --extra reference            # + pgenlib (reference/pgen tools; Linux/WSL)
uv run pytest                        # tests (fast, in-memory — no network)
uv run ruff check .                  # lint
uv run ruff format .                 # format
uv run pyright                       # type-check
uv run just-prs-mcp stdio            # run over stdio
uv run just-prs-mcp stdio --mode extended   # full surface
uv run just-prs-mcp http --port 3011 # run over HTTP
uv run fastmcp dev fastmcp.json      # MCP Inspector (interactive)
uv run pack plugin                   # minimal Cowork/Code plugin ZIP
```

`just <recipe>` wraps all of the above if `just` is installed.

**Always run `uv run pytest` and `uv run ruff check .` after changing code.**

## Architecture (read before editing)

- `src/just_prs_mcp/server.py` — `build_server(mode, settings)` factory wires
  everything; module-level `mcp` is the instance `fastmcp`/Smithery discover.
  Typer CLI + graceful shutdown live here too.
- `src/just_prs_mcp/settings.py` — `pydantic-settings` (`PRS_MCP_*`); all fields
  default, so the server **never** requires env at boot.
- `src/just_prs_mcp/plugin_package.py` — deterministic minimal plugin ZIP builder;
  packages only Claude metadata, skills, README, and license (never the checkout).
- `src/just_prs_mcp/client.py` — shared construction of `PRSCatalog` /
  `PGSCatalogClient` (honoring the configured cache dir + genome build) and small
  polars→dict adapters. **Use these helpers; don't construct just-prs objects ad hoc.**
- `src/just_prs_mcp/tools/` — tools grouped by module/tier (see below).
- `src/just_prs_mcp/models.py` — Pydantic tool I/O. Reuses just-prs's own
  `PRSResult` / `AbsoluteRisk` / `ScoreInfo` / `TraitInfo` directly where they fit;
  defines summary models for things just-prs returns as polars frames.
- `tests/` — in-memory `Client(transport=build_server(...))`.

## The mode axis (the core pattern)

**Mode (essentials vs extended)** controls which tools *exist*.
- Essentials (`tools/catalog.py`, `tools/compute.py`) are registered in **every** mode,
  including single-score, batch, and by-trait PRS computation.
- Extended (`tools/extended.py`, `tools/reference.py`) are registered **only**
  when `mode == "extended"` (`PRS_MCP_MODE` or `--mode`).
- Why: a smaller default tool list = less context pollution for the agent. The
  extended tier is also where slow / heavyweight / optional-dependency tools live.

There is **no auth tier** — just-prs needs no API key. The one credentialed tool
(`push_catalog_to_hf`) resolves a token from `PRS_MCP_HF_TOKEN` / `HF_TOKEN` per
call and returns a friendly `OpResult(success=False)` if none is set.

### Mode → tool map (F23)

- **Essentials (always on):**
  - `tools/catalog.py`: `search_scores`, `score_info`, `best_performance`,
    `search_traits`, `trait_info`.
  - `tools/compute.py`: `normalize_vcf`, `download_sample_genome`, `list_genomes`,
    `vcf_metainfo` (WGS/array/gVCF + genome-build detection paired with population/
    ancestry inference; recommends `reference_restoration` + `superpopulation`),
    `compute_prs`, `compute_prs_batch`, `compute_prs_by_trait` (`samples` is always
    a 1+ list; `profile="all"` by default; `profile`/`min_match_rate`/`min_auroc`/`build`/
    `ancestry` filters). All three compute tools take `reference_restoration`
    (default `"auto"` — detection-driven absent-hom-ref recovery, F15/F22) +
    `genotype_input_mode`; `compute_prs_by_trait` also accepts
    `superpopulation="auto"` (infer once per genome, F19). Then
    `percentile`, `absolute_risk`, `assess_quality`, `compare_genomes`,
    `build_prs_prompt`, `plot_trait_panel`, `prs_job_status`, `list_prs_jobs`.
    Long scoring/download tools return a `PRSJob`; poll `prs_job_status`.
    Prompts: `compute_prs_for_trait`,
    `interpret_prs_for_trait`, `interpret_prs_result`, `interpret_trait_results`.
- **Extended only (`PRS_MCP_MODE=extended` / `--mode extended`):**
  - `tools/extended.py`: `normalize_array`, `download_scoring_file`,
    `list_pgs_ids`, `download_all_metadata`, `bulk_download_scores`,
    `prevalence_info`, `absolute_risk_bundle`, `push_catalog_to_hf`.
  - `tools/reference.py`: `download_reference_panel`, `reference_score`,
    `reference_score_batch`, `pgen_read_pvar`, `pgen_read_psam`, `pgen_score`.

Essentials tools that bump the gate surface a `needs_extended` breadcrumb (e.g.
`compute_prs_by_trait` sets `needs_extended` + `needs_extended_hint` when raw
`min_match_rate` / `min_auroc` knobs are used). There is deliberately **no**
client→server VCF upload/fetch tool — see dogfooding F24 (privacy/compliance).

## How to add a tool

1. Pick the module/tier: catalog or compute (essentials), extended, or reference.
2. Add a function inside the matching `register_*` function with type hints, a
   docstring (becomes the description), and `ToolAnnotations`
   (`readOnlyHint`/`idempotentHint`/`openWorldHint`).
3. Return a Pydantic model (from `models.py`, or a reused just-prs model) for
   structured output.
4. Long essentials work (`compute_prs_by_trait`, `compute_prs_batch`,
   `normalize_vcf`, `download_sample_genome`) → return a `PRSJob` via
   `jobs.submit` and let the agent poll `prs_job_status`. Cheap validation
   (missing file, bad `limit` / `superpopulation`) still `raise ToolError`
   in the request. Do **not** mark tools `task=True`. Isolated native work
   goes through `native_worker.run_native_workload`; remaining blocking
   native tools keep `_run_sync_with_heartbeat`.
5. Construct just-prs objects via the `client` helpers, not directly.
6. Add a test in `tests/` using the in-memory client.

## Conventions

- Keep the **essentials** surface small and obvious.
- **Malformed / missing-file input → `raise ToolError`.** Recoverable states with
  useful payloads (download outcomes, missing credential, optional dep absent)
  → return `OpResult(success=False)` (or a clear `ToolError` for `pgenlib`).
- Server-side logs use stdlib `logging` and **must** go to stderr
  (`logging_setup.py`) so stdio JSON-RPC stays clean. A rotating file log is
  also written to `<cache>/logs/mcp.log` (override `PRS_MCP_LOG_FILE`, or
  `off` to disable). `ToolCallLogMiddleware` records `tool start` / `tool done`
  / `tool crash` with a traceback. Client-facing messages use
  `ctx.info`/`ctx.report_progress`.
- Long scoring/download tools return a `PRSJob` immediately. Poll
  `prs_job_status(job_id, wait_seconds=25)` until `done`/`failed`. Identical
  in-flight args reuse the same job. `JobStore` and
  `ScoringWorkloadMiddleware` share one semaphore
  (`PRS_MCP_MAX_CONCURRENT_SCORING_JOBS=1`).
- VCF normalization and multi-score DuckDB/Polars work run in a one-shot
  `python -m just_prs_mcp.native_worker` subprocess by default
  (`PRS_MCP_ISOLATE_NATIVE_SCORING=true`). The child writes a typed JSON
  envelope and the parent captures stderr into `<cache>/logs/mcp.log`.
  Failures are classified as `exception` (structured Python), `protocol`
  (missing/malformed result), `signal` (native/abort), or `timeout`.
  Recursively bisect a PGS batch only on a confirmed `signal` scoring exit;
  other classes return one actionable error for the whole span. A native
  SIGSEGV must fail that genome batch and leave the MCP transport alive;
  tests may disable isolation to keep monkeypatched fake catalogs in-process.
- Trait report tools return `html_link` as the primary delivery field (HTTP URL
  or local `file://` URI). User-facing replies must include it as a Markdown link
  and tell the user to open the interactive report. HTML-generation failure is
  optional-output failure: preserve the score/JSON results and return `html_error`.
- Pin to the **installed** just-prs API (currently >=0.9.0) — verify signatures
  against the installed wheel, not an unpublished source tree (they can diverge
  under the same version number). E.g. `PRSCatalog.compute_prs_batch` returns a
  `PRSBatchResult` and accepts `genotypes_lf`. Multi-sample prompts come from
  `just_prs.viz.build_prs_ai_prompt(..., multi_user_results=...)`.
- Line length 100; ruff rules in `pyproject.toml`.

## Testing notes

just-prs hits the PGS Catalog / EBI FTP / HuggingFace on first use, so CI tests
cover the **MCP wiring** (registration, mode gating, structured output, error
handling) and pure-logic tools (`assess_quality`) — **not** just-prs correctness,
which has its own real-data suite. Keep tests network-free; mark any genuine
round-trip `@pytest.mark.network`.

Agno natural-query tests live in `tests/test_agent.py` (`@pytest.mark.integration`).
They drive the real MCP tool surface through an LLM — never wrap `just-prs`
directly. Queries must be **user-voice** (what a citizen scientist would type).
Do not script tool names, argument lists, or poll instructions in the prompt —
those belong in agent instructions. A pass means the agent resolved the
question: a usable answer plus the expected tool calls.
Catalog-only: `uv run pytest tests/test_agent.py -m "integration and not slow"`.
Full two-genome scoring: add `and slow` (needs `PRS_MCP_AGENT_API_KEY` + network).
`test_agent_compares_intelligence_via_stdio` is the Cursor-path check: Agno
spawns `just-prs-mcp stdio` (isolation on, `PRSJob` poll) instead of in-memory
FastMCP. It must finish through `compute_prs_by_trait` → polling →
`compare_genomes`. Deterministic worker coverage lives in
`tests/test_dogfooding_fixes.py` (real subprocess success/exception/stderr/
signal, crash bisection, and stdio crash-survival).

## Long-running tools

Cursor (and other current MCP clients) apply a hard deadline to a single
`tools/call`. Heartbeats do not reset that deadline. The essentials tools that
can run for minutes therefore return a `PRSJob` immediately:

- `compute_prs_by_trait`, `compute_prs_batch`, `normalize_vcf`,
  `download_sample_genome`

Poll with `prs_job_status(job_id, wait_seconds=25)` until `done` or `failed`.
`wait_seconds` keeps one poll under typical client timeouts. When `done`,
read `html_link` and `result` (the original payload). Do not start a second
identical compute — the server reuses the in-flight job. `list_prs_jobs`
recovers a `job_id` after a client timeout.

A 2-second grace window (`PRS_MCP_JOB_GRACE_SECONDS`) lets fast jobs finish
inside the submitting call so unit tests still see `status=done`.

Extended/reference tools and single-score `compute_prs` still block
`tools/call`. Do not advertise `task=True`. Native work stays isolated
(`PRS_MCP_ISOLATE_NATIVE_SCORING=true`) and serialized.

## Known issues & deferred fixes

Findings carry stable `F#` IDs that cross-reference across the three docs below.
As a finding's state changes, **move** it to the right file (don't duplicate) — a
single `F#` may appear in two files (wrapper-resolved *and* its upstream remainder).

- `docs/dogfooding.md` — running log of *open* quirks/bugs/UX gaps found by
  dogfooding the server end-to-end. Read it before touching the tool surface.
- `docs/previous_issues.md` — dogfooding findings already **resolved in the
  wrapper**, each with its resolution and code pointer. Check here before
  re-investigating a finding that looks fixed.
- `docs/just-prs-pending-fixes.md` — the subset of those findings that need an
  **upstream `just-prs` library** change (or real-data verification) before the
  wrapper can fully resolve them; each notes the defensive wrapper mitigation
  already in place. Add new upstream-blocked items here, not just in code TODOs.
  Current priorities: **F15/F22** (the ~50% WGS coverage gap) are **resolved
  upstream in `just-prs` 0.7.6 + wired** — reference-allele restoration
  (`reference_restoration`, default `"auto"`) recovers absent-hom-ref loci; real-data
  coverage re-measurement is the recommended confirmation. **F19** sample-ancestry
  inference is now shipped + wired (`vcf_metainfo`, `superpopulation="auto"`); only
  the 3-way score×sample×panel coherence **veto** (`K_anc`) stays deferred P3. The
  remaining open items are **F20** (composite quality gate `Q`) and the minor **F16**
  (associated-ID count reconciliation).

## Optional extras

- **Reference / pgen**: `uv sync --extra reference` (pgenlib; Linux/WSL only).
- **Smithery deploy**: follow https://smithery.ai/docs/build/publish — needs
  `smithery.yaml` (`runtime: python`) + `[tool.smithery].server` in
  `pyproject.toml`. Local: `uv run smithery dev` / `uv run start`.
