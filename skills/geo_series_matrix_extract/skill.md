---
name: geo_series_matrix_extract
version: 0.2.0
language: r
description: >-
  Deterministic preprocessing of a GEO dataset: parses a series matrix file
  (.txt / .txt.gz) for !Sample_* metadata and !Sample_characteristics_ch1
  fields, optionally ingests a supplementary expression counts matrix when the
  series matrix table is empty (common for GEO series that ship expression
  values only in suppl/), aligns sample identifiers (GSM or !Sample_title)
  to expression columns, cleans gene IDs (drops empty/NA, aggregates
  duplicates), summarizes expression value type, and optionally builds a
  sample/group table from a chosen characteristics field or annotation file.
  Outputs normalized gene × sample counts plus metadata/group artifacts ready
  for explore_data / differential_expression.
triggers:
  - series_matrix
  - series matrix
  - seriesmatrix
  - geo数据
  - geo 数据
  - geo预处理
  - 解析geo
  - 拆分
  - 拆分文件
  - 拆表
  - 拆解
  - 提取表达矩阵
  - geo
entrypoint:
  file: lib/analysis.R
  call: run_geo_series_matrix_extract
inputs:
  required: [series_matrix]
  properties:
    series_matrix:
      type: file
      format: profile:series_matrix
      description: "GEO series matrix text file (.txt or .txt.gz) with !Sample_* metadata lines and an expression table between !series_matrix_table_begin and !series_matrix_table_end."
    counts:
      type: file
      format: profile:counts_matrix
      description: "Optional supplementary gene × sample expression matrix (e.g. GEO suppl raw counts). Used when the series matrix has no expression rows, or forced via expression_source=counts."
    annotation:
      type: file
      format: profile:sample_group_table
      description: "Optional sample-to-group annotation table (CSV/TSV): either columns sample,group, or exactly two columns (sample id, group). Sample ids are matched to series matrix metadata by GSM or !Sample_title (normalized for case/whitespace)."
params:
  properties:
    group_field:
      type: string
      description: "Optional !Sample_characteristics_ch1 key to use as the group column (e.g. 'tissue', 'cell subtype' or 'stage'; spaces/underscores normalized). Omit to only inspect fields; the skill will NOT guess a grouping field unless contrast resolves it uniquely."
    contrast:
      type: string
      description: "Optional A_vs_B contrast hint used ONLY to pick a characteristics field when its distinct values uniquely contain both contrast groups. Does not run DE."
    sample_id_source:
      type: string
      enum: [auto, title, gsm]
      default: auto
      description: "How to align metadata samples to expression columns: auto picks the identifier (GSM vs !Sample_title) with the most matches; title/gsm force a source."
    expression_source:
      type: string
      enum: [auto, series_matrix, counts]
      default: auto
      description: "Expression matrix source: auto uses the series matrix table if it has data rows, else the optional counts input."
    duplicate_gene_policy:
      type: string
      enum: [sum, first]
      default: sum
      description: "How duplicated gene IDs are aggregated (sum rows or keep first)."
outputs:
  - artifact: counts
    kind: table
    path: outputs/expression_matrix.csv
    required: false
    schema:
      columns: [ID_REF]
  - artifact: sample_metadata
    kind: table
    path: outputs/sample_metadata.csv
    schema:
      columns: [sample]
  - artifact: characteristics_fields
    kind: table
    path: outputs/characteristics_fields.csv
    schema:
      columns: [field, column, n_samples, n_distinct, n_missing, values]
      types: {n_samples: number, n_distinct: number, n_missing: number}
  - artifact: group
    kind: table
    path: outputs/group_table.csv
    required: false
    schema:
      columns: [sample, group]
  - artifact: extract_summary
    kind: report
    path: outputs/extract_summary.json
    schema:
      required_keys:
        - source_file
        - n_features
        - n_samples
        - n_fields
        - fields
        - expression
        - expression_source
        - sample_alignment
        - group
        - warnings
handoff:
  - skill: differential_expression
    when_outputs: [group]
    inputs:
      counts: counts
      group: group
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [data.table, jsonlite]
validation:
  min_samples: 1
---

# geo_series_matrix_extract

GEO 数据集的确定性预处理：解析 series matrix 元数据，按需读取 series matrix
表达表或补充 counts 矩阵，统一样本对齐与基因 ID 清洗，并生成 `sample,group`
分组表与结构化摘要。

## 何时使用

