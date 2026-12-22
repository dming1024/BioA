# 重构差距分析（对照 Roadmap v1.0）

评分：✅ 已满足 / 🟡 部分满足 / ❌ 缺失

| 路线图阶段/要求 | 现状 | 差距 | 计划落点 |
|---|---|---|---|
| Phase 0 审计文档与测试基线 | 🟡 原有 DEVELOPMENT.md / ROADMAP_STATUS.md | 缺审计/依赖图/基线报告 | 本轮补齐 `docs/AUDIT_REPORT.md` 等 |
| Phase 1 DatasetSpec（区分用户提供/推断/确认/未定） | ❌ | 无统一数据模型 | `bioa/data/dataset_spec.py` |
| Phase 1 Data Profile 注册表（8 个标准 Profile） | 🟡 preflight 有 8 个但命名不同 | 缺 `expression_matrix`/`sample_metadata`/`de_result`/`gene_list`/`survival_data`/`clinical_table`/`enrichment_result` 等规范与 Schema | `bioa/data/profiles.py` |
| Phase 1 Data Profiler 独立接口 | 🟡 逻辑在 preflight | 缺数据集级 inspect() 输出（尺度判断、重复、缺失、log 疑似等） | `bioa/data/profiler.py` |
| Phase 1 DataAdapter inspect/propose/transform/validate/materialize | 🟡 有 ops + plan 执行 | 缺类接口、操作记录 schema、`confirmed`/`warnings` | `bioa/data/adapter.py` |
| Phase 1 Excel 支持 | ❌ | 仅文本表 | `bioa/data/table_io.py`（stdlib xlsx 解析）+ 可选 openpyxl |
| Phase 1 Interactive Data Interview | 🟡 有字段追问 | 无结构化数据澄清（分组归属、尺度确认、方法不适用提示） | `bioa/data/interview.py` |
| Phase 2 统一 Skill Contract | 🟡 已有较完整 frontmatter | 缺 `preconditions`、`scientific_constraints`、生命周期 | 扩展 `skills/contract.py` + `skills/base.py` |
| Phase 2 BaseSkill / SkillResult / 生命周期状态机 | ❌ | runner 直接返回 RunResult | `bioa/skills/base.py`、`bioa/skills/executor.py` |
| Phase 3 Pre/Post-analysis QC | ❌ | 无科学 QC 分级 | `bioa/validation/` |
| Phase 3 Benchmark 数据集与指标 | ❌ | 仅 pytest 断言 | `bioa/benchmark/` + `benchmarks/` |
| Phase 4 AnalysisResult / Artifact 模型与存储 | 🟡 manifest + DB artifacts | 无统一结果 ID、Artifact 类型体系、上下游引用 | `bioa/results/` + 接入 service |
| Phase 5 Renderer Registry / StyleSpec / Report | 🟡 R 绘图技能 + style.py + 解读 | 无 Python 侧统一 Renderer 接口、组合图、报告生成 | `bioa/presentation/` |
| Phase 6 结构化 LLM 输出 / ClarificationManager / Plan Card / 任务状态机 | 🟡 部分在 project_chat | 无独立模块与 Schema | `bioa/core/` |
| Phase 7 Workflow Engine | ❌ | 仅 handoff | `bioa/core/workflow.py` |
| 工程：统一异常体系 / 类型标注 / 五层测试 | 🟡 部分 | 无 `bioa/core/errors.py` | 新增并在新模块使用 |

## 兼容性约束

- 不改变现有 CLI 参数、技能 frontmatter 必填字段、SQLite 表结构（仅可加列/加表并带迁移兜底）。
- 现有 preflight profile 名称必须继续可用（通过别名映射到标准 Profile）。
- 现有测试（344 passed）不得回退。
