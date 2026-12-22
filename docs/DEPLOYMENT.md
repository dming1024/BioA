# BioA 部署策略审阅与实现说明

## 1. Conda/Mamba 一键初始化（可行，推荐）

原方案方向正确，但需修正以下问题：

1. **脚本内 `mamba activate` 不可靠**：非交互脚本中 activate 常无效；已改为
   `mamba run -n <env>` / `conda run` 执行命令，并生成包装脚本，未手动激活也能运行 BioA。
2. **版本不应写死过旧版本**：BioA 要求 Python >= 3.11；R 侧使用 `r-base>=4.3`
   让求解器选择当前可用版本（本机验证环境为 R 4.5.3）。
3. **包列表需与真实技能声明一致**：当前 BioA 有 27 个技能，所需包包括
   `edgeR/limma/DESeq2/ggplot2/jsonlite/data.table/gridExtra/pheatmap/pROC/survival/igraph/WGCNA/AnnotationDbi/org.Hs.eg.db`，
   原方案缺少多个关键包，且包含未使用的包；现已通过技能契约统一驱动安装。
4. **环境名/路径可配置**：默认 `bioa_env`，支持 `BIOA_CONDA_ENV`、`BIOA_CONDA_PREFIX`、
   `BIOA_CONDA_MANAGER` 覆盖。
5. **保留原有 uv + `.venv` 后端**：`./install.sh --conda` 显式启用 Conda；
   默认 `./install.sh` 保持原行为，降低回归风险。

实现：`install.sh --conda`、`bioa/execution/r_packages.py` Conda 后端
（`BIOA_PKG_BACKEND=auto|conda|rscript`）。

## 2. Docker 容器化部署（可行，已提供 Dockerfile）

修正点：

1. **持久化挂载路径**：BioA 的 `data_dir` 相对路径锚定在项目根目录，原方案
   `-v ~/.bioa:/root/.bioa` 实际不会被使用。新镜像设置
   `BIOA_DATA_DIR=/data/bioa`、`BIOA_DATABASE_URL=sqlite:////data/bioa/bioa.db`，
   挂载 `~/.bioa:/data/bioa`；项目数据目录挂载到 `/data`，结果写入
   `/data/BioA_results/`。
2. **`.env` 不进镜像**：使用只读挂载或 `-e` 传入 API Key。
3. **体积与包策略**：镜像用 conda-forge/bioconda 预装常用包，随后用
   `BioA --install-r-packages` 校验并补齐；重包较多，镜像体积较大，可按需拆分镜像。

## 3. 按需懒加载（可行，已在现有机制上增强）

- 现有 BioA 已有 `dependencies.r_packages` 声明与失败后自动补装机制；
- 本轮新增**执行前预检**：确认方案时检查技能必需 R 包，缺包时在提案 warnings
  中列出缺失包，并说明确认后将自动安装（用户可回复“取消”阻止安装）；
- 确认执行后先自动安装缺失包（Conda 环境优先 conda 后回退 CRAN/Bioconductor），
  安装失败则中止并给出安装报告，不运行失败脚本；
- 保留原有的执行失败后从错误提取缺失包并重试的兜底机制；
- 新增设置 `BIOA_AUTO_INSTALL_R_PACKAGES=false` 可关闭自动补包。

## 4. 国内镜像与网络

- CRAN 镜像顺序：`cloud.r-project.org`、清华、中科大、阿里云；
  支持 `BIOA_CRAN_MIRROR` 指定优先镜像；
- 每次安装表达式内显式传入 repos，不自动修改用户 `~/.Rprofile`，避免影响宿主其他 R 会话；
- Conda 渠道使用 conda-forge/bioconda，用户可通过 `~/.condarc` 配置国内 conda 镜像。

## 5. 未包含 / 注意事项

- TUI 独立弹窗式 `[自动安装] [取消]` 卡片未单独实现；当前复用 BioA 的**方案确认卡片**：
  在 warnings 中提示缺失 R 包，确认即执行自动安装，取消则不安装。
