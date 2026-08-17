"""PRSJob submit / poll / in-flight reuse."""

from __future__ import annotations

import asyncio

import pytest
from anyio import Semaphore
from fastmcp.exceptions import ToolError

from just_prs_mcp.jobs import JobStore
from just_prs_mcp.models import OpResult
from just_prs_mcp.settings import Settings
from tests.job_helpers import unwrap_job


def _store(*, grace: float = 0.0) -> JobStore:
    return JobStore(Settings(log_file="off", job_grace_seconds=grace), Semaphore(1))


async def test_job_store_reuses_inflight_request() -> None:
    store = _store(grace=0.0)
    started = asyncio.Event()
    release = asyncio.Event()

    async def _run(_ctx: object) -> OpResult:
        started.set()
        await release.wait()
        return OpResult(success=True, message="ok")

    first = await store.submit("normalize_vcf", {"vcf_path": "/tmp/a.vcf"}, _run)
    await asyncio.wait_for(started.wait(), timeout=1)
    second = await store.submit("normalize_vcf", {"vcf_path": "/tmp/a.vcf"}, _run)
    assert first.job_id == second.job_id
    assert first.status in {"queued", "running"}

    release.set()
    done = await store.wait(first.job_id, 2)
    assert done.status == "done"
    assert done.result["success"] is True


async def test_job_store_wait_returns_when_done() -> None:
    store = _store(grace=0.0)

    async def _run(_ctx: object) -> OpResult:
        await asyncio.sleep(0.05)
        return OpResult(success=True, message="ok")

    job = await store.submit("download_sample_genome", {"sample": "anton"}, _run)
    assert job.status in {"queued", "running"}
    done = await store.wait(job.job_id, 2)
    assert done.status == "done"


async def test_prs_job_status_unknown_id(essentials_client) -> None:
    with pytest.raises(ToolError, match="Unknown job_id"):
        await essentials_client.call_tool("prs_job_status", {"job_id": "does-not-exist"})


async def test_list_prs_jobs_and_status_round_trip(essentials_client) -> None:
    job = (
        await essentials_client.call_tool("download_sample_genome", {"sample": "not-a-real-person"})
    ).data
    assert job.status == "done"
    listed = (await essentials_client.call_tool("list_prs_jobs", {})).data
    assert any(item.job_id == job.job_id for item in listed.jobs)

    polled = (
        await essentials_client.call_tool(
            "prs_job_status", {"job_id": job.job_id, "wait_seconds": 1}
        )
    ).data
    assert polled.job_id == job.job_id
    payload = unwrap_job(polled, OpResult)
    assert payload.success is False
    assert "Unknown sample" in payload.message
