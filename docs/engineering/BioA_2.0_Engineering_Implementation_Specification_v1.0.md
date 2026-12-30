# BioA 2.0 — Engineering Upgrade Specification

**Document type:** Engineering implementation specification
**Target repository:** `https://github.com/dming1024/BioA`
**Target environment:** Linux server / WSL2, Python 3.11+, existing R + Mamba/Conda profiles
**Implementation style:** Incremental evolution; preserve current TUI/CLI and existing Skill contracts
**Status:** Ready for implementation
**Version:** 1.0
**Date:** 2026-12-29

---

## 0. Executive decision

BioA 2.0 is an evolution of the existing terminal-first Bioinformatics Analysis Agent, not a rewrite.

The product promise is:

> Users express scientific analysis goals in natural language. The Agent clarifies data and experimental design, selects a validated fixed Skill, and executes deterministic analysis. Results are stored in a standard scientific result model. Users then explore and refine visualizations through additional natural-language turns without rerunning the scientific analysis unless the requested change affects the analysis itself.

The four non-negotiable principles are:

1. **Scientific computation is deterministic and contract-driven.** LLMs must not generate or modify statistical analysis code.
2. **Data semantics are never silently changed.** Inference must be distinguishable from user confirmation; ambiguous critical fields block confirmatory analysis.
3. **Analysis results and visualization state are separate resources.** A style or display-only change must not rerun the analysis.
4. **Every result is traceable.** Inputs, transformations, parameters, Skill code, environment, outputs, QC, and visualization versions are recorded.

### 0.1 What must be preserved

Do not remove or replace the existing:
- Textual TUI, classic shell mode, CLI, slash commands, streaming and clipboard behavior.
- `handle_project_chat()` orchestration path unless a specific change is required and covered by regression tests.
- Existing `skill.md` YAML frontmatter format and the current R entrypoint convention.
- Existing data profiles, DatasetSpec, DataProfiler, DataAdapter, sample selection and preflight logic.
- Existing run workspace, manifest, provenance, output promotion and replay behavior.
- Existing SQLite project/task/artifact/context/message persistence.
- Existing 27 built-in Skills.

### 0.2 What BioA 2.0 adds

| Work package | Capability | Primary output |
|---|---|---|
| WP0 | Architecture boundaries, compatibility and migration | Stable interfaces and architecture decision records |
| WP1 | Scientific Validation Framework | Skill validation levels, fixtures, golden results, scientific regression tests |
| WP2 | Visualization Intelligence Engine | VisualizationSpec, intent operations, renderer adapters, version history |
| WP3 | Data Understanding Engine | Evidence-backed dataset profile, confidence and interview workflow |
| WP4 | Integration, UX and release | Unified task states, end-to-end tests, performance and Beta release |

### 0.3 Explicit non-goals for this release

Do not spend this release on:
- Multi-agent collaboration.
- Autonomous generation of statistical scripts.
- A public Skill marketplace.
- A complete Web frontend.
- Replacing R with Python or rewriting all R Skills.
- Adding dozens of new Skills before validating existing ones.
- A graph database or large biological knowledge graph.
- Automatically interpreting ambiguous experimental design without user confirmation.

---

## 1. Repository baseline and implementation approach

The current repository already contains the main foundations:

- `bioa/agent/`: LLM, tooling, planner, deterministic rules, style parsing, interview, context, memory, interpretation and project chat.
- `bioa/skills/`: contract parsing, registry and installation.
- `bioa/data/`: profiles, DatasetSpec, profiler, adapter, interview, table I/O and sample selection.
- `bioa/execution/`: discovery, preflight, adapters, workspace, runner, execution service, environment manager, R runtime, package management, replay and plot style.
- `bioa/db/`: SQLAlchemy models, enums and database infrastructure.
- `bioa/ui/`: Textual TUI, widgets, renderers, classic shell and clipboard.
- `skills/`: built-in Skill packages.
- `tests/` and `benchmarks/`: existing test and benchmark infrastructure.

### 1.1 First engineering action: establish a baseline

Before changing code, run and record:

```bash
git status --short
git branch --show-current
git log -5 --oneline
python --version
uv run pytest -q
BioA --doctor
BioA --audit-skills --json
```

If the repository uses a different environment invocation, follow its existing install instructions. Do not modify production code merely to make a local environment pass.

Create a baseline report at:

```text
docs/engineering/bioa_2_baseline.md
```

Record:
- Commit SHA.
- Python/R versions.
- OS and architecture.
- Test totals, failures and skips.
- Skill audit result.
- Existing TUI pilot result.
- Existing differential-expression benchmark result.
- Known environment-specific failures.

Do not begin WP1/WP2 implementation until the current baseline is understood. Existing failures must be classified as pre-existing, environment-specific or introduced by the new work.

### 1.2 Branching

Use a dedicated integration branch:

```bash
git switch -c feature/bioa-2.0
```

Prefer small work branches or commits:

```text
feature/bioa-2-wp0-architecture
feature/bioa-2-wp1-validation
feature/bioa-2-wp2-visualization
feature/bioa-2-wp3-data-understanding
feature/bioa-2-wp4-integration
```

Do not commit real user datasets, credentials, local environment directories, or generated large result files.

---

## 2. Target architecture

### 2.1 Logical architecture

```text
┌─────────────────────────────────────────────────────────────┐
│                       User Interface                         │
│              Textual TUI / Classic CLI / CLI                 │
└──────────────────────────────┬──────────────────────────────┘
                               │ UserMessage / UI events
┌──────────────────────────────▼──────────────────────────────┐
│                   Agent Orchestration Layer                  │
│  Intent Router | Planner | Interview | Context | State Flow  │
│  LLM = interpretation and orchestration, never computation  │
└──────────────┬───────────────────────────────┬───────────────┘
               │                               │
┌──────────────▼─────────────┐    ┌────────────▼──────────────┐
│ Data Understanding Engine │    │ Visualization Intelligence │
│ Profile / Evidence / QC   │    │ Intent / Spec / Versioning │
│ Adaptation / Confirmation │    │ Display ops / Renderer     │
└──────────────┬─────────────┘    └────────────┬──────────────┘
               │                               │
┌──────────────▼───────────────────────────────▼──────────────┐
│                 Scientific Execution Layer                  │
│ Skill Registry | Contract | Validator | Executor | Env       │
│ Fixed R/Python entrypoints | Output contract | QC            │
└──────────────────────────────┬──────────────────────────────┘
                               │
┌──────────────────────────────▼──────────────────────────────┐
│                Scientific Result & Provenance                │
│ AnalysisResult | Artifacts | QC | RunManifest | DatasetSpec  │
│ VisualizationSpec | VisualizationVersion | Audit trail       │
└─────────────────────────────────────────────────────────────┘
```

