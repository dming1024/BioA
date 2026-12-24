---
name: batch_correction
version: 0.1.0
language: r
description: >-
  Remove technical batch effects from a bulk gene × sample counts matrix using
  limma::removeBatchEffect on TMM log2-CPM, with sample metadata (colData-like
  table) supplying batch and optional biological group columns to preserve.
  Produces a corrected log-expression (log2-CPM) matrix EXPLICITLY marked
  matrix_semantics=log_expression_batch_adjusted / count_based_de_allowed=false,
  a batch-correction summary and a before/after PCA figure. Use only for
  exploratory analysis/visualization; the corrected matrix MUST NOT be used as
  raw counts input to DESeq2/edgeR/limma-voom or differential_expression (use
  original raw counts + complete metadata with batch as a DE model covariate).
triggers:
  - 批次效应
  - 批次校正
  - 去除批次
  - 校正批次
  - 去批次
  - 批次
  - batch effect
  - batch correction
  - remove batch
  - correct batch
  - combat
entrypoint:
  file: lib/analysis.R
  call: run_batch_correction
inputs:
  required: [counts, metadata]
  properties:
    counts:
      type: file
      format: profile:counts_matrix
      description: "Gene × sample counts matrix (first column = gene id, sample columns)."
    metadata:
      type: file
      format: profile:generic_table
      description: "Sample metadata / colData table with one row per sample: sample id column plus batch (and optional group) columns or 'key: value' cells."
params:
  properties:
    batch_field:
      type: string
      description: "Batch column name or 'key: value' cell key in metadata. Auto-detects batch/plate/run/lane/center/批次 if omitted."
    group_field:
      type: string
      description: "Optional biological group column to preserve during correction. Auto-detects group/condition/treatment if omitted."
    sample_column:
      type: string
      description: "Sample-id column in metadata. Auto-detects sample/id/gsm/... or the column best matching counts columns."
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
      description: "Number of most-variable genes used for the before/after PCA plot."
    method:
      type: string
      enum: [limma]
      default: limma
      description: "Batch correction method (limma::removeBatchEffect on log2-CPM)."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for batch colors in the PCA plot (default npg)."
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
  - artifact: corrected_matrix
    kind: table
    path: outputs/corrected_expression.csv
    schema:
      columns: [gene]
      types: {gene: string}
  - artifact: batch_summary
    kind: report
    path: outputs/batch_summary.json
    schema:
      required_keys:
        - method
        - batch_field
        - group_field
        - n_samples
        - n_batches
        - batches
        - n_genes_input
        - n_genes_kept
        - pc1_variance_pct_before
        - pc1_variance_pct_after
        - warnings
  - artifact: pca_before_after
    kind: figure
    path: outputs/pca_before_after.png
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [edgeR, limma, ggplot2, jsonlite]
validation:
  min_samples: 2

preconditions:
  min_samples: 2
  min_rows: 2
scientific_constraints:
  - "Output is limma::removeBatchEffect log2-CPM and is marked matrix_semantics=log_expression_batch_adjusted with count_based_de_allowed=false."
  - "Corrected log-expression matrices are only for exploratory analysis/visualization and must never be passed as counts to differential_expression, DESeq2, edgeR or limma-voom."
---

# batch_correction

使用样本元数据（类似 DESeq2 `colData`）中的批次列，基于 limma::removeBatchEffect 在校正后的 log2-CPM 上去除批次效应。

## 何时使用

- 用户明确提到批次效应、批次校正、去批次，或 metadata 中有 batch/plate/run/lane 等列。
- 用户希望在 PCA/聚类/热图前消除技术批次影响，同时保留生物学分组差异。
- 若用户只是要标准化 counts，选 `normalize_expression`；若只是查看分组与 PCA，选 `explore_data`。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `counts` 与 `metadata`：优先继承项目已有输入；metadata 需包含样本 ID、批次列及可选分组列。
- `batch_field`：批次列名；未提供时自动识别 batch/plate/run/lane/center/批次 等列；找不到时列出 metadata 可用列请用户指定。
- `group_field`：希望保留的生物学分组列（如 condition/group）；未提供时尝试自动识别，若找不到会在结果中警告。
- `sample_column`：样本 ID 列，默认自动识别并与 counts 列名对齐。
- `min_count` / `min_samples`：低表达过滤规则，默认 count ≥ 10 且至少 1 个样本。

## 产出

- `corrected_matrix`：`outputs/corrected_expression.csv`（gene + 样本列，批次校正后的 log2-CPM）
- `batch_summary`：`outputs/batch_summary.json`
- `pca_before_after`：`outputs/pca_before_after.png`（校正前后 PCA 对比，按批次着色）

## 结果解读

- 报告使用的批次字段、分组字段、批次数量与各批次样本数、过滤前后基因数。
- 指出校正前后 PCA 方差解释比例与批次混合情况；若只有 1 个批次或未提供生物学分组，要明确说明局限。
- 若分组与批次完全混杂（confounded），必须警告无法在保留分组的同时去除批次，并说明结果仅探索性。

## 注意事项

- 输出为 log2-CPM 尺度的校正矩阵（Artifact Metadata 标记 `matrix_semantics=log_expression_batch_adjusted`、`count_based_de_allowed=false`），仅用于明确标记的探索性分析/可视化（如本技能的 PCA 图）。
- **严禁**将校正后的 log-expression/log2-CPM 矩阵作为 DESeq2/edgeR/limma-voom 或 differential_expression 的 raw counts 输入；差异表达必须使用原始 raw counts + 完整样本 metadata，并在设计可估计时将 batch 作为模型协变量（完全混杂时阻断）。
- 本方法假设批次与生物学分组不是完全混杂；完全混杂时结果不可用于生物学结论。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

