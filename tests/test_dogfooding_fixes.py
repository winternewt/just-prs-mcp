"""Regression coverage for MCP wrapper fixes from dogfooding."""

from __future__ import annotations

from pathlib import Path

import pytest
from just_prs.models import TraitInfo

from just_prs_mcp.models import NormalizeResult, OpResult, TraitPRSReports
from tests.job_helpers import unwrap_job


class _HeartbeatContext:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def info(self, message: str) -> None:
        self.messages.append(message)


async def test_run_sync_with_heartbeat_keeps_idle_clients_alive() -> None:
    import time

    from just_prs_mcp.tools.compute import _run_sync_with_heartbeat

    context = _HeartbeatContext()
    result = await _run_sync_with_heartbeat(
        lambda: (time.sleep(0.04), "done")[1],
        ctx=context,  # type: ignore[arg-type]
        message="still working",
        interval=0.01,
    )

    assert result == "done"
    assert context.messages
    assert set(context.messages) == {"still working"}


async def test_native_worker_success_uses_fresh_subprocess() -> None:
    import os

    from just_prs_mcp.native_worker import WorkerKind, run_native_workload

    context = _HeartbeatContext()
    first = await run_native_workload(
        WorkerKind.PROBE,
        {"action": "success"},
        ctx=context,
        message="still isolated",
        interval=0.01,
    )
    assert first["pid"] != os.getpid()

    second = await run_native_workload(
        WorkerKind.PROBE,
        {"action": "success"},
        ctx=context,
        message="replacement worker",
        interval=0.01,
    )
    assert second["pid"] != os.getpid()
    assert second["pid"] != first["pid"]


async def test_native_worker_captures_structured_exception() -> None:
    from just_prs_mcp.native_worker import (
        NativeWorkerError,
        WorkerFailureKind,
        WorkerKind,
        run_native_workload,
    )

    context = _HeartbeatContext()
    with pytest.raises(NativeWorkerError) as caught:
        await run_native_workload(
            WorkerKind.PROBE,
            {"action": "exception", "message": "duckdb setup failed"},
            ctx=context,
            message="worker should raise",
            interval=0.01,
        )
    assert caught.value.kind is WorkerFailureKind.EXCEPTION
    assert not caught.value.is_native_crash
    assert "duckdb setup failed" in str(caught.value)
    assert caught.value.error_type == "RuntimeError"


async def test_native_worker_captures_stderr() -> None:
    from just_prs_mcp.native_worker import NativeWorkerError, WorkerKind, run_native_workload

    context = _HeartbeatContext()
    printed = await run_native_workload(
        WorkerKind.PROBE,
        {"action": "stderr", "message": "hello from isolated worker"},
        ctx=context,
        message="worker should print",
        interval=0.01,
    )
    assert "pid" in printed

    with pytest.raises(NativeWorkerError) as caught:
        await run_native_workload(
            WorkerKind.PROBE,
            {"action": "exception", "message": "boom with traceback"},
            ctx=context,
            message="worker should raise",
            interval=0.01,
        )
    assert "boom with traceback" in caught.value.stderr
    assert "RuntimeError" in caught.value.stderr


async def test_native_worker_classifies_signal_exit() -> None:
    from just_prs_mcp.native_worker import (
        NativeWorkerError,
        WorkerFailureKind,
        WorkerKind,
        run_native_workload,
    )

    context = _HeartbeatContext()
    with pytest.raises(NativeWorkerError) as caught:
        await run_native_workload(
            WorkerKind.PROBE,
            {"action": "signal"},
            ctx=context,
            message="worker should abort",
            interval=0.01,
        )
    assert caught.value.kind is WorkerFailureKind.SIGNAL
    assert caught.value.is_native_crash
    assert caught.value.signal_number is not None
    assert "preserved" in str(caught.value)


def test_restoration_scope_roundtrip() -> None:
    from just_prs.chip_coverage import Chip

    from just_prs_mcp.native_worker import dump_restoration, load_restoration

    assert load_restoration(dump_restoration(True)) is True
    assert load_restoration(dump_restoration(False)) is False
    assert load_restoration(dump_restoration(Chip.GSA_V3)) is Chip.GSA_V3
    path = Path("custom-scope.parquet")
    assert load_restoration(dump_restoration(path)) == path


async def test_native_worker_crash_isolates_one_pgs_without_losing_others(
    monkeypatch,
) -> None:
    from just_prs.models import PRSResult

    from just_prs_mcp.native_worker import WorkerKind
    from just_prs_mcp.native_worker import run_native_workload as real_run
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools import compute as compute_mod

    async def _fake_process(kind, payload, **kwargs):
        pgs_ids = payload["pgs_ids"]
        if "PGS_BAD" in pgs_ids:
            await real_run(WorkerKind.PROBE, {"action": "signal"}, **kwargs)
        return _batch_result(
            [
                PRSResult(
                    pgs_id=pgs_id,
                    score=1.0,
                    variants_matched=1,
                    variants_total=1,
                    match_rate=1.0,
                )
                for pgs_id in pgs_ids
            ]
        ).model_dump(mode="json")

    monkeypatch.setattr(compute_mod, "run_native_workload", _fake_process)
    context = _HeartbeatContext()
    result = await compute_mod._compute_catalog_batch(
        Settings(isolate_native_scoring=True),
        vcf_path="sample.vcf",
        genotypes_path="sample.parquet",
        pgs_ids=["PGS_GOOD_1", "PGS_BAD", "PGS_GOOD_2"],
        genome_build="GRCh38",
        genotype_input_mode="auto",
        attach_performance=True,
        reference_restoration=False,
        ctx=context,  # type: ignore[arg-type]
        heartbeat_message="still working",
    )

    assert [item.pgs_id for item in result.results] == ["PGS_GOOD_1", "PGS_GOOD_2"]
    assert result.failed_ids == ["PGS_BAD"]
    assert result.n_ok == 2 and result.n_failed == 1
    failed = next(item for item in result.outcomes if item.pgs_id == "PGS_BAD")
    assert "other trait scores were preserved" in (failed.error or "")
    assert any("splitting" in message for message in context.messages)


