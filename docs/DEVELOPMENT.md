# BioA 项目开发文档

> 面向后续迭代开发者：说明架构、核心模块、契约规范、环境管理、测试体系与扩展方式。

## 1. 项目定位与设计原则

BioA 是终端优先的生物信息学分析 Agent，核心原则：

1. **分析确定性**：统计计算只来自 `skills/<name>/lib/analysis.R` 中的预置脚本，
   LLM 只做意图理解、参数抽取、结果解读，不生成或修改分析代码。
2. **契约驱动**：每个技能由 `skill.md` 的 YAML frontmatter 定义输入、参数、
   输出、依赖、环境 profile、handoff；执行器据此校验与执行。
3. **持续上下文**：项目数据库持久化输入、参数、摘要、产物、来源和对话记忆，
   同一项目内支持连续分析（如 DE → 富集 → 可视化 → 样式微调）。
4. **可复现与可审计**：每次运行归档输入副本、记录哈希/参数/版本/随机种子/环境信息，
   支持 `BioA --replay <run_id>` 复现。
5. **简单暴露、复杂隐藏**：分析参数/绘图样式通过自然语言或少量显式参数暴露，
   复杂环境与依赖由 BioA 自动解析、懒创建与回退。

## 2. 仓库结构

```text
BioA/
├── bioa/                         # Python 包
│   ├── cli.py                    # 命令行入口：单次/TUI/经典/doctor/init/install-r/replay/skill-install
│   ├── services.py               # UI 无关服务层（项目、对话、历史、清理等）
│   ├── onboarding.py             # --init：环境检测、Rprofile 镜像、Conda 建议脚本
│   ├── core/
│   │   ├── config.py             # Settings（BIOA_* 环境变量，路径锚定项目根）
│   │   └── logging.py            # 日志初始化（写入 data/logs）
│   ├── db/
│   │   ├── base.py               # SQLAlchemy 引擎/Session
│   │   ├── models.py             # Project/Task/Artifact/Provenance/ProjectContext 等
│   │   └── enums.py              # 状态枚举与约束
│   ├── data/
│   │   ├── group_table.py        # 样本/分组列识别（按取值排序）与分组筛选解析
│   │   ├── selection.py          # 统一数据子集选择 bioa.sample_selection/v1
│   │   ├── profiles.py / dataset_spec.py / profiler.py / adapter.py / interview.py / table_io.py
│   ├── skills/
│   │   ├── contract.py           # skill.md 契约解析/校验（inputs/params/outputs/environment/handoff）
│   │   ├── registry.py           # 技能发现（内置 + 社区目录）
│   │   └── installer.py          # --skill-install Git 仓库安装与契约校验
│   ├── agent/
│   │   ├── llm.py                # OpenAI 兼容 LLM（tool calling / JSON）
│   │   ├── tooling.py            # 技能契约 -> LLM 工具 schema
│   │   ├── planner.py            # LLM 规划与参数抽取、visual_metadata 上下文
│   │   ├── rules.py              # 确定性规则路由/抽取/降级
│   │   ├── style.py              # 可视化样式自然语言解析与合并
│   │   ├── extract.py            # FieldPatch / ProjectExtraction
│   │   ├── interview.py          # 缺失字段追问、确认/取消判断
│   │   ├── context.py            # 任务级 ScientificContext 与 readiness/proposal
│   │   ├── memory.py             # 项目级记忆、产物目录、对话历史
│   │   ├── interpret.py          # 结果模板/LLM 解读、结果问答
│   │   ├── retrieval.py          # 技能召回
│   │   └── project_chat.py       # 对话主流程：规划→上下文→提案→确认→执行→记忆
│   ├── execution/
│   │   ├── discovery.py          # 项目文件发现、角色/输入自动匹配
│   │   ├── preflight.py          # 输入体检/格式 profile 与适配规则
│   │   ├── adapters.py           # 输入规范化、转置、列重命名、去重等
│   │   ├── paths.py              # 数据目录允许列表与路径校验
│   │   ├── workspace.py          # 项目输出布局与 _runs 归档
│   │   ├── runner.py             # R 技能执行 glue、超时、环境变量、随机种子
│   │   ├── service.py            # execute_and_record：运行、提升产物、manifest、provenance
│   │   ├── env_manager.py        # 双轨分析环境：profile 解析、Mamba 懒创建、回退
│   │   ├── r_runtime.py          # R 运行时检测与安装指引/--install-r
│   │   ├── r_packages.py         # R 包安装（Conda 优先 / CRAN / Bioconductor / GitHub）
│   │   ├── replay.py             # run_manifest 驱动的历史复现
│   │   ├── file_preview.py       # 文件受限预览
│   │   ├── geo_metadata.py       # GEO series matrix 元数据解析/分组
│   │   └── plot_style.R          # R 绘图主题引擎与 metadata.json 生成
│   └── ui/
│       ├── tui.py / widgets.py / render.py / classic.py / clipboard.py
├── skills/                       # 27 个内置技能（skill.md + lib/analysis.R + 可选 resources）
├── tests/                        # 单元/集成/TUI Pilot/批处理回归
├── docs/                         # 开发、部署、路线图文档
├── envs/                         # [gitignored] Mamba 管理的分析环境 profile
├── data/                         # [gitignored] 数据库、日志、工作区、社区技能
├── Dockerfile / .dockerignore
├── install.sh                    # 安装脚本：--venv（uv）或 --conda 后端
├── pyproject.toml
└── README.md
```

