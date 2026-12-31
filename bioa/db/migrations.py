"""Versioned, additive SQLite schema migrations (ADR-003).

The schema version is stored in SQLite's ``PRAGMA user_version``.  Version 1
is the frozen baseline schema (17 tables) recorded explicitly below in
``BASELINE_SCHEMA`` / ``BASELINE_DDL``.  Every schema version has its own
explicit frozen snapshot in ``SCHEMA_SNAPSHOTS``; validation never consults
the latest ORM metadata, so later ORM models or columns cannot make existing
databases fail validation before migrations run.

Rules:

* Fresh, empty databases create the explicit v1 baseline DDL once, record
  version 1, and then apply every registered migration in order (updating
  ``user_version`` after each successful migration).
* Existing legacy databases (``user_version = 0`` with tables) are validated
  against the frozen v1 snapshot before being marked version 1.
* Databases at version >= 1 are validated against the frozen snapshot for
  their actual version before pending migrations run; after migration the
  resulting schema is validated again against the target snapshot.
* Missing snapshots, missing migrations or missing tables/columns fail loudly
  with :class:`SchemaMigrationError`; ``create_all`` is never run over an
  existing schema to mask missing tables/columns.
* Future migrations live in ``MIGRATIONS`` with explicit increasing versions
  and run inside transactions, updating ``user_version`` in the same
  transaction.  They are additive only, ordered and idempotent (the runner
  only applies versions above the database's current ``user_version``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from sqlalchemy import inspect
from sqlalchemy.engine import Connection, Engine

BASELINE_SCHEMA_VERSION = 1
CURRENT_SCHEMA_VERSION = 2

BASELINE_TABLES: tuple[str, ...] = (
    "projects",
    "project_files",
    "tasks",
    "conversation_messages",
    "scientific_contexts",
    "context_revisions",
    "data_inspections",
    "skills",
    "analysis_plans",
    "approval_records",
    "executions",
    "execution_logs",
    "artifacts",
    "provenance_records",
    "project_contexts",
    "project_context_revisions",
    "project_messages",
)

# Explicit frozen v1 baseline schema description (table -> expected columns).
BASELINE_SCHEMA: dict[str, tuple[str, ...]] = {
    'projects': (
        'id',
        'name',
        'description',
        'data_root',
        'created_at',
        'updated_at',
    ),
    'project_files': (
        'id',
        'project_id',
        'path',
        'rel_path',
        'size_bytes',
        'sha256',
        'file_format',
        'role',
        'read_only',
        'created_at',
    ),
    'tasks': (
        'id',
        'project_id',
        'title',
        'analysis_type',
        'state',
        'created_at',
        'updated_at',
    ),
    'conversation_messages': (
        'id',
        'task_id',
        'role',
        'message_type',
        'content',
        'payload_json',
        'created_at',
    ),
    'scientific_contexts': (
        'id',
        'task_id',
        'field_key',
        'value_json',
        'status',
        'source',
        'evidence_text',
        'is_required',
        'invalidates_dependents',
        'version',
        'created_at',
        'updated_at',
    ),
    'context_revisions': (
        'id',
        'task_id',
        'field_key',
        'prev_value_json',
        'new_value_json',
        'prev_status',
        'new_status',
        'source',
        'evidence_text',
        'version',
        'created_at',
    ),
    'data_inspections': (
        'id',
        'task_id',
        'file_id',
        'inspector',
        'input_sha256',
        'status',
        'report_json',
        'missing_fields_json',
        'created_at',
    ),
    'skills': (
        'id',
        'name',
        'version',
        'category',
        'path',
        'description',
        'knowledge_only',
        'inputs_schema_json',
        'outputs_contract_json',
        'execution_status',
        'metadata_json',
        'created_at',
        'updated_at',
    ),
    'analysis_plans': (
        'id',
        'task_id',
        'version',
        'status',
        'objective',
        'input_refs_json',
        'design_json',
        'assumptions_json',
        'methods_json',
        'selected_skills_json',
        'software_versions_json',
        'qc_json',
        'expected_outputs_json',
        'limitations_json',
        'validation_criteria_json',
        'inference_type',
        'plan_hash',
        'created_at',
    ),
    'approval_records': (
        'id',
        'task_id',
        'plan_id',
        'approval_type',
        'plan_version',
        'script_hash',
        'input_hashes_json',
        'image_ref',
        'image_digest',
        'approved_by',
        'decision',
        'comment',
        'created_at',
    ),
    'executions': (
        'id',
        'task_id',
        'plan_id',
        'approval_id',
        'attempt_no',
        'status',
        'image_ref',
        'image_digest',
        'script_hash',
        'input_hashes_json',
        'params_json',
        'started_at',
        'ended_at',
        'exit_code',
        'created_at',
    ),
    'execution_logs': (
        'id',
        'execution_id',
        'stream',
        'content',
        'created_at',
    ),
    'artifacts': (
        'id',
        'task_id',
        'execution_id',
        'kind',
        'path',
        'sha256',
        'size_bytes',
        'inference_type',
        'meta_json',
        'created_at',
    ),
    'provenance_records': (
        'id',
        'task_id',
        'execution_id',
        'record_type',
        'payload_json',
        'created_at',
    ),
    'project_contexts': (
        'id',
        'project_id',
        'field_key',
        'value_json',
        'status',
        'source',
        'evidence_text',
        'version',
        'created_at',
        'updated_at',
    ),
    'project_context_revisions': (
        'id',
        'project_id',
        'field_key',
        'prev_value_json',
        'new_value_json',
        'prev_status',
        'new_status',
        'source',
        'evidence_text',
        'version',
        'created_at',
    ),
    'project_messages': (
        'id',
        'project_id',
        'task_id',
        'role',
        'message_type',
        'content',
        'payload_json',
        'created_at',
    ),
}

# Explicit frozen v2 schema description: v1 baseline plus visualization
# persistence tables.  Each version owns an independent copy; older snapshots
# are never rewritten.
V2_SCHEMA: dict[str, tuple[str, ...]] = {
    **BASELINE_SCHEMA,
    'visualizations': (
        'id',
        'project_id',
        'analysis_result_id',
        'chart_type',
        'current_version_id',
        'current_version_number',
        'created_at',
        'updated_at',
    ),
    'visualization_versions': (
        'id',
        'visualization_id',
        'version_number',
        'parent_version_id',
        'operation',
        'user_request',
        'spec_json',
        'renderer_metadata_json',
        'output_artifact_refs_json',
        'created_at',
    ),
}

SCHEMA_SNAPSHOTS: dict[int, dict[str, tuple[str, ...]]] = {
    1: BASELINE_SCHEMA,
    2: V2_SCHEMA,
}

# Explicit frozen v1 baseline DDL used to create fresh databases without
# consulting the latest ORM metadata.  Later ORM models/columns are added only
# through ordered migrations.
BASELINE_DDL: tuple[str, ...] = (
    """
