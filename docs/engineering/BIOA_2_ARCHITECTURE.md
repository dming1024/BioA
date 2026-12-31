# BioA 2.0 — Architecture & Compatibility Baseline

**Status:** WP0 architecture foundation (accepted decisions)
**Date:** 2026-12-29
**Source of truth:** current repository at `/home/fqq/BioA` (not stale architecture docs)
**Related documents:** `BIOA_2_BASELINE.md`, `ADR-001` … `ADR-005`,
`BioA_2.0_Engineering_Implementation_Specification_v1.0.md`

---

## 1. Current runtime structure (verified)

```text
UI / entrypoints
  bioa/ui/          Textual TUI (tui.py, widgets.py, render.py, classic.py,
                    clipboard.py, terminal_image.py)
  bioa/cli.py       argparse CLI: doctor, audit-skills, replay, benchmark,
                    inspect-data, skill-install, classic/one-shot/TUI startup
  bioa/services.py  UI-agnostic application services (projects, history,
                    init_runtime, send_message, background jobs, cleanup)

Agent orchestration
  bioa/agent/       project_chat.py (entry facade handle_project_chat and the
                    conversational workflow), planner.py, rules.py, extract.py,
                    context.py, memory.py, conversation_state.py, plan_store.py,
                    interview.py, style.py, llm.py, dataset_flow.py, interpret.py,
                    modality/extraction helpers

Domain services
  bioa/data/        DatasetSpec, standard DataProfiles, deterministic DataProfiler,
                    DataAdapter, DataInterviewer, validator, table_io, group_table,
                    column_mapping, column_requirements, selection, preprocessing,
                    remediation
  bioa/skills/      skill.md contract parser, registry, SkillExecutor lifecycle,
                    BaseSkill/DeclarativeSkill, thin runner glue input handling,
                    community installer
  bioa/execution/   preflight, deterministic adapters, workspace, runner, service
                    (execute_and_record), env_manager, r_runtime, r_packages,
                    outputs, replay, discovery, plot_style.R, image/geo helpers
  bioa/validation/  QCIssue/QCReport, input/output/design/gene-set QC,
                    capability audit, verdict/diagnosis glue
  bioa/results/     AnalysisResult/ArtifactRecord models, file-backed ArtifactStore,
                    provenance builder, workflow result persistence
  bioa/presentation/ figure/report presentation: StyleSpec, renderer registry and
                    11 deterministic SVG renderers, FigureManager, rerender
                    (presentation-only figure refresh), ReportBuilder,
                    ResultInterpreter, professional report, SVG primitives
  bioa/visualization/ (new in WP0) visualization domain foundation: versioned
                    VisualizationSpec, schema validation, legacy
                    bioa.visual_metadata/v1 compatibility reader

Persistence
  bioa/db/          SQLAlchemy 2.0 models (17 tables), enums, engine/session,
                    versioned SQLite migration runner (PRAGMA user_version)
  filesystem        <output_root>/BioA_results/... (user-visible artifacts,
                    run_manifest_<run_id>.json, metadata.json sidecar);
                    <data_dir>/workspaces/<project_id>/_runs/<run_id>/... (archived
                    inputs/outputs/manifests);
                    <data_dir>/workspaces/<project_id>/results/<result_id>.json
                    and index.json (canonical AnalysisResult store)

Validation/benchmarks
  bioa/benchmark/   synthetic differential_expression benchmark cases + runner
```

### 1.1 Known structural constraints (do not hide)

- `bioa/agent/project_chat.py` is a very large module (~11.7k lines at the WP0
  baseline) mixing routing, context, proposal, execution, presentation updates,
  reports and handoff logic. WP0 does **not** rewrite it; `handle_project_chat()`
  remains the compatibility entrypoint. Future work extracts responsibilities
  incrementally behind that facade.
- Some legacy modules (`bioa/core/orchestrator.py`, `bioa/core/state.py`) are not
  wired into the persisted task lifecycle; the active persisted task states are
  `bioa/db/enums.py:TASK_STATES` on `tasks.state`.
