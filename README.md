# BioA

**终端优先的生物信息学分析 Agent** —— RDA 的命令行 / TUI 迭代版。

BioA 保留 RDA 的核心分析能力（LLM 意图路由、技能契约、R 脚本执行、输入体检与适配、
项目级持续上下文、确认后执行），**移除网页前端与 HTTP 服务层**，把全部体验收敛到终端：

- 任意目录输入 `BioA` 即启动全屏 TUI 的**空白会话**：无需预先命名或绑定项目/路径，
  直接在对话中给出数据目录，或用 `/cd` 随时切换工作目录；
- TUI 参考 Claude Code 的交互：滚动对话、Markdown 结果、**实时展示计算过程的活动轨迹**
  （理解需求 → 扫描目录 → 生成方案 → 执行 R 技能 → 整理结果）、斜杠命令自动补全、
  待确认方案卡片、可折叠项目侧栏（默认隐藏，按需展开）、精简状态栏与快捷键；
- 同时提供单次命令、`--json` 脚本模式和 `--classic` 纯文本回退；
- 核心统计始终由 `skills/<name>/lib/analysis.R` 中的预置脚本完成，LLM 只负责
  意图规划、参数抽取与结果解读，不生成或修改分析代码；
- 可视化支持主题/配色/字号/标签旋转/网格/尺寸等 `style` 预设参数，执行后返回
  `style` 与 `figures` 元数据，可在后续对话中做多轮样式微调（分析结果与统计参数不变）；
- 支持从数据中选择部分样本/分组进行分析（自然语言筛选分组、样本 ID 列表/区间/排除与组合，
  原始文件只读、同步过滤分组表与表达矩阵并写入可复现记录，详见
  `docs/DEVELOPMENT.md` §4.1 与 `docs/DATA_STANDARD.md` §7）。

---

## 1. 与 RDA 的主要变化

| 维度 | RDA | BioA |
|---|---|---|
| 交互入口 | Web 工作台 + HTTP API + CLI | 全屏 TUI + 经典 CLI + 单次命令 |
| 启动方式 | `cd backend && .venv/bin/python -m app.cli --project demo` | 任意目录直接 `BioA` |
| 项目选择 | 每次必须 `--project` | 默认启动空白会话，无需绑定；对话中给路径或 `/cd` 切换；显式项目参数仍兼容 |
| 网页/HTTP | FastAPI + React/Vite | 已移除，无 Web 依赖 |
| 配置前缀 | `RDA_` | `BIOA_`（相对路径固定在 BioA 根目录，不依赖启动目录） |
| 运行依赖 | FastAPI / Uvicorn / SQLAlchemy / React | SQLAlchemy + Textual + Rich（无 FastAPI） |
| 分析能力 | 7 个内置技能、输入自适配、上下文继承、LLM 工具调用/规则降级 | 保留并新增 `geo_download`、`metadata_group_table`、`expression_import`、`tcga_download`、`deg_heatmap`、`normalize_expression`、`batch_correction`、`gene_id_convert`（共 27 个） |
| 终端界面 | 简单 `input()` REPL | Textual 全屏 TUI + 经典 REPL 回退 |

---

## 2. 快速开始

```bash
# 在任意目录直接启动 TUI（空白会话，无需绑定项目/路径）
BioA

# 可选：以指定数据目录启动 TUI
BioA /path/to/data

# 可选：显式指定项目（不存在会自动创建）
BioA -p demo

# 单次模式：发送需求（项目缺省时自动使用最近项目 / default）
BioA -m "比较 treated 和 control 做差异分析，用 edger"

# 确认待执行方案 / 取消
BioA --confirm
BioA --cancel
```

> 本机已经安装 `BioA` 命令（`~/.local/bin/BioA -> /root/r_agent/BioA/.venv/bin/BioA`）。
> 迁移或重装后在本目录执行 `./install.sh` 即可重新建立虚拟环境并注册命令。

### 2.1 启动与工作目录

默认启动方式不需要项目名称或路径绑定：每次都从一个空白会话开始，**默认工作目录为启动 BioA 时的
当前目录**（也可以直接在对话中说明其他数据位置）。数据目录确定后，所有用户可见产物默认写入
`<数据目录>/BioA_results/`；所有技能共享同一个结果目录（不再按技能创建子文件夹）。也可以随时
指定自己的结果目录，例如对话中写“结果保存到 `/path/to/out`”，或在 TUI 中使用
`/output /path/to/out`。原始数据保持只读不被修改。

```text
❯ /cd /path/to/my_project          # 切换到已有目录，或新建并进入不存在的目录
❯ 新建工作目录 /path/to/new_project  # 也可直接用自然语言新建工作目录
❯ 比较 treated 和 control 做差异分析
```

`/cd <目录>` 在不存在的路径上会自动创建目录；自然语言中写“新建工作目录 `/path/new`”、“创建
工作目录 `new_dir`”也会创建并切换为当前工作目录（相对路径基于当前工作目录解析）。在一条消息中
同时给出已有路径和需求同样支持（绝对路径、`~/...` 以及 `./dir`、`project/data` 等含目录分隔符
的相对路径）。

以下显式项目方式仍然保留，适合需要长期命名/复用多套分析的场景：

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

也可以在进入 TUI 后再切换工作目录或使用命名项目：

```text
❯ /cd /path/to/my_project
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

绑定后的目录布局（所有技能共用同一个结果目录）：

```text
/path/to/my_project/
├── counts.csv / group.csv ...     # 用户原始数据（只读）
└── BioA_results/                  # 默认结果目录（可用 BIOA_RESULTS_DIRNAME / BIOA_OUTPUT_DIR 修改）
    ├── DE_result.csv              # 差异分析产物
    ├── de_summary.json
    ├── volcano.png
    ├── enrichment_result.csv      # 富集分析产物（与 DE 在同一目录）
    ├── run_manifest_<run_id>.json # 每次运行的可复现清单
    ├── logs/                      # 技能执行日志
    └── .bioa_results              # 标记文件：输入发现自动跳过该目录
