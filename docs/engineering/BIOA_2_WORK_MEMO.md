# BioA 2.0 — 开发备忘录（继续）

**日期:** 2026-12-30（Session A + B + C + final review + Session C2 hardening + WP2-A + WP2-B + WP2-B final fix wave + WP2-C1 + WP2-C2 完成）
**分支:** `feature/bioa-2.0`
**基线 commit:** `b035d1c854ffa7894dccc619b657e2f942f87992`
**当前状态:** WP0 + WP1 已提交到 `feature/bioa-2.0`：Commit 1 `72cd80c846e40f011629ddbf7aabe2b64dc2cc56`（WP0）、Commit 2 `8c32892b82bb4e9ea6eaa02830789280d74715d6`（WP1）；final review 的两个 blocker 与四项 WP1 改进已在 Session C2 修复并包含在提交中。WP2-A（可视化持久化）Task 1–4 已提交（4 个 commit，见 §9），Task 5 文档与聚焦验证已完成。WP2-B（operation model / intent / spec patch）Task 1–4 已提交（4 个 commit，见 §10），final review fix wave 已提交（`467b733`，见 §10）。WP2-C1（Volcano MVP）Task 1–4 已提交（5 个 commit，含 Task 3 review fix，见 §11），Task 5 导出 API、测试、文档与聚焦验证已完成。WP2-C2（PCA）Task 1–4 已提交（6 个 commit，含 2 个修复，见 §12），Task 5 文档与聚焦验证已完成；WP2-C2 final-review fix wave 已提交（`9958e3a`，见 §12）。controller 隔离 sanitized 环境验证（phase5/audit/benchmark/全量，含 fix wave 后）已执行：聚焦 244 passed、phase5 10 passed、audit 27/0/0、benchmark 8/8、全量 992 passed / 9 已知本地环境失败（见 §4）。WP2-C3 / WP2-D 尚未开始（截至 C2 收尾）。**2026-12-31 Beta 冲刺 + 后续 P1（D1/D2/D3）**已完成 WP2-C3 enrichment dotplot、WP2-D 对话可视化核心与 PCA/enrichment 创建路由、`/viz` 命令、legacy DB 兼容双写、WP3 数据理解与 WP4 DE 端到端集成（commits/验证见 §13；最终 HEAD `9acddec` controller 全量 1109 passed / 9 已知本地环境失败，聚焦 276 passed，audit 27/0/0，benchmark 8/8）；最终 Git 状态见 §8/§13。
**环境:** 当前本地为 WSL2（项目由云端拉取）。`.venv/bin/python` 原为断链（指向 `/root/miniforge3/bin/python3.13`），已本地重指向 `/home/dongl/miniconda3/bin/python3`（当前 CPython 3.13.2；conda base 因旧测试副作用被更新过）并复用 `.venv/lib/python3.13/site-packages`（依赖版本一致）。无 Linux Rscript（conda base 后来因旧测试副作用装有 R 4.5.3）；R 相关测试使用 Windows R 4.5.0（`/mnt/c/R/R-4.5.0/bin/x64/Rscript.exe`，所需 R 包齐全），经 `/tmp/bioa-rbin/Rscript` 转发并设置 `WSLENV="BIOA_WORKSPACE/p:BIOA_SKILL_DIR/p:BIOA_RANDOM_SEED"`（详见 §4）。Session C2 重新生成的 6 份验证报告记录的 `environment` 为本地环境（Python 3.13.2 / R 4.5.0 / WSL2 Linux-6.6.87.2）；静态哈希/数据集哈希校验只依赖技能包与 fixture 内容。

---

## 1. 已完成内容

### Session A — Baseline Audit（已完成，见 `docs/engineering/BIOA_2_BASELINE.md`）
- 环境/命令基线、17 张 SQLite 表盘点、模块与技能清单、差距表、拟议 ADR、WP0–WP4 测试命令。
- 基线测试：`729 passed / 0 failed / 0 skipped`（86 个测试文件）。
- `--doctor` 通过（仅 mamba/conda 未检测告警）；`--audit-skills` 27 技能 0 error/0 warning；`--benchmark` 8/8 通过。

### Session B — WP0 Architecture & Compatibility Foundation（已完成）
已实现 Task A–E：
- **Task A 文档：** `BIOA_2_ARCHITECTURE.md` + ADR-001~005。
- **Task B AnalysisResult 不可变：** `ArtifactStore.save_result` 写一次保护；旧结果兼容读取；`rerender` 不再修改 AnalysisResult。
- **Task C 可视化领域基础：** `bioa/visualization/` 最小 `VisualizationSpec` + 校验 + 旧 `bioa.visual_metadata/v1` reader。
- **Task D 数据库迁移基础：** `PRAGMA user_version` + 有序迁移 runner；fresh/legacy 分离；不修改真实 `data/bioa.db`。
- **Task E 兼容性测试：** 25 个新增测试覆盖全部 10 项要求。

### Session C — WP1 Scientific Validation Framework（已完成）
- **验证级别模型：** `bioa/validation/validation_levels.py` 定义 L0–L4（Prototype/Functional/Statistical/External dataset/Expert reviewed）及有效状态 `VALID` / `STALE` / `FAILED` / `NOT_VALIDATED`；`parse_level` / `level_rank` / `level_at_least` / `levels_up_to`。
- **报告 schema：** `bioa/validation/validation_report.py` 实现 `bioa.skill_validation/v1`：严格拒绝未知字段；拒绝 validated 报告含失败测试；拒绝跳级（要求每一级至少一条 passing 记录）；L2+ 必须含 expected/observed/tolerances 及带 sha256+provenance 的数据集；L4 必须有人工 domain expert reviewer 与 reviewed_at/notes。
- **哈希绑定与 stale 检测：** `bioa/validation/hash_verification.py` 复用 `contract_hash()`（裸 hex → 报告内 `sha256:` 前缀）、`entrypoint_hash()`、`package_hash()`；任一不匹配或 Skill version 不匹配即 `STALE`。
- **可执行验证套件：** `bioa/validation/skill_suites.py`：
  - Wave A L1 功能套件：`explore_data`、`normalize_expression`、`deg_heatmap`、`enrichment_analysis`、`gsea_prerank`（结构/契约、必需输入与错误处理、执行成功、产物完整性与必需列、provenance、输出 schema）。
  - `differential_expression` L2 已知答案统计验证：紧凑合成 counts + 已知 up/down/null 基因 + 固定设计；验证方向符号、up/down 计数、p-value/padj 范围与 BH 校正、无重复基因、summary method/expression_type 与结果表/摘要一致、火山图 PNG 完整性（**未**逐点验证火山图点与结果表对应）、重复执行字节一致性。期望值在 `skills/<skill>/validation/expected/expected_results.yaml`。
  - 套件通过正常 `SkillExecutor` 在临时 workspace 执行，不改 Skill 算法。
- **编排与 CLI：** `bioa/validation/skill_validator.py`；`--validate-skill <skill>`（静态报告/哈希/stale 检测）、`--validate-skill-execute`（执行套件）、`--write-validation-report`（成功后写报告）、`--validate-skill-level` / `--level <L0-L4>`（要求报告 VALID 且至少达到指定级别）。无需 LLM key。
- **技能验证状态：** 已内置报告 6 个：`differential_expression` = L2，`explore_data` / `normalize_expression` / `deg_heatmap` / `enrichment_analysis` / `gsea_prerank` = L1；其余 21 个技能为 `NOT_VALIDATED`；无 L3/L4。
- **CI 检查脚本：** `scripts/ci_check.sh` 新增步骤校验所有已提交 `skills/*/validation/validation_report.yaml` 的哈希（技能脚本改动会让报告 stale 并使 CI 失败）。
- **测试：** `tests/test_wp1_validation.py`（28 个测试）：级别定义、报告 schema/晋升规则、哈希校验与 stale、缺失报告、仅 Wave A + DE 有报告、CLI 静态/执行/--level/stale、DE L2 已知答案、Wave A L1 参数化、PCA 能力归属、失败科学测试阻止晋升、既有技能目录与用例回归。

### Session C2 — WP0/WP1 Final Hardening（已完成）

针对 final review 的 blockers / findings 完成了以下修改（TDD：先写失败测试，再实现）：

- **Blocker 1 — 原子不可变结果持久化**：
  - `AnalysisResult.save()`：唯一临时文件（`tempfile.mkstemp`）+ `os.link()` 原子独占发布；在不支持硬链接的文件系统（`EPERM`/`EOPNOTSUPP`/`ENOTSUP`/`EXDEV`/`ENOSYS`）显式回退到 `O_CREAT|O_EXCL` 独占创建；写入失败清理目标；保留旧格式。
  - `ArtifactStore.save_result()`：同一 root 的进程内线程锁（跨实例共享）+ 跨进程 `fcntl.flock`（`<root>/.artifact_store.lock`，无 `fcntl` 平台仅线程锁并明确说明）覆盖完整 critical section（检查 → 发布 result → 写 artifacts → 更新 index）；artifact/index 均使用唯一临时文件 + 原子 `replace`；异常时回滚新发布的 result、删除/恢复 artifact 文件（尽力回滚，非跨文件 crash 事务；已在 docstring 明示）。
  - 新增并发测试：同 `result_id` 多线程（独立 store 实例）仅一个成功、其余抛 `ResultImmutabilityError`；不同 `result_id` 多线程全部成功且 index 不丢失；直接 `AnalysisResult.save` 竞态独占；多进程同/不同 `result_id`；index 写入失败回滚且重试成功；硬链接不支持时的 `O_EXCL` 回退。
- **Blocker 2 — 版本化迁移**：
  - `bioa/db/migrations.py` 定义显式冻结的 v1 baseline：`BASELINE_SCHEMA`（17 表列清单）与 `BASELINE_DDL`（17 表 DDL）；`BASELINE_SCHEMA_VERSION = 1`。
  - `validate_schema(engine, version=...)` 按实际/目标版本校验：v0/v1 用冻结 baseline，>1 原本用当前 ORM metadata（已在 WP2-A 改为版本化冻结快照 `SCHEMA_SNAPSHOTS`，见 Session WP2-A）；legacy v0 先按 v1 baseline 校验再标记 1；迁移前按当前版本校验、迁移后再校验目标版本。
  - fresh DB 用 `BASELINE_DDL` 建 v1 baseline 并写 `user_version=1`，再按序执行已注册迁移（每个迁移在同一事务内更新 `user_version`），不再 `create_all()` 最新 metadata 直接跳到 `CURRENT_SCHEMA_VERSION`。
  - 新增测试：显式 baseline schema 与 fresh v1 DB 一致；v1 DB + 未来 ORM 表 + migration v2 成功迁移且数据保留；legacy v0 + 未来 ORM 表；fresh DB 多版本迁移按序执行/幂等/基线先创建。
- **WP1 改进**：
  - **BH 容差**：`skills/differential_expression/validation/expected/expected_results.yaml` 的 `bh_absolute_tol` 从 `1.0e-300` 改为 `0.0`，保留 `bh_relative_tol: 1.0e-6`（非零 BH 值相对比较；max_rel_diff 约 1.85e-15，`abs_tol=0.0` 下仍通过；不削弱断言）。
  - **数据集哈希校验**：`hash_verification.py` 新增 `verify_report_datasets()`/`is_report_datasets_stale()`；`validate_skill_report()` 重新计算报告中每个 `datasets[]` 条目（fixtures 与 expected_results 文件）的 SHA-256；文件修改、缺失、无 path/sha 记录或错误记录哈希均使报告 `STALE`（不静默视为有效）；JSON `hash_checks["datasets"]` 暴露详情。新增 6 个测试。
  - **package_hash 包含 resources**：精确规则见 `bioa/skills/base.py` docstring 与 ADR-005：允许列表仅 `skill.md` + 声明的 entrypoint + `lib/**` + `resources/**`；排除 `validation/`、`tests/`、`fixtures/`、`expected/`、`outputs/` 等非允许顶层目录，以及 `__pycache__`/`.git`/`.pytest_cache`/`.mypy_cache`/`.ruff_cache`、隐藏文件、`.pyc/.pyo/.tmp/.swp/.swo/.bak/~`；`contract_hash()` 语义不变。新增资源变更使报告 STALE 的测试与排除规则测试。
  - **DE L2 覆盖**：`skill_suites.py` 新增 `l2_volcano_renderer_input`（必需绘图字段 `gene/logFC/pvalue/padj`、点数量与 `DE_result.csv` 行数一致、Python volcano renderer 输入来源/上下调/NS 计数与结果表一致，不做像素比较）与 `l2_method_integrity`（不支持的 `method` 显式拒绝且无输出；显式请求 `edger` 时 summary `method`/`requested_method` 保持 edger，无静默替换）。
  - 重新生成全部 6 份验证报告（新 dataset sha256、新 package hash、DE 新测试记录、BH tol 0.0）。

### Session WP2-A — Visualization Persistence（已完成）

已实现 WP2-A Task 1–4（4 个 commit，见 §9）与 Task 5 文档/聚焦验证；范围仅限持久化基础，未实现 WP2-B/C/D。

- **Task 1 — 冻结 schema 快照 + 可视化表 + migration v2**（`6c7be1c`）：
  - `bioa/db/migrations.py`：`SCHEMA_SNAPSHOTS`（v1 = `BASELINE_SCHEMA` 17 表；v2 = `V2_SCHEMA` = v1 + `visualizations` + `visualization_versions`）；`CURRENT_SCHEMA_VERSION = 2`；移除了运行时 ORM/`Base.metadata` 校验，`expected_schema_for_version()` 仅查冻结快照，缺失抛 `SchemaMigrationError`。
  - `_validate_snapshot_coverage()` 在每次 `migrate_database()` 开头校验 `1..CURRENT` 快照齐全且 `2..CURRENT` 每个版本恰有一个迁移；缺失/重复抛 `SchemaMigrationError`。
  - Fresh DB：冻结 v1 `BASELINE_DDL` → `user_version=1` → 顺序迁移到 v2（每步 `engine.begin()` 同事务写 `user_version`）；legacy v0 先按 v1 快照校验再升级；已有 v1/v2 按实际版本快照校验；额外表/列容忍，缺表/缺列/更新版本拒绝。
  - Migration v2 `_add_visualization_tables`：幂等 `CREATE TABLE IF NOT EXISTS`，含 FK 与 `uq_viz_version_number UNIQUE(visualization_id, version_number)`。
  - `bioa/db/models.py`：新增 `Visualization` / `VisualizationVersion` ORM（`viz-` / `vviz-` 默认 id）；ORM 不参与迁移校验。