async def test_native_worker_python_failure_does_not_bisect(monkeypatch) -> None:
    from just_prs_mcp.native_worker import NativeWorkerError, WorkerFailureKind
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools import compute as compute_mod

    async def _fake_process(kind, payload, **kwargs):
        raise NativeWorkerError(
            WorkerFailureKind.EXCEPTION,
            "Native worker RuntimeError: worker init failed",
            workload=str(kind),
            pgs_ids=list(payload["pgs_ids"]),
            error_type="RuntimeError",
        )

    monkeypatch.setattr(compute_mod, "run_native_workload", _fake_process)
    context = _HeartbeatContext()
    result = await compute_mod._compute_catalog_batch(
        Settings(isolate_native_scoring=True),
        vcf_path="sample.vcf",
        genotypes_path="sample.parquet",
        pgs_ids=["PGS_GOOD_1", "PGS_BAD", "PGS_GOOD_2"],
        genome_build="GRCh38",
        genotype_input_mode="auto",
        attach_performance=True,
        reference_restoration=False,
        ctx=context,  # type: ignore[arg-type]
        heartbeat_message="still working",
    )

    assert result.results == []
    assert result.failed_ids == ["PGS_GOOD_1", "PGS_BAD", "PGS_GOOD_2"]
    assert result.n_failed == 3
    assert all("worker init failed" in (item.error or "") for item in result.outcomes)
    assert not any("splitting" in message for message in context.messages)


async def test_stdio_server_survives_native_worker_termination(tmp_path) -> None:
    from fastmcp.client import Client
    from fastmcp.client.transports import StdioTransport

    from just_prs_mcp.agent import stdio_mcp_server_params
    from just_prs_mcp.settings import Settings

    vcf = tmp_path / "tiny.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
    settings = Settings(
        cache_dir=str(tmp_path),
        isolate_native_scoring=True,
        job_grace_seconds=0.0,
        log_file="off",
    )
    params = stdio_mcp_server_params(settings)
    env = dict(params.env or {})
    env["PRS_MCP_TEST_WORKER_ACTION"] = "signal"
    transport = StdioTransport(
        command=params.command,
        args=list(params.args or []),
        env=env,
        keep_alive=False,
    )
    async with Client(transport) as client:
        submitted = (
            await client.call_tool(
                "compute_prs_batch",
                {"vcf_path": str(vcf), "pgs_ids": ["PGS000001"]},
            )
        ).data
        assert submitted.job_id
        assert submitted.status in {"queued", "running", "failed"}
        polled = submitted
        for _ in range(20):
            if polled.status in {"done", "failed"}:
                break
            polled = (
                await client.call_tool(
                    "prs_job_status",
                    {"job_id": submitted.job_id, "wait_seconds": 1},
                )
            ).data
        assert polled.status == "failed"
        error = (polled.error or polled.message or "").lower()
        assert "signal" in error or "abrt" in error or "preserved" in error
        quality = (await client.call_tool("assess_quality", {"match_rate": 0.9, "auroc": 0.8})).data
        assert quality.quality_label
        tools = {tool.name for tool in await client.list_tools()}
        assert "prs_job_status" in tools


class FakeRestClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def search_traits(self, term: str, limit: int = 25) -> list[TraitInfo]:
        self.calls.append(term)
        if term == "diabetes mellitus type 2":
            return []
        if term in {"diabetes mellitus, type 2", "diabetes"}:
            return [_trait()]
        return []

    def get_trait(self, efo_id: str) -> TraitInfo:
        return _trait(trait_id=efo_id)


class FakeCatalog:
    def percentile_full(
        self,
        prs_score: float,
        pgs_id: str,
        ancestry: str = "EUR",
        mean: float = 0.0,
        std: float | None = None,
        panel: str = "1000g",
        weight_mass_coverage: float | None = None,
    ):
        from just_prs.models import PercentileResult

        # Mirror the library: a low C_wt flips reliability and attaches a caveat.
        reliable = True
        caveat = ""
        if weight_mass_coverage is not None and weight_mass_coverage < 0.20:
            reliable = False
            caveat = (
                f"Only {weight_mass_coverage * 100:.0f}% of this score's effect-weight "
                "mass was matched in this genome (C_wt)."
            )
        return PercentileResult(
            percentile=0.0,
            method="reference_panel",
            z_score=-3.5,
            reference_mean=0.0,
            reference_std=1.0,
            reliable=reliable,
            caveat=caveat,
            ancestry=ancestry.upper(),
            panel=panel,
        )


def _trait(trait_id: str = "MONDO_0005148") -> TraitInfo:
    return TraitInfo(
        id=trait_id,
        label="type 2 diabetes mellitus",
        description="A type 2 diabetes trait.",
        url="https://example.test/trait",
        trait_categories=["Disease"],
        trait_synonyms=["diabetes mellitus, type 2"],
        associated_pgs_ids=["PGS000001", "PGS000002"],
        child_associated_pgs_ids=["PGS000003"],
    )


async def test_trait_info_accepts_trait_id_and_efo_id(essentials_client, monkeypatch):
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeRestClient)

    by_trait_id = await essentials_client.call_tool("trait_info", {"trait_id": "MONDO_0005148"})
    by_efo_id = await essentials_client.call_tool("trait_info", {"efo_id": "EFO_0001645"})

    assert by_trait_id.data.id == "MONDO_0005148"
    assert by_efo_id.data.id == "EFO_0001645"


async def test_search_traits_defaults_to_counts_and_retries_empty_query(
    essentials_client,
    monkeypatch,
):
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeRestClient)

    result = await essentials_client.call_tool(
        "search_traits", {"term": "diabetes mellitus type 2"}
    )

    assert result.data[0].id == "MONDO_0005148"
    assert result.data[0].n_associated == 2
    assert result.data[0].n_child_associated == 1
    assert not hasattr(result.data[0], "associated_pgs_ids")


async def test_search_traits_can_return_full_pgs_id_arrays(essentials_client, monkeypatch):
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeRestClient)

    result = await essentials_client.call_tool(
        "search_traits", {"term": "diabetes", "include_pgs_ids": True}
    )

    assert result.data[0].associated_pgs_ids == ["PGS000001", "PGS000002"]
    assert result.data[0].child_associated_pgs_ids == ["PGS000003"]


async def test_percentile_low_coverage_is_unreliable(essentials_client, monkeypatch):
    """F9/F20: a low weight-mass coverage (C_wt) flags the percentile unreliable,
    and the true z-score / reference stats are surfaced (F12)."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCatalog())

    result = await essentials_client.call_tool(
        "percentile",
        {"prs_score": 14.944, "pgs_id": "PGS000014", "weight_mass_coverage": 0.15},
    )

    assert result.data.percentile == 0.0
    assert result.data.reliable is False
    assert "C_wt" in result.data.caveat
    assert result.data.z_score == -3.5
    assert result.data.reference_std == 1.0
    # F19: the reference-panel ancestry actually used is surfaced.
    assert result.data.reference_panel_ancestry == "EUR"
    assert result.data.reference_panel == "1000g"


class FakeReportRest:
    """Rest client whose trait carries three associated PGS IDs."""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def get_trait(self, trait_id: str) -> TraitInfo:
        return TraitInfo(
            id=trait_id,
            label="type 2 diabetes mellitus",
            description=None,
            url="https://example.test/trait",
            trait_categories=[],
            trait_synonyms=[],
            associated_pgs_ids=["PGS000001", "PGS000002", "PGS000003"],
            child_associated_pgs_ids=[],
        )


def _batch_result(results):
    """Wrap PRSResults in a PRSBatchResult, mirroring just-prs's batch return shape."""
    from just_prs.models import PRSBatchResult

    return PRSBatchResult(
        results=results,
        outcomes=[],
        n_total=len(results),
        n_ok=len(results),
        n_failed=0,
        failed_ids=[],
    )


