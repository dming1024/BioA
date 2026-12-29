# BioA 开发变更记录

本文档汇总 BioA 近期迭代（弹性可视化、环境配置/部署、路线图演进）的变更内容。
相关文档：
- `docs/DEPLOYMENT.md`：Conda/Docker/懒加载部署策略审阅与实现
- `docs/ROADMAP_STATUS.md`：演进路线图逐项状态
- `README.md`：用户使用说明

依据：`reviewer_bioA_test_1222.md`（v1.0 草稿）及《BioA 极致化演进路线图》

## 1. 技能契约与可视化参数

所有生成图片的技能均已通过 `skill.md` 的 `params.style` 暴露统一样式参数：

| 字段 | 类型/取值 | 默认 | 说明 |
|---|---|---|---|
| `theme` | `classic` / `minimal` / `nature` / `lancet` / `cell` / `dark` / `nejm` / `jama` / `aaas` / `jco` | `classic` | 主题预设 |
| `palette` | `npg` / `lancet` / `nejm` / `jama` / `aaas` / `jco` / `okabe_ito` / `viridis` / `heat` / `set1` / `pastel` / `custom_blue_red` | `npg` | 配色方案 |
| `background` | `white` / `transparent` / `dark` | `white` | 图片背景（dark 主题自动使用深色背景） |
| `font_family` | `sans` / `serif` | `sans` | 字体族（衬线/无衬线） |
| `font_size` | 整数 8–36 | `15` | 主题基础字号 |
| `label_size` | 数值 1–12 | `3` | 数据标签/基因标注字号 |
| `label_rotation` | 布尔 | `false` | x 轴/热图列标签旋转 45° |
| `show_grid` | 布尔 | `false` | 显示主网格线 |
| `width` / `height` | 英寸 2–30 | `6` / `6` | 图片尺寸 |
| `dpi` | 整数 72–1200 | `300` | 输出分辨率 |

`visualize_de` 与 `differential_expression` 额外支持顶层 `highlight_genes`（逗号分隔），
用于在条形图/火山图中标注指定基因；`visualize_de` 会把不在 top N 中的被标注基因也纳入
绘图，但不改变统计分析结果。

已更新的 21 个绘图技能：

- `visualize_de`
- `differential_expression`
- `explore_data`
- `deg_heatmap`
- `sample_clustering`
- `normalize_expression`
- `batch_correction`
- `enrichment_analysis`
- `gsea_prerank`
- `survival_analysis`
- `roc_analysis`
- `ppi_network_analysis`
- `maf_mutation_landscape`
- `cnv_segment_comparison`
- `drug_response_correlation`
- `msi_score_calculation`
- `mutation_comparison`
- `methylation_dmr_analysis`
- `crispr_screen_qc`
- `sgrna_cut_efficiency`
- `wgcna_coexpression`

## 2. 绘图引擎与元数据反馈

- `bioa/execution/plot_style.R`
  - 统一主题注册与样式解析：`bioa_style_from_params` / `bioa_theme_from_params` /
    `bioa_save_from_params` / `bioa_open_device_from_params`。
  - 支持白底、透明底、深色底，支持 sans/serif 字体，支持 12 套配色。
  - `bioa_finalize_outputs` 在绘图技能执行后：
    - 向技能原有 summary JSON 注入 `style`、`figures`、`highlight_genes`；
    - 生成 `metadata.json`（格式 `bioa.visual_metadata/v1`），内容包括：
      `style`、`figures`、`highlight_genes`、`analysis_summary`。
- `bioa/execution/service.py`
  - 将 `metadata.json` 作为伴随文件复制到项目结果目录
    `<data_root>/BioA_results/<skill>/metadata.json`；
  - 在多轮重跑产生版本化图片时，将 `metadata.json.figures.file` 重映射为最新
    提升后的图片文件名。
- `bioa/skills/contract.py` / `bioa/agent/tooling.py`
  - 参数契约支持嵌套 `object` 参数（`properties`、递归校验、默认值填充）；
  - LLM 工具 schema 自动暴露嵌套 `style` 对象。
- `bioa/agent/style.py` / `rules.py` / `planner.py` / `project_chat.py` / `interpret.py`
  - 规则模式与 LLM 模式均支持中英文风格指令解析与多轮样式合并；
  - 相对调整（“字体大一点/太小了”）以上一轮样式为基准；
  - 支持取消高亮、跨轮继承样式、记录 `last_run_id` 与 `latest_run:<skill>`。

## 3. 自动化测试体系

### 3.1 用例库

`tests/cases_user_requests.json`：共 30 个用例

- 15 个基础分析用例：覆盖 `explore_data`、`differential_expression`（edgeR/limma）、
  `enrichment_analysis`、`gsea_prerank`、`deg_heatmap`、`sample_clustering`、
  `normalize_expression`、`batch_correction`、`survival_analysis`、`roc_analysis`、
  `ppi_network_analysis`、`maf_mutation_landscape`、`cnv_segment_comparison`、
  `drug_response_correlation`。
- 10 个单轮可视化定制用例：覆盖 Cell/dark/minimal/Nature 主题，
  viridis/pastel/custom_blue_red/set1/heat 配色，透明背景、字体、标签旋转、网格、
  尺寸、基因高亮等。
- 5 个多轮优化用例：主题切换、配色切换、字体相对放大、标签旋转、背景切换、
  高亮添加与取消、跨轮参数与样式继承。

每个用例包含：`id`、`natural_language_request`、`expected_skill_hint`、
`visual_constraints`，以及自动化断言字段 `fixture`、`expected_artifacts`、
`expected_style`、`expected_highlight_genes`（多轮用例另有 `turns`）。

### 3.2 批处理执行器

`tests/run_batch_tests.py`

- 为每个用例创建隔离的项目与数据目录（夹具覆盖 8 类数据）；
- 通过 subprocess 调用真实 BioA CLI：`python -m bioa -p ... --data-root ... -m ... --json --no-llm`；
- 自动确认待执行提案，按 `turns` 顺序执行多轮对话；
- 验证：
  - CLI 退出码与执行状态；
  - 路由技能与预期产物；
  - 图片存在且为有效 PNG；
  - `metadata.json` 存在并包含 `style`/`figures`/`highlight_genes`/`analysis_summary`；
  - `expected_style`、`expected_highlight_genes` 与元数据一致；
  - 两次独立运行统计表哈希与样式一致（可复现性）。
- 生成报告：`tests/report_final.md`。

运行方式：

```bash
.venv/bin/python tests/run_batch_tests.py
```

## 4. 本轮批处理结果

- 30/30 用例通过，成功率 100.0%；
- 基础分析 15/15，可视化/多轮 15/15，多轮对话 5/5；
- 覆盖主题：classic / minimal / nature / cell / dark 等；
- 覆盖配色：npg / lancet / viridis / pastel / set1 / heat / custom_blue_red 等；
- 可复现性抽查（`basic_02_de_edger`、`viz_03_pastel_highlight`）：统计表哈希一致、样式一致。

## 5. 已知边界

- 批处理默认使用规则模式（`--no-llm`）以保证离线可复现；LLM 路径已有单独的
  scripted-provider 单元测试。
- 复杂语义规则（如“用红色标记 p 值小于 0.01 的基因”）目前映射为已支持的
  `palette`/`highlight_genes` 等显式能力，暂不生成任意临时的阈值着色代码，
  以保持“分析/绘图逻辑全部位于预置技能内”的约束。
- 多轮样式微调通过确定性重跑技能实现，分析表结果一致，图表按新样式重新生成；
  `metadata.json` 作为伴随文件落盘，不加入契约产物列表以保持既有产物契约兼容。

## 6. 环境配置与部署增强

### 6.1 无 R 运行时处理
- 新增 `bioa/execution/r_runtime.py`：
  - 检测 `Rscript` 与版本、识别系统类型（Debian/Ubuntu、RHEL 系、Alpine、macOS、Windows）
    并生成对应安装命令；
  - `BioA --install-r [--dry-run]` 可通过系统包管理器安装 R 及常用编译依赖；
  - `BioA --doctor` 找不到 R 时输出完整安装指引；方案卡片和执行错误也会返回可操作提示；
  - 聊天中询问“安装 R / 没有 R”返回平台对应的安装步骤。
