# BioA 2.0 Beta Sprint Log

**Sprint window:** 2026-12-31 00:12 CST → 2026-12-31 10:12 CST (10 hours, max)
**Branch:** `feature/bioa-2.0`
**Working principle:** End-to-end DE workflow first; reuse existing validated Skills and WP2 visualization services; no real `data/bioa.db` or real user data modifications; no scientific algorithm or AnalysisResult schema changes; no R execution for display-only visualization updates.

## Milestone 0 — Baseline & C2 completion (00:12 CST)

- Baseline HEAD: `5ea0fe4` (`docs(bioa-2.0): record WP2-C2 controller verification results`) on `feature/bioa-2.0`.
- WP0/WP1/WP2-A/WP2-B/WP2-C1/WP2-C2 implemented, reviewed, and committed earlier in this session.
- WP2-C2 final close-out:
  - Final whole-branch review (`5cdc24d..062e976`, opus): With fixes — Critical PCA zero-variance power-iteration defect; Important duplicate CSV-only service table reader lacking XLSX.
  - Final fix wave: `9958e3a` deterministic symmetric Jacobi PCA eigen computation + shared xlsx-capable table reader; `ae8ff2b` docs.
  - Scoped re-review (`062e976..ae8ff2b`, opus): all findings addressed, no new Critical/Important.
  - Controller isolated sanitized verification at `ae8ff2b`: focused 244 passed (11.71s); `tests/test_phase5_step3_execution.py` 10 passed (11.93s); audit-skills 27 skills/0 errors/0 warnings; benchmark 8/8; full suite 97 files split 51+46: Group A 564 passed / 1 failed (15:40), Group B 428 passed / 8 failed (16:46) = **992 passed / 9 failed**, all 9 known local Windows R/UNC GEO/TCGA environment failures; no new regressions.
  - `benchmarks/reports/` not left in repo; real `data/bioa.db` untouched.
- C2 SDD workspace deleted after review clean and docs/verification recorded.
- Rulings carried into Beta record:
  1. Preserve pre-existing `PCARenderer` math (Task 3 ruling) — later superseded by final-review ruling below.
  2. Final-review ruling: fix deterministic PCA eigen computation and tests/docs rather than ship degenerate zero-variance PCA — spec §5.3.2/§5.3.7 require variance/coordinates; display-renderer computation only, no AnalysisResult/scientific-pipeline changes. Cost if wrong: legacy PCA renderer numeric output changes from degenerate zeros to real PCA (desired).
- WP2-C3 (enrichment dot plot) and WP2-D (agent/TUI/history/restore/export integration) not yet implemented. WP3 data understanding and WP4 integration/Beta remain planned.

## Reconnaissance (complete, 00:16 CST)

### DE end-to-end workflow
- Existing validated DE skill (`differential_expression`, L2) already runs via CLI/TUI/chat proposal→confirm→execution→AnalysisResult save. `tests/test_de_skill_e2e.py`, `tests/test_service_flow.py`, `tests/test_cli_bioa.py` exercise real skill.
- Gaps: chat does not auto-show volcano; WP2 visualization service has no production callers; `/view` only supports raster, not SVG; validation status not surfaced/enforced in chat/execution; explicit group confirmation is only generic plan approval when a group file is supplied; result message doesn't carry visualization IDs/version.

### WP3 data understanding
- Strong existing base: `DataProfiler` (`ProfileResult`, numeric scale evidence, warnings), `DatasetSpec` (`FieldStatus`, `requires_confirmation`), `DataInterviewer` (design/scale questions), `dataset_flow.build_dataset_flow`, `group_table.rank_group_columns`, `preflight` alignment/diagnostics, chat `data_interview` persistence/resume.
- Gaps: no unified `DataUnderstandingResult` (`bioa.data_understanding/v1`) with file_id/file_type/dimensions/column_profiles/confidence HIGH-MEDIUM-LOW/structured evidence/candidates/required_user_confirmations; profiler discards per-column profiles; group table auto-pick not persisted as explicit candidate evidence; proposal display lacks data-understanding/confirmation summary; understanding not persisted with DatasetSpec; validation not wired at proposal boundary; chat scale inference can label small integers `counts` while profiler treats them ambiguous.