The architecture is logical. It does not require converting the current application into microservices. Keep it as a modular Python application with explicit internal interfaces.

### 2.2 Module responsibility boundaries

| Module | Owns | Must not own |
|---|---|---|
| Agent | User intent, clarifying questions, task planning, result explanation | Statistical calculations, arbitrary file transformations |
| Data Understanding | File profiling, evidence, dataset semantics, deterministic adapters, confirmation requirements | LLM-generated transformations or silent semantic changes |
| Skill Engine | Skill discovery, contract validation, parameter validation, execution lifecycle | UI state or visualization styling |
| Execution | Process isolation, R invocation, timeout, environment, outputs and run archive | User-facing intent interpretation |
| Scientific Validation | Skill test suites, expected results, tolerances, validation status | Modifying scientific results to match expectations |
| Visualization | Plot intent, VisualizationSpec, display filters, transformations and rendering | Mutating AnalysisResult or changing statistical parameters |
| Persistence | Durable IDs, versions, provenance, task and artifact records | Inferring scientific facts |
| UI | Rendering state and collecting user input | Duplicating scientific business rules |

### 2.3 Dependency direction

Allowed dependency direction:

```text
UI -> Agent orchestration -> domain services
                         -> Data Understanding
                         -> Skill Engine / Execution
                         -> Visualization
                         -> Persistence
```

Domain modules must not import Textual widgets. R scripts must not import Python UI code. Visualization must consume persisted result data or declared result artifacts, not private local variables from the analysis runner.

Avoid circular imports. Introduce small protocols or service interfaces when needed.

---

## 3. Core domain objects and versioned contracts

All persisted JSON payloads must include a `schema_version`. Do not silently reinterpret old payloads.

### 3.1 Stable identifiers

Use opaque stable IDs:
- `dataset_id`
- `task_id`
- `run_id`
- `analysis_result_id`
- `artifact_id`
- `visualization_id`
- `visualization_version_id`
- `skill_name` + `skill_version`

IDs must not be derived from user-visible filenames. Filenames can change; IDs must not.

### 3.2 AnalysisResult

Add a normalized result object that references, rather than duplicates, large files.

```json
{
  "schema_version": "bioa.analysis_result/v1",
  "analysis_result_id": "ar_...",
  "run_id": "run_...",
  "dataset_id": "ds_...",
  "skill": {
    "name": "differential_expression",
    "version": "1.2.0",
    "contract_hash": "sha256:...",
    "entrypoint_hash": "sha256:..."
  },
  "status": "success",
  "inputs": {},
  "parameters": {},
  "metrics": {},
  "qc": {
    "status": "pass",
    "blockers": [],
    "warnings": [],
    "checks": []
  },
  "artifacts": [],
  "provenance_ref": "run_manifest.json",
  "created_at": "ISO-8601"
}
```

Requirements:
- AnalysisResult is immutable after successful persistence, except for explicit administrative correction records.
- A failed run may have a partial result, but must not be represented as successful.
- Result references include artifact IDs and content hashes.
- The LLM may summarize this object, but may not overwrite it.
- If a result interpretation is saved, store it as a separate interpretation artifact with model/provider metadata.

### 3.3 QC model

Use a consistent severity vocabulary:

```text
INFO
WARNING
BLOCKER
```

A QC finding should contain:

```json
{
  "code": "DE_GROUP_REPLICATE_LOW",
  "severity": "WARNING",
  "scope": "analysis",
  "message": "One group has fewer replicates than the recommended minimum.",
  "evidence": {
    "group": "Treatment",
    "n": 2
  },
  "recommendation": "Interpret results cautiously.",
  "requires_user_acknowledgement": false
}
```

Rules:
- BLOCKER prevents execution.
- WARNING permits execution only when the relevant policy allows it; it must be visible in the proposal and result.
- INFO is informational.
- Never convert a blocker into a warning merely to make a Skill run.
- Distinguish exploratory from confirmatory inference where scientifically relevant.

### 3.4 RunManifest evolution

Retain the existing manifest and replay compatibility. Add fields rather than renaming/removing current fields.

Required provenance:
- Input file path as observed, normalized path and SHA-256.
- Adaptation operations and adaptation record hashes.
- Sample/group selection object and source text.
- DatasetSpec snapshot and its hash.
- Skill name/version, contract hash and entrypoint hash.
- Fully resolved parameters, including defaults.
- Python, OS, R and package versions.
- Environment profile and environment specification hash or container digest when available.
- Random seed and relevant parallel execution settings.
- Start/end timestamps, exit code and status.
- Output artifact paths, sizes and SHA-256.
- QC results.
- Upstream AnalysisResult IDs.
- LLM provider/model for planning or interpretation only; never describe it as the source of statistical computation.

Reproducibility distinction:
- **Replay:** inspect/verify the original archived run and its artifacts.
- **Reproduction:** execute again from archived inputs, Skill version and environment specification.
- **Visualization regeneration:** render a stored VisualizationSpec from an existing AnalysisResult without rerunning analysis.

Do not claim bitwise reproducibility across different operating systems or graphics libraries unless tested. For numerical outputs, define tolerances. For figures, compare plot data/spec and optionally use image-diff tolerances; PNG hash equality is not a reliable scientific equivalence test.

---

## 4. WP0 — Architecture and compatibility foundation

### 4.1 Deliverables

1. `docs/engineering/BIOA_2_ARCHITECTURE.md`
2. `docs/engineering/BIOA_2_BASELINE.md`
3. Architecture Decision Records (ADRs) for:
   - AnalysisResult immutability.
   - Visualization/analysis separation.
   - DB migration strategy.
   - Renderer choice.
   - Skill validation levels.
4. Compatibility tests for existing CLI/TUI and Skill execution.

### 4.2 Database migration policy

Use additive schema changes. Do not delete or repurpose existing tables/columns in this release.

Inspect `bioa/db/models.py` and the actual database initialization/migration mechanism before coding. If migrations are not currently managed by Alembic, introduce a minimal explicit versioned migration mechanism or Alembic only after confirming it can be added safely.

Potential additions:
- `analysis_results`
- `visualizations`
- `visualization_versions`
- optional `skill_validation_records`

If current `artifacts`, `provenance_records` or `tasks` can safely hold a versioned JSON payload, reuse them rather than creating redundant tables. Make the decision in an ADR after inspecting the actual schema.

