"""Background job manager for long-running analysis turns.

Mirrors the Claude Code background-shell model: a confirmed skill execution is
launched on a worker thread and returns immediately, so the terminal UI stays
responsive.  Jobs expose live progress, can be inspected/cancelled, and emit a
completion notification that the UI renders into the conversation.

Jobs are process-local: they are intended for the interactive session.  The
underlying analysis results, messages and provenance are persisted in SQLite
and the results directory exactly as before, so restarting BioA restores the
finished history.
"""

from __future__ import annotations

import inspect
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable

ACTIVE_STATUSES = frozenset({"queued", "running", "cancelling"})
FINISHED_STATUSES = frozenset({"completed", "failed", "cancelled"})
_MAX_FINISHED_JOBS = 50


@dataclass
class JobInfo:
    job_id: str
    project_id: str
    task_id: str | None = None
    skill: str | None = None
    action: str = "confirm"
    label: str = "后台分析"
    status: str = "queued"
    queue_position: int | None = None
    current_stage: str | None = None
    current_message: str | None = None
    detail: str | None = None
    progress: list[dict[str, Any]] = field(default_factory=list)
    started_at: str = ""
    ended_at: str | None = None
    started_monotonic: float = 0.0
    duration_s: float = 0.0
    error: str | None = None
    output_root: str | None = None
    result: Any | None = None

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def finished(self) -> bool:
        return self.status in FINISHED_STATUSES

    def elapsed_s(self) -> float:
        if self.duration_s:
            return self.duration_s
        if self.started_monotonic:
            return max(0.0, time.monotonic() - self.started_monotonic)
        return 0.0


@dataclass
class _JobRecord:
    info: JobInfo
    done: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    callbacks: list[Callable[[JobInfo], None]] = field(default_factory=list)
    done_callbacks: list[Callable[[JobInfo], None]] = field(default_factory=list)
    max_concurrent: int = 2
    work: Callable[[], None] | None = None


_LOCK = threading.RLock()
_JOBS: dict[str, _JobRecord] = {}
_QUEUE: deque[str] = deque()
_RUNNING: set[str] = set()