## 3. 运行时主流程

```text
用户消息（TUI/CLI/服务层）
  → handle_project_chat()
      1. 加载项目持久上下文、会话、发现文件、产物目录、pending 提案
      2. 请求分类：
         - 取消 / 数据目录绑定 / 文件预览 / R 运行时或 R 包安装帮助
         - 问题问答（只读 memory + artifact previews）
         - 分析规划：
             LLM tool calling / JSON 规划 / 规则降级
             → ProjectExtraction（intent/skill/inputs/params）
      3. 样式微调：_apply_style_refinement() 解析 style/highlight/杂乱图简化，
         与上一轮 params/style/highlight 合并
      4. 任务上下文：_apply_extraction → _inherit_project_context
         （继承项目输入/参数/产物；特殊处理 style 对象合并）
      5. 查询缺失输入（规则匹配/LLM 匹配）；必要时追问
      6. _proposal_from_context()
         - compute_readiness + 数据子集选择（分组/样本筛选）+ 输入体检/适配（preflight/adapters）
         - 构建 proposal（inputs/params/defaults/warnings/adaptation/sample_selection）
         - 分析环境解析 EnvManager.resolve()：
             已有 profile 环境 / 已有可用 R / 需要懒创建 → 写入 analysis_environment + warning
         - 缺失 R 包预检 → missing_r_packages + warning
      7. 用户确认：_execute_task()
         - 根据 EnvManager 结果创建/补装 profile 环境（必要时）
         - legacy 模式缺失 R 包预装（Conda/CRAN/Bioc）
         - execute_and_record()：
             复制输入到 _runs/<run_id>/inputs（只读）
             生成 run_spec.json / run.R glue
             调用 Rscript 或 profile 环境 Rscript 执行技能
             bioa_finalize_outputs() 注入 style/figures/highlight，生成 metadata.json
             将所有产物扁平提升到统一结果目录（冲突时 <name>_<run_id>）
             写 run_manifest.json + ProvenanceRecord
         - 记录产物/摘要/参数到项目记忆，记录 last_run_id / latest_run:<skill>
         - 结果解读（LLM 或确定性模板），handoff 生成下一步任务
```

### 3.1 状态与数据模型

SQLite 表（`bioa/db/models.py`）核心：

| 表 | 作用 |
|---|---|
| `projects` | 项目（名称、data_root、时间） |
| `tasks` | 一次分析意图/任务（状态：understanding/interview/awaiting_execution_approval/executing/completed/failed/cancelled） |
| `scientific_contexts` / `context_revisions` | 任务级字段值、状态（file_verified/user_confirmed/agent_inferred/missing）、版本历史 |
| `project_contexts` / `project_context_revisions` | 项目级持久记忆（`input:*`、`param:*`、`params:<skill>`、`summary:<skill>`、`latest_artifact:*`、`last_run_id` 等） |
| `project_messages` / `conversation_messages` | 对话历史（含 proposal/result payload） |
| `artifacts` | 产物记录（kind、path、sha256、size、meta_json） |
| `provenance_records` | 运行/适配审计（`skill_run` payload 含 run_id、params、inputs、哈希、manifest_path、environment） |
| `data_inspections` / `project_files` | 输入体检与文件索引 |
| `executions` / `approval_records` / `analysis_plans` | 预留执行/审批/计划表 |

### 3.2 结果目录布局

项目模式（默认 `BIOA_OUTPUT_MODE=project`）：

```text
<用户指定目录，默认 <data_root>/BioA_results>/
├── <declared artifacts>          # 所有技能共享同一目录（无 <skill>/ 子目录）
├── metadata.json                 # 图表元数据（最新）
├── metadata_<skill>.json         # 每个绘图技能各自的元数据副本
├── run_manifest_<run_id>.json    # 每次运行的可复现清单
└── logs/<skill>.log
```

技术归档（`BIOA_DATA_DIR`）：

```text
data/workspaces/<project_id>/
├── _runs/<run_id>/
│   ├── inputs/          # 只读输入副本
│   ├── scripts/         # run.R + run_spec.json
│   ├── logs/run.log
│   ├── outputs/         # 声明产物 + metadata.json + run_manifest.json
│   └── run_manifest.json
├── normalized/          # 输入适配规范化副本
└── logs/
```

## 4. 技能契约规范（`skill.md`）

Frontmatter 必填：`name / version / language / description / triggers / entrypoint /
inputs / params / outputs / dependencies / validation`；可选：`timeout_hint`、`handoff`、
`environment`。

示例：

