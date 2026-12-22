# BioA

**终端优先的生物信息学分析 Agent** —— RDA 的命令行 / TUI 迭代版。

BioA 保留 RDA 的核心分析能力（LLM 意图路由、技能契约、R 脚本执行、输入体检与适配、
项目级持续上下文、确认后执行），**移除网页前端与 HTTP 服务层**，把全部体验收敛到终端：

- 任意目录输入 `BioA` 即启动全屏 TUI，自动恢复最近项目（首次自动创建 `default`）；
- TUI 参考 Claude Code 的交互：滚动对话、Markdown 结果、思考动画、斜杠命令自动补全、
  待确认方案卡片、可折叠项目侧栏（默认隐藏，按需展开）、精简状态栏与快捷键；
- 同时提供单次命令、`--json` 脚本模式和 `--classic` 纯文本回退；
- 核心统计始终由 `skills/<name>/lib/analysis.R` 中的预置脚本完成，LLM 只负责
  意图规划、参数抽取与结果解读，不生成或修改分析代码。

---

## 1. 与 RDA 的主要变化

| 维度 | RDA | BioA |
|---|---|---|
| 交互入口 | Web 工作台 + HTTP API + CLI | 全屏 TUI + 经典 CLI + 单次命令 |
| 启动方式 | `cd backend && .venv/bin/python -m app.cli --project demo` | 任意目录直接 `BioA` |
| 项目选择 | 每次必须 `--project` | 自动恢复最近项目；首次自动建 `default` |
| 网页/HTTP | FastAPI + React/Vite | 已移除，无 Web 依赖 |
| 配置前缀 | `RDA_` | `BIOA_`（相对路径固定在 BioA 根目录，不依赖启动目录） |
| 运行依赖 | FastAPI / Uvicorn / SQLAlchemy / React | SQLAlchemy + Textual + Rich（无 FastAPI） |
| 分析能力 | 7 个内置技能、输入自适配、上下文继承、LLM 工具调用/规则降级 | 保留并新增 `geo_download`、`metadata_group_table`、`expression_import`、`tcga_download`、`deg_heatmap`、`normalize_expression`、`batch_correction`、`gene_id_convert`（共 15 个） |
| 终端界面 | 简单 `input()` REPL | Textual 全屏 TUI + 经典 REPL 回退 |

---

## 2. 快速开始

```bash
# 在任意目录直接启动 TUI
BioA

# 把数据目录绑定到当前项目并启动 TUI
BioA /path/to/data

# 指定项目（不存在会自动创建）
BioA -p demo

# 单次模式：发送需求（项目缺省时自动使用最近项目 / default）
BioA -m "比较 treated 和 control 做差异分析，用 edger"

# 确认待执行方案 / 取消
BioA --confirm
BioA --cancel
```

> 本机已经安装 `BioA` 命令（`~/.local/bin/BioA -> /root/r_agent/BioA/.venv/bin/BioA`）。
> 迁移或重装后在本目录执行 `./install.sh` 即可重新建立虚拟环境并注册命令。

### 2.1 启动与绑定项目路径

建议把项目目录（原始数据所在目录）绑定为项目的 `data_root`；绑定后所有用户可见产物默认写入
`<项目目录>/BioA_results/`，原始数据保持只读不被修改。

```bash
# 方式 1：把项目目录绑定到当前/最近项目并启动 TUI（首次会自动建 default 项目）
BioA /path/to/my_project

# 方式 2：指定项目名（不存在会自动创建）并绑定数据目录
BioA -p my_rnaseq --data-root /path/to/my_project

# 方式 3：先创建项目，再启动
BioA --new my_rnaseq --data-root /path/to/my_project
BioA -p my_rnaseq

# 查看项目列表 / 当前绑定情况
BioA --list-projects
```

也可以进入 TUI 后再绑定：

```text
❯ 我的数据目录是 /path/to/my_project
❯ /new my_rnaseq /path/to/my_project
❯ /use my_rnaseq
❯ /status
```

首次使用直接发送分析需求、由 Agent 追问数据目录也可以：

```text
❯ 帮我做差异分析
（Agent 追问数据目录） ❯ /path/to/my_project
```

单次命令行模式同样支持绑定（随后确认执行）：

```bash
BioA -p my_rnaseq --data-root /path/to/my_project \
  -m "先做数据质控探索"
BioA -p my_rnaseq --confirm
```

绑定后的目录布局：

