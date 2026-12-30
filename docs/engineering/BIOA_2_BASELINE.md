# BioA 2.0 — Baseline Audit (Session A)

**Document type:** Read-only baseline audit / gap analysis
**Repository:** `/home/fqq/BioA`
**Branch:** `feature/bioa-2.0`
**Commit:** `b035d1c854ffa7894dccc619b657e2f942f87992` (`b035d1c feat: system engineering hardening, gene-list ORA, and capability contracts`)
**Audit date:** 2026-12-29
**Spec:** `docs/engineering/BioA_2.0_Engineering_Implementation_Specification_v1.0.md` (v1.0)

> This audit did not modify production code, tests, skills, or the existing database.
> Deliverable added: this document only.

---

## 1. Environment and command baseline

| Item | Observed value |
|---|---|
| OS / arch | Linux `5.10.134-19.2.al8.x86_64` x86_64 |
| Project Python | Python **3.13.13** (`.venv`, conda-forge build) |
| System Python | `/usr/bin/python` = **3.6.8** — do **not** use for BioA (requires >=3.11) |
| Correct test invocation | `.venv/bin/python -m pytest ...` |
| R | `/usr/bin/Rscript` — R 4.5.3 (2026-03-11) |
| Required R packages | present: edgeR, limma, ggplot2, jsonlite, data.table, gridExtra, pheatmap, org.Hs.eg.db, AnnotationDbi, GO.db, fgsea, igraph, pROC, survival, WGCNA |
| Optional R packages | present: DESeq2, ggrepel |
| Python libs | SQLAlchemy 2.1.10, Pydantic 2.14.4, Textual 8.2.8, Rich 15.0.0, Pillow 13.0.0, pytest 9.2.0, pytest-asyncio 1.5.0 |
| Package metadata | `pyproject.toml`: requires-python >=3.11; BioA version **0.2.1** (`bioa/__init__.py`) |
| Working tree | clean except untracked spec file (before this report) |
| `.venv` deps | installed; no `uv.lock` |
| Mamba/conda | not detected (`BioA --doctor`: analysis-env `warn`, backend=auto, legacy Rscript in use) |
| LLM | `.env` has an OpenAI-compatible DeepSeek config; tests hermetic via `tests/conftest.py` (LLM disabled) |

### 1.1 Commands run

```bash
git status --short
git branch --show-current
git log -5 --oneline
.venv/bin/python --version
Rscript --version
.venv/bin/python -m bioa.cli --doctor
.venv/bin/python -m bioa.cli --audit-skills --json
.venv/bin/python -m bioa.cli --benchmark --json --benchmark-out /tmp/bioa_benchmark_baseline.json
.venv/bin/python -m bioa.cli --benchmark standard_counts --benchmark-run-skills --json \
  --benchmark-out /tmp/bioa_benchmark_skill_baseline.json
.venv/bin/python -m pytest -q --tb=short
```

### 1.2 Command results

| Check | Result |
|---|---|
| `BioA --doctor` | **PASS** with 1 warning: analysis environment manager `mamba/conda not detected`, falls back to legacy Rscript (`/usr/bin/Rscript`). Python, 27 skills, capability audit, data dir, DB, R runtime, required/optional packages, LLM config all ok. |
| `BioA --audit-skills --json` | `ok: true`, `n_skills: 27`, `n_errors: 0`, `n_warnings: 0` |
| `BioA --benchmark` (8 built-in DE cases) | **8/8 passed**; all metrics 1.0 (`input_recognition`, `adapter_success_rate`, `design_interpretation_accuracy`, `skill_routing`, `parameter_extraction`, `output_validation_rate`, `reproducibility`, `scientific_consistency`, `overall_pass_rate`) |
| `BioA --benchmark standard_counts --benchmark-run-skills` | **1/1 passed**, including real R DE execution recovery of planted up/down genes |
| `pytest -q --tb=short` (all 86 files / 729 collected cases) | **729 passed, 0 failed, 0 skipped** — see §1.3 |
| TUI pilot (historical) | `docs/engineering/TUI_AUDIT_v0.2.1.md` / `TUI_TEST_MATRIX_v0.2.1.md` (2026-12-28): 128 TUI-related tests passed across 14 files; 35-case core TUI baseline passed in 116.04s; real-PTY scroll p95 improved 98.0ms → 12.2ms. Not re-run separately in this audit; included in full pytest run. |

### 1.3 Full pytest baseline

The first attempt ran the whole suite in one foreground shell with a 15-minute guard; it was
stopped at ~22% because the full suite (real R executions + Textual TUI/PTY tests) needs more
time. The same complete set of 86 test files (no exclusions) was then run as two concurrent
groups (43 files each, balanced by test count) on the same `.venv`:

```bash
# Group A: 43 files -> 369 passed in 828.62s (0:13:48)
.venv/bin/python -m pytest -q --tb=short $(cat /tmp/pytest_groupA.txt)
# Group B: 43 files -> 360 passed in 1016.05s (0:16:56)
.venv/bin/python -m pytest -q --tb=short $(cat /tmp/pytest_groupB.txt)
```

| Metric | Result |
|---|---|
| Test functions defined | 624 (`def test_*` across 86 `tests/test_*.py`) |
| Collected/run test cases (incl. parametrization) | 729 |
| Passed | **729** (A: 369, B: 360) |
| Failed | **0** |
| Skipped | **0** |
| Known environment-specific failures | **none observed** in this environment |

Note: tests are hermetic (`tests/conftest.py` disables LLM via env vars); R-dependent and
TUI/Textual tests are the dominant runtime. Historical records in `docs/TEST_BASELINE.md`
(344 tests, 562s) and `qa/*_pytest.log` (485/491 passed, ~13 min) are from earlier commits and
are superseded by this snapshot.

---

## 2. Repository structure (actual state)

