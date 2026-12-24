"""Direct tests for the shared execution service contract.

These call ``execute_and_record`` directly (not via ``/execute``) so they pin two
behaviors that the endpoint-level tests cannot detect:

* the service FLUSHES but never COMMITs (the caller owns the transaction), and
* ``confirmed_by`` / ``trigger_message_id`` land in the provenance payload only
  when supplied.
"""

from __future__ import annotations

import csv
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import bioa.db.models  # noqa: F401  register tables on Base.metadata
from bioa.db.base import Base
from bioa.db.models import Artifact, Project, ProvenanceRecord, Task
from bioa.execution.service import execute_and_record
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"
N_GENES = 60
SAMPLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
TREATED = {"S4", "S5", "S6"}


def _write_fixtures(root: Path) -> tuple[Path, Path]:
    """Planted-gene counts/group CSVs (same shape as test_de_skill_e2e)."""
    genes = [f"g{i:02d}" for i in range(1, N_GENES + 1)]
    base = {g: 40 + (i * 17) % 50 for i, g in enumerate(genes)}
    counts = root / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *SAMPLES])
        for g in genes:
            row = []
            for s in SAMPLES:
                v = base[g]
                if s in TREATED and g == "g01":
                    v *= 8
                elif s in TREATED and g == "g02":
                    v = max(1, v // 8)
                row.append(int(v))
            w.writerow([g, *row])
    group = root / "group.csv"
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in SAMPLES:
            w.writerow([s, "treated" if s in TREATED else "control"])
    return counts, group


def _new_session_and_task() -> tuple[object, Task]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add_all(
        [
            Project(id="proj-1", name="p"),
            Task(id="task-1", project_id="proj-1", title="de"),
        ]
    )
    db.commit()  # setup committed before assertions
    return db, db.get(Task, "task-1")


def _contract():
    return discover(SKILLS_DIR).get("differential_expression")


def test_execute_and_record_flushes_but_does_not_commit_and_records_confirmation(
    tmp_path,
):
    db, task = _new_session_and_task()
    try:
        contract = _contract()
        counts, group = _write_fixtures(tmp_path)

        # Patch the instance attribute: ``db.commit`` resolves from the instance
        # __dict__ (a plain function on the class is a non-data descriptor, so the
        # instance entry wins). If the service called ``db.commit()`` it would hit
        # this spy and increment the count -- the assertion below is a real guard.
        real_commit = db.commit
        with mock.patch.object(db, "commit", wraps=real_commit) as commit_spy:
            outcome = execute_and_record(
                db,
                task,
                contract,
                {"counts": counts, "group": group},
                {"contrast": "treated_vs_control"},
                tmp_path / "data",
                confirmed_by="user_turn",
                trigger_message_id="msg-123",
            )

        # Service must NOT commit; the caller owns the transaction.
        assert commit_spy.call_count == 0
        assert db.in_transaction() is True

        assert outcome.result.ok is True, outcome.result.stderr

        # Flush made the rows visible within this session's still-open transaction.
        record = db.execute(
            select(ProvenanceRecord).where(ProvenanceRecord.task_id == task.id)
        ).scalar_one()
        assert record.record_type == "skill_run"
        assert record.payload_json["confirmed_by"] == "user_turn"
        assert record.payload_json["trigger_message_id"] == "msg-123"

        artifacts = list(
            db.execute(select(Artifact).where(Artifact.task_id == task.id)).scalars()
        )
        assert len(artifacts) == 3
    finally:
        db.close()


def test_execute_and_record_omits_optional_provenance_keys_when_none(tmp_path):
    db, task = _new_session_and_task()
    try:
        contract = _contract()
        counts, group = _write_fixtures(tmp_path)

        real_commit = db.commit
        with mock.patch.object(db, "commit", wraps=real_commit) as commit_spy:
            outcome = execute_and_record(
                db,
                task,
                contract,
                {"counts": counts, "group": group},
                {"contrast": "treated_vs_control"},
                tmp_path / "data",
            )

        assert commit_spy.call_count == 0
        assert outcome.result.ok is True, outcome.result.stderr

        record = db.execute(
            select(ProvenanceRecord).where(ProvenanceRecord.task_id == task.id)
        ).scalar_one()
        assert "confirmed_by" not in record.payload_json
        assert "trigger_message_id" not in record.payload_json
    finally:
        db.close()


def test_execute_and_record_with_relative_data_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db, task = _new_session_and_task()
    try:
        contract = _contract()
        counts, group = _write_fixtures(tmp_path)
        outcome = execute_and_record(
            db,
            task,
            contract,
            {"counts": counts, "group": group},
            {"contrast": "treated_vs_control"},
            Path("data"),
        )
        assert outcome.result.ok is True, outcome.result.stderr
        assert outcome.workspace == Path("data") / "workspaces" / "proj-1"
        for artifact in outcome.result.artifacts:
            assert artifact.path.startswith("outputs/")
            assert "differential_expression/" not in artifact.path
            assert (outcome.workspace / artifact.path).resolve().is_file()
        rows = list(
            db.execute(select(Artifact).where(Artifact.task_id == task.id)).scalars()
        )
        assert len(rows) == 3
        assert all(Path(row.path).is_file() for row in rows)
    finally:
        db.close()