```

用户指定的结果目录（`/output <目录>`、对话“结果保存到 /path/out”或 `BIOA_OUTPUT_DIR`）
优先于默认目录。若文件同名但内容不同，会自动以 `_<run_id>` 后缀区分版本；每次运行的完整
技术归档仍保存在 `<data_dir>/workspaces/<project_id>/_runs/<run_id>/`。

若项目未绑定数据目录、目录不可写，或设置 `BIOA_OUTPUT_MODE=app`，会回退到安装目录的
`data/workspaces/` 旧布局。旧项目已有的按技能分文件夹的产物会在下一次对话/执行时自动扁平化
迁移到统一结果目录，并更新产物记录与历史消息中的路径。

### 2.2 数据格式不符合要求时

BioA 不生成/编造统计分析代码，只调用经过认证的技能；但技能输入格式不符合要求时，BioA 会先由
自身的**确定性预处理层**尽量自动修复，或给出可执行的修复建议：

- 自动处理：CSV/TSV/TXT（含 `.gz`、GB18030/Big5/Shift-JIS 等编码）与 `.xlsx` 读取、
  转置矩阵识别、宽表分组矩阵展开（group-as-rows → sample/group 长表）、列名/别名规范化、
  剔除表达式矩阵中的注释列与空/NA 基因行、空白与大小写/TCGA barcode 样本名对齐、
  必要时把 XLSX 转为 UTF-8 CSV 规范化副本；原始文件始终只读；
- 不可安全自动修复的问题（缺失表达值、重复基因 ID、重复样本、样本 ID 不一致、
  旧版 `.xls` 等）会阻断执行并给出具体处理建议（含示例位置、所需列名、可选处理策略，
  以及可先使用的认证预处理技能，如 `geo_series_matrix_extract`、`expression_import`、
  `metadata_group_table`）；
- **分析前输入列名确认（多轮）**：在生成方案/执行分析前，BioA 会按技能契约与数据 profile
  检查所选输入表是否包含必需列；若列名不一致（如表中是 `a1/a2/a3`，技能要求
  `time/status/group` 或 `sample/group`、`gene/logFC/pvalue/padj`），会列出**实际列名**、
  技能所需列、各列取值示例并给出确定性的建议映射，追问用户确认或指定对应关系，而不是
  等到 R 脚本执行时才失败。支持多轮回复：“确认映射 / 按建议映射”、“a1就是time，
  a2就是status”、“第一列是 time，第二列是 status”、“a1 -> time”等；确认后仅在
  `normalized/` 规范化副本上重命名列（原始文件保持只读），映射写入 proposal、adaptation
  record 与 provenance，可审计、可复现；
- 预处理结果写入 `normalized/` 工作区并记录 adaptation/selection provenance；技能 R 脚本
  只接收规范化后的输入。

### 2.3 技能库浏览与数据准备指南

当你在技能库中选中某个分析，但还不确定需要准备什么数据、如何启动时，可以直接询问，
不需要先绑定数据目录，也不会触发或打断任何待确认方案：

```text
❯ /skills                                      # 列出全部技能（名称、作用、触发关键词）
❯ /skills wgcna_coexpression                   # 查看该技能的数据准备与使用指南
❯ WGCNA 怎么用，需要准备什么数据？              # 自然语言同样会得到确定性指南
❯ 生存分析需要准备什么数据？启动方式是什么？
```

指南由 `skill.md` 契约确定性生成（不依赖 LLM），包含：必需/可选输入及格式、需要包含的
列与常见别名、最小示例表、主要参数与默认值、产出产物，以及可直接复制修改的启动示例
（对话需求与 `BioA -m "..."` 单次命令）。准备好数据后先 `/cd <数据目录>`，再把示例中的
文件名替换为真实文件名发送即可；BioA 会在生成方案前检查输入与列名，缺失时继续追问，
确认方案后执行。`/skills <名称>` 也支持技能名前缀模糊匹配（如 `/skills wgcna`）。

### 2.4 从数据中选择部分样本/分组

可以在分析需求中直接用自然语言限定参与分析的子集，BioA 会在保持原始数据只读的前提下
同步过滤分组表与表达矩阵，并在方案卡片中显示筛选条件：

```text
❯ 请使用如下14例样本的基因表达数据进行PCA分析，即Cancer(10) + Benign(4)，剔除 Surveillance(1)
❯ 只使用样本 ST-1, ST-2, ST-5 做 PCA
❯ 使用 ST-1 到 ST-5 做质控
❯ 只保留 Cancer 和 Benign 组并排除 ST-15
❯ 取消筛选，使用全部样本重新做 PCA
❯ 只分析 Cancer 组的数据做 PCA
❯ 只分析其中两个分组（未指明分组时，BioA 会列出可选分组并追问）
```

- 分组/样本匹配忽略大小写与分隔符差异；不存在的分组或样本会明确报错；
- **通用预处理**：不仅 counts + sample_group_table 技能；使用通用表达矩阵/元数据表/
  trait 表/临床样本表的技能（如 `batch_correction`、`wgcna_coexpression`）也可按分组或
  样本筛选；格式不规范时（如宽表分组矩阵）先由 BioA 规范化，再筛选；
- 筛选在调用认证技能前完成：BioA 自己用确定性 Python 预处理生成规范化副本（原文件只读），
  随后自动把该副本交给匹配的认证技能生成方案；R 脚本不重复实现筛选，也不由 LLM 生成代码；
- **系统工程属性**：任何技能/分析场景（PCA、差异分析、批次校正、WGCNA、生存/ROC/MAF 等
  以及未来新增技能）只要输入有样本或分组维度，都允许用户选择部分数据；有效子集会被直接
  用于方案生成，只有所选子集确实无法满足技能的 `preconditions`/QC（例如样本数少于
  `min_samples`、行数少于 `min_rows`、每组重复不足）时才阻断并提醒“当前筛选 + 未满足项 +
  放宽建议”，不会静默退回全量数据或悄悄改动数据；
- 样本筛选对 counts-only 技能（如 `normalize_expression`）同样生效；
- 选择记录写入任务上下文、适配 provenance、产物元数据与运行清单，可追溯、可复现；
- 技能开发约定见 `docs/DEVELOPMENT.md` §4.1 与 `docs/SKILL_SPECIFICATION.md` §6.1。

---

## 3. TUI 使用说明

### 3.1 界面布局

```text
✻ BioA  terminal agent        工作目录 /data/rnaseq · 待确认            ● deepseek-flash
┌ 对话时间线 ────────────────────────────────────────────────────────────────┐
│  欢迎页（精简） / 历史记录 / 用户消息                                      │
│  ⏺ ✻ BioA 回复（Markdown）                                                │
│  ╭─ 待确认分析方案 ──────────────────────────────╮                        │
│  │ 技能 / 输入 / 参数 / 默认项 / 输入适配        │                        │
│  │ [确认执行]  [取消]                            │                        │
│  ╰────────────────────────────────────────────────╯                        │
└─────────────────────────────────────────────────────────────────────────────┘
┌ 输入框（/ 弹出命令补全） ───────────────────────────────────────────────────┐
│ Enter 发送 · Ctrl+J 换行 · ↑↓ 历史 · 滚轮/滚动条 滚动 · / 命令 · Ctrl+B 侧栏 │
└─────────────────────────────────────────────────────────────────────────────┘
● 就绪                                                    demo     deepseek-flash
```

> 默认布局不显示侧栏、数据文件列表和上下文面板，保持接近 Claude Code 的简洁体验；
> `Ctrl+B` 或 `/sidebar` 可按需展开项目面板，`/files`、`/artifacts`、`/context`、
> `/status` 查看更详细的项目信息。

- 界面采用简洁的 Claude 风格：默认隐藏侧栏与上下文面板，启动后只显示空白欢迎提示、
  工作目录状态、对话时间线和输入框；需要时用 `Ctrl+B` 或 `/sidebar` 展开项目面板，用
  `/files`、`/artifacts`、`/context`、`/status` 按需查看信息。
- 默认每次启动都是空白会话，不自动加载历史项目上下文；显式使用 `BioA -p <项目>` 等参数时仍会
  恢复该项目的最近 60 条历史记录与待确认方案。
- 输入框支持鼠标右键 / 中键粘贴系统剪贴板内容（也支持 `Ctrl+V`、`Shift+Insert`），
  便于在启用鼠标捕获时把终端/其他窗口复制的路径或文本直接粘贴进对话框。
- 在对话中直接说“文件就在当前文件夹下”“文件在当前目录”等，BioA 会自动扫描当前工作目录；
  即使提到的文件夹名有误，也会回退到扫描当前目录并列出发现的数据文件。
- 输入框支持类似 bash 的历史回溯：`↑` / `↓` 切换此前发送过的输入（含斜杠命令），按会话持久化
  到 `<data_dir>/input_history/`；按 `Esc` 可关闭斜杠补全菜单后继续回溯。
- 对话滚动默认支持鼠标滚轮与右侧滚动条（可点击或拖动），`PageUp` / `PageDown` 等仅作为隐藏的
  键盘备选；输入框的历史回溯固定使用 `↑` / `↓`。如需完全交给终端处理鼠标（例如只依赖终端原生
  拖选复制），可设置环境变量 `BIOA_TUI_MOUSE=0`。
- **智能自动跟随**：对话默认贴底跟随新输出；向上滚动查看历史时不会被新消息/流式输出强行拉回底部，
  滚回底部后自动恢复跟随（发送新消息时也会重新贴底）。
- **全屏 alternate-screen 模式（默认，Claude Code 风格）**：启动时切换到终端备用屏幕缓冲区并隐藏
  光标，由 TUI 接管光标/鼠标事件；界面更新使用 Textual 的合成器差分渲染（`ChopsUpdate`），只向
  终端写入发生变化的单元格，流式输出、活动轨迹与后台卡片刷新时无整屏重绘和闪烁；退出时恢复终端
  原始状态与之前屏幕内容，不会污染/清空 shell 历史。
  如需把 TUI 以 inline 方式嵌入当前 shell 缓冲区（保留退出后的对话回滚），设置
  `BIOA_TUI_INLINE=1` 启动即可。
- **流式输出保留与格式化**：回复逐字输出过程中，即使同一轮里出现多段生成、弹出待确认方案卡片、
  后台子代理完成或请求报错，已经显示在界面上的文本都会保留在对话时间线中，不会被突然清空。
  流式内容会实时按 Markdown 渲染（标题、加粗/斜体、行内代码、代码块、列表、引用、表格等），
  不会把 `**`、`#`、反引号等原始 Markdown 标记直接暴露给用户；shell 原生模式同样在流式时
  格式化预览并在结束时输出渲染后的 Markdown。