```text
bioa/
├── agent/         project_chat.py (11,744 lines), planner.py (1,572), rules.py (985),
│                  plan_store.py (617), llm.py (608), style.py (372), dataset_flow.py (483),
│                  interview.py, context.py, memory.py, interpret.py, extract.py, tooling.py, ...
├── data/          dataset_spec.py, profiles.py, profiler.py, adapter.py, interview.py,
│                  validator.py, table_io.py, selection.py, preprocessing.py, group_table.py,
│                  column_mapping.py, column_requirements.py, remediation.py
├── db/            SQLAlchemy 2.0 models (17 tables), enums, base/engine/session
├── execution/     service.py (~1,400 lines), preflight.py (3,031), runner.py, workspace.py,
│                  replay.py, outputs.py, env_manager.py, r_runtime.py, r_packages.py,
│                  adapters.py, discovery.py, plot_style.R, ...
├── skills/        contract.py, registry.py, executor.py, base.py, installer.py, inline_inputs.py
├── validation/    models.py (QCIssue/QCReport), input_qc.py, output_qc.py, design_qc.py,
│                  gene_set_qc.py, skill_capabilities.py, verdict.py
├── results/       models.py (AnalysisResult/ArtifactRecord), artifact_store.py, provenance.py,
│                  workflow_result.py
├── presentation/  StyleSpec, RendererRegistry, 11 SVG renderers, FigureManager, rerender.py,
│                  report_builder.py, professional_report.py, result_interpreter.py, svg.py
├── core/          config.py, errors.py, cancellation.py, workflow.py, state.py, schemas.py,
│                  orchestrator.py, plan_card.py, clarification.py, context.py, logging.py
├── ui/            tui.py (3,030), classic.py, widgets.py, render.py, clipboard.py, terminal_image.py
├── services.py    UI-agnostic application service layer
├── cli.py         argparse CLI (doctor/audit-skills/replay/benchmark/inspect-data/...)
└── benchmark/     synthetic DE cases + deterministic benchmark runner
skills/            27 built-in skills, each only skill.md + lib/analysis.R (+ 2 GMT resources)
tests/             86 test files, 624 test functions
benchmarks/        8 materialized differential_expression cases
docs/              existing architecture/audit docs; no engineering ADRs yet
```

**Important:** `bioa/agent/project_chat.py` is **11,744 lines** (docs/CURRENT_ARCHITECTURE.md still says 4,112), `bioa/execution/preflight.py` is **3,031 lines**, `bioa/ui/tui.py` is **3,030 lines**. The existing architecture docs are stale and should not be used as the source of truth.

### 2.1 Exact skills present (27)

`batch_correction`, `cnv_segment_comparison`, `crispr_screen_qc`, `deg_heatmap`, `differential_expression`, `drug_response_correlation`, `enrichment_analysis`, `explore_data`, `expression_import`, `gene_id_convert`, `geo_download`, `geo_series_matrix_extract`, `gsea_prerank`, `maf_mutation_landscape`, `metadata_group_table`, `methylation_dmr_analysis`, `msi_score_calculation`, `mutation_comparison`, `normalize_expression`, `ppi_network_analysis`, `roc_analysis`, `sample_clustering`, `sgrna_cut_efficiency`, `survival_analysis`, `tcga_download`, `visualize_de`, `wgcna_coexpression`.

All are version `0.1.0` except `geo_series_matrix_extract` `0.2.0`. Every skill directory contains only `skill.md`, `lib/analysis.R` (plus GMT resources for `enrichment_analysis` / `gsea_prerank`). There are **no** `tests/`, `fixtures/`, `expected/`, or `validation/` directories inside any skill.

**Spec name → actual repository name mapping (Wave A/B/C):**

| Spec name | Actual name | Notes |
|---|---|---|
| `explore_data` | `explore_data` | exists; also produces PCA |
| `differential_expression` | `differential_expression` | exists |
| `normalize_expression` | `normalize_expression` | exists |
| `pca` (or current PCA skill) | **no standalone `pca` skill** | PCA figure is produced by `explore_data`, `normalize_expression` (normalized_pca), `batch_correction` (before/after); dependency PCA also in pipeline. Do not invent a duplicate skill. |
| `deg_heatmap` | `deg_heatmap` | exists |
| `enrichment_analysis` | `enrichment_analysis` | exists |
| `gsea` | `gsea_prerank` | use `gsea_prerank` |
| `survival_analysis` | `survival_analysis` | exists |
| `roc_analysis` | `roc_analysis` | exists |
| `wgcna_coexpression` | `wgcna_coexpression` | exists |
| `ppi_network` | `ppi_network_analysis` | use `ppi_network_analysis` |
| CRISPR screen analysis | `crispr_screen_qc`, `sgrna_cut_efficiency` | two related skills |
| Drug response analysis | `drug_response_correlation` | exists |
| Mutation/CNV/MSI | `maf_mutation_landscape`, `mutation_comparison`, `cnv_segment_comparison`, `msi_score_calculation`, `methylation_dmr_analysis` | granular skills |

---

## 3. Database audit

### 3.1 Actual SQLite database

`data/bioa.db` (≈16 MB), opened read-only via `sqlite3`:

- `PRAGMA user_version = 0`
- **No Alembic** dependency or migration directory; no `schema_migrations` table.
- Schema creation: `bioa/services.py:132` calls `Base.metadata.create_all(db_base.engine)` in `init_runtime()`. SQLAlchemy `create_all` only creates missing tables/indexes; it **does not add/alter columns** of existing tables.
- ORM metadata and actual `data/bioa.db` match exactly (same 17 tables, same column sets).

| Table | Rows (audit snapshot) | Used by current code? |
|---|---:|---|
| `projects` | 55 | yes |
| `project_files` | 684 | yes |
| `tasks` | 127 | yes |
| `scientific_contexts` | 533 | yes |
| `context_revisions` | 650 | yes |
| `project_contexts` | 1,385 | yes |
| `project_context_revisions` | 2,521 | yes |
| `project_messages` | 789 | yes |
| `analysis_plans` | 62 | yes |
| `approval_records` | 50 | yes |
| `executions` | 49 | yes, only when `plan_id`+`approval_id` present |
| `artifacts` | 280 | yes |
| `provenance_records` | 109 | yes (`record_type="skill_run"` etc.) |
| `conversation_messages` | 0 | legacy/empty |
| `data_inspections` | 0 | legacy/empty |
| `execution_logs` | 0 | legacy/empty |
| `skills` | 0 | legacy/empty |

