"""Lightweight, thread-local progress events for long-running agent turns.

The orchestrator is synchronous and usually executed from a worker thread by
the TUI.  ``progress_scope`` installs a callback for the current context; any
code reached during that turn can call :func:`emit_progress` without threading
an extra argument through every helper.  When no listener is installed the
calls are cheap no-ops, so the service layer stays UI-agnostic.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

ProgressCallback = Callable[[dict[str, Any]], None]

_listener: ContextVar[ProgressCallback | None] = ContextVar(
    "bioa_progress_listener", default=None
)


def emit_progress(
    stage: str,
    message: str,
    *,
    detail: str | None = None,
    status: str = "running",
) -> None:
    """Publish a progress event to the active listener, if any."""
    callback = _listener.get()
    if callback is None:
        return
    event = {
        "stage": stage,
        "message": message,
        "detail": detail,
        "status": status,
    }
    try:
        callback(event)
    except Exception:
        # Progress reporting must never break an analysis turn.
        pass


@contextmanager
def progress_scope(callback: ProgressCallback | None) -> Iterator[None]:
    token = _listener.set(callback)
    try:
        yield
    finally:
        _listener.reset(token)
