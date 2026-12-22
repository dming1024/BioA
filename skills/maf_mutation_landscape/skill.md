---
name: maf_mutation_landscape
version: 0.1.0
language: r
description: >-
  Somatic mutation landscape summary from a MAF-like mutation table: sample
  and gene mutation summaries, top mutated genes barplot, oncoplot-style
  mutation matrix heatmap colored by variant classification, and transition/
  transversion (Ti/Tv) summary.
triggers:
  - maf
  - 突变图谱
  - 突变全景
  - 突变热图
  - oncoplot
  - mutation landscape
  - mutation summary
  - 突变统计
  - titv
  - 转换颠换
  - 体细胞突变
  - 突变频率
  - 基因突变
entrypoint:
  file: lib/analysis.R
  call: run_maf_mutation_landscape
inputs:
  required: [maf]
  properties:
    maf:
      type: file
      format: generic_table
      description: >-
        MAF-like mutation table (TSV/CSV) with columns such as Hugo_Symbol,
        Tumor_Sample_Barcode, Variant_Classification, Reference_Allele,
        Tumor_Seq_Allele2, Chromosome, Start_Position, End_Position (common
        aliases are auto-detected).
params:
  required: []
  properties:
    top_n_genes:
      type: integer
      default: 20
      description: "Number of top mutated genes shown in the oncoplot and gene barplot."
    max_samples_plot:
      type: integer
      default: 100
      description: "Maximum number of samples (ordered by mutation count) shown in the oncoplot."
    min_samples:
      type: integer
      default: 1
      description: "Minimum number of mutated samples for a gene to be summarized/plotted."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for variant-class and bar colors (default npg)."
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
  - artifact: sample_summary
    kind: table
    path: outputs/sample_summary.csv
    schema:
      columns: [sample, n_mutations, n_genes]
      types:
        sample: string
        n_mutations: number
        n_genes: number
  - artifact: gene_summary
    kind: table
    path: outputs/gene_summary.csv
    schema:
      columns: [gene, n_mutated_samples, n_mutations, frequency]
      types:
        gene: string
        n_mutated_samples: number
        n_mutations: number
        frequency: number
  - artifact: titv_summary
    kind: table
    path: outputs/titv_summary.csv
    schema:
      columns: [class, n]
      types:
        class: string
        n: number
  - artifact: mutation_summary
    kind: report
    path: outputs/mutation_summary.json
    schema:
      required_keys:
        - n_mutations
        - n_samples
        - n_genes
        - top_gene
        - titv_ratio
        - warnings
  - artifact: oncoplot
    kind: figure
    path: outputs/oncoplot.png
  - artifact: top_genes_plot
    kind: figure
    path: outputs/top_genes.png
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, jsonlite]

---

# maf_mutation_landscape

对 MAF 格式体细胞突变表做突变图谱汇总与可视化。

## 何时使用

- 用户有 MAF（或 ANNOVAR 转 MAF 后的表），希望统计样本/基因突变负荷、绘制 top 突变基因柱状图或 oncoplot 突变热图、计算 Ti/Tv。
- 适用于 TCGA/CCLE/自有 WES 队列的体细胞突变汇总。
- 不适用于：原始 VCF calling（需先注释生成 MAF），或需要生存关联分析（可结合 `survival_analysis`）。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `maf`：至少需要基因列、样本列、变异分类列；常见标准列为 `Hugo_Symbol`、`Tumor_Sample_Barcode`、`Variant_Classification`。列名别名（如 gene/sample/class）会被自动识别，无法识别时列出可用列并报错。
- `top_n_genes`：默认 20，oncoplot 与基因柱状图展示前 N 个突变基因。
- `max_samples_plot`：默认 100；样本数更多时 oncoplot 只展示突变数最多的前 N 个样本，统计表仍基于全部样本。
- `min_samples`：基因至少在多少个样本中突变才纳入汇总（默认 1）。

## 产出

- `sample_summary`：`outputs/sample_summary.csv`，每个样本的突变数和突变基因数。
- `gene_summary`：`outputs/gene_summary.csv`，每个基因的突变样本数、突变次数和队列频率（n_mutated_samples / n_samples）。
- `titv_summary`：`outputs/titv_summary.csv`，SNP 的转换（Transition）和颠换（Transversion）计数。
- `mutation_summary`：`outputs/mutation_summary.json`，总突变数、样本数、基因数、最高频基因、Ti/Tv 比值及警告。
- `oncoplot`：`outputs/oncoplot.png`，top 基因 × 样本的突变矩阵，颜色表示变异类型。
- `top_genes_plot`：`outputs/top_genes.png`，top 基因突变样本数横向柱状图。

## 结果解读

- 高频突变基因（如 TP53、KRAS、PIK3CA）通常是队列的驱动候选；需结合队列癌种和背景突变率判断。
- Ti/Tv 比值：全外显子组通常约 2.0–2.1，全基因组约 2.0–2.1（人类）；显著偏离可能提示测序/注释问题或特定突变过程（如吸烟相关 C>A 颠换）。
- 聚类/排序后的 oncoplot 可观察样本间突变模式与共突变/互斥趋势（本技能仅做描述性展示，不做显著性检验）。

## 注意事项

- 变异分类颜色按常见 MAF `Variant_Classification` 术语映射（Missense_Mutation、Nonsense_Mutation、Frame_Shift_Del/Ins、Splice_Site、In_Frame_Del/Ins、Silent、Translation_Start_Site、Nonstop_Mutation 等）；未识别分类归为 Other。
- 同一 sample-gene 存在多个突变时，oncoplot 按优先级显示（截断/剪接 > 错义 > 框内 > 其他 > 沉默），统计表仍按突变记录计数。
- Ti/Tv 仅对参考/替代等位基因均为单碱基 A/C/G/T 的 SNP 计算；indel、多碱基替代和非标准等位基因不计入。
- 图中基因顺序按突变样本数降序，样本顺序按总突变数降序；样本过多时图宽会截断至 `max_samples_plot`。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