class FakeBatchCatalog:
    """Catalog whose batch scoring returns deterministic, varied match rates."""

    _RATES = {"PGS000001": 0.95, "PGS000002": 0.40, "PGS000003": 0.70}

    def compute_prs_batch(
        self,
        vcf_path,
        pgs_ids,
        genome_build,
        genotype_input_mode="auto",
        genotypes_lf=None,
        attach_performance=False,
        reference_restoration=False,
    ):
        from just_prs.models import PRSResult

        return _batch_result(
            [
                PRSResult(
                    pgs_id=pgs_id,
                    score=1.0,
                    variants_matched=int(1000 * self._RATES[pgs_id]),
                    variants_total=1000,
                    match_rate=self._RATES[pgs_id],
                )
                for pgs_id in pgs_ids
            ]
        )


async def test_compute_prs_by_trait_top_n_trims_and_ranks(essentials_client, monkeypatch, tmp_path):
    """F14: top_n returns the best-covered rows, accounts for omissions, aggregates all."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeReportRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeBatchCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    result = await essentials_client.call_tool(
        "compute_prs_by_trait",
        # profile="all": exercise top_n trimming itself, not the curated criteria.
        # interpret=False: ranking/trimming, plus the interpret=False breadcrumb.
        {
            "trait_id": "MONDO_0005148",
            "samples": [str(vcf)],
            "top_n": 2,
            "profile": "all",
            "interpret": False,
        },
    )
    report = unwrap_job(result.data, TraitPRSReports).reports[0]
    # Opting out of interpretation is flagged, not silent (the message-(6) footgun).
    assert "interpret=True" in report.summary

    assert report.n_scored == 3
    assert report.n_returned == 2
    assert report.n_omitted == 1
    # Ranked best-coverage first; the 0.40 score is trimmed, not an arbitrary one.
    assert [row.pgs_id for row in report.rows] == ["PGS000001", "PGS000003"]
    assert report.mean_match_rate == pytest.approx((0.95 + 0.40 + 0.70) / 3)


class FakePerfCatalog:
    """Batch catalog that attaches PerformanceInfo when asked; no best_performance method,
    so any per-score round-trip fallback would raise (and surface as a regression)."""

    def compute_prs_batch(
        self,
        vcf_path,
        pgs_ids,
        genome_build,
        genotype_input_mode="auto",
        genotypes_lf=None,
        attach_performance=False,
        reference_restoration=False,
    ):
        from just_prs.models import EffectSizeInfo, PerformanceInfo, PRSResult

        out = []
        for pgs_id in pgs_ids:
            perf = None
            if attach_performance:
                perf = PerformanceInfo(
                    ppm_id="PPM1",
                    effect_sizes=[
                        EffectSizeInfo(name_short="OR", estimate=1.55, ci_lower=1.50, ci_upper=1.60)
                    ],
                    class_acc=[EffectSizeInfo(name_short="AUROC", estimate=0.78)],
                    sample_number=1000,
                    ancestry_broad="European",
                )
            out.append(
                PRSResult(
                    pgs_id=pgs_id,
                    score=1.0,
                    variants_matched=900,
                    variants_total=1000,
                    match_rate=0.9,
                    weight_mass_coverage=0.85,
                    performance=perf,
                    detected_genome_build="GRCh38",
                )
            )
        return _batch_result(out)

    def percentile_full(
        self,
        prs_score,
        pgs_id,
        ancestry="EUR",
        mean=0.0,
        std=None,
        panel="1000g",
        weight_mass_coverage=None,
    ):
        from just_prs.models import PercentileResult

        return PercentileResult(
            percentile=82.0,
            method="reference_panel",
            z_score=0.9,
            reference_mean=0.0,
            reference_std=1.0,
            reliable=True,
            caveat="",
            ancestry=ancestry.upper(),
            panel=panel,
        )


async def test_compute_prs_by_trait_attaches_performance(essentials_client, monkeypatch, tmp_path):
    """F11: interpret=True reads the batch-attached performance (auroc + effect size) and
    C_wt (F9/F20) without a per-score best_performance round-trip; the report surfaces the
    detected genome build (F4) and rows carry the reference-panel ancestry (F19)."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeReportRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakePerfCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    result = await essentials_client.call_tool(
        "compute_prs_by_trait",
        {"trait_id": "MONDO_0005148", "samples": [str(vcf)], "interpret": True},
    )
    report = unwrap_job(result.data, TraitPRSReports).reports[0]
    rows = report.rows

    assert rows and all(r.auroc_estimate == 0.78 for r in rows)
    assert all(r.effect_size == "OR=1.55 [1.50-1.60]" for r in rows)
    assert all(r.weight_mass_coverage == 0.85 for r in rows)
    assert all(r.percentile == 82.0 and r.percentile_reliable for r in rows)
    # F19: reference-panel ancestry surfaced per row.
    assert all(r.reference_panel_ancestry == "EUR" for r in rows)
    # F4: detected build surfaced on the report, no mismatch when it matches the scoring build.
    assert report.detected_genome_build == "GRCh38"
    assert report.build_mismatch is False


async def test_compute_prs_genotypes_path_attaches_performance(
    essentials_client, monkeypatch, tmp_path
):
    """F23: the single-score genotypes_path branch now routes through PRSCatalog.compute_prs
    (genotypes_lf + attach_performance) — no low-level free function."""
    from just_prs_mcp import client as mcp_client

    captured: dict = {}

    class FakeSingleCatalog:
        def compute_prs(
            self,
            vcf_path,
            pgs_id,
            genome_build="GRCh38",
            genotype_input_mode="auto",
            attach_performance=False,
            genotypes_lf=None,
            reference_restoration=False,
            infer_ancestry=False,
        ):
            from just_prs.models import PRSResult

            captured["genotypes_lf_is_set"] = genotypes_lf is not None
            captured["attach_performance"] = attach_performance
            return PRSResult(
                pgs_id=pgs_id,
                score=2.0,
                variants_matched=800,
                variants_total=1000,
                match_rate=0.8,
                weight_mass_coverage=0.7,
            )

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeSingleCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")
    parquet = tmp_path / "geno.parquet"
    parquet.write_bytes(b"PAR1")  # only needs to exist; scan is never executed by the fake

    result = await essentials_client.call_tool(
        "compute_prs",
        {
            "vcf_path": str(vcf),
            "pgs_id": "PGS000014",
            "genotypes_path": str(parquet),
            "attach_performance": True,
        },
    )

    assert result.data.pgs_id == "PGS000014"
    assert captured == {"genotypes_lf_is_set": True, "attach_performance": True}