### WP2-D conversation/TUI integration
- WP2 domain complete for volcano/PCA: deterministic intent parser, service create/apply-intent/restore, export, versioning, errors; zero production callers. `project_chat._apply_style_refinement`/legacy `apply_presentation_update` still handles style only; threshold cutoffs still legacy presentation params.
- `services.send_message` → `handle_project_chat`; `ProjectChatResult` supports question/result/artifacts/execution; TUI/classic render payload image descriptor; project memory uses `project_contexts` JSON (`upsert_project_field`), no `latest_visualization` yet; no pending visualization clarification namespace; no `/viz` command.
- Gap: add `bioa/agent/visualization_flow.py` and one early hook in `_handle_project_chat_impl` before planning/legacy style route; target resolution + create/apply/restore/list/export + pending clarification + no-R guarantee; auto-create volcano after DE and attach result image; minimal memory/artifact dual-write; prompt/response includes `AnalysisResult: ... / Visualization: ... vN` and “未重新运行分析”.

### Beta sprint backlog (prioritized)

- **P0 / B1 (WP2-D core):** new `bioa/agent/visualization_flow.py` + minimal hook in `project_chat.py`; route style/highlight/topN/display filter/reference line/restore/list/export for existing visualizations; create volcano from saved DE result; pending ambiguity clarification; analysis recalculation returns to normal proposal flow; no R; `latest_visualization` memory; response/artifacts IDs/version/paths; tests with temp DB/output.
- **P0 / B2 (WP3 practical understanding):** new `bioa/data/understanding.py` `DataUnderstandingResult` built deterministically from ProfileResult/DatasetSpec/group candidate evidence; enrich `ProfileResult`/understanding with column profiles/dimensions; confidence levels + structured evidence + warnings + required confirmations; persist `datasets/<dataset_id>.understanding.json` and surface compact summary/hash in dataset_flow/proposal data; keep existing dataset/group tests green.
- **P0 / B3 (WP4 integration):** hook B1/B2 into chat flow; auto-create Volcano v1 after successful DE and attach existing volcano PNG to result message; show DataUnderstanding summary/required confirmations in proposal; end-to-end tests Scenario A (confirm groups → real DE → AnalysisResult → Volcano shown) and Scenario B (style/filter/highlight/restore/export without R/source mutation); TUI/classic feedback paths.
- **P1 (if time):** WP2-C3 enrichment dotplot basic adapter/renderer/service+tests; `/viz history|restore|export` slash command; compatibility dual-write DB artifacts/provenance/metadata beyond memory/result artifacts.
- **P2 / deferred:** exhaustive legacy threshold cleanup beyond routed migrated charts, broad skill coverage, complex design inference, web frontend.

### Execution method
- Sequential focused subagent tasks with TDD and file-scope ownership; controller runs targeted regressions after each; final stabilization runs focused, audit, benchmark, full suite split in isolated sanitized env and records actual evidence; update sprint log after each milestone.

## Milestone 1 — B1 WP2-D core + B2 WP3 understanding (00:37 CST)

- **B1 (commit `2a7bd84`, fix `5adc37a`)**: new `bioa/agent/visualization_flow.py` (1819+ lines) + minimal hook in `project_chat._handle_project_chat_impl`; deterministic create volcano from saved result, immutable style/filter/annotation/top-N updates, restore previous/list versions/export SVG, pending threshold clarification, target resolution/ownership, `latest_visualization` memory, AnalysisResult/Visualization IDs/version + “未重新运行分析”, no R/SkillExecutor; parser extended for required EN/ZH display-filter/export/top-N phrases. Tests `tests/test_wp2_agent_flow.py` + parser additions.
  - B1 review: 1 Critical (`导出 SVG`/`export SVG` phrase) + 3 Important (missing `execution["ok"]` causing false TUI/CLI failure; pending clarification over-capturing pending proposal confirmations/new requests; mixed style+annotation clarification losing original request) → fixed in `5adc37a` with parser/flow/send_message tests; scoped re-review in progress.
- **B2 (commit `a768aa8`)**: new `bioa/data/understanding.py` `DataUnderstandingResult` (`bioa.data_understanding/v1`: files/column_profiles/inferred data/expression types, HIGH/MEDIUM/LOW confidence + evidence, candidate gene/sample/group columns, warnings, required confirmations) + `DataProfiler.column_profiles` + `dataset_flow` persistence `datasets/<id>.understanding.json`; tests `tests/test_data_understanding.py`.
  - B2 review: 3 Important (uninspected optional files reported 0×0; single-level group column falsely HIGH confidence/no confirmation; understanding build/save failure handling) → fix in progress; scoped re-review next.
