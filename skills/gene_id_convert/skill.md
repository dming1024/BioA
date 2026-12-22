---
name: gene_id_convert
version: 0.1.0
language: r
description: >-
  Convert gene identifiers in a CSV/TSV table between Ensembl gene IDs, gene
  symbols, Entrez IDs, RefSeq and UniProt IDs using the offline human
  annotation database org.Hs.eg.db. Appends a converted_id column and
  preserves all original columns; returns mapping summary and unmapped
  examples. Use when the user asks to convert gene IDs, map Ensembl IDs to
  gene symbols, annotate gene tables, or translate between symbol/ENSG/Entrez
  identifiers.
triggers:
  - 基因id转换
  - 基因 id 转换
  - id转换
  - id 转换
  - 基因注释
  - 注释基因
  - ensembl转symbol
  - ensembl 转 symbol
  - ensembl转
  - 转为symbol
  - 转换成symbol
  - 转换成基因名
  - 基因名转换
  - 符号转换
  - gene id conversion
  - gene id convert
  - convert gene id
  - gene symbol conversion
  - ensembl to symbol
  - id mapping
entrypoint:
  file: lib/analysis.R
  call: run_gene_id_convert
inputs:
  required: [gene_table]
  properties:
    gene_table:
      type: file
      format: profile:generic_table
      description: "CSV/TSV table with a gene-ID column (e.g. DE_result.csv, counts matrix, gene list). All original columns are preserved."
params:
  properties:
    gene_column:
      type: string
      description: "Gene-ID column name. Auto-detects gene/gene_id/symbol/ensembl/id/... or uses the first column."
    from_type:
      type: string
      enum: [auto, ensembl, symbol, entrez, refseq, uniprot]
      default: auto
      description: "Source identifier type; auto detects ENSG-prefixed ids as ensembl, all-numeric as entrez, otherwise symbol."
    to_type:
      type: string
      enum: [symbol, entrez, ensembl, refseq, uniprot]
      default: symbol
      description: "Target identifier type."
    strip_version:
      type: boolean
      default: true
      description: "Strip Ensembl version suffixes (e.g. ENSG00000141510.12 -> ENSG00000141510) before mapping."
    keep_unmapped:
      type: boolean
      default: true
      description: "Keep rows whose IDs could not be mapped (converted_id is empty) or drop them."
outputs:
  - artifact: converted_table
    kind: table
    path: outputs/converted_table.csv
    schema:
      columns: [converted_id, mapping_status]
      types: {converted_id: string, mapping_status: string}
  - artifact: conversion_summary
    kind: report
    path: outputs/conversion_summary.json
    schema:
      required_keys:
        - gene_column
        - from_type
        - to_type
        - n_rows
        - n_unique_ids
        - n_mapped
        - n_unmapped
        - mapped_fraction
        - unmapped_examples
        - warnings
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [org.Hs.eg.db, AnnotationDbi, jsonlite]
validation:
  min_rows: 1
---

# gene_id_convert

使用本地离线注释库 `org.Hs.eg.db` 对表格中的基因 ID 进行类型转换（人类基因）。

## 何时使用

- 用户提供的表达矩阵、差异结果或基因列表中基因 ID 类型不符合下游需求（如 ENSG 需要转 gene symbol）。
- 用户要求做基因 ID 转换、注释基因表、Ensembl/Symbol/Entrez 互转。
- 注意本技能当前仅支持人类（org.Hs.eg.db）；若用户明确是小鼠等其他物种，应说明暂不支持而不是猜测。

## 必须澄清的问题

- `gene_table`：待转换的表格文件路径；优先继承项目相关产物（如 de_result、counts）。
- `gene_column`：基因 ID 所在列；默认自动识别常见列名或使用第一列。
- `from_type` / `to_type`：源/目标 ID 类型；`from_type=auto` 时按 ENSG 前缀、纯数字等规则判断。
- `strip_version`：是否去掉 Ensembl 版本号（默认是）。
- `keep_unmapped`：未匹配行是否保留（默认保留，`converted_id` 为空）。

## 产出

- `converted_table`：`outputs/converted_table.csv`（保留原全部列，追加 `converted_id` 与 `mapping_status`）
- `conversion_summary`：`outputs/conversion_summary.json`

## 结果解读

- 报告源/目标 ID 类型、总行数、唯一 ID 数、成功映射数、未映射数与映射比例。
- 列出未映射 ID 示例；若映射比例偏低，提醒检查物种、ID 类型或无版本号 ID。
- 可建议将转换后的表用于可视化、富集分析等下游步骤。

## 注意事项

- 使用 `multiVals="first"` 处理一对多映射（如多个 ENTREZID 对应同一 SYMBOL 时取第一个）。
- 不改变表达值或统计结果。
