"""WP2-A Task 3: concurrent visualization version creation tests."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, Visualization, VisualizationVersion
from bioa.visualization import (
    VisualizationDataRef,
    VisualizationNotFoundError,
    VisualizationSpec,
    VisualizationValidationError,
    VisualizationVersionConflictError,
)
from bioa.visualization.versioning import (
    create_version,
    create_visualization,
    get_current_version,
    get_visualization,
    list_versions,
    restore_version,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]

_VERSION_COLUMNS = (
    "id, visualization_id, version_number, parent_version_id, operation, "
    "user_request, spec_json, renderer_metadata_json, output_artifact_refs_json, "
    "created_at"
)

_MP_CREATE_VERSION_SCRIPT = """
import sys
import time
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from bioa.visualization import VisualizationDataRef, VisualizationSpec
from bioa.visualization.versioning import create_version

db_path, lock_root, viz_id, marker, flag, ready = sys.argv[1:7]
engine = create_engine(f"sqlite:///{db_path}")
session = sessionmaker(bind=engine, expire_on_commit=False)()
spec = VisualizationSpec(
    visualization_id=viz_id,
    analysis_result_id="res-1",
    chart_type="volcano",
    data_ref=VisualizationDataRef(
        artifact_id="art-1", content_hash="sha256:" + "a" * 64
    ),
)
Path(ready).write_text("ready", encoding="utf-8")
flag_path = Path(flag)
deadline = time.monotonic() + 30
while not flag_path.exists():
    if time.monotonic() > deadline:
        print("error:flag-timeout")
        sys.exit(2)
    time.sleep(0.005)

try:
    version = create_version(
        session,
        visualization_id=viz_id,
        spec=spec,
        operation="UPDATE",
        user_request=marker,
        lock_root=lock_root,
    )
    payload = (
        f"ok:{marker}:{version.version_number}:{version.id}:"
        f"{version.parent_version_id}"
    )
except Exception as exc:
    print(f"error:{type(exc).__name__}:{exc}")
    sys.exit(1)
finally:
    session.close()
    engine.dispose()
