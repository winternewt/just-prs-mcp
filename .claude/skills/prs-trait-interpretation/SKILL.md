---
name: prs-trait-interpretation
description: >-
  Produce an interpretable polygenic-risk read for one trait from one or more
  personal genome VCFs using the just-prs MCP server. Use when a user asks to
  "compute PRS for <trait>", "what's my genetic risk for <trait>", "compare
  Anton and Livia on <trait>", or to turn a by-trait score panel into a
  trustworthy shortlist. Thin wrapper over `interpret_prs_for_trait` and
  `build_prs_prompt`.
---

# PRS trait interpretation

A raw by-trait PRS panel can be 100+ scores whose percentiles for the *same
person on the same trait* span the full 0–100 range — mostly a
coverage/ancestry artifact, not real signal. Do **not** dump the panel. Trim it
to a trustworthy shortlist and report the consensus. When several genomes are
in play, compare **medians** (via `compare_genomes`), not a single "best" model.

The canonical methodology is the server-side MCP prompt
**`interpret_prs_for_trait`**. The reusable write-up text is
**`build_prs_prompt`** (same output as `prs prompt` / the UI Ask-AI buttons).

## The recipe

1. **Resolve the trait.** `search_traits` / `trait_info` → the ontology ID (EFO
   or MONDO). If several match, confirm which one with the user.
2. **Confirm ancestry.** Percentiles are only meaningful when the reference
   panel matches each person's genetic ancestry. Call `vcf_metainfo` first —
   it detects WGS/array/gVCF + genome build and infers the sample's
   super-population, returning `recommended_superpopulation` and
   `recommended_reference_restoration`. Or pass `superpopulation="auto"` to
   `compute_prs_by_trait` to infer ancestry once per genome. Flag mismatches;
   never hide them.
3. **By-trait computation.** Always a list — one genome is fine:
   `compute_prs_by_trait(trait_id, samples=["Anton=<path>"],
   superpopulation=<ancestry or "auto">)`. Several genomes:
   `samples=["Anton=<path>", "Livia=<path>"]`. `interpret` defaults to True.
   `profile` defaults to `"all"` (every associated score). Pass
   `profile="curated"` only if the user asks for a shortlist. Pass raw VCF
   paths directly. Do **not** insert `normalize_vcf` as a prerequisite; it is
   only an optional optimization for intentional repeated reuse. If
   `list_genomes` already exposes a normalized Parquet, use that path.
   `reference_restoration` defaults to `"auto"` (recovers absent-hom-ref
   coverage on WGS/array). Read each report's `filter_summary` / `n_filtered`.
4. **Compare when there are 2+ genomes.** Pass the returned `result_paths` to
   `compare_genomes`. The headline number is the **median** in-scope percentile.
   Do not declare a winner until you know whether a high percentile is favorable
   for this trait.
5. **Read shortlist concordance.** Do the surviving high-quality models agree?
   Note `weight_mass_coverage` (C_wt) and `percentile_reliable`.
6. **Reusable write-up.** `build_prs_prompt(result_paths=...)` — follow that
   prompt (or `interpret_trait_results`). For one PGS ID use `kind="score"`.
7. **State caveats.** Coverage, ancestry match, quality tier, and that a PRS is
   one predisposition factor among many — not a diagnosis. For disease traits
   with a z-score, call `absolute_risk`.

## Visualizing the panel (required when a report exists)

`compute_prs_by_trait` auto-saves every genome and returns `result_paths`.
Pass that list to **`plot_trait_panel(result_paths)`** — it writes the
just-prs HTML report (`prs plot trait -o *.html`). `compute_prs_by_trait`
also returns the same fields when models have percentiles.

**REQUIRED:** if the tool result has **`html_link`**, your reply MUST include
that exact target as a markdown link and explicitly tell the user to open the
interactive report. It is an HTTP URL on Streamable HTTP and a `file://` URI
on local stdio. Do not skip the link, merely report that a file was saved,
fetch it, or paste the HTML.

`compute_prs_by_trait` returns a `PRSJob`. If `status` is `queued` or
`running`, poll `prs_job_status(job_id, wait_seconds=25)` until `done` or
`failed`. Do not start a second identical compute. When `done`, read
`html_link` and `result` (`result_paths`, `reports`).

## Write-up

Prefer the prompt from `build_prs_prompt` over improvising. Clarity and honesty
over length.

## Caveats baked into the data (know these)

- **Coverage (F15/F22, resolved upstream + wired):** genome-wide scores used to
  match only ~50% of a full WGS callset from absent hom-ref genotypes;
  `reference_restoration="auto"` now recovers most of that gap. `C_wt` /
  `percentile_reliable` remain your honesty signals for whatever coverage is
  left — lean on them, and mention the recovery when reporting coverage.
- **Development ancestry (F19, partially resolved):** sample-ancestry inference
  (`vcf_metainfo`, `superpopulation="auto"`) and the reference-panel ancestry
  (`reference_panel_ancestry`) are both surfaced now. A score's *training*
  ancestry still isn't exposed, and the 3-way score×sample×panel coherence
  veto is deferred — mention this limit when ancestry coherence matters.
