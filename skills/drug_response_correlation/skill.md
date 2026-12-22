---
name: drug_response_correlation
version: 0.1.0
language: r
description: >-
  Associate gene expression and pathway/signature scores with drug response
  (IC50/AUC) across cell lines: matches cell lines between an expression
  matrix and a drug-response table, correlates each gene (and optional GMT
  gene-set score) with drug sensitivity, applies BH correction, and plots top
  correlations.
triggers:
  - 药物反应
  - 药物敏感性
  - 耐药性分析
  - ic50
  - auc
  - gdsc
  - ccle
  - drug response
  - drug sensitivity
  - 药敏
  - 耐药
  - gsva
  - 通路评分
  - 细胞系
  - cell line
entrypoint:
  file: lib/analysis.R
  call: run_drug_response_correlation
inputs:
  required: [expression, drug_response]
  properties:
    expression:
      type: file
      format: generic_table
      description: >-
        Gene × cell-line expression matrix (first column = gene symbol/id,
        remaining columns = cell line names; values should be normalized and
        comparable, e.g. log2 TPM/CPM).
    drug_response:
      type: file
      format: generic_table
      description: >-
        Long-format drug response table. Needs a cell-line column, a drug
        column and a numeric response column (e.g. GDSC CELL_LINE_NAME,
        DRUG_NAME, LN_IC50 or AUC; aliases are auto-detected).
    gene_sets:
      type: file
      format: profile:gmt
      description: >-
        Optional GMT file of gene sets/pathways. When provided, a per-cell-line
        signature score (mean z-score of member genes) is also correlated with
        drug response.
params:
  required: []
  properties:
    cell_line_col:
      type: string
      default: ""
      description: "Column name in drug_response for cell line; empty = auto-detect."
    drug_col:
      type: string
      default: ""
      description: "Column name in drug_response for drug; empty = auto-detect."
    response_col:
      type: string
      default: ""
      description: "Column name in drug_response for numeric response; empty = auto-detect (LN_IC50/IC50/AUC/response)."
    drug_name:
      type: string
      default: ""
      description: "Optional drug name filter; empty = analyze all drugs."
    method:
      type: string
      enum: [spearman, pearson]
      default: spearman
      description: "Correlation method."
    min_cell_lines:
      type: integer
      default: 10
      description: "Minimum matched cell lines required for a correlation test."
    min_set_size:
      type: integer
      default: 3
      description: "Minimum number of genes present in expression for a GMT gene set."
    padj_cutoff:
      type: number
      default: 0.05
      description: "BH-adjusted p-value cutoff used to flag significant correlations."
    top_n:
      type: integer
      default: 20
      description: "Number of top correlations shown in the plot."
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
  - artifact: correlation_results
    kind: table
    path: outputs/correlation_results.csv
    schema:
      columns: [drug, feature, feature_type, n_cell_lines, correlation, pvalue, padj]
      types:
        drug: string
        feature: string
        feature_type: string
        n_cell_lines: number
        correlation: number
        pvalue: number
        padj: number
  - artifact: drug_response_summary
    kind: report
    path: outputs/drug_response_summary.json
    schema:
      required_keys:
        - method
        - n_drugs
        - n_cell_lines_matched
        - n_features_tested
        - n_significant
        - warnings
  - artifact: top_correlations_plot
    kind: figure
    path: outputs/top_correlations.png
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [ggplot2, jsonlite]

---

# drug_response_correlation

将细胞系表达矩阵（及可选基因集/通路评分）与药物反应数据（IC50/AUC）做相关性分析，发现耐药/敏感相关基因或通路。

## 何时使用

- 用户有 CCLE/DepMap 或自有细胞系的基因表达矩阵，以及 GDSC/PRISM/自有药敏表（每行 cell line × drug × LN_IC50/AUC），希望找出与药物敏感性显著相关的基因或通路。
- 典型来源：`gsva_ic50.ipynb`、`drug_response_rnaseq.R`、`cell_panel_screening.ipynb`、`projectIbrutinib.ipynb` 的分析思路（原脚本用 GSVA 通路评分；本技能在没有 GSVA 包时用基因集平均 z-score 作为可复现的 signature 评分，并提供基因水平相关）。
- 不适用于：只有单一样本表达数据和药物处理、没有多细胞系药敏表的情况；药物反应数据与表达矩阵没有共同细胞系时需要先准备匹配的 ID。

## 必须澄清的问题

- 细胞系名称匹配：GDSC 的 `CELL_LINE_NAME` 与 CCLE 列名常不一致（如 `TT` / `T-T`、大小写/连字符差异）；技能会先精确匹配，再尝试标准化（转大写、去除非字母数字字符）匹配，若匹配数不足会报错。
- `response_col`：应明确是 `LN_IC50`（越大越耐药）还是 `AUC`（越大越耐药）或 IC50；不同药物/数据集列名不同，务必确认方向。
- `drug_name`：不指定则对表中所有药物逐一分析；药物很多时计算量随基因数×药物数增长。
- `gene_sets`：可选 GMT；若提供，将额外输出 `feature_type=geneset` 的相关性结果。

## 产出

- `correlation_results`：`outputs/correlation_results.csv`，每个 drug × feature 的样本数、相关系数、p 值和 BH 校正 padj；`feature_type` 为 `gene` 或 `geneset`。
- `drug_response_summary`：`outputs/drug_response_summary.json`，方法、药物数、匹配细胞系数、检验特征数、显著结果数及警告。
- `top_correlations_plot`：`outputs/top_correlations.png`，按 |correlation| 排序的 top 结果条形图（红色正相关，蓝色负相关）。

## 结果解读

- 对 LN_IC50：正相关表示该基因/通路表达越高，IC50 越高（耐药）；负相关表示表达越高越敏感。
- 对 AUC 同理（AUC 越大越耐药）。
- 关注 `padj < 0.05` 且 |correlation| 较大的特征；报告时同时给出 n_cell_lines 和 p/padj。
- 若使用 `gene_sets`，通路评分是基因集内基因表达 z-score 的均值（基于已匹配细胞系），与 GSVA 的 rank-based 分数不同但方向一致；需在报告中说明评分方法。

## 注意事项

- 表达矩阵应为同一尺度（建议 log2 转换后的 TPM/CPM/FPKM）；不同数据集的批次/平台差异会引入假相关。
- 自动检测药敏列时优先匹配 `LN_IC50`、`IC50`、`AUC`、`response`、`value`；若表中有多个数值列，建议显式指定 `response_col`。
- 每个药物单独进行 BH 校正（p.adjust 按 drug 分组）；基因表达方差为 0 或完整细胞系不足 `min_cell_lines` 的基因会被跳过。
- 相关不等于因果；细胞系层面的关联可能受组织来源、增殖速率等混杂因素影响，建议结合多因素模型或独立数据集验证。

## 可视化样式与多轮调整

- 所有图表支持 `style` 对象（可只传要修改的字段）：`theme` / `palette` / `font_size` / `label_size` / `label_rotation` / `show_grid` / `width` / `height` / `dpi`。
- 主题预设：`classic`（默认）、`minimal`、`nature`、`lancet`、`nejm`、`jama`、`aaas`、`jco`。
- 用户提出“换成 Nature 风格”“字体大一点”“旋转标签”“加网格”“换 Lancet 配色”“图调宽一点”等要求时，只修改对应的 `style` 字段，并沿用上次的输入与分析参数；统计分析结果保持不变。
- 执行后的 summary JSON 会记录实际生效的 `style` 与 `figures` 元数据，下一轮可直接在此基础上继续微调。