```text
/path/to/my_project/
├── counts.csv / group.csv ...     # 用户原始数据（只读）
└── BioA_results/                  # 默认结果目录（可用 BIOA_RESULTS_DIRNAME 修改）
    ├── differential_expression/   # DE_result.csv, de_summary.json, volcano.png
    ├── enrichment_analysis/
    ├── explore_data/
    ├── logs/
    └── .bioa_results              # 标记文件：输入发现自动跳过该目录
```

若项目未绑定数据目录、目录不可写，或设置 `BIOA_OUTPUT_MODE=app`，会回退到安装目录的
`data/workspaces/` 旧布局。旧项目已有的 workspace 产物会在下一次对话/执行时自动迁移到
项目的 `BioA_results/` 并更新产物记录与历史消息中的路径。

---

## 3. TUI 使用说明

### 3.1 界面布局

```text
✻ BioA  terminal agent        项目 demo · /data/rnaseq · 待确认        ● deepseek-flash
┌ 对话时间线 ────────────────────────────────────────────────────────────────┐
│  欢迎页（精简） / 历史记录 / 用户消息                                      │
│  ⏺ ✻ BioA 回复（Markdown）                                                │
│  ╭─ 待确认分析方案 ──────────────────────────────╮                        │
│  │ 技能 / 输入 / 参数 / 默认项 / 输入适配        │                        │
│  │ [确认执行]  [取消]                            │                        │
│  ╰────────────────────────────────────────────────╯                        │
└─────────────────────────────────────────────────────────────────────────────┘
┌ 输入框（/ 弹出命令补全） ───────────────────────────────────────────────────┐
│ Enter 发送 · Ctrl+J 换行 · ↑↓ 历史 · / 命令 · Ctrl+B 侧栏 · Ctrl+C 复制/退出 │
└─────────────────────────────────────────────────────────────────────────────┘
● 就绪                                                    demo     deepseek-flash
```

> 默认布局不显示侧栏、数据文件列表和上下文面板，保持接近 Claude Code 的简洁体验；
> `Ctrl+B` 或 `/sidebar` 可按需展开项目面板，`/files`、`/artifacts`、`/context`、
> `/status` 查看更详细的项目信息。

- 界面采用简洁的 Claude 风格：默认隐藏侧栏与上下文面板，启动后只显示项目标题、欢迎提示、
  对话时间线和输入框；需要时用 `Ctrl+B` 或 `/sidebar` 展开项目面板，用 `/files`、
  `/artifacts`、`/context`、`/status` 按需查看项目信息。
- 启动时自动加载当前项目最近 60 条历史记录；若退出时存在待确认方案，会恢复为可确认的卡片。
- 输入框支持类似 bash 的历史回溯：`↑` / `↓` 切换此前发送过的输入（含斜杠命令），按项目持久化
  到 `<data_dir>/input_history/`，重启后仍可用；按 `Esc` 可关闭斜杠补全菜单后继续回溯。
- 全部可见对话内容（用户消息、Markdown 回复、方案卡片、系统面板等）均可复制：鼠标拖动选中后
  按 `Ctrl+C` / `Ctrl+Shift+C`，或使用 `/copy` 复制整段对话历史、`/copy last` 复制最后一条回复。
- 执行期间显示 `✻ BioA 正在思考… (秒)` 动画，界面保持可滚动。

### 3.2 待确认方案

分析不会自动执行。信息齐全后出现方案卡片，列出技能、输入文件、参数、默认项与
输入适配计划；以下任一方式确认后才会运行 R 脚本：

- 点击 **确认执行** 按钮；
- 在输入框回复 `确认` / `y` / `确认无误` 后回车；
- 输入 `/confirm`。

取消方式：点击 **取消**、回复 `取消`、或输入 `/cancel`。在待确认状态直接回复补充要求
（如“padj 改成 0.1”）会修改方案并生成新卡片，旧卡片标记为“已被新方案替换”。

### 3.3 斜杠命令

输入 `/` 弹出补全菜单，`↑/↓` 选择、`Tab` 或 `Enter` 补全，`Esc` 关闭。