Every migration must:
- Be forward-only for normal application upgrades.
- Preserve all existing rows.
- Be idempotent or track an explicit schema version.
- Have a backup/recovery instruction.
- Have a test against a copy of a pre-upgrade database.

### 4.3 Backward compatibility

- Existing `skill.md` files remain valid.
- New contract fields are optional initially.
- Existing `run_manifest` records remain readable.
- Old results without AnalysisResult records may be wrapped in a read-only compatibility adapter.
- Existing `metadata.json` (`bioa.visual_metadata/v1`) remains readable by the new visualization layer.
- Existing style refinement continues to work while gradually delegating to the Visualization Engine.
- Existing commands and environment variables retain their current behavior.

### 4.4 WP0 acceptance criteria

- Current tests pass or pre-existing failures are documented.
- All 27 current Skills pass contract audit.
- Existing differential expression end-to-end workflow still works.
- Existing `BioA --replay <run_id>` remains functional.
- Existing TUI scrolling, selection/copy, shell mode and slash commands have no regression.
- A previous SQLite database opens without data loss.

---

## 5. WP1 — Scientific Validation Framework

### 5.1 Objective

Turn a Skill from “a script that runs” into “a versioned scientific analysis unit with explicit evidence of validation.”

Do not require all Skills to reach the highest validation level immediately. Introduce a transparent maturity model and validate the most important Skills first.

### 5.2 Skill validation levels

| Level | Name | Minimum evidence | User-facing label |
|---|---|---|---|
| L0 | Prototype | Contract parses; execution may work | Experimental |
| L1 | Functional | Input/parameter/output and failure tests pass | Functional |
| L2 | Statistical | Known-answer or simulated statistical tests pass | Statistically validated |
| L3 | External dataset | Independent real dataset and documented expected behavior | Dataset validated |
| L4 | Expert reviewed | Domain expert review and documented limitations | Expert reviewed |

Do not imply L3/L4 merely because tests pass. Display the validation level and date. Validation applies to an exact Skill version and contract/code hash.

### 5.3 Skill package additions

Keep the existing package layout and add optional files:

```text
skills/<skill_name>/
├── skill.md
├── lib/
│   └── analysis.R
├── tests/
│   ├── test_contract.yaml
│   ├── test_functional.py
│   └── test_scientific.py
├── fixtures/
│   ├── input/
│   └── metadata/
├── expected/
│   ├── expected_metrics.json
│   └── expected_table.csv
└── validation/
    └── validation_report.yaml
```

Do not force every Skill to carry large fixture datasets. Use small synthetic data where possible; large public datasets should be fetched through a separately documented, checksum-pinned benchmark setup.

### 5.4 Validation report schema

```yaml
schema_version: bioa.skill_validation/v1
skill:
  name: differential_expression
  version: 1.2.0
  contract_hash: sha256:...
  entrypoint_hash: sha256:...
level: L2
validated_at: "2026-12-29T00:00:00Z"
environment:
  profile: bioa-transcriptomics
  r_version: "4.4.x"
tests:
  - id: contract
    status: pass
  - id: functional
    status: pass
  - id: statistical_known_answer
    status: pass
  - id: reproducibility
    status: pass
limitations:
  - "Small sample sizes may have low power."
review:
  reviewer_type: automated
  reviewer: BioA CI
```

The report is evidence, not a free-form marketing statement. The system should validate that the report hashes match the current Skill package.

### 5.5 Scientific test design

For each priority Skill, create tests in five categories:

1. **Contract tests:** malformed inputs, missing required fields, invalid parameters, output schema.
2. **Functional tests:** successful run, expected files, non-empty outputs, exit codes and timeout.
3. **Statistical tests:** synthetic known-answer data, directionality, estimates, p-values/FDR ranges, confidence intervals where relevant.
4. **Biological sanity tests:** positive/negative controls and domain-specific expectations where defensible.
5. **Reproducibility/regression tests:** fixed seed, pinned environment, numeric tolerance and comparison with the previous approved version.

Scientific tests must not overfit to one exact p-value if small numerical differences are expected. Define per-column tolerances and categorical invariants.

### 5.6 Initial validation portfolio

Prioritize these Skills:

**Wave A — core Bulk RNA-seq**
- `explore_data`
- `differential_expression`
- `normalize_expression`
- `pca` or the repository's current PCA Skill name
- `deg_heatmap`
- `enrichment_analysis`
- `gsea`

**Wave B — supporting analyses**
- `survival_analysis`
- `roc_analysis`
- `wgcna_coexpression`
- `ppi_network`

**Wave C — differentiation**
- CRISPR screen analysis
- Drug response analysis
- Mutation/CNV/MSI analysis

Before using names in code, confirm the exact directory/Skill names in the repository. Do not create duplicate Skills because of naming mismatches.

### 5.7 Differential expression scientific benchmark

Use a compact synthetic dataset with:
- Known upregulated genes.
- Known downregulated genes.
- Null genes.
- Biological replicates.
- A documented group design.
- Fixed random seed.

Validate:
- Contrast direction (`A_vs_B`) and sign convention.
- Expected up/down direction.
- FDR range and ranking behavior.
- No duplicate gene IDs unless the Skill explicitly supports them.
- Correct method compatibility with count versus normalized expression input.
- No silent switch from the requested method to another method.
- Summary counts agree with the output table.
- Volcano plot points correspond to the result table.

The benchmark should include expected invariants and tolerances, not only a frozen full CSV.

### 5.8 CLI and developer workflow

Add or extend a command consistent with current CLI patterns:

```bash
BioA --validate-skill differential_expression
BioA --validate-skill differential_expression --level L2
BioA --audit-skills --json
```

The exact command syntax must follow the existing argument parser conventions. Validation must run without an LLM key.

### 5.9 WP1 acceptance criteria

- At least the Wave A Skills have L1 tests.
- Differential expression reaches L2 with documented synthetic known-answer tests.
- Validation status is bound to Skill version and hashes.
- CI detects a changed Skill script when the validation report is stale.
- A failing scientific test blocks promotion to the corresponding validation level.
- The runtime does not present an unvalidated Skill as “validated.”
- No existing Skill contract becomes invalid because optional validation fields are absent.

---

## 6. WP2 — Visualization Intelligence Engine

### 6.1 Objective

Make visualization a first-class, independently versioned product capability.

The central rule:

> A visualization-only request must reuse an existing AnalysisResult and must not invoke the scientific Skill runner.

A new analysis run is required only when the user changes an analytical parameter or requests a new scientific computation.

### 6.2 Three separate objects

**A. AnalysisResult** — immutable scientific outputs.

