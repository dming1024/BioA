---
name: differential_expression
version: 0.1.0
language: r
description: >-
  Bulk RNA-seq differential expression (edgeR QL / DESeq2 / limma-voom).
  Core statistics ported from the validated project_v1 template; the executor
  only supplies thin I/O glue around run_de(). Outputs include standardized
  genesymbol and entrezid columns mapped from any input gene identifier
  (Ensembl, Entrez, RefSeq, UniProt, symbol/alias) via offline org.Hs.eg.db.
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
      description: "Table with columns sample, group (one row per sample) plus any design metadata columns (batch, subject/patient_id, technical_replicate, biological_sample_id, etc.)."
    gene_annotation:
      type: file
      format: profile:generic_table
      description: "Optional reliable gene annotation table (gene_id, feature_id, start, end). Required only when an explicit duplicate_gene_policy (sum/mean) is used to aggregate duplicate gene IDs after confirming same-gene non-overlapping features."
params:
  required: [contrast]
  properties:
    contrast:
      type: string
      pattern: '^.+_vs_.+$'
      description: "A_vs_B; logFC > 0 means A up relative to B. Group labels may contain spaces (case/whitespace/underscore/hyphen differences are normalized). First/primary contrast; when contrasts is provided, contrast must be included (or is prepended)."
    contrasts:
      type: array
      default: []
      description: "Optional list of additional/explicit A_vs_B contrasts (e.g. ['Drug_vs_Control', 'LowDose_vs_Control']). When provided, one model is fitted and each contrast is extracted separately; each contrast gets its own result ID and contrast metadata (numerator, denominator, reference_level, model_reference_level, log2fc_direction, fdr_scope='within_contrast_bh')."
    batch_column:
      type: string
      default: ""
      description: "Optional batch covariate column in group metadata (auto-detected batch/plate/run/lane/center if empty; v1 formula ~ [subject +] batch + condition; condition always last)."
    subject_column:
      type: string
      default: ""
      description: "Optional subject/patient pairing column for complete two-condition paired design (auto-detected subject/patient/donor/pair if empty; v1 formula ~ subject + [batch +] condition, fixed subject effect). Incomplete pairing/more than 2 conditions per subject is blocked."
    duplicate_gene_policy:
      type: string
      enum: [error, sum, mean]
      default: error
      description: "Duplicate gene_id policy. Default error (strict BLOCKER; no automatic aggregation). sum/mean allowed only with a reliable gene_annotation confirming same gene and non-overlapping features; same gene_symbol with different gene_id stays separate."
    method:
      type: string
      enum: [auto, deseq2, edger, limma]
      default: auto
    expression_type:
      type: string
      enum: [counts, tpm, fpkm, logcpm, other]
      default: counts
      description: "Input scale. Use counts for raw integer counts; logcpm only for explicitly supplied log2-scale expression (not batch_correction artifacts, which are rejected as DE input); tpm/fpkm/other for linear non-count expression. Non-counts input defaults (method=auto) to limma-trend and exploratory inference; an explicitly requested edgeR/DESeq2 method is respected only with explicit exploratory override."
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
      columns: [gene, genesymbol, entrezid, logFC, pvalue, padj]
      types: {gene: string, genesymbol: string, entrezid: string, logFC: number, pvalue: number, padj: number}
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
  - artifact: de_contrast_bundle
    kind: other
    path: outputs/contrasts/
    multiple: true
    required: false
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [edgeR, limma, ggplot2, org.Hs.eg.db, AnnotationDbi]
  r_optional: [DESeq2, ggrepel, jsonlite]
validation:
  min_filtered_genes: 10

preconditions:
  require_valid_contrast: true
scientific_constraints:
  - "DE inputs must be raw counts (expression_type=counts); TPM/FPKM/logCPM or other non-count scales produce exploratory results only."
  - "DESeq2/edgeR require raw counts; running them on non-count expression requires an explicit user-confirmed exploratory override."
  - "Fully confounded batch/condition designs are not identifiable and must be blocked before execution."
  - "Batch is modelled as a DE covariate and paired designs use subject blocking; batch_correction log2-CPM outputs must never be used as DE counts input."
  - "Contrasts must be explicit A_vs_B with logFC > 0 meaning A up relative to B; multi-contrast requests use one fit with within-contrast BH FDR."
---

# differential_expression

Bulk RNA-seq differential expression. **Core statistics live in
`lib/analysis.R` → `run_de(inputs, params, output_dir)` and are never
regenerated by the LLM/executor.**

## 设计范围 (v1)

- 独立分组比较、完整两条件配对固定 subject 效应（`~ subject + condition`）、批次协变量（`~ batch + condition` 或 `~ subject + batch + condition`，condition 始终最后一项，所有结果使用显式 contrast）。
- 执行前检查 design matrix rank、contrast estimability、biological replicates（technical replicates 不计入 biological n）、residual df 与低功效阈值；完全混杂/秩亏/不完整配对/technical replicates/时间序列/interaction/纵向设计必须阻断或澄清，不能降级为简单 DE。
- 低功效阈值（v1，明确记录于结果 limitation）：比较组独立生物学重复 n=1 阻断确证性差异推断（仅允许明确标注的描述性分析/可视化）；n=2 给出 WARNING；n≥3 仅表示未触发低重复阈值，**不能**宣称统计功效充分（仍受效应量、离散度与设计影响）。残差自由度 residual_df ≤ 0 阻断；1–2 给出 WARNING。DESeq2 dispersion-fit fallback 会单独记录 `dispersion_fit`（fit type 与 reason）并单独告警，不与低功率诊断混同。
- 多 contrast：一次模型拟合并分别提取，每个 contrast 独立结果 ID，记录 numerator/denominator/reference_level/model_reference_level/log2fc_direction；FDR 为 **within-contrast BH**（`fdr_scope=within_contrast_bh`），不做跨 contrast 合并。
- 重复 gene_id 默认阻断；仅在有可靠 gene_annotation（gene_id, feature_id, start, end）且确认同一基因、feature 互不重叠时，可按显式 `duplicate_gene_policy=sum|mean` 聚合并记录 provenance；相同 gene_symbol 不同 gene_id 保留独立记录。
- `removeBatchEffect` 生成的 log-expression/log2-CPM 矩阵仅用于明确标记的探索性分析/可视化，禁止作为 DE raw counts 输入（由 Artifact Metadata + Provenance 做权威语义判定）。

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

- 基因列为 `NA`/空白的行会被自动丢弃；重复 gene_id 默认严格阻断，仅可按上述显式标注聚合策略处理；不同 gene_id 的同 symbol 行保留独立记录。
- 样本名不匹配、不完整配对、technical replicates、interaction/time-series/纵向设计属于必须阻断或澄清的情况，不能静默降级。
- `contrast` 中的两个分组必须都出现在分组表中（空格/下划线写法等价）。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。
- 可用 `highlight_genes`（逗号分隔）在火山图上标注指定基因。