| 命令 | 说明 |
|---|---|
| `/help` | 帮助与快捷键（也可按 `F1`） |
| `/new <名称> [数据目录]` | 新建并切换项目 |
| `/use <名称\|ID>` | 切换或恢复已有项目 |
| `/projects` | 列出全部项目 |
| `/delete <名称\|ID> [--yes] [--purge-results]` | 删除项目及其 BioA 记录（首次只显示预览，加 `--yes` 才执行；原始数据目录保留，`--purge-results` 同时删除 `BioA_results`） |
| `/reset [名称\|ID] [--yes] [--purge-results]` | 清空项目历史/上下文/任务/产物记录（保留项目本身与数据目录；默认当前项目） |
| `/files` | 列出当前项目发现的数据文件（角色、大小、列名） |
| `/context` | 查看已确认的上下文记忆 |
| `/artifacts` | 列出分析产物 |
| `/tasks` | 列出任务记录 |
| `/attach <key>=<path>` | 为下一条消息附加输入文件，如 `/attach counts=/data/counts.csv` |
| `/clear-attach` | 清空待发送附件 |
| `/confirm` / `/cancel` | 确认执行 / 取消待确认方案 |
| `/status` | 项目、模型、目录、统计与待确认状态 |
| `/sidebar` | 展开 / 收起侧栏 |
| `/copy [all\|last]` | 复制全部对话历史（默认）或最后一条助手回复到剪贴板 |
| `/clear` | 清空当前屏幕显示（不删除项目历史） |
| `/exit`（`/quit`） | 退出 |

### 3.4 快捷键

| 按键 | 作用 |
|---|---|
| `Enter` | 发送消息；斜杠菜单打开时补全命令 |
| `Ctrl+J` / `Alt+Enter` | 输入框内换行 |
| `↑` / `↓` | 回溯上一条 / 下一条历史输入（类似 bash） |
| `Tab` | 补全斜杠命令 |
| `Esc` | 关闭斜杠菜单 |
| `Ctrl+B` | 展开 / 收起项目侧栏 |
| `Ctrl+L` | 清空对话显示 |
| `Ctrl+C` | 有选中内容时复制选中文本；无选中时清空输入；输入为空时连续两次退出 |
| `Ctrl+Shift+C` / `Cmd+C` | 复制当前选中文本（对话区与输入框均可） |
| `Ctrl+D` | 退出 |
| `F1` | 帮助面板 |

### 3.5 典型流程

```text
❯ 比较 treated 和 control 做差异分析，用 edger
⏺ ✻ BioA · 已生成待确认方案（输入自动发现 counts.csv / group.csv）
  ╭─ 待确认分析方案 ─ ... [确认执行] [取消]
❯ 确认
  ⏺ ✔ BioA · 分析结果（Markdown 解读 + 产物表：de_result / de_summary / volcano）
❯ 对结果做富集分析
  （自动继承上游 de_result，生成新方案）
❯ 结果有哪些显著基因？
  （直接基于记忆与产物问答，不重跑分析）
```

### 3.6 安装 R 包

直接用自然语言提出即可，例如：

```text
❯ 帮我安装 R 包 pROC
❯ 安装 ggplot2 和 limma
❯ 缺少 WGCNA 包，帮我装上
❯ install.packages("BiocManager")  # 也识别 install.packages(...) / BiocManager::install(...)
```

安装器会先检测已安装状态，再依次尝试多个 CRAN 镜像与 Bioconductor（以及 `owner/repo`
形式的 GitHub 包），每次尝试后都会重新验证 `requireNamespace()`，直到安装成功；如果遇到
明显的环境冲突（例如 R 版本不满足包要求、缺少系统编译库、R 库目录不可写）会停止重试并给出
明确原因。若某个分析技能在执行时因缺少 R 包失败，BioA 也会自动尝试安装缺失包并重试执行。

---

## 4. 命令行 / 脚本模式

```bash
# 单次发送，自动使用最近项目（首次创建 default）
BioA -m "先做数据质控探索"

# 指定项目与数据目录
BioA -p demo --data-root /path/to/data -m "比较 treated 和 control 做差异分析"

# 附加输入文件（key 对应技能输入名）
BioA -p demo -m "帮我做差异分析" \
  --attach counts=/data/counts.csv --attach group=/data/group.csv

# 显式指定技能
BioA -p demo -m "分析一下" --skill differential_expression

# 确认 / 取消
BioA --confirm
BioA --cancel

# JSON 输出（便于脚本解析）
BioA -p demo -m "先做数据质控探索" --json | jq .state
BioA --confirm --json | jq '.artifacts[].path'

# 本次强制规则模式（不调用 LLM）
BioA --no-llm -m "比较 treated 和 control 做差异分析"

# 纯文本交互模式（不进入全屏 TUI），支持管道输入
BioA --classic
BioA --classic <<'EOF'
/files
先做数据质控探索
/confirm
/exit
EOF

# 项目管理与环境检查
BioA --new demo --data-root /path/to/data   # 仅创建（再输入 BioA -p demo 进入）
BioA --list-projects
BioA --doctor
BioA --version

# 清理项目（首次不带 --yes 只显示将清理的统计信息与路径）
BioA --reset-project demo                 # 预览重置
BioA --reset-project demo --yes           # 清空历史/任务/产物记录（保留项目与数据）
BioA --reset-project --yes                # 重置最近项目
BioA --delete-project demo                # 预览删除
BioA --delete-project demo --yes          # 删除项目及 BioA 记录，保留原始数据与 BioA_results
BioA --delete-project demo --yes --purge-results  # 同时删除数据目录下的 BioA_results
```