- **鼠标拖选自动复制（无需 F2）**：在对话中拖选文本后松开鼠标即自动复制（`BIOA_COPY_ON_SELECT=0`
  可关闭）；也可按 `Ctrl+Shift+C` / `Ctrl+Insert` / `Cmd+C` 复制当前选区（输入框优先），或在对话
  选区上右键再次复制。`Ctrl+C` 始终保留**中断语义**（清空输入 / 中断当前任务 / 连续两次退出），
  不会被选区劫持。按住 `Shift` 拖动使用终端原生选择与复制快捷键，**不会触发 BioA 内部自动复制**。
  复制优先尝试本地系统剪贴板 helper（`wl-copy`/`xclip`/`xsel`/`pbcopy`/`clip.exe`/`tmux`），不可用时
  才发送 OSC 52（`BIOA_OSC52=0` 可禁用）；未确认终端支持 OSC 52 时会明确提示“已发送、未确认”，
  不会假报“已复制”。需要整段历史或单条消息时用 `/copy`（默认全部）、`/copy last`（最后一条助手
  回复的渲染后纯文本）、`/copy raw`（原始 Markdown）或 `/copy <序号>`。
- **流畅渲染**：历史消息使用单个轻量 Rich 文本 Widget 渲染（不再为每条消息创建数十个 Markdown
  子 Widget），状态栏/提示更新使用固定宽度槽位且不触发表格重排，流式文本按 60 ms 节拍更新并
  对高度变化做布局节流（大时间线约每 250 ms 一次），滚轮/滚动条与流式输出互不抢占。空闲时输入框
  不闪烁光标、不产生后台重绘；默认 alternate-screen 模式下由 Textual 差分引擎仅更新变化单元格。
  开启 `BIOA_TUI_CURSOR_BLINK=1` 可恢复光标闪烁；`BIOA_TUI_INLINE=1` 内嵌模式同样保持空闲零重绘。
  性能基线与前后对比见 `docs/engineering/TUI_AUDIT_v0.2.1.md`。
- **Shell 原生模式**：使用 `BioA --shell`（等价 `BioA --classic`）启动，或在全屏 TUI 中输入
  `/shell` 切换。消息直接输出到终端回滚缓冲区，因此可以直接使用终端窗口自带的右侧滚动条、
  回滚历史、原生复制粘贴；同时支持 `↑/↓` 历史、Tab 补全斜杠命令、`!<cmd>` 执行 shell 命令、
  流式输出、图片全屏查看与 `Ctrl+R` 等 readline 行编辑快捷键。
- **外部窗口复制（MobaXterm / PuTTY / Xshell 等 SSH 客户端）**：这些终端会忽略 OSC 52。
  BioA 在首次拖选复制且未检测到系统剪贴板工具时，会自动切换为**终端原生选择模式**并在会话中提示：
  重新拖选后用终端复制快捷键（`Ctrl+Shift+C` / `Ctrl+Insert` / 右键“复制”）即可粘贴到其他窗口。
  恢复 TUI 鼠标操作请优先输入 `/select`（别名 `/mouse`）；`F2` / `Ctrl+Shift+S` 作为兼容快捷键保留，
  但不再是日常复制流程的必要步骤（界面提示不再展示 F2）。状态栏显示 `原生选择模式(/select 恢复)`。
  已知支持 OSC 52 的终端（kitty、WezTerm、iTerm2、Ghostty、Alacritty、foot、VS Code、Windows
  Terminal `WT_SESSION` 等）会自动跳过该回退。设置 `BIOA_AUTO_NATIVE_SELECT=0` 可关闭自动回退；
  也可通过 `BIOA_OSC52_TERMINATOR=bel|st` 调整 OSC 52 终止符，或设置
  `BIOA_CLIPBOARD_COMMAND` / `BIOA_CLIPBOARD_READ_COMMAND` 对接自定义系统剪贴板命令。
- 执行期间实时展示活动轨迹（`[思考] 理解需求/调用模型 → [调度] 扫描工作目录/生成分析方案 →
  [执行/质控] 执行前质控/R 脚本计算中（持续显示已运行时间与脚本最新输出行）→ [整理] 分析结果`），
  当前步骤带动画与计时，已完成步骤折叠为 ✓ 清单，界面保持可滚动。
- **分析进行中输入框仍可输入**：当前步骤运行期间发送的新需求或补充要求不会丢失，而是进入队列
  （状态栏显示 `+N 待处理`），在当前步骤完成后自动继续处理；`/help`、`/status`、`/jobs`、
  `/copy` 等只读命令可立即执行。
- 确认方案后，技能作为**后台子代理（Subagent）**执行（独立线程 + R 子进程），在对话中以带实时
  活动轨迹的 `⏺ Subagent · 子代理` 卡片呈现；卡片持续显示当前阶段、步骤清单与计时，完成后卡片
  标记完成，同时在主对话窗口显示完成通知与结果产物。界面保持可交互，可继续聊天、查看
  `/status`、`/jobs` 或用 `/jobs cancel <id>` 取消。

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
| `/cd <目录>` | 切换当前工作目录（数据路径），目录不存在时自动创建；无需命名或绑定项目；无参数显示当前目录 |
| `/output [<目录>\|default]` | 设置/查看统一的分析结果输出目录（所有技能写入同一目录）；`default` 恢复默认 `BioA_results` |
| `/new <名称> [数据目录]` | 新建并切换项目（数据目录不存在时自动创建；可选的高级方式） |
| `/use <名称\|ID>` | 切换或恢复已有项目 |
| `/projects` | 列出全部项目 |
| `/delete <名称\|ID> [--yes] [--purge-results]` | 删除项目及其 BioA 记录（首次只显示预览，加 `--yes` 才执行；原始数据目录保留，`--purge-results` 同时删除 `BioA_results`） |
| `/reset [名称\|ID] [--yes] [--purge-results]` | 清空项目历史/上下文/任务/产物记录（保留项目本身与数据目录；默认当前项目） |
| `/files` | 列出当前项目发现的数据文件（角色、大小、列名） |
| `/skills [名称]` | 查看技能库中全部分析技能；指定技能名时显示该技能的数据准备要求（输入格式、必需列、示例、参数）与启动/使用方式 |
| `/context` | 查看已确认的上下文记忆 |
| `/artifacts` | 列出分析产物 |
| `/tasks` | 列出任务记录 |
| `/jobs [cancel <id>\|all]` | 查看后台分析任务进度，或取消运行中的后台任务 |
| `/view [路径\|文件名\|halfblock\|ascii]` | 全屏查看分析图片（Kitty/iTerm2/Sixel 优先原图；无图形协议时在 TUI 内打开半块/ASCII 预览；`/view ascii` 切换字符预览；显式路径需位于项目已授权目录或产物中） |
| `/terminal` | 显示终端能力诊断：终端类型、SSH/tmux、图片协议与来源、色彩模式、剪贴板 helper/OSC 52 状态 |
| `/attach <key>=<path>` | 为下一条消息附加输入文件，如 `/attach counts=/data/counts.csv` |
| `/clear-attach` | 清空待发送附件 |
| `/confirm` / `/cancel` | 确认执行 / 取消待确认方案 |
| `/status` | 项目、模型、目录、统计与待确认状态 |
| `/sidebar` | 展开 / 收起侧栏 |
| `/report` | 基于已保存分析结果生成 NSFChelp 风格的专业 HTML 报告（含图表、结论与专家解读） |
| `/copy [all\|last\|raw\|序号]` | 复制全部对话历史（默认）、最后一条助手回复（渲染后纯文本）、`raw` 原始 Markdown 或指定序号消息到剪贴板 |
| `/select`（别名 `/mouse`） | 切换终端原生鼠标选择模式：释放鼠标捕获后可用终端自带方式拖选/复制到其他窗口；再次输入 `/select` 恢复（兼容 `F2`） |
| `/shell`（别名 `/classic`、`/native`） | 切换到 shell 原生滚动模式：消息直接输出到终端回滚缓冲区，使用终端自带右侧滚动条与历史滚动（也可启动时用 `BioA --classic`） |
| `/clear` | 清空当前屏幕显示（不删除项目历史） |
| `/exit`（`/quit`） | 退出 |

