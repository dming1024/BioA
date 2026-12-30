# ADR-002 — Visualization separation and domain foundation

- **Status:** Accepted (WP0, 2026-12-29); extended with WP2-A visualization
  persistence (2026-12-30)
- **Context:** BioA 2.0 specification §3.3, §6; baseline audit
  `docs/engineering/BIOA_2_BASELINE.md` §4, §5.

## Decision

1. Visualization becomes a first-class domain layer under `bioa/visualization/`.
2. Existing `bioa/presentation/` renderers, `StyleSpec`, `RendererRegistry`,
   `FigureManager` and deterministic SVG rendering are reused. **No second
   rendering engine** is introduced.
3. WP0 introduces only the minimal versioned contract:
   - `VisualizationSpec` with `schema_version: bioa.visualization_spec/v1`,
     `visualization_id`, one `analysis_result_id`, `chart_type`, `data_ref`
     (`artifact_id` + optional `content_hash`), encoding, display-only filters,
     transforms, style, annotations, renderer config and timestamps.
   - Pydantic schema validation and a small validator module.
   - A legacy reader/adapter for the existing `bioa.visual_metadata/v1`
     `metadata.json` sidecar format.
4. Style fields reuse `bioa.presentation.style.StyleSpec` directly (no duplicate
   StyleSpec definition). Legacy metadata style keys `width`/`height` are mapped
   to `figure_width`/`figure_height`.
5. **Threshold semantics:** display thresholds and display-only filters belong to
   `VisualizationSpec`; they must not modify AnalysisResult parameters or
   scientific summaries. Changes to statistical method, contrast or
   scientific-selection parameters require a new analysis proposal/execution.
   Ambiguous requests must be clarified; an analysis change must never be
   silently classified as a visualization change.
6. WP0 does **not** implement Plotly, new SVG renderers, full intent parsing,
   visualization history persistence/service, or TUI redesign. Those belong to
   WP2 (WP2-A adds only persistence primitives; see below).

## WP2-A — Visualization persistence

WP2-A adds persistence and versioning on top of the WP0 `VisualizationSpec`
contract without changing the AnalysisResult store or `bioa/presentation/`.

1. **Tables** (schema version 2, ADR-003):
   - `visualizations` (`id`, `project_id`, `analysis_result_id`, `chart_type`,
     `current_version_id`, `current_version_number`, `created_at`,
     `updated_at`).
   - `visualization_versions` (`id`, `visualization_id`, `version_number`,
     `parent_version_id`, `operation`, `user_request`, `spec_json`,
     `renderer_metadata_json`, `output_artifact_refs_json`, `created_at`) with
     `UNIQUE(visualization_id, version_number)` (`uq_viz_version_number`).
   - IDs use `viz-<12 hex>` / `vviz-<12 hex>`.
2. **Insert-only immutable versions:** `bioa/visualization/versioning.py` exposes
   create/read helpers only (`create_visualization`, `create_version`,
   `get_visualization`, `get_version`, `get_current_version`, `list_versions`,
   `list_visualizations`, `restore_version`, `version_spec`); there is no
   update/delete API for version rows. The only mutable state is
   `visualizations.current_version_id`, `current_version_number` and
   `updated_at`. `restore_version` switches the current pointer to an existing
   version (by id or number) without touching history; creating a version
   afterwards branches from the restored current version with parent = restored
   version and number = `max(version_number)+1`.
3. **Chart identity:** one `visualization_id` maps to exactly one immutable
   `chart_type`; every version's `spec_json.chart_type`,
   `analysis_result_id` and `visualization_id` must match its visualization.
   Mismatches are rejected (`VisualizationChartTypeMismatchError` /
   `VisualizationValidationError`); changing chart type requires a new
   visualization (no cross-chart conversion is implemented in WP2-A).
4. **Concurrency control:** all writes acquire
   `visualization_write_lock(visualization_id, lock_root)` — a process-local
   per-visualization `threading.Lock` plus, when `lock_root` is given and
   `fcntl` is available, an exclusive `fcntl.flock` on
   `<lock_root>/.viz_<visualization_id>.lock` for cross-process serialization
   (thread-only fallback documented when `fcntl` is unavailable or `lock_root`
   is `None`). Repository writes own a short SQLite `BEGIN IMMEDIATE`
   transaction (any pending caller session transaction is rolled back first;
   bounded retry on locked/busy), re-read the visualization and current pointer,
   validate optional `expected_parent_version_id` /
   `expected_version_number`, allocate `max+1` and switch the current pointer in
   the same transaction. Unique-constraint races and expectation mismatches
   raise `VisualizationVersionConflictError` carrying expected/actual version
   number and parent id attributes. Rendering happens outside these
   transactions.