- Next: B3 WP4 end-to-end integration (DE auto-Volcano + PNG preview, legacy style compatibility dual-write, DataUnderstanding proposal/group confirmation UX, Scenario A/B tests).

## Milestone 2 — B3 WP4 end-to-end integration approved (01:15 CST)

- **B3 commits**: `a0146c7` initial integration, `088df7b` group-confirmation/provenance hardening, `5d9c3b4` attachment design-metadata preservation/sample-set verification.
- Implemented:
  - DE auto-create Volcano v1 after successful validated DE AnalysisResult save (idempotent, pure Python, no R; failures warn and never fail DE), `latest_visualization` update, existing DE `volcano.png` attached as terminal image descriptor (`TurnResult.image`), artifacts list unchanged, assistant includes `AnalysisResult:`/`Visualization: ... v1`.
  - Legacy DE style/highlight compatibility projection: WP2-D returns `skill=differential_expression`, `execution.rerendered=True`, `analysis_rerun=False`, same `run_id`, legacy `params`/`summary` style+highlight projection, assistant includes `未重新运行统计分析`, display-only dual-write to `summary:<skill>`/`params`/`param:*`/`latest_presentation` without changing `latest_run` or scientific counts/source/AnalysisResult; `visualize_de` legacy path preserved. Combined style+highlight creates one immutable version.
  - DataUnderstanding integration: `data_understanding:<skill>`/`<dataset_id>` + task-scoped context, path/hash, compact proposal section with type/expression confidence/evidence/candidate columns/group preview/explicit `确认本方案将同时确认样本分组...未重新推断分组`; group confirmation audit record; missing-group question + strict mapping/attachment validation (duplicates, partial coverage, unknown samples, empty counts enumeration rejected; valid attachment bytes+metadata columns preserved; sample-set verification); execution manifest/provenance includes dataset/understanding hashes.
  - E2E tests `tests/test_beta_e2e.py` (11 tests): real DE Scenario A, no-R Scenario B iterations/restore/export, missing-group mapping/attachment/rejections, legacy compatibility, threshold clarification/recalc, provenance/confirmation records.
- Review: B3 review found 3 Important (group mapping validation, stale project-level understanding, confirmation groups provenance) → fixed `088df7b`; re-review found 1 new Important (attached metadata columns dropped) → fixed `5d9c3b4`; scoped re-review **Approved**, no new Critical/Important.
- Controller verification at B3 (pre-fix + post-fix focused):
  - Non-R e2e + agent flow + data understanding: 33 passed (1 deselected), 39.85s.
  - Scenario A real DE: 1 passed, 19.02s (isolated sanitized R wrapper).
  - Subagent reported 27 passed (test_beta_e2e + test_wp2_agent_flow) in sanitized R env; legacy suite 37 passed in sanitized R env.
- Next: C3 enrichment dotplot MVP (in progress); then final controller focused/audit/benchmark/full-suite verification, docs/completion report.

## Milestone 3 — C3 enrichment dotplot + final focused verification (01:20 CST)

- **C3 commit `0cebca0`**: `EnrichmentDotplotAdapter` (enrichment_result.csv required pathway/n_genes/fold_enrichment/padj with aliases, invalid row skipping, in-memory `max_padj`/`min_gene_count`/`top_n`, counts/filter metadata, source immutable), deterministic `EnrichmentDotplotRenderer` (`enrichment_dotplot`, fold enrichment x, sqrt-size gene count, `-log10(padj)` color, size legend, highlight_terms rings/labels, protected core + extra metadata IDs), `annotations.highlight_terms`, strict enrichment allowlist/spec validation, registry third chart, chart-aware publication (common metadata only/params enrichment-only), generic service create/apply/restore/regenerate/export; tests `tests/test_wp2_enrichment_dotplot.py` (11 tests, 1756 lines).
  - C3 review: **Approved**, no Critical/Important; minors deferred (alias table duplication, direct-renderer display_filters reporting-only, spec_issues chart-path strictness, no empty-state chart, minor test nits).
