"""WP0 database migration foundation tests (ADR-003)."""

from __future__ import annotations

import shutil

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.core.config import Settings
from bioa.db import migrations as migrations_mod
from bioa.db.base import Base
from bioa.db.migrations import (
    BASELINE_TABLES,
    CURRENT_SCHEMA_VERSION,
    SchemaMigrationError,
    get_schema_version,
    migrate_database,
)
from bioa.db.models import Artifact, Project, ProjectMessage, ProvenanceRecord, Task
from bioa.services import init_runtime


def _engine(path):
    return create_engine(f"sqlite:///{path}")


def _build_legacy_database(path, *, rows: bool = True):
    """Create a copy of the legacy (user_version=0) 17-table schema with rows."""
    engine = _engine(path)
    Base.metadata.create_all(engine)
    if rows:
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        with Session() as db:
            db.add(Project(id="legacy-proj", name="Legacy", description="kept"))
            db.add(Task(id="legacy-task", project_id="legacy-proj", title="Legacy task", state="completed"))
            db.add(
                Artifact(
                    id="legacy-art",
                    task_id="legacy-task",
                    kind="table",
                    path="/tmp/legacy.csv",
                    sha256="abc123",
                    size_bytes=10,
                )
            )
            db.add(
                ProvenanceRecord(
                    id="legacy-prov",
                    task_id="legacy-task",
                    record_type="skill_run",
                    payload_json={"run_id": "old-run", "result_id": "res-old"},
                )
            )
            db.add(
                ProjectMessage(
                    id="legacy-msg",
                    project_id="legacy-proj",
                    task_id="legacy-task",
                    role="user",
                    content="旧消息",
                )
            )
            db.commit()
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA user_version = 0")
    engine.dispose()


def _row_counts(engine) -> dict[str, int]:
    with engine.connect() as conn:
        return {
            table: int(conn.exec_driver_sql(f'SELECT COUNT(*) FROM "{table}"').scalar() or 0)
            for table in BASELINE_TABLES
        }


def test_migration_from_copy_of_legacy_schema_preserves_rows(tmp_path):
    legacy_path = tmp_path / "legacy.db"
    _build_legacy_database(legacy_path)
    copy_path = tmp_path / "legacy_copy.db"
    shutil.copyfile(legacy_path, copy_path)

    engine = _engine(copy_path)
    try:
        assert get_schema_version(engine) == 0
        before_counts = _row_counts(engine)
        before_tables = set(inspect(engine).get_table_names())
        assert before_tables == set(BASELINE_TABLES)
        assert before_counts["projects"] == 1
        assert before_counts["tasks"] == 1
        assert before_counts["artifacts"] == 1
        assert before_counts["provenance_records"] == 1
        assert before_counts["project_messages"] == 1

        assert migrate_database(engine) == CURRENT_SCHEMA_VERSION
        assert get_schema_version(engine) == CURRENT_SCHEMA_VERSION
        assert set(inspect(engine).get_table_names()) == before_tables
        assert _row_counts(engine) == before_counts

        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT name FROM projects WHERE id='legacy-proj'").scalar() == "Legacy"
            assert conn.exec_driver_sql("SELECT content FROM project_messages WHERE id='legacy-msg'").scalar() == "旧消息"
            assert conn.exec_driver_sql("SELECT payload_json FROM provenance_records WHERE id='legacy-prov'").scalar()

        # Repeated invocation is idempotent and preserves data.
        assert migrate_database(engine) == CURRENT_SCHEMA_VERSION
        assert get_schema_version(engine) == CURRENT_SCHEMA_VERSION
        assert _row_counts(engine) == before_counts
    finally:
        engine.dispose()


def test_fresh_database_initialization(tmp_path):
    path = tmp_path / "fresh.db"
    engine = _engine(path)
    try:
        assert get_schema_version(engine) == 0
        assert inspect(engine).get_table_names() == []
        assert migrate_database(engine) == CURRENT_SCHEMA_VERSION
        assert get_schema_version(engine) == CURRENT_SCHEMA_VERSION
        tables = set(inspect(engine).get_table_names())
        assert set(BASELINE_TABLES) <= tables
        assert set(inspect(engine).get_table_names()) == set(BASELINE_TABLES)
        assert all(v == 0 for v in _row_counts(engine).values())
        # Idempotent repeated call.
        assert migrate_database(engine) == CURRENT_SCHEMA_VERSION
    finally:
        engine.dispose()