### 3.4 快捷键

| 按键 | 作用 |
|---|---|
| `Enter` | 发送消息；斜杠菜单打开时补全命令 |
| `Ctrl+J` / `Alt+Enter` | 输入框内换行 |
| 鼠标右键 / `Ctrl+V` / `Shift+Insert` | 将系统剪贴板内容粘贴到输入框（右键/中键点击输入框即可粘贴） |
| `!<shell 命令>` | 像 shell 一样直接在当前工作目录执行命令并显示输出（例如 `!ls -la`、`!pwd`） |
| `↑` / `↓` | 回溯上一条 / 下一条历史输入（类似 bash） |
| 鼠标滚轮 / 右侧滚动条 | 滚动对话时间线（默认启用；支持点击与拖动滚动条） |
| `PgUp` / `PgDn` | 备选：对话时间线上翻 / 下翻一页（输入框聚焦时同样有效，界面提示不展示） |
| `Alt+↑` / `Alt+↓` | 备选：对话时间线逐行上滚 / 下滚 |
| `Ctrl+Home` / `Ctrl+End` | 跳到对话时间线顶部 / 底部 |
| `Tab` | 补全斜杠命令 |
| `Esc` | 关闭斜杠菜单 |
| `Ctrl+B` | 展开 / 收起项目侧栏 |
| `Ctrl+L` | 清空对话显示 |
| `Ctrl+C` | 保留中断语义：清空输入；任务运行中中断当前任务（含 `!cmd` shell 命令）；输入为空时连续两次退出（不会复制选区） |
| `Ctrl+Shift+C` / `Ctrl+Insert` / `Cmd+C` | 复制当前选中的对话或输入内容（输入框有选区时优先复制输入框） |
| 鼠标拖选 | 松开鼠标即自动复制选中文本（支持跨段落、中文/emoji、代码块缩进与表格）；对话区右键可再次复制选区 |
| `Shift` + 鼠标拖动 | 交给终端原生选择与复制（不触发 BioA 内部自动复制/clipboard 修改） |
| `F2` / `Ctrl+Shift+S` | 兼容键：切换终端原生选择模式（推荐改用 `Shift`+拖动 或 `/select`；界面不再提示 F2） |
| `Ctrl+D` | 退出 |
| `F1` | 帮助面板 |

### 3.5 在终端查看图片

分析生成的图片（`.png` / `.jpg` 等）无需离开终端即可查看：在对话中输入
`在终端查看结果图片`、`显示 top_genes.png`、`把最新图片渲染到终端` 等请求，
Agent 会查找当前项目最新的图片产物（或消息中指定的图片文件）。

- **对话内始终可见的预览（Path B）**：所有终端都会在时间线/输出中渲染纯 Python Pillow 实现的
  半块（`▀`）缩略图，并显示两行说明：文件名/协议/半块提示 + 原图格式、像素尺寸、文件大小与
  `/view` 提示（原生协议失败或降级时显示原因），不会因终端忽略图形转义而出现空白卡片或图片
  “消失”。图片解码/缩放/编码在 worker 线程执行（不阻塞 TUI 主线程），结果按
  `路径+mtime+大小+显示尺寸+协议+色彩模式` 缓存；输入图片有最大像素数（`BIOA_IMAGE_MAX_PIXELS`，
  默认 4000 万）与最大文件大小（`BIOA_IMAGE_MAX_BYTES`，默认 64 MB）保护，不修改原始 PNG。
- **自适应色彩回退**：按终端能力自动选择 24-bit truecolor / xterm-256 / 16 色半块渲染；
  当 `TERM=dumb`、设置 `NO_COLOR` 或控制台无颜色能力时自动切换为可见的 ASCII 亮度字符画
  （也可用 `BIOA_IMAGE_COLOR=truecolor|256|16|ascii` 强制指定）。
- **原生图形协议（Kitty / iTerm2 / Sixel）**：交互模式可打开全屏查看器显示**完整原图**——
  Kitty/iTerm2 直接发送原始 PNG/JPEG 字节（不重采样、不裁剪、不做字符转换），Sixel 按终端区域
  等比编码；tmux 内会自动使用 `DCS tmux;` 透传包装；按任意键返回对话。
- **无图形协议的终端**：不强行接管终端/切备用屏，而是在 TUI 内打开全屏 `ImageViewerScreen`
  半块查看器（自动适配窗口大小；`a` 切换 ASCII 字符预览，`Esc`/`q`/`Enter` 或点击关闭），
  适用于任意能运行 BioA TUI 的终端；默认 alternate-screen 模式下同样稳定。
- **随时重开**：点击对话中的图片预览、或输入 `/view` 重新打开最新图片；`/view <路径|文件名>`
  查看指定图片，`/view halfblock` 强制半块查看器，`/view ascii` 使用纯字符预览；
  可用 `BIOA_IMAGE_FULLSCREEN=0` 关闭显示图片后的自动全屏预览。
- **协议检测优先级**：显式 `BIOA_IMAGE_PROTOCOL=kitty|iterm2|sixel|halfblock`（`auto` 表示自动）
  > tmux/screen 保守降级为 `halfblock` > 启动前探测结果（DA1 Sixel + Kitty graphics 查询，超时
  0.35s，经典模式/按需查看时补探测）> 本地环境变量启发式（**SSH 下不信任仅由服务器端 env 推断**）
  > `halfblock`。非法协议值会告警并安全回退 `halfblock`。探测不会消费已在等待的用户按键，探测期间
  误触的字符会回填到输入框；tmux 内跳过探测。`/terminal` 可随时查看当前协议、检测来源与剪贴板能力。
  真实终端验证范围（含 **Not Tested** 项）见 `docs/engineering/TUI_TEST_MATRIX_v0.2.1.md`。
- 检测到绘图/分析请求（如“重新画图”“做差异分析并出图”）时仍按正常分析流程处理。

