# ADR-002 — Visualization separation and domain foundation

- **Status:** Accepted (WP0, 2026-12-29); extended with WP2-A visualization
  persistence, WP2-B operation model/intent schema, WP2-C1 Volcano MVP and
  WP2-C2 PCA (2026-12-30), including the WP2-C2 final-review fix wave
  (deterministic PCA eigen computation and shared xlsx-capable table reader)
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
   publication and renderers were planned for **WP2-C1** (Volcano MVP,
   implemented below). At the WP2-A stage, WP2-C2/C3 and WP2-D had not
   started (WP2-C2 is now implemented below). Existing
   `bioa/presentation/rerender.py` behavior is unchanged.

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
   rows or versions. Persisting patched specs as versions and rendering are
   implemented in WP2-C1 below; agent/TUI routing remains WP2-D.
6. **Out of scope / later work:** WP2-B does not implement renderers, data
   adapters, staged publication, version creation from intents or
   agent/TUI/routing of control intents. At the WP2-B stage, WP2-C2/C3 and
   WP2-D had not started (WP2-C1 and WP2-C2 are tracked below);
   `bioa/presentation/rerender.py`,
   `project_chat.py`, `AnalysisResult` schema, scientific code and
   DB/migrations are unchanged.

## WP2-C1 — Volcano MVP (adapter/registry, renderer, staged publication, export)

WP2-C1 implements the first end-to-end chart type (Volcano) without changing
the AnalysisResult store, scientific code, DB schema/migrations or invoking R.

1. **Volcano adapter and chart registry** (`bioa/visualization/data.py`,
   `registry.py`):
   - `ADAPTER_VERSION = "bioa.viz_adapter/v1"`; `ChartAdapter` ABC,
     `VisualizationData` frozen dataclass (with `to_table()` returning row
     copies) and `ResultArtifactSource` protocol.
   - `VolcanoAdapter` validates required columns gene (`gene`/`gene_id`/
     `symbol`), logFC (`logfc`/`log2foldchange`/`lfc`) and padj (`padj`/`fdr`/
     `qvalue`) case/separator-insensitively. Malformed/non-finite rows are
     skipped and counted (`n_invalid_skipped`); missing required columns yield
     `validate` issues and `load` raises `VisualizationDataIntegrityError`, as
     does a table with no valid rows.
   - Display-only filters (`max_padj`, `min_abs_logfc`) filter only in-memory
     visible rows; the source CSV/JSON and AnalysisResult are never rewritten.
     Reference lines default from `AnalysisResult.summary` then `parameters`
     (`padj_cutoff`/`lfc_cutoff`, fallback `0.05`/`1.0`,
     `source="result_default"`) and are overridden by
     `annotations.reference_lines` (`source="spec"`); they never hide points.
     Count invariant: `n_total == n_visible + n_filtered_out` over valid rows.
   - `ChartRegistration(chart_type, adapter, renderer_name, adapter_version)`
     with `register_chart` / `get_chart_registration` /
     `supported_visualization_charts`; only `volcano` is registered (unknown
     chart types raise `VisualizationValidationError`).
2. **Volcano renderer semantics** (`bioa/presentation/renderers/volcano.py`):
   - Reuses the existing presentation SVG renderer/`FigureArtifact`; accepts
     the `(header, rows)` table from `VisualizationData.to_table()`.
   - `reference_lines` resolve threshold guides and visual classification
     (`padj <= padj_threshold` and `abs(logFC) >= logfc_threshold`); missing or
     invalid reference-line fields fall back to legacy `padj_cutoff`/
     `lfc_cutoff` parameters then defaults `0.05`/`1.0`. Reference lines never
     hide points.
   - Display filters arrive as already-filtered visible rows: they hide points
     from the current chart view only, never move reference lines and never
     edit source data or scientific summaries.
   - Labels: `labeled_genes` is the sorted unique union of highlight genes
     (style/params) and top-N Up/Down genes ranked by `-log10(padj)` desc then
     gene asc; `top_n_up`/`top_n_down` normalize to non-negative integers.
     Highlight/label rings and text are drawn for genes present in the points.
   - Renderer metadata and `extra_metadata` are embedded in the SVG as a
     `<!-- bioa-metadata: {...} -->` comment and returned on
     `FigureArtifact.metadata`; core provenance/count keys cannot be
     overridden by extra metadata. Empty/non-numeric tables raise
     `ValueError("volcano: no numeric DE rows")`.