清理语义：

- `/reset` / `--reset-project`：清空该项目的对话消息、上下文记忆（保留已确认的数据目录）、
  任务、产物、文件索引、输入历史和运行工作区；项目本身与 `data_root` 保持不变。
- `/delete` / `--delete-project`：删除项目记录及上述 BioA 数据；正在查看的项目被删除后，
  TUI 会自动切换到下一个项目（没有项目时重建 `default`）。
- 两种操作都**不会删除 `data_root` 中的原始数据**；默认保留 `BioA_results/`，只有显式加上
  `--purge-results` 才会删除该结果目录。
- 首次执行不带 `--yes` 时只展示预览（消息/任务/产物数量、将清理的路径），不会修改任何数据。

说明：

- 位置参数若为**已存在目录**，会绑定为当前项目的数据目录并启动 TUI；否则视为单次消息。
- 非交互环境（stdin/stdout 非 TTY）自动使用经典模式。
- `--json` 返回字段：`state / intent / action / skill / task_id / message_type /
  assistant / proposal / question / artifacts / execution / degraded / note`。
- 单次模式下 `--confirm` 在没有待确认方案时也会返回精简结果，不会崩溃。

---

## 5. 配置

配置读取顺序：进程环境变量 > `<BioA>/.env`。所有相对路径均相对 BioA 根目录解析，
因此从任何目录运行 `BioA` 行为一致。

当前 `.env` 已从 RDA 本地配置迁移 LLM 设置（`BIOA_` 前缀）；`.env` 已被 `.gitignore`
忽略，不会提交密钥。模板见 `.env.example`。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `BIOA_ENV` | `dev` | 设为 `test` 时跳过日志初始化 |
| `BIOA_DATA_DIR` | `<BioA>/data` | 数据库、日志、工作区根目录 |
| `BIOA_DATABASE_URL` | `sqlite:///<BioA>/data/bioa.db` | SQLite 连接串 |
| `BIOA_SKILLS_DIR` | `<BioA>/skills` | 技能库目录 |
| `BIOA_ALLOWED_DATA_ROOTS` | 空 | 兼容用的额外允许根目录（冒号分隔）；正常数据目录通过对话确认 |
| `BIOA_LLM_PROVIDER` | `disabled` | `disabled` / `openai` / `deepseek` / `ollama` |
| `BIOA_LLM_BASE_URL` | 空 | OpenAI 兼容接口地址 |
| `BIOA_LLM_MODEL` | 空 | 模型名 |
| `BIOA_LLM_API_KEY` | 空 | API Key（本地 Ollama 可留空） |
| `BIOA_LLM_TIMEOUT_SEC` | `60` | LLM 请求超时（秒） |
| `BIOA_LOG_LEVEL` | `INFO` | 日志级别（写入 `<data_dir>/logs/bioa.log`，不污染 TUI） |
| `BIOA_OUTPUT_MODE` | `project` | 结果输出位置：`project` 写入项目数据目录的 `BioA_results/`；`app` 使用安装目录 `data/workspaces/` 旧布局 |
| `BIOA_RESULTS_DIRNAME` | `BioA_results` | 项目数据目录下的结果子目录名（仅 `output_mode=project` 生效） |
| `BIOA_CRAN_MIRROR` | 空 | 优先尝试的 CRAN 镜像（未设置时依次使用 cloud.r-project.org、清华、中科大镜像） |

LLM 未配置或调用失败时，所有编排自动降级到确定性规则模式，仍可离线完成常用流程。

### 环境检查

```bash
BioA --doctor
```

检查 Python、技能库、数据目录、数据库、R 运行时、技能声明的 R 必需/可选包、LLM 配置，
不打印 API Key。

---

## 6. 内置技能

技能以 `skill.md` 为唯一权威定义，启动/请求时自动扫描 `skills/`。

