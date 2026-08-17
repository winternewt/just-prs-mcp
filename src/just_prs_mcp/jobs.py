"""In-process scoring jobs so Cursor can poll instead of blocking tools/call."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from anyio import Lock, Semaphore, sleep

from just_prs_mcp.logging_setup import get_logger
from just_prs_mcp.models import PRSJob, PRSJobList
from just_prs_mcp.settings import Settings

Runner = Callable[[Any], Awaitable[Any]]


def workload_request_key(name: str, arguments: dict[str, Any] | None) -> str:
    """Return a short stable identifier for in-flight job reuse."""
    payload = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{name}:{payload}".encode()).hexdigest()[:16]


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list) and value and hasattr(value[0], "model_dump"):
        return [item.model_dump(mode="json") for item in value]
    return value


def _html_fields(result: Any) -> tuple[str | None, str | None]:
    if not isinstance(result, dict):
        return None, None
    html_link = result.get("html_link")
    html_error = result.get("html_error")
    return (str(html_link) if html_link else None, str(html_error) if html_error else None)


class JobContext:
    """Duck-typed FastMCP Context that writes progress onto the job record."""

    def __init__(self, job: PRSJob, store: JobStore) -> None:
        self._job = job
        self._store = store

    async def info(self, message: str) -> None:
        self._job.message = message
        self._store.remember(self._job)

    async def report_progress(
        self,
        progress: float,
        total: float | None = None,
        **_kwargs: Any,
    ) -> None:
        self._job.progress = progress
        if total is not None:
            self._job.progress_total = total
        self._store.remember(self._job)


class JobStore:
    """Process-local job registry. In-flight identical requests reuse one job."""

    def __init__(self, settings: Settings, slots: Semaphore) -> None:
        self._settings = settings
        self._slots = slots
        self._lock = Lock()
        self._jobs: dict[str, PRSJob] = {}
        self._inflight: dict[str, str] = {}

    def remember(self, job: PRSJob) -> None:
        self._jobs[job.job_id] = job

    def get(self, job_id: str) -> PRSJob | None:
        return self._jobs.get(job_id)

    def list_jobs(self) -> PRSJobList:
        summaries = []
        for job in self._jobs.values():
            summaries.append(job.model_copy(update={"result": None}))
        return PRSJobList(jobs=summaries)

    async def submit(self, tool: str, arguments: dict[str, Any], runner: Runner) -> PRSJob:
        key = workload_request_key(tool, arguments)
        async with self._lock:
            existing_id = self._inflight.get(key)
            if existing_id is not None:
                existing = self._jobs[existing_id]
                if existing.status in {"queued", "running"}:
                    get_logger().info("reusing in-flight job %s for %s", existing.job_id, tool)
                    return existing
            job = PRSJob(
                job_id=uuid.uuid4().hex[:12],
                tool=tool,
                status="queued",
                message=f"{tool} queued",
                created_at=datetime.now(UTC).isoformat(),
            )
            self._jobs[job.job_id] = job
            self._inflight[key] = job.job_id

        asyncio.get_running_loop().create_task(self._run(job, key, runner))
        return await self.wait(job.job_id, self._settings.job_grace_seconds)

    async def wait(self, job_id: str, wait_seconds: float) -> PRSJob:
        job = self._require(job_id)
        if wait_seconds <= 0:
            return job
        deadline = asyncio.get_running_loop().time() + wait_seconds
        while job.status in {"queued", "running"}:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await sleep(min(0.25, remaining))
            job = self._require(job_id)
        return job

    def _require(self, job_id: str) -> PRSJob:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    async def _run(self, job: PRSJob, key: str, runner: Runner) -> None:
        log = get_logger()
        ctx = JobContext(job, self)
        try:
            async with self._slots:
                job.status = "running"
                job.message = f"{job.tool} running"
                self.remember(job)
                log.info("job started %s %s", job.tool, job.job_id)
                result = _jsonable(await runner(ctx))
                job.status = "done"
                job.result = result
                job.html_link, job.html_error = _html_fields(result)
                job.message = "completed"
                if job.html_link:
                    job.message = f"completed; OPEN the interactive HTML report: {job.html_link}"
                self.remember(job)
                log.info("job done %s %s", job.tool, job.job_id)
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc)
            job.message = f"{job.tool} failed: {exc}"
            self.remember(job)
            log.exception("job failed %s %s", job.tool, job.job_id)
        finally:
            async with self._lock:
                if self._inflight.get(key) == job.job_id:
                    del self._inflight[key]