Examples:
- DE result table.
- PCA coordinates and variance explained.
- Enrichment results.
- QC and metrics.

**B. VisualizationData** — a normalized, renderer-friendly view of data derived from AnalysisResult.

Examples:
- x/y values.
- category labels.
- gene labels.
- sample/group annotations.
- display-ready data subset.

VisualizationData must be traceable to an AnalysisResult and must not silently change the underlying result.

**C. VisualizationSpec** — the user's current chart intent and presentation state.

Examples:
- chart type.
- field mapping.
- color mapping.
- theme.
- labels.
- display filters.
- layout.
- renderer configuration.

### 6.3 VisualizationSpec schema

Use a versioned Pydantic model in a dedicated module, proposed path:

```text
bioa/visualization/
├── __init__.py
├── models.py
├── intent.py
├── operations.py
├── service.py
├── registry.py
├── data.py
├── validators.py
├── versioning.py
├── renderers/
│   ├── base.py
│   ├── ggplot.py
│   └── plotly.py
└── exporters.py
```

This is a proposed structure. Before adding files, inspect existing visualization-related code and reuse/refactor it where appropriate. Do not create duplicate style engines.

Example:

```json
{
  "schema_version": "bioa.visualization_spec/v1",
  "visualization_id": "viz_...",
  "analysis_result_id": "ar_...",
  "chart_type": "volcano",
  "data_ref": {
    "artifact_id": "artifact_de_table",
    "content_hash": "sha256:..."
  },
  "encoding": {
    "x": "logFC",
    "y": "-log10(padj)",
    "color": "regulation",
    "label": "gene"
  },
  "filters": {
    "display_only": {
      "min_abs_logfc": 0.0,
      "max_padj": 1.0
    }
  },
  "transforms": [],
  "style": {
    "theme": "publication",
    "palette": "custom_blue_red",
    "font_family": "sans",
    "font_size": 12,
    "show_grid": false,
    "width": 8,
    "height": 6,
    "dpi": 300
  },
  "annotations": {
    "top_n_up": 10,
    "top_n_down": 10,
    "highlight_genes": []
  },
  "renderer": {
    "preferred": "ggplot2",
    "interactive": false
  },
  "created_at": "ISO-8601"
}
```

Do not hard-code this exact set of fields into every chart. Use chart-specific validated configuration models while keeping common metadata stable.

### 6.4 Visualization operation taxonomy

Every user request must be classified into one of these operations:

| Operation | Examples | Rerun scientific Skill? |
|---|---|---|
| `STYLE_UPDATE` | color, font, theme, background, dimensions | No |
| `DISPLAY_FILTER` | show only selected genes, hide labels, restrict displayed range | No |
| `PLOT_TRANSFORM` | sort, group, aggregate for display, change axis mapping | Usually no; validate semantics |
| `ANNOTATION_UPDATE` | label genes, add threshold lines, add notes | No |
| `CHART_TYPE_CHANGE` | volcano to MA plot using same compatible result | No, if required data exists |
| `ANALYSIS_UPDATE` | change DE method, contrast, normalization, FDR cutoff used for scientific selection | Yes, if it changes the scientific result |
| `NEW_ANALYSIS` | run PCA after DE, run enrichment | Run the relevant Skill |

Important semantic rule:
- A plot-only threshold can hide points from the display but must not rewrite `padj`, `logFC` or the AnalysisResult.
- If a user says “recalculate DE using FDR < 0.01” or changes the statistical method/contrast, create a new analysis proposal and require the normal confirmation workflow.
- If the wording is ambiguous between display filtering and scientific filtering, ask one clarifying question.

### 6.5 Intent parser contract

The LLM may return a structured intent, but the server must validate it against the current chart type, available columns, and allowed operations.

Example:

```json
{
  "schema_version": "bioa.visualization_intent/v1",
  "operation": "STYLE_UPDATE",
  "target_visualization_id": "viz_...",
  "patch": {
    "style.palette": "custom_blue_red",
    "style.show_grid": false
  },
  "confidence": 0.94,
  "needs_clarification": false,
  "clarification_question": null
}
```

Rules:
- The LLM proposes a patch; deterministic code validates and applies it.
- Reject unknown paths and unsupported values.
- Never allow arbitrary Python/R code in a visualization patch.
- Never let a visualization patch change AnalysisResult parameters.
- Keep the previous valid spec if validation fails.
- Record the original user message and normalized operation for audit.

### 6.6 Visualization data adapters

Create chart adapters that transform declared artifacts into renderer-ready data. Initial adapters:

1. `volcano`: `gene`, `logFC`, `pvalue`, `padj`.
2. `pca`: sample coordinates, group, PC1/PC2 and variance explained.
3. `heatmap`: expression matrix or declared matrix artifact, sample annotations and feature identifiers.
4. `enrichment_dotplot`: term, gene count, enrichment score and adjusted p-value.

The adapter must:
- Validate required columns.
- Validate numeric ranges and missing values.
- Apply display filters to an in-memory or cached view, never overwrite the source artifact.
- Record adapter version.
- Return clear blockers if the source result lacks required fields.

### 6.7 Renderer strategy

Use a hybrid renderer strategy:

**ggplot2**
- Publication-quality static figures.
- Existing R-based Skills and styles.
- PNG, SVG and PDF export.
- Preserve existing plot styling where possible.

**Plotly**
- Interactive exploration where it materially helps: hover, zoom, selection and interactive filtering.
- Do not require Plotly for every static chart.
- Keep Plotly an optional dependency/profile until its installation footprint and deployment behavior are verified.

The renderer is an implementation detail. VisualizationSpec must not encode renderer-specific internals unless under a namespaced renderer configuration.

### 6.8 Visualization persistence and versioning

Recommended persistence model:

- `visualizations`: identity, project, AnalysisResult reference, chart type, current version ID, timestamps.
- `visualization_versions`: immutable spec JSON, parent version, operation, user request, renderer metadata, output artifact references and creation time.

If current Artifact/Provenance models can represent these safely, document why reuse is preferable. Avoid two sources of truth.

Version behavior:
- Every accepted patch creates a new version.
- Invalid patches create no version.
- Undo means selecting a previous version, not mutating history.
- “Reset style” creates a new version based on defaults.
- A visualization must remain linked to the exact AnalysisResult it uses.
- If the source artifact changes, the visualization is stale and must be regenerated or explicitly rebound.

### 6.9 Initial visualization MVP

Implement in this order:

**MVP-1**
- Volcano plot: style, labels, threshold lines, display filters, export.
- PCA scatter: color by group, labels, axis/variance display, export.
- Enrichment dot plot: ordering, top N, color/size encoding, export.

