# ADR-003 — Database migration strategy

- **Status:** Accepted (WP0, 2026-12-29)
- **Context:** BioA 2.0 specification §4.2; baseline audit
  `docs/engineering/BIOA_2_BASELINE.md` §3.

## Decision

1. Keep SQLite and SQLAlchemy. Use SQLite `PRAGMA user_version` as the explicit
   schema version and an ordered list of Python migration functions for
   additive changes.
2. Baseline schema version is **1**, representing the existing 17 tables:
   `projects`, `project_files`, `tasks`, `conversation_messages`,
   `scientific_contexts`, `context_revisions`, `data_inspections`, `skills`,
   `analysis_plans`, `approval_records`, `executions`, `execution_logs`,
   `artifacts`, `provenance_records`, `project_contexts`,
   `project_context_revisions`, `project_messages`.
3. Initialization behavior in `init_runtime()`:
   - **Fresh DB** (no user tables): create the baseline schema once, then set
     `user_version = 1` in a transaction.
   - **Legacy DB** (`user_version = 0` with existing tables): validate that all
     baseline tables and expected columns exist. Only after successful
     validation mark `user_version = 1`. Never call `create_all()` on an
     existing schema to mask missing tables/columns.
   - **Current/newer DB**: if version equals current, validate baseline tables
     still exist/contain expected columns (no-op if valid); if version is newer
     than supported, fail with a clear message rather than modifying data.
   - **Missing columns/tables in legacy DB**: raise `SchemaMigrationError` naming
     the missing items, with recovery guidance.
4. Future migrations have explicit increasing versions and run in order inside
   `engine.begin()` transactions, updating `user_version` in the same
   transaction. Migrations are additive only; never delete or repurpose
   existing tables. They must be idempotent on repeated invocation.
5. Do not add an `analysis_results` table (ADR-001). Do not add visualization
   tables in WP0; `visualizations` / `visualization_versions` belong to WP2.
6. Never use or modify the real `data/bioa.db` in tests. Tests construct a
   temporary legacy-schema database (a copy of the baseline schema with
   `user_version=0` and sample rows) and run migration on it.
7. Backup/recovery instruction: before upgrading any user DB, copy
   `data/bioa.db` together with `-wal` / `-shm` files; restore the copy if a
   migration fails.

## Consequences

- Existing user databases open with zero row loss and no table/column changes.
- Missing/corrupt legacy schemas fail loudly instead of being silently patched
  by `create_all`.
- New tables/columns in later work packages have a versioned, testable path.
- Tests using `Base.metadata.create_all()` for in-memory unit fixtures remain
  valid (they do not exercise runtime initialization).

## Implementation

- `bioa/db/migrations.py`: `CURRENT_SCHEMA_VERSION`, `Migration`,
  `SchemaMigrationError`, `get_schema_version()`, `migrate_database()`,
  `validate_schema()`, plus the explicit frozen v1 baseline
  (`BASELINE_SCHEMA` table/column description and `BASELINE_DDL` used to create
  fresh databases). `expected_schema_for_version()` validates legacy/v1
  databases against the frozen baseline and newer versions against current ORM
  metadata; `migrate_database()` validates according to the database's actual
  version, applies ordered pending migrations (updating `user_version` after
  each), and validates the resulting schema. Fresh initialization creates the
  v1 baseline DDL then applies registered migrations in order (no
  `Base.metadata.create_all()` jump to `CURRENT_SCHEMA_VERSION`).
- `bioa/services.py:init_runtime()` calls `migrate_database(db_base.engine)`
  instead of `Base.metadata.create_all()`.
- Tests: `tests/test_db_migrations.py` (legacy copy, fresh, repeated invocation,
  row preservation, missing-column failure, newer-version failure, frozen
  baseline schema, future ORM table + migration v2 on v1 and legacy v0
  databases, fresh database with multiple ordered migrations).
