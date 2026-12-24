---
name: visualize_de
version: 0.1.0
language: r
description: >-
  Visualize and rank genes from a differential-expression result table
  (DE_result.csv): selects top genes by significance and produces a logFC bar
  chart or a volcano plot plus a summary. Use when the user asks to plot/show/
  visualize DE genes or restyle/re-render a volcano plot from an existing DE table.
triggers:
  - 可视化
  - 画图
  - 画个图
  - 绘图
  - plot
  - visualize
  - visualise
  - 条形图
  - top基因
  - top 基因
  - 排名图
  - 画一下
  - 展示
  - 画成图
  - 画出来
  - 画出
  - 作图
  - 画结果
  - 展示差异
  - 展示结果
  - 可视化结果
  - 差异结果图
entrypoint:
  file: lib/analysis.R
  call: run_visualize_de
inputs:
  required: [de_result]
  properties:
    de_result:
      type: file
      format: profile:de_result_table
      description: "DE result table with columns gene, logFC, pvalue, padj (e.g. differential_expression artifact de_result)."
params:
  properties:
    plot_type:
      type: string
      enum: [bar, volcano]
      default: bar
      description: "Figure type: bar (top-gene logFC bar chart, default) or volcano (log2FC vs -log10 adjusted p-value). Statistics are never recomputed from the DE table."
    title:
      type: string
      default: ""
      description: "Optional figure title (e.g. 'Drug response'). Empty uses the default title."
    top_n:
      type: integer
      default: 20
      description: "Number of top genes to include in top_genes table; for volcano also the number of genes labeled."
    lfc_cutoff:
      type: number
      default: 1.0
      description: "Absolute log2 fold-change threshold for significance."
    padj_cutoff:
      type: number
      default: 0.05
      description: "Adjusted p-value threshold for significance."
    highlight_genes:
      type: string
      default: ""
      description: "Comma-separated gene names to highlight/label in the figure (e.g. 'TP53,EGFR'); stats are unchanged."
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
  - artifact: top_genes
    kind: table
    path: outputs/top_genes.csv
    schema:
      columns: [gene, logFC, pvalue, padj, direction]
      types: {gene: string, logFC: number, pvalue: number, padj: number, direction: string}
  - artifact: viz_summary
    kind: report
    path: outputs/viz_summary.json
    schema:
      required_keys: [n_genes, n_significant, n_up, n_down, n_plotted]
  - artifact: top_genes_bar
    kind: figure
    path: outputs/top_genes.png
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, jsonlite]

preconditions:
  min_rows: 2
scientific_constraints:
  - "Visualization must use an existing DE result table and never re-run or alter differential-expression statistics."
---

# visualize_de

从差异表达结果表（DE_result.csv）挑选显著基因并生成 logFC 条形图和摘要。

## 何时使用

- 用户已有差异分析结果，要求画图、可视化、展示 top 基因。
- 若用户还没做差异分析，应先引导运行 `differential_expression`；若提供了现成 DE 表则直接使用。

## 必须澄清的问题

- `de_result`：优先引用项目内最新 `de_result` artifact；用户提供自有文件时确认路径。
- `top_n`：绘制基因数，默认 20；用户说“top 10”等时按指定值。
- `lfc_cutoff` / `padj_cutoff`：显著性阈值，默认 1.0 / 0.05。

## 产出

- `top_genes`：`outputs/top_genes.csv`
- `viz_summary`：`outputs/viz_summary.json`
- `top_genes_bar`：`outputs/top_genes.png`

## 结果解读

- 报告绘制基因数、显著基因数及上下调计数。
- 可建议进一步对 `de_result` 做富集分析或询问具体基因含义。

## 注意事项

- 本技能仅做可视化与排序，不重新计算差异统计量。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。
- 可用 `highlight_genes`（逗号分隔）把指定基因加入条形图并加粗标注，即使不在 top N 内也会显示。