3. **Staged artifact publication, reconciliation and regeneration**
   (`bioa/visualization/publication.py`):
   - Canonical layout:
     `<output_root>/visualizations/<visualization_id>/v<n>/<renderer>.svg`
     (`canonical_artifact_path`). Staging lives under
     `<output_root>/visualizations/.staging/render-*/render.svg`.
   - `render_to_staging` renders outside DB write transactions into a unique
     staging directory, validates a non-empty parseable `<svg>` and required
     metadata (visualization/version/analysis result IDs,
     `spec_schema_version`, `data_ref` artifact id + canonical hash,
     `adapter_version`, `renderer`, `analysis_rerun=False`, counts,
     `labeled_genes`), writes staged bytes atomically (`mkstemp` + fsync +
     `os.replace`) and records their SHA-256.
   - `publish_staged_version` verifies staged bytes against their SHA-256 and
     re-validates the staged spec/canonical layout inside the repository's
     per-visualization lock and a short SQLite `BEGIN IMMEDIATE` transaction.
     It publishes the final file **exclusively** (hardlink, with
     `O_CREAT|O_EXCL` fallback, never overwriting) and inserts the immutable
     version row and current pointer; rollback or commit failure unlinks the
     newly published file; staging is always removed in `finally`. **No
     cross-filesystem or SQLite/filesystem atomicity claim is made**:
     staging/final files and the SQLite row are separate resources; crashes
     are handled by reconciliation and deterministic regeneration.
   - `reconcile_visualization_artifacts` removes stale staging entries and
     unreferenced orphan files under `visualizations/`, keeps all referenced
     files and reports missing referenced files; version rows are only read.
   - `regenerate_version_artifact` re-derives a missing/corrupt canonical SVG
     from the validated source artifact and stored spec (replaying recorded
     non-core extra metadata), requires the deterministic re-render SHA-256 to
     equal the recorded SHA-256 and atomically restores the recorded canonical
     path without modifying version rows; a hash mismatch raises
     `VisualizationArtifactIntegrityError` without overwriting.
4. **Volcano service flows** (`bioa/visualization/service.py`):
   - `create_visualization_from_result` validates ownership/integrity, loads
     adapter data, stages with a pre-generated version id and publishes v1.
   - `apply_visualization_intent` validates/applies an executable intent to the
     current spec, re-validates source data (tampered bytes raise
     `VisualizationStaleError`), stages and publishes the next sequential
     version with optimistic parent/number expectations; reference-line and
     display-filter changes remain independent. Clarification/control/analysis/
     chart-change intents are rejected with `VisualizationPatchError`; no
     R/SkillExecutor is invoked.
   - `restore_visualization_version` resolves a version by number/id within the
     visualization, verifies (or regenerates) its canonical artifact and
     switches only the visualization's current pointer; a subsequent version
     branches from the restored version at `max(version_number)+1`.