CREATE TABLE projects (
	id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	description TEXT,
	data_root VARCHAR,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id)
)
""",
    """
CREATE TABLE skills (
	id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	version VARCHAR NOT NULL,
	category VARCHAR,
	path VARCHAR,
	description TEXT,
	knowledge_only BOOLEAN NOT NULL,
	inputs_schema_json JSON,
	outputs_contract_json JSON,
	execution_status VARCHAR NOT NULL,
	metadata_json JSON,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_skill_status CHECK (execution_status IN ('draft', 'validated', 'registered'))
)
""",
    """
CREATE TABLE project_context_revisions (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	field_key VARCHAR NOT NULL,
	prev_value_json JSON,
	new_value_json JSON,
	prev_status VARCHAR,
	new_status VARCHAR,
	source VARCHAR,
	evidence_text TEXT,
	version INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id)
)
""",
    """
CREATE TABLE project_contexts (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	field_key VARCHAR NOT NULL,
	value_json JSON,
	status VARCHAR NOT NULL,
	source VARCHAR,
	evidence_text TEXT,
	version INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_pctx_project_field UNIQUE (project_id, field_key),
	CONSTRAINT ck_pctx_status CHECK (status IN ('file_verified', 'user_confirmed', 'agent_inferred', 'missing')),
	FOREIGN KEY(project_id) REFERENCES projects (id)
)
""",
    """
CREATE TABLE project_files (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	path VARCHAR NOT NULL,
	rel_path VARCHAR NOT NULL,
	size_bytes INTEGER NOT NULL,
	sha256 VARCHAR,
	file_format VARCHAR,
	role VARCHAR NOT NULL,
	read_only BOOLEAN NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id)
)
""",
    """
CREATE TABLE tasks (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	title VARCHAR NOT NULL,
	analysis_type VARCHAR,
	state VARCHAR NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_task_state CHECK (state IN ('created', 'understanding', 'data_discovery', 'interview', 'context_validation', 'planning', 'awaiting_plan_approval', 'plan_approved', 'script_preparation', 'awaiting_execution_approval', 'executing', 'validating_results', 'completed', 'failed', 'blocked', 'cancelled')),
	FOREIGN KEY(project_id) REFERENCES projects (id)
)
""",
    """
