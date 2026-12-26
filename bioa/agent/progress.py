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
    key: str | None = None,
) -> None:
    """Publish a progress event to the active listener, if any.

    When ``key`` is provided, consumers may treat consecutive events with the
    same key as in-place updates of one live step (e.g. the elapsed time of an
    R script) instead of appending a new line each time.
    """
    callback = _listener.get()
    if callback is None:
        return
    event = {
        "stage": stage,
        "message": message,
        "detail": detail,
        "status": status,
    }
    if key is not None:
        event["key"] = key
    try:
        callback(event)
    except Exception:
        # Progress reporting must never break an analysis turn.
        pass


def has_progress_listener() -> bool:
    """True when a UI listener is attached (enables incremental LLM streaming)."""
    return _listener.get() is not None


def emit_event(event: dict[str, Any]) -> None:
    """Publish a structured event (streaming tokens, token usage) to listeners."""
    callback = _listener.get()
    if callback is None:
        return
    try:
        callback(event)
    except Exception:
        pass


def emit_stream_start(stream_id: str) -> None:
    emit_event({"type": "stream_start", "stream_id": stream_id})


def emit_stream_delta(text: str, stream_id: str) -> None:
    if text:
        emit_event({"type": "stream_delta", "stream_id": stream_id, "text": text})


def emit_stream_end(stream_id: str) -> None:
    emit_event({"type": "stream_end", "stream_id": stream_id})


def emit_usage(
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int | None = None,
    model: str | None = None,
) -> None:
    prompt = max(0, int(prompt_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    total = int(total_tokens) if total_tokens is not None else prompt + completion
    total = max(0, total)
    if total == 0:
        total = prompt + completion
    if prompt == 0 and completion == 0 and total == 0:
        return
    emit_event(
        {
            "type": "usage",
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
            "model": model,
        }
    )


@contextmanager
def progress_scope(callback: ProgressCallback | None) -> Iterator[None]:
    token = _listener.set(callback)
    try:
        yield
    finally:
        _listener.reset(token)