5. **Export copies vs canonical artifacts**
   (`bioa/visualization/exporters.py`):
   - `EXPORT_FORMATS = ("svg", "png", "pdf", "tiff")`;
     `ExportResult(visualization_id, version_id, version_number,
     analysis_result_id, formats, metadata)` maps each requested format to an
     absolute exported path and carries required metadata
     (`analysis_result_id`, `visualization_id`, `version_id`, `version_number`,
     `spec_schema_version`, `adapter_version`, `renderer`,
     `analysis_rerun=False`) plus the version's recorded metadata.
   - `export_visualization(db, *, visualization_id, out_dir, store_root,
     output_root, version_id_or_number=None, formats=("svg",),
     allowed_roots=None, lock_root=None)` resolves `None` to the current
     version, an `int` to a version number in that visualization and a `str`
     to a version id belonging to it; invalid/foreign/missing selectors raise
     `VisualizationValidationError`. Formats are lowercased with leading dots
     stripped, deduplicated and must be a non-empty subset of
     `EXPORT_FORMATS` (else `VisualizationValidationError`).
   - The recorded canonical SVG reference (path + sha256) is verified; if
     missing or corrupt, `regenerate_version_artifact` restores it and it is
     re-verified. Embedded `bioa-metadata` IDs (when present) are verified
     against the version and spec. Canonical SVG bytes are copied unchanged to
     `<out_dir>/<visualization_id>_v<version_number>.svg` via a unique hidden
     staging directory inside `out_dir` plus atomic `os.replace`; non-SVG
     formats are converted from that SVG using the existing
     `FigureArtifact(renderer=..., svg=..., metadata=...).export(...)`.
   - Export **never mutates `visualization_versions` / `visualizations` rows,
     creates new versions or modifies the canonical artifact** other than
     deterministically regenerating a missing/corrupt canonical artifact
     before copying. Export copies are independent files under `out_dir`.
     Conversion failure or a missing external converter raises
     `VisualizationPublicationError` with a clear message and removes any
     partial export files newly produced by that call.
   - Out of scope: agent/TUI/export routing, other chart adapters, phase5/R
     flows. At the WP2-C1 stage, **WP2-C2 (PCA), WP2-C3 (enrichment) and
     WP2-D had not started** (WP2-C2 is now implemented below).

## WP2-C2 — PCA (adapter/registry, confirmed group provenance, renderer, service flow)

WP2-C2 adds the PCA chart type on top of the WP2-C1 adapter/registry,
publication and service pipelines without changing PCA scientific math,
source artifacts, `AnalysisResult`, DB schema/migrations or invoking R.

1. **PCA source resolution and confirmed group gate** (`service.py`,
   `data.py`):
   - `load_and_validate_visualization_source` dispatches `chart_type == "pca"`
     to `load_and_validate_pca_source`; existing Volcano flows keep the legacy
     artifact validation.
   - Matrix source is either a result artifact (existing ownership/checksum
     checks) or `input:<key>`, resolved strictly from the owning AnalysisResult
     `provenance.input_paths[key]`: the path must be a regular file inside the
     allowed project roots, a recorded `provenance.input_hashes[key]` is
     required and must match the actual SHA-256 (mismatch raises
     `VisualizationStaleError`), and optional `data_ref.content_hash` must
     match. `matrix_origin` is recorded as `"artifact"` or `"input:<key>"`.
   - Confirmed group provenance is resolved fail-closed from result provenance
     input paths `group`/`metadata`/`sample_metadata`: allowed-root
     containment, recorded input-hash verification when present, and a
     `dataset_spec:<skill_name>` `bioa.dataset_spec/v1` DatasetSpec loaded from
     ProjectContext with path containment. Only `experimental_design` or
     `sample_metadata` fields whose status is `user_provided` or
     `user_confirmed` are accepted; an optional `source_file` must stay inside
     allowed roots and identify the group metadata file by path or SHA-256.
     Group status is one of `confirmed`, `unconfirmed`, `absent`, `invalid`;
     only `confirmed` (sample/group assignments covering every matrix sample)
     may drive colors or filters. `unconfirmed`/`absent`/`invalid` never color
     samples or apply filters, and `filters.display_only.groups` requires
     confirmed status or validation fails.
   - Group/matrix tables are read by a single shared local stdlib reader in
     `data.py` (CSV/TSV/TXT/gzip and XLSX/XLSM via `zipfile` + `ElementTree`;
     UTF-16/UTF-8/GB18030/Latin-1; sample aliases
     `sample`/`sample_id`/`样本`, group aliases
     `group`/`group_name`/`condition`/`分组`, optional `sample_column` /
     `group_column`). Both the adapters and service-side group-provenance
     resolution (group table and matrix header coverage check) reuse this same
     reader, so XLSX/XLSM matrices or group tables resolve confirmed groups
     identically; it preserves Volcano xlsx support and introduces no
     `bioa.data`, agent, UI or R dependency.