- Docker 镜像完整构建依赖网络与 conda 渠道可用性；`Dockerfile` 已提供，但本轮未在
  当前环境执行完整镜像构建。

## 6. 首次初始化 `BioA --init`

- 检测 Python/R/Conda/Mamba 与技能声明的 R 包；
- 生成 `<data_dir>/config/Rprofile`（清华 CRAN/Bioconductor 镜像，附中科大/阿里云备选注释）；
- 生成 `<data_dir>/config/setup_conda_env.sh`（Conda/Mamba 创建 Python+R 环境建议脚本）；
- 缺失 `.env` 时从 `.env.example` 创建；
- 默认不修改 `~/.Rprofile`；需要时使用 `BioA --init --write-home-rprofile` 写入带标记的
  受管配置块，可重复执行且不会重复写入。

## 7. 安全与复现相关环境能力

- 运行器复制输入到 run workspace 后设为只读（0444），固定随机种子 `BIOA_RANDOM_SEED=1`；
- 每次运行生成 `run_manifest.json`，支持 `BioA --replay <run_id>` 复现并比对产物哈希；
- 第三方社区技能通过 `BioA --skill-install <git-url>` 安装到
  `BIOA_COMMUNITY_SKILLS_DIR`（默认 `data/community_skills/`），禁止覆盖内置技能。

## 8. 双轨环境管理实现（uv App + Mamba 分析 Profile）

实现模块：`bioa/execution/env_manager.py`。

### 8.1 目录与 Profile

- App 层由 `uv` 管理 `.venv`；
- 分析层由 `mamba/micromamba/conda` 管理，位于 `BIOA_ENV_ROOT`（默认 `<BioA>/envs/`）；
- 采用技能组 profile，而非每技能独立环境：
  - `bioa-base`
  - `bioa-transcriptomics`
  - `bioa-omics`
  - `bioa-singlecell`（后续可选）
- 每个 `skill.md` 声明：

```yaml
environment:
  profile: bioa-transcriptomics
  r_version: ">=4.3"
  auto_create: true
```

R 包仍声明逻辑名（`dependencies.r_packages`），由 `EnvManager` 映射为 conda 包名，
避免在技能契约中硬编码 conda/bioconda 名称。

### 8.2 解析与懒创建流程

1. 解析 `contract.environment.profile` 与 `dependencies.r_packages`，计算 spec hash；
2. 若 `<env_root>/<profile>/bin/Rscript` 已存在且包齐全 → 直接使用该环境；
3. `auto` 模式下当前系统/激活 R 已满足技能依赖 → 使用当前 `Rscript`（兼容 Docker 与既有服务器）；
4. 否则在用户确认执行后，通过 `EnvManager.ensure_env()`：
   - 获取文件锁防止并发创建；
   - `mamba create -p <prefix> -c conda-forge -c bioconda r-base>=4.3 ...`
     或对已存在环境 `mamba install ...` 补装缺失包；
   - 校验所有 R 包，必要时用 CRAN/Bioconductor 安装器回落到 profile 的 R library；
   - 写入 `<prefix>/.bioa_env.json`（spec hash、包列表、R 版本、时间戳）；
5. mamba 不可用或创建失败时回退 legacy Rscript 流程；失败时给出明确原因。

### 8.3 运行与审计

- `runner.py` 支持从 environment resolution 接收 `rscript` 与额外进程环境变量
  （`CONDA_PREFIX`、`PATH` 等）；
- `run_manifest.json` 新增 `environment` 字段（backend/profile/prefix/rscript/spec_hash/manager）；
- `BioA --replay` 会解析并复用相同环境 profile（必要时懒创建）；
- 配置：`BIOA_ENV_ROOT`、`BIOA_ANALYSIS_ENV_BACKEND=auto|legacy|mamba`、
  `BIOA_ANALYSIS_ENV_AUTOCREATE`、`BIOA_CONDA_MANAGER`。