print(payload)
"""


def _spec(viz_id=None, chart_type="volcano", result_id="res-1", artifact_id="art-1"):
    payload = {
        "analysis_result_id": result_id,
        "chart_type": chart_type,
        "data_ref": VisualizationDataRef(
            artifact_id=artifact_id,
            content_hash="sha256:" + "a" * 64,
        ),
    }
    if viz_id is not None:
        payload["visualization_id"] = viz_id
    return VisualizationSpec(**payload)


@contextmanager
def _session(db_path):
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        session = sessionmaker(bind=engine, expire_on_commit=False)()
        try:
            yield session
        finally:
            session.close()
    finally:
        engine.dispose()


def _init_db(tmp_path):
    db_path = tmp_path / "viz.db"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        migrate_database(engine)
    finally:
        engine.dispose()
    with _session(db_path) as db:
        db.add(Project(id="p1", name="P1"))
        db.commit()
    return db_path


def _version_rows(db, visualization_id):
    db.expire_all()
    rows = db.execute(
        text(
            f"SELECT {_VERSION_COLUMNS} FROM visualization_versions "
            "WHERE visualization_id = :viz ORDER BY version_number"
        ),
        {"viz": visualization_id},
    ).mappings()
    return [dict(row) for row in rows]


def _run_threads(count, target):
    """Start ``count`` threads waiting on a barrier and run ``target(idx)``."""
    barrier = threading.Barrier(count)
    errors = []
    guard = threading.Lock()

    def runner(idx):
        try:
            barrier.wait(timeout=10)
            target(idx)
        except threading.BrokenBarrierError as exc:
            with guard:
                errors.append(exc)
        except Exception as exc:
            with guard:
                errors.append(exc)

    threads = [
        threading.Thread(target=runner, args=(idx,), daemon=True)
        for idx in range(count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads), "worker thread hung"
    return errors


def test_concurrent_create_version_threads_unique_monotonic_and_current(tmp_path):
    db_path = _init_db(tmp_path)
    lock_root = tmp_path
    viz_id = "viz-thread-0001"
    with _session(db_path) as db:
        create_visualization(db, project_id="p1", spec=_spec(viz_id=viz_id))

    worker_count = 8
    results = []
    guard = threading.Lock()

    def worker(idx):
        with _session(db_path) as db:
            version = create_version(
                db,
                visualization_id=viz_id,
                spec=_spec(viz_id=viz_id),
                operation="UPDATE",
                user_request=f"update {idx}",
                lock_root=lock_root,
            )
            with guard:
                results.append(
                    (version.version_number, version.id, version.parent_version_id)
                )

    errors = _run_threads(worker_count, worker)
    assert errors == [], [repr(error) for error in errors]
    assert len(results) == worker_count
    assert sorted(number for number, _, _ in results) == list(
        range(2, worker_count + 2)
    )
    assert len({version_id for _, version_id, _ in results}) == worker_count

    with _session(db_path) as db:
        current = get_visualization(db, viz_id)
        assert current.current_version_number == worker_count + 1
        current_version = get_current_version(db, viz_id)
        assert current_version.version_number == worker_count + 1
        assert current_version.id == current.current_version_id

        versions = list_versions(db, viz_id)
        assert [version.version_number for version in versions] == list(
            range(1, worker_count + 2)
        )
        assert len(versions) == worker_count + 1
        version_ids = {version.id for version in versions}
        assert {version_id for _, version_id, _ in results} <= version_ids
        for version in versions:
            if version.version_number == 1:
                assert version.parent_version_id is None
            else:
                assert version.parent_version_id in version_ids
                parent = db.get(VisualizationVersion, version.parent_version_id)
                assert parent is not None
                assert parent.visualization_id == viz_id


def test_concurrent_expected_version_only_one_wins(tmp_path):
    db_path = _init_db(tmp_path)
    lock_root = tmp_path
    viz_id = "viz-expected-race"
    with _session(db_path) as db:
        create_visualization(db, project_id="p1", spec=_spec(viz_id=viz_id))

    successes = []
    conflicts = []
    errors = []
    guard = threading.Lock()

    def worker(idx):
        with _session(db_path) as db:
            try:
                version = create_version(
                    db,
                    visualization_id=viz_id,
                    spec=_spec(viz_id=viz_id),
                    operation="UPDATE",
                    user_request=f"writer {idx}",
                    expected_version_number=2,
                    lock_root=lock_root,
                )
            except VisualizationVersionConflictError as exc:
                with guard:
                    conflicts.append(exc)
            else:
                with guard:
                    successes.append(version.version_number)

    errors = _run_threads(2, worker)
    assert errors == [], [repr(error) for error in errors]
    assert successes == [2]
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict.visualization_id == viz_id
    assert conflict.expected_version_number == 2
    assert conflict.actual_version_number == 3

    with _session(db_path) as db:
        assert [v.version_number for v in list_versions(db, viz_id)] == [1, 2]
        current = get_visualization(db, viz_id)
        assert current.current_version_number == 2
        assert get_current_version(db, viz_id).version_number == 2


def test_concurrent_expected_parent_conflict(tmp_path):
    db_path = _init_db(tmp_path)
    lock_root = tmp_path
    viz_id = "viz-parent-race"
    with _session(db_path) as db:
        _, v1 = create_visualization(db, project_id="p1", spec=_spec(viz_id=viz_id))
        v1_id = v1.id

    successes = []
    conflicts = []
    errors = []
    guard = threading.Lock()

    def worker(idx):
        with _session(db_path) as db:
            try:
                version = create_version(
                    db,
                    visualization_id=viz_id,
                    spec=_spec(viz_id=viz_id),
                    operation="UPDATE",
                    user_request=f"writer {idx}",
                    expected_parent_version_id=v1_id,
                    lock_root=lock_root,
                )
            except VisualizationVersionConflictError as exc:
                with guard:
                    conflicts.append(exc)
            else:
                with guard:
                    successes.append((version.version_number, version.id))

    errors = _run_threads(2, worker)
    assert errors == [], [repr(error) for error in errors]
    assert len(successes) == 1
    assert successes[0][0] == 2
    winner_id = successes[0][1]
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict.visualization_id == viz_id
    assert conflict.expected_parent_version_id == v1_id
    assert conflict.actual_parent_version_id == winner_id

    with _session(db_path) as db:
        assert [v.version_number for v in list_versions(db, viz_id)] == [1, 2]
        current = get_visualization(db, viz_id)
        assert current.current_version_number == 2
        assert current.current_version_id == winner_id


def test_create_version_rejects_parent_from_other_visualization(tmp_path):
    db_path = _init_db(tmp_path)
    with _session(db_path) as db:
        viz_a, _ = create_visualization(
            db, project_id="p1", spec=_spec(viz_id="viz-parent-a0001")
        )
        viz_b, v1_b = create_visualization(
            db,
            project_id="p1",
            spec=_spec(viz_id="viz-parent-b0001", result_id="res-2"),
        )
        a_before = _version_rows(db, viz_a.id)
        b_before = _version_rows(db, viz_b.id)

        with pytest.raises(VisualizationValidationError):
            create_version(
                db,
                visualization_id=viz_a.id,
                spec=_spec(viz_id=viz_a.id),
                operation="UPDATE",
                parent_version_id=v1_b.id,
            )
        with pytest.raises(VisualizationValidationError):
            create_version(
                db,
                visualization_id=viz_a.id,
                spec=_spec(viz_id=viz_a.id),
                operation="UPDATE",
                parent_version_id="vviz-doesnotexist",
            )

        assert _version_rows(db, viz_a.id) == a_before
        assert _version_rows(db, viz_b.id) == b_before
        assert get_visualization(db, viz_a.id).current_version_number == 1
        assert get_visualization(db, viz_b.id).current_version_number == 1


def test_restore_then_create_version_creates_branch(tmp_path):
    db_path = _init_db(tmp_path)
    viz_id = "viz-branch-0001"
    with _session(db_path) as db:
        _, v1 = create_visualization(db, project_id="p1", spec=_spec(viz_id=viz_id))
        v2 = create_version(
            db,
            visualization_id=viz_id,
            spec=_spec(viz_id=viz_id),
            operation="UPDATE",
        )
        v3 = create_version(
            db,
            visualization_id=viz_id,
            spec=_spec(viz_id=viz_id),
            operation="UPDATE",
        )
        original_rows = _version_rows(db, viz_id)
        assert [row["version_number"] for row in original_rows] == [1, 2, 3]

        restore_version(
            db,
            visualization_id=viz_id,
            version_id_or_number=v1.id,
        )
        v4 = create_version(
            db,
            visualization_id=viz_id,
            spec=_spec(viz_id=viz_id),
            operation="RESTORE_BRANCH",
        )
        assert v4.version_number == 4
        assert v4.parent_version_id == v1.id

        restore_version(
            db,
            visualization_id=viz_id,
            version_id_or_number=2,
        )
        v5 = create_version(
            db,
            visualization_id=viz_id,
            spec=_spec(viz_id=viz_id),
            operation="RESTORE_BRANCH",
        )
        assert v5.version_number == 5
        assert v5.parent_version_id == v2.id

        rows = _version_rows(db, viz_id)
        assert [row["version_number"] for row in rows] == [1, 2, 3, 4, 5]
        assert rows[:3] == original_rows
        current = get_visualization(db, viz_id)
        assert current.current_version_id == v5.id
        assert current.current_version_number == 5
        assert get_current_version(db, viz_id).id == v5.id


def test_multiprocess_concurrent_create_version_uses_cross_process_lock(tmp_path):
    pytest.importorskip("fcntl")
    db_path = _init_db(tmp_path)
    lock_root = tmp_path
    viz_id = "viz-mp-lock-0001"
    with _session(db_path) as db:
        create_visualization(db, project_id="p1", spec=_spec(viz_id=viz_id))

    flag = tmp_path / "go"
    worker_count = 4
    ready_files = [tmp_path / f"ready-m{idx}" for idx in range(worker_count)]
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _MP_CREATE_VERSION_SCRIPT,
                str(db_path),
                str(lock_root),
                viz_id,
                f"m{idx}",
                str(flag),
                str(ready_files[idx]),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(_REPO_ROOT),
        )
        for idx in range(worker_count)
    ]

    deadline = time.monotonic() + 30
    while not all(path.exists() for path in ready_files):
        if time.monotonic() > deadline:
            for proc in procs:
                proc.kill()
            pytest.fail("subprocesses did not become ready before deadline")
        if any(proc.poll() is not None for proc in procs):
            for proc in procs:
                proc.kill()
            pytest.fail("a subprocess exited before the barrier was released")
        time.sleep(0.01)

    flag.write_text("go", encoding="utf-8")
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        outputs.append(out.strip())

    reported = []
    for output in outputs:
        assert output.startswith("ok:"), outputs
        _, marker, number, version_id, parent_id = output.split(":")
        reported.append((marker, int(number), version_id, parent_id))
    assert sorted(number for _, number, _, _ in reported) == [2, 3, 4, 5]
    assert len({version_id for _, _, version_id, _ in reported}) == worker_count

    with _session(db_path) as db:
        versions = list_versions(db, viz_id)
        assert [v.version_number for v in versions] == [1, 2, 3, 4, 5]
        assert len(versions) == worker_count + 1
        version_ids = {v.id for v in versions}
        for _, _, version_id, parent_id in reported:
            assert version_id in version_ids
            assert parent_id in version_ids
        current = get_visualization(db, viz_id)
        assert current.current_version_number == 5
        assert current.current_version_number == max(
            v.version_number for v in versions
        )
        assert get_current_version(db, viz_id).version_number == 5
    assert (tmp_path / f".viz_{viz_id}.lock").exists()


def _version_count(db, visualization_id):
    db.expire_all()
    return (
        db.query(VisualizationVersion)
        .filter(VisualizationVersion.visualization_id == visualization_id)
        .count()
    )


def test_concurrent_create_visualization_and_create_version_no_orphans(tmp_path):
    db_path = _init_db(tmp_path)
    lock_root = tmp_path

    for iteration in range(4):
        viz_id = f"viz-create-race-{iteration:04d}"
        outcomes = []
        guard = threading.Lock()

        def worker(idx, viz_id=viz_id, outcomes=outcomes, guard=guard):
            with _session(db_path) as db:
                if idx == 0:
                    try:
                        viz, version = create_visualization(
                            db,
                            project_id="p1",
                            spec=_spec(viz_id=viz_id),
                            lock_root=lock_root,
                        )
                    except Exception as exc:
                        with guard:
                            outcomes.append(
                                ("create", "error", type(exc).__name__, str(exc))
                            )
                    else:
                        with guard:
                            outcomes.append(
                                (
                                    "create",
                                    "ok",
                                    version.id,
                                    version.version_number,
                                    version.parent_version_id,
                                )
                            )
                else:
                    try:
                        version = create_version(
                            db,
                            visualization_id=viz_id,
                            spec=_spec(viz_id=viz_id),
                            operation="UPDATE",
                            user_request="early update",
                            lock_root=lock_root,
                        )
                    except VisualizationNotFoundError as exc:
                        with guard:
                            outcomes.append(("version", "not-found", str(exc)))
                    except Exception as exc:
                        with guard:
                            outcomes.append(
                                ("version", "error", type(exc).__name__, str(exc))
                            )
                    else:
                        with guard:
                            outcomes.append(
                                (
                                    "version",
                                    "ok",
                                    version.id,
                                    version.version_number,
                                    version.parent_version_id,
                                )
                            )

        errors = _run_threads(2, worker)
        assert errors == [], [repr(error) for error in errors]
        create_outcomes = [item for item in outcomes if item[0] == "create"]
        version_outcomes = [item for item in outcomes if item[0] == "version"]
        assert len(create_outcomes) == 1, outcomes
        assert len(version_outcomes) == 1, outcomes
        assert create_outcomes[0][1] == "ok", outcomes
        assert create_outcomes[0][3] == 1
        assert create_outcomes[0][4] is None
        v1_id = create_outcomes[0][2]
        assert version_outcomes[0][1] in ("ok", "not-found"), outcomes
        version_succeeded = version_outcomes[0][1] == "ok"
        if version_succeeded:
            version_id, version_number, parent_id = version_outcomes[0][2:5]
            assert version_number == 2
            assert parent_id == v1_id
        else:
            version_id = None

        with _session(db_path) as db:
            viz_row = get_visualization(db, viz_id)
            versions = list_versions(db, viz_id)
            expected_numbers = [1, 2] if version_succeeded else [1]
            assert [v.version_number for v in versions] == expected_numbers
            expected_count = 2 if version_succeeded else 1
            assert _version_count(db, viz_id) == expected_count
            top_version = versions[-1]
            assert viz_row.current_version_number == top_version.version_number
            assert viz_row.current_version_id == top_version.id
            assert get_current_version(db, viz_id).id == top_version.id
            if version_succeeded:
                assert version_id == top_version.id
                assert top_version.parent_version_id == v1_id
            else:
                assert top_version.id == v1_id
                assert top_version.parent_version_id is None
            for row in versions:
                assert row.visualization_id == viz_id
                if row.version_number > 1:
                    parent = db.get(VisualizationVersion, row.parent_version_id)
                    assert parent is not None
                    assert parent.visualization_id == viz_id
                    assert parent.version_number < row.version_number


def test_concurrent_duplicate_create_visualization_single_winner(tmp_path):
    db_path = _init_db(tmp_path)
    lock_root = tmp_path
    viz_id = "viz-duplicate-create"
    worker_count = 8
    successes = []
    failures = []
    guard = threading.Lock()

    def worker(idx):
        with _session(db_path) as db:
            try:
                viz, version = create_visualization(
                    db,
                    project_id="p1",
                    spec=_spec(viz_id=viz_id),
                    operation="CREATE",
                    user_request=f"create {idx}",
                    lock_root=lock_root,
                )
            except VisualizationValidationError as exc:
                with guard:
                    failures.append(exc)
            else:
                with guard:
                    successes.append(
                        (
                            viz.id,
                            version.id,
                            version.version_number,
                            version.parent_version_id,
                        )
                    )

    errors = _run_threads(worker_count, worker)
    assert errors == [], [repr(error) for error in errors]
    assert len(successes) == 1, successes
    assert len(failures) == worker_count - 1
    assert {exc.__class__ for exc in failures} == {VisualizationValidationError}
    for exc in failures:
        assert viz_id in str(exc)
        assert "already exists" in str(exc)

    winner_viz_id, winner_version_id, version_number, parent_id = successes[0]
    assert winner_viz_id == viz_id
    assert version_number == 1
    assert parent_id is None

    with _session(db_path) as db:
        db.expire_all()
        assert db.query(Visualization).count() == 1
        assert db.query(VisualizationVersion).count() == 1
        viz_row = get_visualization(db, viz_id)
        assert viz_row.current_version_id == winner_version_id
        assert viz_row.current_version_number == 1
        versions = list_versions(db, viz_id)
        assert len(versions) == 1
        assert versions[0].id == winner_version_id
        assert versions[0].version_number == 1
        assert versions[0].parent_version_id is None
        assert get_current_version(db, viz_id).id == winner_version_id
