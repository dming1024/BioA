# BioA v0.2.0 现有功能清单

## 交互与入口

- TUI（Textual）、经典 REPL（`--classic`）、单次消息（`-m`，`--json` 输出）、`--no-llm` 规则模式。
- 项目：`--new`、`--project`、`--data-root`、`--list-projects`、`--delete-project`、`--reset-project`、
  `--purge-results`、`--attach`、`--confirm`/`--cancel`。
- 运维：`--doctor`、`--init [--write-home-rprofile]`、`--install-r`、`--install-r-packages`、
  `--replay <run_id>`、`--skill-install <git-url> [--skill-ref] [--skill-force]`、`--version`。

## Agent 能力

- 意图识别与技能路由：LLM tool calling / JSON 规划 + 确定性规则降级。
- 参数抽取、缺失字段追问、任务上下文 readiness、用户确认执行。
- 项目级记忆（输入、参数、摘要、产物、上次运行），跨轮继承。
- 多轮可视化样式微调：10 主题、12 配色、背景/字体/字号/标签旋转/网格/尺寸/DPI/高亮基因。
- 结果解读：确定性模板 + LLM 解读，结果问答。
- 声明式 handoff：上游产物自动衔接下游技能。
- 自然语言数据适配计划（LLM 组合固定 ops，确定性再验证）。

## 数据输入能力

- 文件发现与角色匹配、分隔符/编码（UTF-8/GB18030/Big5/Shift-JIS/gzip）检测。
- preflight profile：counts_matrix、sample_group_table、de_result_table、gmt、
  series_matrix、expression_source、generic_table。
- 适配 ops：transcode_text、transpose_table、rename_columns、rename_first_column、
  select_columns、reorder_columns、drop_blank_rows、trim_values、rename_column_values、
  filter_rows、dedupe_first_column_sum、melt_group_indicator。
- 重复基因聚合（sum/max/mean）、缺失值填充（mean/median）、基因长度注释列剔除、
  基因 ID 类型识别（ensembl/symbol/entrez/mixed）、TCGA/GEO 元数据分组派生。
- 原始文件只读，适配副本写入 normalized 工作区并记录 provenance。

## 执行与运行时

- 27 个内置 R 技能：explore_data、expression_import、differential_expression、
  enrichment_analysis、gsea_prerank、visualize_de、deg_heatmap、gene_id_convert、
  normalize_expression、metadata_group_table、geo_download、geo_series_matrix_extract、
  tcga_download、survival_analysis、roc_analysis、wgcna_coexpression、sample_clustering、
  batch_correction、ppi_network_analysis、drug_response_correlation、
  maf_mutation_landscape、mutation_comparison、msi_score_calculation、crispr_screen_qc、
  sgrna_cut_efficiency、cnv_segment_comparison、methylation_dmr_analysis。
- 双轨环境：uv App + Mamba profile（bioa-base/transcriptomics/omics/singlecell），
  懒创建、spec hash、缺失包预检与自动补装、回退。
- 运行归档：只读输入副本、run.R/run_spec.json、日志、产物提升去重、run_manifest.json、
  provenance 记录、随机种子固定。

## 技能发现与安全

- 内置 + 社区技能目录发现；Git 安装社区技能并做契约校验，禁止覆盖内置技能。
- 数据目录路径白名单；运行时只执行契约声明的 entrypoint。

## 测试

- 37 个测试文件，覆盖技能契约、preflight/适配、TUI Pilot、环境管理、复现、可视化样式、
  skill 端到端等（详见 `TEST_BASELINE.md`）。