- `install.sh` 安装结束会检测 R 并打印指引。

### 6.2 Conda 后端与国内镜像
- `bioa/execution/r_packages.py`：
  - 新增 `CONDA_PACKAGE_MAP` 与 Conda 环境检测（`CONDA_PREFIX`/`BIOA_CONDA_PREFIX`/
    `BIOA_CONDA_ENV`/`BIOA_CONDA_MANAGER`）；
  - 安装 R 包时若运行在 Conda 环境（或 `BIOA_PKG_BACKEND=conda`）优先使用
    conda-forge/bioconda，失败自动回退 CRAN/Bioconductor；
  - CRAN 镜像列表新增阿里云，保留 `BIOA_CRAN_MIRROR` 覆盖；
  - 新增 `BioA --install-r-packages` 一次安装技能声明的必需 R 包。
- `install.sh --conda`：使用 mamba/micromamba/conda 创建隔离环境（Python 3.11 + R ≥4.3），
  安装 BioA 与 R 包，并生成 `~/.local/bin/BioA` 包装脚本；默认 `./install.sh` 仍使用 uv + `.venv`。
- 新增 `Dockerfile` / `.dockerignore`：Miniforge 基础镜像，预装 Python/R/常用 R 包，
  `BIOA_DATA_DIR=/data/bioa`，挂载 `/data` 作为项目数据目录。
- 新增配置：`BIOA_PKG_BACKEND=auto|conda|rscript`、`BIOA_AUTO_INSTALL_R_PACKAGES`、
  `BIOA_COMMUNITY_SKILLS_DIR`。

### 6.3 懒加载依赖管理增强
- `bioa/agent/project_chat.py`：
  - 生成方案时预检技能契约 `dependencies.r_packages`，缺失包写入 `proposal.missing_r_packages`
    与 `warnings`；
  - 用户确认执行后先自动安装缺失包（Conda 优先/回退 R），失败则中止并返回安装报告；
  - 保留执行失败后从 R 报错提取缺失包并重试的兜底机制；
  - `BIOA_AUTO_INSTALL_R_PACKAGES=false` 可关闭自动补包。

## 7. 演进路线图迭代（M1-M4）

### 7.1 M1 输入泛化与首次体验
- `expression_import`：
  - 重复基因聚合新增 `max`/`mean`（完整取值 `sum|mean|max|first`）；
  - 逐样本缺失值填充新增 `mean`/`median` 行填充（完整取值 `zero|mean|median|intersection|error`）；
  - 数值注释列自动识别新增 `gene_length`/`effective_length`/`exon_length`/`cds_length`/
    `genomic_length` 等，兼容带基因长度注释的 TPM 矩阵；
  - 摘要新增 `gene_cleaning.gene_id_type`（ensembl/symbol/entrez/mixed），识别到 Ensembl ID
    时提示使用 `gene_id_convert`。
- 新增 `bioa/onboarding.py` 与 `BioA --init [--write-home-rprofile]`：
  - 检测 Python/R/Conda/必需 R 包；
  - 生成 `<data_dir>/config/Rprofile`（清华 CRAN/Bioconductor 镜像与备选镜像注释）；
  - 生成 `<data_dir>/config/setup_conda_env.sh` 建议脚本；
  - 缺失时从 `.env.example` 创建 `.env`；
  - 默认不修改家目录，`--write-home-rprofile` 使用受管标记块幂等写入 `~/.Rprofile`。

### 7.2 M2 可视化多轮简化
- `bioa/agent/style.py` / `project_chat.py`：
  - 新增“太乱/拥挤/标签重叠/复杂”意图识别：自动隐藏网格、旋转标签；
  - `visualize_de` 将 `top_n` 收敛至最多 10；多个高亮基因收敛为 1 个；
  - 确认“红蓝配色”映射为 `custom_blue_red`。

### 7.3 M3 社区技能市场
- 新增 `bioa/skills/installer.py` 与 `BioA --skill-install <git-url> [--skill-ref REF] [--skill-force]`：
  - git clone 后扫描并校验 `skill.md` 契约；
  - 安装到 `settings.community_skills_dir`（默认 `data/community_skills/`）；
  - 禁止覆盖内置技能；同名社区技能需 `--skill-force` 才更新；
  - `bioa/skills/registry.py` 的 `discover()` 支持 `extra_dirs`，项目聊天与 CLI 自动加载社区技能。

### 7.4 M4 可复现性与复现回放
- `bioa/execution/service.py`：
  - 每次运行生成 `run_manifest_<run_id>.json`（项目结果目录与 `_runs/<run_id>/run_manifest.json`），
    记录输入哈希、参数、技能版本、Python/R 版本、平台、随机种子、产物哈希、退出码与耗时；
  - ProvenanceRecord `skill_run` payload 增加 `manifest_path`。
- 新增 `bioa/execution/replay.py` 与 `BioA --replay <run_id> [--json]`：
  - 优先使用归档 run workspace 的输入副本并校验 SHA-256（原数据目录后续被修改也可复现）；
  - 复用原参数重跑技能，逐产物比较 SHA-256 并输出匹配/不一致报告。
- `bioa/execution/runner.py`：
  - 默认设置 `BIOA_RANDOM_SEED=1` 并在 R glue 中 `set.seed()`；
  - 复制到 run workspace 的输入文件设为只读（0444）。

## 8. 新增/更新测试

- `tests/test_visualization_style.py`：嵌套 style 契约、解析、扩展主题/配色/背景/字体、
  metadata.json、多轮服务流、杂乱图简化、红蓝配色。
- `tests/test_r_runtime.py`：R 缺失引导、安装命令平台映射、`--install-r` dry-run/执行/失败、
  runner 与聊天缺失 R 错误处理。
- `tests/test_r_packages.py`：新增 Conda 包映射/环境检测/Conda 优先安装/回退 R、
  执行前缺包预检与自动安装。
- `tests/test_env_config.py`：配置项、`install.sh --conda` 语法/帮助、Dockerfile/.dockerignore。
- `tests/test_input_profiler_upgrades.py`：TPM+gene_length、Ensembl 识别、max/mean 聚合、
  mean/median 缺失填充。
- `tests/test_onboarding_market.py`：`--init`、`~/.Rprofile` 受管块、社区技能 Git 安装/
  执行/重名拒绝/强制更新、CLI 参数。
- `tests/test_reproducibility_replay.py`：run_manifest 字段、归档输入只读、数据修改后 replay
  仍保持产物哈希一致、`--replay` 参数。
- 批处理回归：`tests/cases_user_requests.json` 30 例 + `tests/run_batch_tests.py`，
  最近一次 30/30 通过（见 `tests/report_final.md`）。

## 9. 已知边界与后续项

- TUI 独立的“一键安装”弹窗未单独实现，当前复用方案审批卡片展示缺失包并确认后安装。
- Conda 后端真实安装路径未在本开发机执行（本机未安装 conda/mamba，仅通过单元测试与 dry-run 覆盖）。
- Docker 镜像 `Dockerfile` 已提供并做静态检查，未在本轮执行完整镜像构建。
- 单细胞 scanpy 插件、一致性聚类、SRA/PDB 直连、内核级文件系统沙箱为后续规划项
  （见 `docs/ROADMAP_STATUS.md`）。

## 10. 双轨分析环境管理（uv App + Mamba Profile）

- 新增 `bioa/execution/env_manager.py`：
  - 4 个 profile：`bioa-base`、`bioa-transcriptomics`、`bioa-omics`、`bioa-singlecell`；
  - `EnvManager.resolve()`：优先已有 profile 环境；`auto` 模式复用已满足依赖的系统 R；
    否则确认后按需创建/补装；
  - `EnvManager.ensure_env()`：文件锁、`mamba create/install -p <prefix>`、
    包校验、CRAN/Bioconductor 回落、失败回退 legacy、生成 `.bioa_env.json`；
  - 环境路径由 `BIOA_ENV_ROOT` 配置（默认 `<BioA>/envs/`）。
- `bioa/skills/contract.py`：新增可选 `environment` 字段（`profile` / `r_version` /
  `auto_create` / 额外 `r_packages` / `conda_packages` / `python_packages`）解析与校验。