```yaml
---
name: differential_expression
version: 0.1.0
language: r
description: "Bulk RNA-seq differential expression (edgeR / limma / DESeq2)."
triggers: [差异, 火山图, differential]
entrypoint:
  file: lib/analysis.R
  call: run_de
inputs:
  required: [counts, group]
  properties:
    counts: {type: file, format: profile:counts_matrix}
    group: {type: file, format: profile:sample_group_table}
params:
  required: [contrast]
  properties:
    method: {type: string, enum: [auto, deseq2, edger, limma], default: auto}
    style:
      type: object
      default: {}
      properties:
        theme: {type: string, enum: [classic, minimal, nature, lancet, cell, dark, nejm, jama, aaas, jco], default: classic}
        # ...
outputs:
  - {artifact: de_result, kind: table, path: outputs/DE_result.csv, schema: {...}}
  - {artifact: de_summary, kind: report, path: outputs/de_summary.json, schema: {...}}
  - {artifact: volcano, kind: figure, path: outputs/volcano.png}
dependencies:
  r_packages: [edgeR, limma, ggplot2]
  r_optional: [DESeq2, ggrepel]
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true
handoff:
  - skill: enrichment_analysis
    when_outputs: [de_result]
    inputs: {de_result: de_result}
---
```

要点：

- 参数类型支持 `string / number / integer / boolean / object`；`object` 可递归定义
  `properties`、默认值、校验（当前用于 `style`）。
- 输入 `format: profile:*` 触发 `preflight.py` 方向/列名/样本/重复检查与
  `adapters.py` 自动修复（生成规范化副本，不改原文件）。
- `outputs` 在执行后被 `validate_outputs()` 校验存在、非空、表列/类型、JSON required keys。
- 绘图技能统一在 `params.style` 暴露样式对象；执行后 `bioa_finalize_outputs()` 注入
  `style/figures/highlight_genes` 并生成 `metadata.json`。
- `dependencies.r_packages` 使用逻辑包名；Conda 映射在 `r_packages.CONDA_PACKAGE_MAP` /
  `env_manager` 统一维护。

### 4.1 数据子集选择（Sample / Group Selection，跨技能一等能力）

用户可以在分析前从数据集中选择一部分样本/分组，不需要修改原始数据，也不需要
LLM 生成转换代码：

```text
❯ 请使用如下14例样本的基因表达数据进行PCA分析，即Cancer(10) + Benign(4)，剔除 Surveillance(1)
❯ 只使用样本 ST-1, ST-2, ST-5 做 PCA
❯ 使用 ST-1 到 ST-5 做质控
❯ 只保留 Cancer 和 Benign 组并排除 ST-15
❯ 只分析 Cancer 组的数据做 PCA
❯ 只分析其中两个分组（未指明时 BioA 列出可选分组并追问）
❯ 取消筛选，使用全部样本重新做 PCA
```

#### 架构与代码位置

| 层 | 位置 | 职责 |
|---|---|---|
| 列识别/分组解析 | `bioa/data/group_table.py` | 按实际取值与字段权重识别 sample/group 列（例如 `cancer_status` 优先于常量 `tissue`）；解析分组包含/排除、单分组/两组/“指定分组”与计数标注（`Cancer(10)`）；未指明分组时的澄清追问 |
| 统一选择 schema | `bioa/data/selection.py` | `bioa.sample_selection/v1`；解析样本 ID 列表、区间、排除、中英文表达；合并分组+样本约束；校验已持久化选择；生成展示文本 |
| 通用角色识别/预处理 | `bioa/data/preprocessing.py` | `inspect_input_roles` 识别矩阵（counts/expression/generic 数值矩阵）、分组表（canonical/generic metadata/traits）、样本表、目录；`build_selection_scope` 聚合可用分组/样本；`apply_sample_selection` 对**所有相关输入**同步过滤（矩阵列/行、元数据行），保留额外协变量列；宽表分组等先规范化的 fallback 在 preflight 完成 |
| 修复建议 | `bioa/data/remediation.py` | 按 issue code 输出可执行的处理建议（缺失值、重复基因/样本、样本 ID 不一致、`.xls`、series_matrix、ranked list 等），阻断消息附带“处理建议”；不静默修改数据语义 |
| 格式适配 | `bioa/execution/adapters.py`、`preflight.py` | XLSX 读取并转 CSV 规范化副本、`.xls` 明确提示另存；转置/注释列/宽表分组/列名/编码/样本对齐；重做 profile 复检 |
| 对话解析与持久化 | `bioa/agent/project_chat.py` (`_resolve_sample_selection`, `_adapt_inputs_if_needed`) | 从最新用户消息解析 selection 并写入任务上下文 `__sample_selection__`；后续“确认”沿用同一子集；支持“全部样本/取消筛选”恢复原始输入（`__sample_selection_origin__`）；预处理完成后自动构造对应认证技能 proposal |
| 确定性过滤入口 | `bioa/execution/preflight.py` (`_apply_sample_selection`, `prepare_input_adaptation(sample_selection=...)`) | 委托 preprocessing；在格式适配/QC/提案前筛选；输入格式不规范时先尝试确定性规范化再筛选 |
| 展示与审计 | proposal `sample_selection`、adaptation `records[].selection/preprocessing_stage`、`Artifact.meta_json.selection`、`ProvenanceRecord` | 方案卡片显示“样本筛选：保留分组…；预处理：先由 BioA 生成筛选副本…”；适配/产物/运行追溯记录筛选条件 |