| 技能 | 作用 | 主要输入 | 主要产物 |
|---|---|---|---|
| `explore_data` | 质控与探索（PCA、样本 QC） | `counts`, `group` | `sample_qc`, `qc_summary`, `pca` |
| `differential_expression` | 差异表达（edgeR / limma / DESeq2） | `counts`, `group`；参数 `contrast` | `de_result`, `de_summary`, `volcano` |
| `visualize_de` | 差异结果可视化（top 基因条形图） | `de_result`（可继承上游） | `top_genes`, `viz_summary`, `top_genes_bar` |
| `deg_heatmap` | 差异基因聚类热图（log2-CPM / z-score，按分组注释） | `counts`, `group`, `de_result` | `deg_genes`, `deg_heatmap_summary`, `deg_heatmap` |
| `normalize_expression` | 标准化表达矩阵（TMM/CPM log2-CPM，或带基因长度的 TPM）与 PCA | `counts`，可选 `group`、`gene_lengths` | `normalized_matrix`, `normalize_summary`, `normalized_pca` |
| `batch_correction` | 去除批次效应（limma removeBatchEffect，保留生物学分组） | `counts`, `metadata`（含 batch 列） | `corrected_matrix`, `batch_summary`, `pca_before_after` |
| `gene_id_convert` | 基因 ID 转换（Ensembl/Symbol/Entrez/RefSeq/UniProt，离线 org.Hs.eg.db） | `gene_table` | `converted_table`, `conversion_summary` |
| `enrichment_analysis` | 过表达富集 ORA（GMT / 离线 GO） | `de_result`, 可选 `gene_sets` | `enrichment_result`, `enrichment_summary`, `enrichment_plot` |
| `gsea_prerank` | 预排序 GSEA（fgsea） | `de_result`, 可选 `gene_sets` | `gsea_result`, `gsea_summary`, `gsea_plot` |
| `sample_clustering` | 样本聚类与相关性热图 | `counts`, `group` | `sample_correlation`, `sample_clusters`, `clustering_summary`, `correlation_heatmap` |
| `geo_download` | 按 GSE 编号从 NCBI GEO 下载数据 | 无；参数 `accession`（如 `GSE10072`） | `series_matrix`, 可选 `supplementary`（多文件）, `soft_metadata`, `download_manifest` |
| `geo_series_matrix_extract` | GEO 数据预处理（元数据/表达矩阵/分组表） | `series_matrix`，可选 `counts`、`annotation`；参数 `group_field`、`sample_id_source`、`expression_source`、`duplicate_gene_policy` | `counts`（可选）, `sample_metadata`, `characteristics_fields`, 可选 `group`, `extract_summary` |
| `metadata_group_table` | 任意样本元数据表 → 对齐 counts 的 `sample,group` 表（含 TCGA barcode 缩写对齐） | `metadata`，可选 `counts`；参数 `group_field`、`sample_column` | `group`, `group_summary` |
| `expression_import` | 异构表达数据导入（TCGA/宽矩阵/逐样本文件目录 → 标准矩阵 + 分组表） | `source`（矩阵文件或逐样本文件目录），可选 `metadata`；参数 `group_from`、`group_field`、`gene_column`、`value_column`、`fill_missing` 等 | `counts`, 可选 `group`, `sample_metadata`, `import_summary` |
| `tcga_download` | 按 TCGA 项目从 GDC API 下载开放表达定量文件（默认 STAR - Counts） | 无；参数 `project`（如 `TCGA-LUAD`）、`workflow`、`sample_types`、`max_files`、`max_total_mb`、`base_url` | `expression_files`（逐样本 TSV）, `sample_metadata`, `download_manifest` |

- 输入体检与自适配：`format: profile:*` 声明会在执行前校验方向/转置、分隔符、列名、
  样本对齐、重复/空值等；可修复时生成规范化副本（原文件只读）并记录来源。
  宽矩阵中的非表达注释列（`gene_name` / `gene_type` / `Entrez_Gene_Id` 等）会被自动识别并
  剔除；TCGA barcode 的 12/15/16 位缩写会做唯一化别名对齐；输入声明 `type: path` 时
  可直接接受目录（例如逐样本表达文件目录）。
- 连续分析：同一项目内自动继承已确认输入、参数与最新上游产物（如 `de_result`），
  支持“把差异结果画图”“对结果做富集”。
- 通用 handoff：`skill.md` 可声明 `handoff`（目标技能、所需产物与输入映射），上游执行成功后
  自动创建下游任务、绑定产物并追问缺失参数；缺失的输入会按目标输入 profile 从项目 artifacts
  中自动解析（不依赖硬编码技能名）。
- 文件查看：请求“查看 group_table.csv”会直接返回受限预览，不误触发分析。
- 结果问答：基于项目记忆与产物摘要回答显著基因、top 通路、离群样本、产物路径等。

### GEO 数据下载（`geo_download`）