- 27 个内置 `skill.md` 补充 `environment.profile`；同时修复缺失依赖声明：
  - `gsea_prerank` 补 `fgsea`、`org.Hs.eg.db`、`GO.db`、`AnnotationDbi`；
  - `enrichment_analysis` 补 `org.Hs.eg.db`、`GO.db`、`AnnotationDbi`；
  - `differential_expression` 可选包补 `ggrepel`。
- `bioa/execution/r_packages.py`：Conda 映射新增 `fgsea -> bioconductor-fgsea`、
  `Seurat -> r-seurat`。
- `bioa/agent/project_chat.py`：生成方案时调用 `EnvManager.resolve()`，若 profile
  尚未就绪在 warnings 中说明“确认后自动创建/补装，可取消”；确认执行时调用
  `ensure_env()` 并记录 note / 错误。
- `bioa/execution/runner.py` & `service.py`：支持解析后的 `rscript` 与额外环境变量；
  `run_manifest.json` 与 ProvenanceRecord 增加 `environment` 元数据。
- `bioa/execution/replay.py`：复现时按原 manifest 环境 profile 解析/懒创建环境。
- `bioa/cli.py --doctor`：新增“分析环境”检查行（backend/manager/env_root/profiles）。
- 新增 `tests/test_env_manager.py`（10 项）覆盖 profile 解析、legacy 回退、已有环境复用、
  懒创建、缺包补装、失败原因、聊天提案警告与确认后创建、doctor 展示。

## 11. BioA v1.0 路线图 Phase 0–7 与对话主流程集成（2026-12-22）

依据：`reviewer_bioA_roadmap_1222.md`。

### 11.1 Phase 0：审计与规范基线

- 新增 `docs/AUDIT_REPORT.md`、`CURRENT_ARCHITECTURE.md`、`MODULE_DEPENDENCY_MAP.md`、
  `EXISTING_FEATURES.md`、`REFACTORING_GAP_ANALYSIS.md`、`TEST_BASELINE.md`。
- 新增规范文档：`docs/ARCHITECTURE.md`、`DATA_STANDARD.md`、`SKILL_SPECIFICATION.md`、
  `DEVELOPMENT_BACKLOG.md`。
- 基线测试：344 passed / 7 failed（DESeq2 离散度拟合退化，Phase 3 已修复）。

### 11.2 Phase 1：数据标准化与适配引擎（`bioa/data/`）

- `profiles.py`：8 个标准 Data Profile（counts_matrix / expression_matrix /
  sample_metadata / de_result / gene_list / survival_data / clinical_table /
  enrichment_result）+ 兼容旧 profile 别名。
- `dataset_spec.py`：`DatasetSpec` + 字段认知状态（user_provided / system_inferred /
  user_confirmed / undetermined）、关键字段确认门控。
- `table_io.py`：CSV / TSV / TXT(.gz) / XLSX（stdlib XML 解析，无新增依赖）。
- `profiler.py`：确定性数据画像（方向、样本列、基因 ID 类型、缺失/重复、表达尺度证据）。
- `adapter.py`：`inspect/propose/transform/validate/materialize`，只读原文件，输出
  `*.adaptation.json` 操作记录；禁止静默改变表达尺度或分组。
- `validator.py`、`interview.py`（DataInterviewer：分组、尺度、方法兼容性）。
- `bioa/agent/dataset_flow.py` + `project_chat.py`：DataInterviewer 全量接入对话主流程——
  提案前构建并持久化 DatasetSpec（`workspaces/<project>/datasets/<dataset_id>.json`），
  尺度歧义/方法兼容性问题进入 pending 访谈状态，下一轮自动解析回答、写回任务参数并
  恢复提案；提案文本与 payload 展示 `dataset_spec` 摘要。

### 11.3 Phase 2：技能契约与执行引擎

- `skills/contract.py`：新增可选 `preconditions`、`scientific_constraints`、`tier`、`species`。
- 新增 `bioa/skills/base.py`（BaseSkill / SkillResult / SkillContext / DeclarativeSkill /
  科学约束与前置条件检查）与 `bioa/skills/executor.py`（SkillExecutor 生命周期状态机）。
- 27 个内置技能全部通过新契约校验。

### 11.4 Phase 3：Scientific QC、Benchmark 与可靠性修复

- 新增 `bioa/validation/`：Pre/Post-analysis QC（BLOCKER/WARNING/INFO 分级）。
- 新增 `bioa/benchmark/` 与 `benchmarks/differential_expression/` 8 个标准案例
  （standard_counts / low_sample_size / missing_values / duplicate_genes / non_counts /
  batch_confounded / paired_design / invalid_metadata）及 8 项指标。
- CLI：`BioA --benchmark [CASE ...] [--benchmark-run-skills] [--benchmark-out FILE]`、
  `BioA --inspect-data FILE ...`。
- 修复 `skills/differential_expression/lib/analysis.R` DESeq2 离散度拟合退化：按官方建议
  回退 gene-wise dispersion（`estimateDispersionsGeneEst` / `dispGeneEst`）继续
  `nbinomWaldTest`，结果 warnings 记录该回退；基线 7 个失败测试全部转绿。

### 11.5 Phase 4：AnalysisResult 与 Artifact 管理（`bioa/results/`）

- `models.py`：`AnalysisResult`、`ArtifactRecord`、`ArtifactType`。
- `artifact_store.py`：结果索引、按 Result ID 读取、lineage、缩略校验。
- `provenance.py`：统一 provenance（输入/输出哈希、技能版本、软件环境、LLM、适配记录、
  上游 Result ID 等）。
- `execution/service.py`：每次执行额外写入 `dataset_spec.json`、保存 AnalysisResult 到
  ArtifactStore、ProvenanceRecord 增加 `result_id`/`dataset_id`；project_chat 记录
  `latest_result_id:<skill>`。

### 11.6 Phase 5：Presentation & Visualization Engine（`bioa/presentation/`）

- `style.py`：StyleSpec + 10 主题预设 + 12 配色；`svg.py`：stdlib SVG 原语。
- `renderer_registry.py` + 10 个零依赖 SVG Renderer（volcano / heatmap / ma_plot / pca /
  boxplot / survival_plot / roc_plot / enrichment_plot / gsea_plot / network_plot）。
- `figure_manager.py`：样式重渲染不重跑统计、多 Panel 组合与 A/B/C 标注。
- `result_interpreter.py`（只引用结果既有数字）、`report_builder.py`
  （Markdown/HTML，10 个标准章节，图片内嵌/引用）。

### 11.7 Phase 6：编排与用户体验（`bioa/core/`）

- `errors.py`：11 类统一错误 + retry policy；`schemas.py`：TaskIntent / AnalysisPlan；
  `state.py`：TaskState 状态机；`clarification.py`：ClarificationManager；
  `context.py`：五层 ContextManager 与指代消解；`plan_card.py`：Analysis Plan Card
  （已接入提案展示）；`orchestrator.py`：流水线阶段与 LLM intent 校验。

### 11.8 Phase 7：Workflow Engine 与对话集成（`bioa/core/workflow.py`）

- `WorkflowPlan` / `WorkflowStep` / `WorkflowEngine`：DAG 校验、依赖顺序执行、失败传播、
  条件跳过、异常隔离、checkpoint、断点续跑、取消与部分结果保留；`bulk_rnaseq_workflow()` 模板。
- 对话主流程接入：识别“完整流程/工作流/workflow/pipeline”等请求 → 基于主技能提案构建
  bulk RNA-seq 工作流（explore_data → differential_expression → enrichment_analysis /
  gsea_prerank / visualize_de）→ Workflow Plan Card 审批 → 确认后逐步调用
  `execute_and_record`（`@step_id:artifact` 自动衔接上游产物，逐步写入 AnalysisResult/
  记忆/产物，记录 `upstream_result_ids` 与 `workflow_run` provenance）→ 失败停止下游并
  保留已完成步骤 → 支持“继续工作流”从 checkpoint 续跑（跳过已成功步骤）与取消。

### 11.9 新增测试与全量回归

- 新增：`test_data_layer.py`(17)、`test_skill_engine.py`(7)、`test_scientific_qc.py`(6)、
  `test_results_phase4.py`(2)、`test_presentation_phase5.py`(7)、
  `test_core_orchestration.py`(7)、`test_workflow_engine.py`(7)、`test_cli_phase3.py`(3)、
  `test_chat_integrations.py`(5)。
