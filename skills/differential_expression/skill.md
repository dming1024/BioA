---
name: differential_expression
version: 0.1.0
language: r
description: >-
  Bulk RNA-seq differential expression (edgeR QL / DESeq2 / limma-voom).
  Core statistics ported from the validated project_v1 template; the executor
  only supplies thin I/O glue around run_de().
triggers:
  - 差异
  - 火山图
  - volcano
  - differential
  - edger
  - deseq2
  - limma
  - deg
  - 表达差异
  - 比较
  - 对比
  - compare
  - contrast
  - fold change
entrypoint:
  file: lib/analysis.R
  call: run_de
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
  required: [contrast]
  properties:
    contrast:
      type: string
      pattern: '^.+_vs_.+$'
      description: "A_vs_B; logFC > 0 means A up relative to B. Group labels may contain spaces (case/whitespace/underscore/hyphen differences are normalized)."
    method:
      type: string
      enum: [auto, deseq2, edger, limma]
      default: auto
    expression_type:
      type: string
      enum: [counts, tpm, fpkm, logcpm, other]
      default: counts
      description: "Input scale. Use counts for integer counts; logcpm for already log2-scale expression (e.g. log2-CPM or batch_correction output; no second log transform); tpm/fpkm/other for linear non-count expression. Non-counts input defaults (method=auto) to limma-trend and exploratory inference; an explicitly requested edgeR/DESeq2 method is respected with a risk warning."
    min_count:
      type: number
      default: 10
    padj_cutoff:
      type: number
      default: 0.05
    lfc_cutoff:
      type: number
      default: 1.0
    inference_type:
      type: string
      enum: [confirmatory, exploratory]
      default: confirmatory
      description: "Forced to exploratory when expression_type is not counts."
    highlight_genes:
      type: string
      default: ""
      description: "Comma-separated gene names to highlight/label in the figure (e.g. 'TP53,EGFR'); stats are unchanged."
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
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema:
      columns: [gene, logFC, pvalue, padj]
      types: {gene: string, logFC: number, pvalue: number, padj: number}
  - artifact: de_summary
    kind: report
    path: outputs/de_summary.json
    schema:
      required_keys:
        - method
        - contrast
        - expression_type
        - inference_type
        - treatment
        - control
        - n_tested
        - n_significant
        - n_up
        - n_down
  - artifact: volcano
    kind: figure
    path: outputs/volcano.png
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [edgeR, limma, ggplot2]
  r_optional: [DESeq2, ggrepel]
validation:
  min_filtered_genes: 10
---

# differential_expression

Bulk RNA-seq differential expression. **Core statistics live in
`lib/analysis.R` → `run_de(inputs, params, output_dir)` and are never
regenerated by the LLM/executor.**

## 何时使用

- 用户要在两组样本之间比较基因表达差异（如 treated vs control；必须严格保留用户表述中 A 与 B 的先后顺序，A_vs_B 表示 logFC>0 为 A 相对 B 上调，不可默认套用 treated_vs_control）。
- 用户提供 gene × sample 表达矩阵和样本分组表。
- 若用户只是要看测序数据质量，应先选 `explore_data`。

## 必须澄清的问题

- `contrast`：形如 `A_vs_B`；`logFC > 0` 表示 A 相对 B 上调。可从数据分组表或用户措辞推断，
  推断值必须由用户确认。A/B 可直接使用分组表中的组名（允许空格，如
  `DCIS fibroblast_vs_IDC fibroblast`；组名中的空格/下划线/连字符和大小写会做等价匹配）。
- `method`：默认 `auto`（有 DESeq2 用 DESeq2，否则 edgeR quasi-likelihood）；
  用户明确指定时按用户指定。即使数据被判定为非 counts，用户明确指定 edgeR 或
  DESeq2 也要保留其选择并执行，不得擅自改为 limma。
- `expression_type`：counts / tpm / fpkm / logcpm / other；非 counts 时 `method=auto`
  默认走 limma-trend 并标记 exploratory；若用户明确指定 edgeR/DESeq2，则按其选择
  执行（对非整数表达值取整并标记 exploratory），同时在提案与结果中提示风险；
  若输入包含负值（如 log 尺度），edgeR/DESeq2 无法运行时应明确报错而不是改用 limma。
- `padj_cutoff` / `lfc_cutoff`：用户显式给出时覆盖默认值（0.05 / 1.0）。

## 产出

- `de_result`：`outputs/DE_result.csv` — `gene, logFC, pvalue, padj`
- `de_summary`：`outputs/de_summary.json` — method/contrast/counts + software versions
- `volcano`：`outputs/volcano.png`

## 结果解读

- 先报告方法、对比方向、推断类型（confirmatory / exploratory）与阈值。
- 报告检验基因数、显著数、上调/下调数；随后可建议对 `de_result` 做富集分析或可视化。
- 非 counts 输入必须提示结果仅为 exploratory，不可当作确证性结论；若用户明确指定了
  edgeR/DESeq2，还需提示该方法基于 counts 假设、结果可能不可靠的风险。

## 注意事项

- 基因列为 `NA`/空白的行会被自动丢弃；重复基因名按行求和聚合，保证行名唯一。
- 样本名不匹配属于数据错误，应回到澄清而不是强行执行。
- `contrast` 中的两个分组必须都出现在分组表中（空格/下划线写法等价）。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。
- 可用 `highlight_genes`（逗号分隔）在火山图上标注指定基因。