CREATE TABLE analysis_plans (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	version INTEGER NOT NULL,
	status VARCHAR NOT NULL,
	objective TEXT,
	input_refs_json JSON,
	design_json JSON,
	assumptions_json JSON,
	methods_json JSON,
	selected_skills_json JSON,
	software_versions_json JSON,
	qc_json JSON,
	expected_outputs_json JSON,
	limitations_json JSON,
	validation_criteria_json JSON,
	inference_type VARCHAR NOT NULL,
	plan_hash VARCHAR,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_plan_status CHECK (status IN ('draft', 'current', 'superseded', 'invalidated')),
	CONSTRAINT ck_plan_inference CHECK (inference_type IN ('confirmatory', 'exploratory')),
	FOREIGN KEY(task_id) REFERENCES tasks (id)
)
""",
    """
CREATE TABLE context_revisions (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	field_key VARCHAR NOT NULL,
	prev_value_json JSON,
	new_value_json JSON,
	prev_status VARCHAR,
	new_status VARCHAR,
	source VARCHAR,
	evidence_text TEXT,
	version INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(task_id) REFERENCES tasks (id)
)
""",
    """
CREATE TABLE conversation_messages (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	role VARCHAR NOT NULL,
	message_type VARCHAR NOT NULL,
	content TEXT NOT NULL,
	payload_json JSON,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_msg_role CHECK (role IN ('user', 'agent', 'tool', 'system')),
	FOREIGN KEY(task_id) REFERENCES tasks (id)
)
""",
    """
CREATE TABLE data_inspections (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	file_id VARCHAR,
	inspector VARCHAR NOT NULL,
	input_sha256 VARCHAR,
	status VARCHAR NOT NULL,
	report_json JSON,
	missing_fields_json JSON,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_insp_status CHECK (status IN ('ok', 'warn', 'blocked')),
	FOREIGN KEY(task_id) REFERENCES tasks (id),
	FOREIGN KEY(file_id) REFERENCES project_files (id)
)
""",
    """
CREATE TABLE project_messages (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	task_id VARCHAR,
	role VARCHAR NOT NULL,
	message_type VARCHAR NOT NULL,
	content TEXT NOT NULL,
	payload_json JSON,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_pmsg_role CHECK (role IN ('user', 'agent', 'tool', 'system')),
	FOREIGN KEY(project_id) REFERENCES projects (id),
	FOREIGN KEY(task_id) REFERENCES tasks (id)
)
""",
    """
CREATE TABLE scientific_contexts (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	field_key VARCHAR NOT NULL,
	value_json JSON,
	status VARCHAR NOT NULL,
	source VARCHAR,
	evidence_text TEXT,
	is_required BOOLEAN NOT NULL,
	invalidates_dependents BOOLEAN NOT NULL,
	version INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_ctx_task_field UNIQUE (task_id, field_key),
	CONSTRAINT ck_ctx_status CHECK (status IN ('file_verified', 'user_confirmed', 'agent_inferred', 'missing')),
	FOREIGN KEY(task_id) REFERENCES tasks (id)
)
""",
    """
CREATE TABLE approval_records (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	plan_id VARCHAR,
	approval_type VARCHAR NOT NULL,
	plan_version INTEGER,
	script_hash VARCHAR,
	input_hashes_json JSON,
	image_ref VARCHAR,
	image_digest VARCHAR,
	approved_by VARCHAR,
	decision VARCHAR NOT NULL,
	comment TEXT,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_appr_type CHECK (approval_type IN ('plan', 'execution')),
	CONSTRAINT ck_appr_decision CHECK (decision IN ('approved', 'rejected')),
	FOREIGN KEY(task_id) REFERENCES tasks (id),
	FOREIGN KEY(plan_id) REFERENCES analysis_plans (id)
)
""",
    """
CREATE TABLE executions (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	plan_id VARCHAR NOT NULL,
	approval_id VARCHAR NOT NULL,
	attempt_no INTEGER NOT NULL,
	status VARCHAR NOT NULL,
	image_ref VARCHAR,
	image_digest VARCHAR,
	script_hash VARCHAR,
	input_hashes_json JSON,
	params_json JSON,
	started_at DATETIME,
	ended_at DATETIME,
	exit_code INTEGER,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_exec_status CHECK (status IN ('prepared', 'running', 'succeeded', 'failed', 'cancelled')),
	FOREIGN KEY(task_id) REFERENCES tasks (id),
	FOREIGN KEY(plan_id) REFERENCES analysis_plans (id),
	FOREIGN KEY(approval_id) REFERENCES approval_records (id)
)
""",
    """
