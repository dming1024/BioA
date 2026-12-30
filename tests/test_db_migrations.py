"""WP0 database migration foundation tests (ADR-003)."""

from __future__ import annotations

import shutil

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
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
from bioa.services import init_runtime

V2_TABLES = {"visualizations", "visualization_versions"}


def _engine(path):
    return create_engine(f"sqlite:///{path}")


def _build_legacy_database(path, *, rows: bool = True):
    """Create a copy of the legacy (user_version=0) 17-table v1 baseline schema with rows."""
    engine = _engine(path)
    with engine.begin() as conn:
        for statement in migrations_mod.BASELINE_DDL:
            conn.exec_driver_sql(statement)
        if rows:
            conn.exec_driver_sql(
                "INSERT INTO projects (id, name, description, created_at, updated_at) "
                "VALUES ('legacy-proj', 'Legacy', 'kept', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            conn.exec_driver_sql(
                "INSERT INTO tasks (id, project_id, title, analysis_type, state, created_at, updated_at) "
                "VALUES ('legacy-task', 'legacy-proj', 'Legacy task', NULL, 'completed', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            conn.exec_driver_sql(
                "INSERT INTO artifacts (id, task_id, execution_id, kind, path, sha256, size_bytes, "
                "inference_type, meta_json, created_at) "
                "VALUES ('legacy-art', 'legacy-task', NULL, 'table', '/tmp/legacy.csv', 'abc123', "
                "10, NULL, NULL, CURRENT_TIMESTAMP)"
            )
            conn.exec_driver_sql(
                "INSERT INTO provenance_records (id, task_id, execution_id, record_type, "
                "payload_json, created_at) "
                "VALUES ('legacy-prov', 'legacy-task', NULL, 'skill_run', "
                "'{\"run_id\": \"old-run\", \"result_id\": \"res-old\"}', CURRENT_TIMESTAMP)"
            )
            conn.exec_driver_sql(
                "INSERT INTO project_messages (id, project_id, task_id, role, message_type, "
                "content, payload_json, created_at) "
                "VALUES ('legacy-msg', 'legacy-proj', 'legacy-task', 'user', 'text', '旧消息', "
                "NULL, CURRENT_TIMESTAMP)"
            )
        conn.exec_driver_sql("PRAGMA user_version = 0")
    engine.dispose()