- **Task 2 — 不可变可视化版本 repository**（`955158d`）：
  - `bioa/visualization/errors.py`、`versioning.py`、`models.py`（`new_version_id`）。
  - 只提供创建/读取 API（`create_visualization`、`create_version`、get/list、`restore_version`、`version_spec`），没有版本 update/delete API；版本行只插入；仅 `visualizations.current_version_id/current_version_number/updated_at` 可变。
  - `restore_version` 只切换当前指针，不改历史；恢复后新建版本形成分支（parent = 恢复的当前版本，version_number = `max+1`）。
  - Chart identity：一个 visualization 固定一个 `chart_type`；spec 的 `chart_type`/`analysis_result_id`/`visualization_id` 必须匹配，否则拒绝。
- **Task 3 — 并发版本创建控制**（`f5a403f`）：
  - `visualization_write_lock`：按 visualization 的进程内 `threading.Lock` + 可选 `lock_root` 下 `fcntl.flock`（`.viz_<id>.lock`）跨进程锁；`lock_root=None` 或无 `fcntl` 时仅线程锁（已在文档注明）。
  - 写函数拥有短 SQLite `BEGIN IMMEDIATE` 事务（先回滚调用方未提交事务；locked/busy 有界重试），在锁内重新读取状态，校验 `expected_parent_version_id` / `expected_version_number`，分配 `max+1` 并更新 current 指针；冲突/唯一约束竞争抛 `VisualizationVersionConflictError`（携带 expected/actual 属性）。渲染在事务外。
  - 新增线程与 4 子进程跨进程并发测试、restore-then-branch 测试。
- **Task 4 — ownership/integrity 校验与初始 v1 publisher gate**（`449ea34`）：
  - `bioa/visualization/service.py`：`load_and_validate_result_artifact` 校验 project 存在、result 属于 project、artifact 属于 result、文件存在且为普通文件、分块计算 SHA-256；recorded checksum 与 `data_ref.content_hash` 同时缺失或 recorded 不匹配抛 `VisualizationDataIntegrityError`，`data_ref.content_hash` 不匹配抛 `VisualizationStaleError`，所有权失败抛 `VisualizationOwnershipError`；`normalize_sha256` 接受裸 hex / `sha256:` 前缀并规范为小写。
  - `create_initial_visualization`：先校验 ownership/integrity 与 spec，预生成 `version_id`，在**任何 DB 写入之前**调用注入的 `publisher(PublicationRequest)`；publisher 异常原样传播，返回类型/字段非法抛 `VisualizationValidationError`，均不留 DB 行且可重试；成功后以同一 `version_id` 持久化 visualization 与不可变 v1。未提供 `analysis_result_id` 时从 `data_ref.artifact_id` 推断（未知/歧义抛 `VisualizationOwnershipError`）。
- **文件改动（WP2-A）：** `bioa/db/migrations.py`、`bioa/db/models.py`、`bioa/visualization/{errors.py,versioning.py,service.py,validators.py,models.py,__init__.py}`、`tests/test_db_migrations.py`、`tests/test_wp2_{persistence,concurrency,service}.py`、`docs/engineering/{ADR-002,ADR-003,BIOA_2_WORK_MEMO}.md`。
- **Final review fix wave（2026-12-30）：**
  - Ownership 路径 containment：`load_and_validate_result_artifact` 在解析 symlink 后要求 artifact 路径位于 `store_root`、项目 `data_root` 或显式 `allowed_roots` 之内（拒绝跨项目路径、`../` 与 symlink escape）；`load_and_validate_result_artifact` / `create_initial_visualization` 新增向后兼容的可选 `allowed_roots` 参数。
  - `data_ref.content_hash` 持久化规范化：service 与 repository 写路径均将合法 bare/uppercase hash 规范为小写 `sha256:<hex>` 并返回副本（不修改调用方 spec）。
  - 推断路径的损坏 artifact metadata/index 读取错误包装为 `VisualizationDataIntegrityError`；未知或歧义 artifact 仍抛 `VisualizationOwnershipError`。
  - 新增并发测试：`create_visualization` + `create_version` 竞争无孤儿版本/错误 current 指针；并发重复 `create_visualization` 仅一个成功、其余验证错误且无孤儿行。
  - 新增测试后聚焦计数更新为 83（迁移 17 + WP0 兼容 25 + WP2 持久化 18 + 并发 8 + service 15）。
- **限制（WP2-A 范围外）：** 真实渲染器与 staged filesystem publication（唯一 staging 渲染 → hash/校验 → 提交、孤儿清理）属于 **WP2-C1**；operation/intent taxonomy 与 spec patch 属于 WP2-B；agent/TUI/历史/导出路由属于 WP2-D；`bioa/presentation/rerender.py` 行为未改。在 WP2-A 阶段 WP2-B/C/D 尚未开始（后续 WP2-B/C1/C2 已完成，见下文），真实 `data/bioa.db` 未被读取或修改。

### Session WP2-B — Visualization Operation Model（已完成）

已实现 WP2-B Task 1–4（4 个 commit，见 §10）；范围仅限 operation taxonomy、patch allowlist、intent schema/确定性解析与 spec patch 应用，未实现渲染器、adapter、staged publication、版本落库接线或 agent/TUI 路由；在 WP2-B 阶段 WP2-C/D 尚未开始（后续 WP2-C1/C2 已完成，见下文）。

- **Task 1 — Reference line / annotation schema 与 spec 校验**（`002f7a6`）：
  - `bioa/visualization/models.py`：新增 `ReferenceLines`（`padj_threshold` ∈ [0,1]、`logfc_threshold` ≥ 0，数值或 None，拒绝 bool/str；`extra="forbid"`）与 `VisualizationAnnotations`（`highlight_genes` 去空白/去重/非空字符串列表，`top_n_up`/`top_n_down` int ≥ 0，`reference_lines` 结构校验；`extra="forbid"`）。
  - `bioa/visualization/validators.py`：`validate_visualization_spec`/`spec_issues` 校验 `annotations`（含 `model_copy(update={"annotations": ...})` 路径）。
  - `bioa/visualization/errors.py`：新增 `VisualizationPatchError`（`VisualizationValidationError` 子类）；`__init__.py` 导出。
- **Task 2 — Operation taxonomy / Patch Allowlist / apply_patch**（`f8ebd5f`）：
  - `bioa/visualization/operations.py`：`VisualizationOperation`（STYLE_UPDATE / DISPLAY_FILTER / PLOT_TRANSFORM / ANNOTATION_UPDATE / CHART_TYPE_CHANGE / ANALYSIS_UPDATE / NEW_ANALYSIS）、`VisualizationControl`（CREATE_VISUALIZATION / RESTORE_VERSION / LIST_VERSIONS / EXPORT）、`EXECUTABLE_OPERATIONS`（前四者）、`ANALYSIS_OPERATIONS`（ANALYSIS_UPDATE / NEW_ANALYSIS）、`COMPATIBLE_CHART_CONVERSIONS = {}`（MVP 无原地跨图表转换；chart identity 保持一 visualization 一 chart_type）。
  - `allowed_patch_paths(chart_type)`：`style.*` 严格来自 `StyleSpec` 字段（排除 legacy `highlight_genes`），无第三套样式词表；volcano 追加 `filters.display_only.{max_padj,min_abs_logfc}` 与 `annotations.{reference_lines.padj_threshold,reference_lines.logfc_threshold,highlight_genes,top_n_up,top_n_down}`；其他 chart 仅 `style.*`；`transforms.*` MVP 无允许路径。
  - `validate_patch`：拒绝禁止路径（`analysis_result_id`/`data_ref`/`chart_type`/`parameters` 及子路径）、未知路径、operation 前缀不匹配、空 patch、越界/非法值；返回深拷贝规范化结果且不改调用方 mapping。`apply_patch` 推断唯一 operation，深拷贝并返回新 `VisualizationSpec`，旧 spec 不变；`annotations.reference_lines.*` 与 `filters.display_only.*` 独立嵌套/独立更新（reference lines 不隐藏点；display filter 不移动参考线）。
- **Task 3 — Intent schema 与确定性解析器**（`7f88e2e`）：
  - `bioa/visualization/intent.py`：`VISUALIZATION_INTENT_SCHEMA_VERSION = "bioa.visualization_intent/v1"`；`VisualizationIntent`（`extra="forbid"`，字段 `operation`/`control` 互斥、`target_visualization_id`、`target_chart_type`、`patch`、`control_args`、`confidence` ∈ [0,1] finite、`needs_clarification`/`clarification_question`、`raw_user_request`/`normalized_request`）。规则：澄清需问题且无 patch；executable 操作非澄清时需非空 patch；analysis 操作无 patch；`CHART_TYPE_CHANGE` 需合法且不同于当前 chart 的 target 且无 patch；control 意图无 patch，`CREATE_VISUALIZATION` 需 target chart 且无 args，`RESTORE_VERSION` 恰一 selector（`previous=True` / `version_number` int ≥ 1 / `version_id` 非空），`LIST_VERSIONS` 无 args，`EXPORT` 默认 `{"format":"svg"}`（svg/png/pdf/tiff）。
  - `validate_intent` 对 executable operation 经 `validate_patch` 校验（要求 `chart_type`，返回规范化副本）；`apply_intent` 仅应用已校验 executable intent 并返回新 spec；澄清/control/`CHART_TYPE_CHANGE`/`ANALYSIS_UPDATE`/`NEW_ANALYSIS`/非法 intent 全部抛 `VisualizationPatchError` 且不改旧 spec。
  - `parse_visualization_intent` 为确定性规则解析（无需 LLM，不调用 R/SkillExecutor/agent/UI）：控制意图、analysis/new-analysis/chart-type change、阈值三分类（reference lines / display filter / scientific recalculation / 裸阈值澄清）、样式（主题/色板/颜色短语→`style.*_color`/字体/网格/尺寸/标题）、标注（高亮/清除/top-N/additive 合并）；裸阈值与冲突/混合请求返回 `needs_clarification=True`、一个问题、空 patch。
- **Task 4 — 集成/边界测试、文档与聚焦验证**（本 docs commit）：
  - `tests/test_wp2_operations.py` 由 59 增至 79 个测试（final fix wave 后 87），新增真实缺口：highlight 完整 parse → validate_intent → apply_intent 链路（含 additive/清除/旧 spec 不变/其他字段保留）；clarification/混合请求无 patch 且 `apply_intent` 拒绝；crafted intent 的禁止路径/越界/operation 不匹配经 `validate_intent`/`apply_intent` 拒绝；坏输入类型；WP0 风格 spec、JSON 往返（WP2-A persistence 形状）与 `model_copy(update={"annotations": ...})` 兼容及 reference_lines/display filter 独立性。
  - 更新 `docs/engineering/ADR-002-visualization-separation.md`：记录 WP2-B operation taxonomy、`bioa.visualization_intent/v1`、Patch Allowlist、reference lines vs display filters vs scientific recalculation（owner review revision 3 语义）、`COMPATIBLE_CHART_CONVERSIONS={}`/chart identity、控制意图、无第三套样式词表、可视化 intent 不调用 R；并修正 WP2-A 测试计数为实际 18/8/15。
- **Final review fix wave（2026-12-30，code/test commit `467b733` + 本 docs commit）：**
  - 4 个 Important：阈值 `从 X 改为 Y` 取新值（reference line/display filter，padj/logFC）；标题 payload 从样式检测中屏蔽，裸 theme/palette 名称需样式 cue（`深色背景`/`nature 风格` 等保留）；restore 版本选择器必须带恢复动词，LIST/EXPORT 优先于版本号 fallback，支持 `撤销`/`上一个版本`/`上一版`；网格与标签旋转否定支持双向词序。
  - 健壮性：`ReferenceLines` 拒绝非有限数与巨大 int（`OverflowError` 转 `ValidationError`）；`validate_intent` 重校验与解析 metadata 错误统一包装为 `VisualizationPatchError`；`spec_issues` 的 display_only 拒绝 bool/NaN/Inf；支持 `取消 highlight`、科学计数法阈值（`1e-5`/`2.5e-3`）与共享单值多 key 阈值返回澄清。
  - 测试：`tests/test_wp2_operations.py` 79 → 87（新增 8 个回归测试）；`ADR-002` 修正 named-color/range/`CHART_TYPE_CHANGE` 措辞与计数，`__init__.py` docstring 更新为 WP0/WP2-A/WP2-B。
- **文件改动（WP2-B）：** `bioa/visualization/models.py`、`validators.py`、`errors.py`、`operations.py`（新增）、`intent.py`（新增）、`__init__.py`、`tests/test_wp2_operations.py`（新增）、`docs/engineering/{ADR-002,BIOA_2_WORK_MEMO}.md`。
- **未触碰/范围外：** 真实 `data/bioa.db` 未被读取或修改；未改 `bioa/presentation/rerender.py`、`project_chat.py`、科学代码、`AnalysisResult` schema、DB/migration；未运行 R/conda 测试、`tests/test_visualization_style.py`、`tests/test_phase5_step3_execution.py` 或全量套件（由 controller 在隔离环境验证）。

### Session WP2-C1 — Volcano MVP（已完成）

已实现 WP2-C1 Task 1–5（Task 1–4 共 5 个 commit，含 Task 3 review fix，见 §11；Task 5 导出 API/测试/文档/验证为本 commit）；范围仅限 Volcano adapter/registry、renderer 语义扩展、staged publication/reconcile/regeneration、create/apply-intent/restore 服务流与 export copies；未实现 WP2-C2/C3/D、agent/TUI 路由或其他图表；真实 `data/bioa.db` 未被读取或修改。

- **Task 1 — Volcano data adapter 与 chart registry**（`1b91cee`）：
  - `bioa/visualization/data.py`：`ADAPTER_VERSION = "bioa.viz_adapter/v1"`；`ResultArtifactSource` Protocol、`VisualizationData` frozen dataclass（`to_table()` 返回行副本）、`ChartAdapter` ABC、`VolcanoAdapter`。校验 gene/logFC/padj 必需列（别名大小写/分隔符不敏感），无效/非有限行跳过计入 `n_invalid_skipped`；缺列/无有效行时 `validate` 返回 issues、`load` 抛 `VisualizationDataIntegrityError`；display-only filters（`max_padj`/`min_abs_logfc`）只过滤内存可见行，不改源文件/`AnalysisResult`；reference lines 默认取 `AnalysisResult.summary` 再 `parameters`（`padj_cutoff`/`lfc_cutoff`，fallback `0.05`/`1.0`，`source="result_default"`），`annotations.reference_lines` 覆盖为 `source="spec"`；计数不变量 `n_total == n_visible + n_filtered_out`（有效行）。
  - `bioa/visualization/registry.py`：`ChartRegistration(chart_type, adapter, renderer_name, adapter_version)`、`register_chart`、`get_chart_registration`（未知 chart 抛 `VisualizationValidationError`）、`supported_visualization_charts`；仅注册 `volcano`（renderer `"volcano"`）。