`bioa.sample_selection/v1` 结构：

```json
{
  "schema": "bioa.sample_selection/v1",
  "keep_groups": ["Cancer", "Benign"],
  "excluded_groups": ["Surveillance"],
  "keep_samples": ["ST-1", "ST-2", "ST-5"],
  "excluded_samples": ["ST-15"],
  "explicit_sample_filter": true,
  "source_text": "只保留 Cancer 和 Benign 组并排除 ST-15"
}
```

- `keep_groups` / `excluded_groups` 针对分组表的分组标签；
- `keep_samples` / `excluded_samples` 针对样本 ID；显式样本筛选时设置
  `explicit_sample_filter=true`；
- 仅分组选择时可不出现 `keep_samples` 字段，由分组表成员推导实际样本；
- 选择结果在验证前与实际分组标签/样本 ID 做核对，匹配忽略大小写/空白/标点差异，
  不存在的分组/样本会返回可操作的错误。

#### 行为与安全保证

1. **原始文件只读**：过滤结果写入
   `data/workspaces/<project_id>/normalized/<skill>/<task_id>/selection/`，原始文件哈希不变；
2. **同步过滤**：分组/metadata/traits/样本表按组/样本过滤行（保留 batch 等额外列），
   表达矩阵按选中样本过滤列（转置矩阵过滤行）；非样本注释列保留，避免下游 R 脚本看到
   样本集合不一致；
3. **不掩盖数据质量缺陷**：空白分组行、空白样本行、缺失样本 ID、缺失表达值、重复基因等
   会阻断并提示修复，不允许用筛选或自动适配静默掩盖；
4. **跨技能自动生效**：声明矩阵（`counts_matrix`/`expression_matrix`）或通用表格
   （`generic_table`/`sample_group_table`/`sample_metadata`）的技能均可自动使用，
   如 batch_correction（counts + generic metadata）、wgcna_coexpression（generic expression +
   traits）；技能 R 脚本无需改动，也不需要新增 `params`；
5. **格式先处理再筛选**：XLSX 自动转 CSV 副本；宽表分组矩阵/非 UTF-8 等先确定性规范化
   再应用分组/样本筛选；`.xls` 等无法自动解析的格式阻断并给出另存建议；
6. **处理建议系统化**：`bioa/data/remediation.py` 按 issue code 生成具体步骤（例如缺失值不
   自动填补、重复基因需 annotation+policy、样本 ID 对齐示例、GEO series matrix 先拆分），
   在阻断消息中作为“处理建议”返回；
7. **子集充分性门禁（系统不变量）**：筛选后由 `subset_requirement_blockers` 检查技能
   `preconditions`（`min_samples` / `min_rows` / `min_genes` / `min_events` /
   `require_valid_contrast` / `allowed_scales`）及输入/QC 约束；满足时直接生成认证技能
   方案（正常审批执行），不满足时才阻断并返回“所选数据子集不满足技能…当前筛选…放宽筛选
   条件…”的提醒；绝不在子集失败时静默回退全量数据；
8. **跨场景通用**：矩阵、通用 metadata/traits/clinical 表、任意位置含样本 ID 列的长表
   （如 `Tumor_Sample_Barcode` / `cell_line_name`）以及仅含分组列的表格均支持；新增技能
   只要声明标准 profile 或使用可识别样本表即自动继承（见 `docs/ARCHITECTURE.md` §0）；
9. **探索性与确认性 QC 分级**：`explore_data` / `sample_clustering` / `deg_heatmap` /
   `normalize_expression` / `metadata_group_table` 以及 `inference_type=exploratory`
   的分析中，单样本分组只产生 WARNING，不再阻断 PCA/质控；确认性差异分析保持严格 BLOCKER；
10. **清除与恢复**：用户说“使用全部样本/取消筛选/清除筛选”时，上下文输入路径恢复到
    `__sample_selection_origin__` 记录的原始文件并删除筛选状态；
11. **测试**：`tests/test_data_selection.py`、`tests/test_group_selection_pca.py`、
   `tests/test_preprocessing_engineering.py` 与 `tests/test_universal_subset_selection.py`
   覆盖分组筛选、样本列表/区间/排除、中英文表达、分组+样本组合、单分组/未指明分组追问、
   纯 counts 技能、XLSX 转换与子集、`.xls` 建议、宽表分组先规范化后筛选、通用
   metadata/traits/表达矩阵/临床/ROC/MAF/drug-response 跨技能子集、任意位置样本列、
   group-only 表、全技能 profile 角色审计、子集不满足 preconditions/QC 的阻断提醒
   （min_samples/min_rows/min_events/DE 重复样本）、有效子集放行、对话提案与 14 样本 PCA
   端到端执行、结果富集目录输入自动匹配。

#### 扩展新技能时的约定