```text
❯ 下载 GSE10072 的 GEO 数据
  → geo_download：下载 matrix/GSE10072_series_matrix.txt.gz 与 suppl/ 下的 processed 补充文件
❯ 把下载的 series_matrix 拆分为表达矩阵，按 group 字段分组
  → geo_series_matrix_extract（自动继承上一步的 series_matrix 产物）
❯ 比较 treated 和 control 做差异分析，用 edger
```

- 必填参数只有 `accession`（`GSE` + 数字，大小写不敏感；如 `GSE10072`），规则模式会自动识别。
- `supplementary`：`processed`（默认，下载 `suppl/` 下除 `*_RAW.tar` 与 `filelist.txt` 外的文件）、
  `all`（包含 RAW 归档）、`raw`（仅 `*_RAW.tar`）、`none`（只下 series matrix）。
- `supplementary_pattern`：对补充文件名的可忽略大小写正则过滤（如 `counts|tpm`）。
- `include_soft=true`：额外下载 `<GSE>_family.soft.gz`。
- `max_file_mb`：单文件大小上限（默认 500 MiB，`0` 表示不限制）；超限的补充文件跳过并记入
  `skipped`/`warnings`，主 series matrix 超限则报错并提示调高上限。
- `base_url`：默认 `https://ftp.ncbi.nlm.nih.gov/geo/series`，可切换镜像或本地测试服务。
- 多平台 GSE 的全部 series matrix 会保存在 `series_matrix_files/`（逐个登记产物），主矩阵
  （文件名排序第一个）复制为固定的 `series_matrix` 产物，供下游 `geo_series_matrix_extract` 直接使用。
- 下载清单 `download_manifest.json` 记录原始文件名、URL、大小、MD5、下载/跳过文件与警告。
- 仅提供补充 counts 的 GSE（series matrix 只有样本元数据、表达表为 0 行）：
  `geo_series_matrix_extract` 可把补充 counts 作为 `counts` 输入（或 `expression_source=counts`），
  自动按 `!Sample_title`/GSM 对齐样本、丢弃空/NA 基因 ID、聚合重复基因、推断表达值类型，
  并按 `group_field` 生成与 counts 列名一致的分组表；执行后通过 handoff 自动续接差异分析。
- 输入适配会自动丢弃基因 ID 为空/NA 的行、按行求和合并重复基因名、对齐 counts/group 样本名
  （忽略空白/大小写差异）；对比参数 `contrast` 支持含空格的组名（空格与下划线等价）。
- 真实 NCBI 下载较慢时依赖网络；技能超时为 1800 秒（`timeout_hint`）。

### 异构表达数据导入（`expression_import`）

```text
❯ 导入 TCGA 表达矩阵并做差异分析
  → expression_import：自动识别 TCGA barcode（Tumor/Normal）、剔除 gene_name/gene_type
    注释列与非计数提示；通过 handoff 续接 differential_expression
❯ 合并样本表达文件并做差异分析
  → expression_import（source=项目数据目录）：合并目录中每个样本一个的表达文件，
    按子目录/文件名前缀（或 metadata）生成分组表，再续接差异分析
```

- `source`：既可以是单个宽矩阵文件，也可以是逐样本表达文件目录（CSV/TSV/TXT/
  `.counts`/`.star_counts` 及其 `.gz`，支持无表头 HTSeq counts 与带 `N_*` 汇总行的
  GDC STAR counts；多数值列时自动选择 `unstranded`/`expected_count`/`count`/`value`
  或由 `value_column` 指定；目录中的样本注释表会被跳过并记入 warnings）。
- 宽矩阵：支持标准方向与转置方向（`sample` 列名但行为基因的 Xena 风格也能正确识别），
  自动丢弃非数值/已知注释列，空/`NA` 基因 ID 丢弃、重复基因默认按行求和。
- 分组来源 `group_from`：`metadata`（临床/样本表，支持 TCGA patient/sample 缩写对齐）、
  `barcode`（TCGA 01–09 → Tumor、10–14 → Normal、20+ → Control）、`directory`（父子目录名）、
  `filename`（文件名前缀/去序号）、`group_regex` 或 `none`。
- 逐样本合并缺失基因默认 `fill_missing=zero`（摘要记录填充数量），也可用
  `intersection` 只保留所有文件共有基因或 `error` 报错。
