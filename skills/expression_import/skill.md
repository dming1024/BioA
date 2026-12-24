---
name: expression_import
version: 0.1.0
language: r
description: >-
  Deterministic import and normalization of heterogeneous expression inputs into
  a gene × sample matrix plus an optional sample/group table. Handles wide
  matrices (including transposed matrices, extra gene-annotation columns and
  TCGA/GDC/Xena-style headers) as well as directories of per-sample expression
  files (one gene/value table per sample, CSV/TSV/TXT/GZ, optional headerless
  or GDC STAR/HTSeq-style formats). Can derive groups from a metadata/clinical
  table, TCGA sample barcodes (01-09 Tumor / 10-14 Normal), directory layout or
  filename prefixes, and hands off counts + group to differential_expression.
triggers:
  - tcga
  - import
  - expression_import
  - merge expression
  - 合并表达
  - 合并文件
  - 合并样本
  - 样本文件
  - per-sample
  - 表达文件
  - 导入表达
  - 导入数据
  - 构建表达矩阵
  - 整理表达矩阵
  - 重建表达矩阵
  - 多个样本文件
entrypoint:
  file: lib/analysis.R
  call: run_expression_import
inputs:
  required: [source]
  properties:
    source:
      type: path
      format: profile:expression_source
      description: "A wide gene × sample expression matrix file OR a directory containing one expression file per sample (CSV/TSV/TXT/GZ)."
    metadata:
      type: file
      format: profile:generic_table
      description: "Optional sample metadata / clinical / sample-sheet table used to derive the sample,group table."
params:
  properties:
    source_type:
      type: string
      enum: [auto, matrix, directory]
      default: auto
      description: "Auto detects whether source is a single matrix file or a directory of per-sample files."
    gene_column:
      type: string
      description: "Gene-ID column name (or 1-based column index) for matrix/per-sample files; default is the first column."
    value_column:
      type: string
      description: "Expression value column name (or 1-based index) for per-sample files; default auto-selects unstranded/expected_count/count/value or the last numeric column."
    sample_column:
      type: string
      description: "Sample-ID column in metadata; default auto-detects sample/sample_id/barcode/patient/id columns."
    group_field:
      type: string
      description: "Group column or 'key: value' field in metadata; default auto-detects group/condition/sample_type/type/status/etc."
    group_from:
      type: string
      enum: [auto, metadata, barcode, filename, directory, none]
      default: auto
      description: "How to derive groups: metadata table, TCGA barcode sample type, directory layout, filename prefix, or none."
    group_regex:
      type: string
      description: "Optional regex with a capture group applied to relative file paths to extract group labels."
    sample_id_pattern:
      type: string
      description: "Optional regex with a capture group applied to per-sample filenames to derive sample IDs."
    header:
      type: string
      enum: [auto, yes, no]
      default: auto
      description: "Whether per-sample files have a header row (auto detects headerless gene/value files such as *.htseq.counts)."
    fill_missing:
      type: string
      enum: [zero, mean, median, intersection, error]
      default: zero
      description: "How to handle genes missing from some per-sample files: fill with 0, row mean, row median, keep only genes in all files, or error."
    duplicate_gene_policy:
      type: string
      enum: [error, sum, mean, max, first]
      default: error
      description: "Duplicate gene ID policy. Default error (strict BLOCKER, no automatic aggregation). Explicit sum/mean/max/first requires user configuration and is recorded in summary provenance."
outputs:
  - artifact: counts
    kind: table
    path: outputs/expression_matrix.csv
    schema:
      columns: [gene]
  - artifact: group
    kind: table
    path: outputs/group_table.csv
    required: false
    schema:
      columns: [sample, group]
  - artifact: sample_metadata
    kind: table
    path: outputs/sample_metadata.csv
    schema:
      columns: [sample]
  - artifact: import_summary
    kind: report
    path: outputs/import_summary.json
    schema:
      required_keys:
        - source_type
        - n_features
        - n_samples
        - expression
        - group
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

# expression_import

把异构表达数据确定性导入为标准的 gene × sample 表达矩阵，并尽量生成与矩阵
样本列名一致的 `sample,group` 分组表。

## 何时使用

- **TCGA / GDC / GTEx / Xena 等宽矩阵**：矩阵含基因注释列（`gene_name`,
  `gene_type`, `description`, `Entrez_Gene_Id` 等）、转置方向、或列名为 TCGA
  barcode（`TCGA-XX-XXXX-01A` / `-11A`）。
- **每个样本一个表达文件**：一个目录下每个样本一个 CSV/TSV/TXT/GZ 文件，可能是
  常见的 `gene,count` 两列格式、无表头 HTSeq counts，或 GDC STAR counts 多列格式
  （自动选择 `unstranded`/`expected_count` 等数值列并跳过 `N_*` 汇总行）。
- 需要从临床/样本注释表、TCGA barcode 样本类型、文件名前缀或子目录名生成分组表。
- 导入后通过 handoff 可直接续接 `differential_expression`。

## 必须澄清的问题

- `source`：宽矩阵文件或逐样本文件目录的路径。
- 若矩阵含多个数值列且无法判断表达列、或逐样本文件有多个数值列且无法自动选择，
  请让用户指定 `value_column`（或 `gene_column`）。
- 若无法从文件推断出两个及以上分组，请让用户提供 `metadata` 表并指定
  `group_field`（或说明分组来源 `group_from`）。
- 本技能只做格式归一化、ID 清洗与分组表生成，不做统计分析或标准化。
  非计数表达值会记录提示，下游差异分析应使用 `expression_type=other`/`limma`。

## 产出

- `counts`：`outputs/expression_matrix.csv` — 第一列 `gene`，其余为样本列。
- `group`（可选）：`outputs/group_table.csv` — `sample,group`，`sample` 与 counts 列名一致。
- `sample_metadata`：`outputs/sample_metadata.csv` — 样本来源文件及 TCGA barcode 解析字段
  （patient / sample_type_code / sample_type / sample_type_group），有分组时附带 group。
- `import_summary`：`outputs/import_summary.json` — 输入类型、文件数、维度、表达值类型提示
  （`all_integer` / `all_nonnegative`）、基因清洗与缺失填充统计、分组统计与 warnings。

## 结果解读

- 报告 source_type、文件数与维度，说明是否发生了转置、丢弃了哪些注释列、合并/丢弃了
  多少基因、逐样本合并时缺失值如何填充。
- 若生成了 group，报告分组字段/来源与各组样本数（如 TCGA barcode 得到 Tumor/Normal）。
- 若非计数表达值，明确提示下游差异分析使用 `expression_type=other`（exploratory）。
- 列出 warnings（如跳过非表达文件、单分组、未匹配元数据的样本等）。
