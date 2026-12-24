---
name: survival_analysis
version: 0.1.0
language: r
description: >-
  Kaplan-Meier survival analysis, log-rank test and Cox proportional-hazards
  regression for clinical follow-up tables (time, event status, group and
  optional covariates/continuous features). Produces KM curves, survival
  summaries, hazard ratios with confidence intervals and a forest plot.
triggers:
  - 生存分析
  - 生存曲线
  - kaplan
  - kaplan-meier
  - km曲线
  - kaplan meier
  - cox
  - cox回归
  - 风险比
  - hazard ratio
  - logrank
  - log-rank
  - survival
  - 预后分析
  - prognostic
  - 无进展生存
  - overall survival
entrypoint:
  file: lib/analysis.R
  call: run_survival_analysis
inputs:
  required: [clinical]
  properties:
    clinical:
      type: file
      format: generic_table
      description: >-
        Sample-level clinical table (CSV/TSV). Must contain a follow-up time
        column, a binary event/status column (1 = event, 0 = censored), and a
        grouping column (or feature columns). Optional covariates may also be
        present.
params:
  required: []
  properties:
    time_col:
      type: string
      default: time
      description: "Column name of follow-up time."
    status_col:
      type: string
      default: status
      description: "Column name of event indicator (1 = event/death, 0 = censored)."
    group_col:
      type: string
      default: group
      description: "Column name of the grouping variable for KM and log-rank test."
    covariates:
      type: string
      default: ""
      description: "Optional comma-separated covariate columns for multivariable Cox (e.g. 'age,sex')."
    feature_cols:
      type: string
      default: ""
      description: "Optional comma-separated numeric columns for additional univariate Cox models (e.g. gene expression columns)."
    time_unit:
      type: string
      enum: [days, months, years]
      default: days
      description: "Unit of the time column, used for axis labeling only."
    split_method:
      type: string
      enum: [none, median]
      default: median
      description: "For feature_cols: if median, also fits a log-rank test and KM split at the feature median."
    alpha:
      type: number
      default: 0.05
      description: "Significance level used when flagging results."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for KM group curve colors (default npg)."
    style:
      type: object
      default: {}
      description: >-
        Visualization style overrides (all sub-fields optional; omitted fields
        keep defaults or the previous run's style). Supports multi-turn
        refinement such as "use Nature style", "larger font", "rotate labels".
      properties:
        theme:
          type: string
          enum: [classic, minimal, nature, lancet, cell, dark, nejm, jama, aaas, jco]
          default: classic
          description: "Theme preset: classic (default), minimal, nature, lancet, cell, dark, nejm, jama, aaas, jco."
        palette:
          type: string
          enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
          description: "Discrete color palette (omit to use the legacy palette param or npg)."
        font_size:
          type: integer
          default: 15
          description: "Base font size for the theme (default 15)."
        label_size:
          type: number
          default: 3
          description: "Data-label / gene-annotation text size (default 3)."
        label_rotation:
          type: boolean
          default: false
          description: "Rotate x-axis labels by 45 degrees (or heatmap column labels)."
        show_grid:
          type: boolean
          default: false
          description: "Show major background grid lines."
        background:
          type: string
          enum: [white, transparent, dark]
          default: white
          description: "Figure background: white (default), transparent, or dark."
        font_family:
          type: string
          enum: [sans, serif]
          default: sans
          description: "Font family: sans (default) or serif."
        width:
          type: number
          default: 6
          description: "Figure width in inches (default 6)."
        height:
          type: number
          default: 6
          description: "Figure height in inches (default 6)."
        dpi:
          type: integer
          default: 300
          description: "Figure resolution in DPI (default 300)."
outputs:
  - artifact: km_summary
    kind: table
    path: outputs/km_summary.csv
    schema:
      columns: [group, n, events, median_survival, ci_lower, ci_upper, logrank_pvalue]
      types:
        group: string
        n: number
        events: number
        median_survival: number
        ci_lower: number
        ci_upper: number
        logrank_pvalue: number
  - artifact: cox_results
    kind: table
    path: outputs/cox_results.csv
    schema:
      columns: [model, term, hr, ci_lower, ci_upper, pvalue, n]
      types:
        model: string
        term: string
        hr: number
        ci_lower: number
        ci_upper: number
        pvalue: number
        n: number
  - artifact: survival_summary
    kind: report
    path: outputs/survival_summary.json
    schema:
      required_keys:
        - time_col
        - status_col
        - group_col
        - n_samples
        - n_events
        - group_levels
        - logrank_pvalue
        - warnings
  - artifact: km_plot
    kind: figure
    path: outputs/km_plot.png
  - artifact: forest_plot
    kind: figure
    path: outputs/forest_plot.png
environment:
  profile: bioa-omics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [survival, ggplot2, jsonlite]


preconditions:
  min_rows: 2
scientific_constraints:
  - "Follow-up time and event-status columns must be non-empty; event status is binary (1=event, 0=censored)."
---

# survival_analysis

对临床随访表进行 Kaplan-Meier 生存曲线、log-rank 检验和 Cox 比例风险回归分析。

## 何时使用

- 用户提供包含随访时间、事件状态（0/1）和分组（如高低表达、突变/野生型、风险分组）的临床表，要求做生存分析、KM 曲线、log-rank 或 Cox 回归。
- 需要同时评估多个临床协变量或连续特征（如基因表达）的预后效应。
- 不适用于：只有表达矩阵而没有任何生存随访信息的输入；此时应先准备临床表。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `time_col` / `status_col` / `group_col`：默认 `time` / `status` / `group`。若列名不同（常见 `OS.time`、`OS`、`fustat`、`vital_status`），必须确认或显式传入。
- `status_col` 的编码：约定 1 = 事件（死亡/复发），0 = 删失；若原表使用其他编码（如 Dead/Alive），需先在预处理阶段转换。
- `covariates`：多因素 Cox 需要的协变量，逗号分隔；不指定则只做分组单因素 Cox。
- `feature_cols`：需要额外评估的连续变量列（如多个基因），逗号分隔。
- `time_unit`：仅影响图轴标签，不改变数值。

## 产出

- `km_summary`：`outputs/km_summary.csv`，各分组样本数、事件数、中位生存时间及 95% CI、整体 log-rank p 值。
- `cox_results`：`outputs/cox_results.csv`，Cox 模型的 HR、95% CI、p 值和样本量；分组变量按首个水平为参考组。
- `survival_summary`：`outputs/survival_summary.json`，分析参数、样本/事件数、分组水平、log-rank p 值及警告。
- `km_plot`：`outputs/km_plot.png`，分组 KM 曲线（含删失标记与 log-rank p 值）。
- `forest_plot`：`outputs/forest_plot.png`，Cox 结果 HR 森林图。

## 结果解读

- 报告各分组中位生存时间、log-rank p 值、主要暴露/分组变量的 HR（95% CI）和 p 值。
- HR > 1 表示风险升高；HR < 1 表示保护。
- 多因素 Cox 需要检查协变量缺失导致的样本量下降；KM 图应结合样本量/事件数判断稳定性。
- 中位生存时间无法估计时输出为 NA，应说明随访时间不足或事件数不足。

## 注意事项

- 事件定义：`status` 必须为 0/1；其他编码会被尝试按 0/非 0 或字符标签转换，但强烈建议输入前明确编码。
- 分组变量为多分类时，Cox 会输出相对参考组的多个 HR；KM 图最多展示 6 组，超过会截断并给出警告。
- 连续 `feature_cols` 的 Cox 为每单位（或每 log 单位）HR；`split_method=median` 时额外按中位数二分组做 log-rank 并写入 summary 的 `feature_km`。
- Cox 模型在完全分离、协变量共线或样本量不足时会失败/警告，结果中保留 NA 并在 summary 中记录 warnings。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