No table exists for `analysis_results`, `visualizations`, `visualization_versions`, `skill_validation_records`, `data_understandings`.

### 3.2 Where AnalysisResult actually lives

- Pydantic model exists already: `bioa/results/models.py` (`AnalysisResult`, `ArtifactRecord`, `schema_version="bioa.analysis_result/v1"`).
- Persistence is **file-based**, not SQLite: `bioa/results/artifact_store.py` under `<data_dir>/workspaces/<project_id>/results/<result_id>.json`, `artifacts/<artifact_id>.json`, and `index.json` (`bioa.result_index/v1`).
- Every skill run writes here (`bioa/execution/service.py:1059-1340`), with canonical `artifact_id` shared with DB `artifacts` rows and `run_manifest_<run_id>.json`.
- `provenance_records.payload_json` stores run metadata including `result_id`, `result_ids`, `dataset_id`, `manifest_path`, `artifact_ids`, etc.
- **Immutability is not enforced**: `ArtifactStore.save_result()` overwrites the same result file/index entry; `presentation/rerender.py` re-saves the existing `AnalysisResult` after changing `parameters`, `summary`, `artifacts`, `provenance` (same `result_id`/`run_id`) for style updates.

### 3.3 Database decision recommendation (for ADR-003)

- **Use additive migrations.** Since there is no migration mechanism, add a minimal explicit versioned migration layer (e.g. `PRAGMA user_version` + ordered Python migration functions, or Alembic only after verifying it can coexist with `create_all`) **before** adding any columns to existing tables. `create_all` can bootstrap new tables, but still needs schema-version tracking + a copy-of-old-DB test per spec.
- **Do not add a duplicate `analysis_results` table by default.** `AnalysisResult` already has a single canonical file-backed store and cross-links to `artifacts`/`provenance_records`; adding a SQL table would create a second source of truth. If SQL querying is needed later, add a lightweight read-model index and document sync, or make `provenance_records` the index. Document this explicitly in ADR-001/ADR-003.
- **Add `visualizations` and `visualization_versions`** (new tables, additive, no existing equivalent): identity/project/AnalysisResult ref/chart type/current version, and immutable spec JSON/parent version/operation/user request/renderer metadata/output artifact refs. This is the only clean way to satisfy list/restore/lineage requirements without overloading `artifacts.meta_json`.
- **`skill_validation_records` optional.** Primary validation evidence should live in `skills/<name>/validation/validation_report.yaml` bound to hashes; a DB table is an optional cache/audit index, not required for first milestone.
- **DataUnderstandingResult** can be persisted as a versioned JSON snapshot next to `DatasetSpec` and hashed into the run manifest; no new table required in this release.
- Backup instruction before any migration: copy `data/bioa.db` plus any `-wal`/`-shm` files; keep a pre-upgrade DB fixture under `tests/fixtures/` and test open + row preservation.
- Preserve existing rows and never delete/repurpose the legacy empty tables in this release.

---

## 4. Gap table — specification → existing files

### WP0 — Architecture boundaries, compatibility, migration

| Spec requirement | Existing implementation | Status | Gap / action |
|---|---|---|---|
| Modular layers; UI→Agent→domain; no reverse deps | `bioa/ui`, `services.py`, `agent/`, `data/`, `execution/`, `skills/`, `results/`, `presentation/` exist | 🟡 partial | Reverse imports exist: `presentation/rerender.py` imports `agent.memory`/`agent.style`; `presentation/professional_report.py` imports `agent.memory`/`agent.llm`; `execution/outputs.py`, `runner.py`, `skills/executor.py` import `agent.memory`/`agent.progress`. Move persistence/progress helpers to core/domain or inject protocols. |
| Agent orchestration is modular | `handle_project_chat()` in `agent/project_chat.py` (11,744 lines) orchestrates intent, context, proposal, execution, rerender, reports, interview | ❌ gap | Split incrementally behind stable facade; do not rewrite behavior. Extract router/state/viz-refinement into separate services. |
| Stable IDs / versioned contracts | `run_id`, `result_id`, `artifact_id`, `dataset_id`, `schema_version` on AnalysisResult/DatasetSpec/adaptation/result_index; manifest has `manifest_version: bioa.run_manifest/v1` | 🟡 partial | `AnalysisResult` uses `result_id` not `analysis_result_id`; no `visualization_id`/`visualization_version_id`; no `entrypoint_hash`; no `schema_version` on `run_manifest` (uses `manifest_version`) or `ProvenanceRecord.payload_json`. Provide compatibility aliases/readers rather than renaming old fields. |
| AnalysisResult immutable | `results/models.py`; `artifact_store.py`; written by `execution/service.py` | ❌ conflict | `presentation/rerender.py` mutates and re-saves same AnalysisResult; `ArtifactStore.save_result` has no immutability guard. Split viz state out and version it; add immutability check + admin correction record. |
| QC severity model INFO/WARNING/BLOCKER | `validation/models.py` `QCIssue(code,severity,message,field,details)`; `QCReport`; input/output/design QC; many BLOCKER rules | 🟡 partial | Missing `scope`, `recommendation`, `requires_user_acknowledgement`, and unified `AnalysisResult.qc` shape (`status/blockers/warnings/checks`). Current result has `validation.input_qc/output_qc` dicts. Map compatibly. |
| RunManifest provenance completeness | `execution/service.py:_write_run_manifest` (inputs with sha256, artifacts with sha256/ids, python/R/platform, environment profile/spec_hash, random seed, params, exit_code, status, dataset_id, result_ids, upstream_result_ids, lifecycle, plan/approval ids, qc_decision) | 🟡 strong base | Missing: entrypoint hash, dataset_spec snapshot hash, adaptation record hashes in manifest, container digest (not applicable legacy), explicit `skill.contract_hash` nesting; stop writing new fields? Add additive fields, keep v1 readable. |
| Replay / reproduction distinction | `execution/replay.py` replays archived inputs with hash verification; tested | ✅ mostly | Separate "inspect/verify archived run" vs "re-execute"; current `--replay` re-executes and compares hashes. Keep compatibility; add verify/ls commands if needed. |
| Backward compatibility (skill.md, manifest, metadata.json, CLI/TUI, 27 skills) | All exist; audit 0 errors; replay test passes | ✅ base | Keep old `metadata.json` readable; existing tests assert current formats. |
| DB migration mechanism | `create_all` only; `user_version=0`; no old-DB fixture test | ❌ missing | Introduce minimal versioned migrations + tests before schema changes (see §3.3). |
| ADR docs | None under `docs/engineering/` | ❌ missing | Create ADR-001..005 after resolving conflicts below. |
| Dependency/architecture docs | `docs/CURRENT_ARCHITECTURE.md` etc. stale (line counts outdated) | ❌ stale | `BIOA_2_ARCHITECTURE.md` to be written in WP0; do not trust existing line counts. |

