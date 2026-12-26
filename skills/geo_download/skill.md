---
name: geo_download
version: 0.1.0
language: r
description: >-
  Download a GEO Series (GSE accession) dataset from NCBI GEO over HTTPS.
  Fetches the GSE series matrix file(s) and a download manifest, optionally
  supplementary files from suppl/ (processed files by default; raw archives,
  all files or none selectable) and the family SOFT metadata. The primary
  matrix is validated and saved as outputs/series_matrix.txt.gz, ready to be
  consumed by geo_series_matrix_extract.
triggers:
  - 下载geo
  - 下载 geo
  - geo下载
  - 下载gse
  - 下载 gse
  - gse下载
  - geo数据下载
  - 下载geo数据
  - 下载 geo 数据
  - 下载数据
  - download geo
  - download gse
  - geo download
  - gse download
  - fetch geo
  - fetch gse
  - 获取geo
  - 拉取geo
  - 下载 series matrix
  - 下载series_matrix
entrypoint:
  file: lib/analysis.R
  call: run_geo_download
inputs:
  required: []
  properties: {}
params:
  required: [accession]
  properties:
    accession:
      type: string
      pattern: '^[Gg][Ss][Ee][0-9]+$'
      description: "GEO Series accession (GSE + digits), e.g. GSE10072."
    supplementary:
      type: string
      enum: [processed, all, raw, none]
      default: processed
      description: >-
        Which files from the GSE suppl/ directory to download: processed
        (default; everything except *_RAW.tar and filelist.txt), all (also
        *_RAW.tar), raw (only *_RAW.tar), none (series matrix only).
    supplementary_pattern:
      type: string
      default: ""
      description: >-
        Optional case-insensitive regular expression applied to supplementary
        filenames (e.g. 'counts|tpm' or '\\.csv\\.gz$'); empty means no extra
        filtering.
    include_soft:
      type: boolean
      default: false
      description: >-
        Also download the SOFT family metadata file (<GSE>_family.soft.gz)
        as outputs/soft_metadata.soft.gz.
    max_file_mb:
      type: number
      default: 500
      description: >-
        Per-file download size cap in MiB; larger supplementary files are
        skipped with a warning, an oversized primary series matrix fails with
        a hint to raise the cap. 0 means unlimited.
    base_url:
      type: string
      default: "https://ftp.ncbi.nlm.nih.gov/geo/series"
      pattern: '^https?://.+'
      description: >-
        Base URL of the GEO series HTTP tree. Change only for a mirror or a
        local test server.
outputs:
  - artifact: series_matrix
    kind: other
    path: outputs/series_matrix.txt.gz
    schema:
      description: "Primary GEO series matrix (gzip), validated to contain !series_matrix_table_begin."
  - artifact: series_matrices
    kind: other
    path: outputs/series_matrix_files/
    multiple: true
    required: false
    schema:
      description: "All platform-specific series matrix files when the GSE has more than one."
  - artifact: supplementary
    kind: other
    path: outputs/supplementary/
    multiple: true
    required: false
    schema:
      description: "Downloaded supplementary files, selected by supplementary / supplementary_pattern."
  - artifact: soft_metadata
    kind: other
    path: outputs/soft_metadata.soft.gz
    required: false
    schema:
      description: "GEO family SOFT metadata, downloaded only when include_soft=true."
  - artifact: download_manifest
    kind: report
    path: outputs/download_manifest.json
    schema:
      required_keys:
        - accession
        - geo_bucket
        - source_base_url
        - series_matrix
        - matrix_files
        - supplementary
        - soft
        - skipped
        - warnings
        - total_bytes
        - downloaded_at
handoff:
  - skill: geo_series_matrix_extract
    when_outputs: [series_matrix]
    inputs:
      series_matrix: series_matrix
      counts: supplementary
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [jsonlite]
validation: {}
timeout_hint: 1800
---

# geo_download

按 GSE 编号从 NCBI GEO 下载数据，产出可直接交给 `geo_series_matrix_extract`
的 series matrix 文件，并按需下载补充文件与 SOFT 元数据。