class FakeRiskFromScoreCatalog:
    """Records how absolute_risk_bundle routed: raw score vs z-score."""

    def __init__(self) -> None:
        self.from_score_args: dict | None = None

    def absolute_risk_from_score(
        self, pgs_id, score, ancestry="EUR", sex=None, weight_mass_coverage=None, panel="1000g"
    ):
        from just_prs.models import AbsoluteRiskBundle

        self.from_score_args = {
            "pgs_id": pgs_id,
            "score": score,
            "ancestry": ancestry,
            "weight_mass_coverage": weight_mass_coverage,
        }
        return AbsoluteRiskBundle(agreement="single")


async def test_absolute_risk_bundle_from_raw_score(extended_client, monkeypatch):
    """F12: a raw score routes through absolute_risk_from_score (true-z chain), no
    caller-supplied z-score needed."""
    from just_prs_mcp import client as mcp_client

    fake = FakeRiskFromScoreCatalog()
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: fake)

    result = await extended_client.call_tool(
        "absolute_risk_bundle",
        {"pgs_id": "PGS000014", "score": 14.9, "weight_mass_coverage": 0.85},
    )

    assert result.data.agreement == "single"
    assert fake.from_score_args == {
        "pgs_id": "PGS000014",
        "score": 14.9,
        "ancestry": "EUR",
        "weight_mass_coverage": 0.85,
    }


async def test_absolute_risk_bundle_requires_score_or_z(extended_client):
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError):
        await extended_client.call_tool("absolute_risk_bundle", {"pgs_id": "PGS000014"})


async def test_download_sample_genome_unknown_sample_is_recoverable(essentials_client):
    """Bad sample alias returns an OpResult, never a protocol error, with no network."""

    result = await essentials_client.call_tool(
        "download_sample_genome", {"sample": "not-a-real-person"}
    )
    payload = unwrap_job(result.data, OpResult)

    assert payload.success is False
    assert "Unknown sample" in payload.message


# --- F25: download_sample_genome is idempotent (no re-download when cached) ---

_FAKE_VCF_BYTES = b"##fileformat=VCFv4.2\n" + b"x" * 200


class _FakeStream:
    """Async context manager mimicking httpx's streaming response."""

    def __init__(self, counter: dict) -> None:
        self._counter = counter

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    @property
    def headers(self) -> dict:
        return {"content-length": str(len(_FAKE_VCF_BYTES))}

    async def aiter_bytes(self, chunk_size: int = 1 << 20):
        self._counter["downloads"] += 1
        yield _FAKE_VCF_BYTES


class _FakeMetaResp:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {
            "files": [
                {
                    "key": "antonkulaga.vcf",
                    "size": len(_FAKE_VCF_BYTES),
                    "links": {"content": "https://example.test/antonkulaga.vcf"},
                }
            ]
        }


def _fake_async_client_factory(counter: dict):
    class _FakeAsyncClient:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc) -> None:
            return None

        async def get(self, url: str):
            return _FakeMetaResp()

        def stream(self, method: str, url: str):
            return _FakeStream(counter)

    return _FakeAsyncClient


async def test_download_sample_genome_idempotent(tmp_path, monkeypatch):
    """A second call reuses the cached VCF instead of re-streaming it (F25)."""
    import httpx
    from fastmcp.client import Client

    from just_prs_mcp.server import build_server
    from just_prs_mcp.settings import Settings

    counter = {"downloads": 0}
    monkeypatch.setattr(httpx, "AsyncClient", _fake_async_client_factory(counter))

    settings = Settings(cache_dir=str(tmp_path), isolate_native_scoring=False)
    server = build_server(mode="essentials", settings=settings)
    # auto_normalize defaults to True; pin it off here to isolate download idempotency
    # (the fake VCF bytes aren't a real VCF, so normalization isn't under test).
    base = {"sample": "anton", "auto_normalize": False}

    async with Client(transport=server) as client:
        first = unwrap_job((await client.call_tool("download_sample_genome", base)).data, OpResult)
        assert first.success is True
        assert first.data is not None
        assert first.data["reused_cache"] is False
        assert first.data["downloaded_bytes"] == len(_FAKE_VCF_BYTES)
        assert counter["downloads"] == 1

        second = unwrap_job((await client.call_tool("download_sample_genome", base)).data, OpResult)
        assert second.success is True
        assert second.data is not None
        assert second.data["reused_cache"] is True
        assert second.data["downloaded_bytes"] == 0
        assert second.data["bytes"] == len(_FAKE_VCF_BYTES)
        # No second stream — the big download was skipped.
        assert counter["downloads"] == 1

        forced = unwrap_job(
            (
                await client.call_tool(
                    "download_sample_genome",
                    {**base, "force": True},
                )
            ).data,
            OpResult,
        )
        assert forced.data is not None
        assert forced.data["reused_cache"] is False
        assert counter["downloads"] == 2


async def test_download_sample_genome_auto_normalizes_by_default(tmp_path, monkeypatch):
    """A bare download normalizes in the same call (default auto_normalize=True)."""
    import httpx
    import just_prs.normalize as jn
    from fastmcp.client import Client

    from just_prs_mcp.server import build_server
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools import compute as compute_mod

    counter = {"downloads": 0}
    monkeypatch.setattr(httpx, "AsyncClient", _fake_async_client_factory(counter))

    def _fake_normalize(src, out, config=None):
        from pathlib import Path

        Path(out).write_bytes(b"normalized")
        return Path(out)

    monkeypatch.setattr(jn, "normalize_vcf", _fake_normalize)
    monkeypatch.setattr(compute_mod, "_count_rows", lambda p: 7)

    settings = Settings(cache_dir=str(tmp_path), isolate_native_scoring=False)
    server = build_server(mode="essentials", settings=settings)
    async with Client(transport=server) as client:
        # No auto_normalize passed -> default True -> one-call compute-ready Parquet.
        res = unwrap_job(
            (await client.call_tool("download_sample_genome", {"sample": "anton"})).data,
            OpResult,
        )
        assert res.success is True
        assert res.data is not None
        assert res.data["normalized_path"].endswith("antonkulaga.parquet")
        assert res.data["n_variants"] == 7


