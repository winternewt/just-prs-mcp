# Pending just-prs fixes from MCP dogfooding

These findings came from `docs/dogfooding.md`. They need changes in the
underlying `just-prs` library or real-data verification before the MCP wrapper can
fully resolve them. The wrapper now includes defensive mitigations where possible.

> **2026-06-22 upstream sweep.** `just-prs` **0.4.8** was published and pinned. Its
> RESOLVED foundations items — **F9** (reliability metadata), **F10**, **F11**, **F12**
> — were verified against the installed wheel and **moved to `docs/previous_issues.md`**.
> What remains below is genuinely still pending/deferred upstream. F9's coverage
> *normalization* remainder is tracked under **F15**; F20 keys on the now-shipped C_wt
> metric but its composite-quality gate is still future work.
>
> **2026-06-22 Batch 2 — now released in `just-prs` 0.4.9 and pinned.** **F4**
> (genome-build detection + `build_mismatch`) and **F23** (`genotypes_lf` on
> `PRSCatalog.compute_prs`) were verified against the 0.4.9 wheel, adopted in the wrapper,
> and **moved to `docs/previous_issues.md`**. **F19** is **PARTIALLY RESOLVED**: the
> percentile reference-panel ancestry now ships and the wrapper surfaces it (see below) —
> the entry stays here because per-score development ancestry, sample-ancestry inference,
> and the coherence veto are still deferred (P3).
>
> **2026-07-23 upstream sweep — `just-prs` bumped to 0.7.6 and pinned.** The big
> coverage + ancestry items landed upstream and are now **wired into the wrapper**:
> - **F15 / F22 — RESOLVED (upstream + wrapper).** Reference-allele restoration ships
>   (`reference_restoration` on `compute_prs` / `compute_prs_batch`,
>   `PRSCatalog.prepare_reference_universe`, `ReferenceUniverse`, `RestorationScope`).
>   All three compute tools now default `reference_restoration="auto"` (WGS → whole
>   universe, array → its `Chip`, else off) and echo the resolved scope; the result's
>   `variants_ref_resolved_panel` / `variants_ref_resolved_fasta` counters quantify the
>   recovery. **Moved to `docs/previous_issues.md`.** *Real-data coverage
>   re-measurement (does WGS jump from ~50% toward ~100%?) is still the recommended
>   confirmation before declaring the number itself closed.*
> - **F19 — sample-ancestry half RESOLVED (upstream + wrapper).** `PRSCatalog.infer_ancestry`
>   (pure-Python, HF-pulled model) is wired into a new `vcf_metainfo` tool (paired with
>   WGS/array/gVCF detection) and into `compute_prs_by_trait(superpopulation="auto")`.
>   Only the 3-way score×sample×panel coherence **veto** (`K_anc`) stays deferred P3;
>   the slimmed entry stays below.

## F2 — Trait search should be tokenized/fuzzy

**Status: PENDING (not addressed in `just-prs` `main`).** No library change yet; the
wrapper mitigation below is the only thing in play. Lives in the REST client, outside
the scoring-foundations scope.

`PGSCatalogClient.search_traits("diabetes mellitus type 2")` misses
`MONDO_0005148` because the REST search is exact-substring and the synonym is
punctuated as `diabetes mellitus, type 2`.

Wrapper mitigation: `search_traits` retries normalized/order-adjusted terms and
filters broad fallback matches by tokens.

Library fix: make the REST/client trait search token-aware or fuzzy enough that
punctuation and word order are not load-bearing. Ideally return did-you-mean
candidates when no exact substring matches.

## F13 — RefCall/hom-ref handling — TESTED & RULED OUT

