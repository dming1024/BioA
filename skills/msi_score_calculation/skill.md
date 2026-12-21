---
name: msi_score_calculation
version: 0.1.0
language: r
description: >-
  Calculate a microsatellite instability (MSI) score from a sample's mutation
  call set (annotated TSV or VCF/VCF.GZ) against a reference marker panel of
  homopolymer/STR indel loci: counts loci with multiple variant alleles and
  unique alleles whose length differs from the reference allele.
triggers:
  - msi
  - 微卫星不稳定
  - 微卫星
  - msi score
  - msi评分
  - msisensor
  - 错配修复
  - mmr
  - str
  - 短串联重复
  - 插入缺失
  - indel
entrypoint:
  file: lib/analysis.R
  call: run_msi_score_calculation
inputs:
  required: [mutations, reference_markers]
  properties:
    mutations:
      type: file
      description: >-
        Mutation call set of one sample: either a tab-delimited annotated
        mutation TSV with header columns chroM/chr, Start/POS, Alt (Ref
        optional), or a VCF/VCF.GZ file.
    reference_markers:
      type: file
      format: generic_table
      description: >-
        Reference marker panel table with columns ref_id (chr_start),
        ref_symbol (gene) and ref_most (reference/most-common allele sequence
        at the marker locus). Example: derived from `resultIndel_unique.txt`
        as in the original MSIcal workflow.
params:
  required: []
  properties:
    input_type:
      type: string
      enum: [auto, tsv, vcf]
      default: auto
      description: "Input format; auto detects VCF by header/extension or gzip magic."
    sample_id:
      type: string
      pattern: '^[A-Za-z0-9_.-]+$'
      default: sample
      description: "Sample identifier written to the result table."
outputs:
  - artifact: msi_result
    kind: table
    path: outputs/msi_result.csv
    schema:
      columns: [sample, msi_score, n_markers, n_observed_markers,
                n_multivariant_loci, n_length_altered_loci, input_type]
      types:
        sample: string
        msi_score: number
        n_markers: number
        n_observed_markers: number
        n_multivariant_loci: number
        n_length_altered_loci: number
        input_type: string
  - artifact: marker_status
    kind: table
    path: outputs/marker_status.csv
    schema:
      columns: [ref_id, ref_symbol, ref_most, n_variants, alt_alleles,
                observed, mutated]
      types:
        ref_id: string
        ref_symbol: string
        ref_most: string
        n_variants: number
        observed: string
        mutated: string
  - artifact: msi_summary
    kind: report
    path: outputs/msi_summary.json
    schema:
      required_keys:
        - sample
        - input_type
        - msi_score
        - n_markers
        - n_observed_markers
        - n_multivariant_loci
        - n_length_altered_loci
        - warnings
  - artifact: msi_plot
    kind: figure
    path: outputs/msi_score_plot.png
dependencies:
  r_packages: [ggplot2, jsonlite]

---

# msi_score_calculation

基于突变数据和参考 STR/indel 位点面板计算样本的 MSI（微卫星不稳定）评分。

## 何时使用

- 用户有单样本的注释突变表（TSV，含 chroM/chr、Start/POS、Alt）或 VCF/VCF.GZ，以及一个参考微卫星位点面板（ref_id=chr_pos、ref_symbol、ref_most=参考等位基因序列），希望复用原 MSIcal 流程计算 MSI score。
- 适用于小 panel（约数百个单核苷酸重复/STR indel 位点）的 MSI 评分，与原 `msi.R`/`getMSI.R` 算法一致。
- 不适用于：没有参考位点面板的样本（需先构建面板或使用 msisensor2 等工具）；全外显子大 panel 的全面统计。

## 必须澄清的问题

- `mutations` 格式：TSV 必须带表头且包含染色体、位置和 Alt 列；VCF 使用 CHROM/POS/ALT 列（REF 可选）。`input_type=auto` 自动检测。
- `reference_markers`：必须是带表头的表，至少含 `ref_id`（如 `chr1_12345`，与突变 id = chr_pos 对应）和 `ref_most`（参考等位基因字符串）；缺列会报错。原流程的参考数据来自 `resultIndel_unique.txt` 筛选出的 length>4 且高频位点。
- `sample_id`：写入结果表的样本名，默认 `sample`；只允许字母、数字、下划线、点和连字符。

## 产出

- `msi_result`：`outputs/msi_result.csv`，单样本的 MSI score、panel 位点数、观测位点数、多变异位点数、长度改变位点数及输入类型。
- `marker_status`：`outputs/marker_status.csv`，每个参考位点的观测变异数、Alt 等位基因列表、是否观测到、是否判为不稳定（mutated）。
- `msi_summary`：`outputs/msi_summary.json`，评分及各分项计数和警告。
- `msi_plot`：`outputs/msi_score_plot.png`，位点观测/长度改变/多变异计数条形图。

## 结果解读

- 算法沿用原脚本：`msi_score = n_multivariant_loci + n_length_altered_loci`，其中
  - 一个参考位点出现 >1 条变异记录（多等位/多个 variant）计 1 分（`n_multivariant_loci`）；
  - 只出现 1 条变异记录的位点，若 `nchar(Alt) != nchar(ref_most)` 计 1 分（`n_length_altered_loci`）。
- 原注释：在其 panel 中 score > 80 提示 MSI-H，< 60 提示 MSS，60–80 需其他方法验证；**具体阈值依赖 panel 大小和位点组成，不能直接照搬**，应结合本样本的 `n_markers` 和验证队列确定 cutoff。
- 建议将 `msi_score / n_markers`（不稳定位点比例）一并报告。

## 注意事项

- TSV 中同一位置的多条变异记录会被全部计入（与原脚本 merge 行为一致）；VCF 不考虑 FILTER 字段，如需过滤请先预处理 VCF。
- `ref_most` 与 `Alt` 按字符串长度比较，不比较具体序列；参考等位基因缺失时该位点不参与长度改变计数。
- 参考表列名别名（ref_id/id/marker_id、ref_symbol/gene/symbol、ref_most/ref/sequence）会被识别，但建议使用标准列名。
- 与原脚本 `getMSI.R` 的差异：不依赖 `MSIcal` 包内置 `ref.RDS`，参考面板由用户作为输入提供，且同时输出逐位点明细便于质控。