- 全量回归：`.venv/bin/python -m pytest -q` → **412 passed**（约 10.5 分钟，含真实 R 执行）。
- 提交：`10a336b feat: implement BioA v1.0 roadmap infrastructure and chat integration`
  （已推送 `main` 与 `feat/bioa-v1-roadmap-integration`）。

### 11.10 仍待后续

- TaskStateMachine 尚未全量替换 `project_chat` 内部 task.state 字符串。
- PNG/PDF/TIFF 导出依赖外部转换器；DOCX/PDF 报告后端未实现。
- Scientific QC BLOCKER 尚未在对话提案流中强制拦截（当前写入结果验证字段）。
- Tier-2/3 技能 benchmark 案例、CI 自动运行 pytest/benchmark、内核级沙箱为后续项。

### 11.11 Phase 5 质量路线图与官方 v1.1 盲测修复（2026-12-23/24）

- 官方 `BioA_Blind_Test_Inputs_v1.1` 15 个对话场景盲测：4 PASS / 8 PARTIAL_PASS / 3 FAIL，
  证据冻结于 `qa/official_v1_1/`（tree SHA-256 `5c1bf29d…`，543 文件）。
- 修复 DEF-001：`bioa/agent/grounding.py` 中文条件断言正则过宽（`分组表/分组均衡/完全混杂（fully confounded）`
  等被误判为未落地分组名，18/74 轮回答被模板替换）——改为仅匹配显式“分组为/是/:/= …”断言，
  停止于括号、过滤通用中文词。
- 修复 DEF-002：`bioa/agent/project_chat.py::_apply_post_hoc_threshold_policy`——已有结果后修改
  `padj_cutoff`/`lfc_cutoff` 时强制 `inference_type=exploratory`，写入警告、
  `post_hoc_threshold.threshold_selected_post_hoc=true`、snapshot extra、执行 provenance 与
  解读文本（`bioa/execution/service.py` 新增 `provenance_extra`）。
- 修复 DEF-003：`_persist_proposal_plan` 将 agent/system inferred 值（如非 counts 强制的
  `inference_type=exploratory`）写入 snapshot `derived_params`，confirm 时覆盖恢复，解决
  C011 类审批快照 params/steps 漂移死循环。
- 修复 DEF-004：多 direction 步骤（up/down 富集）确认时由 `_execute_direction_steps` 逐步执行
  并合并 `result_ids`/`contrast_result_ids`/artifacts/assistant 文本，`record_plan_results`
  正确映射各方向 result ID。
- 修复 DEF-005：planner 规则冲突仅在上游 RNA 请求且未提及已有差异结果时保留 LLM 的
  `differential_expression`，避免“通路”关键词抢占。
- 修复 DEF-006：`visualize_de` 新增 `plot_type`（bar/volcano）与 `title`、llm/规则提取 title
  / 火山图 / 标签数量，R 端基于已有 DE 表绘制火山图（不重算统计量）且支持自定义标题。
- 新增 `tests/test_blind_v11_fixes.py`（6 项回归）；Step 4/5 回归 27 passed；全量测试
  **485 passed in 782.98s**。
- qa_v3 数值复测：DS001 100%/100% 方向一致、DS004 多 contrast 93–100%、DS005 配对 100%/100%、
  DS006 crossed `~batch+condition` 100%/100%、DS006 confounded 阻断、DS007 低功效警告 +
  post-hoc 强制 exploratory、DS002 TPM 拒绝 DESeq2 后 limma 正常执行、DS003 FPKM 安全路径。

### 11.12 数据子集选择（Sample/Group Selection）与探索性 QC 修复（2026-12-26）

- 新增 `bioa/data/selection.py`：统一 `bioa.sample_selection/v1` 选择对象与中英文解析，
  支持分组保留/剔除、样本 ID 列表/区间/排除、分组+样本组合、清除筛选；
  `bioa/data/group_table.py` 增强分组列识别（按实际取值与字段权重排序，优先
  `cancer_status` 而非常量 `tissue`）与基于 cue 切分的分组筛选解析。
- `bioa/execution/preflight.py` 新增 `_apply_sample_selection` /
  `prepare_input_adaptation(sample_selection=...)`：在格式适配与 QC 前确定性过滤分组表行
  与表达矩阵样本列（转置矩阵过滤行），支持 counts-only 技能；原始文件只读，输出规范化副本，
  `selection` 写入 adaptation record、`Artifact.meta_json` 与 `ProvenanceRecord`；
  空白分组/样本行不被筛选掩盖。
- `bioa/agent/project_chat.py` 接入 `_resolve_sample_selection`：从用户消息解析并持久化
  到 `__sample_selection__`，proposal 展示“样本筛选”并保留 `sample_selection` 字段；
  “使用全部样本/取消筛选”恢复 `__sample_selection_origin__` 原始输入。
- `bioa/validation/input_qc.py` 新增 `is_confirmatory_analysis`：探索性质控/PCA 类技能与
  `inference_type=exploratory` 分析对单样本分组只给 WARNING，不再用
  `insufficient_replicates` 反复阻断；确认性差异分析保持 BLOCKER 语义。
- `bioa/execution/discovery.py` 修复结果富集目录的自动匹配：包含
  `logFC/pvalue/padj` 的表不再被判为 counts；对 `converted_table`、`top_genes`、
  `normalized`、`vst_`、`qc_metrics` 等派生结果降权，优先匹配原始
  `expression_matrix.csv` 与 `group_table.csv`。
- 文档：`docs/DEVELOPMENT.md` §4.1、`docs/SKILL_SPECIFICATION.md` §6.1、
  `docs/DATA_STANDARD.md` §7、`docs/ARCHITECTURE.md`、`docs/CURRENT_ARCHITECTURE.md`。
- 测试：新增 `tests/test_data_selection.py`（5 项）与 `tests/test_group_selection_pca.py`
  （6 项）；相关既有测试（QC/流程 45、下载/泛化 17、状态/数据层 50、回归 25）全部通过；
  对 `/home/fqq/test` 真实数据 dry-run 可直接提案 14 样本（Cancer 10 + Benign 4，
  剔除 Surveillance）PCA，无 BLOCKER。


### 11.13 TUI 体验升级：复制修复与渲染性能（2026-12-26）

- **选中即复制**：监听 Textual `TextSelected`，鼠标拖选松开即写入剪贴板（OSC 52 +
  系统剪贴板命令 + tmux `load-buffer`）；支持 `Ctrl+Shift+C` / `Cmd+C` 显式复制、
  对话区右键再次复制、`Ctrl+C` 复制/清空/双击退出兼容；`BIOA_COPY_ON_SELECT=0`
  可关闭自动复制。`CopyableStatic.get_selection` 按实际内容宽度渲染并缓存纯文本，
  Panel/Table/Group 等 Rich 组件部分拖选提取准确。
- **消除卡顿根因**：关闭输入框光标默认闪烁（`BIOA_TUI_CURSOR_BLINK=1` 可恢复），
  空闲时 inline 模式重绘从约 20KB/s 降为 0；活动轨迹/流式输出/后台子代理统一由
  单一 UI 帧时钟驱动，按需更新；后台任务改为回调推送 + 0.25s 低频兜底轮询；
  Spinner/任务卡片仅时间/帧变化时跳过 layout 重排；TopBar/StatusBar/Sidebar
  按签名缓存，内容未变不重绘。
- **Claude 风格滚动与渲染**：`Conversation` 使用 Textual scroll anchor 贴底跟随，
  用户上翻后不被流式输出/新消息拉回，滚回底部或发送新消息自动恢复；移除流式
  每帧 `call_after_refresh(scroll_end)` 造成的额外整屏刷新；`project_view` 文件
  发现/哈希与历史读取移至后台线程，避免大目录阻塞 UI。
- 测试：更新拖选自动复制回归；新增贴底跟随/上翻不打断/稳态光标测试；
  剪贴板/鼠标粘贴/流式/后台任务相关测试通过。

### 11.14 数据预处理与修复建议系统工程（2026-12-26）