**MVP-2**
- Heatmap: row scaling mode only when scientifically declared, clustering options, annotation bars, label controls.
- MA plot.
- GSEA enrichment curve.

Avoid expanding to all chart types before these three are reliable.

### 6.10 TUI interaction

Keep the existing TUI interaction model. Add clear result controls through existing widgets and message flow rather than introducing a separate frontend.

A good conversation:

```text
User: 做差异分析并画火山图。
BioA: [analysis proposal]
User: 确认执行。
BioA: 分析完成。AnalysisResult: ar_123
      Visualization: viz_001 v1

User: 上调红色，下调蓝色，其他灰色。
BioA: 已将图表更新为 v2。未重新运行差异分析。

User: 标注 TOP 10 上调和 TOP 10 下调基因。
BioA: 已更新为 v3。仍使用 ar_123。

User: FDR 阈值改成 0.01 并重新计算。
BioA: 这是分析参数变更，将创建新的分析方案。请确认后执行。
```

The TUI must communicate whether a turn:
- updated a chart only;
- created a new visualization;
- reused an existing result;
- created a new scientific analysis run.

### 6.11 WP2 acceptance criteria

- A style update creates a new VisualizationSpec version and does not create a new analysis run.
- A display filter does not modify source CSV/JSON artifacts.
- A chart can be regenerated from AnalysisResult + VisualizationSpec.
- Unsupported fields/operations are rejected safely.
- At least Volcano, PCA and enrichment dot plot work end-to-end.
- Existing `style` natural-language interactions continue to work.
- The UI explicitly says when no scientific rerun occurred.
- Visualization history can be listed and restored.
- Exported figure metadata includes source AnalysisResult ID and VisualizationSpec version.

---

## 7. WP3 — Data Understanding Engine

### 7.1 Objective

Promote the existing DataProfiler, DatasetSpec, DataAdapter and DataInterviewer into a unified, evidence-backed Data Understanding Engine. This is an evolution of current code, not a second parallel data pipeline.

### 7.2 Data understanding stages

```text
File discovery
  -> deterministic file inspection
  -> candidate role/profile generation
  -> evidence aggregation
  -> DatasetSpec update
  -> ambiguity and semantic risk assessment
  -> user interview when required
  -> deterministic adaptation proposal
  -> user confirmation for semantic transformations
  -> normalized immutable input snapshot
  -> Skill preflight
```

### 7.3 Evidence model

For every important field, store:

```json
{
  "field": "expression_scale",
  "value": "counts",
  "status": "system_inferred",
  "confidence": 0.72,
  "evidence": [
    {
      "type": "numeric_pattern",
      "description": "Most values are non-negative integers",
      "strength": "supporting"
    }
  ],
  "requires_confirmation": true
}
```

Suggested field statuses should remain compatible with current DatasetSpec statuses:
- `user_provided`
- `system_inferred`
- `user_confirmed`
- `undetermined`

Confidence is supporting metadata, not a replacement for status.

### 7.4 Deterministic facts vs inferred semantics

Deterministic observations:
- File extension, encoding, delimiter.
- Row/column count.
- Column names.
- Duplicate IDs.
- Missing-value count.
- Numeric ranges.
- Matrix orientation evidence.
- Sample ID matches.
- Available metadata fields.

Inferred semantics:
- Counts vs TPM/FPKM/logCPM.
- Gene identifier type when ambiguous.
- Assay type.
- Experimental design.
- Group meaning.
- Batch/covariate meaning.

Never treat “integer-like” as proof that a matrix is raw counts. Never infer the experimental design solely from filenames. Critical ambiguous semantics must be confirmed before confirmatory analysis.

### 7.5 Dataset Profile report

Generate a compact user-readable profile:

```text
Dataset: ds_...
Candidate assay: Bulk RNA-seq
Files:
  expression.csv: 18,432 features x 56 samples
  metadata.csv: 56 rows x 5 columns

Observed:
  feature ID column: gene_id
  sample ID column: sample
  group-like column: condition
  batch-like column: batch
  duplicate feature IDs: 0
  missing expression values: 0

Inferred:
  expression scale: counts-like (confidence 0.72)
  species: Human (confidence 0.81)

Needs confirmation:
  Is this raw count data?
  Which column defines the primary comparison?

Warnings:
  2 sample IDs do not match between files.
```

Do not show fake precision. Confidence values should be calibrated or omitted until there is a defensible calibration method. It is acceptable to use qualitative evidence strength initially.

### 7.6 Interview policy

Ask one essential question at a time. Prioritize:
1. Which file is the expression/count matrix?
2. Which file/column defines sample metadata and group?
3. What is the expression scale?
4. What is the experimental design/contrast?
5. Are batch/covariates relevant to this analysis?

Do not ask questions already answered by explicit user input or reliable existing project context. Do not ask about irrelevant fields for the selected Skill.

### 7.7 DataUnderstandingResult

Proposed object:

```json
{
  "schema_version": "bioa.data_understanding/v1",
  "dataset_id": "ds_...",
  "files": [],
  "observations": {},
  "fields": {},
  "candidate_profiles": [],
  "quality_report": {},
  "adaptation_proposals": [],
  "required_confirmations": [],
  "created_at": "ISO-8601"
}
```

Persist a snapshot or content hash in the run manifest so later dataset changes do not silently alter the meaning of an old run.

### 7.8 WP3 acceptance criteria

- Existing data profiles and adapters remain the source of truth.
- Every inferred critical field has evidence and a status.
- Ambiguous expression scale blocks confirmatory DE until confirmed or explicitly run under a permitted exploratory policy.
- Data transformations remain deterministic and recorded.
- Original user files remain read-only.
- Existing sample/group selection tests pass.
- A dataset profile can be shown without an LLM API key.
- The same files produce the same deterministic observations.

---

## 8. WP4 — Agent integration and task lifecycle

### 8.1 Separate scientific tasks from visualization tasks

The current task state model should be extended carefully. Do not overload a single task record to represent both a scientific execution and every chart adjustment.

Suggested task categories:

```text
SCIENTIFIC_ANALYSIS
VISUALIZATION_CREATE
VISUALIZATION_UPDATE
RESULT_INTERPRETATION
DATA_INSPECTION
```

Suggested lifecycle:

```text
CREATED
  -> UNDERSTANDING
  -> DATA_DISCOVERY
  -> CLARIFICATION
  -> PLANNING
  -> AWAITING_APPROVAL
  -> EXECUTING
  -> QC
  -> COMPLETED

Any active state -> FAILED / CANCELLED
COMPLETED scientific analysis -> EXPLORING
EXPLORING -> VISUALIZATION_UPDATE (no scientific rerun)
EXPLORING -> PLANNING (when a new analysis is requested)
```