### WP1 — Scientific Validation Framework

| Spec requirement | Existing implementation | Status | Gap / action |
|---|---|---|---|
| Skill validation levels L0–L4 | None (`Skill.execution_status` column exists but unused; `skills` table empty) | ❌ missing | Add `bioa/validation/skill_validation.py` (or similar) with report schema/levels/hash binding. |
| Skill package `tests/`, `fixtures/`, `expected/`, `validation/` | None in any of 27 skills | ❌ missing | Add optional files to priority skills only; keep contract backward compatible. |
| Validation report schema `bioa.skill_validation/v1` | None | ❌ missing | Implement loader/stale detection; hash must cover `skill.md` + entrypoint/library files. |
| Contract hash / entrypoint hash | `skills/base.py:contract_hash()` hashes only `contract.path` (`skill.md`); no entrypoint/library hash | ❌ partial | Add package hash / entrypoint hash; keep `contract_sha256` for compatibility. |
| `BioA --validate-skill` | Not present in `cli.py` parser; only `--audit-skills`, `--benchmark`, `--doctor`, `--replay`, `--inspect-data` | ❌ missing | Add CLI following existing argparse conventions; must run without LLM key. |
| Contract/capability audit | `validation/skill_capabilities.py` audits capability declarations only; `--audit-skills` returns 27 ok | ✅ partial | Keep; extend to surface validation levels/status, do not claim L2+ without evidence. |
| Benchmark framework | `bioa/benchmark/` with 8 synthetic DE cases; `run_skill=False` checks deterministic pipeline/QC/routing/output QC on expected fixtures; optional `--benchmark-run-skills` runs real R and checks planted up/down direction/significance only | 🟡 partial | Need known-answer statistical invariants: contrast direction, estimate/p-value/FDR ranges/tolerances, duplicate IDs, count vs normalized method, no silent method switch, summary/table agreement, volcano points correspond. Add metadata/expected schema and numeric tolerances. |
| Per-skill tests (contract/functional/statistical/biological/reproducibility) | Some e2e pytest files cover subset: DE, explore_data, visualize_de, enrichment, gsea_prerank, sample_clustering, deg_heatmap, normalize_expression, batch_correction, gene_id_convert, expression_import, metadata_group_table, geo/tcga. No dedicated tests for `cnv_segment_comparison`, `crispr_screen_qc`, `methylation_dmr_analysis`, `msi_score_calculation`, `mutation_comparison`, `ppi_network_analysis`, `sgrna_cut_efficiency`, and no scientific known-answer tests for Wave B/C. | 🟡 partial | Build L1 tests for Wave A at minimum; L2 for `differential_expression` first. Do not add new skills. |
| Validation decision blocking / runtime display | No validation status in proposal/TUI | ❌ missing | Surface validation level/date; unvalidated must not be shown as validated. |

### WP2 — Visualization Intelligence Engine