- **核心边界**：统计分析继续只由认证 skill 的固定 R 脚本完成，不生成分析代码；数据格式
  适配与样本/分组子集预处理属于 BioA 自身的确定性 Python 预处理层（声明式 ops + 固定
  角色识别），原文件只读、输出规范化副本并记录 provenance。
- 新增 `bioa/data/preprocessing.py`：`inspect_input_roles` / `build_selection_scope` /
  `apply_sample_selection`；通用识别 matrix（counts/expression/generic 数值矩阵/expression_source
  文件）、group_table（canonical/generic metadata/traits）、sample_table 与目录；跨技能对
  **所有相关输入**同步过滤矩阵样本列/行与 metadata/traits/clinical 行并保留 batch 等额外列；
  支持 `batch_correction`（generic metadata）、`wgcna_coexpression`（generic expression +
  traits）等；无分组表却请求按分组筛选时阻断并给出建议；宽表分组矩阵等格式不规范输入在
  preflight 中先确定性规范化再筛选；preflight `_apply_sample_selection` 改为委托该模块。
- 新增 `bioa/data/remediation.py`：按 issue code 生成可执行处理建议并写入阻断消息
  “处理建议”段落（缺失值不静默填补、重复基因需 gene_annotation+duplicate_gene_policy、
  样本 ID 对齐与示例、GEO series_matrix 先拆分、`.xls` 另存、ranked list 修复等），
  `profile_contract_inputs` 返回 `advice`。
- 格式修复：`bioa/execution/adapters.py` 统一支持 `.xlsx` 读取（含采样读取/首列读取，
  lazy 依赖 `data/table_io.py`）并为 `.xls` 给出明确另存建议；preflight 对 XLSX 自动追加
  `transcode_text` 计划生成 UTF-8 CSV 副本；修复 counts 矩阵无数值样本列时
  `UnboundLocalError` 并返回可诊断阻断；`_scan_missing_cells` 支持 XLSX。
- 分组解析增强：支持“只分析 Cancer 组”“使用 Cancer 组的数据”“分析 Cancer 和 Benign
  两组数据”“指定 Cancer 组”等表达；未指明分组（如“只分析其中两个分组”）时由
  `group_subset_clarification` 列出可选分组并追问（对话主流程接入），仍保留“比较 Cancer
  和 Benign 做差异分析”不触发子集筛选的既有语义。
- 展示与审计：proposal 卡片、`plan_card` 与对话文本展示样本筛选及预处理说明；
  `Artifact.meta_json` 对格式+筛选链路统一记录 `selection` 与 `preprocessing_stage`。
- 文档：README §2.2/§2.3、`docs/DATA_STANDARD.md` §7/§8、`docs/SKILL_SPECIFICATION.md`
  §6.1、`docs/DEVELOPMENT.md` §4.1、`docs/ARCHITECTURE.md`、`docs/CURRENT_ARCHITECTURE.md`、
  `docs/MODULE_DEPENDENCY_MAP.md`。
- 测试：新增 `tests/test_preprocessing_engineering.py`（13 项）；相关既有测试
  `test_data_selection.py`、`test_group_selection_pca.py`、`test_metadata_group_skill.py`、
  `test_generalization_inputs.py`、preflight/QC 相关 34 项全部通过。
- 修复 GSEA 零重叠预检（`bioa/validation/gene_set_qc.py`）读取 ranked 表时误优先 `gene_symbol`
  列的问题：含排序指标列的 ranked 表优先使用 `gene_id`（与 `gsea_prerank` 技能 R 端一致），
  避免误报 zero-overlap。

### 11.15 通用子集选择系统属性与子集充分性门禁（2026-12-26）

- **系统工程属性（`docs/ARCHITECTURE.md` §0）**：明确并实现跨技能不变量——只要任意技能输入
  具有样本/分组维度（counts/expression 矩阵、sample/group metadata、generic metadata/traits/
  clinical、任意位置含样本 ID 的长表、仅含分组列的表），用户都可选择部分样本/分组分析；
  BioA 在调用认证技能前用确定性 Python 预处理生成只读规范化副本；有效子集直接进入方案
  生成与后续审批执行，只有所选子集确实不满足技能输入/QC 要求时才阻断提醒；不静默回退
  全量数据或改动数据语义。
- **预处理覆盖扩展（`bioa/data/preprocessing.py`）**：
  - 通用表分类支持任意位置样本 ID 列（如 MAF 的 `Tumor_Sample_Barcode`、
    drug-response 的 `cell_line_name`、`sample_id`/`barcode` 等），并支持仅含分组列、
    无样本 ID 列的分组表直接按分组过滤行（`survival_analysis` 等 group-only 场景）；
  - 多场景验证：PCA、差异分析、batch_correction、WGCNA、survival、ROC、MAF、
    drug_response 等均通过统一角色识别与过滤；
  - 全技能审计测试：所有声明 `counts_matrix`/`expression_matrix`/`sample_group_table`/
    `sample_metadata` 的输入均被识别出矩阵/样本表角色与可用分组/样本 scope。
- **子集充分性门禁（`subset_requirement_blockers` / `format_subset_requirement_message`）**：
  - 在 `prepare_input_adaptation` 的 proposal 前路径（ok / 格式适配后）统一检查技能
    `preconditions`（`min_samples` / `min_rows` / `min_genes` / `min_events` /
    `require_valid_contrast` / `require_any_input` / `allowed_scales`）与输入/QC 约束；
  - 不满足时返回阻断提醒：包含“所选数据子集不满足技能 … 的输入要求”、当前筛选摘要
    （保留分组/样本/样本数）、未满足项以及“放宽筛选条件/改用探索性技能/补充样本”建议；
  - QC 阻断与 contrast 校验阻断同样前置当前样本筛选上下文；有效子集（满足要求）不增加
    额外关卡，直接生成认证技能提案；
  - 补充矩阵样本数（`min_samples`）、通用矩阵行数（`min_genes`）与事件数（`min_events`）
    检查，避免只检查元数据表。
- **自然语言解析扩展（`bioa/data/group_table.py` / `selection.py`）**：新增“Cancer 组的数据
  做 PCA”“只看/仅关注/只针对 Cancer 组”“除了 Surveillance 其余都分析”“Cancer group only”
  等表达；带“组”的分组提及启发式并排除问句（如“Cancer 组有几个样本”）与普通对比表述
  （“比较 Cancer 和 Benign 做差异分析”仍不触发筛选）；未指明具体分组的子集请求继续追问。
- 文档：README §2.3、`docs/ARCHITECTURE.md` §0、`docs/DATA_STANDARD.md` §8、
  `docs/SKILL_SPECIFICATION.md` §6.1、`docs/DEVELOPMENT.md` §4.1 同步记录系统属性。
- 测试：新增 `tests/test_universal_subset_selection.py`（6 项：全技能 profile 角色审计、
  generic/long/group-only 表子集、解析扩展、有效子集放行 vs 不满足 preconditions/QC 提醒、
  有效 DE 子集自动提案、无效子集阻断说明）；`tests/test_preprocessing_engineering.py`、
  `test_data_selection.py`、`test_group_selection_pca.py`、`test_metadata_group_skill.py`
  与新增测试共 33 项通过；解析/QC/对话回归 53 项通过。

### 11.16 TUI 外部窗口复制修复：终端原生选择自动回退（2026-12-26）

- **问题**：在 MobaXterm / PuTTY / Xshell 等忽略 OSC 52 的 SSH 终端里，TUI 默认捕获鼠标，
  拖选复制只更新 BioA 内部剪贴板（发往终端的 OSC 52 被丢弃），因此只能在 BioA 输入框内粘贴，
  无法粘贴到外部窗口。
- **修复（`bioa/ui/clipboard.py` / `bioa/ui/tui.py`）**：
  - `copy_text_detailed()` 区分交付路径（OSC 52 / 原生系统剪贴板命令 / 应用内剪贴板），
    `terminal_likely_supports_osc52()` 根据终端环境标记识别已知支持 OSC 52 的终端
    （kitty、WezTerm、iTerm2、Ghostty、Alacritty、foot 等）；
  - 首次复选/复制时若未检测到系统剪贴板工具且终端不属于已知支持 OSC 52 的终端，自动释放
    鼠标捕获进入终端原生选择模式并给出一条性说明：重新拖选后用终端复制快捷键
    （`Ctrl+Shift+C` / `Ctrl+Insert` / 右键“复制”）即可粘贴到任意窗口；按 `F2` 恢复 TUI
    鼠标模式后本会话不再自动切换；`BIOA_AUTO_NATIVE_SELECT=0` 可关闭自动回退；
  - 新增 `F2` / `Ctrl+Shift+S` 直接切换终端原生选择模式（不必再输入 `/select`），状态栏
    显示 `原生选择模式(F2恢复)` 徽标；复制提示区分“系统剪贴板 / 终端 OSC 52 / 需要 F2”。
