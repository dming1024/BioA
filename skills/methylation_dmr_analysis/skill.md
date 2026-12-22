---
name: methylation_dmr_analysis
version: 0.1.0
language: r
description: >-
  Differentially methylated region (DMR) analysis for WGBS/methylome results:
  classifies metilene-style DMR output into hyper/hypo/not-significant regions
  by q-value, methylation difference and CpG count, draws a volcano plot, and
  (when a region-level methylation matrix is provided) a clustered heatmap of
  top significant DMRs.
triggers:
  - 甲基化
  - dmr
  - 差异甲基化
  - 差异甲基化区域
  - methylation
  - wgbs
  - metilene
  - 亚硫酸氢盐
  - 甲基化火山图
  - 甲基化热图
  - bisulfite
entrypoint:
  file: lib/analysis.R
  call: run_methylation_dmr_analysis
inputs:
  required: [dmr_result]
  properties:
    dmr_result:
      type: file
      description: >-
        DMR table (TSV/CSV) with header or metilene 10-column headerless format:
        chr, start, end, q_value, mean_methylation_difference, CpG_count,
        p_MWU, p_2D_KS, mean_g1, mean_g2.
    methylation_matrix:
      type: file
      format: generic_table
      description: >-
        Optional region/site-level methylation matrix: first column is a
        region ID matching chr_start_end or chr:start-end (e.g. "chr1_100_200"
        or "chr1:100-200"), remaining columns are samples. Required for heatmap.
    group:
      type: file
      format: generic_table
      description: >-
        Optional sample/group table (columns sample, group) used as column
        annotation for the heatmap.
params:
  required: []
  properties:
    min_meth_diff:
      type: number
      default: 0.2
      description: "Minimum |mean_methylation_difference| for significance."
    qvalue_cutoff:
      type: number
      default: 0.05
      description: "Maximum q_value for significance."
    min_cpgs:
      type: integer
      default: 5
      description: "Minimum CpG_count for significance."
    top_n_heatmap:
      type: integer
      default: 100
      description: "Maximum number of significant DMRs shown in the heatmap."
    heatmap_scale:
      type: string
      enum: [row, none]
      default: row
      description: "Row scaling for the heatmap."
    palette:
      type: string
      enum: [npg, lancet, nejm, jama, aaas, jco, okabe_ito, viridis, heat, set1, pastel, custom_blue_red]
      default: npg
      description: "SCI-grade discrete palette for sample-group annotation colors in the heatmap (default npg)."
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
  - artifact: dmr_classified
    kind: table
    path: outputs/dmr_classified.csv
    schema:
      columns: [chr, start, end, q_value, mean_methylation_difference,
                CpG_count, significant, direction]
      types:
        chr: string
        start: number
        end: number
        q_value: number
        mean_methylation_difference: number
        CpG_count: number
        significant: string
        direction: string
  - artifact: dmr_summary
    kind: report
    path: outputs/dmr_summary.json
    schema:
      required_keys:
        - n_regions
        - n_significant
        - n_hyper
        - n_hypo
        - min_meth_diff
        - qvalue_cutoff
        - min_cpgs
        - warnings
  - artifact: volcano_plot
    kind: figure
    path: outputs/volcano.png
  - artifact: dmr_heatmap
    kind: figure
    path: outputs/heatmap.png
    required: false
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, pheatmap, jsonlite]

---

# methylation_dmr_analysis

对 WGBS/甲基化组 DMR 结果进行显著性分类、火山图和热图展示。

## 何时使用

- 用户有 metilene 输出（无表头的 10 列文本）或类似的 DMR 表（含 chr、start、end、q_value、mean_methylation_difference、CpG_count），要求筛选差异甲基化区域、画火山图或热图。
- 用户同时提供 region × sample 的甲基化水平矩阵时，可绘制显著 DMR 的聚类热图。
- 不适用于：原始 FASTQ/BAM 的甲基化 calling（需先完成比对和甲基化提取），或只有 CpG 位点表而没有区域汇总的数据。

## 必须澄清的问题

- `palette`：分组配色方案（npg/lancet/nejm/jama/aaas/jco/okabe_ito），默认 `npg`；用户有偏好时按其选择。
- `dmr_result` 格式：支持带表头或 metilene 无表头 10 列；若列名不同，需确认 `q_value`、`mean_methylation_difference`、`CpG_count` 的对应列。
- `min_meth_diff`（默认 0.2）、`qvalue_cutoff`（默认 0.05）、`min_cpgs`（默认 5）：根据实验设计调整。
- `methylation_matrix` 的 ID 列需能匹配 DMR 的 `chr_start_end` 或 `chr:start-end`（会自动同时尝试两种格式）；否则热图无法生成。
- `group`：可选，用于热图列注释。

## 产出

- `dmr_classified`：`outputs/dmr_classified.csv`，所有 DMR 标注 `significant`（TRUE/FALSE）与 `direction`（hyper/hypo/ns；定义为 mean_methylation_difference > 0 为 hyper，< 0 为 hypo，以 case/group1 相对 group2 的方向解读）。
- `dmr_summary`：`outputs/dmr_summary.json`，区域总数、显著数、hyper/hypo 数、阈值和警告。
- `volcano_plot`：`outputs/volcano.png`，横轴为甲基化差异，纵轴为 -log10(q_value)，显著区域着色并标注 top 10 hyper/hypo 编号。
- `dmr_heatmap`：`outputs/heatmap.png`（仅当提供 `methylation_matrix` 且有可匹配的显著区域时生成），展示 top `top_n_heatmap` 个显著 DMR 的热图。

## 结果解读

- 显著区域定义为 `|mean_methylation_difference| >= min_meth_diff & q_value < qvalue_cutoff & CpG_count >= min_cpgs`（与 `WGBS_volcano.R` 一致）。
- hyper 表示第一组相对第二组高甲基化（metilene 的 mean_g1 - mean_g2 > 0，具体分组方向需结合上游 metilene 命令确认）。
- 热图中的行是区域、列是样本；`heatmap_scale=row` 时颜色表示行内相对甲基化水平，适合观察样本聚类。

## 注意事项

- `q_value` 应为 0–1 的概率；若输入为 -log10(q) 或其他尺度，请先转换。
- 差异阈值支持 0–1 比例；若 metilene 使用百分比尺度（0–100），需相应调整 `min_meth_diff`。
- 热图最多展示 `top_n_heatmap` 个按 q_value 排序的显著区域；若匹配区域少于 2 个或样本少于 2 个，跳过热图并在 summary 中记录警告（该输出为可选，不会导致失败）。
- 火山图标注编号为显著区域的 top 10 高/低甲基化区域索引，对应 `dmr_classified.csv` 中顺序（原始输入顺序）。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

