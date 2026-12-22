---
name: mutation_comparison
version: 0.1.0
language: r
description: >-
  Compare two samples' annotated mutation tables (e.g. parental vs resistant)
  to identify resistance-specific mutations and mutations with increased
  variant allele frequency, with a transparent priority score based on
  predicted impact, AF and a predefined resistance-gene panel.
triggers:
  - 突变比较
  - 突变差异
  - mutation comparison
  - resistant mutation
  - 耐药突变
  - 获得性突变
  - acquired mutation
  - vaf
  - 等位基因频率
  - annovar
  - mutation
entrypoint:
  file: lib/analysis.R
  call: run_mutation_comparison
inputs:
  required: [parental_tsv, resistance_tsv]
  properties:
    parental_tsv:
      type: file
      format: generic_table
      description: >-
        Annotated mutation TSV of the parental/control sample. Needs columns
        for chromosome (chroM), Start, End, Gene, GeneLocation/Function, AF
        (allele frequency) and DP (depth); optional Exon, dbSNP, 1000G.
    resistance_tsv:
      type: file
      format: generic_table
      description: >-
        Annotated mutation TSV of the resistant/case sample (same columns).
params:
  required: []
  properties:
    dp_cutoff:
      type: integer
      default: 30
      description: "Minimum sequencing depth; sites with DP <= cutoff are excluded."
    delta_af_cutoff:
      type: number
      default: 0.3
      description: "Minimum AF increase (AF_resistance - AF_parental) for AF-increased candidates."
    af_high_cutoff:
      type: number
      default: 0.5
      description: "AF threshold that adds +3 to the resistance-specific score."
    resistance_genes:
      type: string
      default: "EGFR,KRAS,NRAS,BRAF,PIK3CA,PTEN,TP53,MET,ERBB2,ERBB3,ALK,ROS1,RET,MAP2K1,MAP2K2,AKT1,MTOR,RB1,NF1,KEAP1,NFE2L2,SMAD4,CDKN2A,ARID1A,BRCA1,BRCA2"
      description: "Comma-separated resistance-gene panel; a hit adds +5 to resistance-specific score."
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
  - artifact: resistance_specific
    kind: table
    path: outputs/resistance_specific.csv
    schema:
      columns: [id, gene, gene_location, AF, DP, score]
      types:
        id: string
        gene: string
        gene_location: string
        AF: number
        DP: number
        score: number
  - artifact: resistance_af_increased
    kind: table
    path: outputs/resistance_AF_increased.csv
    schema:
      columns: [id, gene, gene_location, AF_R, DP_R, AF_S, DP_S, delta_AF]
      types:
        id: string
        gene: string
        AF_R: number
        DP_R: number
        AF_S: number
        DP_S: number
        delta_AF: number
  - artifact: mutation_comparison_summary
    kind: report
    path: outputs/mutation_comparison_summary.json
    schema:
      required_keys:
        - n_parental_mutations
        - n_resistance_mutations
        - n_resistance_specific
        - n_af_increased
        - dp_cutoff
        - delta_af_cutoff
        - warnings
  - artifact: top_candidates_plot
    kind: figure
    path: outputs/top_candidates.png
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, jsonlite]

---

# mutation_comparison

比较亲本与耐药样本的注释突变表，筛选耐药特异突变与 AF 升高的突变。

## 何时使用

- 用户有两份样本（parental/control 与 resistant/case）的注释突变表（如 ANNOVAR `.tsv` 或类似格式，含基因、功能注释、AF、DP），希望找耐药后新出现或克隆扩增的突变。
- 输出可直接按优先级评分排序的候选突变列表。
- 不适用于：原始 VCF 未注释的变异比较（需先做功能注释），或同一样本的体细胞/胚系过滤。

## 必须澄清的问题

- 两表的列名：技能自动识别常见别名（chroM/chr/CHROM、Start/POS、End、Gene、GeneLocation/Function、AF/AF_Tumor、DP/Depth）。若列名非常规，需在输入前重命名。
- `dp_cutoff`：默认 DP > 30 才纳入。
- `delta_af_cutoff`：默认 AF 升高 > 0.3 才列为 AF-increased。
- `resistance_genes`：默认内置 26 个肿瘤耐药/靶向相关基因面板；用户可传入自定义逗号分隔基因列表。

## 产出

- `resistance_specific`：`outputs/resistance_specific.csv`，耐药样本独有（按 chr_start_end 判定）且属于编码/剪接影响的突变，按 `score` 降序。评分规则（沿用原脚本）：基础 +5；截断/移码/剪接 +5；错义 +3；AF > `af_high_cutoff` +3；命中 `resistance_genes` +5。
- `resistance_af_increased`：`outputs/resistance_AF_increased.csv`，两样本共有位点中 AF 在耐药样本升高超过阈值的突变，含 `delta_AF = AF_R - AF_S`。
- `mutation_comparison_summary`：`outputs/mutation_comparison_summary.json`，位点数、候选数、阈值和警告。
- `top_candidates_plot`：`outputs/top_candidates.png`，耐药特异候选评分 Top 20 条形图。

## 结果解读

- 优先关注高分候选：截断/剪接变异、高 AF、且位于耐药基因面板中的变异。
- `resistance_specific` 表示耐药样本中出现的位点（按 chr:start:end 判断，不比较碱基变化）；`resistance_af_increased` 表示两样本共有位点中的克隆扩增。
- 建议结合测序深度、dbSNP/1000G 人群频率和功能预测（如 CADD/SIFT）进一步过滤。

## 注意事项

- 原脚本按列位置选择列；本技能按列名识别，若输入表缺少必需列会明确报错。
- `GeneLocation` 需为 ANNOVAR 风格术语（如 missense_variant、frameshift_variant、stop_gained、splice_donor_variant 等）；原脚本只保留 7 类编码/剪接影响变异。
- AF 应为 0–1 的小数；若输入为百分比（0–100），请先转换。
- 当耐药特异候选为空时仍会输出表头和一张标注 "No resistance-specific candidates" 的图。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

