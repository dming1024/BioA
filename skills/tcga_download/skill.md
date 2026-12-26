---
name: tcga_download
version: 0.1.0
language: r
description: >-
  Download TCGA expression quantification files and their sample metadata from
  the NCI GDC API over HTTPS. Queries open-access Gene Expression
  Quantification files for a TCGA project (e.g. TCGA-LUAD), optionally filters
  by workflow and sample type, downloads each file as a per-sample TSV named by
  TCGA sample barcode, records checksums in a manifest, and hands the directory
  off to expression_import for matrix construction, grouping and differential
  expression.
triggers:
  - 下载tcga
  - 下载 tcga
  - tcga下载
  - tcga 下载
  - tcga数据下载
  - tcga 数据下载
  - tcga表达数据下载
  - 下载tcga数据
  - 下载 tcga 数据
  - 下载tcga表达
  - 下载 tcga 表达
  - tcga download
  - download tcga
  - fetch tcga
  - gdc download
  - 下载gdc
  - 下载 gdc
entrypoint:
  file: lib/analysis.R
  call: run_tcga_download
inputs:
  required: []
  properties: {}
params:
  required: [project]
  properties:
    project:
      type: string
      pattern: '^[Tt][Cc][Gg][Aa]-[A-Za-z0-9]+$'
      description: "TCGA project ID from GDC, e.g. TCGA-LUAD, TCGA-BRCA, TCGA-STAD."
    workflow:
      type: string
      enum: [STAR - Counts, HTSeq - Counts, HTSeq - FPKM, HTSeq - FPKM-UQ]
      default: "STAR - Counts"
      description: "GDC expression quantification workflow; STAR - Counts is recommended for bulk RNA-seq DE."
    sample_types:
      type: string
      default: ""
      description: "Optional comma-separated GDC sample_type filter, e.g. 'Primary Tumor,Solid Tissue Normal'; empty selects all."
    max_files:
      type: integer
      default: 0
      description: "Maximum number of expression files to download (0 = all matched files)."
    max_file_mb:
      type: number
      default: 500
      description: "Per-file download size cap in MiB; larger files are skipped with a warning (0 = unlimited)."
    max_total_mb:
      type: number
      default: 0
      description: "Total download size cap in MiB (0 = unlimited); files exceeding the cap are skipped with a warning."
    workers:
      type: integer
      default: 8
      description: "Concurrent download workers (default 8; 1 = sequential). GDC per-file downloads are slow, so parallelism cuts whole-project download time substantially."
    base_url:
      type: string
      default: "https://api.gdc.cancer.gov"
      pattern: '^https?://.+'
      description: "GDC API base URL; change only for a mirror or a local test server."
outputs:
  - artifact: expression_files
    kind: other
    path: outputs/expression_files/
    multiple: true
    schema:
      description: "Per-sample expression files named <TCGA sample barcode>.tsv(.gz), ready for expression_import."
  - artifact: sample_metadata
    kind: table
    path: outputs/sample_metadata.csv
    schema:
      columns:
        - file_id
        - original_file_name
        - sample_barcode
        - patient_barcode
        - sample_type
        - sample_type_group
        - path
  - artifact: download_manifest
    kind: report
    path: outputs/download_manifest.json
    schema:
      required_keys:
        - project
        - workflow
        - base_url
        - filters
        - total_files_reported
        - downloaded_count
        - files
        - skipped
        - warnings
        - total_bytes
        - downloaded_at
handoff:
  - skill: expression_import
    when_outputs: [expression_files]
    inputs:
      source: expression_files
environment:
  profile: bioa-base
  r_version: ">=4.3"
  auto_create: true

dependencies:
  r_packages: [jsonlite]
validation: {}
timeout_hint: 3600
---

# tcga_download