> 提示：终端图片渲染只需要 Pillow（无 chafa/ImageMagick 等系统依赖）；若 SSH 客户端只支持文本，
> 会自动显示 256/16 色半块或 ASCII 字符画预览，也可以设置 `BIOA_IMAGE_PROTOCOL=halfblock`
> 强制半块模式；图片原始路径也可在其他程序中打开。

### 3.6 典型流程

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
❯ 可视化 top 5 差异基因
  （生成 visualize_de 方案并确认）
❯ 换成 Nature 风格，把 TP53 标出来
  （直接基于已有结果重绘图表，不重新运行统计分析；无待确认步骤）
❯ 字体大一点
  （基于上一轮样式相对调整 font_size，其余样式与分析结果保持不变）
❯ 生成专业分析结果 HTML 报告
  （生成 NSFChelp 风格 HTML 报告：摘要、图表、一般性描述、结论、专家解读、可复现性）
```

### 3.7 首次使用：R 运行时与 R 包

BioA 的 Python 部分只依赖 `uv`/Python ≥ 3.11；但所有分析技能都由预置 R 脚本执行，
因此分析机器需要 R 运行时（`Rscript`）和对应 R 包。

- **环境检查**：
  ```bash
  BioA --doctor
  ```
  会检查 Python、技能库、数据目录、数据库、R 运行时、分析环境 profile、技能声明的必需/可选 R 包和 LLM 配置。
  推荐采用 **uv（Python）+ Mamba/Conda（R）双轨模式**：`--doctor` 会识别
  `envs/<profile>/bin/Rscript` 已有隔离环境；若检测到 `mamba`/`micromamba`/`conda`
  但尚未创建 R 环境，会提示将按需懒创建而不是报错；只有既无 R 也无 Mamba/conda 时才失败。

- **准备 R 运行时**：
  ```bash
  BioA --install-r
  # 只查看将执行的创建/安装命令，不实际安装
  BioA --install-r --dry-run
  ```
  优先使用 `mamba`/`micromamba`/`conda` 在 `env_root`（默认 `envs/`）下创建隔离的
  `bioa-base` 环境（conda-forge/bioconda 提供 `r-base` 及常用 R 包，无需 sudo，也不污染系统环境）。
  仅当未检测到 Mamba/conda 或显式设置 `BIOA_ANALYSIS_ENV_BACKEND=legacy` 时，才回退到
  系统包管理器（Debian/Ubuntu、RHEL/CentOS/Alibaba Linux、Alpine、macOS、Windows，可能需要 sudo）。

- **安装技能所需的 R 包**：
  ```bash
  BioA --install-r-packages
  ```
  读取技能契约中声明的必需包（如 `edgeR`、`limma`、`ggplot2`、`jsonlite`、`pheatmap`、
  `survival`、`pROC`、`igraph`、`data.table`、`gridExtra`、`WGCNA`、`AnnotationDbi`、
  `org.Hs.eg.db`）。检测到 Mamba/conda 时按技能所属 profile（`bioa-base`、
  `bioa-transcriptomics`、`bioa-omics`、`bioa-singlecell`）创建/补齐隔离环境；
  否则在现有 `Rscript` 环境中依次尝试多个 CRAN 镜像与 Bioconductor，并逐个验证是否可加载。

- **首次运行自动补装**：即使没有提前安装 R 包，执行分析技能失败时 BioA 也会从错误
  信息中识别缺失包并自动尝试安装，然后重试分析；缺少系统编译依赖或 R 版本冲突时会
  停止重试并明确报告原因。

- **没有 R 时的行为**：Python 命令行/TUI、项目管理、技能浏览与对话规划仍可启动；
  方案卡片会提示缺少 R；确认执行时会返回明确的安装指引（而不是直接崩溃），
  聊天中询问“安装 R / 没有 R”也会得到平台对应的安装步骤。

### 3.8 安装 R 包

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

### 3.9 Conda/Mamba 与 Docker 部署

**Conda/Mamba 一键环境（推荐，适合生信用户）**

```bash
./install.sh --conda
```

- 自动查找 `mamba` / `micromamba` / `conda`，创建或更新隔离环境
  （默认 `bioa_env`，可用 `BIOA_CONDA_ENV` 或 `BIOA_CONDA_PREFIX` 指定）；
- 在同一个 Conda 环境中安装 `python=3.11`、`r-base>=4.3` 与 BioA；
- 通过 `BioA --install-r-packages` 优先使用 conda-forge/bioconda 安装 R 包，
  失败时自动回退到 CRAN/Bioconductor；
- 生成 `~/.local/bin/BioA` 包装脚本，通过 `mamba run` 启动，未手动激活环境也可用。

默认 `./install.sh` 仍保留原有 uv + `.venv` 方式；两种后端互不影响。
包安装后端可通过 `BIOA_PKG_BACKEND=auto|conda|rscript` 控制，默认 `auto`
（BioA 运行在 Conda 环境中时优先 conda），也可设置
`BIOA_AUTO_INSTALL_R_PACKAGES=false` 关闭确认执行前的自动补包。

**Docker 容器部署（隔离本地环境）**

仓库提供 `Dockerfile`（基于 Miniforge，预装 Python 3.11、R 及技能所需 R 包）。

```bash
# 构建镜像
docker build -t rdax/bioa:latest .

# 推荐启动方式：把当前目录作为项目数据目录 /data，BioA 状态放在 ~/.bioa
docker run -it --rm \
  -v "$(pwd):/data" \
  -v "$HOME/.bioa:/data/bioa" \
  -v "$HOME/.bioa.env:/app/BioA/.env:ro" \
  rdax/bioa:latest BioA /data

# 可写成别名（注意挂载路径：BioA 的 data_dir 默认锚定在项目根目录，
# 容器内通过 BIOA_DATA_DIR=/data/bioa 持久化数据库与日志）
alias bioa='docker run -it --rm -v "$(pwd):/data" -v "$HOME/.bioa:/data/bioa" -v "$HOME/.bioa.env:/app/BioA/.env:ro" rdax/bioa:latest BioA /data'

# 手动进入容器检查环境
docker run -it --rm rdax/bioa:latest BioA --doctor
```

注意：
- 容器内项目结果写入挂载目录下的 `/data/BioA_results/`，状态/数据库位于 `/data/bioa/`；
- 不要将包含 API Key 的 `.env` 构建进镜像，使用只读挂载或 `-e` 传入；
- 镜像预装重包体积较大；如只需要轻量环境，可使用本地 `.venv`/Conda 按需懒加载。

### 3.9.1 双轨环境管理（uv App + Mamba 分析 Profile）

- **App 层**：`uv` 管理的 `.venv` 只负责 BioA 核心 Python 依赖；
- **分析层**：`mamba/micromamba/conda` 管理的 R 环境按 **技能组 Profile** 隔离在
  `BIOA_ENV_ROOT`（默认 `<BioA>/envs/`）下，而不是每个技能单独一个环境：

| Profile | 典型技能 | 包内容 |
|---|---|---|
| `bioa-base` | `visualize_de`、`explore_data`、`expression_import`、`deg_heatmap`、`sample_clustering` 等 | `r-base`、ggplot2、jsonlite、data.table、pheatmap、gridExtra、ggrepel |
| `bioa-transcriptomics` | `differential_expression`、`normalize_expression`、`batch_correction`、`enrichment_analysis`、`gsea_prerank`、`gene_id_convert` | base + edgeR、limma、DESeq2、fgsea、org.Hs.eg.db、GO.db、AnnotationDbi |
| `bioa-omics` | `wgcna_coexpression`、`survival_analysis`、`roc_analysis`、`ppi_network_analysis` | base + WGCNA、survival、pROC、igraph |
| `bioa-singlecell` | 后续 Seurat/Scanpy 可选技能 | base + r-seurat、scanpy、anndata、umap-learn |

- 每个 `skill.md` 可声明 `environment.profile / r_version / auto_create`；R 包仍通过
  `dependencies.r_packages` 使用逻辑包名，由 `EnvManager` 统一映射到 conda 包名。
- 解析顺序：已有 profile 环境且包完整 → 直接使用 `<prefix>/bin/Rscript`；
  `auto` 模式下若当前 R 已满足技能依赖 → 继续使用当前 `Rscript`（兼容 Docker/已有服务器）；
  否则在用户确认执行后由 `EnvManager` 在文件锁保护下懒创建/补装 profile 环境；
  mamba 不可用或创建失败时回退当前 `Rscript` + CRAN/Bioconductor 安装器。
- 每个 profile 环境写入 `.bioa_env.json`（spec hash、R/包版本、创建记录），并纳入
  `run_manifest.json` 的 `environment` 字段，供审计与 `BioA --replay` 使用。
- `BioA --doctor` 显示分析环境 backend、manager、env_root 与已创建 profile。
- 相关测试：`tests/test_env_manager.py`（profile 解析、懒创建、缺包补装、失败回退、
  聊天提案警告与确认后创建）。

### 3.10 首次初始化、社区技能与可复现运行

```bash
# 首次初始化：检测环境，生成镜像 Rprofile、Conda 建议脚本、.env
BioA --init
# 可选：把受管镜像配置块写入 ~/.Rprofile（默认不修改家目录）
BioA --init --write-home-rprofile

