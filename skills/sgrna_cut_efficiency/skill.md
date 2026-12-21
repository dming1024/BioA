---
name: sgrna_cut_efficiency
version: 0.1.0
language: r
description: >-
  Estimate CRISPR/Cas9 sgRNA on-target cut efficiency from an amplicon targeted
  deep-sequencing FASTQ: locates the sgRNA motif in the reference amplicon,
  extracts the cut-site span, and classifies reads as wild-type (reference span
  or reverse complement present) or modified, reporting modified read counts
  and fraction.
triggers:
  - sgrna编辑效率
  - 编辑效率
  - cut efficiency
  - on-target
  - 靶向效率
  - sgrna
  - crispr
  - 打靶效率
  - amplicon
  - fastq
  - 切割效率
  - 基因编辑
entrypoint:
  file: lib/analysis.R
  call: run_sgrna_cut_efficiency
inputs:
  required: [fastq]
  properties:
    fastq:
      type: file
      description: >-
        Amplicon targeted sequencing FASTQ file (plain or gzip-compressed,
        one read per record).
params:
  required: [sgRNA, reference]
  properties:
    sgRNA:
      type: string
      pattern: '^[ACGTUacgtu]+$'
      description: "sgRNA spacer sequence (20 nt, 5' to 3'); the last 3 nt are treated as PAM and excluded from the motif."
    reference:
      type: string
      pattern: '^[ACGTUacgtu]+$'
      description: "Reference amplicon sequence (5' to 3') containing the sgRNA motif."
    band:
      type: integer
      default: 10
      description: "Number of bases on each side of the cut site included in the reference span."
    project_id:
      type: string
      pattern: '^[A-Za-z0-9_.-]+$'
      default: sample
      description: "Sample/project identifier used in the summary output."
outputs:
  - artifact: cut_efficiency
    kind: table
    path: outputs/cut_efficiency.csv
    schema:
      columns: [classification, n, fraction]
      types:
        classification: string
        n: number
        fraction: number
  - artifact: cut_efficiency_summary
    kind: report
    path: outputs/cut_efficiency_summary.json
    schema:
      required_keys:
        - project_id
        - total_reads
        - wt_reads
        - modified_reads
        - modified_rate
        - sgRNA_motif
        - reference_span
        - warnings
  - artifact: cut_efficiency_plot
    kind: figure
    path: outputs/cut_efficiency.png
dependencies:
  r_packages: [ggplot2, jsonlite]

---

# sgrna_cut_efficiency

基于靶向扩增子 FASTQ 快速评估 CRISPR sgRNA 在 cut site 的编辑效率。

## 何时使用

- 用户有 sgRNA 靶向扩增子测序的 FASTQ（如 CRISPR 敲除/碱基编辑后扩增子测序），知道 sgRNA 序列和参考扩增子序列，希望快速统计未修饰（WT）与修饰（modified）reads 比例。
- 适用于与 `sgRNA_on_target_v02.R` 相同的快速评估场景（不需要比对，直接用参考 span 正则/子串匹配）。
- 不适用于：需要精确编辑类型/indel 频谱分析（应使用 CRISPResso2 等工具）、全基因组 WGS/WES 数据或没有参考扩增子序列的情况。

## 必须澄清的问题

- `sgRNA`：20 nt spacer 序列；技能按原脚本取前 `nchar(sgRNA)-3` 个碱基作为 motif（默认最后 3 nt 为 PAM），在 `reference` 中定位。
- `reference`：包含 sgRNA motif 的参考扩增子序列（5'→3'）。motif 必须能在 reference 中唯一/首次匹配，否则无法提取参考 span。
- `band`：cut site 上下游各取多少碱基组成参考 span，默认 10（span 长度 2*band+1）。
- `project_id`：输出中的样本标识。

## 产出

- `cut_efficiency`：`outputs/cut_efficiency.csv`，WT 与 modified reads 计数及比例。
- `cut_efficiency_summary`：`outputs/cut_efficiency_summary.json`，总 reads、WT/modified 计数、modified_rate、motif 和参考 span 及警告。
- `cut_efficiency_plot`：`outputs/cut_efficiency.png`，WT vs modified reads 柱状图（标注比例）。

## 结果解读

- `modified_rate = modified_reads / total_reads` 越高表示编辑效率越高；WT reads 定义为 read 中包含参考 span 或其反向互补序列。
- 该方法把任何不包含完整参考 span 的 read（包括测序错误、PCR 错误、indel、替换）都归为 modified，因此是快速估计而非精确编辑效率；建议用 CRISPResso2 或 Sanger 拆峰验证。
- 低质量 read 或扩增子外侧测序会稀释方法；关注 total_reads 和 WT+modified=total。

## 注意事项

- FASTQ 解析按每 4 行一条记录读取第 2 行序列，不检查质量值；支持 gzip（.gz 或 gzip magic）。
- 参考 span 在 read 中以子串（`grepl(..., fixed=TRUE)`）检测，不要求位置完全一致；反向互补也会判为 WT（与原脚本一致）。
- sgRNA motif 在参考序列中找不到时会报错；motif 长度为 1 或 band 超出 reference 边界时会报错。
- 支持 RNA 碱基 U（转为 T 后处理）。
- 原脚本 `sgRNA_on_target_v02.R` 依赖 `ShortRead` 包并输出文本计数；本技能用 base R 解析 FASTQ 并输出结构化表格/JSON/图。