- Style vocabularies currently exist in both Python (`agent/style.py`,
  `presentation/style.py`) and R (`execution/plot_style.R`) plus `skill.md` style
  schemas. WP0 introduces no third vocabulary; consolidation is a WP2 follow-up.
- Existing reverse imports (presentation → agent memory/style/llm; execution/
  skills → agent memory/progress) are known and unchanged in WP0. New code in
  `bioa/visualization/` depends only on `bioa/presentation/style.py` and
  `bioa/results` models, not on `bioa/agent` or `bioa/ui`.

---

## 2. Target module boundaries (BioA 2.0)

| Module | Owns | Must not own |
|---|---|---|
| UI (`bioa/ui`, `bioa/cli.py`) | Rendering state, user input, slash commands, terminal capabilities | Scientific business rules, statistics, persistence decisions |
| Agent orchestration (`bioa/agent`) | User intent, clarification, task planning, interpretation, routing precedence | Statistical computation, arbitrary data transformation |
| Data Understanding (`bioa/data`) | Profiling, evidence/status, deterministic adapters, confirmation requirements | LLM-generated transformations, silent semantic changes |
| Skill Engine / Validation (`bioa/skills`, `bioa/validation`) | Contract parsing, lifecycle, QC/verdict, validation levels (WP1) | UI state, visualization styling |
| Execution (`bioa/execution`) | Process isolation, fixed R invocation, timeout, workspace, manifest, replay | User intent interpretation |
| Results (`bioa/results`) | Immutable AnalysisResult identity, artifact/provenance references, compatibility loading | Visualization state, analysis computation |
| Visualization (`bioa/visualization`, extending `bioa/presentation`) | VisualizationSpec, display semantics, renderer delegation, legacy visual-metadata adapter (WP0 foundation) | Mutating AnalysisResult, statistical parameters, re-running skills |
| Persistence (`bioa/db`) | Durable IDs/versions, task/artifact/context records, versioned SQLite migrations | Inferring scientific facts |
| Presentation renderers (`bioa/presentation`) | Deterministic SVG rendering, report composition, style resolution (reused by visualization) | Analysis result mutation, persistence |

### 2.1 Dependency direction

```text
UI / CLI
   -> services / agent orchestration
         -> data / skills / validation / execution / visualization / results / persistence

visualization -> results, presentation.style, persistence-facing models (future)
presentation  -> results/presentation primitives (existing agent imports legacy, not expanded)
skills/execution -> validation/results/skills contracts (existing agent progress import legacy)
```

Rules for new work:
- Domain modules must not import Textual widgets or `bioa/ui`.
- `bioa/visualization` must not mutate `AnalysisResult` or call the R runner.
- Persisted JSON payloads carry a schema/version field; readers accept known
  legacy versions and never silently reinterpret unknown major versions.
- Do not create parallel DataProfiler/DataAdapter/style engines or a second
  AnalysisResult store.

---

## 3. Core contracts and where they live

| Contract | Location | Schema/version | WP0 status |
|---|---|---|---|
| AnalysisResult | `bioa/results/models.py` | `bioa.analysis_result/v1` | Write-once in ArtifactStore; legacy-compatible loader; `analysis_result_id` read alias/property |
| ArtifactRecord | `bioa/results/models.py` | embedded in AnalysisResult | Legacy field normalization in loader |
| Artifact store index | `bioa/results/artifact_store.py` | `bioa.result_index/v1` | unchanged file layout; save_result rejects overwrite |
| Run manifest | `bioa/execution/service.py` | `bioa.run_manifest/v1` | unchanged in WP0 |
| Provenance | `bioa/results/provenance.py` | `bioa.provenance/v1` | unchanged; visualization updates recorded via DB ProvenanceRecord, not AnalysisResult mutation |
| DatasetSpec | `bioa/data/dataset_spec.py` | `bioa.dataset_spec/v1` | unchanged in WP0 |
| VisualizationSpec | `bioa/visualization/models.py` | `bioa.visualization_spec/v1` | new minimal model + validation |
| Legacy visual metadata | `metadata.json` / `presentation/rerender.py` | `bioa.visual_metadata/v1` | readable via `bioa/visualization/legacy.py`; R/Python writers unchanged |
| SQLite schema | `bioa/db/migrations.py` | `PRAGMA user_version` (current = 1) | new migration runner; baseline = existing 17 tables |