# 从 Git 仓库安装第三方社区技能（校验 skill.md 契约，安装到 data/community_skills/）
BioA --skill-install https://github.com/owner/my-bioa-skills
BioA --skill-install /path/to/repo --skill-ref main --skill-force

# 复现历史运行（使用归档输入副本与原始参数，逐产物比对 SHA-256）
BioA --replay <run_id>
BioA --replay <run_id> --json
```

- 每次技能执行都会生成 `run_manifest_<run_id>.json`（位于统一结果目录根下，默认
  `<数据目录>/BioA_results/`），记录输入哈希、参数、技能/Python/R 版本、平台、随机种子与
  产物哈希；同一 manifest 也保存在 `_runs/<run_id>/run_manifest.json`。
- 社区技能与内置技能使用同一套契约校验；同名内置技能不可被覆盖。第三方技能包含本地
  可执行脚本，请只安装可信来源。
- “太乱/标签重叠”类反馈会触发简化：隐藏网格、旋转标签、将 `top_n` 收敛到 10、
  多个高亮基因收敛为 1 个。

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

# 首次初始化 / R 运行时与 R 包安装
BioA --init
BioA --install-r [--dry-run]
BioA --install-r-packages

# 社区技能与历史复现
BioA --skill-install https://github.com/owner/my-bioa-skills [--skill-ref main] [--skill-force]
BioA --replay <run_id> [--json]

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
| `BIOA_OUTPUT_DIR` | 空 | 统一结果输出目录（绝对路径，或相对数据目录）；设置后优先于 `<data_root>/BioA_results` |
| `BIOA_CRAN_MIRROR` | 空 | 优先尝试的 CRAN 镜像（未设置时依次使用 cloud.r-project.org、清华、中科大、阿里云镜像） |
| `BIOA_PKG_BACKEND` | `auto` | R 包安装后端：`auto`（Conda 环境中优先 conda）/`conda`/`rscript` |
| `BIOA_AUTO_INSTALL_R_PACKAGES` | `true` | 确认执行分析前，是否自动尝试安装技能缺少的必需 R 包 |
| `BIOA_ENV_ROOT` | `<BioA>/envs` | Mamba 管理的分析环境根目录（每个 profile 一个子目录） |
| `BIOA_ANALYSIS_ENV_BACKEND` | `auto` | 分析环境后端：`auto`（已有可用 R 则复用，否则按 profile 懒创建）/`legacy`（只用当前 Rscript）/`mamba`（强制 profile 环境） |
| `BIOA_ANALYSIS_ENV_AUTOCREATE` | `true` | 确认执行时是否允许自动创建缺失的分析环境 profile |
| `BIOA_COMMUNITY_SKILLS_DIR` | `<BioA>/data/community_skills` | 第三方社区技能目录（`BioA --skill-install` 安装位置，自动加入技能发现） |
| `BIOA_TUI_MOUSE` | `1` | TUI 鼠标捕获开关（`0` 交给终端原生鼠标；默认保留滚轮/滚动条/拖选） |
| `BIOA_TUI_INLINE` | `0` | `1` 时使用 inline 内嵌 TUI（默认 alternate-screen 全屏） |
| `BIOA_TUI_CURSOR_BLINK` | `0` | `1` 时启用输入框光标闪烁（默认常亮，避免空闲重绘） |
| `BIOA_COPY_ON_SELECT` | `1` | 拖选松开后自动复制（`0` 关闭，改用 `Ctrl+Shift+C`/`Ctrl+Insert`/右键） |
| `BIOA_AUTO_NATIVE_SELECT` | `1` | 首次复制且未识别 OSC 52 终端时自动切到终端原生选择模式（`0` 关闭） |
| `BIOA_OSC52` | `1` | `0` 时禁用 OSC 52 发送（仅用系统 helper/应用内剪贴板/终端原生选择） |
| `BIOA_OSC52_TERMINATOR` | `st` | OSC 52 终止符：`st`（默认）或 `bel` |
| `BIOA_CLIPBOARD_COMMAND` / `BIOA_CLIPBOARD_READ_COMMAND` | 空 | 自定义系统剪贴板写入/读取命令（argv 形式，不使用 shell） |
| `BIOA_IMAGE_PROTOCOL` | 自动 | `auto` / `kitty` / `iterm2` / `sixel` / `halfblock`；非法值告警并回退 `halfblock` |
| `BIOA_TERMINAL_IMAGE_PROTOCOL` | 空 | 旧版图片协议配置兼容项（优先级同 `BIOA_IMAGE_PROTOCOL`） |
| `BIOA_DETECTED_IMAGE_PROTOCOL` | 空 | 内部：启动探测结果（一般无需手动设置） |
| `BIOA_IMAGE_FULLSCREEN` | `1` | `0` 关闭显示图片后的自动全屏预览 |
| `BIOA_IMAGE_COLOR` | 自动 | `truecolor` / `256` / `16` / `ascii` 图片半块色彩模式 |
| `BIOA_IMAGE_MAX_PIXELS` / `BIOA_IMAGE_MAX_BYTES` | `40000000` / `67108864` | 图片输入安全上限（像素数 / 字节数） |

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
| `survival_analysis` | Kaplan-Meier 生存分析、log-rank 与 Cox 回归/森林图 | `clinical`（time/status/group 等） | `km_summary`, `cox_results`, `survival_summary`, `km_plot`, `forest_plot` |
| `roc_analysis` | ROC/AUC、最佳 cutoff 与标记物箱线图 | `data`（二分类 outcome + marker 列） | `roc_metrics`, `roc_summary`, `roc_plot`, `boxplot` |
| `ppi_network_analysis` | PPI 网络构建、中心性与 hub 基因、模块 | `edges`（geneA/geneB/combined_score） | `node_metrics`, `hub_genes`, `module_genes`, `ppi_summary`, `network_plot` |
| `maf_mutation_landscape` | MAF 突变图谱、Ti/Tv 与 oncoplot | `maf` | `sample_summary`, `gene_summary`, `titv_summary`, `mutation_summary`, `oncoplot`, `top_genes_plot` |
| `cnv_segment_comparison` | 两个样本的 CNV 片段比较与基因组概览图 | `cns_parental`, `cns_resistant` | `compared_cnv`, `cnv_summary`, `overview_case1`, `overview_case2` |
| `drug_response_correlation` | 表达/通路评分与药物反应相关性分析 | `expression`, `drug_response`，可选 `gene_sets` | `correlation_results`, `drug_response_summary`, `top_correlations_plot` |
| `methylation_dmr_analysis` | 差异甲基化区域分类、火山图与热图 | `dmr_result`，可选 `methylation_matrix`、`group` | `dmr_classified`, `dmr_summary`, `volcano_plot`, `dmr_heatmap` |
| `msi_score_calculation` | MSI 评分与标志物位点统计 | `mutations`, `reference_markers` | `msi_result`, `marker_status`, `msi_summary`, `msi_plot` |
| `mutation_comparison` | 亲本 vs 耐药样本突变比较与候选筛选 | `parental_tsv`, `resistance_tsv` | `resistance_specific`, `resistance_af_increased`, `mutation_comparison_summary`, `top_candidates_plot` |
| `crispr_screen_qc` | CRISPR 文库/筛选质控与分布图 | `count_summary`, `counts` | `qc_summary`, `crispr_qc_summary`, `mapping_plot`, `uniformity_plot`, `count_distribution_plot` |
| `sgrna_cut_efficiency` | sgRNA 切割效率/indel 分类统计 | `fastq`；参数 `sgRNA`、`reference` | `cut_efficiency`, `cut_efficiency_summary`, `cut_efficiency_plot` |
| `wgcna_coexpression` | WGCNA 共表达模块与模块-性状相关性 | `expression`，可选 `traits` | `module_genes`, `module_eigengenes`, `module_trait_correlation`, `wgcna_summary`, `soft_power_plot`, `module_dendrogram`, 可选 `module_trait_heatmap` |

- 输入体检与自适配：`format: profile:*` 声明会在执行前校验方向/转置、分隔符、列名、
  样本对齐、重复/空值等；可修复时生成规范化副本（原文件只读）并记录来源。
  支持 CSV/TSV/TXT（含 `.gz` 与常见遗留编码）和 `.xlsx`（自动转为 UTF-8 CSV 副本）；
  宽矩阵中的非表达注释列（`gene_name` / `gene_type` / `Entrez_Gene_Id` 等）会被自动识别并
  剔除；TCGA barcode 的 12/15/16 位缩写会做唯一化别名对齐；输入声明 `type: path` 时
  可直接接受目录（例如逐样本表达文件目录）。
- 数据预处理系统：`bioa/data/preprocessing.py` 统一识别矩阵/分组表/样本表/目录角色，
  在调用认证技能前按 `bioa.sample_selection/v1` 对**所有相关输入**做确定性过滤（counts、
  通用表达矩阵、metadata/traits/clinical 表），并支持宽表分组矩阵先规范化后筛选；
  `bioa/data/remediation.py` 对无法安全自动修复的问题（缺失值、重复基因/样本、样本 ID
  不一致、旧版 `.xls` 等）生成可执行的“处理建议”，不会静默修改统计语义。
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
  `mean`/`median` 按行填充、`intersection` 只保留所有文件共有基因或 `error` 报错；
  重复基因支持 `duplicate_gene_policy=sum|mean|max|first`。
- 宽矩阵中的 `gene_length`/`effective_length` 等数值注释列会被识别并剔除；
  摘要 `gene_cleaning.gene_id_type` 会标注 ensembl/symbol/entrez/mixed，并在
  Ensembl ID 场景提示使用 `gene_id_convert`。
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

### 可视化样式与多轮优化

所有生成图片的技能（`visualize_de`、`differential_expression`、`explore_data`、
`deg_heatmap`、`sample_clustering`、`batch_correction`、`normalize_expression`、
`enrichment_analysis`、`gsea_prerank`、`survival_analysis`、`roc_analysis`、
`maf_mutation_landscape`、`wgcna_coexpression` 等）都暴露同一个 `style` 对象参数：

| 字段 | 取值 | 默认 | 说明 |
|---|---|---|---|
| `theme` | `classic` / `minimal` / `nature` / `lancet` / `cell` / `dark` / `nejm` / `jama` / `aaas` / `jco` | `classic` | 图表主题预设（坐标轴、网格、图例位置、标题样式） |
| `palette` | `npg` / `lancet` / `nejm` / `jama` / `aaas` / `jco` / `okabe_ito` / `viridis` / `heat` / `set1` / `pastel` / `custom_blue_red` | `npg` | 离散配色；未填时兼容旧的顶层 `palette` 参数 |
| `background` | `white` / `transparent` / `dark` | `white` | 图片背景；dark 主题自动使用深色背景 |
| `font_family` | `sans` / `serif` | `sans` | 字体族（无衬线/衬线） |
| `font_size` | 整数（8–36） | `15` | 主题基础字号 |
| `label_size` | 数值（1–12） | `3` | 数据标签 / 基因标注字号 |
| `label_rotation` | 布尔 | `false` | 旋转 x 轴标签（热图为列标签）45° |
| `show_grid` | 布尔 | `false` | 显示主网格线 |
| `width` / `height` | 英寸 | `6` / `6` | 图片宽高 |
| `dpi` | 整数 | `300` | 图片分辨率 |

`visualize_de` 与 `differential_expression` 还支持 `highlight_genes`（逗号分隔）：
在条形图/火山图中标注指定基因；`visualize_de` 会将不在 top N 内的被标注基因也加入
图中，但不改变差异统计结果。

典型对话：

```text
❯ 可视化 top 10 差异基因
❯ 确认
❯ 换成 Nature 风格，把 TP53 标出来
  （立即基于已有结果重绘，不重跑分析、无需再次确认）