CREATE TABLE artifacts (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	execution_id VARCHAR,
	kind VARCHAR NOT NULL,
	path VARCHAR NOT NULL,
	sha256 VARCHAR,
	size_bytes INTEGER NOT NULL,
	inference_type VARCHAR,
	meta_json JSON,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_art_kind CHECK (kind IN ('table', 'figure', 'report', 'log', 'other')),
	CONSTRAINT ck_art_inference CHECK (inference_type IS NULL OR inference_type IN ('confirmatory', 'exploratory')),
	FOREIGN KEY(task_id) REFERENCES tasks (id),
	FOREIGN KEY(execution_id) REFERENCES executions (id)
)
""",
    """
CREATE TABLE execution_logs (
	id VARCHAR NOT NULL,
	execution_id VARCHAR NOT NULL,
	stream VARCHAR NOT NULL,
	content TEXT NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(execution_id) REFERENCES executions (id)
)
""",
    """
CREATE TABLE provenance_records (
	id VARCHAR NOT NULL,
	task_id VARCHAR NOT NULL,
	execution_id VARCHAR,
	record_type VARCHAR NOT NULL,
	payload_json JSON,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(task_id) REFERENCES tasks (id),
	FOREIGN KEY(execution_id) REFERENCES executions (id)
)
""",
)


class SchemaMigrationError(RuntimeError):
    """Raised when database initialization or migration cannot proceed safely."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    upgrade: Callable[[Connection], None]


_V2_VISUALIZATION_DDL: tuple[str, ...] = (
    """
CREATE TABLE IF NOT EXISTS visualizations (
	id VARCHAR NOT NULL,
	project_id VARCHAR NOT NULL,
	analysis_result_id VARCHAR NOT NULL,
	chart_type VARCHAR NOT NULL,
	current_version_id VARCHAR,
	current_version_number INTEGER,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(project_id) REFERENCES projects (id)
)
""",
    """
CREATE TABLE IF NOT EXISTS visualization_versions (
	id VARCHAR NOT NULL,
	visualization_id VARCHAR NOT NULL,
	version_number INTEGER NOT NULL,
	parent_version_id VARCHAR,
	operation VARCHAR NOT NULL,
	user_request TEXT,
	spec_json JSON NOT NULL,
	renderer_metadata_json JSON,
	output_artifact_refs_json JSON,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_viz_version_number UNIQUE (visualization_id, version_number),
	FOREIGN KEY(visualization_id) REFERENCES visualizations (id)
)
""",
)


def _add_visualization_tables(conn: Connection) -> None:
    for statement in _V2_VISUALIZATION_DDL:
        conn.exec_driver_sql(statement)


# Additive migrations beyond the version-1 baseline.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=2, name="create visualization tables", upgrade=_add_visualization_tables),
)


def expected_schema_for_version(version: int) -> dict[str, set[str]]:
    """Return the frozen snapshot table/column schema for a schema ``version``."""
    snapshot = SCHEMA_SNAPSHOTS.get(version)
    if snapshot is None:
        raise SchemaMigrationError(
            f"no frozen schema snapshot for schema version {version}"
        )
    return {table: set(columns) for table, columns in snapshot.items()}


def _validate_snapshot_coverage() -> None:
    missing_snapshots = [
        version
        for version in range(1, CURRENT_SCHEMA_VERSION + 1)
        if version not in SCHEMA_SNAPSHOTS
    ]
    if missing_snapshots:
        raise SchemaMigrationError(
            f"no frozen schema snapshot for schema version(s) {missing_snapshots}"
        )
    migration_versions = [migration.version for migration in MIGRATIONS]
    problems: list[str] = []
    for target in range(2, CURRENT_SCHEMA_VERSION + 1):
        count = migration_versions.count(target)
        if count == 0:
            problems.append(f"no migration registered for schema version {target}")
        elif count > 1:
            problems.append(f"duplicate migrations registered for schema version {target}")
    if problems:
        raise SchemaMigrationError("; ".join(problems))


def _user_tables(engine: Engine) -> set[str]:
    return {
        name
        for name in inspect(engine).get_table_names()
        if not name.startswith("sqlite_")
    }


