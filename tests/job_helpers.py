"""Helpers for PRSJob-returning tools."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


def unwrap_job[T: BaseModel](data: Any, model: type[T]) -> T:
    """Return the typed payload of a completed PRSJob, or fail with the job error."""
    status = getattr(data, "status", None)
    if status != "done":
        raise AssertionError(
            f"expected done job, got {status}: "
            f"{getattr(data, 'error', None) or getattr(data, 'message', None)}"
        )
    return model.model_validate(data.result)