# --- F28: normalize_vcf is idempotent (reuses an existing Parquet) ---


async def test_normalize_vcf_idempotent(tmp_path, monkeypatch):
    """An existing Parquet is reused; force and custom filters re-normalize (F28)."""
    import just_prs.normalize as jn
    from fastmcp.client import Client

    from just_prs_mcp.server import build_server
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools import compute as compute_mod

    samples = tmp_path / "samples"
    samples.mkdir()
    vcf = samples / "antonkulaga.vcf"
    vcf.write_bytes(b"##fileformat=VCFv4.2\n")
    norm_dir = tmp_path / "normalized"
    norm_dir.mkdir()
    import polars as pl

    pl.DataFrame({"chrom": ["1"], "pos": [1]}).write_parquet(norm_dir / "antonkulaga.parquet")

    calls = {"normalize": 0}

    def _fake_normalize(src, out, config=None):
        calls["normalize"] += 1
        from pathlib import Path

        Path(out).write_bytes(b"fresh parquet")
        return Path(out)

    monkeypatch.setattr(jn, "normalize_vcf", _fake_normalize)
    monkeypatch.setattr(compute_mod, "_count_rows", lambda p: 42)

    settings = Settings(cache_dir=str(tmp_path), isolate_native_scoring=False)
    server = build_server(mode="essentials", settings=settings)

    async with Client(transport=server) as client:
        # Cache hit — no re-normalization.
        first = unwrap_job(
            (await client.call_tool("normalize_vcf", {"vcf_path": str(vcf)})).data,
            NormalizeResult,
        )
        assert first.reused_cache is True
        assert first.n_variants == 42
        assert calls["normalize"] == 0

        # force=True re-normalizes.
        forced = unwrap_job(
            (await client.call_tool("normalize_vcf", {"vcf_path": str(vcf), "force": True})).data,
            NormalizeResult,
        )
        assert forced.reused_cache is False
        assert calls["normalize"] == 1

        # Custom filters bypass the cache (cached Parquet may not reflect them).
        filtered = unwrap_job(
            (await client.call_tool("normalize_vcf", {"vcf_path": str(vcf), "min_depth": 10})).data,
            NormalizeResult,
        )
        assert filtered.reused_cache is False
        assert calls["normalize"] == 2


def test_normalized_cache_paths_do_not_collide_for_same_vcf_basename(tmp_path):
    """Two unrelated mom.vcf files must never share a normalized cache entry."""
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools.compute import normalized_cache_path

    first = tmp_path / "family-a" / "mom.vcf"
    second = tmp_path / "family-b" / "mom.vcf"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("##fileformat=VCFv4.2\n")
    second.write_text("##fileformat=VCFv4.2\n")
    settings = Settings(
        cache_dir=str(tmp_path / "cache"),
        isolate_native_scoring=False,
    )

    first_cache = normalized_cache_path(settings, first)
    second_cache = normalized_cache_path(settings, second)

    assert first_cache != second_cache
    assert first_cache.name.startswith("mom-")
    assert second_cache.name.startswith("mom-")


async def test_batch_cache_is_prepared_once_without_separate_tool_call(tmp_path, monkeypatch):
    """Multi-score paths transparently create, then reuse, one normalized Parquet."""
    import just_prs.normalize as normalize_mod
    import polars as pl

    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools.compute import _ensure_normalized_cache

    source = tmp_path / "family" / "person.vcf"
    source.parent.mkdir()
    source.write_text("##fileformat=VCFv4.2\n")
    calls = 0

    def _fake_normalize(src, out, config=None):
        nonlocal calls
        calls += 1
        pl.DataFrame(
            {
                "chrom": ["1"],
                "pos": [1],
                "ref": ["A"],
                "alt": ["G"],
                "GT": ["0/1"],
            }
        ).write_parquet(out)
        return Path(out)

    monkeypatch.setattr(normalize_mod, "normalize_vcf", _fake_normalize)
    settings = Settings(
        cache_dir=str(tmp_path / "cache"),
        isolate_native_scoring=False,
    )
    context = _HeartbeatContext()

    first, first_reused = await _ensure_normalized_cache(
        settings,
        source,
        context,  # type: ignore[arg-type]
    )
    second, second_reused = await _ensure_normalized_cache(
        settings,
        source,
        context,  # type: ignore[arg-type]
    )

    assert first == second
    assert first.is_file()
    assert first_reused is False and second_reused is True
    assert calls == 1


class FakePrevalenceCatalog:
    """Catalog exposing a tiny in-memory prevalence table + score->EFO mapping."""

    def score_info_row(self, pgs_id: str) -> dict:
        return {"pgs_id": pgs_id, "trait_efo_id": "EFO_0001360"}

    def prevalence_table(self):
        import polars as pl

        return pl.LazyFrame(
            {
                "efo_id": ["EFO_0001360", "EFO_9999"],
                "trait_label": ["type 2 diabetes mellitus", "other"],
                "prevalence": [0.09, 0.01],
                "prevalence_type": ["lifetime", "point"],
                "source": ["seed", "pgs_eval"],
                "confidence": ["high", "low"],
                "xref_mondo": ["MONDO_0005148", None],
            }
        )


async def test_prevalence_info_by_pgs_id_surfaces_the_prior(extended_client, monkeypatch):
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakePrevalenceCatalog())

    result = await extended_client.call_tool("prevalence_info", {"pgs_id": "PGS000014"})

    assert result.data.resolved_efo_ids == ["EFO_0001360"]
    assert result.data.n_matches == 1
    assert result.data.rows[0].prevalence == 0.09
    assert result.data.rows[0].confidence == "high"


async def test_prevalence_info_by_mondo_trait_id(extended_client, monkeypatch):
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakePrevalenceCatalog())

    result = await extended_client.call_tool("prevalence_info", {"trait_id": "MONDO_0005148"})

    assert result.data.n_matches == 1
    assert result.data.rows[0].xref_mondo == "MONDO_0005148"


async def test_prevalence_info_requires_an_id(extended_client):
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError):
        await extended_client.call_tool("prevalence_info", {})


class FakeBundleCatalog:
    def absolute_risk_bundle(self, pgs_id: str, z_score: float, sex=None):
        from just_prs.models import AbsoluteRiskBundle, AbsoluteRiskEstimate

        est = AbsoluteRiskEstimate(
            absolute_risk=0.14,
            population_prevalence=0.09,
            risk_ratio=1.55,
            method="or_per_sd",
            method_label="OR per SD",
            confidence="moderate",
            prevalence_source="seed",
            prevalence_type="lifetime",
        )
        return AbsoluteRiskBundle(
            estimates=[est],
            best_estimate=est,
            agreement="single",
            heritability_status="unavailable",
            heritability_detail="no h2 row",
            heritability_trait_ids=[],
        )


