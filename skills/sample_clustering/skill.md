---
name: sample_clustering
version: 0.1.0
language: r
description: >-
  Sample-level clustering and correlation analysis of a gene-by-sample
  expression matrix with sample metadata: computes log2-CPM, selects the most
  variable genes, clusters samples by correlation distance, and produces a
  correlation table, cluster assignments, summary and annotated heatmap. Use
  when the user asks about sample clustering, sample correlation, similarity
  heatmap, or grouping patterns among samples.
triggers:
  - 样本聚类
  - 聚类
  - cluster
  - clustering
  - 样本相关
  - 相关矩阵
  - 热图
  - heatmap
  - sample correlation
entrypoint:
  file: lib/analysis.R
  call: run_sample_clustering
inputs:
  required: [counts, group]
  properties:
    counts:
      type: file
      format: profile:counts_matrix
      description: "Matrix with genes as rows (first column = gene id) and samples as columns."
    group:
      type: file
      format: profile:sample_group_table
      description: "Table with columns sample, group (one row per sample)."
params:
  properties:
    top_variable_genes:
      type: integer
      default: 500
      description: "Number of most-variable genes used for sample correlation/clustering."
    n_clusters:
      type: integer
      default: 2
      description: "Requested number of sample clusters (cutree k; capped at n_samples)."
    linkage:
      type: string
      enum: [average, complete, ward.D2]
      default: average
      description: "Hierarchical clustering linkage method."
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
  - artifact: sample_correlation
    kind: table
    path: outputs/sample_correlation.csv
    schema:
      columns: [sample]
      types: {sample: string}
  - artifact: sample_clusters
    kind: table
    path: outputs/sample_clusters.csv
    schema:
      columns: [sample, group, cluster]
      types: {sample: string, group: string, cluster: number}
  - artifact: clustering_summary
    kind: report
    path: outputs/clustering_summary.json
    schema:
      required_keys:
        - n_samples
        - n_genes_used
        - n_clusters
        - linkage
        - top_variable_genes
        - cluster_sizes
        - warnings
  - artifact: correlation_heatmap
    kind: figure
    path: outputs/correlation_heatmap.png
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, pheatmap, jsonlite]
validation:
  min_samples: 2
---

# sample_clustering

样本层面的聚类与相关性分析：对表达矩阵计算 log2-CPM，选取高变基因，基于 Pearson
相关系数距离进行层次聚类，输出样本相关矩阵、聚类分配、摘要与带分组注释的热图。

## 何时使用

- 用户要求做样本聚类、看样本之间相似性/相关性、绘制样本相关性热图。
- 探索分组是否对应聚类结构、是否存在离群样本。
- 若用户只问文库大小/检出基因数/PCA 总体质量，选 `explore_data` 更合适。

## 必须澄清的问题

- `counts` 与 `group`：自动匹配项目文件；缺失时请用户提供路径。
- `top_variable_genes`：参与相关计算的高变基因数，默认 500。
- `n_clusters`：聚类数，默认 2；实际簇数不会超过样本数。
- `linkage`：默认 `average`；用户指定 complete/ward.D2 时按指定值。
- `palette`：热图分组注释配色（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。

## 产出

- `sample_correlation`：`outputs/sample_correlation.csv`（样本 × 样本相关矩阵）
- `sample_clusters`：`outputs/sample_clusters.csv`（sample, group, cluster）
- `clustering_summary`：`outputs/clustering_summary.json`
- `correlation_heatmap`：`outputs/correlation_heatmap.png`

## 结果解读

- 报告样本数、使用的高变基因数、实际聚类数、连接方式与警告。
- 结合分组注释说明聚类是否与分组一致；若不一致或存在低相关样本，提示可能是离群/批次效应。
- 可建议进一步做 PCA 或差异表达分析。

## 注意事项

- 输入按 counts 处理（log2 CPM）；若为 TPM 等非 count 数据，解读时需谨慎说明。
- 样本相关性基于选定高变基因，换 `top_variable_genes` 可能改变簇分配。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

