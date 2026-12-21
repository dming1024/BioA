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
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito]
      default: npg
      description: "SCI-grade discrete palette for sample-group annotation colors (default npg)."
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