❯ 字体大一点，标签旋转
  （继续在现有结果上重绘）
❯ 换成 lancet 配色，加网格，width 8 height 5
  （继续在现有结果上重绘）
```

- **元数据反馈**：每次绘图执行后，技能 summary JSON 会追加实际生效的 `style`、
  `figures`（文件名/格式/字节数）以及高亮基因匹配情况；`visualize_de` 与
  `differential_expression` 摘要还包含 `top_genes`、`logfc_range`、`padj_min`
  等轻量索引，并写入项目记忆供下一轮引用。
- **多轮继承**：样式请求只更新用户明确提到的字段（如“字体大一点”会在上一轮
  `font_size` 基础上 +3），其余样式、分析参数与输入自动继承。
- **结果固定、只重绘不重算**：样式/高亮/绘图 top-N 微调由 Presentation 引擎基于已保存的
  结果表重新渲染（`bioa/presentation/rerender.py`），不执行 R 分析脚本，不改变
  `DE_result.csv` 等统计表、`run_id` 与分析参数；返回结果中明确标记
  `analysis_rerun=false`。修改方法/对比/输入等统计参数仍走正常提案-确认流程。
- **自然语言与 LLM 双通道**：规则模式可离线识别主题/配色/字号/旋转/网格/宽高/DPI/
  高亮基因等中文与英文表达；LLM 模式通过工具 schema 直接填写嵌套 `style` 对象，
  并可读取 `visual_metadata`（上一轮的样式、图形和高亮信息）。
- **杂乱图简化**：用户反馈“太乱/拥挤/标签重叠”时，自动隐藏网格、旋转标签，
  将 `visualize_de` 的 `top_n` 收敛到最多 10，并把多个高亮基因收敛为 1 个。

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
│       ├── clipboard.py    # 剪贴板复制辅助（OSC 52 + 系统剪贴板）
│       ├── theme.tcss      # 主题样式
│       ├── render.py       # Rich 渲染（欢迎页、表格、帮助、状态）
│       └── classic.py      # 经典 REPL 与单次输出
├── envs/                   # [Mamba] 按 profile 管理的 R 分析环境（gitignored）
├── skills/                 # 27 个内置技能
├── tests/                  # 单元 / 集成 / TUI Pilot 测试
├── data/                   # 安装目录运行时数据（gitignored）
│   ├── bioa.db             # 项目、消息、上下文、任务、产物、血缘
│   ├── logs/bioa.log       # 轮转日志（5 × 10MB）
│   ├── input_history/      # 各项目的输入框历史（↑/↓ 回溯）
│   ├── config/             # --init 生成的 Rprofile / setup_conda_env.sh
│   ├── community_skills/   # --skill-install 安装的第三方社区技能
│   └── workspaces/<project_id>/
│       ├── normalized/           # 输入适配后的规范化副本
│       └── _runs/<run_id>/       # 每次运行的不可变归档
│
└── <项目数据目录>/           # 用户绑定的 data_root（原始数据保持只读）
    ├── counts.csv / group.csv ...
    └── BioA_results/         # 默认项目结果目录（output_mode=project）
        ├── <skill>/...       # 各技能产物（如 differential_expression/DE_result.csv）
        │   ├── metadata.json             # 绘图技能样式/图片/高亮元数据（伴随文件）
        │   └── run_manifest_<run_id>.json # 输入哈希/版本/随机种子/产物哈希
        ├── logs/             # 最近一次执行日志
        └── .bioa_results     # 标记文件：输入发现会自动跳过该目录
├── docs/                   # 部署、路线图状态、开发变更文档
├── Dockerfile / .dockerignore
├── .env                    # 本地配置（gitignored）
├── .env.example
├── install.sh              # 支持 --venv（uv）与 --conda 后端
└── pyproject.toml
```