| Spec requirement | Existing implementation | Status | Gap / action |
|---|---|---|---|
| Separate AnalysisResult / VisualizationData / VisualizationSpec | `AnalysisResult` exists; presentation renderers read result tables via `load_display_table()`; `StyleSpec` holds style only; `metadata.json` (`bioa.visual_metadata/v1`) holds flat style+figures | 🟡 partial | No `VisualizationSpec` (chart type, encoding, display filters, annotations, renderer, data_ref). Introduce versioned model and adapters; reuse existing renderer data extraction. |
| Visualization persistence/versioning (`visualizations`, `visualization_versions`) | None. Rerenders write new figure artifacts + DB `artifacts` rows with `meta_json.rerender_version`, saved in `result.provenance.presentation_updates`; old files remain with unique names, no list/restore API | ❌ missing | Add tables + service; each patch -> immutable version; undo = select previous version; link exact AnalysisResult + artifact hash. |
| Style update does not rerun scientific Skill | `_should_rerender_presentation` + `apply_presentation_update` (Python SVG render); multi-turn tests assert `analysis_rerun=False`, same `run_id`, R not invoked | ✅ existing strength | Keep and extend; prove with explicit runner-call mock invariant test. Existing path creates a DB Task record with same `analysis_type` (not a separate visualization task category). |
| Display filters do not mutate source artifacts | No display-filter feature; existing highlight/top_n only change rendering; tests assert source CSV hash unchanged after style render | 🟡 partial | Add display-only filters on in-memory/cached view; never write source CSV/JSON; test no mutation. |
| Operation taxonomy + intent schema + patch allowlist | `agent/style.py:parse_style_text` deterministic style parsing + LLM style patch grounded in `project_chat._apply_style_refinement`; `SKILL_PRESENTATION_PARAMS` allowlist by skill | 🟡 partial | No operation enum (`STYLE_UPDATE`, `DISPLAY_FILTER`, `PLOT_TRANSFORM`, `ANNOTATION_UPDATE`, `CHART_TYPE_CHANGE`, `ANALYSIS_UPDATE`, `NEW_ANALYSIS`), no structured intent schema, no validation of paths/values beyond style param check. |
| Analysis vs display threshold separation | `SKILL_PRESENTATION_PARAMS["differential_expression"]` includes `padj_cutoff`, `lfc_cutoff`; `rerender.py:_refresh_summary_from_table` recomputes `n_significant/n_up/n_down/top_genes` and writes them into `result.summary` | ❌ conflict | Spec: display threshold must not rewrite analysis summary; changing FDR used for scientific selection requires new analysis proposal. Decide semantics and update allowlist/rerender/tests/TUI wording. |
| Chart adapters volcano / PCA / enrichment_dotplot | Python renderers: `volcano`, `pca`, `enrichment_plot`, plus 8 more (`deg_bar`, `heatmap`, `ma_plot`, `gsea_plot`, `boxplot`, `survival_plot`, `roc_plot`, `network_plot`) render SVG from tables | 🟡 partial | No dedicated validated `VisualizationData` adapters with required columns/numeric range/missing-value checks + adapter version; renderers do ad-hoc column checks. Reuse them behind adapters. |
| Renderer strategy ggplot2 + optional Plotly | R skills use ggplot2 (`execution/plot_style.R`); Python presentation uses deterministic SVG renderers with optional external converter (`rsvg-convert/inkscape/magick/convert`) for PNG/PDF/TIFF; no Plotly | 🟡 partial | Decide canonical renderer per chart; wrap R ggplot2 and Python SVG; Plotly optional dependency only if verified. Note two style implementations already: R `plot_style.R` and Python `presentation/style.py` and parser `agent/style.py`. |
| Style vocabulary single source | `agent/style.py` themes/palettes/defaults; `presentation/style.py` same themes/palettes/`StyleSpec`; `execution/plot_style.R` same choices; each skill.md repeats nested style schema | ❌ duplication | Consolidate constants/schema and generate/validate consistently; do not add a third style engine. |
| TUI interaction + explicit no-rerun wording | `project_chat` returns `assistant` text including “未重新运行统计分析”; `TurnResult.execution.analysis_rerun=False`; tests assert Chinese text | ✅ partial | Keep wording; add messages for chart-only vs new viz vs reused result vs new analysis run, history/restore commands. |
| Export metadata includes source AnalysisResult ID + spec version | `fig.metadata` includes `source_result_id`; rerender lineage includes `source_run_id`, `previous_artifact_id`, `rerender_version`; export SVG embeds metadata | 🟡 partial | No VisualizationSpec version/ID in exports; add after spec model exists. |

### WP3 — Data Understanding Engine

| Spec requirement | Existing implementation | Status | Gap / action |
|---|---|---|---|
| Unified Data Understanding (evolve existing) | `bioa/data/` already has `profiles.py`, `profiler.py`, `adapter.py`, `dataset_spec.py`, `validator.py`, `interview.py`, `table_io.py`, `selection.py`, `preprocessing.py`, `group_table.py`, `column_mapping.py`, `remediation.py`; `agent/dataset_flow.py` bridges chat | ✅ strong base | Evolution, not a second pipeline. |
| Evidence model per field (`field/value/status/confidence/evidence[]/requires_confirmation`) | `FieldRecord` has value/status/source/evidence:str/confidence/updated_at; `FieldStatus` matches spec (`user_provided`, `system_inferred`, `user_confirmed`, `undetermined`) | 🟡 partial | `evidence` is a single string, not structured evidence list with type/description/strength; no `requires_confirmation` field on record (computed via `requires_confirmation()`). Extend compatibly. |
| DataUnderstandingResult schema `bioa.data_understanding/v1` | `DatasetSpec` (`bioa.dataset_spec/v1`) persisted; `quality_report` and `field_confidence`; no DataUnderstandingResult object | ❌ missing | Add wrapper with files/observations/fields/candidate_profiles/quality_report/adaptation_proposals/required_confirmations; persist snapshot + hash. |
| Deterministic observations vs inferred semantics | `DataProfiler` detects structure/scale evidence/duplicates/missing; `DataAdapter` deterministic propose/transform/validate/materialize with `bioa.adaptation_record/v1`; original files read-only (runner copies to workspace `0o444`) | ✅ strong base | Keep; ensure profile CLI (`--inspect-data`) and no-LLM path remain. |
| Critical ambiguity blocks confirmatory analysis | `DatasetSpec.requires_confirmation()` + `validate_dataset_spec()` exist and unit-tested (`tests/test_data_layer.py::test_validate_dataset_spec_blocks_unconfirmed_critical_fields`) | ❌ not wired | `validate_dataset_spec` is **not called** in `project_chat`, `dataset_flow`, or `execute_and_record`. `build_dataset_flow` sets `confirm_inferred_scale=False`, so counts-like inferred scale is not asked, and proposal proceeds. Wire gate carefully (keep exploratory override and existing tests). |
| Interview policy (one essential question at a time) | `DataInterviewer.next_question()` asks design then scale then method compatibility; dataset_flow persists `data_interview:<task_id>` | 🟡 partial | Prioritize file/group/scale/design/covariates; currently expression-only matrix skills; avoid questions already answered; ensure confirmation records in DatasetSpec. |
| Snapshot hash in manifest | `dataset_id` in manifest; `dataset_spec.json` copied to run workspace | 🟡 partial | Add dataset_spec content hash into manifest/provenance; ensure later dataset changes don't alter old run meaning. |
| Original inputs read-only | runner copies inputs into run workspace and chmods `0o444`; replay prefers archived copies with hash verification | ✅ existing | Keep. |

### WP4 — Agent integration, routing, task lifecycle

