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