- 文档：README TUI 复制章节与快捷键表、`/help` 面板同步；测试：新增 OSC 52 终端识别、
  复制路径细分、F2 切换与状态栏徽标、自动回退一次性行为、已知支持终端不误切换等用例。

### 11.17 流式 Markdown 渲染、分析前列确认与 TUI 原图显示（2026-12-28）

- **流式 Markdown 实时格式化（`bioa/ui/markdown_stream.py`）**：
  - TUI 逐字输出不再显示 `**`、`#`、反引号等原始 Markdown 标记：新增增量 Markdown→Rich Text
    渲染器，支持标题、加粗/斜体/删除线、行内代码、代码块、有序/无序/任务列表、引用、分隔线、
    链接/图片与管道表格；流式中未闭合的末尾标记会被隐藏而不闪烁原始语法；
  - `StreamingMessage` 的流式与收尾（原地 finalize/seal）均使用格式化内容；
  - Classic/Shell 模式流式输出改用 `rich.live.Live` 实时预览格式化 Markdown，结束后输出
    渲染后的 Markdown，不再把原始标记留在终端回滚缓冲区。
- **分析前输入列名要求确认与多轮列映射（`bioa/data/column_requirements.py`）**：
  - 在生成方案前按技能输入要求检查实际表头（profile schema 或通用表技能声明：survival
    `time/status/group`、ROC `outcome`、药敏、PPI、CNV、MAF/突变、CRISPR/MSI/DMR、
    batch metadata 等）；profile 输入先让确定性 profiler 判断能否自动适配，避免误报；
  - 缺列时列出实际列名、所需列/常见别名、各列取值示例，并基于列名与取值类型
    （数值/二分类/类别/染色体等）给出确定性建议映射，转为多轮确认：
    `确认映射`/`按建议映射`、`a1就是time`、`第一列是 time`/`column 1 is time`、`a1 -> time`
    等；支持部分映射后继续追问剩余列、错误源列重新追问、修正后完整应用；
  - 映射仍由 `apply_column_mapping` 仅写入 `normalized/.../column_mapping/` 规范化副本，
    原文件只读，proposal/provenance 可审计。
- **TUI 图片显示修复与原图优先（`bioa/ui/terminal_image.py` / `widgets.py`）**：
  - 根因：默认 inline TUI 使用 `LinuxInlineDriver`，`App.suspend()` 不支持（`can_suspend=False`），
    旧实现捕获异常后直接在仍在运行的 TUI 上绘制全屏查看器导致图片被覆盖/无法显示；
    `external_terminal_session()` 现在对 inline 驱动先 `stop_application_mode()`（停止输入线程、
    释放鼠标、恢复终端），显示原图后 `start_application_mode()` 并完整刷新 TUI；
  - 无法安全暂停的驱动不再在 TUI 占屏时直接绘制（避免破坏界面）；
  - 原生协议（Kitty/iTerm2）直接发送原始 PNG/JPEG 字节，不做重采样/裁剪/转换；Sixel 完整
    编码显示；对话区在原生协议终端显示原图信息卡片而非半块转换图；传统经典模式在原生
    协议下也不再输出半块字符画；启动/按需补齐协议探测（DA1 + Kitty graphics 查询）；
  - `/copy last` 复制格式化后的纯文本（不含 Markdown 标记），新增 `/copy raw` 复制原始
    Markdown，新增 `Ctrl+Insert` 复制快捷键。
- 测试：`tests/test_column_mapping.py`、新增 `tests/test_streaming_and_image_fixes.py`；
  流式/TUI/图片/复制回归用例通过。

### 11.18 终端体验重塑（Textual 差分/备用屏）+ 图片显示彻底修复（2026-12-28）

- **终端渲染架构（对标 Claude Code 的 React+Ink / Yoga / 差分引擎 / 备用屏）**：
  - 采用 Python 原生技术栈 Textual（组件化 widget 树 + CSS/Flexbox 布局引擎 + 异步事件循环 +
    合成器差分渲染），不引入 Node.js 运行时；
  - **默认改为 alternate-screen 全屏模式**：`_tui_inline_enabled()` 默认返回 False（设置
    `BIOA_TUI_INLINE=1` 可回退 inline 嵌入模式）；全屏模式由 Textual 的 `ChopsUpdate` 仅输出
    变化单元格，隐藏光标、启用鼠标、退出恢复原屏幕与 shell 历史，避免 inline 模式整屏重绘造成
    的闪烁/卡顿；
  - 流式输出进一步降载：`StreamingMessage` 按文本去重、行数未变化时 `layout=False` 跳过重排；
    `_drain_progress` 仅在缓冲区变化时刷新；
  - 输入框自动随多行内容增高（3–10 行，Claude 风格）；对话上滚时状态栏显示
    `↑ 已上滚 · Ctrl+End 回到底部`；
  - `!<shell 命令>` 改为异步子进程实时流式输出（`Text.from_ansi` 保留 ANSI 颜色），
    `Ctrl+C` 可中断当前 shell 命令；前台任务接入 `cancel_event`，`Ctrl+C` 可请求取消当前
    LLM/分析步骤（兼容旧测试替身的窄签名）。
- **图片显示修复（`terminal_image.py` / `widgets.py` / `tui.py` / `classic.py`）**：
  - 新增 TUI 内全屏 `ImageViewerScreen`（ModalScreen，半块真彩色渲染 + `a` 切换 ASCII 字符预览，
    支持窗口自适应、点击/Esc/q/Enter 关闭），完全不依赖终端图形协议与驱动 suspend；
  - 半块终端不再走“外部全屏查看器”（旧流程可能因终端不支持备用屏/等待按键/驱动状态而看不到
    图片），而是直接显示对话内半块缩略图并在 TUI 内打开全屏查看器；原生协议终端先显示原图卡片，
    若外部全屏查看返回失败则自动升级为半块预览并打开 TUI 查看器；
  - 经典模式始终在回滚缓冲区输出半块预览，再按需叠加原生协议全屏原图；
  - 原生协议保留原图直出（Kitty/iTerm2 原始字节、Sixel 完整编码），Kitty 分片调整到 4000
    字符并新增 tmux `DCS tmux;` 透传包装；探针超时缩短至 0.35s 并保证只探测一次；输入等待忽略
    终端查询响应（CPR/DA1/OSC 等）；
  - 新增 `/view [路径|文件名|halfblock|ascii]` 命令与图片预览点击重开，更新投影消息文本不再
    误报“已打开全屏预览”。
- 文档：README §3.1/§3.4/§3.5 同步；测试：新增 `tests/test_tui_experience_upgrades.py`
  （取消任务、输入框自适应、TUI 图片查看器半块/ASCII、原生失败回退、上滚指示、tmux 透传、
  ASCII 渲染）；既有图片/流式/TUI 回归同步通过。

### 11.19 GSE319331 用户流程回归修复（2026-12-28）

- **语义解析护栏**：分组选择解析改为边界感知标签匹配（`cancer_status` 不再命中
  `Cancer`），并在解析前遮蔽 `contrast=A_vs_B`、`A_vs_B`、`A 相对 B` 等对比表达；
  清除筛选识别扩展支持“不做任何样本筛选/全部N个样本”。列映射解析将“X 作为 Y”
  限定为真实目标列（`available_columns`）才视为重命名，避免把“cancer_status 列作为
  分组字段生成分组表”解析成垃圾重命名；方向性映射要求源列存在。
- **状态与路径隔离**：`_cancel_pending` 原子清理任务的样本筛选、列映射、列澄清及
  待执行计划记录并作废旧计划；数据文件路径不再把已绑定项目的 `data_root` 重绑到
  `BioA_results/`；`de_result=...` 等输入赋值不再被误判为输出目录（ASCII 关键字按
  词边界匹配）；`--attach` 附件在确认后正常执行。