| Spec requirement | Existing implementation | Status | Gap / action |
|---|---|---|---|
| Separate scientific tasks vs visualization tasks | DB `tasks` has one record per turn/task; `project_chat` creates a new `Task` even for presentation-only rerender (same `analysis_type`) | ❌ gap | Add task categories (`SCIENTIFIC_ANALYSIS`, `VISUALIZATION_CREATE`, `VISUALIZATION_UPDATE`, `RESULT_INTERPRETATION`, `DATA_INSPECTION`) additively; do not rename old states. |
| Task lifecycle enum | `db/enums.py:TASK_STATES` = created/understanding/data_discovery/interview/context_validation/planning/awaiting_plan_approval/plan_approved/script_preparation/awaiting_execution_approval/executing/validating_results/completed/failed/blocked/cancelled. Separate `core/state.py` TaskState (IDLE/INSPECTING/...) is not the persisted DB enum | 🟡 partial | Map spec states (`UNDERSTANDING`/`AWAITING_APPROVAL`/`QC`/`EXPLORING`) to existing lower-case states + additive fields; avoid breaking persisted readers/tests. |
| Routing precedence (slash/cancel/approval → viz refinement → result question → new analysis → help) | `handle_project_chat` has implicit branching (cancel/confirm/help/style/etc.); `_should_rerender_presentation` runs late after extraction; `_RERUN_CUE_RE` prevents obvious rerun; no explicit ordered router | ❌ gap | Implement explicit router/classification order and tests (especially “change color” vs “change FDR cutoff” ambiguity). Keep `handle_project_chat()` signature/path. |
| Context rules / target IDs | `agent/conversation_state.py`, `plan_store.py`, `memory.py`; `latest_result_id:<skill>`, `latest_presentation:<skill>`, `last_result_ids`; plan snapshots hash inputs+params and reject drift/tamper (tests exist) | 🟡 partial | Visualization needs explicit target `visualization_id`/`analysis_result_id`; avoid “latest result is always target” ambiguity; approval invalidation already works for plan snapshots — reuse for analysis updates. |
| LLM failure / schema validation | `agent/llm.py`, `planner.py`, `extract.py`: JSON parsing with rule fallback, structured tool schemas, validation of unknown params; tests mock providers | 🟡 partial | Add structured VisualizationIntent schema validation and never fall back from ambiguous analysis change to viz-only; store normalized intent. |
| Security / trust | runner uses `subprocess.Popen([rscript, script])` (no shell), timeout/cancel, read-only copies, path allowlist (`execution/paths.py`), manifest excludes env secrets; community installer warns and blocks built-in overwrite | 🟡 partial | Community install defaults to `git clone --depth 1` current branch HEAD, not pinned commit; requires explicit `--skill-ref`; add revision pin/audit per spec. No skill network sandbox. LLM sends conversation/metadata summaries; review minimum metadata policy. |

### Cross-cutting testing/documentation

| Spec requirement | Existing implementation | Status | Gap |
|---|---|---|---|
| Full test pyramid | 86 test files, 624 test functions / 729 collected cases, all passing in 13–17 min per half; unit/integration/e2e/TUI/perf/replay; pytest-asyncio configured | 🟡 strong regression net | No CI config (`.github/workflows` absent); no lint/type-check config; slow full suite (R e2e + TUI); no per-skill validation tests; no DB migration tests; no visualization versioning tests; no full demo flow test. |
| ADRs / architecture docs | `docs/engineering/` has only TUI audit/matrix + spec | ❌ missing | Required for WP0. |
| Docs accuracy | Several docs stale (line counts, table claims) | ❌ stale | Update only what changed; baseline is source of truth. |

---

## 5. Proposed ADRs and open conflicts

### ADR-001 — AnalysisResult immutability
- **Decision proposed:** keep `bioa.results.AnalysisResult` (`schema_version bioa.analysis_result/v1`) as the canonical scientific result; add compatibility alias/reader for `analysis_result_id`; enforce write-once in `ArtifactStore` (reject overwriting an existing result unless an explicit administrative-correction record is written). Keep file-backed ArtifactStore as source of truth (no duplicate SQLite table); optional read index later.
- **Conflict found:** `bioa/presentation/rerender.py` loads the stored result, replaces figure artifact records, rewrites `result.parameters`, `result.summary`, `result.provenance.presentation_updates`, and calls `store.save_result(result)` with the same `result_id` (`rerender.py:645-712`). Existing test `tests/test_phase5_step3_execution.py::test_rerender_preserves_result_run_and_artifact_lineage` asserts this mutation. Fixing immutability requires moving visualization state into new `visualizations`/`visualization_versions` records and updating that test while keeping old payloads readable.
- **Also:** `ArtifactStore.save_result()` currently unconditionally replaces JSON/index entries (`artifact_store.py:53-95`).

### ADR-002 — Visualization / analysis separation
- **Decision proposed:** evolve existing `bioa/presentation` + `agent/style.py` + `rerender.py` into the Visualization Engine (or create `bioa/visualization/` as the public domain façade wrapping existing renderers). Do not create a second style engine. Introduce versioned `VisualizationSpec`, `VisualizationData` adapters, operation taxonomy, deterministic patch allowlist, persistence/versioning, and explicit TUI wording.
- **Conflict found (semantic):** `SKILL_PRESENTATION_PARAMS` treats `padj_cutoff`/`lfc_cutoff` as presentation-only for `differential_expression`/`visualize_de`, and `rerender._refresh_summary_from_table` recomputes significance counts/top genes from them. Spec requires display-only thresholds to leave `AnalysisResult` untouched and scientific-selection threshold changes to create a new analysis proposal. Must resolve before WP2 implementation (recommend: thresholds are display-only in VisualizationSpec unless user explicitly requests recalculation; do not rewrite analysis summary; “重新计算”/method/contrast changes go through analysis proposal).
- **Conflict found (duplication):** style vocab/defaults live in `agent/style.py`, `presentation/style.py`, `execution/plot_style.R`, and each skill.md `style` schema. Consolidate to one schema source (Python + R generated/validated) during WP2.