- **Task 2 — Volcano renderer reference lines / labels / metadata**（`c423804`）：
  - `bioa/presentation/renderers/volcano.py`：复用既有 SVG renderer/`FigureArtifact`，接受 `VisualizationData.to_table()` 的 `(header, rows)`；`reference_lines` 决定参考线与视觉分类（`padj <= padj_threshold` 且 `abs(logFC) >= logfc_threshold`），不隐藏点；缺失/非法字段回退 legacy `padj_cutoff`/`lfc_cutoff` 参数与默认 `0.05`/`1.0`；`labeled_genes` 为 highlight genes（style+params）与 top-N Up/Down（`-log10(padj)` 降序、gene 升序）排序去重并集；`top_n_up`/`top_n_down` 规范为非负整数；`extra_metadata` 合并进 `FigureArtifact.metadata` 与 SVG `<!-- bioa-metadata: ... -->` 注释，核心 provenance/count 键不可被额外 metadata 覆盖；空/非数值表抛 `ValueError("volcano: no numeric DE rows")`。
- **Task 3 — Staged publication / reconcile / regeneration**（`14db83b` + review fix `5cc51b6`）：
  - `bioa/visualization/publication.py`：`canonical_artifact_path` → `<output_root>/visualizations/<viz_id>/v<n>/<renderer>.svg`；staging 位于 `output_root/visualizations/.staging/render-*`；`render_to_staging` 在 DB 写事务外渲染，校验 SVG XML 与必需 metadata（visualization/version/analysis result IDs、`spec_schema_version`、`data_ref` canonical hash、adapter/renderer、`analysis_rerun=False`、counts、`labeled_genes`），原子写 staged 字节并记录 SHA-256；`publish_staged_version` 校验 staged bytes/spec/canonical layout，在 per-visualization lock + 短 `BEGIN IMMEDIATE` 事务内以 hardlink（`O_CREAT|O_EXCL` fallback，不覆盖）独占发布 canonical 文件并插入不可变版本行/current 指针，回滚/提交失败清理新文件，staging 总在 `finally` 清理；明确**不声称跨文件系统或 SQLite/文件系统原子性**。
  - `reconcile_visualization_artifacts` 清理 stale staging 与未被引用 orphan 文件、保留所有被引用文件、报告缺失引用文件，只读版本行；`regenerate_version_artifact` 从校验后的源数据+spec（含重放记录的非核心 extra metadata）确定性重渲染，要求 SHA-256 与记录一致，原子恢复缺失/损坏 canonical，hash 不一致抛 `VisualizationArtifactIntegrityError` 且不覆盖，绝不改版本行。
  - `bioa/visualization/errors.py` 增加 `VisualizationPublicationError` / `VisualizationArtifactIntegrityError`；`versioning.py` 增加 `pre_commit` 钩子与显式 `version_id`；review fix `5cc51b6`：`source_result_id` 强制等于 `analysis_result_id`、content hash 规范化、regeneration extra metadata 重放、`_validate_staged_for_publish` 全量校验。
- **Task 4 — Volcano service create / apply intent / restore**（`028199e`）：
  - `bioa/visualization/service.py`：`create_visualization_from_result`（ownership/hash/spec 校验→adapter→staging→publish v1）；`apply_visualization_intent`（校验/应用 executable intent，重校验源数据，tamper→`VisualizationStaleError`，以 expected parent/number 乐观并发发布下一版本，reference lines/display filters 独立，澄清/控制/analysis/chart-change 拒绝，无 R）；`restore_visualization_version`（按 number/id 解析当前 viz 内版本，缺失/损坏 canonical 先 regenerate，仅切换 current 指针；后续版本在 `max+1` 分支）。`__init__.py` 增加导出。
- **Task 5 — Export copies、文档与验证**（本 commit）：
  - `bioa/visualization/exporters.py`（新增）：`EXPORT_FORMATS = ("svg", "png", "pdf", "tiff")`；frozen `ExportResult`（`visualization_id`、`version_id`、`version_number`、`analysis_result_id`、`formats`、`metadata`）；`export_visualization(db, *, visualization_id, out_dir, store_root, output_root, version_id_or_number=None, formats=("svg",), allowed_roots=None, lock_root=None)`。版本解析：`None`→current，`int`→该 visualization 的 version_number，`str`→属于该 visualization 的 version_id；非法/越界/外部/缺失→`VisualizationValidationError`。formats 小写+lstrip `.`、去重、非空且属于 `EXPORT_FORMATS`，否则 `VisualizationValidationError`。
  - 校验 canonical SVG ref path+sha256；缺失/损坏调用 `regenerate_version_artifact` 并复验；校验嵌入 `bioa-metadata` IDs（若存在）；`ExportResult.metadata` 含 `analysis_result_id`/`visualization_id`/`version_id`/`version_number`/`spec_schema_version`/`adapter_version`/`renderer`/`analysis_rerun=False` 及记录 metadata。导出目标 stem `f"{visualization_id}_v{version_number}"`；canonical SVG 原 bytes 经 `out_dir` 内隐藏 staging 目录 + 原子 `os.replace` 写入（`<stem>.svg` 与 canonical 字节完全一致）；非 svg 格式用现有 `FigureArtifact(renderer=..., svg=..., metadata=...).export(...)` 转换；转换失败或缺少外部 converter 抛 `VisualizationPublicationError` 并清理本次新建 partial 文件。导出永不创建/修改/删除 `visualizations`/`visualization_versions` 行或新版本，除缺失/损坏 canonical 的确定性恢复外不改 canonical；副本独立于 `out_dir`。
  - `tests/test_wp2_export.py`（5 tests）；docs 更新 `ADR-002`（WP2-C1 章节）与本备忘录。
- **文件改动（WP2-C1）：** `bioa/visualization/{data.py,registry.py,publication.py,service.py,exporters.py,__init__.py}`、`bioa/visualization/{errors.py,versioning.py}`、`bioa/presentation/renderers/volcano.py`、`tests/test_wp2_{volcano_mvp,render_persistence,export}.py`、`tests/test_wp2_persistence.py`、`docs/engineering/{ADR-002,BIOA_2_WORK_MEMO}.md`。
- **未触碰/范围外：** 真实 `data/bioa.db` 未被读取或修改；未改 DB/migration/schema、`bioa/presentation/rerender.py`、`project_chat.py`、科学代码、`AnalysisResult` schema；未运行 R/conda 测试、`tests/test_phase5_step3_execution.py` 或全量套件（由 controller 在隔离 sanitized 环境验证）；在 WP2-C1 阶段 WP2-C2/PCA、WP2-C3/enrichment、WP2-D 均未开始（WP2-C2 后续已完成，见 §12）。

---

## 2. WP0/WP1 新增与修改文件（已包含在 Commit 1/2；WP2-A 文件见 Session WP2-A 与 §9）

### 生产代码修改
- `bioa/results/models.py`
  - 新增 `ResultImmutabilityError`、`SUPPORTED_ANALYSIS_RESULT_SCHEMAS`。
  - `AnalysisResult` 增加 `analysis_result_id` 只读属性别名；兼容旧 payload（缺失 schema_version、`analysis_result_id`/`id`、嵌套 `skill.name/version`）；拒绝未知 schema version。
  - `ArtifactRecord` 兼容旧 artifact 字段别名（`path`/`sha256`/`kind`/`artifact`）。
  - `AnalysisResult.save()` 改为写一次（存在则抛 `ResultImmutabilityError`，原子 temp+replace）。
- `bioa/results/artifact_store.py`
  - `save_result()` 增加写一次保护：结果文件或 index 已存在同 `result_id` 时抛 `ResultImmutabilityError`，不改动任何文件。
- `bioa/results/__init__.py` 导出 `ResultImmutabilityError`。
- `bioa/presentation/rerender.py`
  - **移除对已存储 AnalysisResult 的原地更新/保存**（不再改 parameters/summary/artifacts/provenance）。
  - 展示更新改为写入 DB `provenance_records`（`record_type="presentation_update"`）+ 现有 `artifacts` 行 + 项目记忆（`latest_artifact:*`、`latest_presentation:*`、`params:*`、`summary:*`）。
  - `_previous_params` / `_previous_summary` 改为项目记忆覆盖旧结果 presentation 状态，保持多轮样式微调；lineage 从 `latest_presentation` 延续。
  - 返回的 `update.artifacts` 仍合并未改动的表格/摘要产物与最新图件。
- `bioa/services.py`
  - `init_runtime()` 从 `Base.metadata.create_all()` 改为 `migrate_database(db_base.engine)`。
- `bioa/skills/base.py`
  - 保留 `contract_hash()` 原有语义（`skill.md` 裸 SHA-256 hex）。
  - 新增 `entrypoint_hash()`、`package_hash()`（`sha256:<hex>` 格式，供 WP1 validation 绑定使用）。
- `bioa/cli.py`
  - 新增 `--validate-skill` / `--validate-skill-execute` / `--write-validation-report` / `--validate-skill-level`（别名 `--level`）及对应输出（含 `--json`）。
- `scripts/ci_check.sh`
  - 新增 `[2/4] Skill validation report hash audit`，逐个校验已有报告的哈希/状态。

### 新增生产代码
- `bioa/visualization/__init__.py`
- `bioa/visualization/models.py`：`VisualizationSpec`（`bioa.visualization_spec/v1`）、`VisualizationDataRef`、`VisualizationFilters`、`RendererConfig`；`style` 直接复用 `bioa.presentation.style.StyleSpec`。
- `bioa/visualization/validators.py`：`validate_visualization_spec()`、`spec_issues()`、`ensure_valid_spec()`、`VisualizationSpecError`。
- `bioa/visualization/legacy.py`：`load_legacy_visual_metadata()`、`legacy_metadata_to_spec()`，读取 `bioa.visual_metadata/v1`（width/height → figure_width/figure_height，highlight_genes 等）。
- `bioa/db/migrations.py`：`CURRENT_SCHEMA_VERSION = 1`、`BASELINE_TABLES`（17 表）、`Migration`、`SchemaMigrationError`、`get_schema_version()`、`validate_schema()`、`migrate_database()`。
- `bioa/validation/validation_levels.py`
- `bioa/validation/validation_report.py`
- `bioa/validation/hash_verification.py`
- `bioa/validation/skill_suites.py`
- `bioa/validation/skill_validator.py`
- `skills/explore_data/validation/`、`skills/normalize_expression/validation/`、`skills/deg_heatmap/validation/`、`skills/enrichment_analysis/validation/`、`skills/gsea_prerank/validation/`、`skills/differential_expression/validation/`：
  - 各含 `validation_report.yaml`、`fixtures/input/`、`expected/expected_results.yaml`。

### 新增文档
- `docs/engineering/BIOA_2_ARCHITECTURE.md`
- `docs/engineering/ADR-001-analysis-result-immutability.md`
- `docs/engineering/ADR-002-visualization-separation.md`
- `docs/engineering/ADR-003-db-migration.md`
- `docs/engineering/ADR-004-renderer-strategy.md`
- `docs/engineering/ADR-005-skill-validation-levels.md`（含 WP0 helpers 与 WP1 实现说明；本次补充 `--level` 与 CI hash audit）

### 测试
- 新增 `tests/test_wp0_compatibility.py`（AnalysisResult 首次写入/拒绝覆盖/旧结果读取、旧 visual metadata 读取与转换、VisualizationSpec 校验、Skill hash helpers）。
- 新增 `tests/test_db_migrations.py`（旧库副本迁移、fresh 初始化、init_runtime 接入、行保留、重复执行、缺列报错、未来版本拒绝、未来有序迁移）。
- 新增 `tests/test_wp1_validation.py`（28 个测试，见 Session C）。
- 修改 `tests/test_phase5_step3_execution.py::test_rerender_preserves_result_run_and_artifact_lineage`：断言 AnalysisResult 字节/字段不变，图件 lineage 和 `presentation_update` provenance 在 DB/返回 payload 中验证。

---

## 3. 已批准/已实现的关键设计

- **ADR-001：** ArtifactStore 是 AnalysisResult 唯一真相；不加 `analysis_results` 表；写一次；旧结果可读；rerender 不改 AnalysisResult。
- **ADR-002：** `bioa/visualization/` 是可视化领域层；复用 `bioa/presentation` 渲染器与 `StyleSpec`；WP0 只做最小 spec + 校验 + 旧 metadata reader；不做 Plotly / 新 SVG / 完整 intent parser / 历史服务。
- **阈值语义：** display filter/threshold 属于 VisualizationSpec，不得改 AnalysisResult；统计方法/contrast/科学筛选参数变化需新分析提案；歧义澄清。
- **ADR-003：** SQLite `PRAGMA user_version` + 有序 Python 迁移；只做 additive；fresh 建表后才标记版本；旧库先校验表/列，缺表缺列报 `SchemaMigrationError`，不在已有库上 `create_all`；真实 `data/bioa.db` 未被修改（`user_version=0`，17 表）。
- **ADR-004：** ggplot2 保留静态渲染、Python SVG 保留细化渲染、Plotly 可选且 WP0 不引入；不新增样式词表。
- **ADR-005：** `contract_hash` 语义保持；新增 `entrypoint_hash` / `package_hash`；WP1 实现报告 schema、stale 检测、可执行 L1/L2 套件与 `--validate-skill`。
- **WP1 验证报告字段：** `bioa.skill_validation/v1` 采用扁平字段（`skill_name` / `skill_version` / `validation_level` / `validation_status` / `validated_at` / 三类哈希 / `test_suite` / `datasets` / `expected_results` / `observed_results` / `tolerances` / `environment` / `reviewer` / `notes`）；解析器严格校验并拒绝未知字段。
- **`--level` 语义：** 作为最低级别要求：要求报告状态 VALID 且 `validation_level >= 指定级别`，否则 `FAILED`（exit 1）；非法级别 exit 2。不改变套件执行级别。

---

## 4. 测试结果（已实际执行）

### WP1 / WP0 新增测试
```bash
.venv/bin/python -m pytest -q --tb=short tests/test_wp1_validation.py
# 28 passed in 45.58s

.venv/bin/python -m pytest -q --tb=short tests/test_wp0_compatibility.py tests/test_db_migrations.py
# 24 passed in 1.81s
```