def test_init_runtime_uses_migrations_for_fresh_database(tmp_path):
    settings = Settings(
        env="test",
        data_dir=str(tmp_path / "data"),
        database_url=f"sqlite:///{tmp_path / 'runtime.db'}",
        skills_dir=str(tmp_path / "skills"),
        community_skills_dir=str(tmp_path / "community"),
        llm_provider="disabled",
    )
    init_runtime(settings)
    engine = _engine(tmp_path / "runtime.db")
    try:
        assert get_schema_version(engine) == CURRENT_SCHEMA_VERSION
        assert set(inspect(engine).get_table_names()) == set(BASELINE_TABLES)
    finally:
        engine.dispose()


def test_init_runtime_opens_legacy_database_without_data_loss(tmp_path):
    legacy_path = tmp_path / "legacy_runtime.db"
    _build_legacy_database(legacy_path)
    settings = Settings(
        env="test",
        data_dir=str(tmp_path / "data"),
        database_url=f"sqlite:///{legacy_path}",
        skills_dir=str(tmp_path / "skills"),
        community_skills_dir=str(tmp_path / "community"),
        llm_provider="disabled",
    )
    init_runtime(settings)
    engine = _engine(legacy_path)
    try:
        assert get_schema_version(engine) == CURRENT_SCHEMA_VERSION
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM projects").scalar() == 1
            assert conn.exec_driver_sql("SELECT content FROM project_messages").scalar() == "旧消息"
    finally:
        engine.dispose()


def test_legacy_schema_missing_column_fails_without_modifying_database(tmp_path):
    path = tmp_path / "broken.db"
    _build_legacy_database(path)
    engine = _engine(path)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE projects DROP COLUMN description")
        with pytest.raises(SchemaMigrationError, match="missing columns"):
            migrate_database(engine)
        assert get_schema_version(engine) == 0
        # No masking via create_all: tables/columns unchanged and rows intact.
        cols = {c["name"] for c in inspect(engine).get_columns("projects")}
        assert "description" not in cols
        assert set(inspect(engine).get_table_names()) == set(BASELINE_TABLES)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM projects").scalar() == 1
    finally:
        engine.dispose()


def test_newer_database_schema_version_is_rejected(tmp_path):
    path = tmp_path / "newer.db"
    engine = _engine(path)
    try:
        migrate_database(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA user_version = 999")
        with pytest.raises(SchemaMigrationError, match="newer than this BioA build"):
            migrate_database(engine)
        assert get_schema_version(engine) == 999
    finally:
        engine.dispose()


def test_ordered_future_migration_runner_applies_in_transaction(tmp_path, monkeypatch):
    path = tmp_path / "future.db"
    _build_legacy_database(path)
    engine = _engine(path)
    try:
        def _add_probe(conn):
            conn.exec_driver_sql("CREATE TABLE migration_probe (id INTEGER PRIMARY KEY)")

        monkeypatch.setattr(migrations_mod, "CURRENT_SCHEMA_VERSION", 2)
        monkeypatch.setattr(
            migrations_mod,
            "MIGRATIONS",
            (migrations_mod.Migration(version=2, name="probe", upgrade=_add_probe),),
        )
        # Legacy DB first gets baseline version 1 then migration 2.
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        tables = set(inspect(engine).get_table_names())
        assert "migration_probe" in tables
        assert set(BASELINE_TABLES) <= tables
        # Repeated run does not re-apply the migration.
        assert migrate_database(engine) == 2
    finally:
        engine.dispose()


# ---------------------------------------------------------------- version-aware schema

def test_baseline_schema_is_explicit_and_matches_fresh_v1_database(tmp_path):
    schema = getattr(migrations_mod, "BASELINE_SCHEMA", None)
    assert isinstance(schema, dict) and schema, "BASELINE_SCHEMA must be explicitly defined"
    assert set(schema) == set(BASELINE_TABLES)
    path = tmp_path / "baseline_check.db"
    engine = _engine(path)
    try:
        assert migrate_database(engine) == 1
        inspector = inspect(engine)
        assert set(inspector.get_table_names()) == set(BASELINE_TABLES)
        for table, columns in schema.items():
            actual = {c["name"] for c in inspector.get_columns(table)}
            assert actual == set(columns), f"column drift for {table}"
        # validate_schema accepts an explicit target version.
        migrations_mod.validate_schema(engine, version=1)
    finally:
        engine.dispose()


def test_v1_database_with_future_orm_table_migrates_to_v2(tmp_path, monkeypatch):
    from sqlalchemy import Column, String, Table

    path = tmp_path / "forward_v1.db"
    engine = _engine(path)
    future = Table("simulated_visualizations", Base.metadata, Column("id", String, primary_key=True))
    try:
        assert migrate_database(engine) == 1
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO projects (id, name, created_at, updated_at) "
                "VALUES ('proj-keep', 'Keep me', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        # Future ORM model appears in Base.metadata before the migration runs.
        calls: list[int] = []

        def _add_future(conn):
            calls.append(2)
            conn.exec_driver_sql(
                "CREATE TABLE simulated_visualizations (id VARCHAR NOT NULL PRIMARY KEY)"
            )

        monkeypatch.setattr(migrations_mod, "CURRENT_SCHEMA_VERSION", 2)
        monkeypatch.setattr(
            migrations_mod,
            "MIGRATIONS",
            (migrations_mod.Migration(version=2, name="add simulated visualizations", upgrade=_add_future),),
        )
        # v1 validation must succeed against the frozen v1 baseline despite
        # the future ORM table being present in Base.metadata.
        migrations_mod.validate_schema(engine, version=1)
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        assert calls == [2]
        tables = set(inspect(engine).get_table_names())
        assert set(BASELINE_TABLES) <= tables
        assert "simulated_visualizations" in tables
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT name FROM projects WHERE id='proj-keep'"
            ).scalar() == "Keep me"
        # Idempotent: a second call does not re-run migration 2.
        assert migrate_database(engine) == 2
        assert calls == [2]
    finally:
        Base.metadata.remove(future)
        engine.dispose()


