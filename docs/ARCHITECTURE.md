# BioA 架构规范（v1.0 目标六层架构）

本文档在保留现有可运行实现的前提下，定义 BioA 目标架构的模块边界与数据流。
新增模块遵循“向下依赖”：`core.schemas/errors`、`data`、`skills/contract`、`results`、
`validation` 不依赖 `agent/project_chat` 或 `ui`；`presentation` 只依赖 `results` 与 `data`；
`benchmark` 依赖 `skills`/`validation`/`data` 不依赖 `ui`。

## 0. 系统工程属性（System Invariants）

BioA 的科学计算代码只能来自认证技能；以下性质是跨技能、跨输入格式的**系统级不变量**，
由 `bioa/data/preprocessing.py`、`bioa/data/selection.py`、`bioa/execution/preflight.py`、
`bioa/validation/` 与回归测试共同强制，适用于现有技能及未来新增技能：

1. **通用子集选择（Universal Subset Selection）**：只要输入具有样本/分组维度
   （`counts_matrix`/`expression_matrix` 矩阵的样本列或样本行、`sample_group_table`/
   `sample_metadata`、通用 metadata/traits/clinical 样本表、任意位置含样本 ID 列的长表
   如 MAF/drug-response、仅含分组列的表格），用户都可以在自然语言中选择部分样本/分组。
   BioA 在调用认证技能前用确定性 Python 预处理生成只读规范化副本：
   矩阵过滤样本列/行，所有元数据/样本表同步过滤行并保留协变量列；宽表分组、XLSX 等
   格式不规范输入先规范化再筛选。R 技能脚本不得重复实现筛选，新技能自动继承。
2. **子集充分性优先，能分析就分析（Subset Adequacy Gate）**：筛选后继续检查技能
   `preconditions`（`min_samples` / `min_rows` / `min_genes` / `min_events` /
   `require_valid_contrast` / `require_any_input` / `allowed_scales`）以及执行前科学 QC
   （重复样本、样本对齐、设计可识别性、重复组、批次混杂等）。**只有当所选子集确实
   无法满足技能输入/QC 要求时才阻断**；满足要求时直接进入方案生成（含后续审批执行），
   不因启用了子集筛选而额外设卡；探索性技能保持 WARNING 分级（例如单样本分组的 PCA
   只警告，不升级为阻断）。
3. **可解释提醒（Actionable Reminder）**：阻断提醒必须包含当前筛选摘要（保留分组/样本、
   样本数）、未满足的具体技能要求或 QC 条目，以及可执行的放宽/替代建议；不得只返回
   笼统的“数据不行”。无法安全自动修复的格式/数据缺陷由 `bioa/data/remediation.py`
   给出具体处理建议。
4. **不静默降级/不掩盖缺陷**：所选子集不合格时不得偷偷回退到全部数据、不得静默填补
   缺失值/删除样本/改尺度/改分组；原始文件始终只读。目录型表达输入无法直接筛选时
   提示先 `expression_import` 合并。
5. **可追溯（Provenance）**：筛选信息写入任务上下文、proposal `sample_selection`、
   adaptation records（`selection` / `preprocessing_stage`）、`Artifact.meta_json`
   与 `ProvenanceRecord`；“取消筛选/使用全部样本”恢复原始输入。

回归测试入口：`tests/test_preprocessing_engineering.py`、
`tests/test_universal_subset_selection.py`、`tests/test_data_selection.py`、
`tests/test_group_selection_pca.py`。

## 1. 六层架构与代码映射

```text
用户 (TUI / CLI / JSON)
  │
  ▼ Layer 1 Interaction
bioa/ui/*, bioa/cli.py, (未来 Web)
  │ 仅调用 services 层；不含科学分析逻辑
  ▼ Layer 2 LLM Orchestration
bioa/agent/{llm,planner,rules,extract,style,interpret,interview,retrieval,memory,project_chat,capability_resolution}.py
bioa/core/{schemas,clarification,context,plan_card,orchestrator,state,workflow}.py   ← 新增
  │ LLM 仅选择已注册技能；输出经 Pydantic 校验；自然语言不直接进执行引擎
  ▼ Layer 3 Data Adapter
bioa/data/{profiles,dataset_spec,profiler,table_io,adapter,validator,interview}.py  ← 新增
bioa/data/{group_table,selection}.py  # 样本/分组列识别 + 统一数据子集选择 bioa.sample_selection/v1
bioa/data/{preprocessing,remediation}.py # 通用预处理（跨技能子集筛选/角色识别）+ 不可修复问题的处理建议
bioa/execution/{discovery,preflight,adapters,paths,file_preview,geo_metadata}.py    ← 兼容保留
  │ 确定性转换；原文件只读；操作可追溯
  ▼ Layer 4 Skill Execution Engine
bioa/skills/{contract,registry,installer,base,executor}.py                          ← base/executor 新增
bioa/execution/{runner,service,workspace,env_manager,r_runtime,r_packages,replay}.py
skills/<name>/{skill.md, lib/analysis.R}
  │ 固定代码执行统计；不依赖 TUI/LLM
  ▼ Layer 5 Validation & Result
bioa/validation/{models,input_qc,output_qc}.py                                       ← 新增
bioa/results/{models,artifact_store,provenance}.py                                  ← 新增
bioa/db/*, bioa/execution/service.py
  │ BLOCKER/WARNING/INFO 科学 QC；统一 AnalysisResult；Artifact Store；Provenance
  ▼ Layer 6 Presentation
bioa/presentation/{style,svg,renderer_registry,figure_manager,result_interpreter,report_builder}.py ← 新增
bioa/presentation/renderers/{volcano,heatmap,ma_plot,pca,boxplot,survival_plot,roc_plot,
                             enrichment_plot,gsea_plot,network_plot}.py
bioa/agent/style.py, bioa/execution/plot_style.R（既有 R 绘图样式，保持兼容）
  │ 改图不重跑统计；Renderer 确定性生成；报告章节结构化
  ▼ 用户产物
```