按 TCGA 项目编号（如 `TCGA-LUAD`）从 NCI GDC API 下载开放访问的表达定量文件
（默认 `STAR - Counts` 的 `Gene Expression Quantification`），每个样本保存为以
TCGA barcode 命名的独立表达文件，并生成 `sample_metadata.csv` 与下载清单。
执行成功后通过 handoff 续接 `expression_import`，自动合并为表达矩阵并按 TCGA
样本类型（Tumor/Normal）生成分组表。

## 何时使用

- 用户要求“下载 TCGA 数据 / 下载 TCGA-LUAD 的表达数据 / 从 GDC 下载 TCGA 表达矩阵”。
- 用户需要某个 TCGA 项目的各样本表达定量文件与样本元数据，而不是分析本地已有文件。
- 如果用户只是要求导入/合并本地已有的 TCGA 矩阵或逐样本文件，应使用 `expression_import`。

## 必须澄清的问题

- `project`：TCGA 项目 ID，格式 `TCGA-` + 癌种缩写（例如 `TCGA-LUAD`、`TCGA-BRCA`、
  `TCGA-STAD`）。用户只给癌种名称时，先确认对应的 TCGA 项目 ID。
- `workflow`：默认 `STAR - Counts`（推荐用于差异表达）；如用户明确要求 FPKM/FPKM-UQ
  或旧流程 HTSeq，再按需修改。
- `sample_types`：可选；用户说只要肿瘤或只要正常样本时，填写 GDC `sample_type`
  名称（逗号分隔，如 `Primary Tumor,Solid Tissue Normal`）。
- `max_files` / `max_total_mb`：TCGA 全项目通常有数百个样本文件（每个数 MB）；若用户
  只想先试用或网络/磁盘有限，建议设置 `max_files` 或 `max_total_mb`。
- 用户只想要某个项目的一小部分时，提醒其可通过 `max_files` 控制；默认 `0` 表示全部。

## 产出

- `expression_files`：`outputs/expression_files/<TCGA sample barcode>.tsv`（原始文件为
  `.gz` 时为 `.tsv.gz`）—— 每个样本一个 GDC 表达文件，文件名即样本 barcode，供
  `expression_import` 自动合并并推导 Tumor/Normal 分组。
- `sample_metadata`：`outputs/sample_metadata.csv` —— `file_id, original_file_name,
  sample_barcode, patient_barcode, sample_type, sample_type_group, path`。
- `download_manifest`：`outputs/download_manifest.json` —— 项目/工作流/过滤条件、API
  报告的文件数、下载成功与跳过的文件、MD5 校验、警告、总字节数与下载时间。

## 结果解读

- 报告项目与工作流、API 返回的总文件数、成功下载数量与总大小。
- 报告样本类型分布（如 Primary Tumor / Solid Tissue Normal，或 Tumor/Normal 汇总）。
- 若有跳过或失败文件（大小上限、MD5 校验失败、下载失败、`max_files`/`max_total_mb`
  限制），逐条说明 warnings/skipped。
- 后续建议：确认 `expression_import` 续接方案，将逐样本文件合并为表达矩阵并生成分组表，
  再进入差异表达分析。

## 注意事项

- 仅查询开放访问（`access=open`）的 GDC `Gene Expression Quantification` 文件；不下载
  controlled-access BAM/FASTQ 或原始测序数据。
- 默认下载整个项目所有匹配样本，数据量可能较大（数百个文件、数 GB）；可用
  `max_files` / `max_total_mb` / `sample_types` 限制范围。
- 默认使用 `workers=8` 并发下载并在 stderr 输出进度（已完成/总数、MiB、复用缓存数与预计剩余时间）；
  任务被中断后重新运行会校验历史运行中已完整下载的文件并复用（manifest 中记录 `reused_count`）。
- 只做下载、命名、MD5 校验、样本元数据与清单记录；不做合并、标准化或统计分析。
- 使用 GDC REST API：`/projects/{project}`、`/files`、`/data/{file_id}`；`base_url`
  仅用于镜像或本地测试。
