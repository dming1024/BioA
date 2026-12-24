---
name: explore_data
version: 0.1.0
language: r
description: >-
  Exploratory QC of a gene-by-sample expression matrix and sample metadata
  (group table): library sizes, detected genes, group balance, outlier hints
  and PCA. Use before differential expression or to answer data-quality
  questions.
triggers:
  - 质控
  - qc
  - 探索
  - 概览
  - overview
  - pca
  - 数据质量
  - 检查数据
  - explore
  - 数据分布
entrypoint:
  file: lib/analysis.R
  call: run_explore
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
      description: "Number of most-variable genes used for PCA."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for group colors in the PCA plot (default npg)."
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
  - artifact: sample_qc
    kind: table
    path: outputs/sample_qc.csv
    schema:
      columns: [sample, group, library_size, detected_genes]
      types: {sample: string, group: string, library_size: number, detected_genes: number}
  - artifact: qc_summary
    kind: report
    path: outputs/qc_summary.json
    schema:
      required_keys:
        - n_genes
        - n_samples
        - n_groups
        - groups
        - median_library_size
        - warnings
  - artifact: pca
    kind: figure
    path: outputs/pca.png
validation:
  min_samples: 2
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, jsonlite]

preconditions:
  min_rows: 2
  min_samples: 2
scientific_constraints:
  - "Input expression matrix must be non-negative numeric and sample IDs must align with the group metadata."
---

# explore_data

表达矩阵与样本分组表的探索性质控：文库大小、检出基因数、分组均衡、离群提示与 PCA。

## 何时使用

- 用户问数据质量、样本是否均衡、有没有离群样本、PCA 分布如何。
- 用户要求在差异分析前先看数据概况。
- 若用户已明确要比较两组差异，直接选 `differential_expression`，不必强制先做质控。

## 必须澄清的问题

- `counts` 与 `group`：项目文件中自动匹配；未找到时请用户提供路径或附件。
- `top_variable_genes`：PCA 使用的最高变基因数，默认 500，通常无需追问。
- `palette`：PCA 分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。

## 产出

- `sample_qc`：`outputs/sample_qc.csv`（每样本文库大小与检出基因数）
- `qc_summary`：`outputs/qc_summary.json`（样本/分组统计与警告）
- `pca`：`outputs/pca.png`

## 结果解读

- 报告基因数、样本数、分组数、文库大小中位数与警告条数。
- 如有警告（如样本量不足、分组不平衡、文库大小异常），应具体列出并建议处理方式。
- 可建议下一步做差异表达分析或可视化。

## 注意事项

- 本技能只做探索性质控，不输出显著性结论。
- 表达矩阵第一列必须是基因 ID，其余列为样本名，且与分组表的 sample 列对齐。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