- 声明矩阵或通用表格输入即继承数据预处理/子集选择能力；不要在 R 脚本或新参数里重复实现
  自然语言筛选；
- R 脚本应继续以 `inputs$group` 的 `sample` 列对齐 `inputs$counts` 的样本列（现有技能已如此）；
- 若技能只需要 counts（无 group），仍支持显式样本 ID 筛选（按表达矩阵样本列/行过滤）；
  通用 metadata/traits 表要求含可识别样本列（如 sample/sample_id/样本），分组列可为
  group/condition/分组 或可按取值识别的注释列；
- 数据质量/设计问题应通过 `bioa/validation` 的 QC 分级处理，不要在适配器里静默删行。

## 5. 双轨环境管理（App uv + Analysis Mamba Profile）

### 5.1 分层

| 层 | 管理器 | 内容 |
|---|---|---|
| App Layer | `uv` / `.venv`（默认）或 `install.sh --conda` 单环境 | BioA 核心 Python 依赖（sqlalchemy/pydantic/textual/rich） |
| Analysis Layer | `mamba/micromamba/conda` | `BIOA_ENV_ROOT/<profile>` 下的 R 环境（按 profile 共享） |

Profile 定义在 `bioa/execution/env_manager.py`：

- `bioa-base`：基础 R + ggplot2/jsonlite/data.table/pheatmap/gridExtra/ggrepel
- `bioa-transcriptomics`：base + edgeR/limma/DESeq2/fgsea/org.Hs.eg.db/GO.db/AnnotationDbi
- `bioa-omics`：base + WGCNA/survival/pROC/igraph
- `bioa-singlecell`：base + r-seurat + scanpy/anndata/umap-learn（后续可选）

### 5.2 解析顺序（`EnvManager.resolve`）

1. `<env_root>/<profile>/bin/Rscript` 存在且所需 R 包齐全 → 使用 profile 环境（`backend=mamba`）；
2. `BIOA_ANALYSIS_ENV_BACKEND=auto` 且当前系统/激活 R 已满足技能 `r_packages` →
   使用当前 `Rscript`（`backend=legacy`，不强制迁移，兼容 Docker/已有服务器）；
3. 当前 R 缺失包/缺失 R 且存在 mamba/conda → `needs_create=True`；
   方案卡片 warnings 会提示“确认执行时自动创建/补装，可取消”；
4. 确认执行后 `EnvManager.ensure_env()`：
   - 文件锁 `<env_root>/.<profile>.lock`；
   - `mamba create -y -p <prefix> -c conda-forge -c bioconda r-base>=4.3 ...`；
   - 环境存在但缺包 → `mamba install -y -p <prefix> ... <缺失包>`；
   - 验证 R 包，未映射/conda 未提供包回落到 CRAN/Bioconductor（profile R library）；
   - 写 `<prefix>/.bioa_env.json`（format/version/spec_hash/包列表/R 版本/时间戳）；

5. mamba 不可用/创建失败 → legacy Rscript + `r_packages.install_r_packages()` 回退。

### 5.3 环境配置项

| 变量 | 默认 | 说明 |
|---|---|---|
| `BIOA_ENV_ROOT` | `<BioA>/envs` | profile 环境根目录 |
| `BIOA_ANALYSIS_ENV_BACKEND` | `auto` | `auto / legacy / mamba` |
| `BIOA_ANALYSIS_ENV_AUTOCREATE` | `true` | 确认执行时允许自动创建 profile |
| `BIOA_CONDA_MANAGER` | 自动检测 | mamba/micromamba/conda 路径 |
| `BIOA_PKG_BACKEND` | `auto` | R 包安装后端 `auto/conda/rscript` |
| `BIOA_CRAN_MIRROR` | 空 | 首选 CRAN 镜像；默认 cloud/tuna/ustc/aliyun |
| `BIOA_AUTO_INSTALL_R_PACKAGES` | `true` | 确认执行前自动补装缺失 R 包 |

### 5.4 无 R / `--init` / 安装命令

- `BioA --doctor`：检查 Python/技能库/数据目录/数据库/R 运行时/分析环境/必需包/可选包/LLM；
  识别已有 `envs/<profile>/bin/Rscript`，有 mamba/conda 但未建环境时仅告警不失败；
- `BioA --install-r [--dry-run]`：优先用 mamba/conda 创建 `bioa-base` 隔离环境（无需 sudo）；
  仅无 mamba 或 `BIOA_ANALYSIS_ENV_BACKEND=legacy` 时回退系统包管理器；
- `BioA --install-r-packages`：安装技能声明的必需 R 包（有 mamba 时按 profile 创建/补齐隔离环境，否则 CRAN/Bioc）；
- `BioA --init [--write-home-rprofile]`：检测环境，生成 `data/config/Rprofile`
  （清华 CRAN/Bioc 镜像）与 `data/config/setup_conda_env.sh`；默认不改家目录；
- `./install.sh` 默认 uv + `.venv`；`./install.sh --conda` 创建单 Conda 环境（Python+R）；
- `Dockerfile`：Miniforge 镜像，预装 Python/R/常用 R 包；数据挂载 `/data`、状态 `/data/bioa`。