## 何时使用

- 用户给出 `GSE` 编号并要求“下载 GEO 数据 / 下载 GSE 数据 / 拉取某个 GSE”。
- 用户需要获取某个 GSE 的 series matrix 或 supplementary 文件，而不是分析本地已有文件。
- 如果用户只是要求拆分/解析本地已有的 series matrix，应使用 `geo_series_matrix_extract`，不要用本技能。

## 必须澄清的问题

- `accession`：GEO Series 编号，格式为 `GSE` + 数字（例如 `GSE10072`）。只给 GSM/GPL 或
  不完整编号时请向用户确认对应的 GSE 编号。
- `supplementary`：是否下载补充文件。默认 `processed` 会下载 `suppl/` 下除
  `*_RAW.tar` 与 `filelist.txt` 之外的文件；如用户只要 series matrix，用 `none`；
  如用户明确需要原始 RAW 归档，用 `raw`（通常很大）；需要全部文件用 `all`。
- 用户提到某个具体补充文件名/关键词时，将关键词写入 `supplementary_pattern`（正则，
  忽略大小写），避免下载无关大文件。
- 用户要求 SOFT 元数据时设置 `include_soft=true`。
- 单个文件很大或用户要求下载 RAW.tar 时，先说明体积风险；必要时调整 `max_file_mb`
  （`0` 表示不限制）。

## 产出

- `series_matrix`：`outputs/series_matrix.txt.gz` —— 主 series matrix（若 GSE 有多个平台矩阵，
  取文件名排序第一个并复制到该路径），已校验包含 `!series_matrix_table_begin` 区块。
  这是下游 `geo_series_matrix_extract` 的 `series_matrix` 输入。
- `series_matrices`（可选）：`outputs/series_matrix_files/` —— 当 GSE 含多个
  `*_series_matrix.txt.gz` 时的全部矩阵文件（`multiple` 输出目录，每个文件单独登记产物）。
- `supplementary`（可选）：`outputs/supplementary/` —— 按 `supplementary` 范围与
  `supplementary_pattern` 过滤后下载的补充文件（`multiple` 输出目录）。
- `soft_metadata`（可选）：`outputs/soft_metadata.soft.gz` —— 仅当 `include_soft=true`
  且 GEO 提供 `<GSE>_family.soft.gz` 时生成。
- `download_manifest`：`outputs/download_manifest.json` —— 记录 accession、GEO 目录分桶、
  源 URL、主矩阵原始文件名/大小/MD5、全部矩阵与补充文件清单、SOFT 状态、因大小上限或
  下载失败而跳过的文件（`skipped`）、警告（`warnings`）、总字节数与下载时间。

## 结果解读

- 报告下载的 GSE 编号、series matrix 原始文件名与大小（及是否含多个平台矩阵）。
- 汇总补充文件数量与总大小；明确列出 `supplementary.scope`、`supplementary_pattern`，
  以及因超过 `max_file_mb` 或下载失败而跳过的文件（若有）。
- 若有 `warnings` 必须逐条说明（例如无 suppl 目录、没有匹配的补充文件、SOFT 不可用、
  跳过超大文件）。
- 后续建议：对 `series_matrix` 执行 `geo_series_matrix_extract` 拆分表达矩阵与样本元数据；
  若补充文件包含 counts/TPM 等矩阵，也可直接作为后续分析输入（需要用户指定文件与格式）。

## 注意事项

- 仅做下载、完整性校验与清单记录；不做拆分、归一化、探针映射或统计分析。
- 默认不下载 `*_RAW.tar`（原始芯片/测序归档通常数百 MB 至数 GB）与 `filelist.txt`；
  `raw` / `all` 会包含 RAW 归档，仍受 `max_file_mb` 约束。
- 下载失败或主矩阵无效会直接报错；单个补充文件失败会记录到 `skipped` 与 `warnings`，
  不中断已完成的主矩阵下载。
- 网络访问 NCBI GEO HTTPS 目录；`base_url` 仅用于镜像或本地测试。
