# ADR-002 — Visualization separation and domain foundation

- **Status:** Accepted (WP0, 2026-12-29); extended with WP2-A visualization
  persistence and WP2-B operation model/intent schema (2026-12-30)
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
   orphan cleanup), operation/intent taxonomy/spec patches (added in WP2-B,
   see below), or agent/TUI/history/export routing (WP2-D). Staged filesystem
   publication and renderers belong to **WP2-C1** (Volcano MVP). WP2-C1/C2/C3
   and WP2-D have not started. Existing `bioa/presentation/rerender.py`
   behavior is unchanged.

## WP2-B — Operation model, intent schema and spec patches

WP2-B adds the operation taxonomy, per-chart patch allowlist, validated intent
schema and deterministic parser on top of the WP0 `VisualizationSpec`. It does
not add renderers, persistence integration, agent/TUI routing or any R
invocation.

1. **Operation taxonomy** (`bioa/visualization/operations.py`):
   - `VisualizationOperation`: `STYLE_UPDATE`, `DISPLAY_FILTER`,
     `PLOT_TRANSFORM`, `ANNOTATION_UPDATE`, `CHART_TYPE_CHANGE`,
     `ANALYSIS_UPDATE`, `NEW_ANALYSIS`.
   - `EXECUTABLE_OPERATIONS = {STYLE_UPDATE, DISPLAY_FILTER, PLOT_TRANSFORM,
     ANNOTATION_UPDATE}` (in-place spec patches);
     `ANALYSIS_OPERATIONS = {ANALYSIS_UPDATE, NEW_ANALYSIS}` (never spec
     patches; routed to the existing analysis proposal/confirmation flow in
     WP2-D).
   - `CHART_TYPE_CHANGE` is a reserved intent, not executable in the MVP.
     `COMPATIBLE_CHART_CONVERSIONS = {}`: chart identity remains one
     `visualization_id` ↔ one immutable `chart_type` (WP2-A), so cross-chart
     requests must create a new visualization (routing wired in WP2-D).
   - `VisualizationControl`: `CREATE_VISUALIZATION`, `RESTORE_VERSION`,
     `LIST_VERSIONS`, `EXPORT` — control intents, not patch operations.
2. **Patch Allowlist**:
   - `style.*`: exactly the fields of `bioa.presentation.style.StyleSpec`
     except legacy `highlight_genes`. Themes/palettes/colors/fonts/ranges reuse
     `bioa.presentation.style` (`STYLE_THEMES`, `STYLE_PALETTES`, `StyleSpec`)
     — **no third style vocabulary** is introduced. Legacy
     `StyleSpec.highlight_genes` is not patchable; the canonical path is
     `annotations.highlight_genes`.
   - Volcano-specific paths: `filters.display_only.max_padj` (number ∈ [0, 1]),
     `filters.display_only.min_abs_logfc` (number ≥ 0),
     `annotations.reference_lines.padj_threshold` (number ∈ [0, 1]),
     `annotations.reference_lines.logfc_threshold` (number ≥ 0),
     `annotations.highlight_genes` (trimmed, non-empty, deduped list copy),
     `annotations.top_n_up` / `annotations.top_n_down` (int ≥ 0). Color values
     accept `#RGB`/`#RRGGBB` or an allowed named-color set defined locally in
     `operations.py::_ALLOWED_COLOR_NAMES` (mirrored by the intent parser's
     color map); title must be non-empty; numeric ranges are defined in the
     `operations.py` patch validator (`_PATH_VALIDATORS`).
   - Other chart types currently allow only `style.*`; PCA/enrichment paths are
     added with their adapters in WP2-C2/C3. `transforms.*` has no allowed paths
     in the MVP, so `PLOT_TRANSFORM` patches are rejected.
   - Forbidden paths: exact `analysis_result_id`, `data_ref`, `chart_type`,
     `parameters` and any `*.` subpath, plus unknown paths and operation
     mismatches (path prefix must match `STYLE_UPDATE` → `style.`,
     `DISPLAY_FILTER` → `filters.display_only.`, `ANNOTATION_UPDATE` →
     `annotations.`, `PLOT_TRANSFORM` → `transforms.`). Empty patches are
     rejected. All rejections raise `VisualizationPatchError` (subclass of
     `VisualizationValidationError`).
   - `apply_patch(spec, patch, operation=None)` infers the operation only when
     the patch prefixes are unambiguous, deep-copies, validates the patched
     candidate and returns a new valid `VisualizationSpec`; the input spec and
     patch are never mutated.
3. **Reference lines vs display filters vs scientific recalculation (owner
   review revision 3 semantics):**
   - `annotations.reference_lines.*` moves visual threshold guides / visual
     classification only; it never hides points and never changes
     `AnalysisResult`/scientific summary.
   - `filters.display_only.*` hides points from the current chart view only; it
     never modifies source CSV/JSON, `AnalysisResult` or scientific summary,
     and never implicitly moves reference lines.
   - The two are independent: patching one leaves the other unchanged (whether
     present or absent), and a display filter never supplies a missing
     reference line (or vice versa).
   - Scientific recalculation (statistical method, contrast, or significance
     used for scientific conclusions) is `ANALYSIS_UPDATE`/`NEW_ANALYSIS`,
     carries no spec patch and must go through the existing analysis
     proposal/confirmation flow in WP2-D; it is never silently mapped to a
     display filter or reference line.
   - Ambiguous bare threshold requests (e.g. "把显著性阈值改为 0.01" with no
     line/filter/recalculate cue) return `needs_clarification=True` with one
     question covering all three choices and an empty patch. Conflicting
     reference+filter cues and mixed style+annotation requests also return a
     clarification-only intent. Explicit cues classify deterministically;
     explicit recalculation cues win as `ANALYSIS_UPDATE`.