def test_legacy_v0_database_with_future_orm_table_validates_baseline_then_migrates(tmp_path, monkeypatch):
    from sqlalchemy import Column, String, Table

    path = tmp_path / "forward_legacy.db"
    _build_legacy_database(path)
    engine = _engine(path)
    future = Table("simulated_visualizations", Base.metadata, Column("id", String, primary_key=True))
    try:
        calls: list[int] = []

        def _add_future(conn):
            calls.append(2)
            conn.exec_driver_sql(
                "CREATE TABLE simulated_visualizations (id VARCHAR NOT NULL PRIMARY KEY)"
            )

        monkeypatch.setattr(migrations_mod, "CURRENT_SCHEMA_VERSION", 2)
        monkeypatch.setattr(
            migrations_mod,
            "MIGRATIONS",
            (migrations_mod.Migration(version=2, name="add simulated visualizations", upgrade=_add_future),),
        )
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        assert calls == [2]
        assert "simulated_visualizations" in set(inspect(engine).get_table_names())
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM projects").scalar() == 1
            assert conn.exec_driver_sql(
                "SELECT content FROM project_messages WHERE id='legacy-msg'"
            ).scalar() == "旧消息"
    finally:
        Base.metadata.remove(future)
        engine.dispose()


def test_fresh_database_applies_all_registered_migrations_in_order(tmp_path, monkeypatch):
    from sqlalchemy import Column, String, Table

    path = tmp_path / "fresh_multi.db"
    engine = _engine(path)
    future = Table("simulated_visualizations", Base.metadata, Column("id", String, primary_key=True))
    calls: list[int] = []
    baseline_seen: dict[int, bool] = {}

    def _check_has_baseline(conn) -> bool:
        return bool(
            conn.exec_driver_sql(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='projects'"
            ).scalar()
        )

    def _m2(conn):
        calls.append(2)
        baseline_seen[2] = _check_has_baseline(conn)
        conn.exec_driver_sql("CREATE TABLE migration_two (id INTEGER PRIMARY KEY)")

    def _m3(conn):
        calls.append(3)
        baseline_seen[3] = _check_has_baseline(conn)
        conn.exec_driver_sql(
            "CREATE TABLE simulated_visualizations (id VARCHAR NOT NULL PRIMARY KEY)"
        )

    monkeypatch.setattr(migrations_mod, "CURRENT_SCHEMA_VERSION", 3)
    monkeypatch.setattr(
        migrations_mod,
        "MIGRATIONS",
        (
            migrations_mod.Migration(version=2, name="migration two", upgrade=_m2),
            migrations_mod.Migration(version=3, name="migration three", upgrade=_m3),
        ),
    )
    try:
        assert migrate_database(engine) == 3
        assert get_schema_version(engine) == 3
        assert calls == [2, 3]
        assert baseline_seen == {2: True, 3: True}
        tables = set(inspect(engine).get_table_names())
        assert set(BASELINE_TABLES) <= tables
        assert {"migration_two", "simulated_visualizations"} <= tables
        # Idempotent repeat: no migration re-runs.
        assert migrate_database(engine) == 3
        assert calls == [2, 3]
    finally:
        Base.metadata.remove(future)
        engine.dispose()