- 用户手里的输入是 GEO `series matrix` 文件（例如 `GSE62254_series_matrix.txt.gz`），
  需要先准备「表达矩阵 + 样本元数据 + 分组表」，再交给 `explore_data` /
  `differential_expression` 等技能。
- series matrix 不含表达表、表达值在 GEO `suppl/` 的补充 counts 文件中：把补充文件
  作为 `counts` 输入传入（或由 `geo_download` 产物自动关联）。
- 用户想先查看 GEO 样本元数据里有哪些 characteristics 字段、各字段取值与样本数。

## 必须澄清的问题

- `series_matrix`：series matrix 文件路径（项目目录中自动发现，或用户提供绝对路径）。
- `counts`（可选）：补充表达矩阵路径；若 series matrix 已有表达表且用户未指定
  `expression_source=counts`，可不传。
- `group_field`：从 `characteristics_fields` 摘要中让用户**自己选择**用于分组
  的字段，不要替用户猜分组字段；若用户明确给出了字段名（允许空格/下划线差异）则使用。
  若 characteristics 里没有可用字段（例如只有常量或每样本唯一值），请用户提供
  两列的样本注释表作为 `annotation` 输入（sample/group）。
- `sample_id_source`：默认 `auto`，自动选择与表达矩阵列名匹配最多的标识符
  （GSM 或 `!Sample_title`）；用户明确要求时用 `title` / `gsm`。
- 本技能不改变表达值量纲，也不做标准化或探针→基因映射。

## 产出

- `counts`（可选）：`outputs/expression_matrix.csv` —— 第一列 `ID_REF`（基因/特征 ID），
  其余列为表达矩阵样本列名，可直接作为下游技能的 `counts` 输入。
  表达来源由 `expression_source` 决定：`auto` 优先 series matrix 表达表，否则用
  `counts` 输入；两者都没有时该产物不生成，`extract_summary.json` 中
  `expression.present=false`。
- `sample_metadata`：`outputs/sample_metadata.csv` —— `sample,title,source_name`
  （样本按 title 对齐时额外保留 `gsm`）加上每个 characteristics 字段。
- `characteristics_fields`：`outputs/characteristics_fields.csv` —— 每个字段的
  `field, column, n_samples, n_distinct, n_missing, values`（仅统计已对齐样本）。
- `group`（可选）：`outputs/group_table.csv` —— `sample,group` 两列；仅当提供了
  `annotation`、`group_field`，或 `contrast` 唯一匹配某个字段时生成。
  `sample` 列使用表达矩阵样本列名（无表达矩阵时使用所选样本标识符，默认 title），
  保证与 counts 直接对齐。`annotation` 与 `group_field` 同时提供时以 `annotation`
  为准并给出警告。
- `extract_summary`：`outputs/extract_summary.json` —— 维度、字段摘要、
  `expression_source`、表达值分布特征、`gene_cleaning`、`sample_alignment`、
  `group` 统计以及 warnings。下游差异分析可通过 handoff 自动续接。

## 结果解读

- 报告表达来源、特征数 × 样本数、样本对齐方式（GSM/title 及命中数）、
  characteristics 字段数量与每个字段的取值个数/缺失数。
- 若 `expression.present=false`，明确说明该 series matrix 只含样本元数据/空表达表，
  下游 counts 应使用 GEO 补充文件（例如 `geo_download` 下载到 `suppl/` 的 processed counts）。
- 明确列出可用的分组候选字段；若未生成 `group`，说明还需要用户指定
  `group_field` 或提供 `annotation` 文件。
- 说明表达值推断提示（`expression.hint`）：若并非全为非负整数，则不是 counts，
  下游差异分析必须设置 `expression_type` 为非 counts（如 `logcpm`/`other`），
  并会被标记为 exploratory。
- 说明 warnings，例如未匹配样本、丢弃/合并的基因、通过 title 对齐、分组只有一个取值等。

## 注意事项

- 只做格式解析、ID 对齐与确定性清洗，不估计表达量、不做标准化或探针→基因映射。
- 空/`NA` 基因 ID 自动丢弃；重复基因 ID 默认按行求和（`duplicate_gene_policy=sum`，
  也可设为 `first`），在 `summary.gene_cleaning` 中记录数量。
- 样本匹配忽略大小写、首尾空白、BOM 以及空格/下划线/连字符/点差异；匹配不唯一的
  表达列会报错，未匹配样本保留在表达矩阵但写入 warnings 并在元数据/分组表中排除。
- 输入表达值必须为数值且无缺失；否则报错并说明缺失/非数值数量。