Map these to existing enums and database fields with backward-compatible migration. Do not rename current task states unless all persisted state readers and tests are updated.

### 8.2 Routing precedence

A new user message should be classified in this order:

1. Explicit slash command / CLI control.
2. Cancel/approval response for a pending proposal.
3. Visualization refinement targeting the current visualization.
4. Result question about an existing AnalysisResult.
5. New analysis request.
6. General help or Skill documentation.

This avoids a common bug: “change the chart color” accidentally becoming a new scientific analysis request.

### 8.3 Context rules

- The latest AnalysisResult is not necessarily the correct target; use explicit target IDs or a deterministic “current visualization” context.
- A visualization must reference one exact AnalysisResult.
- Do not silently inherit inputs from an unrelated Skill run.
- A new analysis task must create a new proposal and retain existing approval behavior.
- User confirmation applies to the exact proposal revision/hash. If parameters or inputs change after confirmation, approval becomes invalid and must be requested again.

### 8.4 LLM failure behavior

- If LLM parsing fails, use existing deterministic rules where safe.
- If a visualization operation cannot be classified confidently, ask a clarifying question.
- Do not fall back from an ambiguous analysis change to a visualization-only change.
- LLM output must be schema-validated.
- Store provider/model and normalized intent for audit, but never rely on the model to validate scientific correctness.

---

## 9. Security, privacy and execution safety

BioA runs executable Skills and handles potentially sensitive biomedical data. Security is part of product correctness.

### 9.1 Skill trust

For built-in Skills:
- Treat repository code as trusted only after code review and CI.
- Bind validation evidence to exact code/contract hashes.

For community Skills:
- Show repository, revision, declared dependencies and file permissions before installation.
- Pin to a commit or immutable revision; do not install moving branches silently.
- Run contract and capability audits.
- Do not auto-promote community Skills to a validated level.
- Provide an explicit trust warning before executing third-party code.

### 9.2 Process execution

- Use argument arrays, not shell string concatenation.
- Apply timeouts and capture exit code/stdout/stderr.
- Restrict working directories to the project/run workspace and explicitly permitted inputs.
- Do not let user-controlled strings become shell commands.
- Keep secrets out of manifests, logs, prompts and artifacts.
- Avoid unrestricted network access for Skills unless explicitly declared and approved.
- Preserve current environment manager behavior unless tests justify changes.

### 9.3 Biomedical data privacy

- Do not upload user data to an LLM by default.
- Send only the minimum metadata required for intent planning.
- Warn before sending potentially identifying column values or clinical records to a cloud model.
- Redact secrets and sensitive values from logs.
- Support local-only LLM configuration where current provider architecture permits.
- Do not claim regulatory compliance without an actual compliance program and audit.

---

## 10. Testing strategy

### 10.1 Test pyramid

```text
                 E2E / TUI Pilot
             Agent + Data + Skill + Viz
           Integration tests (SQLite, R)
        Unit tests (schemas, routing, transforms)
    Static checks / contract audit / lint / type checks
```

### 10.2 Required test suites

**Existing suites — must remain green**
- Skill contract and capability audits.
- Data profiling and adaptation.
- Sample/group selection.
- Agent planning and project chat.
- Execution, manifest and replay.
- TUI widgets, scrolling, copy/paste and shell mode.
- Existing DE benchmark.

**New WP1**
- Golden synthetic DE dataset.
- Skill validation report hash invalidation.
- Numeric tolerance comparison.
- Validation-level promotion and downgrade.

**New WP2**
- Intent schema validation.
- Operation classification.
- Spec patch allowlist.
- Version history and restore.
- No analysis-run creation for style updates.
- No source artifact mutation for display filters.
- Renderer smoke tests for volcano/PCA/enrichment.
- Export metadata/provenance.

**New WP3**
- Evidence/status handling.
- Critical-field confirmation.
- Repeatable deterministic profiling.
- DataUnderstandingResult serialization.
- No LLM requirement for deterministic observations.

**New WP4**
- Full user flow: discover -> interview -> proposal -> approve -> run -> visualize -> refine -> restore.
- Ambiguous request asks clarification.
- Analysis parameter update creates a new proposal.
- Visualization update reuses the same AnalysisResult.
- Existing CLI/TUI regression tests.

### 10.3 Critical invariant tests

These invariants must be tested directly:

1. A `STYLE_UPDATE` does not call the R Skill runner.
2. A `DISPLAY_FILTER` does not modify the source result artifact.
3. A visualization version always points to one AnalysisResult ID.
4. A new analysis parameter set creates a new run ID.
5. An unconfirmed critical DatasetSpec field cannot enter a confirmatory analysis.
6. A changed Skill hash invalidates stale validation evidence.
7. A failed output contract never produces a successful AnalysisResult.
8. Replaying an old run does not read mutable current input files.
9. Approval of a proposal is invalidated when its inputs/parameters change.
10. The TUI can scroll history while new messages stream without forced scroll-to-bottom.

### 10.4 CI expectations

CI should run:
- Python unit tests.
- Contract audit.
- Skill validation metadata/hash audit.
- Static JSON/YAML schema validation.
- Lightweight R tests when the required R profile is available.
- Full scientific benchmark in a pinned environment or a scheduled/manual CI job if too expensive.

Do not make the default CI depend on downloading large public datasets.

---

## 11. Implementation order and milestones

The sequence below is a dependency-aware plan. Estimates are planning ranges, not commitments.

### Milestone 0 — Baseline and design lock

**Goal:** Know what exists and freeze interfaces before code changes.

Tasks:
- Run baseline tests and doctor/audit.
- Inspect actual DB schema and migration mechanism.
- Inspect current `metadata.json` and style refinement flow.
- Identify exact Skill names for Wave A.
- Write ADRs and architecture diagram.
- Add compatibility fixtures.

Exit criteria:
- Baseline report committed.
- No unresolved question about where AnalysisResult and VisualizationSpec are persisted.
- No duplicate DataProfiler/DataAdapter implementation planned.

### Milestone 1 — WP1 foundation

**Goal:** Add validation evidence without breaking existing Skills.

Tasks:
- Define validation report schema/model.
- Add Skill hash calculation.
- Add validation report loader and stale-report detection.
- Add test harness for Skill fixtures.
- Implement synthetic DE benchmark.
- Validate Wave A Skill contracts and functional behavior.
- Add CLI audit/report output.

