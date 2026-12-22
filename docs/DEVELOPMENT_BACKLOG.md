# BioA 开发任务清单（DEVELOPMENT_BACKLOG）

状态：✅ 已完成 / 🟡 部分完成 / ⬜ 待办（后续迭代）

## Phase 0 — 审计与基线 ✅

- ✅ `docs/AUDIT_REPORT.md`、`CURRENT_ARCHITECTURE.md`、`MODULE_DEPENDENCY_MAP.md`、
  `EXISTING_FEATURES.md`、`REFACTORING_GAP_ANALYSIS.md`、`TEST_BASELINE.md`
- ✅ `docs/ARCHITECTURE.md`、`DATA_STANDARD.md`、`SKILL_SPECIFICATION.md`、本清单
- ✅ 基线测试：344 passed / 7 failed（后在 Phase 3 修复全部 7 项）

## Phase 1 — Data Standardization & Adapter Engine ✅

- ✅ `bioa/data/profiles.py`：8 标准 profile + 兼容别名
- ✅ `bioa/data/dataset_spec.py`：DatasetSpec + 字段状态（provided/inferred/confirmed/undetermined）
- ✅ `bioa/data/table_io.py`：CSV/TSV/TXT(.gz)/XLSX（stdlib）统一读取
- ✅ `bioa/data/profiler.py`：确定性 Profiler（结构、候选 profile、尺度证据、质量问题）
- ✅ `bioa/data/adapter.py`：inspect/propose/transform/validate/materialize + 操作记录 JSON
- ✅ `bioa/data/validator.py`：DatasetSpec/Profile 校验
- ✅ `bioa/data/interview.py`：DataInterviewer（分组、尺度、方法兼容性，一次一问）
- ✅ `tests/test_data_layer.py`（17 tests）
- ✅ DataInterviewer 已接入对话主流程（`bioa/agent/dataset_flow.py` + `project_chat`）：
  提案前构建并持久化 DatasetSpec；分组/尺度/方法兼容性问题进入 pending 访谈状态，
  下一轮自动解析回答、写回任务上下文并恢复提案；提案文本与 payload 展示 DatasetSpec 摘要；
  取消/改尺度等路径完整处理（`tests/test_chat_integrations.py`）
- ⬜ Excel 公式/多 sheet 选择（当前读取首个工作表）

## Phase 2 — Skill Contract & Execution Engine ✅

- ✅ 契约扩展：`preconditions`、`scientific_constraints`、`tier`、`species`
- ✅ `bioa/skills/base.py`：SkillStatus / LifecycleStage / SkillResult / SkillContext /
  BaseSkill / DeclarativeSkill / `check_scientific_constraints` / `evaluate_preconditions`
- ✅ `bioa/skills/executor.py`：SkillExecutor 生命周期状态机
- ✅ 27 个既有技能全部通过新契约校验
- ✅ `tests/test_skill_engine.py`（7 tests）
- 🟡 `service.execute_and_record` 仍直接调用 `run_skill`（生命周期执行器已可独立使用，
  后续可切换为 SkillExecutor 而不改变行为）
- ⬜ 为 Tier-1 技能 `skill.md` 补写 `preconditions` / `scientific_constraints` 字段

## Phase 3 — Scientific QC & Benchmark System ✅

- ✅ `bioa/validation/{models,input_qc,output_qc}.py`：BLOCKER/WARNING/INFO 分级
- ✅ 8 个 DE benchmark 案例 + fixtures（`benchmarks/differential_expression/`）
- ✅ `bioa/benchmark/{cases,runner}.py`：8 项指标（识别/适配/设计/路由/参数/输出/复现/科学一致）
- ✅ `BioA --benchmark [CASE ...] [--benchmark-run-skills] [--benchmark-out FILE]`
- ✅ 修复 DESeq2 离散度退化失败（`analysis.R` gene-wise dispersion 回退 + warning），
  基线 7 个失败测试全部转绿
- ✅ `tests/test_scientific_qc.py`
- 🟡 QC 已接入 `execute_and_record` 的结果验证字段（不阻断既有执行路径）；
  将 BLOCKER 强制拦截接入对话提案流程待后续迭代（需与既有 preflight 合并提示）
- ⬜ 为 Tier-2/3 技能补充 benchmark 案例
- ⬜ 科学一致性基准的参考实现（当前以 planted truth + 输出 QC 校验）

## Phase 4 — AnalysisResult & Artifact Management ✅

