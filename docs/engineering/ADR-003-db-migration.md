# ADR-003 — Database migration strategy

- **Status:** Accepted (WP0, 2026-12-29); updated for WP2-A schema snapshots
  and migration v2 (2026-12-30)
- **Context:** BioA 2.0 specification §4.2; baseline audit
  `docs/engineering/BIOA_2_BASELINE.md` §3.

## Decision

1. Keep SQLite and SQLAlchemy. Use SQLite `PRAGMA user_version` as the explicit
   schema version and an ordered list of Python migration functions for
   additive changes.
2. Schema versions are described by explicit **frozen snapshots** in
   `SCHEMA_SNAPSHOTS: dict[int, dict[str, tuple[str, ...]]]` (version → frozen
   table/column schema). Snapshots are versioned dictionaries of immutable
   column tuples; a new version shallow-copies the previous mapping and adds
   or overrides entries (v2 is `{**BASELINE_SCHEMA, ...}`, so unchanged tables
   share tuple objects with v1). Older snapshot entries are never rewritten
   when ORM models grow.
   - **v1** (`BASELINE_SCHEMA`, 17 tables) is the original baseline:
     `projects`, `project_files`, `tasks`, `conversation_messages`,
     `scientific_contexts`, `context_revisions`, `data_inspections`, `skills`,
     `analysis_plans`, `approval_records`, `executions`, `execution_logs`,
     `artifacts`, `provenance_records`, `project_contexts`,
     `project_context_revisions`, `project_messages`.
   - **v2** (`V2_SCHEMA`) is v1 plus the WP2-A visualization tables:
     - `visualizations`: `id`, `project_id`, `analysis_result_id`,
       `chart_type`, `current_version_id`, `current_version_number`,
       `created_at`, `updated_at`.
     - `visualization_versions`: `id`, `visualization_id`, `version_number`,
       `parent_version_id`, `operation`, `user_request`, `spec_json`,
       `renderer_metadata_json`, `output_artifact_refs_json`, `created_at`;
       `UNIQUE(visualization_id, version_number)` named
       `uq_viz_version_number`.
3. **Historical/runtime validation never uses the latest ORM metadata.**
   `expected_schema_for_version(version)` resolves only `SCHEMA_SNAPSHOTS`;
   missing snapshots raise `SchemaMigrationError`. Migration code does not
   import `bioa.db.models` / `Base.metadata`, so adding future ORM tables or
   columns cannot make an existing v1/v2 database fail validation before its
   migrations run.
4. Snapshot coverage is validated at the start of every `migrate_database()`
   call (`_validate_snapshot_coverage()`): a snapshot entry must exist for
   every version `1..CURRENT_SCHEMA_VERSION`, and exactly one migration must be
   registered for each target version `2..CURRENT_SCHEMA_VERSION`. Missing
   snapshot entries and missing or duplicate migrations raise
   `SchemaMigrationError` (duplicate snapshot keys cannot occur in a Python
   dict literal and are not separately detected).
5. Initialization/migration behavior in `init_runtime()`:
   - **Fresh DB** (no user tables): create the frozen v1 `BASELINE_DDL`
     baseline and set `user_version = 1`, then apply every registered migration
     in order (`_apply_pending_migrations()`), updating `user_version` in the
     same transaction as each migration. It never calls
     `Base.metadata.create_all()` and never jumps directly to the latest
     version.
   - **Legacy DB** (`user_version = 0` with existing tables): validate against
     the frozen v1 snapshot only, then mark `user_version = 1` and migrate
     sequentially to v2. Never call `create_all()` on an existing schema to
     mask missing tables/columns.
   - **Versioned DB**: validate against the frozen snapshot for the database's
     **actual** version before running pending migrations; after migration,
     validate against the target version's snapshot. Extra tables/columns are
     tolerated (additive compatibility).
   - **Newer DB**: version greater than `CURRENT_SCHEMA_VERSION` fails with a
     clear message before any modification.
   - **Missing columns/tables**: raise `SchemaMigrationError` naming the missing
     items, with recovery guidance; no changes are made.
6. Migrations have explicit increasing versions and run in order inside
   `engine.begin()` transactions, updating `user_version` in the same
   transaction. They are additive only; never delete or repurpose existing
   tables. They must be idempotent on repeated invocation.
   - Migration v2 (`create visualization tables`) executes idempotent
     `CREATE TABLE IF NOT EXISTS` DDL matching the v2 snapshot, including the
     `visualizations.project_id` and `visualization_versions.visualization_id`
     foreign keys and `uq_viz_version_number`.
7. Do not add an `analysis_results` table (ADR-001). Visualization tables were
   added in WP2-A via migration v2, not as part of the v1 baseline.
8. Never use or modify the real `data/bioa.db` in tests. Tests construct
   temporary databases under `tmp_path` (legacy v0 built from the frozen v1
   DDL, or v1/v2 fixtures) and run migration on them. The real `data/bioa.db`
   remains untouched by WP2-A.
9. Backup/recovery instruction: before upgrading any user DB, copy
   `data/bioa.db` together with `-wal` / `-shm` files; restore the copy if a
   migration fails.

## Consequences

- Existing user databases open with zero row loss and no table/column changes
  beyond additive migrations; v1 databases upgrade to v2 with rows preserved.
- Missing/corrupt legacy schemas fail loudly instead of being silently patched
  by `create_all`.
- New tables/columns in later work packages have a versioned, testable path;
  each new version requires a frozen snapshot and an explicit migration.
- Tests using `Base.metadata.create_all()` for in-memory unit fixtures remain
  valid (they do not exercise runtime initialization). Migration tests must
  build fixture databases from frozen DDL, not the latest ORM metadata.

## Implementation

- `bioa/db/migrations.py`: `BASELINE_SCHEMA_VERSION = 1`,
  `CURRENT_SCHEMA_VERSION = 2`, `BASELINE_SCHEMA`, `V2_SCHEMA`,
  `SCHEMA_SNAPSHOTS`, `BASELINE_DDL`, `Migration`, `MIGRATIONS` (v2:
  `_add_visualization_tables`), `SchemaMigrationError`,
  `expected_schema_for_version()`, `_validate_snapshot_coverage()`,
  `get_schema_version()`, `validate_schema()`, `migrate_database()`.
- `bioa/db/models.py`: `Visualization` (`visualizations`) and
  `VisualizationVersion` (`visualization_versions`, with
  `UniqueConstraint("visualization_id", "version_number", name="uq_viz_version_number")`).
  ORM defaults use `viz-` / `vviz-` ids; these models are used by the
  repository, never by migration validation.
- `bioa/services.py:init_runtime()` calls `migrate_database(db_base.engine)`
  instead of `Base.metadata.create_all()`.
- Tests: `tests/test_db_migrations.py` (17 tests) covers legacy copy migration,
  fresh initialization, `init_runtime` fresh/legacy paths, row preservation,
  repeated invocation, missing-column failure without modification,
  newer-version rejection, frozen baseline matching fresh v1, snapshot coverage
  and missing-snapshot failure, future ORM table not affecting v1/v2
  validation, fresh v2 schema + unique constraint, v1→v2 upgrade preserving
  rows, future ORM table + v1/legacy v0 migration to v2, and ordered
  multi-version migration on a fresh database.
