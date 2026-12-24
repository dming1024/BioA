---
name: normalize_expression
version: 0.1.0
language: r
description: >-
  Normalize a gene × sample counts matrix to log2-CPM (TMM or library-size CPM)
  or TPM (requires an optional gene-length table), filter low-count genes,
  export the normalized expression matrix, a structured summary and a PCA plot.
  Use when the user asks to normalize counts, compute TMM/CPM/log2-CPM/TPM
  values, filter lowly expressed genes, export a normalized matrix for
  clustering or heatmaps, or prepare counts for downstream analysis.
triggers:
  - 标准化
  - 归一化
  - 标准化表达矩阵
  - 表达量标准化
  - 数据标准化
  - 过滤低表达基因
  - 低表达基因过滤
  - normalize
  - normalization
  - log2cpm
  - log2-cpm
  - log2 cpm
  - logcpm
  - tmm
  - cpm
  - tpm
  - 计算tpm
  - 基因长度
entrypoint:
  file: lib/analysis.R
  call: run_normalize_expression
inputs:
  required: [counts]
  properties:
    counts:
      type: file
      format: profile:counts_matrix
      description: "Gene × sample counts matrix (first column = gene id, sample columns)."
    group:
      type: file
      format: profile:sample_group_table
      description: "Optional sample/group table used only to color the PCA plot."
    gene_lengths:
      type: file
      format: profile:generic_table
      description: "Optional gene-length table (gene id + length in bp, e.g. gene,length) required when method=tpm."
params:
  properties:
    method:
      type: string
      enum: [tmm_log2cpm, log2cpm, tpm]
      default: tmm_log2cpm
      description: "Normalization method: TMM-adjusted log2-CPM (default), library-size log2-CPM, or TPM (requires gene_lengths input)."
    min_count:
      type: integer
      default: 10
      description: "Keep genes with count >= min_count in at least min_samples samples."
    min_samples:
      type: integer
      default: 1
      description: "Minimum number of samples meeting min_count for a gene to be kept."
    top_variable_genes:
      type: integer
      default: 500
      description: "Number of most-variable genes used for the PCA plot."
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
  - artifact: normalized_matrix
    kind: table
    path: outputs/normalized_expression.csv
    schema:
      columns: [gene]
      types: {gene: string}
  - artifact: normalize_summary
    kind: report
    path: outputs/normalize_summary.json
    schema:
      required_keys:
        - method
        - n_input_genes
        - n_genes_kept
        - n_samples
        - min_count
        - min_samples
        - pc1_variance_pct
        - pc2_variance_pct
        - warnings
  - artifact: normalized_pca
    kind: figure
    path: outputs/normalized_pca.png
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [edgeR, ggplot2, jsonlite]
validation:
  min_samples: 2

preconditions:
  min_rows: 2
  min_samples: 2
scientific_constraints:
  - "Count-based normalization requires a raw counts input matrix (non-negative integers); normalized output is log-expression and is not raw counts for DE."
---

# normalize_expression

对 counts 表达矩阵进行低表达过滤和 log2-CPM 标准化（支持 TMM），导出标准化矩阵与 PCA 图。

## 何时使用

- 用户要求把 counts 标准化/归一化，计算 CPM、log2CPM 或 TMM 值，过滤低表达基因。
- 用户希望导出标准化表达矩阵用于后续热图、聚类或探索分析。
- 若用户要导入异构数据格式（TCGA/逐样本文件），先用 `expression_import`；若只需质控概览，选 `explore_data`。

## 必须澄清的问题

- `counts`：优先继承项目已有 counts 输入。
- `group`（可选）：提供后仅用于 PCA 图按分组着色。
- `method`：默认 `tmm_log2cpm`（TMM 校正后 log2-CPM）；可指定 `log2cpm` 或 `tpm`。
- `gene_lengths`：仅 `method=tpm` 时需要，提供基因 ID 与长度（bp）两列表格；若用户要 TPM 但未提供长度表，应说明 TPM 需要基因长度并请用户提供。
- `min_count` / `min_samples`：低表达过滤规则，默认 count ≥ 10 且在至少 1 个样本中满足。
- `top_variable_genes`：PCA 使用的高变基因数，默认 500。
- `palette`：PCA 分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。

## 产出

- `normalized_matrix`：`outputs/normalized_expression.csv`（`method=tpm` 时为 TPM 值；其余方法为 log2-CPM）
- `normalize_summary`：`outputs/normalize_summary.json`
- `normalized_pca`：`outputs/normalized_pca.png`

## 结果解读

- 报告过滤前后基因数、样本数、标准化方法与参数，以及 PCA 前两主成分解释的方差比例。
- 说明输出矩阵为 log2(CPM + 1) 或 TPM；TMM 方法会给出各样本的归一化因子，TPM 方法会说明匹配到的基因长度数与丢弃基因数。
- 若输入为非整数表达值，提醒 log2-CPM 方法本为 counts 设计，建议确认数据类型。

## 注意事项

- 不会自动把 log2-CPM 恢复为线性尺度；输出矩阵用于下游探索/可视化，不建议直接作为 counts 输入差异表达技能。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