4. **Intent schema `bioa.visualization_intent/v1`** (`bioa/visualization/intent.py`):
   - `VisualizationIntent` (`extra="forbid"`): `schema_version`, `operation`,
     `control` (mutually exclusive), `target_visualization_id`,
     `target_chart_type`, `patch`, `control_args`, `confidence` (finite ∈
     [0, 1]), `needs_clarification`, `clarification_question`,
     `raw_user_request`, `normalized_request`.
   - Consistency rules: clarification requires a non-empty question and no
     patch; non-clarification intents require `operation` or `control`;
     analysis operations never carry a patch; executable operations require a
     non-empty patch unless clarification-only; `CHART_TYPE_CHANGE` requires a
     supported `target_chart_type` and no patch (`validate_intent` enforces
     `target_chart_type != chart_type` when `chart_type` is supplied); control
     intents reject patches; `CREATE_VISUALIZATION` requires
     `target_chart_type` and no args; `RESTORE_VERSION` accepts exactly one of
     `previous=True`, `version_number` (int ≥ 1), `version_id` (non-empty);
     `LIST_VERSIONS` accepts no args; `EXPORT` defaults to
     `{"format": "svg"}` among `svg`/`png`/`pdf`/`tiff`.
   - `validate_intent(intent, chart_type=...)` validates executable intents
     through `validate_patch` (requiring `chart_type` and returning a
     normalized copy); `apply_intent(spec, intent)` applies only validated
     executable intents and returns a new spec. Clarification, control,
     `CHART_TYPE_CHANGE`, `ANALYSIS_UPDATE`/`NEW_ANALYSIS` and invalid intents
     raise `VisualizationPatchError` without mutating the spec.
   - `parse_visualization_intent(...)` is deterministic, needs no LLM and never
     invokes `SkillExecutor`, R, the agent or UI layers. It parses shared style
     vocabulary (theme/palette/color phrases → `style.*_color`), reference
     lines, display filters, highlights/top-N annotations, control intents,
     analysis requests and chart-type changes; otherwise returns a
     clarification-only intent.
   - `bioa/visualization/models.py` adds `ReferenceLines` and
     `VisualizationAnnotations` (extra forbidden, range/type/trim/dedup
     validation) checked by `validate_visualization_spec`; existing WP0/WP2-A
     specs and `model_copy(update={"annotations": ...})` remain compatible.
5. **No R invocation for visualization intents:** intent parsing, validation
   and patch application operate only in memory on `VisualizationIntent` /
   `VisualizationSpec`; they do not write AnalysisResult, source artifacts, DB
   rows or versions. Persisting patched specs as versions and rendering belong
   to WP2-C/D.
6. **Out of scope / later work:** WP2-B does not implement renderers, data
   adapters, staged publication, version creation from intents or
   agent/TUI/routing of control intents. WP2-C1/C2/C3 and WP2-D have not
   started; `bioa/presentation/rerender.py`, `project_chat.py`,
   `AnalysisResult` schema, scientific code and DB/migrations are unchanged.

## Consequences

- WP2-A persistence adds `visualizations` / `visualization_versions` on top of
  the WP0 contract without changing the AnalysisResult store; WP2-B/C/D can
  build on the immutable repository and validation gate.
- Legacy `metadata.json` files remain readable and writable by current R/Python
  code; the new reader does not rewrite them.
- Existing rerender behavior remains presentation-only for style/highlight
  parameters and does not mutate AnalysisResult. WP2-B defines the
  reference-line/display-filter/analysis-recalculation intent boundary and
  patch allowlist; routing of ambiguous threshold/analysis requests and removal
  of cutoff parameters from presentation-only handling remain WP2-D work.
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
- Tests: `tests/test_wp2_persistence.py` (18 tests: immutable repository,
  rollback, identity/chart checks, expected conflicts, restore/branching, no
  version-mutation API), `tests/test_wp2_concurrency.py` (8 tests: thread
  serialization, expected-version/parent races, foreign parent, restore then
  branch, 4-subprocess cross-process lock), `tests/test_wp2_service.py`
  (15 tests: ownership/integrity/hash/stale checks, publisher gate/no rows on
  failure/retry, spec identity and hash fill).
- WP2-B: `bioa/visualization/models.py` (`ReferenceLines`,
  `VisualizationAnnotations`), `validators.py`, `errors.py`
  (`VisualizationPatchError`), `operations.py` (operation/control enums,
  `COMPATIBLE_CHART_CONVERSIONS = {}`, patch allowlist, `validate_patch`,
  `apply_patch`), `intent.py` (`bioa.visualization_intent/v1`,
  `VisualizationIntent`, `validate_intent`, `apply_intent`,
  `parse_visualization_intent`), `__init__.py` exports.
- Tests: `tests/test_wp2_operations.py` (87 tests: annotation/reference-line
  schema, taxonomy/allowlist/forbidden paths/out-of-range/operation mismatch,
  patch application independence, intent schema/rules, deterministic parser for
  style/color/reference lines/display filters/annotations/analysis/controls,
  parse → validate_intent → apply_intent integration for style, reference line,
  display filter and highlight, clarification/no-patch rejection,
  WP0/WP2-A spec + `model_copy(update={"annotations": ...})` compatibility,
  and final-review regressions for from→to thresholds, title payload masking,
  restore-verb selectors, grid/rotation negations, non-finite values, error
  wrapping, scientific notation and shared multi-key clarification).