2. **PcaAdapter and registry** (`data.py`, `registry.py`):
   - `PcaAdapter` requires at least 2 sample columns and 2 numeric feature
     rows; malformed/non-finite rows are skipped and counted
     (`n_invalid_rows_skipped`). Confirmed group assignments must cover all
     matrix samples. `filters.display_only.groups` is a non-empty, deduped list
     of known group labels; unknown labels or filters excluding all samples
     are rejected. Filtering hides sample columns from the in-memory view only
     and never rewrites source files.
   - Metadata records `adapter_version`, `source_sha256`, `source_path`,
     `matrix_origin`, `display_filters`, counts (`n_total`/`n_visible`/
     `n_filtered_out` over samples, `n_features`), `n_invalid_rows_skipped`,
     visible `sample_columns`, and `group` (`status`, `source_path`,
     `source_sha256`, `sample_column`, `group_column`, `dataset_id`,
     `field_status`, `assignments` — empty unless confirmed — and `reason`).
   - The registry registers `pca` (renderer name `pca`,
     `ADAPTER_VERSION = "bioa.viz_adapter/v1"`).
3. **PCARenderer** (`bioa/presentation/renderers/pca.py`):
   - Backward compatible: when `group_assignments` covers every sample,
     points are colored by sorted group name cycling the style palette and a
     legend is drawn; otherwise legacy per-sample palette coloring is kept and
     no legend is drawn. `highlight_samples` draws outer rings and always
     labels highlighted samples; `show_labels` defaults to `True`;
     `extra_metadata` is merged without overwriting existing renderer metadata
     keys. Metadata records `group_assignments`, `group_colors`,
     `highlight_samples` and `show_labels`.
   - PCA preprocessing remains log2(x+1), per-feature mean centering and
     sample covariance; the covariance eigenpairs are computed with a
     deterministic symmetric Jacobi eigensolver (descending eigenvalues,
     deterministic tie-break and canonical eigenvector sign), so variable input
     yields non-zero PC1/PC2 variance explained and non-coincident coordinates
     while repeated renders stay byte-identical. Truly constant input remains
     zero-variance/zero-centered.
   - **Final-review fix (2026-12-30, commit `9958e3a`):** the earlier
     uniform-start power iteration (whose start vector was orthogonal to every
     centered covariance row, forcing all coordinates/variance to zero) was
     replaced by the deterministic Jacobi solver above; the earlier
     "preserve zero-variance" ruling is superseded. AnalysisResult schema and
     scientific analysis/R pipelines are unchanged.
4. **PCA patch allowlist and intent patterns** (`models.py`, `validators.py`,
   `operations.py`, `intent.py`):
   - Patch paths: `filters.display_only.groups` (non-empty deduped list,
     `DISPLAY_FILTER`), `annotations.highlight_samples` (deduped list, may be
     empty to clear, `ANNOTATION_UPDATE`) and `annotations.show_labels`
     (boolean). Schema validation adds `highlight_samples`/`show_labels` to
     `VisualizationAnnotations` and validates `filters.display_only.groups`.
   - Deterministic `_parse_pca_intent` for chart_type `pca`: group-filter
     phrases (只显示/仅显示/只看/只保留/仅保留/筛选/过滤/show only/only
     show/filter to ... groups), sample highlight/clear phrases
     (标记/标注/高亮/标出/highlight/label/mark ... samples; clear/unhighlight)
     and label show/hide phrases (显示/隐藏/关闭 ... labels, including
     sample-name phrasing 样本名). Mixed group+annotation requests return
     clarification; unmatched requests fall through to shared style/annotation
     parsing/clarification. No LLM, R, agent or UI invocation.
