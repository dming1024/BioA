---
name: enrichment_analysis
version: 0.1.0
language: r
description: >-
  Over-representation analysis (hypergeometric test + BH correction) of
  significant genes from a differential-expression result against gene sets
  supplied as a GMT file, or built-in human GO gene sets (GO BP/CC/MF via
  org.Hs.eg.db/GO.db, offline) when no GMT is provided and the input is not the
  demo gene-id format. Use when the user asks for enrichment, functional
  annotation, pathway, gene-set or GO analysis of previous DE results.
triggers:
  - 富集
  - enrichment
  - enrich
  - pathway
  - 通路
  - 基因集
  - gmt
  - go分析
  - go富集
  - go enrichment
  - 功能分析
  - 功能富集
  - ora
entrypoint:
  file: lib/analysis.R
  call: run_enrichment
inputs:
  required: [de_result]
  properties:
    de_result:
      type: file
      format: profile:de_result_table
      description: "DE result table with columns gene, logFC, pvalue, padj (e.g. differential_expression artifact de_result)."
    gene_sets:
      type: file
      format: profile:gmt
      description: "Optional GMT file (tab-separated: set name, description, genes...). Omit to use bundled demo sets."
params:
  properties:
    padj_cutoff:
      type: number
      default: 0.05
      description: "Adjusted p-value threshold for selecting significant DE genes."
    lfc_cutoff:
      type: number
      default: 1.0
      description: "Absolute log2 fold-change threshold for selecting DE genes."
    direction:
      type: string
      enum: [up, down, all]
      default: all
      description: "Which significant genes to test: upregulated, downregulated, or all (default all)."
    min_gene_set_size:
      type: integer
      default: 2
      description: "Minimum gene-set overlap with the background (tested genes)."
    max_gene_set_size:
      type: integer
      default: 500
      description: "Maximum gene-set size within the background."
    gene_set_collection:
      type: string
      enum: [auto, demo, go_bp, go_cc, go_mf]
      default: auto
      description: "When no GMT is supplied: auto falls back to bundled GO BP gene sets for human gene symbols (or demo sets for g01-style demo ids); demo/go_bp/go_cc/go_mf force a collection."
outputs:
  - artifact: enrichment_result
    kind: table
    path: outputs/enrichment_result.csv
    schema:
      columns: [pathway, n_genes, n_background, n_overlap, expected, fold_enrichment, pvalue, padj]
      types:
        pathway: string
        n_genes: number
        n_background: number
        n_overlap: number
        expected: number
        fold_enrichment: number
        pvalue: number
        padj: number
  - artifact: enrichment_summary
    kind: report
    path: outputs/enrichment_summary.json
    schema:
      required_keys:
        - direction
        - n_selected_genes
        - n_background_genes
        - n_pathways_tested
        - n_significant_pathways
        - top_pathway
        - gene_set_source
  - artifact: enrichment_plot
    kind: figure
    path: outputs/enrichment.png
dependencies:
  r_packages: [ggplot2, jsonlite]
---

# enrichment_analysis

对差异表达结果中的显著基因做超几何检验 + BH 校正的过表达富集分析（ORA）。

## 何时使用

- 用户已有差异分析结果，要求做富集、通路、GO-like 或基因集分析。
- 项目里已有 `differential_expression` 生成的 `de_result` 产物时，优先自动引用该产物作为输入。
- 如果用户尚未做差异分析，应先引导完成 `differential_expression`，除非用户提供了现成的 DE 表。

## 必须澄清的问题
- `gene_sets` / 通路库：用户明确要求 KEGG / Reactome / Hallmark / MSigDB 等内置没有的数据库时，必须说明内置仅支持离线 GO（BP/CC/MF）或用户提供的 GMT，并请用户提供 GMT 或确认改用 GO；不要不说明就用 GO 结果替代 KEGG。

- `de_result`：可以是上游 `de_result` artifact；若用户提供自有文件路径，需确认路径合法。
- `gene_sets`：用户提供 GMT 文件时使用；未提供时按 `gene_set_collection=auto`
  自动选择：若基因 ID 与内置演示集（g01…g50）匹配则用演示集，否则使用本地
  `org.Hs.eg.db + GO.db` 构建的人 GO BP 基因集（`gene_set_source=bundled_go_bp_gene_sets`）。
  用户明确说 GO（如“GO 富集”“GO CC”“分子功能”）时优先使用对应 GO 本体。
- `direction`：默认 `all`（上下调一起）；用户明确说“上调”用 `up`，“下调”用 `down`。
- `padj_cutoff` / `lfc_cutoff`：默认 0.05 / 1.0，用户显式指定时覆盖。

## 产出

- `enrichment_result`：`outputs/enrichment_result.csv`
- `enrichment_summary`：`outputs/enrichment_summary.json`
- `enrichment_plot`：`outputs/enrichment.png`

## 结果解读

- 报告选入基因数、背景基因数、检验通路数、显著通路数以及最显著通路。
- 若 `gene_set_source=bundled_demo_gene_sets`，必须提醒用户这是演示基因集，正式分析请提供真实 GMT 基因集。
- 若 `gene_set_source` 为 `bundled_go_bp_gene_sets` / `bundled_go_cc_gene_sets` / `bundled_go_mf_gene_sets`，
  说明使用的是本地离线 GO 基因注释（org.Hs.eg.db/GO.db，人源），不要称为“演示基因集”；
  可提示如需最新 MSigDB/Hallmark/KEGG 等请提供 GMT 文件。
- 显著性基于 BH 校正后的 `padj`；不要把未校正 p 值当作结论依据。

## 注意事项

- GMT 文件格式为每行 `基因集名<TAB>描述<TAB>基因1<TAB>基因2...`。
- 基因集大小过滤默认 2~500；过小或过大的集合不参与检验。