Exit criteria:
- Differential expression L2.
- Wave A at least L1 or explicitly marked not yet validated.
- Skill audit remains backward compatible.

### Milestone 2 — WP2 Visualization MVP

**Goal:** Make chart updates independent from analysis execution.

Tasks:
- Define VisualizationSpec and intent models.
- Add operation classifier and deterministic patch validator.
- Add AnalysisResult compatibility adapter for current outputs.
- Add volcano adapter and renderer.
- Add visualization persistence/version history.
- Integrate existing style parser.
- Add PCA and enrichment adapters.
- Add TUI response wording and history commands.

Exit criteria:
- Volcano/PCA/enrichment dot plot work.
- Style update does not rerun analysis.
- Visualization version can be restored.

### Milestone 3 — WP3 Data Understanding

**Goal:** Unify data evidence and interview behavior.

Tasks:
- Define DataUnderstandingResult.
- Extend current profiler outputs with evidence/status.
- Connect to existing DatasetSpec.
- Add critical-field confirmation policy.
- Add profile display in proposal and `/data` or equivalent existing command.
- Persist dataset snapshot hash in manifest.

Exit criteria:
- Deterministic profile available without LLM.
- Critical ambiguous semantics are not silently accepted.
- Existing adaptation and sample selection remain unchanged.

### Milestone 4 — Integration and Beta

**Goal:** Deliver one polished end-to-end scientific workflow.

Tasks:
- Integrate routing precedence and task categories.
- Run full regression suite.
- Benchmark TUI responsiveness and visualization rendering.
- Document installation and troubleshooting.
- Prepare demo dataset and reproducible demo script.
- Collect feedback from 5–10 external bioinformatics users.

Exit criteria:
- One complete Bulk RNA-seq workflow is robust.
- No known P0 scientific correctness or data-loss bug.
- Users can perform chart refinements without rerunning analysis.
- Release notes and limitations are explicit.

---

## 12. Work breakdown for Claude Code

Claude Code must work in small, reviewable increments. Do not ask it to implement all four work packages in one prompt.

### 12.1 Global instruction

Use this instruction at the start of every implementation session:

```text
You are implementing BioA 2.0 in the existing repository.

First inspect the actual code and tests. This specification describes the target,
but the repository is the source of truth for current implementation details.

Rules:
1. Do not rewrite the application.
2. Preserve existing TUI, CLI, Skill contracts, R execution and replay behavior.
3. Do not duplicate existing DataProfiler, DataAdapter, style parser or persistence.
4. LLMs must never generate or modify scientific analysis code.
5. Every schema must be versioned and backward compatible.
6. Add tests before or alongside implementation.
7. Do not silently change data semantics.
8. Visualization-only changes must not invoke the scientific Skill runner.
9. Run focused tests after each change and the full relevant suite before completion.
10. Report files changed, tests run, results, known limitations and recommended next task.
11. Do not claim tests passed unless they were actually executed.
12. Stop and ask for a design decision if the existing architecture materially conflicts
    with this specification; do not invent a second source of truth.
```

### 12.2 Session A — Baseline audit

```text
Task: perform a read-only BioA 2.0 baseline audit.

Inspect:
- repository structure;
- current DB models and schema migration behavior;
- current run manifest and replay implementation;
- current visualization metadata/style refinement flow;
- existing Skill validation and benchmark tests;
- exact names of the priority Skills.

Run the existing test/audit commands where possible.
Do not change production code.

Deliver:
1. docs/engineering/BIOA_2_BASELINE.md
2. a gap table mapping this specification to existing files;
3. proposed ADRs and any conflicts;
4. exact focused test commands for each work package.

Stop after the audit.
```

### 12.3 Session B — WP0 architecture contracts

```text
Task: implement WP0 only.

Create the architecture and compatibility documents.
Inspect actual persistence before choosing tables.
Define typed models/protocols for AnalysisResult and VisualizationSpec only if
they can be introduced without duplicating existing models.
Add schema-version and compatibility tests.

Do not implement renderers or change the user-facing workflow yet.
Run focused tests and report.
```

### 12.4 Session C — WP1 validation

```text
Task: implement the Scientific Validation Framework foundation.

Start with differential_expression and one compact synthetic known-answer dataset.
Add validation report schema, Skill package hash binding, stale validation detection,
functional/statistical tests and a developer-facing validation command.

Do not label a Skill L2 unless the scientific tests actually pass.
Do not alter the analysis algorithm merely to satisfy an expected result.
If a mismatch is found, report the scientific discrepancy and evidence.
```

### 12.5 Session D — WP2 Visualization MVP

```text
Task: implement Visualization Intelligence MVP.

First trace the existing style refinement and metadata.json path. Reuse it.
Introduce versioned VisualizationSpec and structured visualization operations.
Implement volcano first, then PCA and enrichment dot plot.

Prove with tests that:
- style updates do not invoke the R Skill runner;
- display filters do not mutate source artifacts;
- each visualization version references an AnalysisResult;
- the chart can be regenerated from the saved spec.

Keep TUI changes minimal and compatible.
```

### 12.6 Session E — WP3 Data Understanding

```text
Task: evolve existing DataProfiler/DatasetSpec/DataAdapter/DataInterviewer into
an evidence-backed Data Understanding Engine.

Do not create a parallel data profiling pipeline.
Add evidence and confirmation metadata with backward compatibility.
Critical ambiguous fields must block confirmatory analysis until resolved.
Keep deterministic observations independent of LLM availability.
Test old DatasetSpec payloads and existing data adaptation/sample selection.
```

### 12.7 Session F — WP4 integration

```text
Task: integrate the new capabilities end-to-end.

Implement routing precedence for visualization refinement vs new analysis.
Keep scientific tasks separate from visualization updates.
Add full-flow tests and TUI messaging that explicitly states whether analysis was rerun.
Run all existing regression tests, Skill audit and DE benchmark.
Do not add new Skills in this session.
```

---

## 13. Definition of Done

A work package is not complete because code was written. It is complete only when:

- The intended behavior is documented.
- New public/internal contracts are versioned.
- Unit and integration tests exist.
- Existing behavior is regression-tested.
- Errors are actionable and do not silently fall back to unsafe behavior.
- Provenance is persisted where relevant.
- TUI/CLI wording accurately describes what happened.
- No source data or historical result was silently modified.
- The implementation report lists actual commands and outcomes.

### 13.1 BioA 2.0 Beta release gate

**Scientific reliability**
- Differential expression has L2 evidence.
- Every shipped Skill exposes its actual validation status.
- No known critical statistical correctness issue remains.