### WP1 相关聚焦回归
```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_de_skill_e2e.py tests/test_scientific_qc.py \
  tests/test_skills_contract.py tests/test_skills_registry.py \
  tests/test_skill_engine.py tests/test_skill_md.py \
  tests/test_skill_capability_matrix.py tests/test_skill_capability_engineering.py \
  tests/test_capability_resolution_and_verdict.py \
  tests/test_cli_bioa.py tests/test_cli_phase3.py tests/test_skill_guide.py
# 103 passed in 195.44s (0:03:15)
```

### 验证套件实际执行（`--validate-skill-execute`）
- `differential_expression`：exit 0，L2，全部测试通过（contract、L1 输入/错误处理、L1 功能执行、L1 provenance、L2 统计已知答案、L2 可复现性）。
- `explore_data`、`normalize_expression`、`deg_heatmap`、`enrichment_analysis`、`gsea_prerank`：exit 0，L1，全部测试通过。
- 调用无 LLM key 依赖。

### 静态验证/审计
- `.venv/bin/python -m bioa.cli --validate-skill <skill> --json`：
  - 6 个技能 `VALID`（`differential_expression` L2；其余 5 个 Wave A L1）。
  - 其余 21 个技能 `NOT_VALIDATED`（exit 1）。
- `.venv/bin/python -m bioa.cli --validate-skill differential_expression --level L2 --json` → exit 0 / VALID。
- `.venv/bin/python -m bioa.cli --validate-skill explore_data --level L2 --json` → exit 1 / FAILED（`validation level L1 is below required L2`）。
- `.venv/bin/python -m bioa.cli --audit-skills --json`：27 技能，0 error / 0 warning。
- `.venv/bin/python -m bioa.cli --doctor`：通过（仅 mamba/conda warn）。
- `scripts/ci_check.sh` 的报告哈希审计循环：全部 6 个报告通过。

### Final review 实测（2026-12-30，本地 WSL2 环境）

环境与命令前提见本文头部：Python 3.13.12（本地 miniconda + `.venv` site-packages）；R 使用 Windows R 4.5.0（`/tmp/bioa-rbin/Rscript` 转发），R 相关测试需 `WSLENV="BIOA_WORKSPACE/p:BIOA_SKILL_DIR/p:BIOA_RANDOM_SEED"`。`--doctor` 输出：整体可用；仅 R 环境/profile 未创建 warn。

#### 聚焦测试（实际执行）
```bash
.venv/bin/python -m pytest -q --tb=short tests/test_wp0_compatibility.py tests/test_db_migrations.py
# 24 passed in 1.38s
.venv/bin/python -m pytest -q --tb=short tests/test_wp1_validation.py
# 28 passed in 82.27s
.venv/bin/python -m pytest -q --tb=short tests/test_phase5_step3_execution.py -k rerender_preserves
# 1 passed (with WSLENV)
```
- `.venv/bin/python -m bioa.cli --audit-skills --json`：`ok=true, n_skills=27, n_errors=0, n_warnings=0`（exit 0）。
- `.venv/bin/python -m bioa.cli --benchmark --json --benchmark-out /tmp/bioa_benchmark_review.json`：8/8 passed，metrics 全 1.0（exit 0）。
- CI 报告哈希审计（`ci_check.sh` step 2 循环）：6 个有报告的技能全部 exit 0 / VALID；其余 21 个 NOT_VALIDATED（exit 1）符合预期。
- `--validate-skill differential_expression --level L2 --json` → exit 0 / VALID；`--validate-skill explore_data --level L2 --json` → exit 1 / FAILED（`validation level L1 is below required L2`）。

#### 全量测试（89 文件 / 781 用例，拆两组并发）
```bash
# 实际执行（两组并发；A=43 files/353 tests，B=46 files/428 tests）
.venv/bin/python -m pytest -q --tb=short $(cat /tmp/review_groupA.txt)
# 349 passed, 4 failed in 1303.07s (0:21:43)
.venv/bin/python -m pytest -q --tb=short $(cat /tmp/review_groupB.txt)
# 411 passed, 17 failed in 1511.75s (0:25:11)
# 合计原始结果：760 passed, 21 failed (0 skipped)
```
21 个失败全部定位为本地 WSL2/云端拉取环境差异，不是 WP0/WP1 逻辑回归：
- **7 个 CLI 子进程测试**（`tests/test_beginner_usability.py::test_cli_new_creates_project_and_exits`、`tests/test_claude_ux.py::test_classic_cli_starts_blank_and_supports_cd`、`tests/test_cli_bioa.py` 5 个）：`.venv` 的 editable finder 仍映射云端 `/root/r_agent/BioA`，`PermissionError: .../root/r_agent/BioA/bioa/__init__.py`。修复本地 `.venv/lib/python3.13/site-packages/__editable___bioa_0_2_0_finder.py` 的 MAPPING 为 `/home/dongl/BioA/bioa` 后重跑：前 2 个 `2 passed`，`test_cli_bioa.py` `6 passed`。
- **2 个 TUI `/copy` 测试**（`tests/test_tui.py::test_tui_copy_selection_and_slash_copy`、`tests/test_bioa_ux_upgrades.py::test_tui_report_command_and_numbered_copy`）：WSL PATH 暴露 `clip.exe`，走系统剪贴板分支，消息不是测试期望的 OSC 52 文案。用不含 Windows 路径的 sanitized PATH 重跑均 `1 passed`。
- **3 个 R 运行时/包测试**（`tests/test_r_packages.py::test_install_requires_rscript`、`tests/test_r_packages.py::test_preflight_missing_package_warning_and_auto_install`、`tests/test_r_runtime.py::test_chat_missing_r_guidance_and_proposal_warning`）：当前 shell 激活了 conda base（`CONDA_PREFIX` 设置且 conda 可用）导致走 conda 分支/非 hermetic；unset `CONDA_*` + sanitized PATH（+ WSLENV）重跑 `3 passed`。注意：这些测试在运行期间实际触发了 `conda install -p /home/dongl/miniconda3 ... r-proc` 与 `bioconductor-limma`（16:10），副作用写入了本地 miniconda base（现 base 有 r-base 4.5.3）；这是测试对 conda 环境不 hermetic 的本地环境副作用，未改仓库文件。
- **9 个下载类测试**（`tests/test_geo_download.py` 4 个、`tests/test_tcga_download.py` 4 个、`tests/test_download_analysis_flow.py::test_geo_download_chains_to_extract_and_de`）：Windows R 访问 WSL 路径 `\\wsl.localhost\...` 时 `file.info()` 产生 warning `cannot resolve owner of file ... 函数不正确`，被技能 R 代码的 `tryCatch(warning=...)` 当作下载失败。已在 Windows R 中单独复现该 warning；这些测试在云端 Linux R 基线（Session A 729 全过）中通过；本机未验证通过。
- 其余 760 个用例（含 WP0/WP1 全部新增测试、TUI、Skill e2e、replay 等）实际通过。

### WP0 历史全量基线（Session B 已记录）
- 753 passed / 0 failed / 0 skipped（基线 729 + WP0 新增 24）。

### Session C2 实测（2026-12-30）

隔离环境命令（避免旧测试的非 hermetic conda/剪贴板分支）：
`unset CONDA_*`；`PATH=/tmp/bioa-rbin:/usr/local/bin:/usr/bin:/bin`；
`WSLENV="BIOA_WORKSPACE/p:BIOA_SKILL_DIR/p:BIOA_RANDOM_SEED"`；R 为 Windows R 4.5.0 转发；当前 `.venv/bin/python` 为 CPython 3.13.2。云端 Linux + R 4.5.3 环境本机不可用，**未能在该环境复跑**。

#### 聚焦测试
```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_wp0_compatibility.py tests/test_db_migrations.py tests/test_wp1_validation.py
# 71 passed in 109.34s (0:01:49)
```
- 新增测试：WP0 并发/原子性 7 个（线程同/不同 `result_id`、直接 `AnalysisResult.save` 竞态、多进程同/不同 ID、index 写入失败回滚、硬链接不支持回退）与 `package_hash` resources 1 个；迁移 4 个；WP1 数据集哈希 6 个 + 资源变更失效 1 个；DE L2 新增 suite test record 2 个（`l2_volcano_renderer_input`、`l2_method_integrity`）。
- 新并发测试额外连续重复 5 次（选中的 6 个并发/回退用例）均全部通过。

#### 重新生成全部 6 份验证报告
```bash
for s in explore_data normalize_expression deg_heatmap enrichment_analysis gsea_prerank differential_expression; do
  .venv/bin/python -m bioa.cli --validate-skill "$s" --validate-skill-execute --write-validation-report --json
done
# 全部 exit 0：5 个 Wave A L1 VALID，differential_expression L2 VALID
```
- 新报告的 `environment` 记录为本地环境：Python 3.13.2 / R 4.5.0 / WSL2 Linux-6.6.87.2；DE 报告包含 8 个 test record，`bh_absolute_tol: 0.0`。

#### 静态验证 / 审计 / 基准
- 27 技能静态 `--validate-skill`：6 VALID（DE L2 + 5 Wave A L1），21 NOT_VALIDATED（符合预期）。
- `--audit-skills --json`：`ok=true, n_skills=27, n_errors=0, n_warnings=0`（exit 0）。
- CI 验证报告哈希审计循环（`ci_check.sh` step 2）：6 份报告全部 exit 0。
- `--validate-skill differential_expression --level L2 --json`：exit 0 / VALID；`explore_data --level L2`：exit 1 / FAILED。
- `--doctor`：exit 0，仅 warn「分析环境 profile 尚未创建」；检测到 `/home/dongl/miniconda3/bin/Rscript` R 4.5.3（本地 conda base 副作用）。
- `--benchmark --json --benchmark-out /tmp/bioa_benchmark_c2.json`：8/8 passed，metrics 全 1.0（exit 0）。

#### 全量测试（89 文件 / 800 用例，拆两组并发，隔离环境）
```bash
env -i HOME=/home/dongl PATH="/tmp/bioa-rbin:/usr/local/bin:/usr/bin:/bin" \
  LANG=C.UTF-8 LC_ALL=C.UTF-8 TERM=xterm-256color \
  WSLENV="BIOA_WORKSPACE/p:BIOA_SKILL_DIR/p:BIOA_RANDOM_SEED" \
  .venv/bin/python -m pytest -q --tb=short $(cat /tmp/review_groupA.txt)
# 363 passed, 1 failed in 1619.87s (0:26:59)

env -i HOME=/home/dongl PATH="/tmp/bioa-rbin:/usr/local/bin:/usr/bin:/bin" \
  LANG=C.UTF-8 LC_ALL=C.UTF-8 TERM=xterm-256color \
  WSLENV="BIOA_WORKSPACE/p:BIOA_SKILL_DIR/p:BIOA_RANDOM_SEED" \
  .venv/bin/python -m pytest -q --tb=short $(cat /tmp/review_groupB.txt)
# 428 passed, 8 failed in 1799.36s (0:29:59)

# 合计：791 passed, 9 failed, 0 skipped
```
9 个失败全部是已知本地环境限制（与 review 阶段相同的 9 个下载测试，无新增回归）：
- `tests/test_download_analysis_flow.py::test_geo_download_chains_to_extract_and_de`（1）
- `tests/test_geo_download.py`（4 个）
- `tests/test_tcga_download.py`（4 个）
- 根因：Windows R 访问 `\\wsl.localhost\...` 时 `file.info()` 产生 warning `cannot resolve owner of file ... 函数不正确`，被技能 R 代码 `tryCatch(warning=...)` 当作下载失败。云端 Linux + R 环境不可用，**未在本机验证这 9 个通过**；不得记为通过。
- 其余 791 个用例（含全部 WP0/WP1 新增测试、TUI、Skill e2e、replay 等）实际通过。

### Session WP2-A 聚焦验证（2026-12-30，本地 WSL2 环境）

仅执行非 R 聚焦测试（未运行 `tests/test_phase5_step3_execution.py` 或全量套件；后者由 controller 在隔离 sanitized 环境单独复跑，本 subagent 未验证其通过）：

```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_db_migrations.py tests/test_wp0_compatibility.py \
  tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py
# 83 passed in 12.46s

.venv/bin/python -m bioa.cli --audit-skills --json
# exit 0: ok=true, n_skills=27, n_errors=0, n_warnings=0

.venv/bin/python -m bioa.cli --benchmark --json
# exit 0: total=8, passed=8, all metrics 1.0
```

- 聚焦测试实际计数：迁移 17 + WP0 兼容 25 + WP2 持久化 18 + 并发 8 + service 15（合计 83，0 failed；含 final review fix wave 新增测试）。
- 未在本 subagent 执行：全量测试、`tests/test_phase5_step3_execution.py`、R 依赖测试；本地已知 9 个 GEO/TCGA 下载测试仍受 Windows R 路径限制（见上文），不得记为通过。

### Session WP2-B 聚焦验证（2026-12-30，本地 WSL2 环境）

- **Subagent 执行范围（Task 4，HEAD `619cf06`）：** 仅执行非 R 聚焦测试；未运行 `tests/test_visualization_style.py`、`tests/test_phase5_step3_execution.py`、R/conda 触发测试或全量套件。

```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_wp2_operations.py tests/test_wp0_compatibility.py \
  tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py \
  tests/test_db_migrations.py
# 162 passed in 12.45s
```

- 聚焦测试实际计数（Task 4 HEAD）：WP2-B operations 79 + WP0 兼容 25 + 迁移 17 + WP2 持久化 18 + 并发 8 + service 15 = 162，0 failed。
- **Controller 验证（隔离环境，非 subagent 执行）：** `--audit-skills --json`：`ok=true, n_skills=27, n_errors=0, n_warnings=0`；`--benchmark --json`：`total=8, passed=8`（metrics 全 1.0）；controller 在隔离环境复跑聚焦（fix wave 前 162）+ `tests/test_phase5_step3_execution.py` 10 用例均通过（`benchmarks/reports/` 已清理；fix wave 后聚焦计数更新为 170，见下）。全量套件仍待 controller 复跑；本地已知 9 个 GEO/TCGA 下载测试仍受 Windows R 路径限制（见上文），不得记为通过。
- **WP2-B final fix wave 后（commit `467b733`）：** subagent 重新执行同一聚焦命令，结果 **170 passed**（WP2-B operations 79 → 87，新增 8 个回归测试；其余 25 + 17 + 18 + 8 + 15 不变），0 failed。未在本 subagent 执行：phase5/audit/benchmark/全量测试/R 依赖测试；由 controller 在隔离环境另行复跑。真实 `data/bioa.db` 未被读取或修改。

### Session WP2-C1 聚焦验证（2026-12-30，本地 WSL2 环境）