- 产物：`counts`（`expression_matrix.csv`）、可选 `group`（`group_table.csv`）、
  `sample_metadata.csv` 与 `import_summary.json`；非计数表达值会记入摘要，下游差异分析
  自动建议 `expression_type=other`（未指定方法时默认 limma-trend，exploratory）。
  若你明确指定 edgeR/DESeq2，BioA 会尊重你的选择继续执行，不会擅自改为 limma，并在
  提案与结果中提示“非 counts 输入可能不可靠”的风险（含负值的 log 尺度会明确报错）。

### TCGA 数据下载（`tcga_download`）

```text
❯ 下载 TCGA-LUAD 的表达数据
  → tcga_download：查询 GDC 开放访问的 Gene Expression Quantification
    （STAR - Counts），按 TCGA barcode 保存为逐样本 TSV，记录 MD5 与样本元数据
❯ 确认
  → 通过 handoff 续接 expression_import：合并为表达矩阵并按 TCGA barcode
    生成 Tumor / Normal 分组表
❯ 比较 Tumor 和 Normal 做差异分析
  → differential_expression 续接分析
```

- 必填参数 `project`：TCGA 项目 ID（`TCGA-` + 癌种缩写，如 `TCGA-LUAD`、`TCGA-BRCA`）。
  规则模式可从自然语言中自动识别。
- `workflow`：默认 `STAR - Counts`；也支持 `HTSeq - Counts`、`HTSeq - FPKM`、
  `HTSeq - FPKM-UQ`（取决于 GDC 中该项目是否有对应流程文件）。
- `sample_types`：可选，逗号分隔的 GDC 样本类型过滤，例如
  `Primary Tumor,Solid Tissue Normal`；自然语言“只要肿瘤样本 / 只要正常样本”也会识别。
- `max_files`（默认 `0` 全部）、`max_file_mb`（默认 500）、`max_total_mb`（默认 `0`
  不限制）用于控制下载规模。注意 TCGA 全项目常有数百个样本、总量可达数 GB
  （例如 TCGA-LUAD 的 STAR - Counts 约 601 个文件、每个约 4 MB），建议先设置
  `max_files` 试用。
- 产出 `expression_files/`（文件名即 TCGA sample barcode，含 `.tsv`/.tsv.gz`）、
  `sample_metadata.csv` 与 `download_manifest.json`（过滤条件、文件数、MD5 校验、
  跳过/失败原因与警告）。
- 仅下载开放访问（`access=open`）的表达定量文件，不下载 controlled-access
  BAM/FASTQ 或原始测序数据；需要访问 `https://api.gdc.cancer.gov`，`base_url`
  可切换到镜像或本地测试服务。
- 下载完成后 handoff 自动准备 `expression_import` 任务；继续确认即可合并矩阵并进入
  差异分析。

### 添加自定义技能

```text
skills/my_skill/
├── skill.md          # YAML frontmatter 契约 + Markdown 指令正文
├── lib/analysis.R    # 入口函数 run_my_skill(inputs, params, output_dir)
└── resources/        # 可选资源
```

`skill.md` frontmatter 需包含 `name / version / language / description / triggers /
entrypoint / inputs / params / outputs / dependencies / validation`。新增目录后无需改代码，
下次启动/请求会自动加载（`BioA --doctor` 可确认已识别）。

---

## 7. 数据与目录

```text
BioA/
├── bioa/                   # Python 包
│   ├── cli.py              # 参数解析、单次模式、TUI/经典模式选择、doctor
│   ├── services.py         # UI 无关的服务层（项目、对话、历史、视图快照）
│   ├── core/               # 配置与日志
│   ├── db/                 # SQLAlchemy 模型与引擎
│   ├── agent/              # 对话编排、LLM、规则、记忆、解读、技能召回
│   ├── execution/          # 运行器、路径白名单、输入体检、适配器、工作区
│   ├── skills/             # skill.md 契约解析与注册表
│   └── ui/
│       ├── tui.py          # Textual 全屏应用
│       ├── widgets.py      # 对话气泡、方案卡片、斜杠菜单、状态栏等
│       ├── clipboard.py    # 选中文本 / 整段对话复制（OSC 52 + 系统剪贴板）
│       ├── theme.tcss      # 主题样式
│       ├── render.py       # Rich 渲染（欢迎页、表格、帮助、状态）
│       └── classic.py      # 经典 REPL 与单次输出
├── skills/                 # 15 个内置技能
├── tests/                  # 单元 / 集成 / TUI Pilot 测试
├── data/                   # 安装目录运行时数据（gitignored）
│   ├── bioa.db             # 项目、消息、上下文、任务、产物、血缘
│   ├── logs/bioa.log       # 轮转日志（5 × 10MB）
│   ├── input_history/      # 各项目的输入框历史（↑/↓ 回溯）
│   └── workspaces/<project_id>/
│       ├── normalized/           # 输入适配后的规范化副本
│       └── _runs/<run_id>/       # 每次运行的不可变归档
│
└── <项目数据目录>/           # 用户绑定的 data_root（原始数据保持只读）
    ├── counts.csv / group.csv ...
    └── BioA_results/         # 默认项目结果目录（output_mode=project）
        ├── <skill>/...       # 各技能产物（如 differential_expression/DE_result.csv）
        ├── logs/             # 最近一次执行日志
        └── .bioa_results     # 标记文件：输入发现会自动跳过该目录
├── .env                    # 本地配置（gitignored）
├── .env.example
├── install.sh
└── pyproject.toml
```