async def test_absolute_risk_bundle_returns_all_estimates(extended_client, monkeypatch):
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeBundleCatalog())

    result = await extended_client.call_tool(
        "absolute_risk_bundle", {"pgs_id": "PGS000014", "z_score": 1.2}
    )

    assert len(result.data.estimates) == 1
    assert result.data.best_estimate.population_prevalence == 0.09
    assert result.data.estimates[0].method == "or_per_sd"


def test_zenodo_helpers_resolve_samples_and_pick_vcf():
    from just_prs_mcp.tools.compute import _pick_vcf_file, _zenodo_api_url

    anton_url, anton_label = _zenodo_api_url("anton", None)
    assert anton_url.endswith("/records/18370498")
    assert "Anton" in anton_label

    by_url, _ = _zenodo_api_url(None, "https://zenodo.org/records/19487816/")
    assert by_url.endswith("/records/19487816")

    files = [
        {"key": "readme.txt", "size": 10, "links": {"self": "u1"}},
        {"key": "small.vcf.gz", "size": 100, "links": {"self": "u2"}},
        {"key": "genome.vcf.gz", "size": 9000, "links": {"content": "u3"}},
    ]
    largest = _pick_vcf_file(files, None)
    assert largest is not None and largest["key"] == "genome.vcf.gz"
    named = _pick_vcf_file(files, "small.vcf.gz")
    assert named is not None and named["key"] == "small.vcf.gz"
    assert _pick_vcf_file([{"key": "x.txt", "size": 1, "links": {}}], None) is None


# --- F21: filterable by-trait report + curated profile + new columns ---


class FakeCuratedRest:
    """Trait carrying four associated PGS IDs for curation tests."""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def get_trait(self, trait_id: str) -> TraitInfo:
        return TraitInfo(
            id=trait_id,
            label="gout",
            description=None,
            url="https://example.test/trait",
            trait_categories=[],
            trait_synonyms=[],
            associated_pgs_ids=["PGS000001", "PGS000002", "PGS000003", "PGS000004"],
            child_associated_pgs_ids=[],
        )


class FakeCuratedCatalog:
    """Batch + metadata catalog exercising every curated criterion.

    PGS000001 good genome-wide (kept); PGS000002 toy (<10 variants, dropped);
    PGS000003 no performance evidence (dropped); PGS000004 shares PGS000001's
    publication family but has lower coverage (deduped out).
    """

    _META = {
        "PGS000001": {
            "n_variants": 500000,
            "weight_type": "beta",
            "genome_build": "GRCh38",
            "pgp_id": "PGP01",
        },
        "PGS000002": {
            "n_variants": 3,
            "weight_type": "beta",
            "genome_build": "GRCh38",
            "pgp_id": "PGP02",
        },
        "PGS000003": {
            "n_variants": 400000,
            "weight_type": "beta",
            "genome_build": "GRCh38",
            "pgp_id": "PGP03",
        },
        "PGS000004": {
            "n_variants": 480000,
            "weight_type": "beta",
            "genome_build": "GRCh37",
            "pgp_id": "PGP01",
        },
    }
    _HAS_PERF = {"PGS000001", "PGS000002", "PGS000004"}
    _COV = {"PGS000001": 0.85, "PGS000002": 0.95, "PGS000003": 0.85, "PGS000004": 0.60}

    def infer_ancestry(self, **kwargs):
        class _Inference:
            superpopulation = "EUR"
            confidence = 0.95

        return _Inference()

    def score_info_row(self, pgs_id: str):
        row = self._META.get(pgs_id)
        return {"pgs_id": pgs_id, **row} if row else None

    def compute_prs_batch(
        self,
        vcf_path,
        pgs_ids,
        genome_build,
        genotype_input_mode="auto",
        genotypes_lf=None,
        attach_performance=False,
        reference_restoration=False,
    ):
        from just_prs.models import EffectSizeInfo, PerformanceInfo, PRSResult

        out = []
        for pgs_id in pgs_ids:
            perf = None
            if attach_performance and pgs_id in self._HAS_PERF:
                perf = PerformanceInfo(
                    ppm_id="PPM1",
                    effect_sizes=[
                        EffectSizeInfo(name_short="OR", estimate=1.55, ci_lower=1.50, ci_upper=1.60)
                    ],
                    class_acc=[EffectSizeInfo(name_short="AUROC", estimate=0.78)],
                    sample_number=1000,
                    ancestry_broad="European",
                )
            out.append(
                PRSResult(
                    pgs_id=pgs_id,
                    score=1.0,
                    variants_matched=int(1000 * self._COV[pgs_id]),
                    variants_total=1000,
                    match_rate=0.9,
                    weight_mass_coverage=self._COV[pgs_id],
                    performance=perf,
                    detected_genome_build="GRCh38",
                )
            )
        return _batch_result(out)

    def percentile_full(
        self,
        prs_score,
        pgs_id,
        ancestry="EUR",
        mean=0.0,
        std=None,
        panel="1000g",
        weight_mass_coverage=None,
    ):
        from just_prs.models import PercentileResult

        return PercentileResult(
            percentile=82.0,
            method="reference_panel",
            z_score=0.9,
            reference_mean=0.0,
            reference_std=1.0,
            reliable=True,
            caveat="",
            ancestry=ancestry.upper(),
            panel=panel,
        )


async def test_compute_prs_by_trait_profile_all_populates_columns(
    essentials_client, monkeypatch, tmp_path
):
    """F21: default profile='all' returns every score and joins the new catalog columns."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    result = await essentials_client.call_tool(
        "compute_prs_by_trait",
        {"trait_id": "MONDO_0005393", "samples": [str(vcf)], "interpret": True},
    )
    report = unwrap_job(result.data, TraitPRSReports).reports[0]

    assert report.profile == "all"
    assert report.n_scored == 4 and report.n_returned == 4 and report.n_filtered == 0
    by_id = {r.pgs_id: r for r in report.rows}
    assert by_id["PGS000001"].variants_number == 500000
    assert by_id["PGS000001"].weight_type == "beta"
    assert by_id["PGS000001"].genome_build == "GRCh38"
    assert report.needs_extended is False


async def test_compute_prs_by_trait_curated_applies_criteria(
    essentials_client, monkeypatch, tmp_path
):
    """F21: curated drops toy / no-evidence / dup-family scores and reports why."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    result = await essentials_client.call_tool(
        "compute_prs_by_trait",
        {
            "trait_id": "MONDO_0005393",
            "samples": [str(vcf)],
            "interpret": True,
            "profile": "curated",
        },
    )
    report = unwrap_job(result.data, TraitPRSReports).reports[0]

    # Trait-level counts still reflect all four computed scores.
    assert report.profile == "curated"
    assert report.n_scored == 4
    # Only the genome-wide, performance-backed, best-in-family score survives.
    assert [r.pgs_id for r in report.rows] == ["PGS000001"]
    assert report.n_filtered == 3
    assert report.filter_summary and "dropped 3" in report.filter_summary