- **Subagent 执行范围（Task 5，HEAD `028199e` + Task 5 changes）：** 仅执行非 R 聚焦测试、`--audit-skills --json` 与 `--benchmark --json`；未运行 `tests/test_phase5_step3_execution.py`、R/conda 触发测试或全量套件（由 controller 在隔离 sanitized 环境复跑）。

```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_wp2_export.py tests/test_wp2_volcano_mvp.py tests/test_wp2_render_persistence.py \
  tests/test_wp2_operations.py tests/test_wp0_compatibility.py \
  tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py tests/test_db_migrations.py
# 203 passed in 17.40s

.venv/bin/python -m bioa.cli --audit-skills --json
# exit 0: ok=true, n_skills=27, n_errors=0, n_warnings=0

.venv/bin/python -m bioa.cli --benchmark --json
# exit 0: benchmark_version=bioa.benchmark/v1, total=8, passed=8, all metrics 1.0
```

- 聚焦测试实际计数：WP2-C1 export 5 + volcano MVP 16 + render persistence 10 + WP2-B operations 87 + WP0 兼容 25 + WP2 持久化 20 + 并发 8 + service 15 + DB 迁移 17 = **203 passed**（0 failed）。`benchmarks/reports/` 已清理。
- **Controller 验证（隔离 sanitized 环境，最终 HEAD `22bdfaa`）：** 聚焦 203 passed；`tests/test_phase5_step3_execution.py` 10 passed；`--audit-skills --json` 27 技能 0 error/0 warning；`--benchmark --json` 8/8 passed；全量回归（两组并发，96 个测试文件）Group A `530 passed / 1 failed` (22:47)、Group B `428 passed / 8 failed` (26:33)，合计 **958 passed / 9 failed**；9 个失败全部是已知本地 Windows R/UNC GEO/TCGA 环境限制（见上文），无新增回归，不得记为通过。全分支终审（`92003ad..22bdfaa`, opus）：Ready to merge **Yes**，无 Critical/Important；13 项 Minor/polish 已 parking/deferred（未派发最终修复波）。真实 `data/bioa.db` 未被读取或修改；在该阶段 WP2-C2/C3/D 尚未开始（WP2-C2 后续已完成，见 §12）。

### Session WP2-C2 聚焦验证（2026-12-30，本地 WSL2 环境）

- **Subagent 执行范围（Task 5，HEAD `54461fe` + Task 5 docs changes）：** 仅执行非 R 聚焦测试、`--audit-skills --json` 与 `--benchmark --json`；未运行 `tests/test_phase5_step3_execution.py`、R/conda 触发测试或全量套件。以下均为 subagent 本地运行结果，**不归属于 controller 隔离 sanitized 环境**；controller phase5/audit/benchmark/全量回归验证尚未执行（pending，由 controller 在最终审核后运行）。

```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_wp2_export.py tests/test_wp2_volcano_mvp.py tests/test_wp2_render_persistence.py \
  tests/test_wp2_operations.py tests/test_wp2_pca.py tests/test_wp0_compatibility.py \
  tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py tests/test_db_migrations.py
# 234 passed in 22.30s

.venv/bin/python -m bioa.cli --audit-skills --json
# exit 0: ok=true, n_skills=27, n_errors=0, n_warnings=0

.venv/bin/python -m bioa.cli --benchmark --json
# exit 0: benchmark_version=bioa.benchmark/v1, total=8, passed=8, all metrics 1.0
```

- 聚焦测试实际计数：export 5 + volcano MVP 16 + render persistence 10 + WP2-B operations 90（含 PCA 3 项）+ WP2-C2 pca 28 + WP0 兼容 25 + WP2 持久化 20 + 并发 8 + service 15 + DB 迁移 17 = **234 passed**（0 failed）。
- `benchmarks/reports/` 由 benchmark 生成（`latest.json`）后已清理（`rm -rf benchmarks/reports`）；工作区仅含文档改动。
- 真实 `data/bioa.db` 未被读取或修改；仅使用测试临时目录数据。已知 9 个本地 Windows R/UNC GEO/TCGA 环境失败（见上文）仍未在 Linux R 环境验证，不得记为通过。WP2-C3（enrichment）与 WP2-D 尚未开始。

### Session WP2-C2 controller 隔离 sanitized 环境验证（HEAD `ae8ff2b`）

最终整分支终审（`5cdc24d..062e976`, opus）：Ready to merge **With fixes** — Critical：`PCARenderer._power_iteration` uniform 起点导致所有中心化输入零 variance/坐标为 `(0,0)`；Important：service 重复 CSV-only 表格读取器导致 confirmed group gate 对 XLSX matrix/group 静默失效。已派发单一 final fix wave（`9958e3a` 修复确定性 Jacobi PCA 特征分解 + 共享 xlsx-capable reader；`ae8ff2b` 文档），scoped re-review（`062e976..ae8ff2b`, opus）：所有 findings ADDRESSED，无新 Critical/Important。Controller 在隔离 sanitized 环境（`env -i ... PATH=/tmp/bioa-rbin:... WSLENV=...`）实际执行：

```bash
# 聚焦（WP2 全套 + WP0 compatibility + DB migrations + presentation_phase5）
# 244 passed in 11.71s
# phase5 step3 execution
# 10 passed in 11.93s
# audit-skills: exit 0; ok=true, n_skills=27, n_errors=0, n_warnings=0
# benchmark: exit 0; benchmark_version=bioa.benchmark/v1, total=8, passed=8
# 全量（两组并发，97 个测试文件，51 + 46）
# Group A: 564 passed / 1 failed in 940.90s (15:40)
# Group B: 428 passed / 8 failed in 1006.29s (16:46)
# 合计: 992 passed / 9 failed；9 个失败全部为已知本地 Windows R/UNC GEO/TCGA 环境限制
```

- 新增 C2 用例（相对 C1 958 passed 基线增加 34 个）：`tests/test_wp2_pca.py` 31 + `tests/test_wp2_operations.py` 新增 3（90 vs 87）；无新增回归。`benchmarks/reports/` 未留下生成物；真实 `data/bioa.db` 未被读取或修改。C2 controller 验证完成；WP2-C3（enrichment dot plot）与 WP2-D（agent/TUI/历史/导出路由/双写）在 C2 收尾时尚未开始。

### Session WP2-C2 final-review fix wave 聚焦验证（2026-12-30，本地 WSL2 环境）

- **Subagent 执行范围（代码/测试 commit `9958e3a` + 本 docs commit）：** 仅执行非 R 聚焦测试；未运行 `tests/test_phase5_step3_execution.py`、R/conda 触发测试、`--audit-skills`、`--benchmark` 或全量套件。以下均为 subagent 本地运行结果，**不归属于 controller 隔离 sanitized 环境**；controller 的 phase5/audit/benchmark/全量回归验证（含 fix wave 后）仍未执行（pending/controller-run）。
- **TDD RED（fix 前）：**
  ```bash
  .venv/bin/python -m pytest -q --tb=short tests/test_wp2_pca.py \
    -k "renderer_preserves_variance or renderer_eigen_computation or service_group_resolution_with_xlsx or service_group_resolution_with_csv"
  # 4 failed, 27 deselected
  # pc1_variance_explained == 0.0；two-sample PC1 == 0.0；
  # xlsx matrix/group service resolution group.status == 'invalid'
  ```
- **TDD GREEN（fix 后）：** 同一命令 `4 passed, 27 deselected`；随后运行最终聚焦命令（含 phase5）：
  ```bash
  .venv/bin/python -m pytest -q --tb=short \
    tests/test_wp2_pca.py tests/test_wp2_volcano_mvp.py tests/test_wp2_render_persistence.py \
    tests/test_wp2_export.py tests/test_wp2_operations.py tests/test_wp2_persistence.py \
    tests/test_wp2_concurrency.py tests/test_wp2_service.py tests/test_db_migrations.py \
    tests/test_wp0_compatibility.py tests/test_presentation_phase5.py
  # 244 passed in 10.93s
  ```
- 聚焦测试实际计数：WP2-C2 pca 31（28 → 31；新增 2 个 service-level xlsx matrix/group 测试与 1 个 two-sample/constant 边界测试，并更新既有 backcompat 测试断言） + volcano 16 + render persistence 10 + export 5 + operations 90 + persistence 20 + concurrency 8 + service 15 + DB 迁移 17 + WP0 兼容 25 + phase5 7 = **244 passed**（0 failed）。
- 真实 `data/bioa.db` 未被读取或修改；仅使用测试临时目录数据。已知 9 个本地 Windows R/UNC GEO/TCGA 环境失败仍未在 Linux R 环境验证，不得记为通过。WP2-C3（enrichment）与 WP2-D 尚未开始。

---

## 5. 已知限制与必须记住的冲突/后续项

1. **真实用户库 `data/bioa.db` 尚未迁移**：仍 `user_version=0`、17 表。下次真正运行 BioA 应用时 `init_runtime()` 会按冻结 v1 快照校验旧 schema 并标记 `user_version=1`，随后执行 migration v2 添加 `visualizations` / `visualization_versions`（不改变既有表/行）。升级前请按 ADR-003 备份 `data/bioa.db` 及 `-wal/-shm`。WP2-A 未读取/修改该真实库。
2. **rerender 行为调整**：以前会原地写回 AnalysisResult；现在不改写，presentation 状态改存 DB `ProvenanceRecord(record_type="presentation_update")`、DB artifacts 行与项目记忆。已更新对应测试；现有 TUI/多轮样式流程测试已通过。
3. **WP2 必须处理的阈值语义遗留**：`bioa/presentation/rerender.py` 的 `SKILL_PRESENTATION_PARAMS` 目前仍包含 DE 的 `padj_cutoff`/`lfc_cutoff`，且 `_refresh_summary_from_table` 会按展示参数计算项目记忆中的 summary 计数（不改 AnalysisResult 本身）。WP2-B 已定义 reference lines / display filters / scientific recalculation 三分类与 patch allowlist（见 ADR-002 WP2-B），但尚未接入 rerender/对话路由；WP2-D 需清理展示参数阈值语义并接入新路径，避免把分析变更误判为展示变更。
4. **样式词表仍有多处**：`agent/style.py`、`presentation/style.py`、`execution/plot_style.R`、各 `skill.md`；WP0/WP1/WP2-A/WP2-B 未合并，后续 WP2 处理。
5. **WP2 数据库与进度状态**：migration v2 已创建 `visualizations` / `visualization_versions` 表（`CURRENT_SCHEMA_VERSION=2`）；仍未建 `analysis_results` 表（永久不建）。真实 `data/bioa.db` 尚未迁移且 WP2-C1/C2 未触碰。WP2-B（operation/intent/spec patch）已完成；WP2-C1（Volcano MVP：Volcano adapter/registry、renderer reference lines/labels、staged filesystem publication/reconcile/regeneration、create/apply-intent/restore 服务流、export copies）已完成；WP2-C2（PCA：PcaAdapter/registry、matrix artifact 与 `input:<key>` source resolution、DatasetSpec 确认分组门、renderer 分组颜色/highlight/show_labels、PCA patch allowlist/intent patterns、chart-aware publication 与 service/export 流，以及 final-review fix wave 的确定性 PCA 特征分解与共享 xlsx-capable 表格读取器）已完成；WP2-C3（enrichment dot plot）与 WP2-D（agent/TUI/历史/导出路由/双写）尚未开始。WP2-C2 controller 隔离 sanitized 环境 phase5/audit/benchmark/全量验证（含 fix wave 后，HEAD `ae8ff2b`）已执行：聚焦 244 passed、phase5 10 passed、audit 27/0/0、benchmark 8/8、全量 992 passed / 9 已知本地环境失败（见 §4）。
6. **WP1 验证范围与限制**：
   - 只有 `differential_expression` 达到 L2；5 个 Wave A 技能为 L1；其余 21 个技能 `NOT_VALIDATED`。
   - 无 L3（独立真实数据集）与 L4（领域专家评审）证据；报告明确不声称 L3/L4，`L4` 要求人工 reviewer 字段。
   - `differential_expression` 已知答案数据集为合成数据（`skills/differential_expression/validation/fixtures/input/`），非真实数据集。
   - `--level` 仅作为报告最低级别断言，不提供“按级别选择子套件”；套件级别固定（DE L2，Wave A L1）。
   - 仓库仍无 `.github/workflows` 云端 CI 配置；本地门禁由 `scripts/ci_check.sh` 覆盖（audit-skills + validation report hash audit + pytest）。
7. **DataUnderstandingResult、证据列表、确认门接线、路由优先级、任务类别、云 CI** 尚未做；属于 WP3/WP4。
8. 全量测试耗时较长（本地 WSL2 实测 A 组 21:43 / B 组 25:11，两组并发）；`timeout 1800` 不够，后续建议拆两组并 `timeout 2400+` 后台跑。
9. WP0/WP1 已按 §8 提交；WP2-A Task 1–4 已按 §9 提交；WP2-B Task 1–4 已按 §10 提交（design/plan 文档已由 `da92169`/`cfa639c` 提交）。Task 4 文档提交后工作区应为 clean。
10. **WP2-A 已知限制/边界**：
   - WP2-A 只实现持久化基础，不含真实渲染器、staged filesystem publication 或孤儿清理；`create_initial_visualization()` 需要调用方注入 `publisher`，`create_version()` 需要调用方在事务外完成渲染并提供 metadata/artifact refs。真实 staged publication 与 Volcano MVP 已在 WP2-C1 实现。
   - 跨进程并发锁要求提供 `lock_root` 且平台有 `fcntl`；否则只保证进程内线程串行（`BEGIN IMMEDIATE` 与唯一约束仍提供 SQLite 层面的冲突保护）。
   - repository 写函数拥有短事务：会先回滚调用方 session 中未提交的事务，调用方不得期望未提交状态跨写调用保留。
   - `_THREAD_LOCKS` 按 visualization id 在进程生命周期内累积锁对象（当前范围内可接受）。
   - 未提供跨 chart type 转换；chart_type 不一致必须创建新 visualization。
11. **WP2-B 已知限制/边界**：
   - WP2-B 仅实现 operation taxonomy、patch allowlist、intent schema/确定性解析与内存 spec patch；`apply_intent` 只返回新内存 spec，不创建 DB 版本、不渲染、不导出、不调用 R，也未接入 agent/TUI/rerender。
   - `PLOT_TRANSFORM` 属于 executable 操作集合，但 MVP 的 allowlist 没有 `transforms.*` 路径，因此任何 `PLOT_TRANSFORM` patch 均被拒绝；`CHART_TYPE_CHANGE` 仅作为 intent 保留（`COMPATIBLE_CHART_CONVERSIONS={}`），`apply_intent` 拒绝，跨图表由 WP2-D 创建新 visualization。
   - WP2-B 时仅 volcano 允许 filters/annotations patch 路径；WP2-C2 已为 PCA 增加 `filters.display_only.groups`、`annotations.highlight_samples`、`annotations.show_labels`（见 ADR-002 WP2-C2）；enrichment 路径待 WP2-C3 adapter 启用。
   - 确定性解析器基于正则/关键词，不调用 LLM；未知/混合/裸阈值请求统一返回澄清（空 patch）；该解析结果尚未进入对话路由。