## 2. 核心对象

| 对象 | 模块 | 作用 |
|---|---|---|
| `DatasetSpec` | `bioa/data/dataset_spec.py` | 数据集统一描述；每字段带 `user_provided/system_inferred/user_confirmed/undetermined` 状态 |
| `DataProfile` | `bioa/data/profiles.py` | 8 个标准 profile + 4 个兼容技术 profile |
| `ProfileResult` | `bioa/data/profiler.py` | 确定性数据画像（结构、候选 profile、尺度证据、质量问题） |
| `DataAdapter` | `bioa/data/adapter.py` | `inspect/propose/transform/validate/materialize` |
| `SampleSelection` | `bioa/data/selection.py` | 数据子集选择 schema `bioa.sample_selection/v1`（分组/样本/区间/排除）；preflight 生成只读过滤副本 |
| `InputRole` / `apply_sample_selection` | `bioa/data/preprocessing.py` | 识别矩阵/分组表/样本表/目录角色；跨技能对所有相关输入同步应用分组/样本筛选；宽表分组等先规范化再筛选 |
| `remediation_advice` | `bioa/data/remediation.py` | 对无法安全自动修复的格式/数据质量问题生成可执行的处理建议，随阻断消息返回 |
| `SkillContract` | `bioa/skills/contract.py` | `skill.md` 契约；新增 `preconditions`、`scientific_constraints`、`tier/species` |
| `SkillResult` / `BaseSkill` / `SkillExecutor` | `bioa/skills/{base,executor}.py` | 统一结果与生命周期状态机 |
| `QCReport` | `bioa/validation/models.py` | BLOCKER/WARNING/INFO 分级 QC |
| `DecisionVerdict` | `bioa/validation/verdict.py` | 统一科学决策结构（allow/warn/block + 结构化 items + 兼容 blockers/warnings），供 proposal 与执行门禁共用 |
| `FailureGuidance` / `diagnose_failure` | `bioa/core/errors.py` | 失败归因→固定恢复动作（ask_workdir/adapt_input/install_environment/clarify_parameter/fix_output/retry_preserve_partial/check_logs），失败结果统一携带 `failure_guidance` 且阻断下游 |
| `InlinePayloadMatch` / 能力解析 | `bioa/agent/capability_resolution.py` | 契约驱动的 inline 输入匹配、输入偏好、备选输入继承隔离（纯函数、可单测） |
| `AnalysisResult` / `ArtifactRecord` | `bioa/results/models.py` | 统一结果 ID、产物类型体系与溯源 |
| `ArtifactStore` | `bioa/results/artifact_store.py` | 索引、按 ID 读取、lineage、校验 |
| `StyleSpec` / `Renderer` / `RendererRegistry` | `bioa/presentation/` | 样式与渲染器注册表 |
| `InterpretationResult` / `ReportArtifact` | `bioa/presentation/` | 结构化解读与报告 |
| `TaskIntent` / `AnalysisPlan` | `bioa/core/schemas.py` | LLM 输出 Schema 与计划卡模型 |
| `TaskStateMachine` / `ClarificationManager` / `ContextManager` | `bioa/core/` | 状态、澄清、分层上下文 |
| `WorkflowPlan` / `WorkflowEngine` | `bioa/core/workflow.py` | Skill DAG 编排、断点续跑、取消与失败传播 |

## 3. 执行主链路（兼容现有入口）

```text
project_chat.handle_project_chat
  → (Phase 6) TaskIntent 规则/LLM 校验、ClarificationManager 追问
  → _proposal_from_context：readiness → 数据子集预处理（preprocessing/selection）→ preflight/adapters → 环境/包预检 → proposal
      + proposal["decision_verdict"]（统一决策：allow/warn/block + 结构化原因）
      + proposal["plan_card"]（Plan Card 文本，随提案展示）
  → execute_and_record（bioa/execution/service.py）
      → run_skill（固定 R 脚本）
      → 产物提升 + run_manifest.json
      → dataset_spec.json（run 归档）
      → input_qc / output_qc（bioa.validation，带异常保护）
      → AnalysisResult（bioa.results）+ ArtifactStore 保存 + Provenance
      → ProvenanceRecord.payload 增加 result_id / dataset_id
  → 项目上下文记录 latest_result_id:<skill> / latest_result:<skill>
  → 结果解读（既有 interpret.py；可用 presentation.ResultInterpreter）
```

