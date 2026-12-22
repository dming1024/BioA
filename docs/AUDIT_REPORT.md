# BioA v0.2.0 代码审计报告（Phase 0）

审计日期：2026-12-22
审计对象：BioA v0.2.0（`bioa/` 42 个 Python 模块，约 21k 行；`skills/` 27 个技能；`tests/` 37 个测试文件约 9.8k 行）

## 1. 结论摘要

BioA v0.2.0 已具备完整的“自然语言 → 技能选择 → 输入体检/适配 → 确认 → R 执行 → 产物归档与复现”
主链路，以及一套较完善的 `skill.md` 契约解析器。主要短板与路线图判断一致：

1. **缺少统一数据层**：数据识别逻辑集中在 `execution/preflight.py`（1858 行）与
   `execution/adapters.py`，没有统一的 `DatasetSpec`、Data Profile Registry 与可复用的
   `DataAdapter.inspect/propose/transform/validate/materialize` 接口。
2. **缺少独立于 Skill 的执行模型**：`execution/runner.py` 直接调用 R 脚本并返回
   `RunResult`，无统一 `BaseSkill`/`SkillResult`/生命周期状态机；校验散落在
   `contract.py`、`runner.py`、`service.py`。
3. **缺少 Scientific QC 与 Benchmark 体系**：只有输入 preflight（执行前格式适配），
   没有 BLOCKER/WARNING/INFO 分级的科学 QC，也没有标准 benchmark 数据集与指标。
4. **结果模型不统一**：结果以“技能声明产物 + summary JSON + run_manifest.json”表达，
   没有统一 `AnalysisResult`、Artifact 类型体系、结果 ID 与上下游 Result 引用。
5. **展示与解读耦合在 R 技能与 agent 中**：样式系统在 `agent/style.py` + R `plot_style.R`，
   解读在 `agent/interpret.py`，没有 Python 侧 Renderer Registry / Result Interpreter /
   Report Builder，无法做到“改图不重跑统计”。
6. **编排状态分散**：`agent/project_chat.py`（4112 行）同时承担意图、澄清、提案、
   执行、记忆、样式微调，缺少独立的状态机、Clarification Manager、Context 分层与
   Analysis Plan Card 结构化模型。
7. **无 Workflow 引擎**：只有 `handoff` 声明式下一步建议，没有带依赖、断点续跑与
   失败传播的通用工作流引擎。

## 2. 模块审计与处置决策

| 模块 | 现状 | 评价 | 处置 |
|---|---|---|---|
| `cli.py` (987) | argparse 入口、doctor/init/replay/skill-install/install-r | 可用，命令多但边界清晰 | KEEP + 扩展新命令 |
| `services.py` (807) | UI 无关服务层：项目/对话/历史/清理 | 结构合理，部分函数偏大 | KEEP + IMPROVE |
| `onboarding.py` | `--init` 环境检测与配置文件生成 | 独立、幂等 | KEEP |
| `core/config.py`, `core/logging.py` | `Settings`（`BIOA_*`）、日志 | 简洁稳定 | KEEP |
| `db/models.py`, `db/enums.py` | Project/Task/Artifact/Provenance/Context 等 | 覆盖基本持久化；`executions/plans` 预留未用 | KEEP + 可在后续启用 |
| `skills/contract.py` (712) | YAML frontmatter 解析、参数/输出校验 | 契约化程度较高；缺 preconditions/scientific_constraints/lifecycle | IMPROVE |
| `skills/registry.py` | 内置 + 社区技能发现 | 简洁 | KEEP + 扩展 |
| `skills/installer.py` | Git 安装社区技能、禁止覆盖内置 | 基础安全校验已有 | KEEP + IMPROVE（来源可信度） |
| `execution/preflight.py` (1858) | 输入 profile 检测、适配计划组装、跨输入对齐 | 能力丰富但过于集中；profile 命名与路线图不完全一致 | REFACTOR（抽取到 `bioa/data/`，保留兼容门面） |
| `execution/adapters.py` (455) | 12 种确定性表操作 | 设计符合“确定性转换”原则；缺少 Excel/TSV 统一读写与 dataset 级操作记录 | KEEP 核心 + 扩展 |
| `execution/runner.py` (268) | 生成薄 R glue、调用 entrypoint、收集产物 | 核心统计与 glue 分离良好 | KEEP + 由新 `SkillExecutor` 包装 |
| `execution/service.py` (506) | 运行、提升产物、写 manifest/provenance | 事务边界清晰（flush 不 commit） | KEEP + 接入 AnalysisResult/QC |
| `execution/workspace.py` | 项目/任务工作区、产物提升与去重 | 稳定 | KEEP |
| `execution/env_manager.py` (757) | 双轨环境、profile 懒创建与回退 | 较完善 | KEEP |
| `execution/replay.py` | manifest 驱动复现 + 哈希比对 | 已实现 | KEEP + 接入 Result 体系 |
| `agent/project_chat.py` (4112) | 对话主流程 | 职责过载，难测试 | IMPROVE（逐段抽取到 `bioa/core/`） |
| `agent/planner.py` (1161) | LLM tool calling/JSON 规划、规则降级 | 功能完整 | KEEP |
| `agent/rules.py` (829) | 确定性规则路由/抽取 | 保证无 LLM 可用 | KEEP |
| `agent/context.py` | 任务级上下文、readiness/proposal | 与 DB 耦合 | KEEP + 对接 `core/context.py` |
| `agent/interview.py` | 缺失字段追问 | 简单问答 | KEEP + 对接 ClarificationManager |
| `agent/style.py` | 自然语言样式解析、合并 | 10 主题 12 配色 | KEEP + 对接 `presentation/style.py` |
| `agent/interpret.py` | 确定性模板 + LLM 解读 | 可用，缺结构化解读模型 | IMPROVE |
| `ui/tui.py`, `widgets.py`, `render.py`, `classic.py` | Textual TUI / 经典 REPL | 与 services 解耦良好 | KEEP |
| `skills/*` (27) | 27 个 R 技能 | Tier 1 核心技能齐全；契约字段不完全一致 | IMPROVE |

## 3. 风险与技术债

1. **合成测试数据下 DESeq2 dispersion 拟合失败**（7 个测试失败，见 `TEST_BASELINE.md`）。
   属既有行为/环境相关缺陷，需在 Scientific QC / 执行错误处理阶段处理（不得删测试掩盖）。
2. **Excel 支持缺失**：`adapters.py` 仅处理文本表；`openpyxl/pandas` 未安装。Phase 1 需要
   可选依赖或轻量 xlsx 解析（zipfile + xml 标准库）。
3. **`preflight.py` 中 profile 名**（`counts_matrix`/`sample_group_table`/`de_result_table`/
   `generic_table`）与路线图 Profile 名（`sample_metadata`/`de_result`/`gene_list` 等）
   需要建立别名映射，保证向后兼容。
4. **LLM 适配计划通道**：`preflight.prepare_input_adaptation` 允许 LLM 从固定目录组合声明式
   ops，已由确定式再校验，方向正确；需补充操作记录中的 `confirmed` 与 `warnings` 字段。
5. **安全**：已有数据目录白名单、只读输入副本、固定随机种子；无内核级沙箱（路线图已标 🟡）。

## 4. 本次重构原则

- 不推倒重来：在 `bioa/` 下新增 `data/`, `validation/`, `results/`, `presentation/`,
  `benchmark/` 与 `core/` 子模块，旧模块保持可导入与行为兼容。
- 所有新增核心数据结构使用 Pydantic v2。
- 每个 Phase 配套单元测试与文档；每步运行相关测试后汇报。