---

### 5.1 Final review findings（2026-12-30）

**需在 WP2 前处理（blockers / important）**

1. **并发写不是原子写一次（WP0/ADR-001 缺陷，已实测复现；✅ 已在 Session C2 修复）**：修复后 `AnalysisResult.save()` 使用唯一临时文件 + `os.link()`（不支持硬链接时 `O_EXCL` 回退）原子独占发布，`ArtifactStore.save_result()` 使用跨实例线程锁 + 跨进程 `fcntl.flock` 覆盖完整 critical section，index/artifacts 使用唯一临时文件 + 原子 replace，异常尽力回滚；新增线程/多进程/回滚/回退测试均通过。以下为原 review 记录：`AnalysisResult.save()` 使用 `target.exists()` 检查后再写固定临时文件 `.{name}.tmp` 并 `replace()`；`ArtifactStore.save_result()` 的 `threading.Lock` 是实例级锁，无法约束不同 `ArtifactStore` 实例/线程/进程。两个并发首次写入同一 `result_id` 时可能同时通过存在性检查并互相覆盖（200 次压力测试中 2 次双方均成功保存，无异常）；`_write_index()` 读-改-写也不是跨实例原子操作（100 次并发写不同 result_id 中 100 次出现 index 条目丢失/损坏）；固定 `.tmp` 文件名还有互相踩踏风险。建议：结果文件用唯一临时文件 + `os.link()`/`O_EXCL` 原子独占创建；`ArtifactStore` 增加跨进程文件锁（如 `fcntl.flock`）覆盖检查+artifact+index 更新，index 使用唯一临时文件；补充并发测试（同一 ID 仅一个成功且另一个抛 `ResultImmutabilityError`；不同 ID 均进入 index）。修复前不要把“写一次”作为并发安全保证对外宣称。
2. **迁移框架的 schema 校验与未来 ORM 模型冲突（WP2 阻塞项；✅ 已在 Session C2 修复）**：现已冻结 v1 `BASELINE_SCHEMA`/`BASELINE_DDL`，`validate_schema(..., version=...)` 按实际/目标版本校验，fresh DB 建 baseline 后按序应用迁移并逐次更新 user_version；新增未来 ORM 表 + migration v2（v1/legacy v0）与 fresh 多迁移顺序测试均通过。以下为原 review 记录：`bioa/db/migrations.py:_expected_schema()` 取 `Base.metadata.tables` 的全部表，而 `migrate_database()` 在应用迁移前调用 `validate_schema()`。WP2 一旦新增 `visualizations` / `visualization_versions` ORM 模型（或新增列），v1/legacy(v0) 数据库会在迁移 version 2 运行前因“缺少新表”直接抛 `SchemaMigrationError`（已用临时 ORM 表验证复现）。此外 fresh DB 路径 `_init_fresh_database()` 直接 `create_all()` 最新 metadata 并跳到 `CURRENT_SCHEMA_VERSION`，会跳过未来迁移函数（数据/索引迁移不安全）。建议：固定 version 1 baseline 的期望表/列快照（不随 ORM 增长），`validate_schema` 按目标 version 校验；fresh DB 创建 baseline 后按序应用迁移函数（保证迁移幂等）。WP2 添加迁移 2 前必须先修复并补测试（含“新增 ORM 表后 v1 DB 仍能迁移到 v2”）。

**WP1 发现（非阻塞，建议后续处理）**

3. **DE L2 BH 绝对容差过宽（✅ 已在 Session C2 修复）**：`tolerances.bh_absolute_tol: 1.0e-300` 远大于 DE 基因的 `padj`（约 `4.4e-316`），导致 `padj_matches_independent_bh` 对这些基因几乎恒真（任何 `padj <= ~1e-300` 都会通过；10 个 null 基因 `padj≈1.0` 仍受 `rel_tol=1e-6` 严格约束）。建议改为 `bh_absolute_tol: 0.0`（或 ~`1e-320`）并保留 `rel_tol=1e-6`；需重新生成 `expected_results.yaml` hash 与 DE 验证报告（需要 R 环境）。**C2 已改为 `0.0` 并重新生成 expected_results 哈希与 DE 报告；`rel_tol=1e-6` 保留，最大相对差约 1.85e-15。**
4. **DE L2 未覆盖部分规范 §5.7 项（✅ 已在 Session C2 补齐结构化检查）**：实际套件仅检查 `volcano.png` PNG magic+size（`volcano_figure_present`），未验证“火山图点与结果表对应”；也没有显式验证“请求方法不兼容时拒绝/不静默切换方法”（仅检查 summary 的 `method`/`expression_type` 字段）。后续可补结构化绘图数据校验或明确写入报告限制。**C2 已在 `skill_suites.py` 新增 `l2_volcano_renderer_input`（必需字段/点数量/Python volcano renderer 输入对应）与 `l2_method_integrity`（不支持 method 显式拒绝 + edger 显式保留）并写入报告；未做 R PNG 逐点/像素比对（避免像素比较，使用结构化的渲染器输入与元数据对应）。**
5. **报告数据集哈希仅记录未校验（✅ 已在 Session C2 修复）**：报告的 `datasets[].sha256`（fixtures 与 `expected_results.yaml`）当前与实际文件一致，但静态 `validate_skill_report()` 只校验 `contract_hash`/`entrypoint_hash`/`package_hash`（`package_hash` 有意排除 `validation/` 以避免自引用）。若修改 fixtures/expected_results 不会使报告变为 STALE；可视需要把这些 dataset hash 纳入 stale 校验。**C2 已实现 `verify_report_datasets()` 并接入 `validate_skill_report()`：修改/缺失/错误记录/无记录哈希均判 STALE；新增 6 个测试通过。**
6. **`package_hash()` 覆盖范围（✅ 已在 Session C2 修复/扩展）**：只含 `skill.md` + 声明的 entrypoint + `lib/` 下所有文件（排除 `__pycache__`/`.pyc`）；不包含 `resources/`（`enrichment_analysis`/`gsea_prerank` 的 GMT 资源）与 `validation/`。符合 ADR-005 当前定义；若资源应视为技能实现的一部分，需要扩展并重算报告。**C2 已将 `resources/**` 纳入 `package_hash()`（排除 `validation/`/`tests/`/`fixtures/`/`expected/`/`outputs/` 与缓存/临时文件，规则见函数 docstring/ADR-005），新增测试验证修改资源使报告 STALE；全部 6 份报告已重算。**
7. **真实用户库未被修改**：`data/bioa.db` 保持原始 mtime/size（2026-12-29 22:45:12，16,244,736 bytes）、`user_version=0`、17 表。一次只读 SQLite 检查在本地生成了 `data/bioa.db-wal`（0 字节）与 `data/bioa.db-shm`（32 KiB）sidecar（2026-12-30 15:51）；清理操作被自动权限模式拦截，未删除；owner 可按需删除这两个 sidecar（DB 文件本身未变更）。
8. **本地环境副作用（非仓库变更）**：`.venv/bin/python` 已重指向本地 miniconda；`.venv/.../__editable___bioa_0_2_0_finder.py` MAPPING 已改向 `/home/dongl/BioA/bioa`；`/tmp/bioa-rbin/Rscript` 为本地测试转发包装；full-suite 中的 R 测试在 conda 环境下实际向 `/home/dongl/miniconda3`（base）安装了 `r-proc`、`bioconductor-limma`、`r-base 4.5.3` 等（16:10，并导致 base Python 更新为 3.13.2）。建议之后跑测试时 unset `CONDA_*` 并使用无 Windows PATH 的环境，避免测试触发真实 conda 安装或剪贴板分支差异。

## 6. 下一步建议

1. **WP0 / WP1 已提交**（见 §8）；**WP2-A Task 1–5 已提交并验证**（见 §9）；**WP2-B Task 1–4 已提交并验证**（见 §10）；**WP2-C1 Task 1–5 已提交并通过 controller 隔离 sanitized 环境验证**（聚焦 203 passed、phase5 10 passed、audit 27/0/0、benchmark 8/8、全量 958 passed / 9 已知本地环境失败；见 §4/§11）；WP2-C1 全分支终审 Ready to merge **Yes**（13 项 Minor 已 parking）；**WP2-C2 Task 1–4 与 final-review fix wave 已提交（见 §12），Task 5 文档与本地聚焦验证已完成，controller 隔离环境验证（含 fix wave 后）待 controller 执行**（fix wave 后最终聚焦 244 passed、含 phase5 7 个用例，为 subagent 本地结果，非 controller 隔离环境结果）。
2. **WP2-C2 — PCA 已完成**（含 final-review fix wave，见 §12 / ADR-002 WP2-C2）；**下一步：WP2-C3（enrichment dot plot）、WP2-D**（尚未开始；规范 §6 / §12.5；注意环境限制：本地 9 个 GEO/TCGA 下载测试未在 Linux R 环境下验证）：
   - WP2-B 已完成：operation taxonomy、`bioa.visualization_intent/v1`、Patch Allowlist、三分类阈值语义与确定性解析器（见 §10）。
   - WP2-C1 已完成：Volcano 数据适配器与渲染（display filter 不改源 CSV/JSON 与 AnalysisResult；reference lines 不隐藏点）、staged filesystem publication/reconcile/regeneration、create/apply-intent/restore 服务流与 export copies。
   - WP2-C2 已完成：PCA adapter/registry、matrix artifact / `input:<key>` source resolution、DatasetSpec 确认分组门（fail-closed）、renderer 分组颜色/highlight/show_labels、PCA patch allowlist/intent patterns、chart-aware publication 与 PCA create/apply-intent/restore/regenerate/export 流（见 §12 / ADR-002 WP2-C2）。
   - WP2-C3：enrichment dot plot 的 adapter/registry/renderer 与对应 allowlist 路径。
   - WP2-D：接入多轮对话/TUI/历史/恢复/导出路由与迁移期兼容双写；清理 rerender 的阈值语义（见 §5 第 3 项）与样式词表；TUI 明确提示“未重新运行科学分析”/新分析提案；接入 WP2-B intent/control 路由。
   - 验收测试：样式更新不调用 R Skill runner；display filter 不改源产物；视觉版本绑定 AnalysisResult；可从保存 spec 重新渲染；历史列出/恢复；导出元数据含 AnalysisResult ID + spec version。
3. 每次改动后先跑聚焦测试：
   ```bash
   .venv/bin/python -m pytest -q --tb=short \
     tests/test_db_migrations.py tests/test_wp0_compatibility.py \
     tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py
   .venv/bin/python -m bioa.cli --audit-skills --json
   .venv/bin/python -m bioa.cli --benchmark --json
   ```
4. 完成前再跑全量（拆两组，覆盖全部 `tests/test_*.py`；使用 sanitized 环境避免本地 conda/剪贴板副作用）。

---

## 7. 关键文件索引（快速打开）

- 基线审计：`docs/engineering/BIOA_2_BASELINE.md`
- 架构：`docs/engineering/BIOA_2_ARCHITECTURE.md`
- ADR：`docs/engineering/ADR-001..005-*.md`
- 需求规范：`docs/engineering/BioA_2.0_Engineering_Implementation_Specification_v1.0.md`
- 结果不可变逻辑：`bioa/results/artifact_store.py`、`bioa/results/models.py`
- 展示更新逻辑：`bioa/presentation/rerender.py`
- 迁移：`bioa/db/migrations.py`、`bioa/services.py:init_runtime`
- 可视化基础：`bioa/visualization/models.py`、`validators.py`、`legacy.py`
- 可视化持久化/版本/校验（WP2-A）：`bioa/visualization/errors.py`、`versioning.py`、`service.py`
- 可视化 operation/intent（WP2-B）：`bioa/visualization/operations.py`、`intent.py`
- 可视化数据适配器/发布/服务（WP2-C1/C2）：`bioa/visualization/data.py`、`registry.py`、`publication.py`、`exporters.py`、`service.py`
- PCA 渲染器（WP2-C2）：`bioa/presentation/renderers/pca.py`
- 可视化表/迁移 v2：`bioa/db/migrations.py`（`SCHEMA_SNAPSHOTS`）、`bioa/db/models.py`（`Visualization`、`VisualizationVersion`）
- 验证级别/报告/哈希：`bioa/validation/validation_levels.py`、`validation_report.py`、`hash_verification.py`
- 验证套件/编排/CLI：`bioa/validation/skill_suites.py`、`skill_validator.py`、`bioa/cli.py`
- 技能验证证据：`skills/<skill>/validation/validation_report.yaml`、`fixtures/input/`、`expected/expected_results.yaml`
- 新测试：`tests/test_wp0_compatibility.py`、`tests/test_db_migrations.py`、`tests/test_wp1_validation.py`、`tests/test_wp2_persistence.py`、`tests/test_wp2_concurrency.py`、`tests/test_wp2_service.py`、`tests/test_wp2_operations.py`、`tests/test_wp2_volcano_mvp.py`、`tests/test_wp2_render_persistence.py`、`tests/test_wp2_export.py`、`tests/test_wp2_pca.py`

---

## 8. 已提交的两个逻辑 commit（2026-12-30，owner 批准后执行）

- **Commit 1:** `72cd80c846e40f011629ddbf7aabe2b64dc2cc56` — `feat(bioa-2.0): establish architecture foundation`（WP0，21 files，+5202/−145）
- **Commit 2:** `8c32892b82bb4e9ea6eaa02830789280d74715d6` — `feat(bioa-2.0): add scientific skill validation framework`（WP1，35 files，+6214/−3）
- 顺序：先 Commit 1 再 Commit 2（WP1 依赖 WP0 的 `bioa/skills/base.py` 新增 `entrypoint_hash`/`package_hash`）。
- 提交前校验：56/56 文件与 review 清单一致；staged 文件与清单一致；CSV fixture 为既有 CRLF 字节（为保持 dataset SHA-256/报告有效未改动），`git diff --cached --check` 在 `core.whitespace=cr-at-eol` 下通过，无真实行尾空白。
- 提交后 `git status --short` 为空（Commit 2 后 clean）；随后按部署任务要求更新本备忘录写入实际 commit hash，因此**最终 `git status --short` 显示 ` M docs/engineering/BIOA_2_WORK_MEMO.md`**（仅此文档状态记录更新，未再 commit）。