- **设计与工具路由**：`parse_group_table` 仅在受试者跨分组重复时识别配对列，
  唯一 `subject_id` 不再被继承为 `subject_column`；native tool 候选集自动纳入
  pending skill、上游 handoff 后继技能与消息中点名的技能；`DE_result.csv` 等结果表
  按 schema 拒绝绑定到 `counts` 输入。
- **GSEA/报告**：`gsea_prerank` 优先使用 `genesymbol`/`gene_symbol` 并去除 Ensembl
  版本号、必要时映射为 Symbol，区分缺包与基因 ID 不匹配错误；报告解释器不再把含
  `n_significant` 的 `deg_heatmap` 误判为 DE，缺失推断类型不再默认为 `confirmatory`，
  新增 `deg_heatmap` 专用叙述。
- 测试：新增 `tests/test_user_flow_regressions.py`（10 项）；相关既有回归（解析/
  筛选/列映射/状态快照/工作流/报告/路径/设计/下载/高级技能等共 190 项）通过。

### 11.20 多意图编排、LLM 上下文压缩与 GO 基因集缓存（2026-12-28）

- **多意图分析编排**：
  - `rules.detect_multi_skill_intents` 按连接词拆分并确定性检测多技能请求；native tool
    calling 多工具调用保存为 `ProjectExtraction.additional`；二者合并去重（GEO/TCGA
    下载/解析等已有 handoff 流程保持原路径）。
  - `project_chat` 构建技能依赖图（显式 `handoff` + 输出 artifact/输入 profile 匹配）：
    - **无依赖**：生成 Subagent 并行计划，确认后通过 `bioa.jobs.start_background_turn`
      为每个技能启动独立子代理并发执行（各自任务/快照/子会话），汇总结果与产物；
    - **有依赖**：按拓扑顺序生成多步骤计划，首步沿用常规确认执行；完成后
      `_maybe_advance_multi_plan` 自动准备下一步方案并再次要求用户确认，直到全部完成；
    - 取消时清理多计划状态；多步骤任务跳过单技能 handoff 自动追问避免冲突；
    - proposal 卡片渲染计划模式、步骤顺序、当前进度与并行子代理明细。
- **LLM 上下文压缩**：新增 `bioa/agent/context_compression.py`：
  - `compact_memory` 剔除远端状态/请求等运行期字段，压缩 `summary:*` 中超大派生数组
    （如 9000 条 zero-overlap 通路名）并保留关键计数与 top 字段，限制 artifact 元数据；
  - 会话历史保留最近 8 条（每条≤400 字）+ 更早消息摘要（≤1200 字），payload 从原始
    约 57 万字符降至约 4.2 万字符（native tool 模式省略重复的完整技能目录；
    `skill_tool_schema` instructions 截断 4000→1200 字符；JSON fallback 使用精简技能目录）。
- **GO 基因集缓存与稀疏集合加速**：
  - `enrichment_analysis` / `gsea_prerank` 将全量 GO ontology→SYMBOL 映射缓存为
    `BIOA_CACHE_DIR`（默认 `~/.cache/BioA`）下按 R/org.Hs.eg.db/GO.db/AnnotationDbi
    版本命名的 RDS；每次运行仅按背景基因/大小阈值过滤；使用 hash 环境替代重复慢速
    `intersect`；ORA 热缓存约 19s（原 103s），GSEA 约 27s（原 64s），冷缓存首次约 30s；
  - enrichment 在非显式 GMT 时自动把 Ensembl ID 映射为 Symbol 后与内置 GO 集合对齐。
- 测试：新增 `tests/test_multi_intent_and_context.py`（5 项：并行 Subagent、顺序逐步确认、
  上下文压缩、多工具调用保留、GO 缓存读取）；相关回归套件全部通过。

### 11.21 终端图片渲染自适应色彩与始终可见预览（2026-12-28）

- **自适应色彩深度**：`terminal_image.py` 新增 `detect_image_color_mode` 与
  `render_terminal_image`（纯 Pillow/零系统依赖）：按 `BIOA_IMAGE_COLOR` /
  `TEXTUAL_COLOR_SYSTEM` / `COLORTERM` / `TERM` / `Console.color_system` 自动选择
  24-bit truecolor、xterm-256（最近色量化）、16 色半块；`TERM=dumb`、`NO_COLOR`
  或控制台无颜色时自动切换为 ASCII 亮度字符画，避免无色终端显示为全白 `▀` 色块。
- **始终可见预览**：TUI `TerminalImage` 在所有终端都内联渲染半块预览（原生协议仅作为点击/
  `/view` 的全屏增强，不再以信息卡片替代预览）；经典模式按控制台实际色彩能力选择渲染模式，
  `print_turn` / `/view` 同步使用自适应渲染；全屏半块查看器也使用同一色彩模式。
- 测试：更新原生协议预览断言；新增色彩模式检测、256/16 色量化、ASCII 回退与经典无颜色
  终端回退用例；图片相关 33 项测试全部通过。

### 11.22 技能库使用指南与数据准备指引（2026-12-28）

- **技能使用/数据准备问答**：新增 `bioa/agent/skill_guide.py`，在对话入口确定性识别
  “某技能怎么用/如何启动/需要准备什么数据/输入格式/参数”等提问（中英文与技能触发词/显式技能名），
  直接根据 `skill.md` 契约生成指南：必需/可选输入、profile 格式要求、必需列与常见别名
  （复用 `column_requirements` 声明，新增 `input_column_requirements` 公共访问器）、最小示例表、
  主要参数与默认值、产出产物、对话与 `BioA -m` 启动示例；技能目录类提问返回技能列表
  （名称、描述、触发词、下一步引导）。该路径不创建任务、不绑定数据目录、不打断 pending 方案，
  并记住最近查看的技能以支持“那需要准备什么格式？”等指代式追问。
- **技能名显式路由**：`rules.detect_skill` 优先匹配 `skill.md` 中声明的技能名（按标识符边界，
  如 `wgcna_coexpression`），避免技能名因下划线无法命中短触发词。
- **`/skills [名称]` 命令**：TUI、Classic/Shell 模式与 `/help` 均新增技能库浏览/指南命令，
  支持名称模糊匹配；业务逻辑复用同一套格式化函数。
- 测试：新增 `tests/test_skill_guide.py`（指南内容/列要求/示例/启动方式、skill 目录、
  指代式追问、不劫持分析或结果问题、显式技能名规则路由）；TUI 命令数量断言同步更新。


### 11.23 TUI 体验升级 v0.2.1：滚动性能、原生选择/剪贴板、终端图片（2026-12-28）

- **滚动/流式性能**：审计发现每条历史消息的 Textual `Markdown` Widget 会生成 ~30 个子 Widget
  （500 条消息约 5900 Widget），且状态栏文本刷新会触发整屏重排。现改为单 Widget Rich 文本
  渲染（`render_streaming_markdown`，合并标题+正文，~1.9 Widget/消息），状态栏/临时提示使用固定
  宽度槽位与 `layout=False`，流式高度布局节流（0.12 s / 大时间线 0.25 s，`flush_pending_layout`），
  刷新节拍 60 ms；图片预览在 worker 线程渲染并缓存（32 项，含 mtime/大小/尺寸/协议/色彩模式），
  输入像素/字节上限保护。基准（500 条混合消息，无头）：滚动 p95 1967→9.4 ms，流式更新 p50
  710→9.0 ms，挂载 18.97→3.43 s；真实 PTY 滚轮 p95 98→12.2 ms；60 条消息同样全面下降。
- **选择与剪贴板**：`Ctrl+C` 恢复纯 interrupt 语义（不再在存在选区时复制）；`Shift`+拖动不再触发
  内部自动复制；`clipboard.py` 改为系统 helper 优先、其次 OSC 52（`BIOA_OSC52=0` 可禁用），
  subprocess 全部 argv + 超时 + 捕获 stderr/returncode，非选区持有者 helper 超时即 kill 失败；
  未确认终端支持 OSC 52 时提示“已发送…未确认”不假报成功；扩展 OSC 52 终端识别（`WT_SESSION`、
  VS Code）；F2 保留为兼容键，界面/文档主推 `Ctrl+Shift+C`/`Ctrl+Insert`/`Shift`+拖动/`/select`。
