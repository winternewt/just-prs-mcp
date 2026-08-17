"""Server-side logging via the standard library ``logging`` module.

IMPORTANT: under the stdio transport, ``stdout`` carries the JSON-RPC stream.
All logs MUST go to ``stderr`` (never stdout) or they will corrupt the protocol.

A rotating file log is also written by default (``<cache>/logs/mcp.log``) so a
crash survives a reboot / Cursor reconnect. Disable with ``PRS_MCP_LOG_FILE=off``.

Client-facing logs/progress (things the MCP *client* should see) go through the
FastMCP ``Context`` instead: ``await ctx.info(...)`` / ``ctx.report_progress(...)``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import Any

from anyio import Lock, Semaphore
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import CallToolRequestParams

from just_prs_mcp.settings import Settings

LOGGER_NAME = "just_prs_mcp"
_FILE_HANDLER_MARK = "_just_prs_mcp_file"
_DISABLE_TOKENS = frozenset({"", "off", "none", "-", "false", "0"})
_MAX_ARG_CHARS = 240
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_FILE_MAX_BYTES = 5_000_000
_FILE_BACKUP_COUNT = 5
_EXCEPTHOOK_INSTALLED = False
_NATIVE_WORKLOAD_TOOLS = frozenset(
    {
        "vcf_metainfo",
        "compute_prs",
        "normalize_array",
        "reference_score",
        "reference_score_batch",
        "pgen_score",
    }
)


def resolve_log_file(settings: Settings | None = None) -> Path | None:
    """Return the file-log path, or ``None`` when file logging is disabled."""
    settings = settings or Settings()
    raw = settings.log_file
    if raw is not None and raw.strip().lower() in _DISABLE_TOKENS:
        return None
    if raw is not None and raw.strip():
        return Path(raw).expanduser()
    from just_prs_mcp.client import resolved_cache_dir

    return resolved_cache_dir(settings) / "logs" / "mcp.log"


def setup_logging(settings: Settings | None = None) -> logging.Logger:
    """Configure stderr + optional rotating file log (safe to call repeatedly)."""
    settings = settings or Settings()
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(settings.log_level.upper())
    logger.propagate = False
    formatter = logging.Formatter(_LOG_FORMAT)

    if not any(_is_stderr_handler(handler) for handler in logger.handlers):
        stderr = logging.StreamHandler(sys.stderr)
        stderr.setFormatter(formatter)
        logger.addHandler(stderr)

    log_path = resolve_log_file(settings)
    _sync_file_handler(logger, log_path, formatter)
    if log_path is not None:
        _attach_file_handler_to("fastmcp", log_path, formatter, settings.log_level)
    _install_excepthook(logger)
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


class ToolCallLogMiddleware(Middleware):
    """Write tool start / done / crash lines to the server log."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, Any],
    ) -> Any:
        name = context.message.name
        args = _summarize_args(context.message.arguments)
        log = get_logger()
        log.info("tool start %s %s", name, args)
        try:
            result = await call_next(context)
        except Exception:
            log.exception("tool crash %s %s", name, args)
            raise
        log.info("tool done %s", name)
        return result


class ScoringWorkloadMiddleware(Middleware):
    """Serialize remaining blocking native tools and reject identical in-flight calls.

    Long scoring/download tools now return a PRSJob and take the shared slot
    inside JobStore. This middleware only wraps tools that still block tools/call.
    """

    def __init__(
        self,
        max_concurrent: int = 1,
        slots: Semaphore | None = None,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        self._slots = slots if slots is not None else Semaphore(max_concurrent)
        self._active_lock = Lock()
        self._active_requests: set[str] = set()

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, Any],
    ) -> Any:
        name = context.message.name
        if name not in _NATIVE_WORKLOAD_TOOLS:
            return await call_next(context)

        request_key = _workload_request_key(name, context.message.arguments)
        async with self._active_lock:
            if request_key in self._active_requests:
                get_logger().warning(
                    "duplicate native workload rejected %s key=%s", name, request_key
                )
                raise ToolError(
                    f"An identical {name} request is already running. A client timeout does not "
                    "prove server work stopped. Wait before retrying because the original "
                    "tools/call may still be active."
                )
            self._active_requests.add(request_key)

        log = get_logger()
        log.info("native workload queued %s key=%s", name, request_key)
        try:
            async with self._slots:
                log.info("native workload started %s key=%s", name, request_key)
                return await call_next(context)
        finally:
            async with self._active_lock:
                self._active_requests.discard(request_key)
            log.info("native workload released %s key=%s", name, request_key)