---

## 8. 开发与测试

```bash
cd /root/r_agent/BioA
./install.sh                      # 或手动：uv venv .venv && uv pip install -e . pytest pytest-asyncio
.venv/bin/python -m pytest -q
```

测试覆盖：

- 原有的技能契约、执行器、输入体检/适配、Agent 规则/访谈/LLM 规划、7 个既有技能 R 端到端；
- 项目目录输出布局（`BioA_results/`）、`output_mode=app` 回退、旧 workspace 产物自动迁移与
  结果目录输入发现排除；
- 表达数据泛化回归：TCGA 注释列/转置/Xena 表头与 barcode 分组、逐样本混合格式目录
  （TSV/GZ、无表头 HTSeq、GDC STAR counts）与输入适配、服务层 handoff 端到端；
- `tcga_download` 本地 GDC API 夹具测试（过滤、分页/清单、MD5、样本类型与大小上限、
  下载→`expression_import`→差异化分析 handoff 链路），并用真实 GDC TCGA-LUAD 单文件验证；
- `geo_download` 本地 HTTP 夹具测试（processed/all/raw/none、pattern、大小上限、多平台矩阵、
  下载→拆分链路、对话服务流），并已用真实 NCBI GSE50 验证；
- 服务层持续分析全流程（质控 → DE → 富集 → 问答 → 修改参数重跑）；
- CLI 单次 / JSON / 管道经典模式 / 位置目录绑定 / doctor；
- TUI Pilot 无头测试：斜杠补全、帮助、侧栏、方案取消与确认、R 执行、重启恢复、
  历史重建、项目切换、附件与未知命令、↑/↓ 输入历史与持久化、选中/整段对话复制；
- R 包安装：自然语言/LLM 工具/规则意图识别、CRAN 多镜像与 Bioconductor 回退验证、
  环境冲突早停、缺失包自动安装重试。

调试 TUI 推荐使用 Textual Pilot 无头测试（见 `tests/test_tui.py`），或直接启动 `BioA`
后用 `Ctrl+L` 清屏、`F1` 查看帮助。国内网络安装依赖时可指定镜像：

```bash
UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple ./install.sh
```

---

## 9. 诚实声明与已知限制

- **核心统计仅来自技能库**：LLM 只做规划、参数抽取与结果解读；规则模式下完全离线可用。
- **`geo_download` 需要访问 NCBI GEO HTTPS**：下载耗时取决于网络与文件大小；默认不下载
  `*_RAW.tar`；不提供断点续传，单文件受 `max_file_mb` 限制。
- **R 包自动安装依赖网络与编译环境**：安装失败时会尝试多个 CRAN 镜像与 Bioconductor；
  若与当前 R 版本或系统库存在不可调和冲突，会停止重试并明确报告原因。
- **仍是单步提案执行**：一次确认执行一个技能；多步串联通过对话继承上游产物完成，尚无 DAG
  自动编排。
- **运行中的 R 任务不可从 TUI 中断**：`Ctrl+C` 在分析执行期间只提示等待，不会终止 R 子进程；
  R 执行受运行器超时与路径白名单约束。
- **会话确认不是不可篡改审批**：记录 `Artifact` 与 `ProvenanceRecord`，审批/执行表的
  append-only 尚未强制化。
- **可复现性**：R 运行时尚未生成 `renv.lock`；产物记录输入哈希、参数与工作区路径。
- **TUI 终端要求**：需要 UTF-8 与 256 色以上终端（Linux/macOS 常见终端、Windows Terminal 等）；
  非 TTY 或 `--classic` 自动回退纯文本模式。
- **无网页/HTTP 接口**：这是 BioA 的有意取舍；需要自动化时使用 `BioA -m ... --json`。
- **脚本中使用 .env 密钥**：`.env` 仅保存在本机且被忽略，请勿提交或分享。