---

## 8. 开发与测试

项目开发文档：
- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md)：完整开发文档（架构/模块/契约/环境/测试/扩展指南）
- [`docs/dev_changes.md`](docs/dev_changes.md)：开发变更记录（可视化、环境配置、路线图迭代）
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)：部署策略（Conda/Docker/懒加载/初始化/双轨环境）
- [`docs/ROADMAP_STATUS.md`](docs/ROADMAP_STATUS.md)：演进路线图逐项实现状态


```bash
cd /root/r_agent/BioA
./install.sh                      # 或手动：uv venv .venv && uv pip install -e . pytest pytest-asyncio
.venv/bin/python -m pytest -q
```

测试覆盖：

- 原有的技能契约、执行器、输入体检/适配、Agent 规则/访谈/LLM 规划、全部内置技能 R 端到端；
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
  历史重建、项目切换、附件与未知命令、↑/↓ 输入历史与持久化、终端原生选中复制与 `/copy`；
- R 包安装：自然语言/LLM 工具/规则意图识别、CRAN 多镜像与 Bioconductor 回退验证、
  环境冲突早停、缺失包自动安装重试；Conda 后端优先安装与回退、执行前缺失包预检；
- 环境与部署：R 缺失引导/`--install-r` dry-run、`--init` 配置生成、Conda 脚本、
  Dockerfile/.dockerignore 检查、`install.sh --conda` 语法与帮助；
- 路线图升级：输入泛化（max/mean 重复基因、mean/median 缺失填充、TPM+gene_length、
  Ensembl 识别）、社区技能 Git 安装与契约执行、`run_manifest.json`、`--replay` 复现；
- 弹性可视化与多轮：30 个自然语言用例批量回归（15 基础 + 10 单轮视觉 + 5 多轮），
  主题/配色/背景/字体/高亮/杂乱图简化/多轮样式继承与 metadata.json 校验。

批处理回归：

```bash
.venv/bin/python tests/run_batch_tests.py
# 生成 tests/report_final.md（最近一次：30/30 通过）
```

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
- **样式微调仅重绘不重算**：对已完成的绘图/分析技能，样式、高亮与绘图 top-N 的修改会基于
  保存的结果表调用 Presentation 渲染器重绘（SVG），不重新执行统计技能；其余统计参数修改仍
  会通过提案-确认后重新执行技能。专业 HTML 报告（NSFChelp 风格）基于已保存结果生成。
- **运行中的 R 任务不可从 TUI 中断**：`Ctrl+C` 在分析执行期间只提示等待，不会终止 R 子进程；
  R 执行受运行器超时与路径白名单约束。
- **会话确认不是不可篡改审批**：记录 `Artifact` 与 `ProvenanceRecord`，审批/执行表的
  append-only 尚未强制化。
- **可复现性**：每次运行生成 `run_manifest.json`（输入/产物哈希、技能/Python/R 版本、
  随机种子）并支持 `BioA --replay <run_id>`；尚未生成 `renv.lock`/完整 lockfile。
- **环境依赖**：分析技能需要 R 运行时；无 R 时 `BioA --init/--doctor` 会给出指引，
  可用 `BioA --install-r` 或 `./install.sh --conda` 安装。Conda 后端依赖本机已安装
  conda/mamba；Docker 镜像提供 `Dockerfile`，未在 CI 中执行完整镜像构建。
- **第三方技能**：`--skill-install` 会安装可本地执行的 R/Python 脚本，仅应安装可信仓库；
  目前尚无内核级文件系统沙箱。
- **TUI 终端要求**：需要 UTF-8 与 256 色以上终端（Linux/macOS 常见终端、Windows Terminal 等）；
  非 TTY 或 `--classic` 自动回退纯文本模式。
- **无网页/HTTP 接口**：这是 BioA 的有意取舍；需要自动化时使用 `BioA -m ... --json`。
- **脚本中使用 .env 密钥**：`.env` 仅保存在本机且被忽略，请勿提交或分享。

---

## v1.0 架构升级（Phase 0–7）

在保留原有 CLI/TUI 与 27 个内置技能的前提下，新增分层基础设施：

- **数据标准化层 `bioa/data/`**：`DatasetSpec`（字段状态 user_provided / system_inferred /
  user_confirmed / undetermined）、标准 Data Profile、确定性 `DataProfiler`、
  `DataAdapter`（inspect/propose/transform/validate/materialize，原始文件只读）、
  表格支持 CSV/TSV/TXT(.gz)/XLSX、`DataInterviewer`（分组/尺度/方法兼容性澄清）。
- **技能契约与执行引擎 `bioa/skills/{base,executor}.py`**：`BaseSkill`、`SkillResult`、
  生命周期状态机；契约新增 `preconditions`、`scientific_constraints`。
- **科学 QC 与基准 `bioa/validation/`、`bioa/benchmark/`、`benchmarks/`**：
  Pre/Post-analysis QC（BLOCKER/WARNING/INFO）与 Differential Expression 8 个标准案例。
  `BioA --benchmark` 运行基准；`BioA --inspect-data FILE` 查看数据画像。
- **统一结果层 `bioa/results/`**：`AnalysisResult`、`ArtifactRecord`、`ArtifactStore`、
  Provenance；每次执行自动写入结果索引与 `dataset_spec.json`。
- **展示层 `bioa/presentation/`**：10 个 SVG Renderer（volcano/heatmap/ma_plot/pca/
  boxplot/survival_plot/roc_plot/enrichment_plot/gsea_plot/network_plot）、StyleSpec 主题、
  多 Panel 组合（A/B/C）、结构化解读、Markdown/HTML 报告。改样式不重跑统计。
- **编排与工作流 `bioa/core/`**：统一错误体系、TaskIntent/AnalysisPlan Schema、
  任务状态机、ClarificationManager、分层 ContextManager、Analysis Plan Card、
  WorkflowEngine（DAG、失败传播、条件跳过、断点续跑、取消）。

文档：`docs/ARCHITECTURE.md`、`docs/DATA_STANDARD.md`、`docs/SKILL_SPECIFICATION.md`、
`docs/DEVELOPMENT_BACKLOG.md`、`docs/AUDIT_REPORT.md`、`docs/TEST_BASELINE.md`。