Status: **resolved by testing (2026-06-21).** Re-normalized the dogfooding VCF
**without** `pass_filters` (6,139,024 variants retained vs 4,725,262 with PASS)
and re-scored `PGS000014`: match_rate **0.3768** (unfiltered) vs **0.3744**
(PASS) — effectively identical (2,606,490 vs 2,590,167 matched). Dropping the
~1.41M `RefCall`/hom-ref records is **not** the cause of low coverage. No
library change needed for this hypothesis; the percentile reliability flag (F9)
is the relevant safeguard. The real driver of low coverage is F15.

## F15 — Genome-wide scores only overlap ~50% of a full WGS callset — RESOLVED (0.7.6 + wrapper)

**Status: RESOLVED upstream (`just-prs` 0.7.6) and wired — moved to
`docs/previous_issues.md`.** The recovery plan from the `refcall-resolution` branch
shipped: reference-allele restoration resolves the REF base at absent scoring positions
(reference-panel `.pvar` + GRCh38 FASTA universe, HF-pulled) so a locus the sample is
confidently hom-ref at scores as dose-0/2 instead of falling into
`variants_unscorable_absent`. The wrapper turns it on by default via
`reference_restoration="auto"` on `compute_prs` / `compute_prs_batch` /
`compute_prs_by_trait`. F13 (RefCall) and F18 (build) were already ruled out as drivers;
F22 (gVCF ref blocks) is the same fix and is closed alongside. *Open remainder:*
real-data re-measurement that WGS coverage actually climbs toward ~100% (the counters
`variants_ref_resolved_panel` / `variants_ref_resolved_fasta` make it measurable).


## F16 — `get_trait` associated-ID count vs `compute_prs_by_trait` denominator (minor / deferred)

**Status: DEFERRED (not addressed in `just-prs` `main`).** Low-priority reconciliation;
untouched by the scoring-foundations round.

`trait_info(MONDO_0005148)` returned ~195 `associated_pgs_ids`, but
`compute_prs_by_trait` (no children) scored **220**. The two counts come from
different retrieval paths; reconcile so the trait's directly-associated score
count is consistent across tools. Low priority — defer until the above land.

## F18 — Genome build of origin does NOT predict coverage — RULED OUT as the F15 driver

Status: **ruled out by sampling (2026-06-21).** Tested the hypothesis that the
~50% genome-wide coverage (F15) is liftover/harmonization loss on GRCh37→GRCh38
uplifts. Pulled `genome_build` for 18 T2D scores spanning the coverage range:
15 GRCh37, 2 GRCh38, 1 "NR". The two **GRCh38-native** scores (PGS004840, PGS005032)
landed at match_rate **0.37** and **0.47** — squarely inside the GRCh37 cloud
(0.25–0.57), not above it. Build does not separate high- from low-coverage scores.

Consequence: a "prefer GRCh38, drop GRCh37 uplifts" filter is the wrong primary
lever — it would discard ~90% of this panel (incl. the only reliable score and
every high-AUROC model) without improving coverage. Like F13/RefCall, this is a
ruled-out cause for F15; the real driver remains the variant-matching/harmonization
audit in F15.

## F19 — Ancestry is never surfaced or checked (development ancestry + reference-panel ancestry) — PRIORITY

**Status: MOSTLY RESOLVED — only the 3-way coherence veto (`K_anc`) stays DEFERRED
(P3).** Three of the four ancestry axes now ship and are wired:
- **Percentile reference-panel ancestry** (0.4.9): `PercentileResult.ancestry` / `panel`;
  the `percentile` tool + `TraitScoreRow.reference_panel_ancestry` surface it
  (`_percentile_result` / `_trait_score_row`, `tools/compute.py`).
- **Evaluation ancestry** (`ancestry_broad`) flows via `PerformanceInfo`
  (F11 / `attach_performance`).
- **Sample genetic-ancestry inference — NOW SHIPPED (0.7.6) + WIRED.** Pure-Python,
  HF-pulled `PRSCatalog.infer_ancestry` (no plink2/peddy/somalier) is exposed by the new
  `vcf_metainfo` tool (paired with WGS/array/gVCF detection) and by
  `compute_prs_by_trait(superpopulation="auto")`, which infers the sample super-pop once
  and uses it for every percentile (`tools/compute.py`).