5. **Ownership / artifact-hash / data_ref validation:**
   `bioa/visualization/service.py` (`load_and_validate_result_artifact`,
   `normalize_sha256`) verifies the project exists, the AnalysisResult exists
   in the `ArtifactStore` and belongs to the project (when `project_id` is set),
   the referenced artifact belongs to that result, and the artifact file exists
   as a regular file. It computes SHA-256 in chunks and requires a recorded
   artifact checksum and/or `data_ref.content_hash`; both missing or a recorded
   checksum mismatch raises `VisualizationDataIntegrityError`, while a
   `data_ref.content_hash` mismatch raises `VisualizationStaleError`. Digests
   accept bare 64-hex or `sha256:<hex>` and normalize to lowercase
   `sha256:<hex>`; malformed digests are rejected. Ownership failures raise
   `VisualizationOwnershipError`. All checks fail before any visualization row
   is written.
6. **Initial v1 publisher gate:** `create_initial_visualization()` validates
   ownership/integrity and the spec (chart type, result, artifact, content
   hash; missing `content_hash` is filled on a copy, mismatch raises
   `VisualizationStaleError`), pre-generates the `version_id`, and invokes the
   injected `publisher(PublicationRequest)` **before any database write**. If
   the publisher raises, the exception propagates unchanged; if it returns an
   invalid type/fields, `VisualizationValidationError` is raised; in both cases
   no `visualizations` / `visualization_versions` rows remain and a later retry
   can create v1. Only after publishing succeeds is the visualization and
   immutable version 1 persisted with the same `version_id` and
   `operation="CREATE"`. When `analysis_result_id` is omitted, the owning
   result is inferred from `data_ref.artifact_id` (unknown or ambiguous raises
   `VisualizationOwnershipError`).
7. **Error hierarchy:** `bioa/visualization/errors.py` defines
   `VisualizationError` and subclasses `VisualizationNotFoundError`,
   `VisualizationValidationError`, `VisualizationOwnershipError`,
   `VisualizationDataIntegrityError`, `VisualizationStaleError`,
   `VisualizationChartTypeMismatchError`, and
   `VisualizationVersionConflictError`.
8. **Out of scope / later work:** WP2-A does not implement real renderers,
   staged filesystem publication (staging render → hash/validation → commit, or
   orphan cleanup), operation/intent taxonomy/spec patches (WP2-B), or
   agent/TUI/history/export routing (WP2-D). Staged filesystem publication and
   renderers belong to **WP2-C1** (Volcano MVP). WP2-B, WP2-C1/C2/C3 and WP2-D
   have not started. Existing `bioa/presentation/rerender.py` behavior is
   unchanged.

## Consequences

- WP2-A persistence adds `visualizations` / `visualization_versions` on top of
  the WP0 contract without changing the AnalysisResult store; WP2-B/C/D can
  build on the immutable repository and validation gate.
- Legacy `metadata.json` files remain readable and writable by current R/Python
  code; the new reader does not rewrite them.
- Existing rerender behavior remains presentation-only for style/highlight
  parameters and does not mutate AnalysisResult. Routing of ambiguous
  threshold/analysis requests and removal of cutoff parameters from
  presentation-only handling remain later WP2 work (WP2-B/WP2-D).
- Rendering/publication is not yet wired: callers must supply a publisher for
  initial v1 creation, and creating further versions currently requires an
  external caller to have rendered and supplied metadata/artifact refs.

## Implementation

- WP0: `bioa/visualization/models.py`, `validators.py`, `legacy.py`,
  `__init__.py`; tests `tests/test_wp0_compatibility.py`.
- WP2-A: `bioa/visualization/errors.py`, `versioning.py`, `service.py`,
  `models.py` (`new_version_id`), `__init__.py` exports;
  `bioa/db/models.py` (`Visualization`, `VisualizationVersion`);
  `bioa/db/migrations.py` (migration v2, ADR-003).
- Tests: `tests/test_wp2_persistence.py` (17 tests: immutable repository,
  rollback, identity/chart checks, expected conflicts, restore/branching, no
  version-mutation API), `tests/test_wp2_concurrency.py` (6 tests: thread
  serialization, expected-version/parent races, foreign parent, restore then
  branch, 4-subprocess cross-process lock), `tests/test_wp2_service.py`
  (10 tests: ownership/integrity/hash/stale checks, publisher gate/no rows on
  failure/retry, spec identity and hash fill).