5. **Chart-aware publication and PCA service flow** (`publication.py`,
   `service.py`):
   - Required metadata is chart-aware: common keys (visualization/version/
     result IDs, spec schema, data_ref artifact/canonical hash,
     `adapter_version`, `renderer`, `analysis_rerun=False`, `display_filters`,
     `n_total`/`n_visible`/`n_filtered_out`) plus Volcano keys
     (`reference_lines`, `n_up`/`n_down`/`n_not_significant`, `labeled_genes`,
     `top_n_up`/`top_n_down`) or PCA keys (`n_features` ≥ 0 and `group` object
     with status in confirmed/unconfirmed/absent/invalid and assignments
     object). Staging params are chart-aware: PCA receives `group_assignments`
     only when status is `confirmed` (else `{}`), `highlight_samples`,
     `show_labels` (default `True`), display filters and extra metadata;
     Volcano retains reference lines/highlight genes/top-N; other charts pass
     display filters and extra metadata only.
   - Replay extra-metadata excludes chart-specific required keys;
     `regenerate_version_artifact`, `create_initial_visualization`,
     `create_visualization_from_result`, `apply_visualization_intent` and
     source revalidation use the chart-aware loader, so PCA create/
     apply-intent/restore/regenerate/export flows enforce the same group gate
     and source integrity/stale checks without modifying stored versions or
     source artifacts.
   - **C2 completion scope:** PCA adapter/registry, confirmed group provenance
     gate, renderer extensions, patch/intent support, chart-aware publication
     and PCA service/export flows are complete. **WP2-C3 (enrichment dot plot)
     and WP2-D have not started.** Existing Volcano behavior remains
     compatible.
6. **Final-review fix wave (2026-12-30, commit `9958e3a`):**
   - **Critical — deterministic PCA eigen computation:** `PCARenderer` no
     longer uses the uniform-start power iteration (the uniform vector is
     orthogonal to every mean-centered covariance row, so `Cov @ 1 = 0` gave
     `lam1 = lam2 = 0`, all-zero coordinates and 0.0% variance on every PCA
     map). `_symmetric_eigen` now runs a deterministic symmetric Jacobi
     eigendecomposition with descending eigenvalue order, deterministic
     tie-breaking and canonical eigenvector signs; variable input yields
     non-zero PC1/PC2 variance and coordinates, repeated renders are
     byte-identical, and constant input remains the explicit zero-variance
     path. Renderer parameters/metadata/backcompat contracts are unchanged.
   - **Important — shared xlsx-capable table reader:** `service.py` removed its
     duplicate CSV-only `_read_local_table` and imports the shared reader from
     `data.py`, so service group-provenance resolution (group table read and
     matrix header coverage check) handles XLSX/XLSM matrices and group tables
     the same way as the adapters and `bioa/agent/dataset_flow.py`. XLSX/XLSM
     matrices with confirmed CSV groups and CSV matrices with confirmed XLSX
     group tables now resolve to `group.status == "confirmed"` with colors and
     filters enabled. No `bioa.agent`/`bioa.ui`/`bioa.data` import boundary
     changes.
   - Tests updated/added in `tests/test_wp2_pca.py` (28 → 31):
     non-zero variance/coordinates and deterministic repeated rendering
     (`test_pca_renderer_preserves_variance_coordinates_and_backcompat`),
     two-sample 100% PC1 plus constant-matrix zero-variance edge case
     (`test_pca_renderer_eigen_computation_variance_and_zero_variance_edge`),
     and service-level confirmed-group resolution for xlsx matrix + CSV group
     and CSV matrix + xlsx group. Existing renderer/adapter/publication
     contracts and Volcano xlsx support remain green.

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
- WP2-C1 wires Volcano rendering and publication: callers use
  `create_visualization_from_result`, `apply_visualization_intent`,
  `restore_visualization_version` and `export_visualization`. The lower-level
  WP2-A `create_initial_visualization` publisher-gate API remains available.
