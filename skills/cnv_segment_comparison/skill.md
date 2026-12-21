---
name: cnv_segment_comparison
version: 0.1.0
language: r
description: >-
  Compare genome-wide copy-number segments from two samples (e.g. parental vs
  resistant) based on CNVKit .cns files: genome-wide segment overview plots,
  gene-level copy-number comparison, and a table of genes with substantial
  copy-number changes (|delta CN| > cutoff).
triggers:
  - cnv
  - 拷贝数
  - 拷贝数变异
  - copy number
  - cnvkit
  - cns
  - 片段比较
  - 基因组变异
  - gain
  - loss
  - 扩增
  - 缺失
entrypoint:
  file: lib/analysis.R
  call: run_cnv_segment_comparison
inputs:
  required: [cns_parental, cns_resistant]
  properties:
    cns_parental:
      type: file
      format: generic_table
      description: >-
        CNVKit .cns segment file for the parental/reference sample (columns
        chromosome, start, end, gene, log2, cn, depth, probes, weight).
    cns_resistant:
      type: file
      format: generic_table
      description: >-
        CNVKit .cns segment file for the resistant/case sample (same columns).
params:
  required: []
  properties:
    group_case1:
      type: string
      pattern: '^[A-Za-z0-9_]+$'
      default: parental
      description: "Label for the first sample in output column names."
    group_case2:
      type: string
      pattern: '^[A-Za-z0-9_]+$'
      default: resistant
      description: "Label for the second sample in output column names."
    min_abs_delta_cn:
      type: number
      default: 1
      description: "Minimum |CN_case1 - CN_case2| for a gene to be reported."
    metrics:
      type: string
      enum: [log2, cn]
      default: log2
      description: "Which segment metric to draw in the overview plots."
outputs:
  - artifact: compared_cnv
    kind: table
    path: outputs/compared_cnv.csv
    schema:
      columns: [chromosome, start, end, gene, delta_cn]
      types:
        chromosome: string
        start: number
        end: number
        gene: string
        delta_cn: number
  - artifact: cnv_summary
    kind: report
    path: outputs/cnv_summary.json
    schema:
      required_keys:
        - group_case1
        - group_case2
        - n_segments_case1
        - n_segments_case2
        - n_genes_compared
        - n_gained_in_case1
        - n_lost_in_case1
        - min_abs_delta_cn
        - warnings
  - artifact: overview_case1
    kind: figure
    path: outputs/overview_parental.png
  - artifact: overview_case2
    kind: figure
    path: outputs/overview_resistant.png
dependencies:
  r_packages: [data.table, ggplot2, jsonlite]

---

# cnv_segment_comparison

比较两个样本的 CNVKit `.cns` 拷贝数片段，输出全基因组片段图与基因水平差异表。

## 何时使用

- 用户有 CNVKit 输出的 `.cns` 文件（亲本/对照 vs 耐药/处理样本），希望比较两样本的拷贝数差异。
- 需要全基因组拷贝数片段总览图（log2 ratio 或 copy number）以及显著 gain/loss 基因列表。
- 不适用于：原始 BAM/FASTQ 的 CNV calling（需先用 CNVKit 生成 `.cns`），或没有基因注释列的纯片段文件（可先用 CNVKit 注释）。

## 必须澄清的问题

- `cns_parental`、`cns_resistant`：必须为 CNVKit `.cns` 格式，至少包含 `chromosome`、`start`、`end`、`gene`、`log2`、`cn` 列；`gene` 列允许多个基因以逗号分隔。
- `group_case1` / `group_case2`：输出列名的样本标签，默认 parental/resistant；仅允许字母数字下划线。
- `min_abs_delta_cn`：差异基因阈值，默认 |ΔCN| > 1。
- `metrics`：总览图展示 `log2`（推荐）或 `cn`。

## 产出

- `compared_cnv`：`outputs/compared_cnv.csv`，按基因比较两样本的 log2、cn、depth、probes、weight，并计算 `delta_cn = cn_case1 - cn_case2`，仅保留 `|delta_cn| > min_abs_delta_cn` 的基因，按 delta_cn 降序。
- `cnv_summary`：`outputs/cnv_summary.json`，片段数、可比基因数、case1 中 gain/loss 基因数及警告。
- `overview_case1`：`outputs/overview_parental.png`，第一个样本全基因组片段图。
- `overview_case2`：`outputs/overview_resistant.png`，第二个样本全基因组片段图。

## 结果解读

- `delta_cn > 0` 表示该基因在 case1（parental）中拷贝数高于 case2（resistant），即相对 case1 为 gain / 相对 case2 为 loss；应结合 `log2_*` 和 `cn_*` 列一起解读。
- 总览图中横轴为染色体（1–22、X、Y），纵轴为所选指标，虚线为加权均值参考线，±0.5 点线为参考偏移。
- 关注 top gain/loss 基因是否聚集在特定染色体或抗性相关通路。

## 注意事项

- `gene` 列按逗号拆分后，同一基因在多样本片段中出现多次时保留第一条（与原脚本一致）。
- `chromosome` 自动去除 `chr` 前缀并规范为 1–22/X/Y 排序；其他 contig 不进入总览图，但仍参与基因比较。
- 若两个样本没有共同基因，`compared_cnv.csv` 仅含表头，summary 记录 `n_genes_compared=0` 与警告。
- 极端的 log2/cn 值在绘图时被截断到 [-5, 5]（与原脚本一致）。