### 3.1 AnalysisResult immutability contract (ADR-001)

- `ArtifactStore.save_result(result)` persists only a new result ID.
- If `<results_dir>/<result_id>.json` (or an index entry for that ID) already
  exists, it raises `ResultImmutabilityError` with an actionable message and
  leaves existing files/index bytes untouched.
- Historical results remain readable; no migration or rewriting of old JSON is
  performed.
- Visualization/rerender updates create new figure artifacts, DB Artifact rows,
  DB ProvenanceRecord rows and project-memory presentation state; they never
  mutate stored AnalysisResult `parameters`, `summary`, `artifacts` or
  `provenance`.

### 3.2 Visualization foundation contract (ADR-002)

- `VisualizationSpec` references one `analysis_result_id` and a `data_ref`
  (`artifact_id`, optional `content_hash`), chart type, encoding, display-only
  filters, transforms, style (reusing `bioa.presentation.style.StyleSpec`),
  annotations, renderer config and schema version.
- Display thresholds/filters belong to the visualization spec; they never
  change AnalysisResult parameters or scientific summaries. Method/contrast/
  scientific-selection changes require a new analysis proposal.
- Legacy `bioa.visual_metadata/v1` JSON can be read and converted to a
  `VisualizationSpec` given external identity/chart/data-ref context.

### 3.3 Database contract (ADR-003)

- SQLite `PRAGMA user_version` tracks schema version; ordered Python migration
  functions apply additive changes inside transactions.
- Fresh empty databases are initialized by creating the baseline schema once
  and recording version 1.
- Existing legacy databases (`user_version = 0` with tables) are validated
  against the expected baseline tables/columns before being marked version 1;
  missing tables/columns raise a clear `SchemaMigrationError` and are never
  "fixed" by `create_all` on top of an existing schema.
- No visualization tables are added in WP0 (WP2); no AnalysisResult table
  (ADR-001).

### 3.4 Skill hashing contract (ADR-005)

- `contract_hash()` keeps hashing the `skill.md` contract bytes for backward
  compatibility (manifest/provenance `contract_sha256`).
- Separate `entrypoint_hash()` and `package_hash()` helpers (new, additive)
  are defined for future validation/report binding; full validation levels and
  CLI belong to WP1.

---

## 4. Compatibility guarantees (WP0)

- Existing CLI options, TUI behavior, slash commands, classic mode and replay
  remain unchanged.
- Existing 27 skills and `skill.md` frontmatter remain valid; no skill scripts
  changed.
- Existing `run_manifest_<run_id>.json`, index and AnalysisResult v1 payloads
  remain readable.
- Existing `metadata.json` / `metadata_<skill>.json` (`bioa.visual_metadata/v1`)
  remain written and readable.
- Existing database tables and rows are preserved; migrations are additive.
- Test suite: all pre-existing tests must pass (adjusted only where a test
  asserted the now-forbidden AnalysisResult mutation by rerender).

---

## 5. Follow-ups (not WP0)

- WP1: skill validation levels, report schema, entrypoint/package hash binding,
  stale detection, `--validate-skill`, scientific known-answer tests.
- WP2: `visualizations` / `visualization_versions` tables and service, intent
  parser/operation taxonomy/patch allowlist, display-filter data adapters,
  renderer adapters, history/restore, style vocabulary consolidation, threshold
  semantics routing and TUI wording.
- WP3: evidence-backed DataUnderstandingResult, wired confirmation gate.
- WP4: routing precedence, task categories/lifecycle mapping, full-flow tests,
  CI.