### Commit 1 — `feat(bioa-2.0): establish architecture foundation`（WP0）

```text
bioa/db/migrations.py
bioa/presentation/rerender.py
bioa/results/__init__.py
bioa/results/artifact_store.py
bioa/results/models.py
bioa/services.py
bioa/skills/base.py
bioa/visualization/__init__.py
bioa/visualization/legacy.py
bioa/visualization/models.py
bioa/visualization/validators.py
docs/engineering/ADR-001-analysis-result-immutability.md
docs/engineering/ADR-002-visualization-separation.md
docs/engineering/ADR-003-db-migration.md
docs/engineering/ADR-004-renderer-strategy.md
docs/engineering/BIOA_2_ARCHITECTURE.md
docs/engineering/BIOA_2_BASELINE.md
docs/engineering/BioA_2.0_Engineering_Implementation_Specification_v1.0.md
tests/test_db_migrations.py
tests/test_phase5_step3_execution.py
tests/test_wp0_compatibility.py
```

### Commit 2 — `feat(bioa-2.0): add scientific skill validation framework`（WP1）

```text
bioa/cli.py
bioa/validation/hash_verification.py
bioa/validation/skill_suites.py
bioa/validation/skill_validator.py
bioa/validation/validation_levels.py
bioa/validation/validation_report.py
docs/engineering/ADR-005-skill-validation-levels.md
docs/engineering/BIOA_2_WORK_MEMO.md
scripts/ci_check.sh
skills/deg_heatmap/validation/expected/expected_results.yaml
skills/deg_heatmap/validation/fixtures/input/DE_result.csv
skills/deg_heatmap/validation/fixtures/input/counts.csv
skills/deg_heatmap/validation/fixtures/input/group.csv
skills/deg_heatmap/validation/validation_report.yaml
skills/differential_expression/validation/expected/expected_results.yaml
skills/differential_expression/validation/fixtures/input/counts.csv
skills/differential_expression/validation/fixtures/input/group.csv
skills/differential_expression/validation/validation_report.yaml
skills/enrichment_analysis/validation/expected/expected_results.yaml
skills/enrichment_analysis/validation/fixtures/input/DE_result.csv
skills/enrichment_analysis/validation/fixtures/input/gene_sets.gmt
skills/enrichment_analysis/validation/validation_report.yaml
skills/explore_data/validation/expected/expected_results.yaml
skills/explore_data/validation/fixtures/input/counts.csv
skills/explore_data/validation/fixtures/input/group.csv
skills/explore_data/validation/validation_report.yaml
skills/gsea_prerank/validation/expected/expected_results.yaml
skills/gsea_prerank/validation/fixtures/input/DE_result.csv
skills/gsea_prerank/validation/fixtures/input/gene_sets.gmt
skills/gsea_prerank/validation/validation_report.yaml
skills/normalize_expression/validation/expected/expected_results.yaml
skills/normalize_expression/validation/fixtures/input/counts.csv
skills/normalize_expression/validation/fixtures/input/group.csv
skills/normalize_expression/validation/validation_report.yaml
tests/test_wp1_validation.py
```

未包含：`data/`、`envs/`、`.venv/`、`.pytest_cache/`、`qa/` 等本地状态（均被 `.gitignore` 忽略或不应提交）。提交信息按系统要求以 `Co-Authored-By: Claude Code <noreply@anthropic.com>` 结尾。

---

## 9. WP2-A 已提交 commits（2026-12-30）

- **`6c7be1c`** — `feat(bioa-2.0): add versioned schema snapshots and visualization tables`
  - `bioa/db/migrations.py`、`bioa/db/models.py`、`tests/test_db_migrations.py`
- **`955158d`** — `feat(bioa-2.0): add immutable visualization version repository`
  - `bioa/visualization/errors.py`、`bioa/visualization/versioning.py`、`bioa/visualization/models.py`、`bioa/visualization/__init__.py`、`tests/test_wp2_persistence.py`
- **`f5a403f`** — `feat(bioa-2.0): serialize concurrent visualization version creation`
  - `bioa/visualization/versioning.py`、`tests/test_wp2_concurrency.py`
- **`449ea34`** — `feat(bioa-2.0): add visualization ownership, integrity and initial version gate`
  - `bioa/visualization/service.py`、`tests/test_wp2_service.py`
- **Task 5 文档 commit** — `docs(bioa-2.0): record WP2-A persistence and migration snapshots`
  - 仅 `docs/engineering/ADR-003-db-migration.md`、`docs/engineering/ADR-002-visualization-separation.md`、`docs/engineering/BIOA_2_WORK_MEMO.md`（含此前工作区中未提交的 WP0/WP1 commit hash 状态与 §8 更新，已并入本次文档提交）。
  - 未暂存/提交 `docs/superpowers/`（design/plan 未跟踪文件）。

WP2-A 聚焦验证结果见 §4 `Session WP2-A 聚焦验证`；全量测试、`tests/test_phase5_step3_execution.py` 与 R 依赖测试未在 Task 5 subagent 中执行，由 controller 在隔离环境单独验证。

---

## 10. WP2-B 已提交 commits（2026-12-30）

- **`002f7a6`** — `feat(bioa-2.0): add reference line and annotation schema validation`
  - `bioa/visualization/models.py`、`validators.py`、`errors.py`、`__init__.py`、`tests/test_wp2_operations.py`
- **`f8ebd5f`** — `feat(bioa-2.0): add visualization operation taxonomy and patch allowlist`
  - `bioa/visualization/operations.py`、`__init__.py`、`tests/test_wp2_operations.py`
- **`7f88e2e`** — `feat(bioa-2.0): add visualization intent schema and deterministic parser`
  - `bioa/visualization/intent.py`、`__init__.py`、`tests/test_wp2_operations.py`
- **Task 4 文档/集成测试 commit** — `docs(bioa-2.0): record WP2-B operation model and intent semantics`
  - 仅 `docs/engineering/ADR-002-visualization-separation.md`、`docs/engineering/BIOA_2_WORK_MEMO.md`、`tests/test_wp2_operations.py`（79 tests）。
  - 未修改任何生产代码（集成测试未暴露需修复的 production gap）；未触碰 `data/bioa.db`、真实 workspace、科学代码、`AnalysisResult` schema、`presentation/rerender.py`、`project_chat.py`、DB/migration。
- **`467b733`** — `fix(bioa-2.0): fix WP2-B intent parser and validation edge cases`
  - `bioa/visualization/intent.py`、`models.py`、`validators.py`、`tests/test_wp2_operations.py`（79 → 87 tests）。
- **Final fix-wave 文档 commit** — `docs(bioa-2.0): record WP2-B final review fix wave`
  - `bioa/visualization/__init__.py`（docstring）、`docs/engineering/ADR-002-visualization-separation.md`、`docs/engineering/BIOA_2_WORK_MEMO.md`。

WP2-B 聚焦验证结果见 §4 `Session WP2-B 聚焦验证`；全量测试、`tests/test_visualization_style.py`、`tests/test_phase5_step3_execution.py` 与 R 依赖测试未在本 Task 4 subagent 中执行，由 controller 在隔离环境单独验证。

---

## 11. WP2-C1 已提交 commits（2026-12-30）

- **`1b91cee`** — `feat(bioa-2.0): add volcano visualization data adapter and registry`
  - `bioa/visualization/data.py`、`registry.py`、`__init__.py`、`tests/test_wp2_volcano_mvp.py`
- **`c423804`** — `feat(bioa-2.0): extend volcano renderer for reference lines, filters and labels`
  - `bioa/presentation/renderers/volcano.py`、`tests/test_wp2_volcano_mvp.py`
- **`14db83b`** — `feat(bioa-2.0): add staged visualization artifact publication and reconciliation`
  - `bioa/visualization/errors.py`、`versioning.py`、`publication.py`、`tests/test_wp2_render_persistence.py`、`tests/test_wp2_persistence.py`
- **`5cc51b6`** — `fix(bioa-2.0): harden staged publication verification and regeneration replay`
  - `bioa/visualization/publication.py`、`tests/test_wp2_render_persistence.py`
- **`028199e`** — `feat(bioa-2.0): add volcano visualization create, intent apply and restore flow`
  - `bioa/visualization/service.py`、`__init__.py`、`tests/test_wp2_volcano_mvp.py`
- **`04dd958`** — `feat(bioa-2.0): add visualization export copies and WP2-C1 documentation`
  - `bioa/visualization/exporters.py`（新增）、`bioa/visualization/__init__.py`（导出 `EXPORT_FORMATS`/`ExportResult`/`export_visualization`）、`tests/test_wp2_export.py`（5 tests）、`docs/engineering/ADR-002-visualization-separation.md`、`docs/engineering/BIOA_2_WORK_MEMO.md`。
  - 未触碰 `data/bioa.db`、DB/migration/schema、科学代码、`AnalysisResult` schema、`presentation/rerender.py`、`project_chat.py`。
- **`22bdfaa`** — `docs(bioa-2.0): correct WP2-C1 verification provenance and status`（Task 5 review round 1 docs fix）

WP2-C1 聚焦/phase5/audit/benchmark/全量验证结果见 §4 `Session WP2-C1 聚焦验证`（controller 已实际执行）；全分支终审 Ready to merge Yes（13 项 Minor parking 见 §4/ledger 记录）。WP2-C2/PCA 已完成（含 final-review fix wave，见 §12）；WP2-C3/enrichment、WP2-D 尚未开始。

---

## 12. WP2-C2 已提交 commits（2026-12-30）

- **`d1ad34c`** — `feat(bioa-2.0): add PCA annotation, filter and intent parsing support`
  - `bioa/visualization/models.py`、`validators.py`、`operations.py`、`intent.py`、`tests/test_wp2_operations.py`
- **`3539b6e`** — `fix(bioa-2.0): accept sample-name label phrasing in PCA intent parsing`
  - `bioa/visualization/intent.py`、`tests/test_wp2_operations.py`
- **`b7c6834`** — `feat(bioa-2.0): add PCA data adapter and confirmed group provenance resolution`
  - `bioa/visualization/data.py`、`registry.py`、`service.py`、`tests/test_wp2_pca.py`、`tests/test_wp2_volcano_mvp.py`
- **`1037542`** — `fix(bioa-2.0): enforce DatasetSpec root containment and restore xlsx table support`
  - `bioa/visualization/data.py`、`service.py`、`tests/test_wp2_pca.py`
- **`11e30bf`** — `feat(bioa-2.0): extend PCA renderer for group colors, highlights and labels`
  - `bioa/presentation/renderers/pca.py`、`tests/test_wp2_pca.py`
- **`54461fe`** — `feat(bioa-2.0): generalize publication for PCA and add PCA service flow`
  - `bioa/visualization/publication.py`、`service.py`、`tests/test_wp2_pca.py`
- **Task 5 文档 commit** — `docs(bioa-2.0): record WP2-C2 PCA adapter, group provenance and renderer support`
  - 仅 `docs/engineering/ADR-002-visualization-separation.md`、`docs/engineering/BIOA_2_WORK_MEMO.md`；无代码/测试改动。

**决策/裁决（WP2-C2）：**

1. **Group gate fail-closed**：只有 DatasetSpec `experimental_design` / `sample_metadata` 字段状态为 `user_provided` 或 `user_confirmed`（且分组表覆盖全部矩阵样本）时 group status 才为 `confirmed`；`unconfirmed`/`absent`/`invalid` 绝不参与颜色或过滤；`filters.display_only.groups` 在未确认状态下被拒绝。分组/矩阵 provenance 路径必须位于 allowed project roots 内。
2. **模块边界与共享表格读取器**：PCA adapter/service 不导入 `bioa.data`、agent 或 UI 层；`data.py` 的本地 stdlib 表格读取器（csv/gzip/zipfile/ElementTree）支持 CSV/TSV/TXT(.gz) 与 XLSX/XLSM，由 adapter 与 service group-provenance 解析（group 表读取与 matrix header coverage check）共用；final-review fix wave 已移除 service 中重复的 CSV-only reader；不调用 R。
3. **Source/旧版本不可变**：matrix artifact/`input:<key>` 与分组元数据只读，绝不改写源文件或既有 `visualization_versions`/`visualizations` 行；源矩阵/分组文件被篡改时 create/apply/export 验证拒绝（stale/integrity）。
4. **PCA 特征计算（final-review 修复，取代早先“保留 quirk”裁决）**：早先 `PCARenderer` 的 uniform-start power iteration 在 per-feature 中心化后（`Cov @ 1 = 0`）恒返回零特征值，导致所有样本重合于 (0,0)、PC1/PC2 variance 0.0%，阻塞 WP2-C2 功能完整性。final-review fix wave（commit `9958e3a`）改为确定性对称 Jacobi 特征分解（特征值降序、确定性 tie-break、特征向量 canonical sign），变量输入产生非零 PC1/PC2 variance 与真实坐标、重复渲染字节一致；常量输入仍为零方差；不改 `AnalysisResult` schema、科学分析流水线/R 算法。
5. **Publication chart-aware**：required metadata/params/replay 按 chart_type 区分（common + volcano 或 pca）；PCA 仅在 group 为 confirmed 时传递 `group_assignments`；Volcano 行为保持兼容。
6. **C2 完成范围**：PCA adapter/registry、matrix/input source resolution 与 confirmed group gate、renderer、patch allowlist/intent patterns、chart-aware publication、PCA create/apply-intent/restore/regenerate/export 流完成；**WP2-C3 与 WP2-D 尚未开始**。
7. **验证归属**：Task 5 subagent 本地聚焦 234 passed / audit 27 技能 0/0 / benchmark 8/8；final-review fix wave subagent 本地最终聚焦 244 passed（含 phase5 7；见 §4 Session WP2-C2 final-review fix wave 聚焦验证）。controller 隔离 sanitized 环境（HEAD `ae8ff2b`）已实际执行：聚焦 244 passed、phase5 10 passed、audit 27/0/0、benchmark 8/8、全量 992 passed / 9 已知本地 Windows R/UNC GEO/TCGA 环境失败（不计为通过，详见 §4 Session WP2-C2 controller 隔离 sanitized 环境验证）；真实 `data/bioa.db` 未被读取或修改。

**Final-review fix wave（2026-12-30，code/test commit `9958e3a` + 本 docs commit）：**