- Export produces independent copies in a caller-chosen directory; it never
  mutates version rows or starts a new version, and it is not routed through
  the agent/TUI (WP2-D).
- WP2-C2 extends the same pipelines to PCA: group coloring/filters are
  available only for DatasetSpec-confirmed group metadata and fail closed for
  `unconfirmed`/`absent`/`invalid` states; publication and regeneration are
  chart-aware while Volcano behavior remains compatible. The PCA renderer uses
  deterministic eigen computation (fixing the prior zero-variance quirk)
  without changing AnalysisResult schema or scientific pipelines. WP2-C3
  (enrichment) and WP2-D (agent/TUI/history/export routing) remain future
  work.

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
- WP2-C1: `bioa/visualization/data.py`, `registry.py`, `publication.py`,
  `exporters.py`, `service.py` (`create_visualization_from_result`,
  `apply_visualization_intent`, `restore_visualization_version`),
  `bioa/presentation/renderers/volcano.py`, `__init__.py` exports.
- Tests: `tests/test_wp2_volcano_mvp.py` (16 tests: volcano adapter
  validation/metadata/filters/invalid rows/source immutability, registry,
  renderer reference lines/legacy thresholds/top-N labels/extra metadata/empty
  table, service create/intent/restore flow, missing/corrupt artifact
  regeneration and no-R flow), `tests/test_wp2_render_persistence.py` (10
  tests: pre-commit hooks, staging validation/cleanup, exclusive publish,
  conflicts, reconcile/stale staging/orphans, regeneration replay/hash,
  malformed staged rejection, source_result_id/content_hash hardening),
  `tests/test_wp2_export.py` (5 tests: current SVG copy bytes/metadata/IDs,
  version number/id selection and invalid/foreign rejection, missing/corrupt
  canonical regeneration without version mutation, unsupported format and
  converter failure cleanup, multi-format conversion with absolute paths).
- WP2-C2: `bioa/visualization/models.py`, `validators.py`, `operations.py`,
  `intent.py` (PCA annotations, groups filter validation, patch allowlist,
  deterministic PCA parser and sample-name label fix); `data.py`
  (`PcaAdapter`, local table reader with xlsx support), `registry.py` (pca
  registration), `publication.py` (chart-aware required metadata, params,
  replay and regeneration source loading), `service.py`
  (`load_and_validate_pca_source`, `load_and_validate_visualization_source`,
  DatasetSpec root containment and chart-aware create/apply/restore/
  regenerate source validation); `bioa/presentation/renderers/pca.py` (group
  colors/legend, highlight samples, show_labels, extra metadata).
- WP2-C2 final-review fix wave (`9958e3a`):
  `bioa/presentation/renderers/pca.py` (deterministic Jacobi eigen computation
  replacing `_power_iteration`), `bioa/visualization/service.py` (shared
  `data._read_local_table`; duplicate CSV-only reader removed),
  `tests/test_wp2_pca.py` (28 → 31 tests), and this ADR/memo documentation.
- Tests: `tests/test_wp2_pca.py` (31 tests: registry, adapter structure/
  counts/groups filter, matrix artifact and `input:<key>` source resolution,
  confirmed group gate across confirmed/unconfirmed/absent/invalid and
  DatasetSpec root containment, xlsx table reader preservation plus
  service-level xlsx matrix/group resolution, non-zero PCA
  variance/coordinates/deterministic rendering, renderer backward
  compatibility/group coloring/highlights/labels/extra metadata, service
  create/apply/restore/regenerate/export flows, immutability, stale source
  rejection and no-R flow), `tests/test_wp2_operations.py` (90 tests,
  including PCA annotation/filter schema, patch allowlist/validation and
  intent parser coverage); `tests/test_wp2_volcano_mvp.py` updated for the
  second registered chart type.

## WP2-C3 Enrichment Dotplot and WP2-D Conversational Integration (2026-12-31 Beta sprint)