**Visualization**
- Volcano, PCA and enrichment dot plot supported.
- Multi-turn chart refinement works.
- Chart-only requests do not rerun scientific computation.
- Visualization history and export work.

**Data**
- Data profile is evidence-backed.
- Critical ambiguity is surfaced and confirmed.
- Original inputs remain read-only.

**Reproducibility**
- AnalysisResult and manifest are linked.
- Skill and input hashes are recorded.
- Replay remains compatible.
- Visualization can be regenerated from a stored spec.

**Product**
- Existing TUI/CLI works.
- Main Bulk RNA-seq demo is smooth.
- Error messages are understandable.
- Documentation and limitations are available.

---

## 14. Product demo acceptance scenario

Use one fixed, redistributable or synthetic Bulk RNA-seq dataset.

1. User starts BioA in the dataset directory.
2. User asks: “帮我检查数据并比较 Tumor 和 Normal 的差异表达。”
3. BioA profiles files and reports observed facts and unresolved semantics.
4. BioA asks only the necessary clarification questions.
5. BioA creates a proposal showing inputs, contrast, method, thresholds, warnings and Skill validation status.
6. User confirms.
7. BioA executes the fixed Skill and stores AnalysisResult, QC, manifest and artifacts.
8. BioA displays a volcano plot.
9. User says: “上调红色，下调蓝色，其他灰色。”
10. BioA creates VisualizationSpec v2; no new analysis run is created.
11. User says: “标注 TOP 10 上调和 TOP 10 下调基因。”
12. BioA creates VisualizationSpec v3; still references the same AnalysisResult.
13. User says: “FDR 阈值改成 0.01，重新计算。”
14. BioA recognizes an analysis change, creates a new proposal and waits for confirmation.
15. After confirmation, BioA creates a new run and a new AnalysisResult.
16. The user can inspect the two runs and compare results.

This scenario is the primary product acceptance test for BioA 2.0.

---

## 15. Risks and decisions that must remain explicit

| Risk | Mitigation |
|---|---|
| Existing style code duplicates new visualization logic | Refactor behind an adapter; do not build a second style system |
| Database changes break old projects | Additive migration and pre-upgrade DB fixture tests |
| LLM confuses display filtering with statistical filtering | Operation taxonomy, confidence threshold and clarification |
| Skill “validation” becomes a marketing label without evidence | Hash-bound validation reports and level-specific criteria |
| Data profiler overstates inferred semantics | Evidence/status separation and confirmation gates |
| Plotly dependency increases install burden | Optional renderer and static ggplot2 fallback |
| More abstractions slow current TUI | Keep UI thin; benchmark before/after |
| Community Skill executes unsafe code | Pin revisions, trust warnings, restricted execution |
| Reproduction differs across environments | Record environment and use numerical tolerances; do not overclaim bitwise identity |

### 15.1 Decisions for implementation, not discussion

Unless repository inspection reveals a concrete conflict, use these defaults:

1. Keep the modular monolith; no microservices.
2. Keep R as the primary scientific analysis runtime for existing Skills.
3. Keep Python as orchestration, validation, data adaptation and visualization coordination.
4. Keep ggplot2 as the static publication renderer.
5. Add Plotly only as an optional interactive renderer.
6. Keep SQLite for the current single-user/local-first product.
7. Use additive migrations and versioned JSON schemas.
8. Make AnalysisResult immutable.
9. Make VisualizationSpec versioned and independently persisted.
10. Make Data Understanding evidence-backed and deterministic wherever possible.

---

## 16. First implementation sprint: exact task list

Start with this order. Do not skip ahead to chart rendering before the baseline and contracts are understood.

### Sprint 1A — Audit (no production code changes)
- [ ] Run test baseline.
- [ ] Run `BioA --doctor`.
- [ ] Run `BioA --audit-skills --json`.
- [ ] Inspect DB schema and migrations.
- [ ] Trace current `metadata.json` creation and style refinement.
- [ ] Identify exact Wave A Skill names.
- [ ] Create baseline report.

### Sprint 1B — Contract and compatibility
- [ ] Decide AnalysisResult persistence strategy.
- [ ] Decide VisualizationSpec persistence strategy.
- [ ] Add schema-versioned models.
- [ ] Add compatibility reader for old visualization metadata.
- [ ] Add database migration tests if schema changes are required.
- [ ] Add architecture ADRs.

### Sprint 1C — Scientific validation foundation
- [ ] Add Skill package hash utility.
- [ ] Add validation report schema.
- [ ] Add stale validation report detection.
- [ ] Add synthetic DE fixture.
- [ ] Add DE known-answer test.
- [ ] Add validation CLI/report output.

### Sprint 1D — Visualization MVP design
- [ ] Define operation taxonomy and schemas.
- [ ] Define patch allowlist.
- [ ] Define source artifact adapter for DE result.
- [ ] Add invariant test: style change does not call runner.
- [ ] Implement Volcano v1 only after the test is in place.

**Sprint 1 exit condition:** the repository has a tested architecture foundation, hash-bound Skill validation evidence, and a proven no-rerun invariant for visualization-only operations. Do not measure progress by the number of new files or chart types.

---

## Appendix A — Suggested documentation files

```text
docs/
└── engineering/
    ├── BIOA_2_BASELINE.md
    ├── BIOA_2_ARCHITECTURE.md
    ├── BIOA_2_IMPLEMENTATION_SPEC.md
    ├── ADR-001-analysis-result-immutability.md
    ├── ADR-002-visualization-separation.md
    ├── ADR-003-db-migration.md
    ├── ADR-004-renderer-strategy.md
    └── ADR-005-skill-validation-levels.md
```

## Appendix B — Naming and semantics

Use consistent terms in code, docs and UI:

| Term | Meaning |
|---|---|
| Dataset | User's logical scientific dataset and its source files |
| DatasetSpec | Structured description of data semantics and evidence |
| DataUnderstandingResult | One profiling/interview result for a dataset snapshot |
| Skill | Versioned scientific analysis package |
| Task | User-requested unit of work |
| Run | One concrete execution attempt |
| AnalysisResult | Immutable scientific result produced by a successful run |
| Artifact | A file or structured output produced by a run or renderer |
| Visualization | A chart identity linked to one AnalysisResult |
| VisualizationSpec | Versioned declarative description of a chart |
| VisualizationVersion | One immutable revision of a VisualizationSpec |
| Replay | Inspect/verify an archived run |
| Reproduction | Re-execute an archived run from pinned inputs and environment |

Avoid using “result”, “run”, “task”, “artifact” and “visualization” interchangeably.

---

**End of specification.**
