---
name: metadata_group_table
version: 0.1.0
language: r
description: >-
  Deterministic preparation of a sample/group table from an arbitrary sample
  metadata table (CSV/TSV/GZ, e.g. clinical annotation, phenotype table,
  GEO sample characteristics export). Auto-detects the sample-id column and
  group column (supports direct columns and "key: value" characteristic
  cells), optionally aligns and canonicalizes sample identifiers to an
  expression matrix header (ignoring case/whitespace/underscore differences),
  and emits a sample,group table plus a structured summary ready for
  explore_data / differential_expression / sample_clustering.
triggers:
  - metadata
  - 元数据
  - 样本注释
  - 样本分组
  - 分组表
  - group_table
  - sample group
  - sample annotation
  - clinical table
entrypoint:
  file: lib/analysis.R
  call: run_metadata_group_table
inputs:
  required: [metadata]
  properties:
    metadata:
      type: file
      format: profile:generic_table
      description: "Sample metadata table (CSV/TSV/GZ): one row per sample; sample id and grouping fields may be direct columns or 'key: value' cells."
    counts:
      type: file
      format: profile:counts_matrix
      description: "Optional expression matrix; its sample column names are used to canonicalize and align group table sample IDs."
params:
  properties:
    sample_column:
      type: string
      description: "Optional sample-id column name. Default auto-detects (sample/id/gsm/title/... or the column best matching counts columns)."
    group_field:
      type: string
      description: "Optional group column name or 'key: value' cell key. Cases/spaces/underscores are normalized. If omitted, a group-like column (group/condition/treatment/subtype/...) is auto-detected."
outputs:
  - artifact: group
    kind: table
    path: outputs/group_table.csv
    schema:
      columns: [sample, group]
  - artifact: group_summary
    kind: report
    path: outputs/group_summary.json
    schema:
      required_keys:
        - source_file
        - sample_column
        - group_field
        - n_samples
        - n_groups
        - groups
        - alignment
        - warnings
handoff:
  - skill: differential_expression
    when_outputs: [group]
    inputs:
      counts: counts
      group: group
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [jsonlite]
validation:
  min_samples: 1
---

# metadata_group_table

从任意样本元数据表生成标准的 `sample,group` 两列分组表，并在提供表达矩阵时
把样本名对齐为表达矩阵的列名。

## 何时使用

- 用户提供了样本注释/临床表/表型表，需要整理成 `sample,group` 分组表。
- 元数据中分组信息以列的形式存在（如 `group`, `condition`, `subtype`），
  或以 `key: value` 单元格形式存在（如 `cell subtype: DCIS fibroblast`）。
- 希望先确保分组表与表达矩阵样本列名一致，再交给
  `explore_data` / `differential_expression` / `sample_clustering`。

## 必须澄清的问题

- `metadata`：样本元数据表路径（CSV/TSV/GZ）。
- `group_field`：分组字段/列名；若不提供则自动寻找常见分组列名；找不到时列出可用列名请用户指定。
- `sample_column`：样本 ID 列；默认自动识别并与 `counts` 列名对齐。
- 本技能不改变表达值，也不做统计分析。

## 产出

- `group`：`outputs/group_table.csv` —— 标准 `sample,group`；
  提供 `counts` 时 `sample` 使用 counts 的规范列名并只保留能匹配的样本。
- `group_summary`：`outputs/group_summary.json` —— 来源文件、使用的样本列/分组字段、
  样本数、分组计数、对齐结果（匹配数/未匹配样本）与 warnings。

## 结果解读

- 报告样本数、分组字段与各组样本数；说明样本对齐来源与未匹配样本数量。
- 若有未匹配样本或缺失分组值，提醒用户检查样本 ID 或元数据表。