- **WP2-C3 (commit `0cebca0`)** — `bioa/visualization/data.py`
  (`EnrichmentDotplotAdapter`, chart type `enrichment_dotplot`,
  `enrichment_result.csv`, required `pathway/n_genes/fold_enrichment/padj`,
  invalid-row skipping, deterministic display filters `max_padj` /
  `min_gene_count` / `top_n`, in-memory counts/metadata);
  `bioa/presentation/renderers/enrichment_dotplot.py` deterministic SVG
  dotplot (fold enrichment x, dot size gene count, color `-log10(padj)`,
  size legend, highlight terms, protected core + extra metadata IDs,
  registered as `enrichment_dotplot`; legacy `enrichment_plot` untouched);
  `models.py` (`annotations.highlight_terms`), `operations.py`
  (enrichment allowlist + strict validation), `validators.py`,
  `registry.py` (third registered chart type), `publication.py`
  (chart-aware enrichment params/empty chart-specific required keys),
  `__init__.py` exports; `tests/test_wp2_enrichment_dotplot.py` (11 tests:
  adapter/filter/immutability, renderer/metadata/highlight, allowlist/spec
  validation, service create/apply/restore/regenerate/export, no R).
- **WP2-D core (commits `2a7bd84`, `5adc37a`)** —
  `bioa/agent/visualization_flow.py` + minimal `project_chat.py` hook:
  target resolution/ownership, deterministic create Volcano from saved DE
  result, immutable style/filter/reference-line/highlight/top-N updates,
  restore previous/list versions/export, persisted ambiguity clarification
  (threshold), `latest_visualization` memory, result IDs/version/artifact
  paths and `analysis_rerun=False`; analysis recalculation falls through to
  existing proposals; no R/SkillExecutor in viz turns; parser phrase fixes for
  required EN/ZH requests; `tests/test_wp2_agent_flow.py` + operations tests.
- **WP4/Beta integration (commits `a0146c7`, `088df7b`, `5d9c3b4`)** —
  auto-create Volcano v1 after validated DE + existing `volcano.png` terminal
  image preview; legacy DE style/highlight compatibility projection
  (`skill`/`execution.params`/`summary`/`run_id`/`rerendered`, display-only
  context dual-write without touching scientific counts/source/AnalysisResult,
  single immutable version for combined style+highlight, `visualize_de`
  remains legacy); DataUnderstanding summary/proposal/group confirmation
  audit, missing-group mapping/attachment validation + design metadata
  preservation; `tests/test_beta_e2e.py`.
- **Follow-ups (2026-12-31):** D1 (`7643bd1`, fix `b13dbfd`) adds WP2-D PCA
  and enrichment dotplot create routing (matrix artifact/`input:<key>` and
  `enrichment_result`; cross-chart creates new visualization) and
  enrichment deterministic intent (`top_n`/`min_gene_count`/`highlight_terms`
  including combined `top_n`+`padj`), with image-view guard regressions fixed.
  D2 (`bb31123`) adds TUI/classic `/viz history|list|restore|export` commands
  via `bioa.services.translate_visualization_slash_command` delegating to the
  normal turn pipeline. D3 (`9acddec`) completes legacy DB compatibility
  dual-write for migrated DE style/highlight turns (Artifact row,
  `presentation_update` ProvenanceRecord, `latest_artifact:volcano`,
  `metadata.json`/`metadata_differential_expression.json` sidecars) while
  preserving WP2 version authority, AnalysisResult/source immutability and
  scientific summary/latest_run.
- **Remaining limits:** cross-chart in-place conversion remains deferred
  (`COMPATIBLE_CHART_CONVERSIONS={}`); enrichment highlight conjunction
  splitting/mixed-request clarification wording are conservative; `/viz`
  minor selector/scroll polish is deferred; non-SVG export depends on optional
  external converters; unmigrated legacy charts keep legacy presentation.
  See `ADR-006-data-understanding-and-beta-integration.md` and
  `BIOA_2_BETA_COMPLETION_REPORT.md`.