async def test_compute_prs_by_trait_raw_knobs_set_needs_extended(
    essentials_client, monkeypatch, tmp_path
):
    """F23: passing a raw filter knob flips the needs_extended breadcrumb + hint."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    result = await essentials_client.call_tool(
        "compute_prs_by_trait",
        {
            "trait_id": "MONDO_0005393",
            "samples": [str(vcf)],
            "interpret": True,
            "profile": "all",
            "min_auroc": 0.5,
        },
    )
    report = unwrap_job(result.data, TraitPRSReports).reports[0]

    assert report.needs_extended is True
    assert report.needs_extended_hint and "extended" in report.needs_extended_hint


async def test_plot_trait_panel_writes_just_prs_html(essentials_client, monkeypatch, tmp_path):
    """F27: plot_trait_panel writes the just-prs trait HTML report and returns its path."""
    from pathlib import Path

    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    batch = unwrap_job(
        (
            await essentials_client.call_tool(
                "compute_prs_by_trait",
                {
                    "trait_id": "MONDO_0005393",
                    "samples": [str(vcf)],
                    "interpret": True,
                    "profile": "all",
                },
            )
        ).data,
        TraitPRSReports,
    )
    assert batch.result_paths and batch.n_samples == 1
    assert batch.html_path
    compute_html = Path(batch.html_path)
    assert compute_html.is_file()
    assert "Ask" in compute_html.read_text()

    plot = (
        await essentials_client.call_tool(
            "plot_trait_panel",
            {"result_paths": batch.result_paths},
        )
    ).data

    assert plot.n_markers == 4  # all four scored rows carry a percentile
    html = Path(plot.html_path)
    assert html.is_file()
    text = html.read_text()
    assert "Ask" in text
    assert "vega" in text.lower() or "Vega" in text


async def test_compute_prs_by_trait_auto_ancestry_writes_html(
    essentials_client, monkeypatch, tmp_path
):
    """The literal 'auto' must resolve before plotting and never reach just-prs viz."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")
    batch = unwrap_job(
        (
            await essentials_client.call_tool(
                "compute_prs_by_trait",
                {
                    "trait_id": "MONDO_0005393",
                    "samples": [str(vcf)],
                    "interpret": True,
                    "profile": "all",
                    "superpopulation": "auto",
                    "reference_restoration": "off",
                },
            )
        ).data,
        TraitPRSReports,
    )

    assert batch.reports[0].superpopulation == "EUR"
    assert batch.html_error is None
    assert batch.html_path and Path(batch.html_path).is_file()
    assert batch.html_link == Path(batch.html_path).resolve().as_uri()


async def test_compute_prs_by_trait_html_failure_preserves_scores(
    essentials_client, monkeypatch, tmp_path
):
    """Optional visualization failures must not discard a successful trait analysis."""
    from just_prs_mcp import client as mcp_client
    from just_prs_mcp.tools import compute as compute_mod

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())

    def _broken_html(*args, **kwargs):
        raise ValueError("one quarantined PGS has no plot distribution")

    monkeypatch.setattr(compute_mod, "_write_trait_html", _broken_html)
    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")
    batch = unwrap_job(
        (
            await essentials_client.call_tool(
                "compute_prs_by_trait",
                {
                    "trait_id": "MONDO_0005393",
                    "samples": [str(vcf)],
                    "interpret": True,
                    "profile": "all",
                    "reference_restoration": "off",
                },
            )
        ).data,
        TraitPRSReports,
    )

    assert batch.reports[0].n_scored == 4
    assert batch.result_paths and all(Path(path).is_file() for path in batch.result_paths)
    assert batch.html_path is None and batch.html_link is None
    assert "quarantined PGS" in (batch.html_error or "")
    assert "scores and JSON reports succeeded" in batch.summary


async def test_compute_prs_by_trait_isolates_one_interpretation_failure(
    essentials_client, monkeypatch, tmp_path
):
    """One malformed PGS interpretation keeps its raw score and the other model results."""
    from just_prs_mcp import client as mcp_client
    from just_prs_mcp.tools import compute as compute_mod

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())
    original = compute_mod._trait_score_row

    def _flaky_row(*args, **kwargs):
        result = kwargs["result"]
        if result.pgs_id == "PGS000002" and kwargs["interpret"]:
            raise ValueError("bad percentile metadata")
        return original(*args, **kwargs)

    monkeypatch.setattr(compute_mod, "_trait_score_row", _flaky_row)
    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")
    batch = unwrap_job(
        (
            await essentials_client.call_tool(
                "compute_prs_by_trait",
                {
                    "trait_id": "MONDO_0005393",
                    "samples": [str(vcf)],
                    "interpret": True,
                    "profile": "all",
                    "reference_restoration": "off",
                },
            )
        ).data,
        TraitPRSReports,
    )

    rows = {row.pgs_id: row for row in batch.reports[0].rows}
    assert batch.reports[0].n_scored == 4
    assert rows["PGS000002"].status == "scored"
    assert rows["PGS000002"].score == 1.0
    assert rows["PGS000002"].percentile is None
    assert "raw PRS retained" in (rows["PGS000002"].error or "")
    assert rows["PGS000001"].percentile == 82.0


async def test_compute_prs_by_trait_scores_every_sample(essentials_client, monkeypatch, tmp_path):
    """samples is always a list — two genomes yield two saved reports."""
    from just_prs_mcp import client as mcp_client

    monkeypatch.setattr(mcp_client, "make_rest_client", FakeCuratedRest)
    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeCuratedCatalog())

    anton = tmp_path / "anton.vcf"
    livia = tmp_path / "livia.vcf"
    anton.write_text("##fileformat=VCFv4.2\n")
    livia.write_text("##fileformat=VCFv4.2\n")

    batch = unwrap_job(
        (
            await essentials_client.call_tool(
                "compute_prs_by_trait",
                {
                    "trait_id": "MONDO_0005393",
                    "samples": [f"Anton={anton}", f"Livia={livia}"],
                    "interpret": True,
                    "profile": "all",
                },
            )
        ).data,
        TraitPRSReports,
    )

    assert batch.n_samples == 2
    assert batch.sample_labels == ["Anton", "Livia"]
    assert len(batch.reports) == 2
    assert len(batch.result_paths) == 2
    assert all(path.endswith(".json") for path in batch.result_paths)
    assert [r.genome_label for r in batch.reports] == ["Anton", "Livia"]