`bioa/execution/service.py` 保持“flush 不 commit”的事务约定；新增结果层失败不会影响
既有执行流程。

## 4. 错误体系

`bioa/core/errors.py`：`ErrorCode`（11 类）、`BioAError`（code / user_message /
technical_details / recovery_suggestion / retry_policy）、`classify_error()`。
禁止无条件重试：仅超时、LLM 网络、存储类错误标记为可重试并给出有限次数。

`diagnose_failure()` 将所有执行失败映射为确定性的 `FailureGuidance`：
路径越界 → 询问工作目录；格式/列不匹配 → 输入适配；缺 R 包/环境 → 安装环境；
参数冲突 → 参数澄清；输出缺失/损坏 → 标记 `INVALID_RESULT` 并阻断下游；
超时/取消 → 保留中间产物并允许有限重试。`SkillResult`、`ExecutionOutcome`、
对话错误消息与工作流失败 payload 均携带同一 `failure_guidance` 结构。

## 5. 测试五层体系

| 层 | 位置 |
|---|---|
| Unit | `tests/test_data_layer.py`, `test_core_orchestration.py`, `test_skill_engine.py`, `test_workflow_engine.py` 等 |
| Contract | `tests/test_skills_contract.py`, `test_skill_engine.py` |
| Integration | `tests/test_execution_service.py`, `test_results_phase4.py` |
| E2E | `tests/test_*_e2e.py`, `test_service_flow.py`, `test_tui.py` |
| Scientific Benchmark | `bioa/benchmark/`, `benchmarks/`, `tests/test_scientific_qc.py`；`BioA --benchmark` |

## Phase 5 runtime alignment (Step 3–5 implemented in developer worktree)

- **Unified execution**: chat, workflow and direct service calls all execute via
  `SkillExecutor` (`bioa/skills/executor.py`) through
  `bioa/execution/service.py::execute_and_record`. Lifecycle stages
  (`DISCOVERED → … → OUTPUT_VALIDATION → COMPLETED|FAILED`) and declared
  `preconditions`/`scientific_constraints` are evaluated before `RUNNING`, so
  blockers never start R. `SkillResult` status drives Task/AnalysisResult/
  assistant/handoff (FAILED/INVALID_RESULT cannot complete or trigger
  downstream).
- **Canonical lineage**: one artifact identity (`artifact_id`, checksum, parent
  result, run id, metadata) is shared by DB `Artifact` rows, `AnalysisResult`
  / `ArtifactStore`, `run_manifest.json` and `ProvenanceRecord` payloads; run
  manifests include result IDs, artifact IDs, lifecycle, constraints, QC
  decision, plan/approval/execution IDs and matrix semantics. Replay reuses
  archived inputs/hashes; presentation rerender preserves result/run lineage and
  records rerender version/supersedes metadata.
- **ConversationState / AnalysisPlan**: typed `ConversationState` and
  `AnalysisRequest` are persisted in `project_contexts["conversation_state"]`
  with legacy reconstruction and project isolation. Pending proposals persist a
  draft `AnalysisPlan` snapshot/hash (`bioa/agent/plan_store.py`). Confirmation
  verifies snapshot integrity and context/input-hash drift (blocking stale or
  tampered plans and requesting re-approval), writes `ApprovalRecord` and
  `Execution` rows, and executes exactly the approved inputs/parameters.
  Multi-contrast and up/down requests decompose into explicit plan steps with
  per-contrast result ID mapping; handoffs inherit contrast/scale/method/design
  parameters and upstream result IDs.
- **Intent routing / grounding**: the planner only accepts offered tool names,
  reconciles LLM-vs-high-confidence deterministic rule conflicts, and validates
  answers against provided previews (`bioa/agent/grounding.py`), replacing
  fabricated counts/conditions/entities with grounded fallbacks.
- **GSEA / enrichment**: `gsea_prerank` accepts `de_result` or a ranked-list
  (`gene_id`/`rank_metric`/`rank`, profile `ranked_gene_list`) with explicit
  signed direction semantics and input validation; `enrichment_analysis`
  supports separate up/down runs; zero-overlap GMT mismatch is warned/blocked
  in preflight and reported in summaries.
- **Workflow**: workflow plans propagate explicit step parameters/inputs
  (gene_sets, design metadata batch/subject, contrasts, directions). Batch
  workflows keep DE on raw counts + batch model covariate and block confounded
  designs; `batch_correction` is an exploratory/visualization-only branch with
  no corrected-logCPM→DE edge. Steps run through the shared executor; workflow
  executions persist a workflow-level `AnalysisResult` with QC decision,
  per-step result IDs/artifacts, provenance lifecycle, checkpoint resume and
  cancellation status; JSON execution payloads expose workflow and rerender
  metadata.