def system_resources() -> dict[str, Any]:
    """Best-effort local resource snapshot (never raises).

    Uses ``psutil`` when installed and falls back to ``/proc/meminfo`` on
    Linux; returns ``available_memory_mb=None`` when unknown.
    """
    cpu = os.cpu_count() or 1
    available_mb: float | None = None
    try:
        import psutil  # type: ignore

        available_mb = float(psutil.virtual_memory().available) / (1024 * 1024)
    except Exception:
        available_mb = None
    if available_mb is None:
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            available_mb = float(parts[1]) / 1024.0
                        break
        except OSError:
            available_mb = None
    return {
        "cpu_count": cpu,
        "available_memory_mb": round(available_mb, 1)
        if available_mb is not None
        else None,
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot(info: JobInfo) -> JobInfo:
    return replace(
        info,
        progress=[dict(item) for item in info.progress],
    )


def _notify(record: _JobRecord, *, done: bool = False) -> None:
    callbacks: list[Callable[[JobInfo], None]]
    with _LOCK:
        callbacks = list(record.callbacks)
        if done:
            callbacks.extend(record.done_callbacks)
    if not callbacks:
        return
    snap = _snapshot(record.info)
    for callback in callbacks:
        try:
            callback(snap)
        except Exception:
            pass


def _default_send_message():
    from bioa.services import send_message

    return send_message


def _supported_kwargs(
    fn: Callable[..., Any], desired: dict[str, Any]
) -> dict[str, Any]:
    """Filter kwargs to those accepted by ``fn`` (lazy test doubles etc.)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(desired)
    if any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    ):
        return dict(desired)
    allowed = {
        name
        for name, param in sig.parameters.items()
        if param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return {key: value for key, value in desired.items() if key in allowed}


def _prune_locked() -> None:
    finished = [
        rec for rec in _JOBS.values() if rec.info.finished and rec.done.is_set()
    ]
    if len(finished) <= _MAX_FINISHED_JOBS:
        return
    finished.sort(key=lambda rec: rec.info.started_monotonic)
    for rec in finished[: len(finished) - _MAX_FINISHED_JOBS]:
        _JOBS.pop(rec.info.job_id, None)


def _refresh_queue_positions_locked() -> None:
    for pos, job_id in enumerate(_QUEUE, start=1):
        rec = _JOBS.get(job_id)
        if rec is not None and rec.info.status == "queued":
            rec.info.queue_position = pos
        elif rec is not None:
            rec.info.queue_position = None


def _dispatch_locked() -> None:
    """Start queued jobs in FIFO order up to the configured concurrency cap."""
    while _QUEUE:
        job_id = _QUEUE[0]
        record = _JOBS.get(job_id)
        if record is None or record.info.finished:
            _QUEUE.popleft()
            continue
        limit = max(1, int(record.max_concurrent or 1))
        if len(_RUNNING) >= limit:
            break
        _QUEUE.popleft()
        record.info.status = "running"
        record.info.queue_position = None
        _RUNNING.add(job_id)
        _refresh_queue_positions_locked()
        worker = record.work
        if worker is None:
            _RUNNING.discard(job_id)
            continue
        thread = threading.Thread(
            target=worker,
            name=f"bioa-{job_id}",
            daemon=True,
        )
        thread.start()
    _refresh_queue_positions_locked()


def start_background_turn(
    project_id: str,
    *,
    content: str | None = None,
    action: str = "confirm",
    attachments: dict[str, str] | None = None,
    explicit_skill: str | None = None,
    settings: Any | None = None,
    llm: Any | None = None,
    label: str = "后台执行分析",
    skill: str | None = None,
    send_fn: Callable[..., Any] | None = None,
    on_update: Callable[[JobInfo], None] | None = None,
    on_done: Callable[[JobInfo], None] | None = None,
) -> JobInfo:
    """Launch one conversational turn / skill execution in the background.

    Returns immediately with a :class:`JobInfo` snapshot whose ``status`` is
    ``"running"``.  Use :func:`get_job`, :func:`list_jobs` or
    :func:`wait_for_job` to observe completion.
    """
    from bioa.core.config import get_settings

    cfg = settings or get_settings()
    job_id = f"job-{uuid.uuid4().hex[:8]}"
    started_at = _now_iso()
    started = time.monotonic()

    resolved_skill = skill
    resolved_output: str | None = None
    try:
        from bioa.db import base as db_base
        from bioa.db.models import Project
        from bioa.agent.memory import pending_proposal
        from bioa.execution.outputs import resolve_output_root

        with db_base.SessionLocal() as db:
            if resolved_skill is None:
                pending = pending_proposal(db, project_id)
                if isinstance(pending, dict):
                    resolved_skill = pending.get("skill")
            project = db.get(Project, project_id)
            if project is not None:
                try:
                    root = resolve_output_root(db, project, cfg, create=False)
                    resolved_output = str(root) if root is not None else None
                except Exception:
                    resolved_output = None
    except Exception:
        pass

    info = JobInfo(
        job_id=job_id,
        project_id=project_id,
        skill=resolved_skill,
        action=action,
        label=label or "后台执行分析",
        status="queued",
        started_at=started_at,
        started_monotonic=started,
        output_root=resolved_output,
    )
    record = _JobRecord(info=info)
    if on_update is not None:
        record.callbacks.append(on_update)
    if on_done is not None:
        record.done_callbacks.append(on_done)

    def _on_progress(event: dict[str, Any]) -> None:
        if event.get("type") in ("stream_start", "stream_delta", "stream_end", "usage"):
            # Token deltas/usage are consumed by send_message directly; keep
            # the job progress list compact with human-facing stage events.
            return
        with _LOCK:
            now = time.monotonic()
            ev = dict(event)
            key = ev.get("key")
            if (
                key
                and info.progress
                and info.progress[-1].get("key") == key
            ):
                # In-place update of a live step (e.g. R script heartbeat):
                # keep the original start timestamp for per-step timing.
                last = info.progress[-1]
                last["message"] = ev.get("message", last.get("message"))
                if "detail" in ev:
                    last["detail"] = ev.get("detail")
                if ev.get("stage") is not None:
                    last["stage"] = ev.get("stage")
                last["updated_at"] = now
            else:
                if info.progress:
                    info.progress[-1].setdefault("done_at", now)
                ev.setdefault("at", now)
                info.progress.append(ev)
            if len(info.progress) > 200:
                info.progress = info.progress[-200:]
            info.current_stage = str(ev.get("stage") or info.current_stage or "") or None
            info.current_message = (
                str(ev.get("message") or info.current_message or "") or None
            )
            detail = ev.get("detail")
            info.detail = str(detail) if detail is not None else None
        _notify(record)

    sender = send_fn or _default_send_message()

    def _worker() -> None:
        result = None
        error: str | None = None
        status = "completed"
        try:
            desired: dict[str, Any] = {
                "content": content,
                "action": action,
                "attachments": dict(attachments or {}),
                "explicit_skill": explicit_skill,
                "settings": settings,
                "llm": llm,
                "progress": _on_progress,
                "cancel_event": record.cancel_event,
            }
            kwargs = _supported_kwargs(sender, desired)
            result = sender(project_id, **kwargs)
        except Exception as exc:  # noqa: BLE001 - surface any failure as job error
            error = f"{type(exc).__name__}: {exc}"
            status = "failed"
        with _LOCK:
            info.result = result
            info.error = error
            if result is not None:
                if getattr(result, "task_id", None):
                    info.task_id = str(result.task_id)
                if getattr(result, "skill", None):
                    info.skill = str(result.skill)
                msg_type = getattr(result, "message_type", None)
                state = getattr(result, "state", None)
                if record.cancel_event.is_set():
                    status = "cancelled"
                elif state == "cancelled":
                    status = "cancelled"
                elif msg_type == "error" or state == "failed":
                    status = "failed"
                else:
                    status = "completed"
            elif record.cancel_event.is_set():
                status = "cancelled"
            if info.progress:
                info.progress[-1].setdefault("done_at", time.monotonic())
            info.status = status
            info.ended_at = _now_iso()
            info.duration_s = max(0.0, time.monotonic() - started)
            _RUNNING.discard(job_id)
            _dispatch_locked()
        record.done.set()
        _notify(record, done=True)
        # Waiters may inspect final state through get_job/wait_for_job.

    max_concurrent = max(1, int(getattr(cfg, "max_concurrent_jobs", 2) or 2))
    min_free_mb = int(getattr(cfg, "min_free_memory_mb", 0) or 0)
    if min_free_mb > 0:
        resources = system_resources()
        available_mb = resources.get("available_memory_mb")
        if available_mb is not None and float(available_mb) < min_free_mb:
            raise RuntimeError(
                f"可用内存不足（{float(available_mb):.0f} MB < 阈值 {min_free_mb} MB），"
                "已拒绝启动后台任务；请释放内存或降低并发后重试。"
            )

    record.max_concurrent = max_concurrent
    record.work = _worker
    with _LOCK:
        _prune_locked()
        _JOBS[job_id] = record
        _QUEUE.append(job_id)
        _refresh_queue_positions_locked()
        _dispatch_locked()
        snapshot = _snapshot(info)
    return snapshot


def get_job(job_id: str) -> JobInfo | None:
    with _LOCK:
        record = _JOBS.get(job_id)
        return _snapshot(record.info) if record is not None else None


def list_jobs(
    project_id: str | None = None,
    *,
    active_only: bool = False,
) -> list[JobInfo]:
    with _LOCK:
        rows = [
            _snapshot(record.info)
            for record in _JOBS.values()
            if project_id is None or record.info.project_id == project_id
        ]
    if active_only:
        rows = [row for row in rows if row.active]
    rows.sort(key=lambda row: row.started_monotonic, reverse=True)
    return rows


def active_jobs(project_id: str | None = None) -> list[JobInfo]:
    return list_jobs(project_id=project_id, active_only=True)


def cancel_job(job_id: str) -> bool:
    """Cancel a queued job or request cooperative cancellation of a running one."""
    with _LOCK:
        record = _JOBS.get(job_id)
        if record is None or not record.info.active:
            return False
        record.cancel_event.set()
        if record.info.status == "queued":
            try:
                _QUEUE.remove(job_id)
            except ValueError:
                pass
            record.info.status = "cancelled"
            record.info.queue_position = None
            record.info.ended_at = _now_iso()
            record.info.duration_s = max(
                0.0, time.monotonic() - record.info.started_monotonic
            )
            record.done.set()
            _refresh_queue_positions_locked()
            _notify(record, done=True)
            return True
        record.info.status = "cancelling"
        record.info.current_message = record.info.current_message or "正在取消"
    _notify(record)
    return True


def wait_for_job(job_id: str, timeout: float | None = None) -> JobInfo | None:
    with _LOCK:
        record = _JOBS.get(job_id)
    if record is None:
        return None
    record.done.wait(timeout)
    return get_job(job_id)


def clear_jobs(project_id: str | None = None) -> int:
    """Remove finished jobs from the in-memory registry (test/cleanup helper)."""
    with _LOCK:
        removed = 0
        for jid in list(_JOBS):
            record = _JOBS[jid]
            if project_id is not None and record.info.project_id != project_id:
                continue
            if record.info.active or not record.done.is_set():
                continue
            _JOBS.pop(jid, None)
            removed += 1
        return removed