- ✅ `bioa/results/models.py`：AnalysisResult / ArtifactRecord / ArtifactType
- ✅ `bioa/results/artifact_store.py`：索引、按 Result ID 读取、lineage、校验
- ✅ `bioa/results/provenance.py`：build_provenance
- ✅ `execute_and_record` 写入 AnalysisResult、结果索引、dataset_spec.json、
  provenance `result_id/dataset_id`
- ✅ project_chat 记录 `latest_result_id:<skill>` / `latest_result:<skill>`
- ✅ `tests/test_results_phase4.py`
- 🟡 Replay 已基于 manifest 实现；基于 AnalysisResult 的回放/对比界面待整合
- ⬜ 启用 DB 预留表 `executions` / `analysis_plans` 实现持久化查询（当前文件存储索引）

## Phase 5 — Presentation & Visualization Engine ✅

- ✅ `bioa/presentation/style.py`：StyleSpec + 10 主题预设 + 12 配色
- ✅ `svg.py`：stdlib SVG 原语
- ✅ `renderer_registry.py` + 10 个 Renderer（volcano/heatmap/ma_plot/pca/boxplot/
  survival_plot/roc_plot/enrichment_plot/gsea_plot/network_plot）
- ✅ `figure_manager.py`：渲染、样式重绘（不重跑统计）、多 Panel 组合 + A/B/C 标注
- ✅ `result_interpreter.py`：结构化解读，只引用结果中存在的数字
- ✅ `report_builder.py`：Markdown / HTML 报告，10 个标准章节，图片内嵌/引用
- ✅ `tests/test_presentation_phase5.py`
- 🟡 PNG/PDF/TIFF 导出依赖外部转换器（rsvg-convert/inkscape/magick）；SVG 原生支持
- ⬜ DOCX/PDF 报告后端
- ⬜ 将自然语言样式请求直接路由到 Python Renderer（当前仍通过既有 R visualize 技能）
- ⬜ 报告生成接入对话流程（`report_generation` 作为内置技能）

## Phase 6 — LLM Orchestration & User Experience ✅

- ✅ `bioa/core/errors.py`：11 类统一错误 + retry policy
- ✅ `bioa/core/schemas.py`：TaskIntent / AnalysisPlan / AnalysisPlanStep + LLM 校验
- ✅ `bioa/core/state.py`：TaskState 状态机
- ✅ `bioa/core/clarification.py`：ClarificationManager（7 条原则）
- ✅ `bioa/core/context.py`：项目/数据集/任务/分析/展示五层上下文与指代消解
- ✅ `bioa/core/plan_card.py` + 接入 proposal（`proposal["plan_card"]` 并显示在提案文本）
- ✅ `bioa/core/orchestrator.py`：流水线阶段、确定性 intent、LLM intent 验证
- ✅ `tests/test_core_orchestration.py`
- 🟡 project_chat 仍保留原有大流程；已接入 DataInterviewer、Workflow、Plan Card、
  统一结果/QC；TaskStateMachine 全量替换仍待后续
- ⬜ 将 TaskStateMachine 全量替换 project_chat 中的 task.state 字符串
- ⬜ TUI 展示结构化 Plan Card 按钮与状态进度条

## Phase 7 — Workflow Engine ✅

- ✅ `bioa/core/workflow.py`：WorkflowPlan / WorkflowStep / WorkflowEngine
- ✅ DAG 校验（未知依赖/环）、依赖顺序执行、失败传播、条件跳过、异常隔离、
  checkpoint、resume、取消与部分结果保留
- ✅ `bulk_rnaseq_workflow()` 示例模板
- ✅ `tests/test_workflow_engine.py`
- ✅ Workflow 接入对话主流程：识别工作流请求 → 基于主技能提案构建 bulk RNA-seq DAG
  （explore_data → differential_expression → enrichment_analysis / gsea_prerank /
  visualize_de）→ Plan Card 审批 → 确认后逐步执行 → 汇集产物/记忆/AnalysisResult；
  支持失败传播、部分结果保留、项目内“继续工作流”断点续跑与取消
- ✅ 上游产物自动映射到下游 step inputs（`@step_id:artifact_name` 引用解析）

## 工程质量（持续）

- 🟡 新模块全部类型标注 + Pydantic；旧模块逐步迁移
- ✅ 五层测试体系已具备
- ⬜ CI 配置自动运行 pytest + benchmark
- ⬜ 安全：内核级沙箱（bubblewrap/容器）仍为后续项