async def test_interpret_prs_for_trait_prompt_registered(essentials_client):
    """F21: the methodology prompt ships server-side for every client."""
    names = {p.name for p in await essentials_client.list_prompts()}
    assert "interpret_prs_for_trait" in names


async def test_score_info_variants_number_reads_n_variants(essentials_client, monkeypatch):
    """F21: score_info surfaces variants_number from the cleaned 'n_variants' column
    (previously always null because the wrong key was read)."""
    from just_prs_mcp import client as mcp_client

    class _MetaCatalog:
        def score_info_row(self, pgs_id):
            return {"pgs_id": pgs_id, "n_variants": 123456, "weight_type": "beta"}

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: _MetaCatalog())

    result = await essentials_client.call_tool("score_info", {"pgs_id": "PGS000001"})
    assert result.data.variants_number == 123456


# ---------------------------------------------------------------------------
# Reference restoration + WGS/ancestry detection (F15/F22/F19 wiring)
# ---------------------------------------------------------------------------


def test_resolve_restoration_scope_vocabulary():
    """The MCP reference_restoration string maps to just-prs RestorationScope values."""
    from fastmcp.exceptions import ToolError
    from just_prs.chip_coverage import Chip

    from just_prs_mcp.tools.compute import _resolve_restoration_scope, _scope_label

    assert _resolve_restoration_scope("off", "wgs", None) is False
    assert _resolve_restoration_scope("wgs", "unknown", None) is True
    assert _resolve_restoration_scope("gsa_v3", "unknown", None) is Chip.GSA_V3
    # auto is detection-driven.
    assert _resolve_restoration_scope("auto", "wgs", None) is True
    assert _resolve_restoration_scope("auto", "genotyping_array", "gsa_v3") is Chip.GSA_V3
    assert _resolve_restoration_scope("auto", "unknown", None) is False
    assert _resolve_restoration_scope(None, "wgs", None) is True
    assert _scope_label(False) == "off" and _scope_label(True) == "wgs"
    assert _scope_label(Chip.GSA_V3) == "gsa_v3"
    with pytest.raises(ToolError):
        _resolve_restoration_scope("not-a-chip", "unknown", None)


def test_classify_input_type_thresholds():
    from just_prs_mcp.tools.compute import _classify_input_type

    assert _classify_input_type(6_000_000) == "wgs"
    assert _classify_input_type(700_000) == "genotyping_array"
    assert _classify_input_type(10_000) == "unknown"


def test_detect_genotype_input_mode():
    """gVCF/all-sites signals (NON_REF alt, RefCall filter) resolve to all_sites."""
    import polars as pl

    from just_prs_mcp.tools.compute import _detect_genotype_input_mode

    variant_only = pl.DataFrame({"alt": ["A", "G"], "filter": ["PASS", "PASS"]}).lazy()
    gvcf = pl.DataFrame({"alt": ["A", "<NON_REF>"], "filter": ["PASS", "PASS"]}).lazy()
    refcall = pl.DataFrame({"alt": ["A", "G"], "filter": ["PASS", "RefCall"]}).lazy()

    assert _detect_genotype_input_mode(variant_only) == "variant_only"
    assert _detect_genotype_input_mode(gvcf) == "all_sites"
    assert _detect_genotype_input_mode(refcall) == "all_sites"


async def test_vcf_metainfo_pairs_input_and_ancestry(essentials_client, monkeypatch, tmp_path):
    """F19/F15: vcf_metainfo detects input type + genotype mode and infers population."""
    import polars as pl

    from just_prs_mcp import client as mcp_client

    class FakeAncestryCatalog:
        def infer_ancestry(
            self,
            genotypes_path=None,
            *,
            genotypes_lf=None,
            panel="1000g",
            sample_build=None,
            resolution="superpop",
        ):
            from just_prs.models import AncestryInference

            return AncestryInference(
                panel=panel,
                genome_build=sample_build or "GRCh38",
                superpopulation="EUR",
                probabilities={"EUR": 0.9, "SAS": 0.1},
                confidence=0.9,
                coverage=0.8,
                n_variants_used=1234,
                n_variants_model=5000,
            )

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeAncestryCatalog())

    # A small, real Parquet so genotype reading + mode detection run for real.
    parquet = tmp_path / "geno.parquet"
    pl.DataFrame(
        {
            "chrom": ["1", "1", "2"],
            "pos": [1000, 2000, 3000],
            "ref": ["A", "C", "G"],
            "alt": ["G", "T", "A"],
            "GT": ["0/1", "1/1", "0/1"],
        }
    ).write_parquet(parquet)

    result = await essentials_client.call_tool("vcf_metainfo", {"genotypes_path": str(parquet)})
    info = result.data

    assert info.n_variants == 3
    assert info.input_type == "unknown"  # tiny frame → not WGS/array
    assert info.genotype_input_mode == "variant_only"
    assert info.superpopulation == "EUR"
    assert info.ancestry_confidence == 0.9
    assert info.recommended_superpopulation == "EUR"
    assert info.recommended_reference_restoration == "off"


async def test_compute_prs_threads_reference_restoration(essentials_client, monkeypatch, tmp_path):
    """Explicit reference_restoration is resolved and passed through to the catalog."""
    from just_prs_mcp import client as mcp_client

    captured: dict = {}

    class FakeScopeCatalog:
        def compute_prs(
            self,
            vcf_path,
            pgs_id,
            genome_build="GRCh38",
            genotype_input_mode="auto",
            attach_performance=False,
            genotypes_lf=None,
            reference_restoration=False,
            infer_ancestry=False,
        ):
            from just_prs.models import PRSResult

            captured["reference_restoration"] = reference_restoration
            captured["genotype_input_mode"] = genotype_input_mode
            return PRSResult(
                pgs_id=pgs_id, score=1.0, variants_matched=900, variants_total=1000, match_rate=0.9
            )

    monkeypatch.setattr(mcp_client, "make_catalog", lambda settings: FakeScopeCatalog())

    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    # Explicit "wgs" needs no genotype read → resolves to True regardless of the stub VCF.
    result = await essentials_client.call_tool(
        "compute_prs",
        {"vcf_path": str(vcf), "pgs_id": "PGS000014", "reference_restoration": "wgs"},
    )
    assert result.data.pgs_id == "PGS000014"
    assert captured["reference_restoration"] is True

    # "auto" on an unreadable stub VCF is best-effort → restoration disabled (off), not a crash.
    await essentials_client.call_tool(
        "compute_prs",
        {"vcf_path": str(vcf), "pgs_id": "PGS000014", "reference_restoration": "auto"},
    )
    assert captured["reference_restoration"] is False
