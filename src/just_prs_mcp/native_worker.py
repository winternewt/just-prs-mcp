"""One-shot native worker for isolated scoring and VCF normalization.

The MCP parent launches ``python -m just_prs_mcp.native_worker`` in a fresh
process, writes a JSON request, and reads a typed JSON result envelope. Stderr
is captured into the MCP log. Stdout stays unused so a stdio JSON-RPC transport
is never polluted.

This replaces AnyIO ``to_process.run_sync``, which re-executes the parent
``__main__`` and discards worker stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import traceback
from enum import StrEnum
from pathlib import Path
from typing import Any

from anyio import create_task_group, fail_after, sleep

from just_prs_mcp.logging_setup import get_logger

DEFAULT_HEARTBEAT_SECONDS = 30.0
_STDERR_LIMIT = 8000
_TEST_ACTION_ENV = "PRS_MCP_TEST_WORKER_ACTION"


class WorkerKind(StrEnum):
    CATALOG_BATCH = "catalog_batch"
    NORMALIZE_VCF = "normalize_vcf"
    PROBE = "probe"


class WorkerFailureKind(StrEnum):
    EXCEPTION = "exception"
    PROTOCOL = "protocol"
    SIGNAL = "signal"
    TIMEOUT = "timeout"


class NativeWorkerError(Exception):
    """Classified failure from an isolated native worker."""

    def __init__(
        self,
        kind: WorkerFailureKind,
        message: str,
        *,
        exit_code: int | None = None,
        signal_number: int | None = None,
        stderr: str = "",
        workload: str = "",
        pgs_ids: list[str] | None = None,
        elapsed_s: float | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.exit_code = exit_code
        self.signal_number = signal_number
        self.stderr = stderr
        self.workload = workload
        self.pgs_ids = list(pgs_ids or [])
        self.elapsed_s = elapsed_s
        self.error_type = error_type

    @property
    def is_native_crash(self) -> bool:
        return self.kind is WorkerFailureKind.SIGNAL


def dump_restoration(scope: Any) -> Any:
    """JSON-safe encoding of a just-prs ``RestorationScope``."""
    if isinstance(scope, bool) or scope is None:
        return scope
    from just_prs.chip_coverage import Chip

    if isinstance(scope, Chip):
        return {"kind": "chip", "value": scope.value}
    if isinstance(scope, Path):
        return {"kind": "path", "value": str(scope)}
    if isinstance(scope, str):
        return {"kind": "path", "value": scope}
    raise TypeError(f"Cannot serialize restoration scope {type(scope)!r}")


def load_restoration(value: Any) -> Any:
    """Decode :func:`dump_restoration` back into a ``RestorationScope``."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, dict):
        kind = value.get("kind")
        raw = value.get("value")
        if kind == "chip":
            from just_prs.chip_coverage import Chip

            return Chip(raw)
        if kind == "path":
            return Path(str(raw))
    raise TypeError(f"Cannot deserialize restoration scope {value!r}")


def clip_stderr(text: str, limit: int = _STDERR_LIMIT) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return text[:limit] + f"\n…[{omitted} bytes omitted]"


def log_native_worker_error(exc: NativeWorkerError) -> None:
    """Write the classified failure, cause chain, and clipped stderr to the MCP log."""
    log = get_logger()
    span = ",".join(exc.pgs_ids[:8])
    if len(exc.pgs_ids) > 8:
        span += f"+{len(exc.pgs_ids) - 8}"
    log.error(
        "Native worker failed kind=%s exit=%s signal=%s elapsed=%.2fs workload=%s pgs=%s: %s",
        exc.kind,
        exc.exit_code,
        exc.signal_number,
        exc.elapsed_s or 0.0,
        exc.workload,
        span,
        exc,
    )
    if exc.__cause__ is not None:
        log.error("Native worker cause: %s: %s", type(exc.__cause__).__name__, exc.__cause__)
    if exc.stderr:
        log.error("Native worker stderr:\n%s", exc.stderr)


