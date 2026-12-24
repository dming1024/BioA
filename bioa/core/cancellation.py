"""Cooperative cancellation for long-running background analyses.

Background jobs run in worker threads.  A ``threading.Event`` installed via
:func:`cancellation_scope` is visible through a :class:`ContextVar`, so deep
execution layers (such as the R subprocess runner) can stop promptly without
threading an extra argument through every call site.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

_cancel_event: ContextVar[Any | None] = ContextVar(
    "bioa_cancel_event", default=None
)


def is_cancelled() -> bool:
    """True when the current execution context has been asked to stop."""
    event = _cancel_event.get()
    if event is None:
        return False
    try:
        return bool(event.is_set())
    except Exception:
        return False


def cancelled_event() -> Any | None:
    """Return the active cancellation event for the current context."""
    return _cancel_event.get()


@contextmanager
def cancellation_scope(event: Any | None) -> Iterator[None]:
    token = _cancel_event.set(event)
    try:
        yield
    finally:
        _cancel_event.reset(token)