def _workload_request_key(name: str, arguments: dict[str, Any] | None) -> str:
    """Return a short stable identifier for duplicate in-flight detection."""
    payload = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(f"{name}:{payload}".encode()).hexdigest()[:16]
    return digest


def _is_stderr_handler(handler: logging.Handler) -> bool:
    return isinstance(handler, logging.StreamHandler) and not isinstance(
        handler, logging.FileHandler
    )


def _marked_file_handlers(logger: logging.Logger) -> list[RotatingFileHandler]:
    return [
        handler
        for handler in logger.handlers
        if isinstance(handler, RotatingFileHandler) and getattr(handler, _FILE_HANDLER_MARK, False)
    ]


def _sync_file_handler(
    logger: logging.Logger,
    log_path: Path | None,
    formatter: logging.Formatter,
) -> None:
    existing = _marked_file_handlers(logger)
    if log_path is None:
        for handler in existing:
            logger.removeHandler(handler)
            handler.close()
        return
    wanted = str(log_path.resolve())
    if any(handler.baseFilename == wanted for handler in existing):
        return
    for handler in existing:
        logger.removeHandler(handler)
        handler.close()
    file_handler = _make_file_handler(log_path, formatter)
    if file_handler is not None:
        logger.addHandler(file_handler)
        logger.info("file log: %s", log_path)


def _attach_file_handler_to(
    logger_name: str,
    log_path: Path,
    formatter: logging.Formatter,
    level: str,
) -> None:
    other = logging.getLogger(logger_name)
    other.setLevel(level.upper())
    wanted = str(log_path.resolve())
    if any(
        isinstance(handler, RotatingFileHandler)
        and getattr(handler, _FILE_HANDLER_MARK, False)
        and handler.baseFilename == wanted
        for handler in other.handlers
    ):
        return
    file_handler = _make_file_handler(log_path, formatter)
    if file_handler is not None:
        other.addHandler(file_handler)


def _make_file_handler(log_path: Path, formatter: logging.Formatter) -> RotatingFileHandler | None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path,
            maxBytes=_FILE_MAX_BYTES,
            backupCount=_FILE_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError as exc:
        logging.getLogger(LOGGER_NAME).warning("could not open file log %s: %s", log_path, exc)
        return None
    handler.setFormatter(formatter)
    setattr(handler, _FILE_HANDLER_MARK, True)
    return handler


def _install_excepthook(logger: logging.Logger) -> None:
    global _EXCEPTHOOK_INSTALLED
    if _EXCEPTHOOK_INSTALLED:
        return
    previous = sys.excepthook

    def _hook(
        exc_type: type[BaseException],
        exc: BaseException,
        traceback: TracebackType | None,
    ) -> None:
        logger.exception("uncaught exception", exc_info=(exc_type, exc, traceback))
        previous(exc_type, exc, traceback)

    sys.excepthook = _hook
    _EXCEPTHOOK_INSTALLED = True


def _summarize_args(arguments: dict[str, Any] | None) -> dict[str, Any]:
    if not arguments:
        return {}
    return {key: _summarize_value(value) for key, value in arguments.items()}


def _summarize_value(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_ARG_CHARS:
        return value[:_MAX_ARG_CHARS] + "…"
    if isinstance(value, list):
        preview = [_summarize_value(item) for item in value[:8]]
        if len(value) > 8:
            preview.append(f"…+{len(value) - 8} more")
        return preview
    if isinstance(value, dict):
        return {key: _summarize_value(item) for key, item in list(value.items())[:12]}
    return value