### ADR-003 — DB migration strategy
- **Decision proposed:** minimal forward-only, idempotent, versioned migration mechanism (`PRAGMA user_version` or `schema_migrations` table) invoked from `init_runtime()` after/alongside `create_all`; additive only. Add `visualizations` + `visualization_versions`; reuse existing tables for AnalysisResult/provenance; keep validation evidence file-based with optional DB cache. Add pre-upgrade SQLite fixture test and backup instructions.
- **Conflict/limitation:** currently only `Base.metadata.create_all()`; it cannot add columns to existing tables. Adding task category or visualization FK columns to existing tables requires migration. Existing DB has 17 tables with real data (55 projects, 127 tasks, 280 artifacts); do not delete legacy empty tables.

### ADR-004 — Renderer strategy
- **Decision proposed:** keep ggplot2 (existing R skills/plot_style.R) as static publication renderer; keep current deterministic Python SVG renderers (and optional external converters for PNG/PDF/TIFF) as refinement renderer; add Plotly only as an optional interactive renderer behind an optional dependency/profile after footprint verification. Renderer internals stay namespaced out of core VisualizationSpec fields.
- **Observation:** current code already has two render paths (R ggplot2 for initial skill figures; Python SVG for presentation rerenders) and optional conversion via `rsvg-convert`/`inkscape`/`magick`/`convert`. Avoid adding a third parallel style/rendering engine.

### ADR-005 — Skill validation levels
- **Decision proposed:** report schema `bioa.skill_validation/v1` stored under `skills/<name>/validation/validation_report.yaml`; bind to contract hash + entrypoint/library package hash (extend `contract_hash` or add `package_hash`/`entrypoint_hash`); stale detection when hashes change; CLI `--validate-skill`; levels L0–L4 with L1 functional and L2 statistical known-answer gates; never label L2+ without passing scientific tests. Add tests/fixtures/expected to `differential_expression` first, then Wave A.
- **Conflict:** current `contract_hash()` (`skills/base.py:112-118`) hashes only `skill.md`; a changed `lib/analysis.R` does not change it. Existing tests inspect `contract_sha256`; add new hash fields rather than changing semantics unexpectedly. Current benchmark without `--benchmark-run-skills` checks expected fixtures/QC/routing, not real R; even with flag it only checks planted direction/significance for standard case.

### Additional conflicts/gaps to resolve explicitly

1. **Data Understanding confirmation gate is not wired:** `validate_dataset_spec()` is only called by tests; `dataset_flow.build_dataset_flow` uses `confirm_inferred_scale=False` and proposal proceeds with inferred scale. Wiring it must preserve exploratory override and existing tests (`test_phase5_step1_qc.py`, `test_data_layer.py`).
2. **Two state models:** persisted `db/enums.py:TASK_STATES` vs `bioa/core/state.py:TaskState`; spec lifecycle has task categories and `EXPLORING`. Map additively; do not rename persisted values.
3. **Monolithic orchestration:** `project_chat.py` 11,744 lines mixes routing/state/proposal/execution/style/reports; incremental extraction is required to avoid risky rewrite.
4. **Artifact identity duplication:** artifact metadata exists in DB `artifacts`, `AnalysisResult.artifacts`, `index.json`, and `run_manifest_*.json` (canonical `artifact_id` is already synchronized in `execute_and_record`). Keep canonical linkage; do not introduce a new identity scheme.
5. **Provenance gaps:** manifest lacks dataset_spec snapshot hash, adaptation record hashes, entrypoint/library hash; `AnalysisResult.provenance` has `contract_sha256` only. Add additive fields.
6. **QC object shape:** `QCIssue` lacks `scope/recommendation/requires_user_acknowledgement`; `AnalysisResult.validation` vs spec `qc {status,blockers,warnings,checks}`. Add compatibility mapping.
7. **Community skill trust:** `skills/installer.py` clones default branch HEAD unless `--skill-ref`; spec requires pinned commit/immutable revision by default and trust warning. Tighten without breaking CLI.
8. **No CI:** no `.github/workflows`; add CI expectations per spec §10.4 when implementing.

---

## 6. Focused test commands per work package

All commands use the project venv (system Python is 3.6.8).

### Baseline / environment

```bash
.venv/bin/python -m bioa.cli --doctor
.venv/bin/python -m bioa.cli --audit-skills --json
.venv/bin/python -m bioa.cli --benchmark --json --benchmark-out /tmp/bioa_benchmark_baseline.json
.venv/bin/python -m bioa.cli --benchmark standard_counts --benchmark-run-skills --json \
  --benchmark-out /tmp/bioa_benchmark_skill_baseline.json
.venv/bin/python -m pytest -q --tb=short
```

### WP0 — Architecture, compatibility, migration

```bash
.venv/bin/python -m pytest -q tests/test_models.py tests/test_skills_contract.py \
  tests/test_skill_md.py tests/test_skills_registry.py \
  tests/test_skill_capability_matrix.py tests/test_skill_capability_engineering.py
.venv/bin/python -m pytest -q tests/test_execution_service.py tests/test_workspace.py \
  tests/test_output_location.py tests/test_results_phase4.py tests/test_reproducibility_replay.py
.venv/bin/python -m pytest -q tests/test_cli_bioa.py tests/test_tui.py \
  tests/test_tui_scroll_and_terminal_image.py tests/test_tui_interactive_upgrades.py \
  tests/test_tui_experience_upgrades.py tests/test_tui_clipboard_v021.py \
  tests/test_tui_performance_v021.py tests/test_terminal_capabilities_v021.py
.venv/bin/python -m pytest -q tests/test_de_skill_e2e.py tests/test_service_flow.py \
  tests/test_user_flow_regressions.py
# New WP0 tests to add: pre-upgrade SQLite fixture open/no-data-loss; contract/schema
# compatibility; CLI/TUI smoke; AnalysisResult immutability + old-payload adapter.
```

### WP1 — Scientific Validation Framework