### 5.5 安装脚本与 Docker 注意事项

- 非交互脚本不要依赖 `activate`，使用 `mamba run` / 绝对路径；
- 不覆盖用户 `~/.condarc` / `~/.Rprofile`（除非显式 `--write-home-rprofile`）；
- 安装命令使用 argv 列表而非 shell 拼接；
- Docker 内 `BIOA_DATA_DIR=/data/bioa`、`BIOA_DATABASE_URL=sqlite:////data/bioa/bioa.db`；
- `.env` 不构建进镜像，使用只读挂载或 `-e` 传入。

## 6. 可视化样式系统

- `plot_style.R`：主题（classic/minimal/nature/lancet/cell/dark/nejm/jama/aaas/jco）、
  配色（npg/lancet/nejm/jama/aaas/jco/okabe_ito/viridis/heat/set1/pastel/custom_blue_red）、
  背景（white/transparent/dark）、字体（sans/serif）、font_size/label_size/
  label_rotation/show_grid/width/height/dpi。
- `bioa/agent/style.py`：中英文解析（“换成 Nature 风格”“字体大一点”“取消标注”
  “太乱/标签重叠”“红蓝配色”等）与上一轮样式合并。
- `highlight_genes`：`visualize_de`（自动纳入 top N 外被标注基因并加粗标注）与
  `differential_expression`（火山图 ggrepel/geom_text）。
- 杂乱图简化：隐藏网格、旋转标签、`top_n` 最多 10、多高亮收敛为 1。
- 元数据：summary JSON 追加 `style/figures/highlight_genes` + `top_genes/logfc_range/
  padj_min` 等；生成 `metadata.json`（`bioa.visual_metadata/v1`）。

## 7. 可复现性、审计与安全

- `run_manifest.json`：每次运行记录 skill/version、task/project、params、
  输入路径与 SHA-256、artifact SHA-256、Python/R 版本、平台、random_seed（默认 1）、
  duration、exit_code、environment（backend/profile/prefix/spec_hash/manager）。
- `BioA --replay <run_id>`：优先使用归档 run workspace 输入副本并校验哈希，
  复用原参数与原环境 profile 重跑，逐产物比较 SHA-256。
- 输入副本复制后设为只读（0444）；R glue 在技能函数前 `set.seed(BIOA_RANDOM_SEED)`。
- 路径白名单（`execution/paths.py`）限制用户数据根；技能脚本固定，LLM 不生成代码。
- 对话审批流记录提案/确认；`ProvenanceRecord` 记录适配与运行。
- 已知安全边界：尚无内核级文件系统沙箱（bubblewrap/容器）；社区技能包含本地可执行脚本，
  仅应安装可信来源。

## 8. 命令行与 TUI

常用命令：

```bash
BioA                          # 全屏 TUI，自动恢复最近项目
BioA /path/to/data            # 绑定数据目录并启动 TUI
BioA -p demo -m "先做数据质控探索" --json
BioA --confirm / --cancel
BioA --init [--write-home-rprofile]
BioA --doctor
BioA --install-r [--dry-run]
BioA --install-r-packages
BioA --skill-install <git-url> [--skill-ref REF] [--skill-force]
BioA --replay <run_id> [--json]
BioA --new/--reset-project/--delete-project ... 
BioA --classic / --tui / --no-llm / --version
```

### 8.1 TUI 交互与终端约定（v0.2.1）

- **渲染与滚动**：历史消息每条仅生成 1 个正文 `CopyableStatic`（容器 + 正文 ≈ 2 个 Widget/消息），
  正文由 `bioa/ui/markdown_stream.py:render_streaming_markdown` 渲染为 Rich `Text`（不再使用
  Textual `Markdown` 产生数十个子 Widget）。流式刷新节拍 60 ms；文本立即更新，高度变化的布局
  重排节流（常规 0.12 s，>120 条消息 0.25 s），由 `_drain_progress` 调用
  `StreamingMessage.flush_pending_layout()` 触发。`StatusBar`/`_flash_status` 使用固定宽度
  槽位（CSS 40%/20%/40%）并 `update(..., layout=False)`，避免状态文本变化触发整屏重排。
  `Conversation.anchor()` 提供贴底跟随，用户上滚后自动释放，回到底部恢复。
- **选择与复制**：拖选松开自动复制（`BIOA_COPY_ON_SELECT=0` 关闭）；`Ctrl+Shift+C`/`Ctrl+Insert`/
  `Super+C` 显式复制（Composer 选区优先）；`Ctrl+C` 始终中断/清空/双击退出，不复制选区；
  `Shift` 修饰的鼠标事件由 App `on_event` 跟踪，不触发内部自动复制；右键仅在有选区时复制。
  F2 / Ctrl+Shift+S / `/select` 为终端原生选择模式（F2 为兼容键，`/select` 为主推荐）。