- **终端图片**：新增 `TerminalCapabilities` 与 `detect_terminal_capabilities`（显式 override > tmux
  保守降级 > 探测 > 本地启发式且 SSH 不信任 > halfblock；非法值告警回退）；启动探测不再吞掉
  用户按键（预检+残留回填 Composer、tmux 跳过、termios 恢复）；`TerminalImage`/`ImageViewerScreen`
  线程化渲染与缓存，caption 两行展示格式/原图尺寸/大小/降级原因；`/view` 显式路径强制
  allowlist/产物校验；新增 `/terminal` 诊断面板与 `dev/terminal_image_poc` 评估 PoC（结论：本版本
  交付 Path B，不引入第三方图片 Widget 依赖）。
- **测试与文档**：新增 `test_tui_clipboard_v021.py`、`test_tui_performance_v021.py`、
  `test_terminal_capabilities_v021.py`、`tests/performance/benchmark_tui_transcript.py`；新增
  `docs/engineering/TUI_AUDIT_v0.2.1.md`、`docs/engineering/TUI_TEST_MATRIX_v0.2.1.md`；版本号
  升至 0.2.1。


### 11.24 契约驱动输入能力与仅基因列表 ORA 富集（2026-12-29）

- **仅基因列表 ORA**：`enrichment_analysis` 契约新增可选输入 `gene_list` 与 `preconditions.require_any_input: [de_result, gene_list]`，
  明确仅基因列表时不得回退读取历史 DE 结果；`skills/enrichment_analysis/lib/analysis.R` 支持单列/无表头基因列表、
  符号或 Ensembl ID，并在 summary 记录 `input_kind`、`background_source`、`n_input_genes`。
- **通用 inline 输入能力**：新增 `bioa/skills/inline_inputs.py`，技能契约可通过 `inputs.<key>.inline` 声明
  对话内粘贴输入（解析器、列、触发模式、回答/提示文案）；粘贴内容统一物化为
  `data_dir/workspaces/<project>/inputs/<input>_<hash>.csv`，并在使用简化输入时屏蔽同组历史 artifact 自动继承。
- **能力审计**：新增 `bioa/validation/skill_capabilities.py` 与 `BioA --audit-skills [--json]`，审计 profile、
  inline kind、`require_any_input`、空输入可被误判 ready、缺少触发线索/澄清文案；第三方技能安装时阻断 error；
  `docs/SKILL_SPECIFICATION.md` 补充字段规范。
- **测试**：新增 `tests/test_gene_list_enrichment.py`、`tests/test_skill_capability_engineering.py`；
  覆盖“我只有基因名称”→粘贴基因→不得继承旧 DE→确认执行，以及新技能仅靠契约声明即继承 inline/备选输入能力。

### 11.25 系统工程风险修复：统一决策、失败恢复与测试门禁（2026-12-29）

- **能力解析抽离**：新增 `bioa/agent/capability_resolution.py`（inline 载荷归属、输入偏好、备选输入自动继承屏蔽），
  从对话主流程中抽成可单测纯函数。
- **统一科学决策 Verdict**：新增 `bioa/validation/verdict.py`（`DecisionVerdict`：allow/warn/block、结构化 items、
  `merge_verdicts`，兼容旧 `blockers`/`warnings`），接入 `SkillResult`/执行器与提案 `decision_verdict`。
- **统一失败归因与可恢复动作**：`bioa/core/errors.py` 新增 `RecoveryAction` / `FailureGuidance` / `diagnose_failure()`，
  将失败确定性映射为 `ask_workdir` / `adapt_input` / `install_environment` / `clarify_parameter` / `fix_output` /
  `retry_preserve_partial` / `check_logs`，并携带是否可重试、是否保留中间产物、是否阻断下游；
  已接入 `SkillResult`、`SkillExecutor`、`DeclarativeSkill.validate_outputs`、`ExecutionOutcome`、对话错误消息与工作流失败 payload。
- **能力矩阵与输入边界测试**：新增 `tests/test_skill_capability_matrix.py`（按 `SkillContract` 动态参数化）、
  `tests/test_capability_resolution_and_verdict.py`、`tests/test_failure_recovery.py`、`tests/test_input_boundary_properties.py`
  （随机矩阵/转置适配保真/无表头基因列表/重复基因/缺失值/非数值/旧 `.xls`/不静默改尺度/源文件不变）。
- **本地/CI 门禁**：新增 `scripts/ci_check.sh`（技能能力审计 → 契约/能力回归 → 全量 pytest）；
  `docs/ARCHITECTURE.md` 记录 Verdict 与 `FailureGuidance`。

### 11.26 功能验证发现与修复（2026-12-29）

- **画图请求路由**：`bioa/execution/image_view.py` 的 `_RUN_ACTION_RE` 增加“画…图”动作模式
  （排除“画好的/画的/画完的”），修复“画差异基因热图，展示前 12 个显著基因”被误判为终端看图。
- **多技能误拆分**：移除 `visualize_de` 过于宽泛的触发词“展示”（保留“展示差异/展示结果/可视化/画图”等），
  修复“展示前 12 个显著基因”被独立识别为 `visualize_de` 导致拆成 `multi_analysis`。
- **PPI 边列表误阻断**：`input_qc` 的重复特征严格阻断仅作用于 feature-keyed 输入
  （`matrix` 类 profile、`gene_list`、`ranked_gene_list`），通用多列表（如 PPI 边表）不再误报重复基因。
- **展示样式重绘一致性**：`bioa/presentation/rerender.py` 同步更新 `metadata.json` / `metadata_<skill>.json`；
  响应 artifacts 合并“重绘后图 + 未变化的统计表/summary”；“取消标注”显式清除历史高亮基因。
- **陈旧测试修正**：`test_phase5_step1_qc` 的配对设计测试数据改为同一受试者跨组重复（`S1/S3 -> P1`、`S2/S4 -> P2`），
  与现行 `parse_group_table` 配对判定一致。
- **验证**：内置 benchmark 8/8（各项 100%）；30/30 自然语言端到端批量用例通过（基础 15/15、可视化/多轮 15/15）；
  全量 pytest 基线 720 passed + 修正用例复测通过；覆盖重绘/输入 QC/路由的 pytest 子集 65 passed；
  CLI 仅基因列表 ORA 真实 R 执行冒烟通过。

### 11.27 系统工程加固：资源调度、统一状态恢复与系统不变量（2026-12-29）

- **资源调度与并发控制**：`bioa/core/config.py` 新增 `max_concurrent_jobs`（默认 2）与 `min_free_memory_mb`（默认 0）；
  `bioa/jobs.py` 改为有界 FIFO 后台任务队列：超出并发上限任务保持 `queued` 并给出 `queue_position`，排队任务可取消且不执行，
  运行中取消保持协作取消；新增 `system_resources()` 本地资源探针（psutil 可选、Linux 回退 `/proc/meminfo`），
  低于内存阈值时在启动前明确拒绝；TUI 后台任务提示同步展示排队状态。
- **统一项目状态视图与断点续跑**：新增 `bioa/agent/project_state.py`：`ProjectStateView` 聚合持久化的输入、参数、
  待确认方案、工作流断点、最近技能/结果与产物（复用现有 SQLite 持久化，不新建存储）；`resume_decision` 明确
  pending proposal > workflow checkpoint 优先级；`is_resume_request` 识别“继续/继续跑 PCA/恢复刚才的分析”等，
  且后缀指向其他技能时不劫持新任务；已接入 `project_chat` 的确认与工作流续跑路径。
- **错误建议补充**：样本名不匹配（`sample_name_mismatch` / partial mismatch）映射为 `adapt_input` 恢复动作。
- **测试**：新增 `tests/test_system_invariants.py`（并发上限、FIFO、排队取消、内存准入拒绝、空文件/损坏 CSV/非 UTF-8/
  恶意文件名、恢复 guidance 结构）与 `tests/test_project_state_resume.py`（恢复识别/优先级、侧问保留 pending、
  “继续跑数据质控探索”真实 R 恢复执行）；相关 agent/工作流/后台任务回归 78 passed。