- **Critical — `PCARenderer` 零方差缺陷修复**：`bioa/presentation/renderers/pca.py` 原 `_power_iteration` 从 uniform 向量出发；feature 中心化后 `Cov @ 1 = 0`，导致 `w` 为 0、`lam1/lam2 = 0`、所有样本坐标 `(0,0)`、variance 0.0%。已替换为确定性对称 Jacobi 特征分解 `_symmetric_eigen`（降序特征值、确定性 tie-break、canonical sign、归一化），保留常量输入显式零方差路径与全部 renderer 参数/metadata/backcompat 契约；不改 `AnalysisResult` schema、科学分析流水线/R 算法。回归测试（更新 `test_pca_renderer_preserves_variance_coordinates_and_backcompat`、新增 `test_pca_renderer_eigen_computation_variance_and_zero_variance_edge`）断言变量输入非零 variance/非重合坐标、重复渲染 SVG/metadata 完全一致、两样本 PC1≈100%/PC2≈0%、常量输入零方差。
- **Important — service 共享 xlsx-capable 表格读取器**：删除 `bioa/visualization/service.py` 中重复的 CSV-only `_read_local_table`/`_decode_table_bytes`/`_detect_delimiter`，改为复用 `bioa/visualization/data.py` 的同一本地 stdlib reader（CSV/TSV/TXT(.gz)/XLSX/XLSM）；service group-provenance 解析（group 表与 matrix header coverage check）因此与 adapter/`dataset_flow.read_any_table` 一致。新增 service-level 测试 `test_pca_service_group_resolution_with_xlsx_matrix_and_csv_group` 与 `test_pca_service_group_resolution_with_csv_matrix_and_xlsx_group`，覆盖 XLSX 矩阵 + CSV 分组与 CSV 矩阵 + XLSX 分组均解析为 confirmed 并产生分组颜色/filter。
- **TDD/验证**：RED 4 failed（旧实现 0.0 variance / group.status invalid）→ GREEN 4 passed；最终聚焦套件 244 passed in 10.93s（subagent 本地运行）。Controller 隔离 sanitized 环境（HEAD `ae8ff2b`）验证：聚焦 244 passed、phase5 10 passed、audit 27/0/0、benchmark 8/8、全量 992 passed / 9 已知本地 Windows R/UNC GEO/TCGA 环境失败（详见 §4）；真实 `data/bioa.db` 未被读取或修改；C2 收尾时 WP2-C3（enrichment）与 WP2-D 尚未开始。

---

## 13. BioA 2.0 Beta 冲刺（2026-12-31，feature/bioa-2.0）

**范围：** WP2-C3 enrichment dotplot 基础 MVP、WP2-D 对话可视化核心、WP3 实用结构化数据理解、WP4 DE 端到端集成与 Beta 验证。

### 已提交 commits（2026-12-31）

- `32a4866` docs: Beta sprint baseline/recon log（`docs/engineering/BIOA_2_BETA_SPRINT_LOG.md`）
- `2a7bd84` feat(bioa-2.0): add conversational visualization flow (B1) — `bioa/agent/visualization_flow.py`、`project_chat.py` hook、intent required phrases、`tests/test_wp2_agent_flow.py`/`test_wp2_operations.py`
- `a768aa8` feat(bioa-2.0): add deterministic practical data understanding (B2) — `bioa/data/understanding.py`、`profiler.py`、`dataset_flow.py`、`data/__init__.py`、`tests/test_data_understanding.py`
- `5adc37a` fix(bioa-2.0): address B1 visualization flow review findings — export format phrases, execution `ok` flags, pending proposal/clarification precedence, mixed style+annotation follow-ups
- `d73deb5` fix(bioa-2.0): harden data understanding evidence and flow failure handling (B2) — unknown dimensions for uninspected files, single-level group confidence/confirmation, diagnostic build/save failure handling
- `056f4d7` docs(bioa-2.0): record Beta milestone 1 B1/B2 progress
- `a0146c7` feat(bioa-2.0): integrate DE understanding and visualization e2e (B3) — DE auto-Volcano v1 + PNG preview, legacy DE style compatibility projection, DataUnderstanding proposal/group confirmation UX, missing-group supply, `tests/test_beta_e2e.py`
- `088df7b` fix(bioa-2.0): harden group confirmation and understanding provenance (B3) — strict mapping/attachment validation, task-scoped understanding/provenance matching, confirmation groups from confirmed proposal/understanding
- `5d9c3b4` fix(bioa-2.0): preserve attached group metadata and verify samples (B3) — preserve batch/paired metadata columns; sample-set verification
- `052b3de` docs(bioa-2.0): record Beta milestone 2 B3 e2e integration
- `0cebca0` feat(bioa-2.0): add basic enrichment dotplot MVP (C3) — `EnrichmentDotplotAdapter`、`EnrichmentDotplotRenderer`、`highlight_terms`、allowlist/validation、chart-aware publication、`tests/test_wp2_enrichment_dotplot.py`
- 最终文档 commit：`ADR-006`、`ADR-002` 更新、本备忘录 §13、`BIOA_2_BETA_COMPLETION_REPORT.md`、sprint log（hash 见最终提交/Git 状态）

### 关键决策/实现

1. **WP3 `bioa.data_understanding/v1`**：确定性无 LLM 结果模型（files/file_id/observed dimensions、column_profiles、inferred data/expression types、HIGH/MEDIUM/LOW confidence、structured evidence、candidate gene/sample/group columns、warnings、required_user_confirmations）；未检查文件 dimensions 为未知而非 0×0；模糊整数/log/未知矩阵绝不自信标记为 counts；单水平分组降级 LOW 并需确认；`dataset_flow` 持久化 `datasets/<id>.understanding.json`，失败仅记录诊断不阻塞主流程；proposal 中显示 compact understanding + 显式样本分组确认；缺失分组需严格映射/附件（拒绝重复/不完整/未知样本/不可枚举 counts；附件保留 batch/paired 元数据列；sample-set 校验）；manifest/provenance 记录 `dataset_spec_sha256`/`data_understanding_path`/`data_understanding_sha256`（仅 task-scoped 或 dataset-id 匹配）。
2. **WP2-D 对话流**：`bioa/agent/visualization_flow.py` + 最小 `project_chat` hook（不改写 project_chat）；解析目标/ownership；从已保存 DE result 创建 Volcano v1；style/display filter/reference line/highlight/top-N 产生不可变版本；restore previous/list/export；阈值歧义持久化为一个问题并按参考线/显示过滤/重算确定性路由；分析重算/待确认 proposal 优先交回既有分析流程；不调用 R/SkillExecutor；返回 `AnalysisResult:`/`Visualization: ... vN`/artifact 路径/`analysis_rerun=False`/`execution.ok`；更新 `latest_visualization`。
3. **WP4 集成/兼容**：成功 DE 后自动创建 Volcano v1（幂等、纯 Python、失败仅警告）并把既有 `volcano.png` 作为终端图像 descriptor，保留旧 artifacts 名称集合；旧 DE style/highlight 请求通过窄兼容投影保持 legacy 字段（`skill=differential_expression`、`execution.rerendered`、`analysis_rerun=False`、同 `run_id`、legacy params/summary style+highlight、assistant `未重新运行统计分析`），仅双写展示字段，不改 scientific counts/latest_run/源文件/AnalysisResult；`visualize_de` 保持 legacy；组合 style+highlight 只产生一个不可变版本。
4. **WP2-C3 enrichment dotplot**：`enrichment_result.csv` 必需列 `pathway/n_genes/fold_enrichment/padj`；内存 display filters `max_padj`/`min_gene_count`/`top_n`；确定性 SVG 点图（x=fold enrichment、点大小=n_genes、颜色=-log10(padj)、size legend、highlight_terms、受保护核心 metadata + extra IDs）；allowlist/严格值校验；chart-aware publication 仅通用元数据/参数；service create/apply/restore/regenerate/export 通过既有路径；legacy `enrichment_plot` 未改；WP2-D enrichment create 路由未启用（文档明示）。
5. **已知边界**：完整 legacy DB `Artifact`/`presentation_update` ProvenanceRecord/metadata 双写未穷尽（仅展示上下文/结果产物兼容 + 既有 legacy 测试通过）；PCA create 与 enrichment create 仅 service/API 可用，WP2-D 尚未开放自然语言创建；无 `/viz` slash 命令；WP3 低置信度确认若干仍为建议/现有 interviewer+QC 门控，未统一为所有路径硬阻断；真实 `data/bioa.db` 未触碰。

### 验证（实际运行）

- Controller 隔离 sanitized 环境（HEAD `0cebca0`）：
  - 聚焦 15 文件（`test_beta_e2e`、`test_wp2_agent_flow`、`test_wp2_enrichment_dotplot`、`test_data_understanding`、`test_wp2_operations/volcano_mvp/pca/service/render_persistence/export/persistence/concurrency`、`test_wp0_compatibility`、`test_db_migrations`、`test_presentation_phase5`）：**295 passed in 206.88s**（含真实 DE Scenario A）。
  - `--audit-skills --json`：exit 0，27 技能 0 error/0 warning。
  - `--benchmark --json --benchmark-out /tmp/bioA_benchmark_beta.json`：exit 0，8/8 passed；`benchmarks/reports/` 未留下。
  - 全量（101 测试文件，A=55/B=46，HEAD `0cebca0`）：Group A **616 passed** in 699.03s（EXIT=0）；Group B 干净重跑 **428 passed / 8 failed** in 571.50s（EXIT=1）；合计 **1044 passed / 8 failed**（1052 tests）。8 个失败全部为已知本地 Windows R/UNC GEO/TCGA 环境限制（4 `test_geo_download.py` + 4 `test_tcga_download.py`；`test_download_analysis_flow.py` 本轮通过），无新增回归，不计为通过。首次 Group B 运行额外出现 2 个与环境副作用有关的失败（会话测试创建了 gitignored `envs/bioa-base` conda env，被检测为 mamba 后端）；已把 `envs/bioa-base` 与锁文件移至 `/tmp/bioa_env_backup_beta/`（可逆备份），受影响两项测试复跑 2 passed，并干净重跑 Group B 得到上述结果。
- Subagent 本地（不归为 controller 隔离环境）：B3 报告 legacy R 套件 37 passed（sanitized R env）；B3 fix 后 `test_beta_e2e`+`test_wp2_agent_flow` 27 passed；C3 11 tests + 207 focused；controller 已独立复跑 295 focused。
- 已知 9 个本地 Windows R/UNC GEO/TCGA 环境失败仍不计为通过；云端 Linux+R 环境本机不可用。
- 审查：B1 review 1 Critical+3 Important → `5adc37a` → re-review Approved；B2 review 3 Important → `d73deb5` → Approved；B3 review 3 Important → `088df7b` + attachment regression → `5d9c3b4` → Approved；C3 review Approved（无 Critical/Important）。
- 真实 `data/bioa.db` 未读取或修改；无 DB migration/科学算法/AnalysisResult schema 变更；新增文档 `ADR-006`、`BIOA_2_BETA_COMPLETION_REPORT.md`、`BIOA_2_BETA_SPRINT_LOG.md`。

### Beta 后续 P1 事项（D1/D2/D3，2026-12-31）

- **D2 `/viz` 命令**（`bb31123`）：`bioa.services.translate_visualization_slash_command` 纯翻译（`/viz history|list` -> 查看图表历史；`/viz restore|previous|undo|<N>` -> 恢复；`/viz export [svg|png|pdf|tiff]` -> 导出；无效输入 usage 无副作用）；TUI COMMAND_SPECS/help/dispatch 与 classic completion/help/`_run_message` 复用正常 turn 管线（不调用 R/不消费附件）；`tests/test_viz_commands.py` 48 tests；评审 Approved（Minor：非十进制数字 selector 防御、TUI anchor、附件保留/忙碌路径测试、tif/vN 同义词）。
- **D1 PCA/enrichment 创建路由与 enrichment intent**（`7643bd1`，修复 `b13dbfd`）：`_handle_create` 支持 PCA（`normalized_matrix` 等矩阵 artifact 优先，或 provenance `input:<key>` counts 等 input 引用；allowed-root 包含性检查先于读取/hash；不误选 DE 结果表；未确认分组保持不发明分组；确认组通过 service gate）与 enrichment dotplot（`enrichment_result` artifact/列兼容检查；跨图表新建独立 visualization 不改既有）；enrichment-only 确定性解析组合 `top_n`+`max_padj`、`min_gene_count`、`highlight_terms`/清除；terminal-image guard 仅对带 chart hint/viz id 的 executable 操作生效，防止样式/图片混合请求被劫持；评审 3 Important（组合 cue 丢失、highlight 贪婪吞并、image-view 劫持）全部修复并经 scoped re-review Approved；测试追加于 `tests/test_wp2_agent_flow.py`/`tests/test_wp2_operations.py`。
- **D3 DE 兼容 DB 双写**（`9acddec`）：`_build_legacy_de_compat_result` 增加 task/ownership 校验（无效/缺失 Task 时跳过 DB 行且不失败）；写 DB `Artifact`（id=version.id、canonical SVG path、sha256、size、legacy meta + visualization/version IDs、lineage、rerender_version，幂等）、`ProvenanceRecord(presentation_update)`（legacy payload + viz/version IDs，去重）、`latest_artifact:volcano`、`metadata.json`/`metadata_differential_expression.json`（`bioa.visual_metadata/v1`，侧车失败仅 warning）；仅展示字段；源 `DE_result.csv`/`de_summary.json`/AnalysisResult/latest_run/科学计数不变；`tests/test_compat_dualwrite.py` 6 tests；评审 Approved（Minor：混合链 rerender_version 单调、非法 artifact_ids 防御、sidecar task 门控、ownership 测试等延后）。
- Controller 隔离 sanitized 验证（HEAD `9acddec`）：聚焦 11 文件 **276 passed in 102.81s**；audit-skills 27/0/0 exit 0；benchmark 8/8 exit 0。全量（103 文件，A=57/B=46）：Group A **681 passed / 1 failed** in 662.74s（EXIT=1）；Group B **428 passed / 8 failed** in 587.62s（EXIT=1）；合计 **1109 passed / 9 failed**（1118 tests）。9 个失败全部为已知本地 Windows R/UNC GEO/TCGA 环境限制（`test_download_analysis_flow.py::test_geo_download_chains_to_extract_and_de` + 4 `test_geo_download.py` + 4 `test_tcga_download.py`），无新增回归，不计为通过；`envs/bioa-base` 未重新出现；真实 `data/bioa.db` 未触碰。
- 未完成/边界更新：WP3 低置信度确认仍为展示/既有 interviewer+QC 门控而非统一硬阻断；enrichment 通路名含 and/和 等连接词时高亮 term 拆分保守；混合请求澄清文案通用；`/viz` minor 输入/滚动 polish；非 SVG 导出依赖外部转换器；跨图表原地转换仍不支持；legacy 未迁移图表保持原路径；真实 `data/bioa.db` 未触碰。