- **剪贴板**（`bioa/ui/clipboard.py`）：`copy_text_detailed` 先尝试本地 helper（argv 列表、
  `start_new_session`、0.5 s 写超时、捕获 stderr/returncode；xclip/xsel/wl-copy 超时视为选区
  持有者并分离，其他 helper 超时 kill 并失败），成功则跳过 OSC 52；否则在 `BIOA_OSC52≠0` 时
  发送一次 OSC 52（ST 终止符，tmux/screen 包装），并同步应用内剪贴板；`CopyOutcome.backend`
  记录传输方式。未确认终端支持 OSC 52 时 UI 使用警告措辞“已发送…未确认”，不假报已复制；
  `BIOA_OSC52=0` 可禁用 OSC 52。已知 OSC 52 终端包含 kitty/WezTerm/iTerm2/Ghostty/Alacritty/
  foot/VS Code/Windows Terminal（`WT_SESSION`）。
- **图片**（`bioa/ui/terminal_image.py` + `bioa/ui/widgets.py`）：对话内始终 half-block（Path B），
  由 worker 线程调用 `render_cached_preview`（缓存键 = 路径+mtime/大小+显示尺寸+协议+色彩模式，
  最多 32 项）；`BIOA_IMAGE_MAX_PIXELS`（默认 40M）/`BIOA_IMAGE_MAX_BYTES`（默认 64 MB）限制输入；
  caption 两行显示名称/协议、原图格式/尺寸/大小与 `/view` 提示/降级原因。`detect_terminal_capabilities`
  返回 `TerminalCapabilities`（terminal_program/is_ssh/is_tmux/supports_*/selected/detection_source/note），
  优先级：显式 `BIOA_IMAGE_PROTOCOL`（`auto` 表示自动）> tmux/screen 保守 `halfblock` > 启动探测
  `BIOA_DETECTED_IMAGE_PROTOCOL` > 本地环境变量启发式（SSH 下不信任）> `halfblock`；非法值告警并
  回退。启动探测在 Textual 接管 stdin 前执行，等待输入跳过、tmux 跳过、termios 必恢复，期间误触
  字符通过 `take_probe_pending_input()` 回填 Composer。`/view` 显式路径校验 allowlist/项目产物，
  原生全屏查看失败回退 `ImageViewerScreen`（worker 渲染、关闭恢复输入焦点）。`/terminal` 输出
  终端能力诊断面板。
- **测试**：`test_tui.py`、`test_tui_scroll_and_terminal_image.py`、
  `test_tui_interactive_upgrades.py`、`test_tui_experience_upgrades.py`、
  `test_tui_clipboard_v021.py`、`test_tui_performance_v021.py`、
  `test_terminal_capabilities_v021.py`；性能基准
  `tests/performance/benchmark_tui_transcript.py`（`--pty` 为真实 PTY 滚轮测量）；真实终端矩阵见
  `docs/engineering/TUI_TEST_MATRIX_v0.2.1.md`。

## 9. 测试体系

### 9.1 运行

```bash
cd /root/r_agent/BioA
.venv/bin/python -m pytest -q
.venv/bin/python tests/run_batch_tests.py     # 30 例自然语言批处理回归
```

当前环境注意：本机 R 4.5.3 / DESeq2 1.50.2 在少量合成数据上会出现
`estimateDispersionsFit` 环境性失败（原 HEAD 也复现）；其余测试与批处理用例通过。

### 9.2 测试分层

- 契约/注册表：`test_skills_contract.py`、`test_skill_md.py`、`test_skills_registry.py`
- 执行器/工作区/服务：`test_runner.py`、`test_workspace.py`、`test_execution_service.py`、
  `test_output_location.py`、`test_service_flow.py`、`test_project_cleanup.py`
- 输入泛化：`test_generalization_inputs.py`、`test_geo_supplementary.py`、
  `test_input_profiler_upgrades.py`、`test_metadata_group_skill.py`
- 数据子集选择：`test_data_selection.py`、`test_group_selection_pca.py`
- 在线数据夹具：`test_geo_download.py`、`test_tcga_download.py`
- Agent：`test_agent_context.py`、`test_agent_extract.py`、`test_agent_interview.py`、
  `test_agent_llm.py`、`test_agent_usability.py`、`test_project_agent_rules.py`、
  `test_regression_fixes.py`
- 环境/部署：`test_r_packages.py`、`test_r_runtime.py`、`test_env_config.py`、
  `test_env_manager.py`、`test_onboarding_market.py`
- 可视化与批处理：`test_visualization_style.py`、`test_de_skill_e2e.py`、
  `test_added_skills_e2e.py`、`test_advanced_skills_e2e.py`、`tests/run_batch_tests.py`
- 可复现：`test_reproducibility_replay.py`
- TUI/CLI：`test_cli_bioa.py`、`test_tui.py`、`test_tui_scroll_and_terminal_image.py`、
  `test_tui_interactive_upgrades.py`、`test_tui_experience_upgrades.py`、
  `test_tui_clipboard_v021.py`、`test_tui_performance_v021.py`、
  `test_terminal_capabilities_v021.py`

### 9.3 批处理用例