def _build_v1_database(path, *, insert_project: bool = False):
    """Create an explicit v1 database from frozen BASELINE_DDL (no ORM create_all)."""
    engine = _engine(path)
    with engine.begin() as conn:
        for statement in migrations_mod.BASELINE_DDL:
            conn.exec_driver_sql(statement)
        if insert_project:
            conn.exec_driver_sql(
                "INSERT INTO projects (id, name, description, created_at, updated_at) "
                "VALUES ('v1-proj', 'V1 Project', 'kept', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        conn.exec_driver_sql(f"PRAGMA user_version = {migrations_mod.BASELINE_SCHEMA_VERSION}")
    return engine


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
        assert set(inspect(engine).get_table_names()) == before_tables | V2_TABLES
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
        assert tables == set(BASELINE_TABLES) | V2_TABLES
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
        assert set(inspect(engine).get_table_names()) == set(BASELINE_TABLES) | V2_TABLES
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
        monkeypatch.setattr(
            migrations_mod,
            "SCHEMA_SNAPSHOTS",
            {
                1: migrations_mod.BASELINE_SCHEMA,
                2: {**migrations_mod.BASELINE_SCHEMA, "migration_probe": ("id",)},
            },
        )
        # Legacy DB first gets baseline version 1 then migration 2.
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        tables = set(inspect(engine).get_table_names())
        assert tables == set(BASELINE_TABLES) | {"migration_probe"}
        # Repeated run does not re-apply the migration.
        assert migrate_database(engine) == 2
    finally:
        engine.dispose()


# ---------------------------------------------------------------- version-aware schema

def test_baseline_schema_is_explicit_and_matches_fresh_v1_database(tmp_path):
    schema = getattr(migrations_mod, "BASELINE_SCHEMA", None)
    assert isinstance(schema, dict) and schema, "BASELINE_SCHEMA must be explicitly defined"
    assert set(schema) == set(BASELINE_TABLES)
    engine = _build_v1_database(tmp_path / "baseline_check.db")
    try:
        inspector = inspect(engine)
        assert set(inspector.get_table_names()) == set(BASELINE_TABLES)
        for table, columns in schema.items():
            actual = {c["name"] for c in inspector.get_columns(table)}
            assert actual == set(columns), f"column drift for {table}"
        # validate_schema accepts an explicit target version.
        migrations_mod.validate_schema(engine, version=1)
        assert get_schema_version(engine) == 1
    finally:
        engine.dispose()


def test_schema_snapshots_exist_for_supported_versions():
    assert set(migrations_mod.SCHEMA_SNAPSHOTS) >= {1, 2}
    assert migrations_mod.SCHEMA_SNAPSHOTS[1] == migrations_mod.BASELINE_SCHEMA
    assert {"visualizations", "visualization_versions"} <= set(migrations_mod.SCHEMA_SNAPSHOTS[2])


def test_expected_schema_for_missing_version_raises():
    with pytest.raises(SchemaMigrationError, match="snapshot"):
        migrations_mod.expected_schema_for_version(999)


def test_future_orm_table_does_not_affect_v1_or_v2_validation(tmp_path):
    from sqlalchemy import Column, String, Table

    path = tmp_path / "future_orm.db"
    engine = _engine(path)
    future = Table("simulated_future_table", Base.metadata, Column("id", String, primary_key=True))
    try:
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        tables = set(inspect(engine).get_table_names())
        assert tables == set(BASELINE_TABLES) | V2_TABLES
        assert "simulated_future_table" not in tables
        migrations_mod.validate_schema(engine, version=1)
        migrations_mod.validate_schema(engine, version=2)
    finally:
        Base.metadata.remove(future)
        engine.dispose()


def test_fresh_v2_database_has_visualization_tables_and_rows(tmp_path):
    from bioa.db.models import Project, Visualization, VisualizationVersion

    path = tmp_path / "fresh_v2.db"
    engine = _engine(path)
    try:
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        inspector = inspect(engine)
        snapshot = migrations_mod.SCHEMA_SNAPSHOTS[2]
        for table in ("visualizations", "visualization_versions"):
            actual = {c["name"] for c in inspector.get_columns(table)}
            assert actual == set(snapshot[table]), f"column drift for {table}"
            orm_columns = {c.name for c in Base.metadata.tables[table].columns}
            assert orm_columns == set(snapshot[table])

        Session = sessionmaker(bind=engine, expire_on_commit=False)
        with Session() as db:
            db.add(Project(id="proj-viz", name="Viz Project"))
            db.flush()
            viz = Visualization(
                project_id="proj-viz",
                analysis_result_id="res-1",
                chart_type="volcano",
            )
            db.add(viz)
            db.flush()
            version = VisualizationVersion(
                visualization_id=viz.id,
                version_number=1,
                operation="CREATE",
                spec_json={"schema_version": "bioa.visualization_spec/v1"},
            )
            db.add(version)
            db.commit()
            viz_id = viz.id
            version_id = version.id
            assert viz_id.startswith("viz-") and len(viz_id) == len("viz-") + 12
            assert version_id.startswith("vviz-") and len(version_id) == len("vviz-") + 12

            db.add(
                VisualizationVersion(
                    visualization_id=viz_id,
                    version_number=1,
                    operation="UPDATE",
                    spec_json={},
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
            db.rollback()

            stored = db.query(Visualization).one()
            assert stored.id == viz_id
            assert stored.chart_type == "volcano"
            assert stored.current_version_id is None
            assert stored.current_version_number is None
            assert db.query(VisualizationVersion).count() == 1
    finally:
        engine.dispose()


def test_v1_database_upgrades_to_v2_with_rows_preserved(tmp_path):
    engine = _build_v1_database(tmp_path / "v1_upgrade.db", insert_project=True)
    try:
        assert get_schema_version(engine) == 1
        assert set(inspect(engine).get_table_names()) == set(BASELINE_TABLES)
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        tables = set(inspect(engine).get_table_names())
        assert tables == set(BASELINE_TABLES) | V2_TABLES
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT name FROM projects WHERE id='v1-proj'"
            ).scalar() == "V1 Project"
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM visualizations").scalar() == 0
    finally:
        engine.dispose()


def test_missing_snapshot_for_current_version_raises(tmp_path, monkeypatch):
    engine = _engine(tmp_path / "missing_snapshot.db")
    try:
        monkeypatch.setattr(
            migrations_mod,
            "SCHEMA_SNAPSHOTS",
            {1: migrations_mod.BASELINE_SCHEMA},
        )
        with pytest.raises(SchemaMigrationError, match="snapshot"):
            migrate_database(engine)
        assert get_schema_version(engine) == 0
    finally:
        engine.dispose()


def test_v1_database_with_future_orm_table_migrates_to_v2(tmp_path):
    from sqlalchemy import Column, String, Table

    engine = _build_v1_database(tmp_path / "forward_v1.db", insert_project=True)
    future = Table("simulated_visualizations", Base.metadata, Column("id", String, primary_key=True))
    try:
        # v1 validation must succeed against the frozen v1 snapshot despite
        # the future ORM table being present in Base.metadata.
        migrations_mod.validate_schema(engine, version=1)
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        tables = set(inspect(engine).get_table_names())
        assert tables == set(BASELINE_TABLES) | V2_TABLES
        assert "simulated_visualizations" not in tables
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT name FROM projects WHERE id='v1-proj'"
            ).scalar() == "V1 Project"
        # Idempotent: a second call does not re-run migration 2.
        assert migrate_database(engine) == 2
    finally:
        Base.metadata.remove(future)
        engine.dispose()


def test_legacy_v0_database_with_future_orm_table_validates_baseline_then_migrates(tmp_path):
    from sqlalchemy import Column, String, Table

    path = tmp_path / "forward_legacy.db"
    _build_legacy_database(path)
    engine = _engine(path)
    future = Table("simulated_visualizations", Base.metadata, Column("id", String, primary_key=True))
    try:
        assert migrate_database(engine) == 2
        assert get_schema_version(engine) == 2
        tables = set(inspect(engine).get_table_names())
        assert tables == set(BASELINE_TABLES) | V2_TABLES
        assert "simulated_visualizations" not in tables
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

    v2_snapshot = {**migrations_mod.BASELINE_SCHEMA, "migration_two": ("id",)}
    v3_snapshot = {**v2_snapshot, "simulated_visualizations": ("id",)}
    monkeypatch.setattr(migrations_mod, "CURRENT_SCHEMA_VERSION", 3)
    monkeypatch.setattr(
        migrations_mod,
        "MIGRATIONS",
        (
            migrations_mod.Migration(version=2, name="migration two", upgrade=_m2),
            migrations_mod.Migration(version=3, name="migration three", upgrade=_m3),
        ),
    )
    monkeypatch.setattr(
        migrations_mod,
        "SCHEMA_SNAPSHOTS",
        {1: migrations_mod.BASELINE_SCHEMA, 2: v2_snapshot, 3: v3_snapshot},
    )
    try:
        assert migrate_database(engine) == 3
        assert get_schema_version(engine) == 3
        assert calls == [2, 3]
        assert baseline_seen == {2: True, 3: True}
        tables = set(inspect(engine).get_table_names())
        assert tables == set(BASELINE_TABLES) | {"migration_two", "simulated_visualizations"}
        # Idempotent repeat: no migration re-runs.
        assert migrate_database(engine) == 3
        assert calls == [2, 3]
    finally:
        Base.metadata.remove(future)
        engine.dispose()
