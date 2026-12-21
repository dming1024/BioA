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
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito]
      default: npg
      description: "SCI-grade discrete palette for group colors in the PCA plot (default npg)."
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
dependencies:
  r_packages: [ggplot2, jsonlite]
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
