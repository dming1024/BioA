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
         - compute_readiness + 输入体检/适配（preflight/adapters）
         - 构建 proposal（inputs/params/defaults/warnings/adaptation）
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
             提升产物到 BioA_results/<skill>/（冲突时 <name>_<run_id>）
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
<data_root>/
└── BioA_results/                 # 用户可见结果根目录（含 .bioa_results 标记）
    ├── <skill>/
    │   ├── <declared artifacts>
    │   ├── metadata.json                  # 绘图技能伴随元数据
    │   ├── run_manifest_<run_id>.json     # 每次运行的可复现清单
    │   └── logs/<skill>.log
    └── logs/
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

TUI 学习/回归参考 `tests/test_tui.py`（Textual Pilot 无头测试）。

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
- 在线数据夹具：`test_geo_download.py`、`test_tcga_download.py`
- Agent：`test_agent_context.py`、`test_agent_extract.py`、`test_agent_interview.py`、
  `test_agent_llm.py`、`test_agent_usability.py`、`test_project_agent_rules.py`、
  `test_regression_fixes.py`
- 环境/部署：`test_r_packages.py`、`test_r_runtime.py`、`test_env_config.py`、
  `test_env_manager.py`、`test_onboarding_market.py`
- 可视化与批处理：`test_visualization_style.py`、`test_de_skill_e2e.py`、
  `test_added_skills_e2e.py`、`test_advanced_skills_e2e.py`、`tests/run_batch_tests.py`
- 可复现：`test_reproducibility_replay.py`
- TUI/CLI：`test_cli_bioa.py`、`test_tui.py`

### 9.3 批处理用例

- `tests/cases_user_requests.json`：30 例（15 基础分析 + 10 单轮可视化 + 5 多轮）；
- `tests/run_batch_tests.py`：隔离环境 → 调用真实 CLI → 自动确认 → 校验
  skill/artifacts/PNG/metadata/style/highlight/可复现性 → 生成 `tests/report_final.md`。
- 最近一次结果：30/30 通过（100%）。

## 10. 扩展开发指南

### 10.1 新增内置/社区技能

1. 创建 `skills/<name>/skill.md` + `lib/analysis.R`；
2. `skill.md` 声明完整 frontmatter（含 `environment.profile`、`dependencies.r_packages`、
   `outputs` schema、`handoff` 如需要）；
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
