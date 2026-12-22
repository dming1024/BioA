---
name: wgcna_coexpression
version: 0.1.0
language: r
description: >-
  Weighted gene co-expression network analysis (WGCNA) for a gene × sample
  expression matrix: filters genes/samples, picks a soft-thresholding power,
  constructs co-expression modules with blockwiseModules, exports module
  assignments/eigengenes and correlates modules with optional sample traits.
triggers:
  - wgcna
  - 共表达
  - 共表达网络
  - 基因共表达
  - coexpression
  - co-expression
  - 加权基因共表达
  - 模块
  - module eigengene
  - eigengene
  - 软阈值
  - soft power
  - module-trait
  - 临床性状相关
entrypoint:
  file: lib/analysis.R
  call: run_wgcna_coexpression
inputs:
  required: [expression]
  properties:
    expression:
      type: file
      format: generic_table
      description: >-
        Gene × sample expression matrix (first column = gene id, remaining
        columns = samples). Values should be normalized (TPM/FPKM/logCPM).
    traits:
      type: file
      format: generic_table
      description: >-
        Optional sample × trait table: first column = sample id matching
        expression column names; remaining columns = clinical/numeric traits.
params:
  required: []
  properties:
    network_type:
      type: string
      enum: [signed, unsigned, signed hybrid]
      default: signed
      description: "WGCNA network type for pickSoftThreshold/blockwiseModules."
    power:
      type: integer
      default: 0
      description: "Soft-thresholding power; 0 = auto-select with pickSoftThreshold."
    min_module_size:
      type: integer
      default: 30
      description: "Minimum module size for blockwiseModules."
    merge_cut_height:
      type: number
      default: 0.25
      description: "Module eigengene merge cut height."
    min_samples:
      type: integer
      default: 4
      description: "Minimum number of samples required."
    min_genes:
      type: integer
      default: 10
      description: "Minimum number of variable genes required."
    max_genes:
      type: integer
      default: 5000
      description: "Maximum number of genes (top by variance) used for network construction."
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
  - artifact: module_genes
    kind: table
    path: outputs/module_genes.csv
    schema:
      columns: [gene, module_color, module_label]
      types:
        gene: string
        module_color: string
        module_label: number
  - artifact: module_eigengenes
    kind: table
    path: outputs/module_eigengenes.csv
    schema:
      columns: [sample]
      types:
        sample: string
  - artifact: module_trait_correlation
    kind: table
    path: outputs/module_trait_correlation.csv
    schema:
      columns: [module, eigengene, trait, correlation, pvalue, padj]
      types:
        module: string
        eigengene: string
        trait: string
        correlation: number
        pvalue: number
        padj: number
  - artifact: wgcna_summary
    kind: report
    path: outputs/wgcna_summary.json
    schema:
      required_keys:
        - n_genes
        - n_samples
        - network_type
        - soft_power
        - n_modules
        - module_sizes
        - n_traits
        - warnings
  - artifact: soft_power_plot
    kind: figure
    path: outputs/soft_power.png
  - artifact: module_dendrogram
    kind: figure
    path: outputs/module_dendrogram.png
  - artifact: module_trait_heatmap
    kind: figure
    path: outputs/module_trait_heatmap.png
    required: false
environment:
  profile: bioa-omics
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [WGCNA, pheatmap, ggplot2, jsonlite]

---

# wgcna_coexpression

对表达矩阵进行 WGCNA 加权基因共表达网络分析，识别共表达模块并与临床性状关联。

## 何时使用

- 用户有较大规模（通常数百到数千个高变基因、≥10–15 个样本）的标准化表达矩阵（TPM/FPKM/logCPM），希望做 WGCNA：软阈值选择、模块划分、模块特征基因（eigengene）提取、模块-性状相关性。
- 有样本临床/表型表（如分期、生存状态、治疗反应、评分数值）时，可计算 module-trait 相关性和热图。
- 不适用于：原始 counts 未标准化（应先做 `normalize_expression` 或 logCPM 转换）、样本量很小（<4，尤其 <10 时共表达网络不稳定）或基因数过少（<10–20）。

## 必须澄清的问题

- `expression`：基因 × 样本矩阵，第一列为基因 ID；建议使用高变基因（如 MAD 前 25–50%）而不是全部基因；技能默认按方差取前 `max_genes`（默认 5000）。
- `traits`：可选；第一列样本 ID 必须与表达矩阵列名一致；非数值性状会被编码为整数（并给出警告），建议优先使用数值或二分类编码后的性状。
- `network_type`：默认 `signed`（推荐，考虑正负相关方向）；若沿用旧脚本 unsigned 可显式指定。
- `power`：默认 0 自动用 pickSoftThreshold 选择（若无法达到 0.85 则取拟合最高值）；也可指定固定 power。
- `min_module_size`：默认 30；小数据集可适当降低（如 20）以便得到模块。

## 产出

- `module_genes`：`outputs/module_genes.csv`，每个基因的模块颜色与数值标签（grey 表示未归入任何模块）。
- `module_eigengenes`：`outputs/module_eigengenes.csv`，每个样本的模块特征基因（ME）值。
- `module_trait_correlation`：`outputs/module_trait_correlation.csv`，模块 ME 与各性状的 Pearson 相关、p 值和 BH 校正 padj（无 traits 时仅表头）。
- `wgcna_summary`：`outputs/wgcna_summary.json`，输入/过滤后基因与样本数、网络类型、soft power、模块数及大小、性状数和警告。
- `soft_power_plot`：`outputs/soft_power.png`，scale-free fit 与 mean connectivity 随 power 变化图。
- `module_dendrogram`：`outputs/module_dendrogram.png`，基因聚类树与模块颜色。
- `module_trait_heatmap`：`outputs/module_trait_heatmap.png`（仅当提供 `traits` 时生成），模块-性状相关性热图。

## 结果解读

- 关注 `module_trait_correlation.csv` 中 |correlation| 较高且 `padj < 0.05` 的 module-trait 对；正相关表示模块 eigengene 高时性状值高。
- 每个模块的基因列表可用于后续功能富集（`enrichment_analysis`），关键模块中 connectivity/kME 高的基因可作为 hub 候选。
- grey 模块包含未分配基因，通常不纳入后续解释。
- 检查 `wgcna_summary.json` 中的 `soft_power`、模块大小和 `warnings`；模块过大/过小可能需要调整 `min_module_size` 或 `merge_cut_height`。

## 注意事项

- 依赖 R 包 WGCNA（Bioconductor，需要提前安装）；缺少时会明确报错。
- 表达矩阵应先去除低表达/低变异基因；技能会过滤零方差和缺失基因，并对少量残留缺失值做基因均值填补（记录在 warnings）。
- 样本数很少（<15）时 WGCNA 的 scale-free 假设和模块稳定性较差，结果仅供探索。
- 与原脚本 `WGCNA_Analysis.R` / `wgcna_forlinux.R` 的差异：TOMType 对 signed hybrid 映射为 `signed`（WGCNA blockwiseModules 只接受 signed/unsigned/signed Nowick/none）；不自动导出 Cytoscape 全量边文件以避免大文件，可通过模块基因表自行导出。
- 临床性状中的字符列会被转为整数编码用于相关性计算，解释时应回到原始编码含义。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

