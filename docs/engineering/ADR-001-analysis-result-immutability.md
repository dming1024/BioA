# ADR-001 — AnalysisResult immutability

- **Status:** Accepted (WP0, 2026-12-29)
- **Context:** BioA 2.0 specification §3.2, §4.3; baseline audit
  `docs/engineering/BIOA_2_BASELINE.md` §3.2.

## Decision

1. The existing file-backed `bioa.results.ArtifactStore` remains the single
   source of truth for persisted `AnalysisResult` objects. Do **not** add an
   `analysis_results` SQL table.
2. Persisted results are write-once. `ArtifactStore.save_result()` accepts only
   first-time persistence of a result ID. Any attempt to overwrite an existing
   result raises `ResultImmutabilityError` before modifying result, artifact or
   index files.
3. Historical result payloads (`schema_version: bioa.analysis_result/v1`) remain
   readable. Compatibility normalization accepts legacy aliases without
   rewriting files on disk.
4. Legacy result IDs (`res-...`, stored in `result_id`) are preserved. The
   public model exposes `analysis_result_id` as a read property/alias, while
   serialization keeps `result_id` for schema compatibility.
5. Visualization/rerender operations must never mutate stored AnalysisResult
   `parameters`, `summary`, `artifacts` or `provenance`. Presentation updates
   are recorded outside the result (new figure artifact files, DB `artifacts`
   rows, DB `provenance_records` with `record_type="presentation_update"`, and
   project-memory presentation state).

## Consequences

- New runs in `execution/service.py`, `results/workflow_result.py` and direct
  callers work unchanged because each creates a new random result ID.
- Attempting to re-save the same `result_id` fails loudly with an actionable
  error instead of silently replacing scientific evidence.
- `presentation/rerender.py` no longer writes back to the stored result. Its
  response payload still describes the updated figures and points at the same
  `result_id`/`run_id` with `analysis_rerun=False`.
- Existing tests that asserted the old in-place mutation are updated to assert
  immutability and to verify lineage via DB/project memory. User-visible
  visualization workflows and wording are preserved.
- Future administrative corrections must be explicit separate records, not
  overwrites.

## Compatibility

- Existing result JSON files are not migrated or modified.
- `AnalysisResult.load()` / `ArtifactStore.load_result()` normalize legacy
  payloads (missing `schema_version`, `analysis_result_id` alias, nested
  `skill.name/version`, legacy artifact `path`/`sha256`/`kind` keys) and reject
  unknown schema versions with a clear error.
- `bioa.results.ArtifactStore` API and file layout
  (`results/<id>.json`, `artifacts/<artifact_id>.json`, `index.json`) are
  unchanged.

## Implementation

- `bioa/results/models.py`: compatibility validators/properties.
  `AnalysisResult.save()` writes a unique temp file in the target directory and
  publishes exclusively with `os.link()` (falling back to `O_CREAT|O_EXCL` on
  filesystems without hard links), so concurrent first-time saves of the same
  result file have exactly one winner.
- `bioa/results/artifact_store.py`: `ResultImmutabilityError`, write-once
  `save_result()`. The complete check/publish/artifact/index critical section
  is serialized by a process-wide per-root thread lock plus an inter-process
  `fcntl.flock` on `<root>/.artifact_store.lock` (thread-lock-only on platforms
  without `fcntl`); index and artifact writes use unique temp files + atomic
  replace; exceptions roll back newly published result/artifact files
  (best-effort, not a crash-atomic multi-file transaction).
- Concurrency tests: `tests/test_wp0_compatibility.py` (threads with separate
  `ArtifactStore` instances, same/different `result_id`, direct model save race,
  multiprocess same/different IDs, index-write failure rollback, hardlink
  fallback).
- `bioa/presentation/rerender.py`: removed in-place result update; writes a
  `presentation_update` provenance record and project memory instead.
- Tests: `tests/test_wp0_compatibility.py`,
  `tests/test_phase5_step3_execution.py` (updated rerender lineage test).
