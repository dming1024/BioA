---
name: roc_analysis
version: 0.1.0
language: r
description: >-
  Receiver operating characteristic (ROC) analysis for one or more continuous
  diagnostic/prognostic scores against a binary outcome: AUC with DeLong 95%
  confidence intervals, Youden-optimal cutoff, sensitivity/specificity, ROC
  curve plot and score-distribution boxplots.
triggers:
  - roc
  - roc曲线
  - roc分析
  - auc
  - 诊断效能
  - 诊断价值
  - 灵敏度
  - 特异度
  - 截断值
  - cutoff
  - youden
  - 生物标志物评估
  - biomarker
entrypoint:
  file: lib/analysis.R
  call: run_roc_analysis
inputs:
  required: [data]
  properties:
    data:
      type: file
      format: generic_table
      description: >-
        Sample-level table (CSV/TSV) with one binary outcome column and one or
        more numeric score/marker columns.
params:
  required: []
  properties:
    outcome_col:
      type: string
      default: outcome
      description: "Column name of the binary outcome."
    positive_value:
      type: string
      default: "1"
      description: "Value of outcome_col that represents the positive class (e.g. '1', 'case', 'MSI-H')."
    score_cols:
      type: string
      default: ""
      description: "Comma-separated marker columns. Empty = use all numeric columns except outcome_col."
    direction:
      type: string
      enum: [auto, less, greater]
      default: auto
      description: "Direction of association: less = lower score predicts positive (controls < cases), greater = higher score predicts positive, auto = let pROC choose."
    alpha:
      type: number
      default: 0.05
      description: "Significance level for flagging markers."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for ROC marker curve colors (default npg)."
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
  - artifact: roc_metrics
    kind: table
    path: outputs/roc_metrics.csv
    schema:
      columns: [marker, n, n_positive, n_negative, auc, ci_lower, ci_upper,
                best_threshold, sensitivity, specificity, youden, pvalue]
      types:
        marker: string
        n: number
        n_positive: number
        n_negative: number
        auc: number
        ci_lower: number
        ci_upper: number
        best_threshold: number
        sensitivity: number
        specificity: number
        youden: number
        pvalue: number
  - artifact: roc_summary
    kind: report
    path: outputs/roc_summary.json
    schema:
      required_keys:
        - outcome_col
        - positive_value
        - n_samples
        - markers
        - best_marker
        - best_auc
        - warnings
  - artifact: roc_plot
    kind: figure
    path: outputs/roc_plot.png
  - artifact: boxplot
    kind: figure
    path: outputs/boxplot.png
environment:
  profile: bioa-omics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [pROC, ggplot2, jsonlite]

---

# roc_analysis

针对一个二分类结局评估一个或多个连续评分/标志物的 ROC 诊断效能。

## 何时使用

- 用户已有样本表，包含二分类标签（如疾病/对照、MSI-H/MSS、响应/不响应）和一个或多个连续评分（风险评分、表达量、HRD score、模型概率等），需要计算 AUC、95% CI、最佳 cutoff、灵敏度和特异度。
- 用于比较多个标志物的诊断/预测效能。
- 不适用于：连续结局的预测评估（应使用回归/相关性分析）或没有金标准二分类标签的数据。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `outcome_col` 与 `positive_value`：必须明确哪个值代表阳性类；如果原表是 0/1、Yes/No、case/control，建议显式指定。
- `score_cols`：默认为除结局列外的所有数值列；若表中还有其他数值列（如年龄、ID），必须显式指定要评估的标志物。
- `direction`：默认 `auto`；若已知“分数越高越可能阳性”可设 `greater`，“分数越低越可能阳性”可设 `less`。AUC 会随方向变化。

## 产出

- `roc_metrics`：`outputs/roc_metrics.csv`，每个标志物的 AUC、DeLong 95% CI、Youden 最佳阈值、对应灵敏度/特异度、Youden 指数和 p 值。
- `roc_summary`：`outputs/roc_summary.json`，结局定义、样本数、各标志物 AUC 列表、最佳标志物及警告。
- `roc_plot`：`outputs/roc_plot.png`，多标志物 ROC 曲线（含对角参考线）。
- `boxplot`：`outputs/boxplot.png`，各标志物在阴性/阳性组间的箱线图。

## 结果解读

- AUC = 0.5 表示无判别能力，1.0 表示完美判别；通常 0.7–0.8 可接受，0.8–0.9 良好，>0.9 优秀。
- 报告最佳标志物的 AUC、95% CI、cutoff、灵敏度与特异度，并说明 cutoff 是基于当前数据 Youden 指数所得，需外部验证。
- AUC 的 95% CI 使用 DeLong 方法（pROC）；p 值来自 Wilcoxon/Mann-Whitney 检验（等价于 AUC 与 0.5 的比较）。

## 注意事项

- 需要 R 包 `pROC`；若缺失技能会报错并提示安装。
- 删除结局或评分缺失的行；每个标志物分别用其非缺失样本计算，因此不同标志物的 n 可能不同。
- 极端不平衡的类别、样本量很小或某个标志物在组内无变异时，CI/cutoff 可能不稳定，summary 中会记录警告。
- 结局列必须恰好对应两个类别（原始值中除 `positive_value` 外的另一个值自动作为阴性类）。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

