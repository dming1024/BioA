---
name: geo_series_matrix_extract
version: 0.1.0
language: r
description: >-
  Deterministic preprocessing of a GEO series matrix file (.txt / .txt.gz):
  extracts the probe-by-sample expression table between
  !series_matrix_table_begin and !series_matrix_table_end, parses !Sample_*
  metadata, summarizes !Sample_characteristics_ch1 fields and value counts,
  and optionally builds a sample/group table from a chosen characteristics
  field or an external two-column annotation file.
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
    annotation:
      type: file
      format: profile:sample_group_table
      description: "Optional sample-to-group annotation table (CSV/TSV): either columns sample,group, or exactly two columns (sample id, group). Sample ids are matched to matrix columns (GSM) first, then to !Sample_title."
params:
  properties:
    group_field:
      type: string
      description: "Optional !Sample_characteristics_ch1 key to use as the group column (e.g. 'tissue' or 'stage'). Omit to only inspect fields; the skill will NOT guess a grouping field."
outputs:
  - artifact: counts
    kind: table
    path: outputs/expression_matrix.csv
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
        - group
        - warnings
dependencies:
  r_packages: [data.table, jsonlite]
validation:
  min_samples: 1
---

# geo_series_matrix_extract

GEO series matrix 的确定性预处理：拆出表达矩阵与样本元数据，汇总
`!Sample_characteristics_ch1` 字段，并按需生成 `sample,group` 分组表。

## 何时使用

- 用户手里的输入是 GEO `series matrix` 文件（例如
  `GSE62254_series_matrix.txt.gz`），需要先拆成「表达矩阵 + 分组表」，
  再交给 `explore_data` / `differential_expression` 等技能。
- 用户想先查看 GEO 样本元数据里有哪些 characteristics 字段、各字段取值与样本数。

## 必须澄清的问题

- `series_matrix`：series matrix 文件路径（项目目录中自动发现，或用户提供绝对路径）。
- `group_field`：从 `characteristics_fields` 摘要中让用户**自己选择**用于分组
  的字段，不要替用户猜分组字段；若 characteristics 里没有可用字段
  （例如只有常量或每样本唯一值），请用户提供两列的样本注释表作为 `annotation`
  输入（sample/group；样本 ID 可用 GSM 或 `!Sample_title`）。
- 本技能不改变表达值量纲，也不做归一化或探针→基因映射。

## 产出

- `counts`：`outputs/expression_matrix.csv` —— 第一列 `ID_REF`（探针/特征 ID），
  其余列为样本（矩阵表头中的 GSM 编号），可直接作为下游技能的 `counts` 输入。
- `sample_metadata`：`outputs/sample_metadata.csv` —— `sample,title,source_name`
  加上每个 characteristics 字段（列名做了合法化并在摘要里给出映射）。
- `characteristics_fields`：`outputs/characteristics_fields.csv` —— 每个字段的
  `field, column, n_samples, n_distinct, n_missing, values`（取值计数摘要）。
- `group`（可选）：`outputs/group_table.csv` —— `sample,group` 两列；仅当提供了
  `annotation` 或 `group_field` 时生成。`annotation` 与 `group_field` 同时提供时
  以 `annotation` 为准并给出警告。
- `extract_summary`：`outputs/extract_summary.json` —— 维度、字段摘要、表达值
  分布特征（是否全为整数/非负、min/max/median）以及 warnings。

## 结果解读

- 报告特征数 × 样本数、characteristics 字段数量与每个字段的取值个数/缺失数。
- 明确列出可用的分组候选字段；若未生成 `group`，说明还需要用户指定
  `group_field` 或提供 `annotation` 文件。
- 说明表达值推断提示（`expression.hint`）：若并非全为非负整数，则不是 counts，
  下游差异分析必须设置 `expression_type` 为非 counts（如 `logcpm`/`other`），
  并会被标记为 exploratory。
- 说明 warnings，例如分组只有一个取值、注释表有未匹配样本、通过 title 匹配样本等。

## 注意事项

- 只做格式解析与确定性校验，不估计表达量、不做标准化、不挑选分组字段。
- 输入表达表必须为数值且无 NA；否则报错并说明问题列/缺失数量。
- 矩阵列顺序与 `!Sample_geo_accession` 不一致但集合相同时，按矩阵列顺序重排元数据；
  集合不一致时直接报错，避免样本错配。
- 输出列为探针级（GEO series matrix 原样），需要基因符号时由后续步骤映射。
