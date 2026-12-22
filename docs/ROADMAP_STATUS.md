# BioA 演进路线图审阅与迭代状态

依据用户提供的《BioA 极致化演进路线图》审阅现有实现，保留已完成能力，并补齐
以下未开发/不完整项。状态标记：✅ 已完成 / 🟡 部分完成 / ⏳ 后续可选。

## 第一阶段：数据泛化与零摩擦启动

| 路线图项 | 状态 | 说明 |
|---|---|---|
| 输入体检引擎（TCGA/GEO/异构表/转置/重复基因/缺失填充） | ✅ | 已有 `preflight.py` + `expression_import`；本轮新增重复基因 `max/mean` 聚合、缺失值 `mean/median` 行填充、基因长度/注释列（`gene_length` 等）自动剔除、`gene_id_type`（ensembl/symbol/entrez/mixed）识别与 Ensembl 提示。 |
| 无表头 HTSeq counts / 解析 TCGA barcode / 转置矩阵 | ✅ | 既有能力，回归测试保留（`test_generalization_inputs.py`）。 |
| 懒加载依赖管理 | ✅ | 失败后自动补装 + 执行前缺失包预检、提案 warnings、确认后自动安装；新增双轨分析环境：uv App + Mamba 按 profile（bioa-base / bioa-transcriptomics / bioa-omics / bioa-singlecell）懒创建与隔离，支持 `BIOA_ENV_ROOT`、`BIOA_ANALYSIS_ENV_BACKEND`、`BIOA_ANALYSIS_ENV_AUTOCREATE` 配置。 |
| `BioA --init` Onboarding | ✅ | 新增：检测 Python/R/Conda/R 包，生成数据目录下 `config/Rprofile`（清华 CRAN/Bioc 镜像 + 备选镜像注释）、`config/setup_conda_env.sh` 建议脚本；默认不修改 `~/.Rprofile`，可选 `--write-home-rprofile` 写入受管配置块。 |
| TUI 独立“一键安装”弹窗 | 🟡 | 当前复用方案审批卡片：提案 warnings 展示缺失 R 包，确认即安装并继续，取消则不安装。 |

## 第二阶段：弹性可视化与多轮迭代

| 路线图项 | 状态 | 说明 |
|---|---|---|
| 主题注册表（Nature/Science/Cell/Lancet/Minimal/Dark 等） | ✅ | 10 套主题：classic/minimal/nature/lancet/cell/dark/nejm/jama/aaas/jco；12 套配色；背景 white/transparent/dark；字体 sans/serif。 |
| 所有 visualize_* 暴露 style 对象 | ✅ | 21 个绘图技能统一 `style` 对象 + `viz_summary/metadata.json`。 |
| 意图-参数映射（红蓝配色、字体放大、标签旋转等） | ✅ | 规则 + LLM 双通道；新增“太乱/拥挤/标签重叠”简化意图：隐藏网格、旋转标签、top_n 上限 10、多高亮基因收敛为 1 个。 |
| 多轮反馈闭环 | ✅ | 继承上一轮输入/参数/样式；相对字号调整；metadata.json 版本化图片重映射；画质/主题切换与取消高亮等测试。 |
| 元数据摘要机制 | ✅ | summary JSON 注入 style/figures/highlight_genes/top_genes/logfc_range/padj_min；同时生成 `metadata.json`。 |

## 第三阶段：能力扩张

| 路线图项 | 状态 | 说明 |
|---|---|---|
| 纵向深化（GSEA / 聚类 / 批次校正） | ✅ | `gsea_prerank`、`sample_clustering`、`batch_correction` 已存在；一致性聚类未单独新增（⏳）。 |
| 单细胞 scanpy wrapper | ⏳ | 未实现；当前 runner 仅执行声明为 R 的技能，作为可选插件技能后续通过社区技能机制扩展。 |
| 公共数据直连（GEO/TCGA） | ✅ | `geo_download` / `tcga_download` / `geo_series_matrix_extract` / `expression_import` 已具备；SRA/PDB 未接入（⏳）。 |
| 技能市场雏形 | ✅ | 新增 `BioA --skill-install <git-url> [--skill-ref REF] [--skill-force]`：git clone → 校验 `skill.md` 契约 → 安装到社区技能目录 `data/community_skills/`；禁止覆盖内置技能；自动纳入技能发现。 |

## 第四阶段：合规、审计与协作

| 路线图项 | 状态 | 说明 |
|---|---|---|
| 可复现性记录 `run_manifest.json` | ✅ | 每次运行生成 `run_manifest_<run_id>.json`（并归档于 run workspace）：输入哈希、参数、技能版本、Python/R 版本、平台、随机种子、产物哈希。 |
| `BioA replay <run_id>` | ✅ | 新增 `BioA --replay <run_id>`：优先使用归档输入副本并校验哈希，复用原参数重跑，逐产物比对 SHA-256 并输出复现报告。 |
| 项目级上下文记忆 | ✅（既有） | SQLite ProjectContext 持久化输入/参数/摘要/产物；问答与连续分析复用记忆。 |
| 安全沙箱与权限 | 🟡 | 已有路径白名单、固定技能脚本无 LLM 生成代码、输入副本本轮设为只读、固定随机种子；尚无内核级（bubblewrap/容器）文件系统沙箱。 |