async def run_native_workload(
    kind: WorkerKind,
    payload: dict[str, Any],
    *,
    ctx: Any,
    message: str,
    interval: float = DEFAULT_HEARTBEAT_SECONDS,
    timeout: float | None = None,
) -> Any:
    """Run ``kind`` in a fresh Python subprocess and return the decoded payload."""
    started = time.monotonic()
    work_dir = Path(tempfile.mkdtemp(prefix="prs-mcp-worker-"))
    request_path = work_dir / "request.json"
    result_path = work_dir / "result.json"
    request_path.write_text(
        json.dumps({"kind": str(kind), "payload": payload}, default=str),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    settings = payload.get("settings")
    if isinstance(settings, dict) and settings.get("cache_dir"):
        cache_dir = str(settings["cache_dir"])
        env["PRS_CACHE_DIR"] = cache_dir
        env["PRS_MCP_CACHE_DIR"] = cache_dir

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-m",
        "just_prs_mcp.native_worker",
        "--request",
        str(request_path),
        "--result",
        str(result_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stderr_chunks: list[bytes] = []
    timed_out = False

    async def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                return
            stderr_chunks.append(chunk)

    drain_task = asyncio.create_task(_drain_stderr())
    try:
        async with create_task_group() as task_group:

            async def heartbeat() -> None:
                while True:
                    await sleep(interval)
                    await ctx.info(message)

            task_group.start_soon(heartbeat)
            try:
                if timeout is None:
                    await proc.wait()
                else:
                    with fail_after(timeout):
                        await proc.wait()
            except TimeoutError:
                timed_out = True
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            finally:
                task_group.cancel_scope.cancel()
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    finally:
        await drain_task
        envelope = _read_envelope(result_path)
        shutil.rmtree(work_dir, ignore_errors=True)

    stderr = clip_stderr(b"".join(stderr_chunks).decode("utf-8", errors="replace"))
    elapsed_s = time.monotonic() - started
    pgs_ids = [str(item) for item in payload.get("pgs_ids") or []]
    return _decode_result(
        kind=kind,
        envelope=envelope,
        returncode=proc.returncode,
        stderr=stderr,
        pgs_ids=pgs_ids,
        elapsed_s=elapsed_s,
        timed_out=timed_out,
    )


def worker_main(argv: list[str] | None = None) -> int:
    """Child-process entrypoint. Returns a process exit code."""
    parser = argparse.ArgumentParser(prog="just_prs_mcp.native_worker")
    parser.add_argument("--request", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args(argv)
    result_path = Path(args.result)
    kind = "unknown"
    try:
        request = json.loads(Path(args.request).read_text(encoding="utf-8"))
        if not isinstance(request, dict):
            raise ValueError("worker request must be a JSON object")
        kind = str(request.get("kind") or "unknown")
        payload = request.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("worker payload must be a JSON object")
        _apply_test_hook()
        body = _execute(WorkerKind(kind), payload)
        _write_json(
            result_path,
            {"ok": True, "kind": kind, "payload": body},
        )
        return 0
    except Exception as exc:
        _write_json(
            result_path,
            {
                "ok": False,
                "kind": kind,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "traceback": traceback.format_exc(),
            },
        )
        traceback.print_exc(file=sys.stderr)
        return 2


def _execute(kind: WorkerKind, payload: dict[str, Any]) -> Any:
    if kind is WorkerKind.CATALOG_BATCH:
        return _execute_catalog_batch(payload)
    if kind is WorkerKind.NORMALIZE_VCF:
        return _execute_normalize(payload)
    if kind is WorkerKind.PROBE:
        return _execute_probe(payload)
    raise ValueError(f"Unknown native worker kind: {kind}")


def _execute_catalog_batch(payload: dict[str, Any]) -> dict[str, Any]:
    import polars as pl

    from just_prs_mcp.client import make_catalog
    from just_prs_mcp.settings import Settings

    settings = Settings.model_validate(payload["settings"])
    genotypes_path = payload.get("genotypes_path")
    genotypes_lf = pl.scan_parquet(genotypes_path) if genotypes_path else None
    result = make_catalog(settings).compute_prs_batch(
        vcf_path=payload["vcf_path"],
        pgs_ids=list(payload["pgs_ids"]),
        genome_build=payload["genome_build"],
        genotype_input_mode=payload["genotype_input_mode"],
        genotypes_lf=genotypes_lf,
        memory_limit=settings.duckdb_memory_limit,
        attach_performance=bool(payload.get("attach_performance", False)),
        reference_restoration=load_restoration(payload.get("reference_restoration")),
    )
    return result.model_dump(mode="json")


def _execute_normalize(payload: dict[str, Any]) -> str:
    from just_prs.normalize import VcfFilterConfig
    from just_prs.normalize import normalize_vcf as _normalize_vcf

    config_values = payload.get("config")
    config = VcfFilterConfig.model_validate(config_values) if config_values is not None else None
    return str(_normalize_vcf(Path(payload["source"]), Path(payload["output"]), config=config))


def _execute_probe(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action") or "success")
    if action == "success":
        return {"pid": os.getpid()}
    if action == "exception":
        raise RuntimeError(str(payload.get("message") or "probe exception"))
    if action == "stderr":
        print(str(payload.get("message") or "probe stderr"), file=sys.stderr)
        return {"pid": os.getpid()}
    if action == "signal":
        os.abort()
    raise ValueError(f"Unknown probe action: {action}")


def _apply_test_hook() -> None:
    action = os.environ.get(_TEST_ACTION_ENV, "").strip().lower()
    if not action:
        return
    if action == "signal":
        os.abort()
    if action == "exception":
        raise RuntimeError("PRS_MCP_TEST_WORKER_ACTION=exception")
    if action == "stderr":
        print("PRS_MCP_TEST_WORKER_ACTION=stderr", file=sys.stderr)


def _decode_result(
    *,
    kind: WorkerKind,
    envelope: dict[str, Any] | None,
    returncode: int | None,
    stderr: str,
    pgs_ids: list[str],
    elapsed_s: float,
    timed_out: bool,
) -> Any:
    signal_number = _signal_from_returncode(returncode)
    failure_kind = _classify_failure(returncode, envelope, timed_out=timed_out)
    if failure_kind is None:
        assert envelope is not None
        return envelope.get("payload")

    error_type = None if envelope is None else envelope.get("error_type")
    message = _failure_message(failure_kind, envelope, returncode, signal_number)
    raise NativeWorkerError(
        failure_kind,
        message,
        exit_code=returncode,
        signal_number=signal_number,
        stderr=stderr,
        workload=str(kind),
        pgs_ids=pgs_ids,
        elapsed_s=elapsed_s,
        error_type=None if error_type is None else str(error_type),
    )


def _classify_failure(
    returncode: int | None,
    envelope: dict[str, Any] | None,
    *,
    timed_out: bool,
) -> WorkerFailureKind | None:
    if timed_out:
        return WorkerFailureKind.TIMEOUT
    if _signal_from_returncode(returncode) is not None:
        return WorkerFailureKind.SIGNAL
    if envelope is not None and envelope.get("ok") is True and returncode == 0:
        return None
    if envelope is not None and envelope.get("ok") is False:
        return WorkerFailureKind.EXCEPTION
    return WorkerFailureKind.PROTOCOL


def _failure_message(
    kind: WorkerFailureKind,
    envelope: dict[str, Any] | None,
    returncode: int | None,
    signal_number: int | None,
) -> str:
    if kind is WorkerFailureKind.EXCEPTION and envelope is not None:
        error_type = envelope.get("error_type") or "Exception"
        error = envelope.get("error") or "worker raised"
        return f"Native worker {error_type}: {error}"
    if kind is WorkerFailureKind.SIGNAL:
        name = (
            signal.Signals(signal_number).name
            if signal_number in set(signal.Signals)
            else (f"signal {signal_number}")
        )
        return (
            f"Native scoring worker exited on {name} (exit {returncode}); "
            "the MCP server and other trait scores were preserved."
        )
    if kind is WorkerFailureKind.TIMEOUT:
        return "Native worker timed out or was cancelled."
    return f"Native worker protocol failure (exit {returncode}). See the MCP log for stderr."


def _signal_from_returncode(returncode: int | None) -> int | None:
    if returncode is None:
        return None
    if returncode < 0:
        return -returncode
    if returncode > 128:
        return returncode - 128
    return None


def _read_envelope(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, default=str), encoding="utf-8")
    os.replace(tmp, path)


if __name__ == "__main__":
    raise SystemExit(worker_main())