def get_schema_version(engine: Engine) -> int:
    """Return the SQLite ``PRAGMA user_version`` (0 for legacy/uninitialized)."""
    if engine.dialect.name != "sqlite":
        raise SchemaMigrationError(
            f"migrations currently support SQLite only, got dialect {engine.dialect.name!r}"
        )
    with engine.connect() as conn:
        value = conn.exec_driver_sql("PRAGMA user_version").scalar()
        return int(value or 0)


def validate_schema(engine: Engine, *, version: int | None = None) -> None:
    """Validate that the tables/columns expected for ``version`` exist.

    When ``version`` is omitted the database's current ``user_version`` is
    used (legacy unversioned databases are validated against the v1 baseline).
    Extra columns/tables are tolerated (additive compatibility), but any
    missing expected table or column raises :class:`SchemaMigrationError`
    without modifying the database.
    """
    if version is None:
        version = get_schema_version(engine) or BASELINE_SCHEMA_VERSION
    expected = expected_schema_for_version(version)
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())
    problems: list[str] = []
    missing_tables = sorted(set(expected) - existing)
    if missing_tables:
        problems.append(f"missing tables: {missing_tables}")
    for table_name, columns in sorted(expected.items()):
        if table_name not in existing:
            continue
        actual_columns = {col["name"] for col in inspector.get_columns(table_name)}
        missing_columns = sorted(columns - actual_columns)
        if missing_columns:
            problems.append(f"table {table_name!r} missing columns: {missing_columns}")
    if problems:
        raise SchemaMigrationError(
            f"existing database schema does not match the frozen schema snapshot "
            f"(version {version}): {'; '.join(problems)}. No changes were made. "
            "Back up the database (including -wal/-shm files) and repair or "
            "upgrade it explicitly; refusing to mask a partial legacy schema "
            "with create_all()."
        )


def _create_baseline_schema(engine: Engine) -> None:
    with engine.begin() as conn:
        for statement in BASELINE_DDL:
            conn.exec_driver_sql(statement)
        conn.exec_driver_sql(f"PRAGMA user_version = {BASELINE_SCHEMA_VERSION}")


def _apply_pending_migrations(engine: Engine, from_version: int) -> None:
    by_version = {migration.version: migration for migration in MIGRATIONS}
    for target in range(from_version + 1, CURRENT_SCHEMA_VERSION + 1):
        migration = by_version.get(target)
        if migration is None:
            raise SchemaMigrationError(
                f"no migration registered for schema version {target} "
                f"(current supported version: {CURRENT_SCHEMA_VERSION})"
            )
        try:
            with engine.begin() as conn:
                migration.upgrade(conn)
                conn.exec_driver_sql(f"PRAGMA user_version = {target}")
        except SchemaMigrationError:
            raise
        except Exception as exc:  # pragma: no cover - exercised by future migrations
            raise SchemaMigrationError(
                f"migration to version {target} ({migration.name}) failed: "
                f"{type(exc).__name__}: {exc}"
            ) from exc


def migrate_database(engine: Engine) -> int:
    """Bring a SQLite database to ``CURRENT_SCHEMA_VERSION`` safely.

    Returns the resulting schema version.
    """
    _validate_snapshot_coverage()
    version = get_schema_version(engine)
    if version > CURRENT_SCHEMA_VERSION:
        raise SchemaMigrationError(
            f"database schema version {version} is newer than this BioA build "
            f"supports ({CURRENT_SCHEMA_VERSION}); refusing to modify it. "
            "Upgrade BioA or restore a compatible database backup."
        )

    if version == 0:
        if not _user_tables(engine):
            _create_baseline_schema(engine)
            version = BASELINE_SCHEMA_VERSION
        else:
            # Legacy database: validate against the frozen v1 baseline before
            # marking it as version 1 (never against future ORM metadata).
            validate_schema(engine, version=BASELINE_SCHEMA_VERSION)
            with engine.begin() as conn:
                conn.exec_driver_sql(f"PRAGMA user_version = {BASELINE_SCHEMA_VERSION}")
            version = BASELINE_SCHEMA_VERSION
    else:
        # Validate against the schema expected for the database's actual
        # version before running any pending migration.
        validate_schema(engine, version=version)

    if version < CURRENT_SCHEMA_VERSION:
        _apply_pending_migrations(engine, version)
        version = CURRENT_SCHEMA_VERSION

    # Verify the resulting schema matches the target version.
    validate_schema(engine, version=version)
    return version