## 本轮新增测试

- `tests/test_input_profiler_upgrades.py`：TPM + gene_length 注释矩阵、Ensembl 识别、重复基因 max/mean、缺失 mean/median。
- `tests/test_onboarding_market.py`：`--init` 文件生成与幂等、`~/.Rprofile` 受管块、社区技能 Git 安装/执行/重名拒绝/强制更新、CLI 参数。
- `tests/test_reproducibility_replay.py`：run_manifest 字段完备性、原数据修改后 replay 仍用归档输入并保持产物哈希一致。
- `tests/test_visualization_style.py` 追加：杂乱图简化意图、红蓝配色映射。
- `tests/test_env_manager.py`：profile 定义/解析、spec hash、legacy 与已有环境选择、Mamba 懒创建/补包/失败回退、聊天集成、doctor 展示。

---

## 2026-12-22 路线图 v1.0（reviewer_bioA_roadmap_1222）实施状态

| Phase | 内容 | 状态 | 交付 |
|---|---|---|---|
| 0 | 审计与基线 | ✅ | `docs/{AUDIT_REPORT,CURRENT_ARCHITECTURE,MODULE_DEPENDENCY_MAP,EXISTING_FEATURES,REFACTORING_GAP_ANALYSIS,TEST_BASELINE,ARCHITECTURE,DATA_STANDARD,SKILL_SPECIFICATION,DEVELOPMENT_BACKLOG}.md` |
| 1 | Data Standardization & Adapter Engine | ✅ | `bioa/data/`（profiles/dataset_spec/table_io/profiler/adapter/validator/interview），`tests/test_data_layer.py` 17 项 |
| 2 | Skill Contract & Execution Engine | ✅ | 契约扩展 preconditions/scientific_constraints；`bioa/skills/{base,executor}.py`，`tests/test_skill_engine.py` 7 项 |
| 3 | Scientific QC & Benchmark | ✅ | `bioa/validation/`、`bioa/benchmark/`、`benchmarks/differential_expression/*`、`BioA --benchmark`；修复 7 个基线 DESeq2 失败 |
| 4 | AnalysisResult & Artifact Management | ✅ | `bioa/results/`（models/artifact_store/provenance）接入 `execute_and_record`；`tests/test_results_phase4.py` |
| 5 | Presentation & Visualization Engine | ✅ | `bioa/presentation/` 10 个 Renderer、StyleSpec、FigureManager、ResultInterpreter、ReportBuilder；`tests/test_presentation_phase5.py` |
| 6 | LLM Orchestration & UX | ✅ | `bioa/core/{errors,schemas,state,clarification,context,plan_card,orchestrator}.py`；Plan Card 接入提案；`tests/test_core_orchestration.py` |
| 7 | Workflow Engine | ✅ | `bioa/core/workflow.py`（DAG/失败传播/条件/断点续跑/取消）；`tests/test_workflow_engine.py` |

新增 CLI：`BioA --benchmark [CASE ...] [--benchmark-run-skills] [--benchmark-out FILE]`、
`BioA --inspect-data FILE [FILE ...] [--json]`。

详细待办与后续迭代项见 `docs/DEVELOPMENT_BACKLOG.md`。

### 2026-12-22 后续：对话主流程全量接入

- **DataInterviewer 全量接入**：`bioa/agent/dataset_flow.py` 在提案构建阶段生成/持久化
  `DatasetSpec`（写入 `workspaces/<project>/datasets/<dataset_id>.json` 与项目上下文），
  分组推断、表达尺度歧义（如整数小范围值）、非 counts + DESeq2/edgeR 方法兼容性问题
  在对话中逐轮追问；回答写回任务参数并自动恢复提案/执行。提案文本与 payload 展示
  `dataset_spec` 摘要与字段状态。
- **Workflow 全量接入**：对话识别“完整流程/工作流/workflow/pipeline/全流程”等请求，
  构建 bulk RNA-seq 工作流 DAG（explore → DE → enrichment / GSEA / visualization），
  输出 Workflow Plan Card 提案；用户确认后按依赖顺序执行真实技能，上游产物通过
  `@step:artifact` 自动衔接下游输入，逐步写入 AnalysisResult/记忆/产物，失败时停止下游、
  保留已完成结果；支持“继续工作流”断点续跑与取消。
- 新增 `tests/test_chat_integrations.py` 5 项集成测试覆盖上述流程。
