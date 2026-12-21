---
name: batch_correction
version: 0.1.0
language: r
description: >-
  Remove technical batch effects from a bulk gene × sample counts matrix using
  limma::removeBatchEffect on TMM log2-CPM, with sample metadata (colData-like
  table) supplying batch and optional biological group columns to preserve.
  Produces a corrected expression matrix, a batch-correction summary and a
  before/after PCA figure. Use when the user asks about batch effects, batch
  correction, plate/run/lane effects, or wants to correct a matrix before PCA,
  clustering or heatmaps.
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
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito]
      default: npg
      description: "SCI-grade discrete palette for batch colors in the PCA plot (default npg)."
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
dependencies:
  r_packages: [edgeR, limma, ggplot2, jsonlite]
validation:
  min_samples: 2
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

- 输出为 log2-CPM 尺度的校正矩阵，仅用于可视化、聚类等探索性分析；若用户希望继续做差异分析，应提示差异表达技能需将 `expression_type` 设为 `logcpm`（不会再次 log 转换），结果仅为探索性；不要当作原始 counts 使用。
- 本方法假设批次与生物学分组不是完全混杂；完全混杂时结果不可用于生物学结论。