- Controller isolated sanitized focused verification at `0cebca0`:
  - 295 passed in 206.88s (15 files: test_beta_e2e, test_wp2_agent_flow, test_wp2_enrichment_dotplot, test_data_understanding, test_wp2_operations/volcano_mvp/pca/service/render_persistence/export/persistence/concurrency, test_wp0_compatibility, test_db_migrations, test_presentation_phase5; includes real DE Scenario A under Windows R wrapper).
  - audit-skills: exit 0, ok=true, n_skills=27, n_errors=0, n_warnings=0.
  - benchmark: exit 0, bioa.benchmark/v1, total=8, passed=8; no benchmarks/reports left in repo.
- **Full suite (101 test files, groups A=55/B=46, isolated sanitized env at `0cebca0`)**:
  - Group A: **616 passed** in 699.03s (11:39, EXIT=0).
  - Group B clean run: **428 passed / 8 failed** in 571.50s (09:31, EXIT=1) — all 8 are known local Windows R/UNC GEO/TCGA environment failures (4 `test_geo_download.py`, 4 `test_tcga_download.py`; `test_download_analysis_flow.py` passed this run). Initial Group B run had 2 extra failures from a session-created gitignored `envs/bioa-base` conda env; it was moved reversibly to `/tmp/bioa_env_backup_beta/`, the 2 affected tests re-passed, and Group B was rerun clean.
  - Total: **1044 passed / 8 failed** (1052 tests); no new regressions.
- Documentation: `ADR-006-data-understanding-and-beta-integration.md` added; ADR-002 WP2-C3/WP2-D section added; `BIOA_2_BETA_COMPLETION_REPORT.md` + memo §13 updated and committed.

## Milestone 4 — Follow-up P1 completions D1/D2/D3 (2026-12-31 follow-up window)

- **D2 `/viz` slash commands** (`bb31123`): pure translator `bioa.services.translate_visualization_slash_command`, TUI COMMAND_SPECS/dispatch, classic help/completion/_run_message, `tests/test_viz_commands.py` (48 tests). Review **Approved** (no Critical/Important; minor selector/scroll/test-gap polish deferred).
- **D1 PCA/enrichment create routing + enrichment intent** (`7643bd1`, fix `b13dbfd`): PCA create from normalized matrix artifact or provenance `input:<key>` fallback with allowed-root/ownership checks and confirmed-group semantics; enrichment dotplot create from enrichment_result artifact with cross-chart isolation; enrichment-only deterministic top_n/min_gene_count/padj/highlight_terms/clear parsing; image-view guard fix; tests extended (~1000 lines). Review 3 Important fixed (`b13dbfd`) → re-review **Approved**.
- **D3 legacy compatibility DB dual-write** (`9acddec`): DB Artifact row (id=version.id, lineage, visualization/version IDs, rerender_version), `presentation_update` ProvenanceRecord, `latest_artifact:volcano`, presentation metadata sidecars for migrated DE style/highlight turns with task/ownership gating, idempotency, OSError isolation; source/AnalysisResult/scientific counts/latest_run untouched; `tests/test_compat_dualwrite.py` (6 tests). Review **Approved** (no Critical/Important).
- Controller isolated focused after D1/D2/D3 (HEAD `9acddec`, 11 files): **276 passed in 102.81s**; audit-skills 27/0/0 exit 0; benchmark 8/8 exit 0.
- **Final full suite (103 files; A=57/B=46, isolated sanitized env at `9acddec`)**:
  - Group A: **681 passed / 1 failed** in 662.74s (11:02, EXIT=1) — known local Windows R/UNC GEO environment failure (`tests/test_download_analysis_flow.py::test_geo_download_chains_to_extract_and_de`).
  - Group B: **428 passed / 8 failed** in 587.62s (09:47, EXIT=1) — 4 `test_geo_download.py` + 4 `test_tcga_download.py` known local Windows R/UNC environment failures.
  - Total: **1109 passed / 9 failed** (1118 tests); no new regressions; none of the 9 counted as passing. `envs/bioa-base` did not reappear; real `data/bioa.db` untouched (mtime 2026-12-29 22:45:12, size 16,244,736).
- Follow-up reviews: D2 Approved; D1 3 Important fixed in `b13dbfd` → re-review Approved; D3 Approved (no Critical/Important). Documentation updated and committed with final results.
