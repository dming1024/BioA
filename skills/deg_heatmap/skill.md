---
name: deg_heatmap
version: 0.1.0
language: r
description: >-
  Clustered heatmap of top differentially expressed genes from a counts matrix,
  a sample/group table and a differential-expression result table. Computes
  log2-CPM, selects significant DE genes (or the top genes by significance when
  none pass the thresholds), row z-scores expression values, annotates samples
  by group and renders the heatmap with pheatmap. Use when the user asks for a
  DEG heatmap, gene expression heatmap, hierarchical clustering of
  differentially expressed genes, or to show top genes across samples.
triggers:
  - 差异基因热图
  - 差异热图
  - 基因热图
  - 基因表达热图
  - 表达热图
  - 显著基因热图
  - top基因热图
  - 基因聚类热图
  - deg heatmap
  - gene heatmap
  - gene expression heatmap
  - differential expression heatmap
entrypoint:
  file: lib/analysis.R
  call: run_deg_heatmap
inputs:
  required: [counts, group, de_result]
  properties:
    counts:
      type: file
      format: profile:counts_matrix
      description: "Gene × sample counts matrix (first column = gene id, sample columns)."
    group:
      type: file
      format: profile:sample_group_table
      description: "Sample metadata table with columns sample, group (one row per sample)."
    de_result:
      type: file
      format: profile:de_result_table
      description: "DE result table with columns gene, logFC, pvalue, padj (e.g. differential_expression artifact de_result)."
params:
  properties:
    top_n:
      type: integer
      default: 30
      description: "Maximum number of top DE genes shown in the heatmap."
    lfc_cutoff:
      type: number
      default: 1.0
      description: "Absolute log2 fold-change threshold for selecting significant genes."
    padj_cutoff:
      type: number
      default: 0.05
      description: "Adjusted p-value threshold for selecting significant genes."
    scale:
      type: string
      enum: [zscore, none]
      default: zscore
      description: "Row scaling: zscore standardizes each gene across samples; none uses log2-CPM values."
    cluster_genes:
      type: boolean
      default: true
      description: "Whether to hierarchically cluster rows (genes)."
    cluster_samples:
      type: boolean
      default: true
      description: "Whether to hierarchically cluster columns (samples)."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for sample-group annotation colors (default npg)."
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
  - artifact: deg_genes
    kind: table
    path: outputs/deg_genes.csv
    schema:
      columns: [gene, logFC, pvalue, padj, direction]
      types: {gene: string, logFC: number, pvalue: number, padj: number, direction: string}
  - artifact: deg_heatmap_summary
    kind: report
    path: outputs/deg_heatmap_summary.json
    schema:
      required_keys:
        - n_genes_input
        - n_significant
        - n_up
        - n_down
        - n_plotted
        - lfc_cutoff
        - padj_cutoff
        - scale
        - warnings
  - artifact: deg_heatmap
    kind: figure
    path: outputs/deg_heatmap.png
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [pheatmap, ggplot2, jsonlite]
validation:
  min_samples: 2
---

# deg_heatmap

基于 counts 表达矩阵、样本分组表和差异表达结果，绘制 top 差异基因的聚类热图。

## 何时使用

- 用户已有差异分析结果，要求画差异基因热图、基因表达热图、对显著基因做层次聚类展示。
- 若用户只要样本间相关性热图，选 `sample_clustering`；若只要 logFC 条形图，选 `visualize_de`。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `counts` / `group` / `de_result`：优先继承项目已有输入与最新 `de_result` 产物；若尚无差异结果，先引导运行 `differential_expression`。
- `top_n`：热图展示基因数，默认 30。
- `lfc_cutoff` / `padj_cutoff`：显著基因阈值，默认 1.0 / 0.05。
- `scale`：行标准化方式，默认 `zscore`。
- `cluster_genes` / `cluster_samples`：是否对基因/样本聚类，默认均为 true。

## 产出

- `deg_genes`：`outputs/deg_genes.csv`（gene, logFC, pvalue, padj, direction）
- `deg_heatmap_summary`：`outputs/deg_heatmap_summary.json`
- `deg_heatmap`：`outputs/deg_heatmap.png`

## 结果解读

- 报告纳入热图的基因数、显著基因数及上下调计数、使用的阈值与标准化方式。
- 若显著基因不足 `top_n`，会按显著性补充并说明；若没有显著基因，会明确提示结果仅作探索性展示。
- 可建议结合富集分析或 GSEA 解读基因集层面变化。

## 注意事项

- 本技能不重新计算差异统计量，仅使用提供的 `de_result`。
- 表达值按 counts 计算 log2-CPM；若输入为非 counts 数据（如 TPM），请在解读时说明。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

