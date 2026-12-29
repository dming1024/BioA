---
name: enrichment_analysis
version: 0.1.0
language: r
description: >-
  Over-representation analysis (hypergeometric test + BH correction) of a gene
  list (either significant genes from a differential-expression result or a
  user-supplied gene list alone) against gene sets supplied as a GMT file, or
  built-in human GO gene sets (GO BP/CC/MF via org.Hs.eg.db/GO.db, offline)
  when no GMT is provided and the input is not the demo gene-id format. Use
  when the user asks for enrichment, functional annotation, pathway, gene-set,
  GO or ORA analysis, including when they only provide gene names without a DE
  table.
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
  required: []
  properties:
    de_result:
      type: file
      format: profile:de_result_table
      description: "DE result table with columns gene, genesymbol, entrezid, logFC, pvalue, padj (e.g. differential_expression artifact de_result). Alternative to gene_list. Enrichment always uses the standard genesymbol column when present; legacy tables without genesymbol fall back to gene."
    gene_list:
      type: file
      format: profile:gene_list
      description: "Gene list only (no DE table needed): a single gene-identifier column (gene/gene_id/symbol) of gene symbols or Ensembl IDs. All listed genes are tested as the query set. Alternative to de_result; combine with gene_sets or gene_set_collection (GO) to define the background."
      inline:
        kind: identifier_list
        column: gene
        keywords: [基因名称, 基因名, 基因列表, 基因名单, gene list, gene names, gene symbols]
        request_patterns:
          - '(?:只有|仅有|只提供|只给|只发|只有这|仅有这|只有一些|只拿到|只有一批).{0,18}(?:基因(?:名称|名|列表|名单|符号|symbols?)?|gene\s*(?:names?|symbols?|ids?|list))'
          - '(?:没有|无|没做|未做|缺少|缺).{0,14}(?:de\s*表|de\s*结果|差异(?:分析)?(?:结果|表)|logfc|padj|deseq2?|edger|差异表达)'
          - '(?:gene\s*(?:list|names?|symbols?)\s*only|only\s+(?:a\s+)?gene\s*(?:list|names?|symbols?))'
        labels: [基因列表, 基因名单, 基因名称, 基因名, 基因, gene list, gene names, gene symbols, symbols, genes]
        direct_answer: "可以。ORA 富集分析只需要基因名称列表，无需 DE 表、logFC 或 padj。"
        hint: "请直接粘贴基因名称（逗号、空格或换行分隔），或提供单列基因列表文件路径（gene_list）；也可以提供差异结果表（de_result）。"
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
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, jsonlite, org.Hs.eg.db, GO.db, AnnotationDbi]

preconditions:
  min_rows: 2
  require_any_input: [de_result, gene_list]
scientific_constraints:
  - "Gene sets with zero overlap with the tested gene list must be reported as zero-overlap mismatches, not enriched results."
  - "Gene names in enrichment must come from the standard genesymbol column whenever the DE result provides it (never the raw gene/rowname column); only legacy DE tables without genesymbol may fall back to gene."
  - "When only gene_list is provided, every listed gene is the query set (no DE threshold filtering) and the background is the union of the tested gene sets (GMT) or the union of GO-annotated human genes for that ontology (org.Hs.eg.db/GO.db); this background choice must be recorded in the summary."
---

# enrichment_analysis

对差异表达结果中的显著基因或用户提供的基因列表做超几何检验 + BH 校正的过表达富集分析（ORA）。

## 何时使用

- 用户已有差异分析结果，要求做富集、通路、GO-like 或基因集分析。
- 用户只提供基因名称/基因列表（没有 DE 表、logFC 或 padj）时也可以直接做 ORA：使用 `gene_list` 输入（可直接粘贴基因名称或提供单列基因文件），不要把之前差异分析的 de_result 当作本次输入。
- 项目里已有 `differential_expression` 生成的 `de_result` 产物，且用户没有声明“只有基因列表/没有 DE 表”时，才自动引用该产物作为输入。
- 如果用户尚未做差异分析且也没有提供基因列表，才引导用户提供基因列表或完成 `differential_expression`。

## 必须澄清的问题
- `gene_sets` / 通路库：用户明确要求 KEGG / Reactome / Hallmark / MSigDB 等内置没有的数据库时，必须说明内置仅支持离线 GO（BP/CC/MF）或用户提供的 GMT，并请用户提供 GMT 或确认改用 GO；不要不说明就用 GO 结果替代 KEGG。

- `de_result` 或 `gene_list`：二选一（至少提供一个）。`de_result` 可以是上游 `de_result` artifact；若用户提供自有文件路径，需确认路径合法。用户只给基因名称时用 `gene_list`（单列 gene/gene_id/symbol，名单内所有基因都作为待检验基因，不做 padj/logFC 阈值筛选）。
- `gene_sets`：用户提供 GMT 文件时使用；未提供时按 `gene_set_collection=auto`
  自动选择：若基因 ID 与内置演示集（g01…g50）匹配则用演示集，否则使用本地
  `org.Hs.eg.db + GO.db` 构建的人 GO BP 基因集（`gene_set_source=bundled_go_bp_gene_sets`）。
  用户明确说 GO（如“GO 富集”“GO CC”“分子功能”）时优先使用对应 GO 本体。
- `direction`：默认 `all`（上下调一起）；用户明确说“上调”用 `up`，“下调”用 `down`。
- `padj_cutoff` / `lfc_cutoff`：默认 0.05 / 1.0，用户显式指定时覆盖。

## gene_list 模式（仅基因列表）

- 输入 `gene_list` 是一列基因符号/Ensembl ID 的表格；名单内所有基因均作为 query set（`direction` 统一按 `all` 处理并记录说明）。
- 背景基因：提供 GMT 时取该 GMT 中所有基因的并集；使用内置 GO（`gene_set_collection=go_bp/go_cc/go_mf` 或 `auto` 回退 GO）时取对应 GO 本体注释基因的并集（`org.Hs.eg.db`/`GO.db`）。
- summary 中记录 `input_kind="gene_list"` 与 `background_source`，以便解读时说明背景来源。
- 若同时提供 `de_result` 与 `gene_list`，优先使用 `de_result`（DE 表包含完整背景与阈值信息）。

## 产出

- `enrichment_result`：`outputs/enrichment_result.csv`
- `enrichment_summary`：`outputs/enrichment_summary.json`
- `enrichment_plot`：`outputs/enrichment.png`

## 零重叠与双向富集

- `direction=up` / `direction=down` 分别只检验上调/下调显著基因；`direction=all` 合并。
- summary 记录 `n_selected_up`/`n_selected_down`、`zero_background_overlap_sets`（与背景基因无交集）与 `zero_selected_overlap_sets`（与显著基因无交集）；零重叠基因集必须报告且不得视为富集。
- 用户提供的 GMT 若与 DE 结果或 gene_list 输入基因完全零重叠，执行前阻断（zero-overlap gene-set mismatch）。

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

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