- `tests/cases_user_requests.json`：30 例（15 基础分析 + 10 单轮可视化 + 5 多轮）；
- `tests/run_batch_tests.py`：隔离环境 → 调用真实 CLI → 自动确认 → 校验
  skill/artifacts/PNG/metadata/style/highlight/可复现性 → 生成 `tests/report_final.md`。
- 最近一次结果：30/30 通过（100%）。

## 10. 扩展开发指南

### 10.1 新增内置/社区技能

1. 创建 `skills/<name>/skill.md` + `lib/analysis.R`；
2. `skill.md` 声明完整 frontmatter（含 `environment.profile`、`dependencies.r_packages`、
   `outputs` schema、`handoff` 如需要）；样本矩阵输入使用
   `format: profile:counts_matrix`、分组表使用 `format: profile:sample_group_table`
   即自动继承数据子集选择；
3. R 脚本入口签名 `run_<name>(inputs, params, output_dir)`，使用
   `bioa_theme_from_params` / `bioa_save_from_params` 等共享样式函数；
4. 添加测试：至少 `run_skill` 端到端、契约校验、路由/规则测试；
5. 通过 `BioA --doctor` 确认技能被发现；社区技能可用 `BioA --skill-install`。

### 10.2 新增绘图样式

- 在 `plot_style.R` 注册主题/配色并更新解析；
- 在 `bioa/agent/style.py` 增加自然语言映射与合并；
- 所有绘图 `skill.md` 的 `style` enum 同步（若新增可选值）；
- 增加 `test_visualization_style.py` 用例。

### 10.3 新增分析环境 Profile

- 在 `env_manager.py` 的 `ENV_PROFILES` 增加 profile（Conda 包名）；
- 将技能 `skill.md` 的 `environment.profile` 指向该 profile；
- 若引入新的 R 包，补充 `r_packages.CONDA_PACKAGE_MAP`；
- 测试：`profile_spec_hash`、懒创建 fake runner、依赖完整性检查。

## 11. 已知限制与后续方向

- 真实 Mamba 环境创建/镜像下载仍需在带 mamba/conda 的干净 Linux VM 上做集成验收；
- Dockerfile 已提供但 CI 尚未执行完整镜像构建；
- 单细胞 scanpy/Seurat 技能、SRA/PDB 直连、一致性聚类尚未实现；
- TUI 独立“一键安装”弹窗当前复用方案审批卡片；
- 尚无内核级文件沙箱；
- 完整路线图状态见 `docs/ROADMAP_STATUS.md`，部署策略见 `docs/DEPLOYMENT.md`，
  变更记录见 `docs/dev_changes.md`。

## 6. v1.0 新增模块（2026-12-22）

在保持既有流程兼容的前提下，新增以下分层模块：

- `bioa/data/`：DatasetSpec、Data Profile 注册表、DataProfiler、DataAdapter、
  DataInterviewer（Phase 1，详见 `docs/DATA_STANDARD.md`）。
- `bioa/skills/base.py`、`bioa/skills/executor.py`：BaseSkill / SkillResult /
  SkillExecutor 生命周期（Phase 2，详见 `docs/SKILL_SPECIFICATION.md`）。
- `bioa/validation/`：Pre/Post-analysis Scientific QC（Phase 3）。
- `bioa/benchmark/` + `benchmarks/`：基准案例与运行器；`BioA --benchmark`。
- `bioa/results/`：AnalysisResult、ArtifactStore、Provenance；
  `execute_and_record` 每次运行额外写入 `dataset_spec.json`、结果索引与 result_id。
- `bioa/presentation/`：StyleSpec、Renderer Registry（10 个 SVG Renderer）、
  FigureManager、ResultInterpreter、ReportBuilder（Phase 5）。
- `bioa/core/`：统一错误、TaskIntent/AnalysisPlan Schema、任务状态机、
  ClarificationManager、分层 ContextManager、Plan Card、WorkflowEngine（Phase 6–7）。
- CLI：`--benchmark`、`--inspect-data`。

整体架构见 `docs/ARCHITECTURE.md`，任务清单见 `docs/DEVELOPMENT_BACKLOG.md`。

### 对话主流程中的 DataInterviewer 与 Workflow

- 数据访谈：`bioa/agent/dataset_flow.py::build_dataset_flow` 在
  `_proposal_from_context` 中运行，构建 `DatasetSpec` 并调用 `DataInterviewer`。
  需要澄清时把问题状态存入项目上下文 `data_interview:<task_id>`，用户下一条消息
  由 `_handle_data_interview_answer_turn` 解析（尺度、分组、方法兼容性）并恢复提案。
- 工作流：`_is_workflow_request` 识别请求 → `_handle_workflow_request` /
  `_continue_workflow_planning` 基于主技能提案构建并保存 `WorkflowPlan` →
  提案审批 → `_handle_workflow_confirm` / `_execute_workflow_plan` 用 `WorkflowEngine`
  逐步调用 `execute_and_record`，解析 `@step_id:artifact` 上游产物引用，汇总结果并
  记录 provenance（`workflow_run`）。失败后可通过“继续工作流”调用
  `_handle_workflow_resume` 从 checkpoint 续跑（跳过已成功步骤）。
