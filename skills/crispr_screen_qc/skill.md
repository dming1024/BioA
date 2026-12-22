---
name: crispr_screen_qc
version: 0.1.0
language: r
description: >-
  Quality-control analysis of a pooled CRISPR screen sgRNA library: summarizes
  MAGeCK-style countsummary metrics (mapped/unmapped reads, mapping rate, Gini
  index, zero-count sgRNAs) and sgRNA count distributions across samples, and
  produces QC tables and diagnostic plots.
triggers:
  - crispr
  - crispr筛选
  - 筛选质控
  - sgrna
  - sgrna质控
  - mageck
  - countsummary
  - 文库质控
  - 文库均一性
  - gini
  - 零计数
  - screen qc
entrypoint:
  file: lib/analysis.R
  call: run_crispr_screen_qc
inputs:
  required: [count_summary, counts]
  properties:
    count_summary:
      type: file
      format: generic_table
      description: >-
        MAGeCK countsummary table (e.g. group.countsummary.txt) with columns
        Label, Reads, Mapped, GiniIndex, Zerocounts (File column optional).
    counts:
      type: file
      format: generic_table
      description: >-
        sgRNA count table (e.g. group.count.txt): first column = sgRNA ID,
        remaining numeric columns = per-sample read counts (non-numeric
        metadata columns are ignored with a warning).
params:
  required: []
  properties:
    zero_definition:
      type: number
      default: 0
      description: "Count value treated as zero (reads <= this value count as zero)."
    top_n_plot:
      type: integer
      default: 30
      description: "Max number of samples displayed in count-distribution plots (all if fewer)."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for sample colors in the count-distribution plot (default npg)."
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
  - artifact: qc_summary
    kind: table
    path: outputs/qc_summary.csv
    schema:
      columns: [label, reads, mapped, unmapped, mapping_rate, gini_index,
                zero_counts, median_reads, mean_reads]
      types:
        label: string
        reads: number
        mapped: number
        unmapped: number
        mapping_rate: number
        gini_index: number
        zero_counts: number
        median_reads: number
        mean_reads: number
  - artifact: crispr_qc_summary
    kind: report
    path: outputs/crispr_qc_summary.json
    schema:
      required_keys:
        - n_samples
        - n_sgRNAs
        - mean_mapping_rate
        - mean_gini_index
        - mean_zero_counts
        - warnings
  - artifact: mapping_plot
    kind: figure
    path: outputs/mapping_rate.png
  - artifact: uniformity_plot
    kind: figure
    path: outputs/uniformity.png
  - artifact: count_distribution_plot
    kind: figure
    path: outputs/count_distribution.png
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, gridExtra, jsonlite]

---

# crispr_screen_qc

对 pooled CRISPR 筛选文库的 sgRNA 计数与比对指标做质控。

## 何时使用

- 用户已完成 MAGeCK 计数（countsummary.txt + count.txt），需要评估文库质控：比对率、Gini 指数（文库均一性）、零计数 sgRNA 比例及样本间 reads 分布。
- 适用于 CRISPR knockout/activation/interference 筛选取样前后的质控。
- 不适用于：原始 FASTQ 的接头/质粒比对（需先运行 MAGeCK count/其它计数流程），或单细胞 CRISPR 数据。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `count_summary`：MAGeCK countsummary 至少需要 Label、Reads、Mapped、GiniIndex、Zerocounts；若缺 GiniIndex/Zerocounts，技能会尝试用 `counts` 矩阵补算（需 counts 可用）。
- `counts`：第一列 sgRNA ID，其余数值列为样本；若存在 gene 等元数据列会被忽略并在 summary 中提示。
- `zero_definition`：计数 ≤ 该值视为零（默认 0）。

## 产出

- `qc_summary`：`outputs/qc_summary.csv`，每个样本的 Reads、Mapped、Unmapped、mapping_rate、GiniIndex、零计数、中位/平均 sgRNA reads。
- `crispr_qc_summary`：`outputs/crispr_qc_summary.json`，样本数、sgRNA 数、平均比对率/Gini/零计数及警告。
- `mapping_plot`：`outputs/mapping_rate.png`，各样本 Mapped/Unmapped reads 堆叠柱状图（标注比对率）。
- `uniformity_plot`：`outputs/uniformity.png`，Gini 指数与零计数柱状图。
- `count_distribution_plot`：`outputs/count_distribution.png`，各样本 log2(sgRNA count + 1) 箱线图。

## 结果解读

- 比对率（mapping_rate）高说明文库测序干净；不同实验阈值不同，通常期望 >70–80%。
- Gini 指数越高表示文库越不均匀（少数 sgRNA 占据大量 reads）；理想文库 Gini 较低（如 <0.2–0.3，视实验而定）。
- 零计数 sgRNA 过多提示覆盖不足或文库损失；结合每样本测序深度评估。
- 箱线图中位数和分布宽度差异大提示测序深度或文库丰度批次效应，需在后续 MAGeCK 分析中考虑。

## 注意事项

- 若 countsummary 的 GiniIndex 或 Zerocounts 缺失，会用 counts 矩阵计算（Gini 系数的常见定义：排序后 sum((2i - n - 1) x_i) / (n sum(x))）。
- 颜色与图形风格沿用 `sgRNA_count_QC.R`；样本过多时箱线图会过滤只展示前 `top_n_plot` 个（按输入顺序）。
- 输入表必须是带表头的制表符/逗号分隔文本。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

