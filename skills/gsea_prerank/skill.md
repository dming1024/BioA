---
name: gsea_prerank
version: 0.1.0
language: r
description: >-
  Pre-ranked gene set enrichment analysis (GSEA) of a differential-expression
  result using fgsea: ranks all tested genes by signed statistical evidence and
  tests gene sets from a GMT file, or built-in human GO gene sets (GO BP/CC/MF
  via org.Hs.eg.db/GO.db, offline) / bundled demo sets when omitted. Use when
  the user explicitly asks for GSEA / pre-ranked gene-set enrichment
  (directional, threshold-free) instead of threshold-based ORA.
triggers:
  - gsea
  - 基因集富集
  - 预排序
  - preranked
  - pre-ranked
  - ranked enrichment
entrypoint:
  file: lib/analysis.R
  call: run_gsea_prerank
inputs:
  required: []
  properties:
    de_result:
      type: file
      format: profile:de_result_table
      description: "DE result table with columns gene, logFC, pvalue, padj (e.g. differential_expression artifact de_result). Alternative to ranked_genes."
    ranked_genes:
      type: file
      format: profile:ranked_gene_list
      description: "Ranked gene list with a unique gene identifier column (gene_id/gene) and a signed rank metric column (rank_metric; positive=up, negative=down) plus optional rank (1-based ordering consistent with descending rank_metric). Alternative to de_result."
    gene_sets:
      type: file
      format: profile:gmt
      description: "Optional GMT file (tab-separated: set name, description, genes...). Omit to use bundled demo sets."
params:
  properties:
    ranking_metric:
      type: string
      enum: [signed_logp, logfc, rank_metric]
      default: signed_logp
      description: "Gene ranking score: sign(logFC)*-log10(p) or raw logFC."
    min_gene_set_size:
      type: integer
      default: 2
      description: "Minimum gene-set size overlapping the ranked genes."
    max_gene_set_size:
      type: integer
      default: 500
      description: "Maximum gene-set size overlapping the ranked genes."
    padj_cutoff:
      type: number
      default: 0.05
      description: "Adjusted p-value threshold for calling a pathway significant."
    gene_set_collection:
      type: string
      enum: [auto, demo, go_bp, go_cc, go_mf]
      default: auto
      description: "When no GMT is supplied: auto falls back to bundled GO BP gene sets for human gene symbols (or demo sets for g01-style demo ids); demo/go_bp/go_cc/go_mf force a collection."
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
  - artifact: gsea_result
    kind: table
    path: outputs/gsea_result.csv
    schema:
      columns: [pathway, size, ES, NES, pvalue, padj, leading_edge]
      types: {pathway: string, size: number, ES: number, NES: number, pvalue: number, padj: number}
  - artifact: gsea_summary
    kind: report
    path: outputs/gsea_summary.json
    schema:
      required_keys:
        - ranking_metric
        - input_kind
        - rank_direction
        - n_genes
        - n_pathways_tested
        - n_significant_pathways
        - top_pathway
        - gene_set_source
  - artifact: gsea_plot
    kind: figure
    path: outputs/gsea_plot.png
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, jsonlite, fgsea, org.Hs.eg.db, GO.db, AnnotationDbi]

preconditions:
  min_rows: 2
  require_any_input: [de_result, ranked_genes]
scientific_constraints:
  - "Ranked input must carry a unique gene identifier and an explicit signed ranking metric; positive ranks indicate up-regulation and negative ranks down-regulation."
  - "Gene sets with zero overlap with the ranked genes are reported and must never be treated as enriched."
  - "Up/down directional enrichment must run in both directions with signed rank semantics preserved."
---

# gsea_prerank

基于差异表达结果的预排序基因集富集分析（Pre-ranked GSEA，R 包 `fgsea`）。
与 `enrichment_analysis`（阈值筛选后的超几何 ORA）互补：本技能不先做显著性阈值筛选，
而是用全部基因的排序统计量评估基因集在排序两端的富集方向。

## 何时使用

- 用户明确要求 GSEA、基因集富集（预排序/方向性）、preranked GSEA。
- 用户已有差异分析结果（`de_result` artifact 或自有 DE 表），或提供带符号排序指标（`rank_metric`，正=上调、负=下调）的 ranked-list（`ranked_genes`：`gene_id`/`gene` + `rank_metric` + 可选 `rank`；rank 升序必须与 rank_metric 降序一致、基因 ID 唯一）。
- 若用户只是要“对显著基因做富集分析”，应选 `enrichment_analysis`。

## 必须澄清的问题

- `de_result` 或 `ranked_genes`：二选一。优先引用项目最新 `de_result` artifact；若为自有文件/ranked-list，确认路径合法且基因 ID 唯一、排序方向明确（rank_metric 正=上调，负=下调）。
- `gene_sets`：用户提供 GMT 时使用；未提供则使用内置演示基因集，结果解读需明确说明。
- `ranking_metric`：默认 `signed_logp`（`sign(logFC) * -log10(pvalue)`）；用户明确只用 logFC 时选 `logfc`。
- `min_gene_set_size` / `max_gene_set_size`：默认 2 / 500。
- `padj_cutoff`：默认 0.05。

## 产出

- `gsea_result`：`outputs/gsea_result.csv` — `pathway, size, ES, NES, pvalue, padj, leading_edge`
- `gsea_summary`：`outputs/gsea_summary.json`（含 `input_kind`、`rank_direction`、`n_positive_ranks`/`n_negative_ranks`、`zero_overlap_gene_sets`、`warnings`）
- `gsea_plot`：`outputs/gsea_plot.png` — top 通路 NES 条形图

## 结果解读

- 报告排序指标、纳入基因数、检验通路数、显著通路数与最显著通路。
- NES > 0 表示在排序靠前（上调侧）富集，NES < 0 表示在排序靠后（下调侧）富集；ranked-list 输入的方向语义固定为 rank_metric 正=up、负=down。
- 与输入基因零重叠的基因集会在 summary 中列为 `zero_overlap_gene_sets` 并告警，绝不可解读为富集；若用户提供的 GMT 与输入基因完全无重叠，执行前阻断（zero-overlap gene-set mismatch）。
- 使用内置演示基因集时必须提醒用户正式分析请提供真实 GMT 基因集。
- 若用户提供了 pvalue 缺失的 DE 表，`signed_logp` 会回退使用 `padj` 作为排序依据。

## 注意事项

- 重复基因名按绝对排序分数保留最强的一条；无有效排序值的基因不参与检验。
- 基因集与排序基因无交集时，该集合不参与检验。

## 注意事项

- 未提供 `gene_sets` 时，`gene_set_collection=auto` 会对真实人源基因符号自动使用本地
  `org.Hs.eg.db + GO.db` 构建的 GO BP 基因集（`gene_set_source=bundled_go_bp_gene_sets`）；
  g01–g50 风格的演示 ID 仍使用内置演示基因集（`bundled_demo_gene_sets`）。
- 只有 `bundled_demo_gene_sets` 才需要提醒用户是演示数据；GO 来源不要称为演示基因集。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

