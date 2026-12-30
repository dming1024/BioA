"""Immutable visualization version repository (WP2-A).

``visualization_versions`` rows are insert-only: this module exposes create and
read helpers only, never update or delete APIs.  The only mutable state is the
``visualizations`` current-version pointer and ``updated_at`` timestamp.

Write helpers serialize per-visualization writers with a process-local thread
lock and, when ``lock_root`` is supplied, an exclusive ``flock`` lock file for
cross-process coordination.  Each write owns a short SQLite ``BEGIN IMMEDIATE``
transaction (pending caller session transactions are rolled back first) so
version numbering and the current-version pointer stay consistent.  Rendering
must happen outside these functions before persistence.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

try:  # pragma: no cover - exercised indirectly on POSIX systems
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from bioa.db.models import (
    Project,
    Visualization,
    VisualizationVersion,
)
from bioa.visualization.errors import (
    VisualizationChartTypeMismatchError,
    VisualizationDataIntegrityError,
    VisualizationNotFoundError,
    VisualizationOwnershipError,
    VisualizationValidationError,
    VisualizationVersionConflictError,
)
from bioa.visualization.models import (
    VisualizationSpec,
    new_version_id,
)
from bioa.visualization.validators import (
    VisualizationSpecError,
    normalize_sha256,
    validate_visualization_spec,
)


_ROOT_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}

_SQLITE_BUSY_RETRIES = 20
_SQLITE_BUSY_DELAY_SECONDS = 0.05


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@contextmanager
def visualization_write_lock(
    visualization_id: str, lock_root: str | Path | None = None
) -> Iterator[None]:
    """Serialize writes for one visualization.

    A process-local thread lock always serializes writers in this process.  If
    ``lock_root`` is provided and ``fcntl`` is available, an exclusive
    ``flock`` on ``<lock_root>/.viz_<visualization_id>.lock`` extends the
    guarantee across processes.  With ``lock_root=None``, or on platforms
    without ``fcntl``, only the in-process guarantee is provided.
    """
    with _ROOT_LOCKS_GUARD:
        thread_lock = _THREAD_LOCKS.get(visualization_id)
        if thread_lock is None:
            thread_lock = threading.Lock()
            _THREAD_LOCKS[visualization_id] = thread_lock
    with thread_lock:
        if lock_root is None or fcntl is None:
            yield
            return
        root = Path(lock_root)
        root.mkdir(parents=True, exist_ok=True)
        lock_path = root / f".viz_{visualization_id}.lock"
        with open(lock_path, "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _is_sqlite_busy_error(exc: OperationalError) -> bool:
    message = str(getattr(exc, "orig", exc)).lower()
    return "locked" in message or "busy" in message


@contextmanager
def _short_write_transaction(db: Session) -> Iterator[None]:
    """Run the block inside a short SQLite ``BEGIN IMMEDIATE`` transaction.

    Write helpers own their transaction: any pre-existing session transaction
    is rolled back first, the SQLite write lock is acquired with ``BEGIN
    IMMEDIATE``, and the transaction is committed or rolled back before
    returning.  Callers must not rely on pending uncommitted session state
    being preserved across a repository write.
    """
    if db.in_transaction():
        db.rollback()
    for attempt in range(_SQLITE_BUSY_RETRIES):
        try:
            db.execute(text("BEGIN IMMEDIATE"))
            break
        except OperationalError as exc:
            db.rollback()
            if (
                not _is_sqlite_busy_error(exc)
                or attempt == _SQLITE_BUSY_RETRIES - 1
            ):
                raise
            time.sleep(_SQLITE_BUSY_DELAY_SECONDS)
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _validate_spec(spec: VisualizationSpec | dict[str, Any]) -> VisualizationSpec:
    try:
        parsed = validate_visualization_spec(spec)
    except VisualizationSpecError as exc:
        raise VisualizationValidationError(str(exc)) from exc
    normalized_hash = normalize_sha256(parsed.data_ref.content_hash)
    if normalized_hash == parsed.data_ref.content_hash:
        return parsed
    copied = parsed.model_copy(deep=True)
    copied.data_ref = copied.data_ref.model_copy(
        update={"content_hash": normalized_hash}
    )
    return copied


def _require_operation(operation: str) -> str:
    if not isinstance(operation, str) or not operation.strip():
        raise VisualizationValidationError("operation must be a non-empty string")
    return operation.strip()


def create_visualization(
    db: Session,
    *,
    project_id: str,
    spec: VisualizationSpec | dict[str, Any],
    operation: str = "CREATE",
    user_request: str | None = None,
    renderer_metadata: dict[str, Any] | None = None,
    output_artifact_refs: list[dict[str, Any]] | None = None,
    version_id: str | None = None,
    lock_root: str | Path | None = None,
    pre_commit: (
        Callable[
            [Visualization, VisualizationVersion],
            Callable[[], None] | None,
        ]
        | None
    ) = None,
) -> tuple[Visualization, VisualizationVersion]:
    """Create a visualization with its immutable version 1 and commit atomically.

    Owns a short ``BEGIN IMMEDIATE`` transaction; pending session work is
    rolled back first.  ``pre_commit`` runs inside the transaction after the
    rows are flushed and before commit; if it raises or the commit fails the
    transaction rolls back and any cleanup callable it returned is invoked.
    """
    parsed_spec = _validate_spec(spec)
    normalized_operation = _require_operation(operation)

    visualization_id = parsed_spec.visualization_id
    resolved_version_id = version_id or new_version_id()
    spec_json = parsed_spec.model_dump(mode="json")
    visualization: Visualization | None = None
    version: VisualizationVersion | None = None
    cleanup: Callable[[], None] | None = None
    try:
        try:
            with visualization_write_lock(visualization_id, lock_root):
                with _short_write_transaction(db):
                    db.expire_all()
                    if db.get(Project, project_id) is None:
                        raise VisualizationOwnershipError(
                            f"project not found: {project_id}"
                        )
                    if db.get(Visualization, visualization_id) is not None:
                        raise VisualizationValidationError(
                            f"visualization already exists: {visualization_id}"
                        )
                    if db.get(VisualizationVersion, resolved_version_id) is not None:
                        raise VisualizationValidationError(
                            f"visualization version already exists: {resolved_version_id}"
                        )
                    visualization = Visualization(
                        id=visualization_id,
                        project_id=project_id,
                        analysis_result_id=parsed_spec.analysis_result_id,
                        chart_type=parsed_spec.chart_type,
                        current_version_id=resolved_version_id,
                        current_version_number=1,
                    )
                    version = VisualizationVersion(
                        id=resolved_version_id,
                        visualization_id=visualization_id,
                        version_number=1,
                        parent_version_id=None,
                        operation=normalized_operation,
                        user_request=user_request,
                        spec_json=spec_json,
                        renderer_metadata_json=renderer_metadata,
                        output_artifact_refs_json=output_artifact_refs,
                    )
                    db.add(visualization)
                    db.add(version)
                    db.flush()
                    db.refresh(visualization)
                    db.refresh(version)
                    if pre_commit is not None:
                        result = pre_commit(visualization, version)
                        if result is not None and not callable(result):
                            raise VisualizationValidationError(
                                "pre_commit hook must return a callable or None"
                            )
                        cleanup = result
        except IntegrityError as exc:
            detail = str(exc.orig)
            raise VisualizationValidationError(
                f"visualization {visualization_id} conflicts with existing records: {detail}"
            ) from exc
    except BaseException:
        if cleanup is not None:
            try:
                cleanup()
            except Exception:  # pragma: no cover - cleanup best effort
                pass
        raise
    assert visualization is not None and version is not None
    return visualization, version


def create_version(
    db: Session,
    *,
    visualization_id: str,
    spec: VisualizationSpec | dict[str, Any],
    operation: str,
    user_request: str | None = None,
    parent_version_id: str | None = None,
    expected_parent_version_id: str | None = None,
    expected_version_number: int | None = None,
    renderer_metadata: dict[str, Any] | None = None,
    output_artifact_refs: list[dict[str, Any]] | None = None,
    lock_root: str | Path | None = None,
    version_id: str | None = None,
    pre_commit: (
        Callable[[VisualizationVersion], Callable[[], None] | None] | None
    ) = None,
) -> VisualizationVersion:
    """Append an immutable version and move the visualization's current pointer.

    Serialized with :func:`visualization_write_lock` and executes in a short
    ``BEGIN IMMEDIATE`` transaction; pending session work is rolled back first.
    ``pre_commit`` runs inside the transaction after the version row and
    current pointer are flushed and before commit; if it raises or the commit
    fails the transaction rolls back and any cleanup callable it returned is
    invoked.
    """
    parsed_spec = _validate_spec(spec)
    normalized_operation = _require_operation(operation)
    spec_json = parsed_spec.model_dump(mode="json")
    resolved_version_id = version_id or new_version_id()

    current_version_id: str | None = None
    next_version_number: int | None = None
    version: VisualizationVersion | None = None
    cleanup: Callable[[], None] | None = None
    try:
        try:
            with visualization_write_lock(visualization_id, lock_root):
                with _short_write_transaction(db):
                    db.expire_all()
                    visualization = get_visualization(db, visualization_id)

                    if parsed_spec.chart_type != visualization.chart_type:
                        raise VisualizationChartTypeMismatchError(
                            f"chart_type mismatch for visualization {visualization_id}: "
                            f"visualization has {visualization.chart_type!r}, "
                            f"spec has {parsed_spec.chart_type!r}"
                        )
                    if parsed_spec.visualization_id != visualization.id:
                        raise VisualizationValidationError(
                            f"spec visualization_id {parsed_spec.visualization_id!r} does not match "
                            f"visualization {visualization.id!r}"
                        )
                    if parsed_spec.analysis_result_id != visualization.analysis_result_id:
                        raise VisualizationValidationError(
                            f"spec analysis_result_id {parsed_spec.analysis_result_id!r} does not match "
                            f"visualization analysis_result_id {visualization.analysis_result_id!r}"
                        )

                    current_version_id = visualization.current_version_id
                    current_version_number = visualization.current_version_number
                    if parent_version_id is not None:
                        parent = db.get(VisualizationVersion, parent_version_id)
                        if parent is None or parent.visualization_id != visualization_id:
                            raise VisualizationValidationError(
                                f"parent version {parent_version_id!r} does not belong to "
                                f"visualization {visualization_id!r}"
                            )
                        resolved_parent_id = parent_version_id
                    else:
                        resolved_parent_id = current_version_id

                    if (
                        expected_parent_version_id is not None
                        and expected_parent_version_id != current_version_id
                    ):
                        raise VisualizationVersionConflictError(
                            visualization_id,
                            "expected parent version does not match current version",
                            expected_version_number=expected_version_number,
                            actual_version_number=current_version_number,
                            expected_parent_version_id=expected_parent_version_id,
                            actual_parent_version_id=current_version_id,
                        )

                    max_number = (
                        db.query(VisualizationVersion.version_number)
                        .filter(VisualizationVersion.visualization_id == visualization_id)
                        .order_by(VisualizationVersion.version_number.desc())
                        .limit(1)
                        .scalar()
                    )
                    next_version_number = int(max_number or 0) + 1
                    if (
                        expected_version_number is not None
                        and expected_version_number != next_version_number
                    ):
                        raise VisualizationVersionConflictError(
                            visualization_id,
                            "expected version number does not match next version number",
                            expected_version_number=expected_version_number,
                            actual_version_number=next_version_number,
                            expected_parent_version_id=expected_parent_version_id,
                            actual_parent_version_id=current_version_id,
                        )
                    if db.get(VisualizationVersion, resolved_version_id) is not None:
                        raise VisualizationValidationError(
                            f"visualization version already exists: {resolved_version_id}"
                        )

                    version = VisualizationVersion(
                        id=resolved_version_id,
                        visualization_id=visualization_id,
                        version_number=next_version_number,
                        parent_version_id=resolved_parent_id,
                        operation=normalized_operation,
                        user_request=user_request,
                        spec_json=spec_json,
                        renderer_metadata_json=renderer_metadata,
                        output_artifact_refs_json=output_artifact_refs,
                    )
                    db.add(version)
                    db.flush()
                    visualization.current_version_id = version.id
                    visualization.current_version_number = next_version_number
                    visualization.updated_at = _utcnow()
                    db.flush()
                    db.refresh(version)
                    db.refresh(visualization)
                    if pre_commit is not None:
                        result = pre_commit(version)
                        if result is not None and not callable(result):
                            raise VisualizationValidationError(
                                "pre_commit hook must return a callable or None"
                            )
                        cleanup = result
        except IntegrityError as exc:
            detail = str(exc.orig)
            raise VisualizationVersionConflictError(
                visualization_id,
                f"version constraint conflict while creating version "
                f"{next_version_number}: {detail}",
                expected_version_number=expected_version_number,
                actual_version_number=next_version_number,
                expected_parent_version_id=expected_parent_version_id,
                actual_parent_version_id=current_version_id,
            ) from exc
    except BaseException:
        if cleanup is not None:
            try:
                cleanup()
            except Exception:  # pragma: no cover - cleanup best effort
                pass
        raise
    assert version is not None
    return version


def get_visualization(db: Session, visualization_id: str) -> Visualization:
    visualization = db.get(Visualization, visualization_id)
    if visualization is None:
        raise VisualizationNotFoundError(
            f"visualization not found: {visualization_id}"
        )
    return visualization


def get_version(db: Session, version_id: str) -> VisualizationVersion:
    version = db.get(VisualizationVersion, version_id)
    if version is None:
        raise VisualizationNotFoundError(
            f"visualization version not found: {version_id}"
        )
    return version


def get_current_version(
    db: Session, visualization_id: str
) -> VisualizationVersion:
    visualization = get_visualization(db, visualization_id)
    current_version_id = visualization.current_version_id
    if not current_version_id:
        raise VisualizationNotFoundError(
            f"visualization {visualization_id} has no current version"
        )
    version = db.get(VisualizationVersion, current_version_id)
    if version is None:
        raise VisualizationDataIntegrityError(
            f"visualization {visualization_id} references missing version "
            f"{current_version_id!r}"
        )
    if version.visualization_id != visualization_id:
        raise VisualizationDataIntegrityError(
            f"visualization {visualization_id} references version "
            f"{current_version_id!r} belonging to another visualization"
        )
    return version


def list_versions(
    db: Session, visualization_id: str
) -> list[VisualizationVersion]:
    return (
        db.query(VisualizationVersion)
        .filter(VisualizationVersion.visualization_id == visualization_id)
        .order_by(VisualizationVersion.version_number.asc())
        .all()
    )


def list_visualizations(
    db: Session,
    *,
    project_id: str | None = None,
    analysis_result_id: str | None = None,
    chart_type: str | None = None,
) -> list[Visualization]:
    query = db.query(Visualization)
    if project_id is not None:
        query = query.filter(Visualization.project_id == project_id)
    if analysis_result_id is not None:
        query = query.filter(Visualization.analysis_result_id == analysis_result_id)
    if chart_type is not None:
        query = query.filter(Visualization.chart_type == chart_type)
    return query.order_by(
        Visualization.created_at.asc(), Visualization.id.asc()
    ).all()


def restore_version(
    db: Session,
    *,
    visualization_id: str,
    version_id_or_number: str | int,
    lock_root: str | Path | None = None,
) -> VisualizationVersion:
    """Point the visualization at an existing version without touching history.

    Serialized with :func:`visualization_write_lock` and executes in a short
    ``BEGIN IMMEDIATE`` transaction; pending session work is rolled back first.
    """
    target: VisualizationVersion | None = None
    with visualization_write_lock(visualization_id, lock_root):
        with _short_write_transaction(db):
            db.expire_all()
            visualization = get_visualization(db, visualization_id)

            if isinstance(version_id_or_number, bool):
                raise VisualizationValidationError(
                    "version_id_or_number must be a version id or version number"
                )
            if isinstance(version_id_or_number, int):
                target = (
                    db.query(VisualizationVersion)
                    .filter(
                        VisualizationVersion.visualization_id == visualization_id,
                        VisualizationVersion.version_number == version_id_or_number,
                    )
                    .one_or_none()
                )
                if target is None:
                    raise VisualizationValidationError(
                        f"version number {version_id_or_number} does not belong to "
                        f"visualization {visualization_id!r}"
                    )
            elif isinstance(version_id_or_number, str):
                target = db.get(VisualizationVersion, version_id_or_number)
                if target is None or target.visualization_id != visualization_id:
                    raise VisualizationValidationError(
                        f"version {version_id_or_number!r} does not belong to "
                        f"visualization {visualization_id!r}"
                    )
            else:
                raise VisualizationValidationError(
                    "version_id_or_number must be a version id or version number"
                )

            visualization.current_version_id = target.id
            visualization.current_version_number = target.version_number
            visualization.updated_at = _utcnow()
            db.flush()
            db.refresh(target)
            db.refresh(visualization)
    assert target is not None
    return target


def version_spec(version: VisualizationVersion) -> VisualizationSpec:
    return validate_visualization_spec(version.spec_json)