```bash
.venv/bin/python -m pytest -q tests/test_de_skill_e2e.py tests/test_scientific_qc.py \
  tests/test_skill_engine.py tests/test_phase5_step1_qc.py \
  tests/test_phase5_step2_design_de.py tests/test_phase5_step3_execution.py
.venv/bin/python -m bioa.cli --benchmark --benchmark-out /tmp/bioa_benchmark_wp1.json
.venv/bin/python -m bioa.cli --audit-skills --json
# New: skills/differential_expression/tests/* + validation report hash invalidation,
# numeric tolerance comparison, validation promotion/downgrade, --validate-skill.
```

### WP2 — Visualization Intelligence MVP

```bash
.venv/bin/python -m pytest -q tests/test_presentation_phase5.py \
  tests/test_visualization_style.py tests/test_bioa_ux_upgrades.py \
  tests/test_phase5_step3_execution.py tests/test_phase5_step5_gsea_workflow.py
# New: intent/operation classification, spec patch allowlist, version history/restore,
# style update does NOT call R runner (mock/spy), display filter does not mutate source
# artifacts, renderer smoke volcano/PCA/enrichment, export metadata/provenance.
```

### WP3 — Data Understanding Engine

```bash
.venv/bin/python -m pytest -q tests/test_data_layer.py \
  tests/test_input_profiler_upgrades.py tests/test_data_selection.py \
  tests/test_universal_subset_selection.py tests/test_group_selection_pca.py \
  tests/test_column_mapping.py tests/test_preprocessing_engineering.py \
  tests/test_input_boundary_properties.py tests/test_phase5_step1_qc.py
# New: evidence/status handling, DataUnderstandingResult serialization, deterministic
# profiling without LLM, critical-field confirmation gate in chat/execution, old payload compat.
```

### WP4 — Integration and end-to-end

```bash
.venv/bin/python -m pytest -q tests/test_service_flow.py \
  tests/test_user_flow_regressions.py tests/test_multi_intent_and_context.py \
  tests/test_chat_integrations.py tests/test_bioa_qa_regressions.py \
  tests/test_bioa_ux_upgrades.py tests/test_phase5_step4_state_plan.py \
  tests/test_workflow_engine.py tests/test_phase5_step5_gsea_workflow.py
.venv/bin/python -m pytest -q tests/test_cli_bioa.py tests/test_tui.py \
  tests/test_tui_scroll_and_terminal_image.py tests/test_tui_performance_v021.py
# Manual batch harness (30 natural-language cases, not part of pytest default):
.venv/bin/python tests/run_batch_tests.py
# New: full demo flow discover->interview->proposal->approve->run->visualize->
# refine->restore; ambiguous request clarification; parameter update -> new proposal;
# visualization update reuses same AnalysisResult; routing precedence tests.
```

---

## 7. Answers to the five audit questions (summary)

1. **Gaps to target architecture:** strong existing foundations (data layer, skill contracts/executor, fixed R runner, manifest/replay, QC, Presentation renderers, TUI/CLI), but missing/partial: explicit orchestration boundaries (11.7k-line `project_chat.py`), immutable AnalysisResult (currently mutated by rerender), VisualizationSpec/versioning/operation taxonomy, Skill validation levels/hash binding, evidence-backed DataUnderstandingResult + wired confirmation gate, DB migration mechanism, structured QC model, task categories/routing precedence, and CI. Several reverse imports exist.
2. **Reuse vs refactor:** reuse R skills/runner/executor/workspace/replay, data package, results/ArtifactStore/provenance, presentation renderers/StyleSpec/FigureManager/rerender mechanism, validation QC/benchmark/capability audit, DB/session/services/plan_store/TUI/CLI. Refactor: extract `project_chat.py` routing/state/visualization branches incrementally; consolidate duplicated style vocabulary; stop result mutation in rerender; add migration layer; wire and extend data understanding gate; extend (not replace) contract hashes and AnalysisResult schema compatibly.
3. **New DB tables:** not for `analysis_results` by default (file-backed ArtifactStore + provenance_records already canonical; adding a table would duplicate source of truth). Add `visualizations` and `visualization_versions` for versioned viz; optional `skill_validation_records` (file-based validation report is primary); no table needed for DatasetSpec/DataUnderstandingResult snapshot. Add a versioned migration mechanism before any existing-table column changes.
4. **Visualization evolution:** wrap existing `presentation/` renderers + `rerender` + `agent/style.py` parser into a Visualization Engine façade with `VisualizationSpec` v1, data adapters, operation taxonomy/allowlist, immutable version records and history/restore; keep R ggplot2 as initial static renderer and Python SVG as refinement renderer; keep `metadata.json` readable via compatibility adapter; fix analysis-vs-display threshold semantics and remove style duplication.
5. **Test sufficiency:** good regression net (86 files/624 tests, broad unit/integration/e2e/TUI/perf; replay/approval drift/QC/style-no-rerun/TUI-scroll already covered), but not sufficient for WP1–WP4 acceptance alone: missing skill package validation tests/known-answer tolerances, DB migration fixture tests, visualization versioning/display-filter/invariant tests, wired critical-field confirmation tests, routing precedence/full demo flow tests, static schema/CI checks. Add targeted invariant tests before/alongside implementation.

---

## 8. Known environment-specific notes

- System `/usr/bin/python` is 3.6.8; always use `.venv/bin/python` (3.13.13).
- Mamba/conda is not installed; `BioA --doctor` warns and falls back to `/usr/bin/Rscript`; `analysis_env_backend=auto` uses legacy runtime. R required packages are installed in the system R library.
- Tests are hermetic against `.env` (see `tests/conftest.py`: `BIOA_ENV=test`, LLM disabled).
- Some existing data/workspaces manifests contain paths from `/root/r_agent/BioA` or other prior checkouts; do not treat them as portable fixtures.
- `data/bioa.db` and `data/workspaces/` are local state; do not commit or delete them as part of BioA 2.0 work.