*Still DEFERRED (P3, research):* the automatic **veto** that cross-checks
score-development × sample × reference-panel ancestry and down-weights an incoherent
percentile (`K_anc`). The data to build it now exists (dev ancestry via
`development_ancestry()`, sample ancestry via `infer_ancestry`), but the combined
coherence gate is not implemented. The developer can now *name* all three ancestries;
the automatic mismatch judgment is the remaining gap.

The single largest interpretability gap. Many PGS Catalog T2D scores are developed
for non-EUR ancestries (e.g. `DPRISM_…trainedforAFR`, PGS005334 = EAS), yet
neither a score's **development ancestry** nor the **percentile reference panel's
ancestry** is exposed by `score_info`, `compute_prs`, or the trait report.
Scoring a EUR-ancestry sample against an EAS-trained model *and* a EUR reference
panel is triply incoherent — this ancestry mismatch is a primary reason
percentiles for the same person on the same trait span the full 0→100 range
(arguably more than coverage; see F15).

Library fix: surface per-score development/evaluation ancestry (it's in the PGS
Catalog `Ancestry Distribution` metadata) and the reference-panel ancestry used
for a percentile; ideally warn when score-development, sample, and panel
ancestries disagree.

Wrapper mitigation (partial, wrapper-actionable): the percentile path already
knows which panel it used — surface that panel ancestry and flag obvious
mismatches; expose ancestry as a `TraitScoreRow` column once the library returns
it (tracked as a report column in dogfooding F21).

### F19/F21 column slice — development ancestry, dev sample size, and `is_harmonized` aren't in the cleaned scores sheet *(upstream, wrapper-blocked)*

> **2026-06-26 upstream update — RESOLVED in `just-prs` (branch `f19-f21-dev-ancestry`, pending release + wrapper adoption).** All three axes now ship from the library:
> - **`is_harmonized`** already landed earlier (commit `11ce238`): `score_info_row(pgs_id, genome_build=)` returns a build-relative `is_harmonized`.
> - **Development ancestry + dev sample size** now ship via a new cleaned parquet `score_development_ancestry.parquet`, built by `cleanup.clean_score_development_samples()` from the `score_development_samples` sheet (one row per `pgs_id`). It exposes `dev_ancestry_broad` (dominant, sample-weighted), `dev_ancestries`, `dev_ancestry_distribution` (JSON `{ancestry: fraction}` — the structured input the coherence veto needs), `dev_is_multi_ancestry`, `dev_sample_size` (larger of GWAS/training stage totals), and per-stage `gwas_ancestry_broad`/`training_ancestry_broad`. `PRSCatalog.development_ancestry(pgs_id=None)` is the accessor; `scores()` left-joins the lean scalars and `score_info_row()` merges the full breakdown. Synced to HF (`data/metadata/`) and validated by the Dagster `check_dev_ancestry_valid` check.
> - **Note on PGS005334**: the real development sheet shows it is a large multi-ancestry GWAS (~67% European / ~22% East Asian), not "EAS-trained" as earlier guessed — exactly the kind of honest surfacing F19 wanted.
>
> **Wrapper action remaining:** bump the `just-prs` pin to the release carrying this, then join `development_ancestry()` columns onto `TraitScoreRow` (`_score_metadata_map` / `_trait_score_row`, `tools/compute.py`). The score×sample×panel coherence **veto** (`K_anc`) stays deferred P3 — the data to build it is now available, but sample genetic-ancestry inference is still out of scope.

The MCP wrapper's F21 work added `genome_build`, `variants_number`, and `weight_type`
columns to the trait report (all live in `just-prs`'s cleaned scores sheet —
`cleanup._SCORES_COLUMN_RENAME`, mapping `Number of Variants → n_variants`,
`Type of Variant Weight → weight_type`). Three filterable axes the dogfooding recipe
wants are **not** in that sheet, so the wrapper leaves them null:

- **Per-score development ancestry** — lives in the PGS Catalog "Ancestry Distribution"
  (GWAS + Dev) metadata, which `just-prs` does not currently clean/expose. This is the
  F19 development-ancestry slice; without it the wrapper can only surface the
  *reference-panel* ancestry, not the *training* ancestry, so the score×sample×panel
  coherence veto stays unbuildable.
- **Development (training) sample size** — same sheet; distinct from the *evaluation*
  `n_individuals` already surfaced via `best_performance` / `PerformanceInfo`.
- **`is_harmonized`** — there is no such column in the cleaned scores sheet at all
  (`_score_summary` reads a key that never exists, so `score_info.is_harmonized` is
  always null). Either derive it (native `genome_build` vs the harmonized build actually
  scored) or add it to the cleaned sheet.

Library fix: clean + expose the Ancestry Distribution sheet (development ancestry +
dev sample size, keyed by `pgs_id`) and either populate or derive `is_harmonized`. The
wrapper will join them onto `TraitScoreRow` the moment they are available
(`_score_metadata_map` / `_trait_score_row`, `tools/compute.py`).

## F27 — No per-individual reference distribution to plot a true cohort histogram *(upstream; blocks the richest plot)*

> **2026-06-24 upstream update — `just-prs` 0.4.13 shipped a native `just_prs.viz` module
> (Altair), but the F27 blocker stands.** Anton's 0.4.13 (commit `23ea970`) adds
> `just_prs.viz` with `plot_prs_bell_curve`, `plot_prs_multi_ancestry`, `plot_trait_scores`,
> `plot_prs_percentile_strip`, `save_chart`, and `save_trait_report` (rich HTML trait report
> with stats cards + AI-prompt buttons), plus `prs plot trait` CLI flags (`--fuzzy`,
> `--all-ancestries`, `--ancestries`, `--no-cache`) and result caching. The multi-ancestry
> overlay is a genuine improvement — it uses **real per-ancestry `(mean, std)`** from the
> reference distributions (distinct shifted/scaled curves, not identical N(0,1)). **But this
> is still the theoretical-normal approximation, computed via `_bell_curve_data(mean, std)`
> from the aggregated `ReferenceDistribution` summary — no per-individual accessor was added**
> (`grep reference_individual_scores` → absent; `reference.py` still exposes only
> `aggregate_distributions` / `ancestry_distribution_stats`). So the F27 ask is **unchanged**:
> the empirical 2,504-individual cohort histogram is still impossible without a new
> per-individual scores accessor. Net effect: the library now ships its own theoretical-curve
> viz (overlapping the wrapper's `plot_trait_panel`), but the *richer* empirical-histogram
> plot both surfaces want remains blocked on the accessor below.

**Status: NEW (2026-06-23), from the remote-deployment plotting pass.** The MCP wrapper
now ships `plot_trait_panel`, which returns a **Plotly figure spec (JSON)** the client
renders — a *theoretical* normal curve with one marker per scored model placed at its
percentile (marker shape = quality tier, color = reliability/outlier), mirroring the
existing prs-ui `bell_curve` data shape (`prs-ui/prs_ui/mixin.py`,
`_quality_marker_shape` / `_bell_curve_marker` / the `percentile_chart` dict). That works
with today's data and needs no server-side render dependency.

What it **cannot** do today is the more informative chart: a **histogram of the 2,504
1000G reference individuals' scores with the user's score marked**. The library exposes
only *aggregated* per-superpopulation summary stats (`ReferenceDistribution`: mean / std /
p5 / p25 / p75 / p95, `models.py`) and per-superpop percentiles — not the per-individual
PRS values. The per-individual scores exist on disk
(`cache/reference_scores/{panel}/{pgs_id}/`) but `aggregate_distributions` /
`ancestry_distribution_stats` (`reference.py` ~2459–2610) only return the summary.

**Recommended exposure (`just-prs` core, code at `/data/sources/just-prs`):** add a public
accessor returning the per-individual reference scores for a (pgs_id, superpopulation),
e.g.

```python
# just_prs/prs_catalog.py (or reference.py)
def reference_individual_scores(
    self, pgs_id: str, superpopulation: str | None = None, panel: str = "1000g"
) -> pl.LazyFrame:
    """Per-individual reference PRS: columns (iid, superpopulation, prs_score)."""
```

backed by the already-cached `reference_scores/{panel}/{pgs_id}/` parquet (no recompute,
no download). With that, the wrapper can add a `plot_prs_distribution(pgs_id, score)` tool
that builds an empirical histogram + the user's marker — far more interpretable than the
theoretical curve.

**Recommended exposure (prs-ui — has a UI update due):** the Reflex app's `bell_curve`
renderer currently consumes the `percentile_chart` dict (theoretical curve + markers). To
show the empirical cohort, have prs-ui consume the new `reference_individual_scores`
LazyFrame and render a histogram trace (one per superpopulation, optionally faceted) with
the user's score as a vertical rule — reusing the existing quality→shape / reliability→
color encoding for the user's marker. This keeps the MCP `plot_trait_panel` JSON and the
prs-ui chart fed from the **same** library accessor, so they can't drift. Until the
accessor lands, both surfaces stay on the theoretical-normal approximation.

## F20 — Coverage reliability gate is absolute and perversely selects trivially small scores — extends F9/F15

**Status: PARTIALLY RESOLVED — the inverting metric shipped in `just-prs` **0.4.8**
(verified 2026-06-22); the composite gate that consumes it is still future work.**

*What was addressed.* A flat count-based coverage gate ranked a fully-matched 3-SNP toy
above a genome-wide AUROC-0.84 model at 50% count coverage — high count-coverage
correlated with *no* predictive validity.

*How exactly.* The new weight-mass coverage `C_wt` (`weight_mass_coverage` on
`PRSResult`) is **scale-free and self-penalizing in the right direction**: each variant
contributes in proportion to `|β|`, so a 3-SNP score that misses one variant craters its
`C_wt`, whereas a genome-wide score whose matched variants carry most of `Σ|β|` scores
well even at modest count coverage. `percentile_full`'s reliability verdict keys on
`C_wt` (not the count match-rate), so the "trivially small score is the only reliable
one" inversion no longer holds. (The `C_wt` metric and `percentile_full` verdict are now
confirmed shipped in 0.4.8 — see the F9 entry in `previous_issues.md`.)

*What to expect from new just-prs.* Rank/gate on `weight_mass_coverage`, not
`match_rate`, when judging whether a score is informative for an individual.
**Still pending:** folding `C_wt` together with within-genome stability, HWE coherence,
ancestry coherence, and the validity prior into a single composite per-(score×genome)
quality `Q`, and retiring the legacy count-based `percentile_reliable` gate entirely —
that is the posterior-`Q` work (roadmap P4), not yet implemented.

The `percentile_reliable` ≥90%-match gate (F9) passes only tiny scores: in the
T2D panel **all 11** scores with ≥70% coverage have 3–30 variants and **no AUROC**
(the lone "reliable" PGS000856 is a **3-SNP** score). Every genome-wide model with
real predictive power (AUROC 0.73–0.84) sits at ~50% coverage and is flagged
unreliable. So a flat coverage gate inverts quality: high coverage ⟺ trivially
small score ⟺ no predictive validity.

Library/wrapper fix: judge coverage **relative to score type/size** (a genome-wide
score near its achievable ceiling is more trustworthy than a 3-SNP score at 100%),
or add a distinct "high coverage but low information" flag so a near-null toy score
isn't reported as the one trustworthy result. Pairs with the F15 coverage-normalized
scoring.
