# BioA 2.0 WP2 — Visualization Intelligence Engine 设计文档（Revised）

- **日期:** 2026-12-30（owner design review 修订版）
- **分支:** `feature/bioa-2.0`
- **状态:** 待 owner 批准（批准前不写实现代码）
- **依据:** `docs/engineering/BioA_2.0_Engineering_Implementation_Specification_v1.0.md` §6/§12.5，
  `docs/engineering/ADR-001..005`，`docs/engineering/BIOA_2_WORK_MEMO.md`（WP0/WP1 已提交于
  `72cd80c`、`8c32892`）
- **实施顺序（不变）:** **WP2-A → WP2-B → WP2-C（C1 Volcano MVP → C2 PCA → C3 Enrichment Dotplot）→ WP2-D**
- **已选方案（不变）:** 方案 A（独立 Visualization 服务/版本表，旧 rerender 迁移期保留，WP2-D 切换）；
  复用现有 Python SVG renderer + `StyleSpec`；不引入 Plotly / 第二渲染引擎 / 第二样式词表；不改科学算法、
  不改 AnalysisResult schema、不重写 `project_chat.py`。

---

## 1. 意图与为什么

用户完成科学分析后，用自然语言继续调整图表（颜色、阈值参考线/显示过滤、标注、恢复、导出）。
可视化请求**只能**更新可视化状态（`VisualizationSpec` 及其不可变版本）或在明确要求重算时转入新的分析提案；
不得在可视化请求中静默调用 R Skill、修改 `AnalysisResult` 或修改源 CSV/JSON 产物。

验收示例（中文原话）：
- “把上调基因改成红色。”
- “把阈值参考线改到 0.01” / “只显示 padj < 0.01 的点” / “把显著性阈值改为 0.01”（若语义不清需澄清，见 §5.2）
- “只标记 TP53、EGFR 和 MYC。”
- “恢复到上一版。”
- “导出当前图表。”

除了明确的“重新计算/重做分析”请求走既有分析提案外，整个过程只产生新的 `VisualizationSpec` 版本
（或恢复/导出操作），**不调用 R 分析流程**。

---

## 2. 目标、非目标、反目标

### Goals
- 建立 `visualizations` / `visualization_versions` 表与 version 2 迁移；**每个 schema version 显式冻结快照**；
  历史数据库校验绝不依赖未来 ORM 模型。
- `create_version()` 具备并发控制：同一 visualization 写串行化、唯一约束、显式冲突异常、父版本归属验证、
  单调递增版本号、restore 后允许分支。
- 区分 **display filters（隐藏/过滤点）** 与 **reference lines（视觉阈值线/视觉分类）**，并严格区分
  **scientific recalculation（分析变更）**；歧义时只问一个澄清问题。
- 定义 operation taxonomy、结构化 Intent（`bioa.visualization_intent/v1`）及按 chart type 的 Patch Allowlist。
- 复用现有确定性 Python SVG renderer + `StyleSpec`；`enrichment_dotplot` 作为现有 registry 的新 renderer。
- 建立 staged artifact publication：唯一 staging 渲染 → 校验/hash → 仅在渲染成功后持久化版本 →
  协调最终文件发布与 DB commit → 明确崩溃/孤儿文件恢复；不声称跨文件系统/SQLite 事务原子性。
- 明确 chart type identity：一个 `visualization_id` 只对应一种 chart type；跨图表创建新 visualization；
  MVP 不支持原地跨图表转换（`CHART_TYPE_CHANGE` 仅预留/显式兼容表，默认空）。
- AnalysisResult / project / artifact ownership 校验与 artifact hash / `data_ref` 完整性校验。
- 明确 render artifacts 与 export copies 区别；export 绝不修改任何 `VisualizationVersion`。
- WP2-C 分三小步：**C1 Volcano MVP → C2 PCA → C3 Enrichment Dotplot**。
- WP2-D 接入多轮对话、TUI、历史/恢复/导出，保留迁移期 legacy 兼容双写；明确“未重新运行科学分析”。

### Non-goals
- Plotly、Web 前端、热图/MA/GSEA（MVP-2）、云端 CI、真实 `data/bioa.db` 操作。
- 新 R Skill、修改统计分析算法、修改 `AnalysisResult` schema、重写 `project_chat.py`。
- 跨图表类型原地转换（如 Volcano→PCA 复用同一 visualization_id）——推迟到 MVP 之后。
- 分析参数重算自动化——走既有分析提案/确认流程。
- eager 分析完成时自动创建 visualization（当前设计为懒创建基线 v1，见 §5.1/§8）。

### Anti-goals（视为失败）
- 可视化请求触发 `SkillExecutor`/R runner（除非用户明确要求重新计算分析）。
- 把展示过滤/参考线当作科学阈值重算，或把科学重算静默当作 display filter。
- 阈值歧义时静默选 display filter 或静默改参考线；不澄清。
- 修改 `AnalysisResult`、重算并改写科学 summary、覆盖源 CSV/JSON。
- 原 version 行/`spec_json` 被更新或删除；无效 patch/渲染失败留下 DB 版本；restore 改写历史。
- 历史 schema 校验读取未来 ORM metadata；fresh DB 跳过顺序迁移。
- 改变既有 visualization 的 `chart_type`；DB `visualizations.chart_type` 与 version spec chart_type 不一致。
- 并发 `create_version` 产生重复版本号/丢失更新/不一致 current 指针。
- export 修改 `VisualizationVersion` 或 canonical render artifact。
- 破坏既有 27 技能、TUI、WP0/WP1 测试（已知 9 个本地 WSL/Windows R 下载测试环境限制除外）。

---

## 3. 现有架构约束（已核对代码）

- **ADR-001:** `AnalysisResult` 文件型存储、写一次、不可变；`ArtifactStore` 已具备原子独占发布 +
  进程内/跨进程锁（C2）。
- **ADR-002:** `bioa/visualization/` 为领域层；`VisualizationSpec`（`bioa.visualization_spec/v1`）
  已有 `analysis_result_id`、`chart_type`、`data_ref`、`encoding`、`filters.display_only`、
  `transforms`、`style: StyleSpec`、`annotations`、`renderer`；`legacy.py` 可读 `bioa.visual_metadata/v1`。
- **ADR-003（本设计修订）:** `bioa/db/migrations.py` 当前对 v1 使用冻结 `BASELINE_SCHEMA`/`BASELINE_DDL`，
  但对 `version > 1` 仍使用最新 ORM metadata —— **本次 WP2-A 必须改为显式版本化冻结 schema 快照**（§5.1），
  历史校验绝不读取未来 ORM 模型。
- **ADR-004:** ggplot2 为技能初始静态渲染；Python SVG renderer（`bioa/presentation/renderers/` +
  `RendererRegistry`）为确定性细化渲染；`StyleSpec` 已有 `up_color`/`down_color`/`neutral_color`。
  现有 `enrichment_plot` 是条形图，**尚无** `enrichment_dotplot` renderer（C3 新增到现有 registry）。
- **当前多轮样式路径（WP2-D 前）：** `project_chat._apply_style_refinement` →
  `presentation/rerender.apply_presentation_update`，状态在项目记忆/DB artifacts/provenance；
  `SKILL_PRESENTATION_PARAMS` 仍把 DE 的 `padj_cutoff`/`lfc_cutoff` 当展示参数，`_refresh_summary_from_table`
  会按展示阈值重算项目记忆 summary——WP2-D 必须修正该语义冲突。
- **当前现有输出：**
  - `differential_expression`：`DE_result.csv`（`gene,genesymbol,entrezid,logFC,pvalue,padj`）、`de_summary.json`、`volcano.png`。
  - `explore_data` / `normalize_expression`：PCA 图 `pca`/`normalized_pca` PNG + 矩阵产物；现有
    `PCARenderer` 可读矩阵表生成 SVG，尚未按 group 着色。
  - `enrichment_analysis`：`enrichment_result.csv`（`pathway,n_genes,n_background,n_overlap,expected,fold_enrichment,pvalue,padj`）。

---

## 4. 方案选择（Approaches）

### 方案 A（已选，保持不变）：新增独立 Visualization 服务与版本表，旧 rerender 保留到 WP2-D 切换
- WP2-A/B/C 在 `bioa/visualization/` 建立服务、repository、operation/intent、adapter 与表，不立即改现有对话路径；
  WP2-D 再把已迁移 chart type 的请求路由到新服务，旧 `apply_presentation_update` 保留给未迁移图表。
- 优点：每阶段可独立测试/评审；最大程度保护既有 TUI/风格/provenance 测试；Volcano 先打通。
- 代价：WP2-D 前两条路径并存，需要在 D 阶段明确分流与兼容双写。

### 方案 B（不选）：立即替换 `presentation/rerender.py`
- 单一代码路径但回归面大、拖慢 A/B/C，不符合增量演进。

### 方案 C（不选）：复用现有 `artifacts`/`provenance_records` 存版本
- 缺少显式版本身份/父版本/current 指针/不可变约束，历史查询与恢复不可靠，与规范 §6.8/ADR-003 冲突。

### 渲染与 schema 选择（保持不变 + 修订）
- MVP 使用现有确定性 Python SVG renderer（`volcano`、扩展后的 `pca`、新增 `enrichment_dotplot`），
  复用 `StyleSpec` 与 `FigureArtifact` 元数据；不新增渲染引擎。
- 数据库校验改为显式冻结的 **versioned schema snapshots**（v1, v2, ...），不依赖最新 ORM。

---

## 5. 详细设计（WP2-A → WP2-B → WP2-C1/C2/C3 → WP2-D）

### 5.1 WP2-A — Visualization Persistence（含修订 1/2/4 强制要求）

#### 5.1.1 数据库模型（`bioa/db/models.py`）

`visualizations`（chart resource identity）
- `id` String PK（`viz-...`）
- `project_id` FK `projects.id` NOT NULL
- `analysis_result_id` String NOT NULL（逻辑引用文件型 AnalysisResult，不建 SQL FK）
- `chart_type` String NOT NULL（**创建后不可变**；见 §5.1.6 chart identity）
- `current_version_id` String NULL（逻辑指向 `visualization_versions.id`，不建循环 SQL FK）
- `current_version_number` Integer NULL
- `created_at` / `updated_at` DateTime

`visualization_versions`（不可变历史，只插入）
- `id` String PK（`vviz-...`）
- `visualization_id` FK `visualizations.id` NOT NULL
- `version_number` Integer NOT NULL（每 visualization 从 1 单调递增）
- `parent_version_id` String NULL（逻辑指向同一 visualization 的已有版本；允许分支）
- `operation` String NOT NULL（`CREATE` 或 operation taxonomy 值）
- `user_request` Text NULL（原始用户请求，审计）
- `spec_json` JSON NOT NULL（完整 `VisualizationSpec` JSON；创建后永不更新）
- `renderer_metadata_json` JSON NULL（创建后永不更新）
- `output_artifact_refs_json` JSON NULL（`[{path, sha256, format, renderer, ...}]`；创建后永不更新）
- `created_at` DateTime
- `UniqueConstraint("visualization_id", "version_number", name="uq_viz_version_number")`
- 必要索引（`visualization_id`；由 unique 约束覆盖部分查询）。

#### 5.1.2 版本化冻结 Schema 快照（Required Revision 1，强制）

- 在 `bioa/db/migrations.py` 定义显式 **`SCHEMA_SNAPSHOTS: dict[int, dict[str, tuple[str, ...]]]`**
  （或等价常量名；表名 → 冻结列名集合），至少：
  - **snapshot v1**：冻结原始 17 表 baseline（可复用现有 `BASELINE_SCHEMA`，与 `BASELINE_DDL` 保持一致）。
  - **snapshot v2**：v1 的 17 表 + 显式列出的 `visualizations`、`visualization_versions` 列清单（与 v2 ORM/DDL 精确一致）。
  - 未来每个新版本必须同时新增自己的冻结 snapshot（如 v3 = v2 + ...），随对应 migration 提交；不得回填修改旧 snapshot。
- `expected_schema_for_version(version)` **只返回该版本冻结 snapshot**；若该 version 没有 snapshot，抛
  `SchemaMigrationError("no frozen schema snapshot for version ...")`。**绝不**再用 `Base.metadata` / 最新 ORM 模型
  做历史或运行时校验（`_latest_orm_schema()` 从校验路径移除；ORM metadata 最多用于开发测试断言 snapshot 与当前模型一致）。
- `validate_schema(engine, version=...)`：
  - legacy `user_version=0` 及 v1 库按 **snapshot v1** 校验；v2 库按 **snapshot v2** 校验；vN 按 snapshot vN 校验；
  - 缺失表/列报 `SchemaMigrationError` 且不修改数据库；额外表/列按 additive 兼容容忍（但必需列必须齐全）。
- `migrate_database()` 流程：
  - legacy v0：按 snapshot v1 校验 → 标记 `user_version=1` → 顺序执行迁移 2..CURRENT；
  - vN（N≥1）：按 snapshot vN 校验 → 顺序执行待应用迁移（每个迁移在同一事务内更新 `user_version`）→ 用目标 snapshot 校验；
  - **fresh DB：用冻结 v1 `BASELINE_DDL` 创建 v1 baseline 并写 `user_version=1`，然后按序执行全部已注册迁移
    （v2, v3...）；不得 `Base.metadata.create_all()` 或跳过顺序迁移。**
  - 启动/迁移前断言：`SCHEMA_SNAPSHOTS` 覆盖 `1..CURRENT_SCHEMA_VERSION` 的每个版本，且 `MIGRATIONS` 覆盖
    `2..CURRENT_SCHEMA_VERSION` 的每个版本；缺失立即报错。
- **迁移 v2：** `CURRENT_SCHEMA_VERSION=2`；`MIGRATIONS` 增加 `Migration(version=2, name="create visualization tables",
  upgrade=_add_visualization_tables)`，DDL additive/可重复安全并与 snapshot v2 列一致（`IF NOT EXISTS` 或 runner 保证只应用一次）。
- 测试（强制）：
  - snapshot v1/v2 与对应 DDL/数据库列一致；`SCHEMA_SNAPSHOTS` 缺失某版本错误；未来 ORM 模型添加到
    `Base.metadata` 后，v1/v2 校验 **不受影响**（证明不依赖未来 ORM）；
  - fresh DB + 多迁移顺序执行（创建 v1 baseline，然后 v2，逐次 user_version 更新）；
  - v1 升级 v2、legacy v0 升级 v2 数据保留；只使用临时 SQLite，绝不碰 `data/bioa.db`。
  - 更新既有硬编码 version=1 的迁移测试为 `BASELINE_SCHEMA_VERSION`/新当前版本或显式版本。

#### 5.1.3 并发 `create_version()` 控制（Required Revision 2，强制）

- **串行化同一 visualization 的版本创建写入：**
  - 应用层：per-visualization 锁管理器（进程内 `threading.Lock` 按 visualization_id + 跨进程 advisory 文件锁
    `fcntl.flock`，锁文件位于项目工作区 `<project_workspace>/.viz_locks/<visualization_id>.lock` 或服务注入的
    `lock_root`；无 `fcntl` 平台仅线程锁并文档说明不声称跨进程保证）。
  - DB 层：使用 SQLite **短写事务 `BEGIN IMMEDIATE`** 获取写锁（**不依赖 `SELECT ... FOR UPDATE`**，SQLite 无行锁）；
    写事务只覆盖版本分配/插入/current 指针更新（毫秒级），渲染在事务外完成（见 §5.3 staged publication）。
  - DB 约束：`UNIQUE(visualization_id, version_number)` 作为最终防线；捕获 `IntegrityError` 转为显式异常。
- **`create_version()` 契约：**
  - 输入包含 `visualization_id`, `spec`, `operation`, `user_request`, `parent_version_id`（默认 current_version_id；
    必须显式属于该 visualization，否则抛 `VisualizationVersionConflictError`/`VisualizationValidationError`），
    可选 `expected_parent_version_id` / `expected_version_number` 用于乐观校验。
  - 计算 `next_version = max(version_number)+1`（在该 visualization 内严格单调递增；restore 不降低/不复用版本号）。
  - 同一 short transaction 内插入 version 行并更新 `visualizations.current_version_id`/`current_version_number`/`updated_at`，
    保证 current 指针与最新插入一致；任何失败回滚，不修改任何旧行。
  - 并发/版本冲突显式抛 **`VisualizationVersionConflictError`**（含 visualization_id、expected/actual version 信息）：
    包括 expected 不匹配、唯一约束冲突、parent 不再是当前/归属不符等；调用方可刷新状态并决定是否重试；
    不可静默覆盖或覆盖他人版本。
  - **分支（branching）：** restore 旧版本只把 current 指针指到旧版本；之后新的 `create_version()` 的
    `parent_version_id = 当前(恢复后)版本`，`version_number = max+1`，形成分支；历史保持线性版本号 + parent 链。
  - `create_visualization()` 初始 v1 同样在锁 + 短事务内写入 visualization（chart_type、current=version 1）与 version 1；
    任何失败不留下 visualization 行。
- **并发测试（强制，WP2-A，全部临时目录/SQLite）：**
  - 多线程 + 多进程（`subprocess`/spawn）对同一 visualization 并发 `create_version`：所有成功版本号唯一且单调递增；
    `current_version_id/number` 与最后成功提交一致；唯一约束无重复；冲突方收到明确的
    `VisualizationVersionConflictError`（不静默成功/不丢更新）。
  - 同 expected parent/version 竞争：仅一个成功，其余冲突。
  - `parent_version_id` 属于其它 visualization → 拒绝。
  - restore 到旧版本后再创建新版本 → parent 为恢复版本、version_number=max+1，旧版与新分支均保留。
  - 并发 `create_visualization` + `create_version` 不产生孤儿版本/错误 current 指针。

#### 5.1.4 不可变 Repository 写入规则（Clarification 3）

- `bioa/visualization/versioning.py`（或 repository）对 `visualization_versions` **只暴露 insert/read 操作**；
  **不提供 update/delete API**；service 不得修改已存在 version 行的任何列
  （`id, visualization_id, version_number, parent_version_id, operation, user_request, spec_json,
  renderer_metadata_json, output_artifact_refs_json, created_at`）。
- 唯一允许的可变状态：`visualizations.current_version_id`、`current_version_number`、`updated_at`
  （restore 与创建新版本时）。`visualizations.chart_type`、`analysis_result_id`、`project_id`、`id` 创建后不可变。
- 所有写入前用 `validate_visualization_spec(spec)` 与 chart type 一致性校验；`spec_json` 以规范化 JSON 保存。
- 测试：创建 v2 后 v1 行逐字段不变；restore 后所有版本行不变仅 current 指针变化；repository 模块无 update/delete 接口；
  无效 spec/DB 失败不落库。

#### 5.1.5 Ownership 与数据完整性校验（Clarifications 1, 2）

- **项目/AnalysisResult/artifact 归属：**
  - `project_id` 必须存在于 DB `projects`；
  - `analysis_result_id` 必须能通过项目 workspace 的 `ArtifactStore` 加载，且 `result.project_id == project_id`
    （不为空时必须严格一致；不允许跨项目结果）；
  - `data_ref.artifact_id` 必须存在于该 `AnalysisResult.artifacts` 中（逻辑名/artifact ID 匹配），且其文件路径存在、
    属于该结果/项目允许的输出/工作区路径；拒绝其它项目/其它结果的 artifact 引用（`VisualizationOwnershipError`）。
- **Artifact hash / `data_ref` 完整性：**
  - 规范化 `spec.data_ref.content_hash` 与 `result` artifact `checksum`（接受 bare hex 或 `sha256:<hex>`）；
    两者必须一致，且与源文件实际 SHA-256 一致；源文件缺失或 hash 不匹配抛
    `VisualizationStaleError`/`VisualizationDataIntegrityError`，不渲染、不自动修复源文件。
  - 任何创建/版本渲染/重渲染（含缺失 artifact 再生成）前均执行该校验；源 artifact 改变后旧 visualization 明确标记 stale，
    需要显式重新绑定/新分析，不得静默渲染错误数据。
- 测试：不存在 project/result、result.project_id 不匹配、artifact 不在 result、文件缺失、content_hash 不匹配、
  文件实际 hash 被篡改、跨项目 artifact 引用全部拒绝且不落库。

#### 5.1.6 Chart Type Identity（Required Revision 5，强制）

- **身份规则：一个 `visualization_id` 只代表一种 chart type。** `visualizations.chart_type` 创建后不可变；
  每个 version 的 `spec_json.chart_type` 必须等于所属 `visualizations.chart_type`；
  `create_version` 校验不一致则抛 `VisualizationChartTypeMismatchError`，不落库；读取时验证/报告不一致。
- Volcano → PCA、Volcano → Enrichment Dotplot 等跨图表请求必须**创建新的 visualization 资源**（新 `visualization_id`，
  绑定相同或合适的 `AnalysisResult`/data_ref，从 v1 开始），不得复用/修改原 visualization 的 chart_type。
- **`CHART_TYPE_CHANGE` 处理：**
  - operation taxonomy 保留该枚举；实现中维护显式 `COMPATIBLE_CHART_CONVERSIONS` 注册表，**MVP 注册表为空**；
  - 未显式注册兼容转换时，`CHART_TYPE_CHANGE` 意图不生成 in-place spec patch：若目标 chart 有 adapter 且源数据兼容，
    由控制流创建新 visualization（等价 `CREATE_VISUALIZATION`）；否则返回 needs_clarification/unsupported。
  - 未来即便启用兼容转换，也必须遵守 chart identity（不得原地修改已有 visualization 的 chart_type；如确实需要，必须作为新
    visualization 或显式版本化的新资源，另行设计评审）；MVP 完全推迟跨图表转换。
- 测试：`create_version` 传入不同 chart_type spec 被拒绝且 DB/version 不变；Volcano→PCA 请求创建新 viz 且旧 viz 不变；
  DB chart_type 与所有 version spec_json chart_type 一致。

#### 5.1.7 初始 Visualization v1 创建与渲染（Clarification 8）

- 采用 **懒创建 + 基线 v1 回填**（不修改分析完成钩子）：
  - 对已保存 `AnalysisResult` 的首次可视化/控制交互（样式、参考线、过滤、标注、历史、导出）：
    若该结果尚无 visualization，创建基线 `v1`（`operation="CREATE"`，默认 `StyleSpec`/图表配置，只读吸收当前 legacy
    项目记忆中的样式/高亮快照；不修改 legacy 源数据），**按 §5.3 staged publication 成功渲染并校验后**才持久化
    visualization + version v1（含 output_artifact_refs）；若初始渲染失败，则不创建任何 visualization/version 行。
  - 若首个请求是 patch（如改色/过滤/标注）：创建基线 v1 成功后，再应用该 patch 创建 **v2**（parent=v1，version_number=2），
    回复“已更新为 v2”；历史含 v1/v2。若首个请求仅是查看历史/导出/恢复：只创建基线 v1（导出/读取可再生成），不额外 patch 版本。
  - 后续交互直接在当前 visualization 上创建新版本；不重复创建基线。
- 测试：首次样式请求产生 v1+v2 且 R 未被调用；初始渲染失败不落库；导出/历史首次请求只产生 v1；legacy 样式只读导入不改源。

#### 5.1.8 持久化/服务最小接口（WP2-A）

- `bioa/visualization/versioning.py`：repository（`create_visualization`, `create_version`, `get_visualization`,
  `get_current_version`, `get_version`, `list_versions`, `list_visualizations`, `restore_version`, 锁管理/冲突异常）。
- `bioa/visualization/service.py`：WP2-A 提供无渲染或可被 C 注入渲染器的持久化/校验/恢复入口（ownership/data_ref 校验、
  版本创建/查询/恢复）；渲染/导出在 WP2-C 完整接入。
- `bioa/visualization/models.py`：新增 `new_version_id()` 与必要的版本/异常模型；保留 `VisualizationSpec` 兼容。
- 测试：上述 WP2-A 全部要求（snapshots、concurrency、immutability、ownership/integrity、chart identity、initial v1、
  restore/branching）。

---

### 5.2 WP2-B — Visualization Operation Model（含修订 3）

#### 5.2.1 Operation taxonomy
- `VisualizationOperation` 枚举：`STYLE_UPDATE`, `DISPLAY_FILTER`, `PLOT_TRANSFORM`, `ANNOTATION_UPDATE`,
  `CHART_TYPE_CHANGE`, `ANALYSIS_UPDATE`, `NEW_ANALYSIS`（内部创建值 `CREATE`，不作为用户 patch 操作）。
- `EXECUTABLE_OPERATIONS`：`STYLE_UPDATE`, `DISPLAY_FILTER`, `PLOT_TRANSFORM`, `ANNOTATION_UPDATE`；
  `CHART_TYPE_CHANGE` 按 §5.1.6 处理（MVP 转为新建 visualization，不原地改 chart_type）；
  `ANALYSIS_UPDATE`/`NEW_ANALYSIS` **永不**作为 spec patch 执行，只返回需要分析提案/澄清的结果。
- 控制意图（Intent `control` 或独立 `VisualizationControlIntent`，不属于 patch operations）：
  `CREATE_VISUALIZATION`（从已保存 result 显式创建图表，如“画火山图/画富集点图”，不调用 R；内部基线 operation=CREATE）、
  `RESTORE_VERSION`、`LIST_VERSIONS`、`EXPORT`。

#### 5.2.2 VisualizationSpec：Reference Lines vs Display Filters（Required Revision 3，强制）

`VisualizationSpec` 中明确区分（WP2-B 扩展 models/validators，保持 v1 schema 兼容扩展字段）：

A. **Display filters（仅隐藏/过滤当前可视化中的数据点，不改源数据/科学结果）**
- `filters.display_only.max_padj`（number ∈ [0,1]）
- `filters.display_only.min_abs_logfc`（number ≥ 0）
- 语义：满足过滤条件的点被排除在当前图表显示之外（仅在内存/缓存视图过滤；源 CSV/JSON、AnalysisResult、scientific summary 不变）。
  渲染 metadata 记录 `n_total` / `n_visible` / `n_filtered_out` 等。

B. **Reference lines / visual guides（只改变视觉阈值线与视觉分类，不隐藏点）**
- `annotations.reference_lines.padj_threshold`（number ∈ [0,1]）
- `annotations.reference_lines.logfc_threshold`（number ≥ 0）
- 语义：移动图表中的阈值参考线（如 volcano 的 padj / |logFC| 虚线）以及基于这些视觉阈值的 Up/Down/NS
  颜色分类、图例计数/标签（用于 volcano；不隐藏任何点）。参考线默认值可来自 AnalysisResult 的科学 cutoffs（只读展示）；
  用户显式设置时只改变 VisualizationSpec/视觉呈现，不改 AnalysisResult summary/parameters。
- **两者同时存在时互相独立：** `filters.display_only` 决定哪些点渲染；`annotations.reference_lines` 决定阈值线与视觉分类；
  若仅设置 display filter 而没有 reference_lines，参考线保持默认（不由 display filter 隐式移动）；反之亦然。
- 科学重算（改变显著性判定用于科学结论/更新 AnalysisResult）不属于 A/B，必须走新分析提案。

#### 5.2.3 Patch Allowlist（按 chart type，路径白名单 + 值校验）
- `style.<field>`：仅 `StyleSpec` 已有字段（`theme`, `palette`, `font_family`, `font_size`, `figure_width`,
  `figure_height`, `dpi`, `background`, `show_grid`, `label_size`, `label_rotation`, `label_size_pt`,
  `up_color`, `down_color`, `neutral_color`, `title`；`highlight_genes` 规范字段为 `annotations.highlight_genes`，
  legacy `StyleSpec.highlight_genes` 仅兼容映射）。
- `filters.display_only.*`（初始图表）：
  - volcano: `min_abs_logfc` (number ≥ 0), `max_padj` (number ∈ [0,1]) —— 仅隐藏点
  - pca（C2 启用）: 如 `groups`（字符串列表，需已确认 group provenance，见 §5.3）
  - enrichment_dotplot（C3）: `max_padj` [0,1], `min_gene_count` (int ≥ 0), `top_n` (int ≥ 1)
- `annotations.*`：
  - volcano: `highlight_genes` (list[str] 去重/非空校验), `top_n_up` (int ≥ 0), `top_n_down` (int ≥ 0),
    `reference_lines.padj_threshold` [0,1], `reference_lines.logfc_threshold` ≥0
  - pca / enrichment 的允许键在 C2/C3 实现对应 adapter 时扩充到同一 schema，不得放宽为任意 key。
- `transforms`：仅显式登记的 display-safe transform（初始 volcano 为空；禁止科学计算/任意代码）。
- `encoding.*`：仅 chart 声明允许字段名。
- 明确禁止路径：`analysis_result_id`, `data_ref`, `chart_type`（跨图表只能新建 visualization）、
  任意 `parameters`/科学参数、未知路径、任意代码/表达式。值错误/未知路径抛 `VisualizationPatchError`，不创建版本。
- `apply_patch(spec, patch)` 深拷贝+校验返回新 spec，旧 spec 不变；`annotations.reference_lines` 作为结构化嵌套模型/校验。

#### 5.2.4 Intent schema 与阈值语义解析（Required Revision 3）

- `VisualizationIntent`（`schema_version: bioa.visualization_intent/v1`, `extra="forbid"`）：
  `operation`, `control`（可选控制意图）, `target_visualization_id` (nullable), `patch: dict`,
  `confidence: float | None`, `needs_clarification: bool`, `clarification_question: str | None`,
  `raw_user_request`/`normalized_request` 可选。
- 规则解析器（无 LLM 必需）：
  - 样式：复用 `bioa/presentation/style.py` 词表/StyleSpec（不新增第三套词表）；新增颜色短语解析
    （上调/up/upregulated 红、下调/down 蓝、其他/非显著/NS 灰、颜色名/HEX）→ `style.up_color`/`down_color`/`neutral_color`。
  - **阈值必须区分三类意图：**
    1. **参考线/视觉阈值：** 明确含“阈值线/参考线/虚线/reference line/threshold line/标出线/线移到”等
       → `ANNOTATION_UPDATE` patch `annotations.reference_lines.padj_threshold`（或 `logfc_threshold`），不隐藏点。
    2. **显示过滤：** 明确含“只显示/只看/隐藏/过滤掉/筛选掉/去掉/restrict/show only/filter/hide points”等
       → `DISPLAY_FILTER` patch `filters.display_only.max_padj`（或 `min_abs_logfc`），仅在当前图表隐藏点。
    3. **科学重算：** 含“重新计算/重新分析/重跑/重新做差异分析/用 FDR 0.01 重新选显著基因/重新定义显著/
       recalculate/re-run/redefine significance”等 → `ANALYSIS_UPDATE` 或 `NEW_ANALYSIS`，不生成 spec patch，
       交由既有分析提案/确认流程（可能运行 R）。
    4. **歧义（如裸句“把显著性阈值改为 0.01”无“线/只显示/过滤/重新计算”等限定）：**
       **不得静默映射为 display filter 或参考线或重算**；`needs_clarification=True`，只问一个澄清问题，
       例如：“这是调整图表阈值参考线、过滤当前显示的点，还是重新计算差异分析？（前两者仅更新图表，不改分析结果）”。
       收到回答后再生成对应操作；绝不调用 R 除非明确选择科学重算。
  - 标注：“只标记/标注 TP53、EGFR 和 MYC”→ `ANNOTATION_UPDATE` `annotations.highlight_genes`（保留“只”语义，
    清除其它高亮）；“取消标注/清除高亮”→ 空列表；“标注 top 10 上调/下调”→ `top_n_up`/`top_n_down`。
  - 历史/恢复/导出/创建图表等为控制意图（WP2-D），不产生 spec patch。
- LLM 可选：仅能产出该 schema，同样经 allowlist 校验；测试不依赖 LLM key。

#### 5.2.5 测试（WP2-B）
- 颜色/参考线/display filter/标注/分析重算分类与 patch；参考线不隐藏点、display filter 不移动参考线（解耦）；
- 裸阈值句必须 needs_clarification 且不生成 patch、不调用 R；明确的“重新计算/换方法/换 contrast”不生成 display patch；
- 未知字段/越界值/危险路径/`chart_type` 路径拒绝；无效 patch 不创建版本（与 A 联动）；
- StyleSpec/主题色板无新增重复词表；`annotations.reference_lines` 结构校验。

---

### 5.3 WP2-C — Visualization Execution（C1 → C2 → C3；含修订 4 与 Clarifications 4–7）

#### 5.3.1 Staged Artifact Publication 与 DB 一致性（Required Revision 4，强制）

- **不声称跨文件系统/SQLite 事务原子性**；明确 staging/final/DB commit 的窗口与恢复。渲染（昂贵操作）在 SQLite 写事务外完成。
- 路径约定（可由服务注入 `output_root`，复用 `resolve_output_root`）：
  - staging：`<output_root>/visualizations/.staging/<candidate_id>/<filename>.svg`（unique `tempfile.mkdtemp`/mkstemp）。
  - final canonical render artifact（版本拥有）：`<output_root>/visualizations/<visualization_id>/v<version_number>/<renderer>.svg`
    （或等价确定性路径，引用保存在 version `output_artifact_refs_json`）。
  - export copies：调用方指定导出目录下的独立副本（见 5.3.6）。
- **写/发布流程：**
  1. 解析/校验 intent/patch → 校验 spec、ownership、artifact hash/data_ref（§5.1.5）；此阶段只读，不持有 DB 写事务。
  2. 读取当前 visualization/版本信息，预先计算候选 `version_id` 与预期 `version_number`（max+1）/`parent_version_id`；
     将 SVG 渲染到唯一 **staging** 路径（metadata 含 visualization_id、candidate version_id、expected version_number、
     spec schema version、analysis_result_id、adapter_version、renderer、analysis_rerun=False）。
  3. 校验渲染输出：文件存在/非空、可解析 SVG/XML、必需 metadata 字段完整、渲染成功；计算 SHA-256；
     构造 `output_artifact_refs`（目标 final 路径 + hash + format/renderer）。
  4. **仅在渲染成功且校验通过后**，进入短 critical section（per-visualization 锁 + `BEGIN IMMEDIATE` 短事务）：
     - 重新校验 visualization/current/parent 与 `version_number` 仍符合预期；若被并发修改 → 抛
       `VisualizationVersionConflictError`，丢弃 staging，不写 DB；
     - 最终文件发布到 final 路径（原子/独占发布：唯一 staging → `os.link`/`os.replace`，final 已存在且不同内容则冲突/不覆盖）；
     - 插入不可变 `visualization_versions` 行（含 spec_json、renderer_metadata、output_artifact_refs）、更新
       `visualizations.current_version_id/number/updated_at`、提交 DB。
     - 若 DB 提交失败：回滚事务，尽力删除本次新发布 final 文件并清理 staging（普通失败无残留版本/无错误 current）；
       若 final 发布失败：不写 DB 版本。
  5. **普通异常清理：** `try/finally` 删除 staging 文件与空临时目录；不触碰已有最终文件/版本行。无效 patch、渲染失败、
     metadata 校验失败、hash 校验失败均**不创建版本**。
- **崩溃与孤儿恢复（不声称事务原子性）：**
  - 窗口 A（final 发布前崩溃）：仅 staging 残留 → 清理任务按 TTL 删除 `.staging/*`。
  - 窗口 B（final 文件已发布、DB 提交前/提交失败崩溃）：final 文件未被任何 committed version 引用 → 成为孤儿文件；
    `reconcile_visualization_artifacts()` 扫描 final 目录，删除/隔离未被任何 version `output_artifact_refs` 引用的文件；
    绝不删除被引用文件。
  - 窗口 C（DB 已提交后）：version 行与其引用文件一致；若运行期发现 file 缺失/hash 不符，见下。
  - 提供显式 reconciliation API（可在服务启动/维护时调用），日志报告清理/缺失项；测试可用临时目录触发各窗口。
- **缺失历史 render artifact 的恢复（不修改不可变版本记录）：**
  - 历史版本 `spec_json` 不可变且足以重建渲染。若版本引用的 canonical 文件缺失/损坏：
    从 `AnalysisResult + version.spec_json` 通过相同 adapter/renderer 重新渲染到派生 cache 路径
    （keyed by `version_id + spec_hash + adapter_version + renderer`），校验重生成 hash 与 version 记录的
    `output_artifact_refs[].sha256` 一致：
    - 一致：可原子恢复 canonical 文件（文件内容相同，**不更新 version 行任何字段**）或直接使用 cache 文件供读取/导出；
    - 不一致/不可确定性重建：抛 `VisualizationArtifactIntegrityError`，不覆盖旧记录，不静默展示错误图。
  - 重建/恢复绝不改写 `visualization_versions`；仅允许文件系统层修复与 cache 写入。
- reconcile / missing regeneration 测试（临时目录）：staging TTL 清理；窗口 B 孤儿 final 删除；被引用文件绝不删；
  删除历史文件后按 spec 重生成且 version 行不变；hash 不一致报错不写库。

#### 5.3.2 数据适配器（`bioa/visualization/data.py`）
- `ChartAdapter`：`chart_type`, `adapter_version`（`bioa.viz_adapter/v1`）, `validate_result(...)`, `load(...)`,
  `apply_display_filters(data, filters.display_only)`（仅内存/缓存视图过滤，不改源）。
- 源校验（§5.1.5）：读取 artifact，验证 ownership/artifact 属于该 AnalysisResult、`data_ref.content_hash`、
  AnalysisResult artifact checksum 与实际文件 SHA-256 一致；缺失/不匹配抛 `VisualizationStaleError`/`DataIntegrityError`。
- 适配器：
  1. **volcano（C1 首先实现）**：`DE_result.csv`；必需列 `gene`, `logFC`, `padj`（另检查 `pvalue` 可用性）、数值有限性。
     - `filters.display_only.max_padj`/`min_abs_logfc` **隐藏满足过滤条件的点**（可见点 = 不满足过滤；metadata
       记录 `n_total`, `n_visible`, `n_filtered_out`）。
     - `annotations.reference_lines.padj_threshold`/`logfc_threshold` 驱动阈值线及基于视觉阈值的 Up/Down/NS
       分类/图例/标签（**不隐藏点**）；未设置时使用结果科学 cutoffs（只读）作为视觉默认。
     - 两者独立；metadata 记录 reference thresholds 与 display filter 值及各自来源；源文件不变。
  2. **pca（C2）**：来源矩阵产物/已保存 result 的矩阵路径（counts/normalized matrix）；扩展现有 `PCARenderer`
     向后兼容参数（group 颜色、样本标签、PC1/PC2 variance 展示）；不修改统计算法/不新建第二 PCA 引擎。
     - **Group provenance + 确认要求：** 分组着色/组子集过滤仅当 group 元数据有已记录 provenance 且状态已确认
       （如 DatasetSpec/context 的 `user_provided`/`user_confirmed`；来自用户提供的 group 表需记录 source path/sha256/column）
       才可启用；`system_inferred`/未确认/有歧义的分组**不得**静默用于着色或过滤——默认不按组着色/保留单色，
       或需要一次用户确认后记录确认状态与 provenance；renderer metadata 记录 group source（path/sha256/column/status）。
       display filter（如 groups 子集）仅在已确认 group 标签上生效，仍只在内存过滤。
  3. **enrichment_dotplot（C3）**：`enrichment_result.csv`；必需列 `pathway`（term）、`n_genes`（gene count）、
     `fold_enrichment`（enrichment score）、`padj`；在现有 `bioa/presentation/renderers/` 新增确定性 SVG
     `enrichment_dotplot` renderer 并注册到 `RendererRegistry`（点大小=gene count、颜色=fold enrichment/显著性、
     排序/top_n/highlight）；display filters（`max_padj`, `min_gene_count`, `top_n`）与 annotations 按 5.2 allowlist；
     metadata 记录 term 数量/可见/过滤数等结构化信息。
- 所有 adapter 只读源产物；测试断言源 CSV/JSON 字节与 sha256 在 display filter/reference line/render 前后完全不变。

#### 5.3.3 渲染流水线与版本创建
- 流程见 §5.3.1；渲染器映射：Volcano=`volcano`（现有）；PCA=`pca`（向后兼容扩展）；Enrichment=`enrichment_dotplot`（新增）。
- 渲染参数：`StyleSpec.resolved()`；`annotations.highlight_genes` 同步给 renderer；reference_lines/display filters 分别传入，
  不混用语义。
- Metadata 必须包含：`visualization_id`, `visualization_version_id`, `visualization_version_number`,
  `spec_schema_version`, `analysis_result_id`, `source_result_id`, `data_ref.artifact_id`, `adapter_version`,
  `renderer`, `analysis_rerun=False`, `reference_thresholds`/`display_filters` 及其来源、可见数/分类计数（按 chart 语义）。
- 版本持久化仅通过 `versioning.create_version`（短事务/锁/冲突异常）；渲染失败/无效 patch 不创建版本；
  current 指针始终指向已成功发布且渲染成功的版本。
- 确定性：同一 AnalysisResult + 同一 spec 重渲染应产生一致的 SVG 内容/hash（或至少结构 metadata 一致；测试避免像素比较）。

#### 5.3.4 Restore 与分支（Clarification 9）
- `restore_version` 只把 `visualizations.current_version_id/number` 指向目标已有版本（短事务），不新建/不改/不删 version 行；
  目标必须属于该 visualization，否则报错；目标版本 canonical 文件若缺失按 §5.3.1 重生成，不更新 version 行。
- 恢复后后续 `create_version` 以恢复后的当前版本为 parent，`version_number=max+1`，形成分支；历史同时保留旧线性版本与分支，
  list_versions 显示 version_number/parent/operation/时间/当前标记/branch 关系。

#### 5.3.5 Render Artifacts vs Export Copies（Clarifications 5, 6）
- **Render artifact：** 由版本创建流水线生成、由 version `output_artifact_refs_json` 引用的 canonical SVG
  （每版本一个/多个 canonical 文件），版本不可变；被 reconcile 保护。
- **Export copy：** `export_current` / `export_version(visualization_id, version_id, out_dir, formats=("svg",), ...)` 在调用方
  指定导出目录写入**独立副本**（默认 SVG；PNG/PDF/TIFF 仅在现有外部转换器可用时按需），SVG/副本 metadata 含
  analysis_result_id、visualization_id、version_id/number、spec schema version、adapter/renderer。
  - export 只读 spec/canonical 文件（缺失时通过 §5.3.1 派生再生）；**绝不修改任何 `VisualizationVersion` 行
    （包括 output_artifact_refs、renderer_metadata）、不修改 canonical render 文件、不创建版本、不切换 current**；
  - export 失败/转换器缺失抛明确错误（已写出的部分导出文件清理或报告），不影响版本；
  - 导出可记录普通 DB Artifact 行/返回路径，但不得回写 version（测试比较导出前后 version 行字节/字段不变）。

#### 5.3.6 分阶段实施 C1 / C2 / C3（Clarification 10）
- **C1 — Volcano MVP：** adapter（volcano，display filters vs reference lines）、staged publication 协调器、
  reconcile/缺失重生成、Volcano 渲染 metadata/参考线/过滤语义、exporter、版本/恢复/分支相关服务测试；
  全部 Volcano 端到端验收（见 §5.3.7）先完成。
- **C2 — PCA：** 矩阵数据 adapter、group provenance/确认要求、现有 `PCARenderer` 向后兼容扩展、PCA 过滤/标注/
  metadata/render/export 测试；不改变 C1 Volcano 行为。
- **C3 — Enrichment Dotplot：** `enrichment_result.csv` adapter、新增 `enrichment_dotplot` renderer 注册、
  过滤/标注/metadata/render/export 测试；不改变 C1/C2 行为。
- 每小步独立 commit/评审（同 WP2 四阶段内），未完成前不启用下一 chart 的 WP2-D 路由。

#### 5.3.7 测试（WP2-C）
- **C1 Volcano：** 从保存 AnalysisResult 建 visualization（lazy baseline v1 + patch v2）→ 改色（上红下蓝其他灰）→
  改参考线（不隐藏点，metadata 线/分类更新，源不变）→ display filter（隐藏点，`n_total/n_visible/n_filtered_out` 更新，
  参考线独立，源不变）→ 高亮 TP53/EGFR/MYC → 每步新版本、R runner spy/monkeypatch 未调用、AnalysisResult/源 CSV hash 不变；
  invalid patch/渲染失败不建版本；saved spec 重渲染确定；源 hash 变化报 stale；历史 artifact 缺失重生成不改 version；
  export metadata 含 IDs、export 不改 version；reconcile 清理孤儿不删引用文件。
- **C2 PCA：** adapter 数据/列校验、group provenance 未确认时不着色/需确认、确认后着色与 groups 过滤不改源、
  renderer metadata/variance/group 记录、导出/缺图重生成；不像素比较。
- **C3 Enrichment：** adapter 列校验、dotplot 注册与 metadata（term/点/可见计数）、top_n/max_padj/min_gene_count 过滤
  仅内存、highlight 标注、导出 metadata、源 hash 不变。

---

### 5.4 WP2-D — Agent Integration

- **路由（保持 `handle_project_chat()` 兼容）：** 在现有分析流程前识别可视化/控制请求：
  - 目标存在已保存 result/visualization 且无新输入/无待确认分析参数时，先走确定性 `visualization.intent` 解析；
  - `STYLE_UPDATE` / `DISPLAY_FILTER` / `ANNOTATION_UPDATE` / `PLOT_TRANSFORM` / 按 §5.1.6 处理 `CHART_TYPE_CHANGE`
    → `VisualizationService`；**不调用 `SkillExecutor`/R runner**；
  - `ANALYSIS_UPDATE` / `NEW_ANALYSIS`（“重新计算”“换方法”“换 contrast”“用 FDR 0.01 重新计算显著基因”等）→ 原有分析提案/确认流程；
  - 歧义阈值句 → **一个问题澄清**（§5.2.4），不静默选择；确定性规则优先，可选 LLM 结构化 intent 仍经 allowlist 校验。
- **WP2-D 路由范围（按 chart type）：**
  - 仅 chart type 有 adapter/renderer 时走新服务：`volcano`、`pca`、`enrichment_dotplot`；
  - 混合技能（`explore_data` pca+boxplot，`enrichment_analysis` 旧 `enrichment_plot` 条形图）的未迁移图表继续 legacy
    `apply_presentation_update`；明确指定图表/已有对应当前 visualization 时走新服务，绝不同时静默执行新旧两条路径；
    generic 请求在多候选图表时按目标解析规则或澄清；
  - `enrichment_dotplot` 从 `enrichment_result.csv` 新建；既有 R 的 `enrichment.png`/`enrichment_plot` 不改写；
  - 控制意图：`CREATE_VISUALIZATION`（“画火山图/画富集点图”，从已保存 result 创建，不调用 R）、`RESTORE_VERSION`、
    `LIST_VERSIONS`、`EXPORT`；跨图表请求新建 visualization（§5.1.6）。
- **当前 visualization 解析规则：**
  1. 显式 `visualization_id` 或 chart type（火山图/PCA/富集点图）；
  2. 当前对话绑定的 result/skill（`last_result_id`/`last_skill`/当前 `last_contrast_result_ids`）对应的最新/最近激活可视化；
  3. 项目记忆 `latest_visualization`（创建/更新/恢复/导出时更新）；
  4. 仍多个同等候选 → `needs_clarification=True` 只问一个问题；不默认“最新结果一定是目标”。
- **初始 v1：** 按 §5.1.7 懒创建基线 v1（成功渲染后持久化）→ 首个 patch 生成 v2；控制/导出仅产生 v1。
- **阈值语义清理（修订 3）：**
  - 从 `SKILL_PRESENTATION_PARAMS` 移除 `differential_expression` 的 `padj_cutoff`/`lfc_cutoff` 展示语义；
    `rerender._refresh_summary_from_table` 不得再因展示参数重算/改写科学 summary；
  - DE 阈值请求按 §5.2.4 分三类（参考线 / display filter / 分析重算；歧义问一个澄清问题）；
    前两者仅更新 VisualizationSpec 版本，不改 AnalysisResult/科学 summary；只有明确科学重算才走分析提案；
  - `visualize_de`（deg_bar，尚无 WP2 adapter）保留 legacy 展示行为作为明确过渡例外（仍不调用 R），待未来 adapter 迁移；
  - 其他未迁移技能 legacy 路径保留现状直至有 adapter（不破坏既有测试）。
- **恢复/历史/导出/导出元数据：**
  - “恢复到上一版/撤销/undo” → `restore_version` 指向前一版本（按当前版本的上一版本/父版本；不删除历史，恢复后产生分支语义）；
    TUI 提示恢复到的版本与“未重新运行分析”；无上一版时明确提示；
  - “查看/列出图表历史” → `list_versions` 返回版本号/parent/operation/时间/摘要/当前标记/分支；
  - “导出当前图表” → 按 §5.3.5 导出副本，TUI 返回导出路径与 `AnalysisResult: ... / Visualization: viz-... vN`；
    导出不改 version；
  - 可选最小斜杠命令（如 `/viz history|restore|export`）与自然语言并存，不改变既有命令语义。
- **TUI/响应兼容与 legacy 双写：**
  - 明确显示 `AnalysisResult: res-...`、`Visualization: viz-... vN`；措辞“已将图表更新为 v2。未重新运行差异分析。”等；
    `analysis_rerun=False`、同 `result_id`/`run_id`；
  - `visualizations/visualization_versions` 是权威；WP2-D 兼容适配层双写既有展示契约以保持回归/批测
    （`tests/run_batch_tests.py`、metadata 断言）：
    - 重写 `metadata.json`/`metadata_<skill>.json`（来自当前版本 spec 的 style/highlight/figures 与 reference lines 摘要，
      属于可视化元数据，不是科学源产物；`DE_result.csv`/`de_summary.json` 等源文件绝不改写）；
    - 写 DB `Artifact` 行（保留既有 `rerender_version`/lineage 字段并追加 visualization/version IDs）与
      `presentation_update` ProvenanceRecord（保留既有字段，追加 `visualization_id`/`version_id`/`version_number`）；
    - 更新项目记忆展示键（`latest_presentation:*`、`latest_artifact:*`、`params:*`、`latest_visualization`、
      style/highlight 摘要等）；**display filter/参考线不得重算或改写科学 summary 计数**；`summary:<skill>`
      仅允许展示样式/高亮字段更新；
    - 新服务核心不依赖 agent/项目记忆；双写位于 WP2-D 适配层，便于后续退役。
- **测试（WP2-D）：**
  - 多轮 Volcano 流程（改色、改参考线、display filter、高亮、“把显著性阈值改为0.01”先澄清再按回答执行、恢复、导出）：
    全部仅 VizSpec/版本（明确科学重算除外），spy/monkeypatch 证明 R runner 未调用，AnalysisResult/源 CSV 字节不变，
    版本号递增/分支/历史/导出 metadata IDs 正确，导出不改 version；
  - 分析变更/重算请求进入分析提案，不被当作 viz patch；歧义问题只问一条；
  - chart identity：火山图→PCA 创建新 visualization，旧图不变；DB chart_type == spec chart_type；
  - 目标解析多候选/多 contrast 测试；混合技能未迁移图表仍 legacy 且不双跑；
  - 既有 `test_visualization_style.py`、`test_presentation_phase5.py`、`test_phase5_step3_execution.py`、
    `test_bioa_ux_upgrades.py`、`test_tui*` 等回归通过；仅更新确实断言旧阈值语义的测试并说明原因。

---

## 6. 测试与验证策略

- 每阶段/子阶段 TDD：先写失败测试再实现；聚焦测试覆盖新增模块与受影响既有测试。
- 全量回归按既有两组并发策略运行（本地环境隔离 `env -i`、`WSLENV`、Windows R wrapper；9 个 GEO/TCGA 下载测试为
  已知未解决 Windows R/UNC 环境限制，不记为通过；若云端 Linux+R 可用则另行复跑并记录）。
- 不修改真实 `data/bioa.db` / 历史结果；所有 DB/文件测试用临时 SQLite/临时目录。
- 迁移测试强制覆盖：versioned snapshots（v1/v2/缺 snapshot 报错/未来 ORM 不影响校验）、fresh v1 baseline + 顺序迁移、
  v1/legacy v0 升级 v2 数据保留、DDL/snapshot/ORM 一致性；并发 create_version 线程/多进程/冲突/parent/分支；
  ownership/artifact hash/data_ref integrity；staged publication 各崩溃窗口/孤儿清理/缺失重生成不改 version；
  chart identity/chart_type mismatch；reference lines vs display filters vs analysis 语义；导出不改 version。
- 禁止像素级比较；对渲染器断言结构化 metadata、源文件 hash 不变、DB 版本行不可变与文件系统状态。

---

## 7. 分阶段交付清单

### WP2-A（先做）
- `bioa/db/models.py`（`visualizations`/`visualization_versions` ORM）
- `bioa/db/migrations.py`（`SCHEMA_SNAPSHOTS` v1/v2 冻结快照、`CURRENT_SCHEMA_VERSION=2`、migration v2 DDL、
  按 snapshot 校验、fresh v1→v2 顺序迁移、移除历史校验对 latest ORM 的依赖）
- `bioa/visualization/versioning.py`（insert-only repository、并发锁/`BEGIN IMMEDIATE`/唯一约束/`VisualizationVersionConflictError`、
  restore 只切指针、parent 归属/分支、chart_type 一致性）
- `bioa/visualization/service.py`（WP2-A 最小校验/持久化接口：ownership、artifact/data_ref hash 校验、创建/查询/恢复）
- `bioa/visualization/models.py`（`new_version_id`、异常/必要模型；`VisualizationSpec` 兼容）
- 测试：`tests/test_wp2_persistence.py`、更新 `tests/test_db_migrations.py`（snapshot 测试、版本号断言、v2 升级/fresh/未来 ORM 隔离）
  及 `tests/test_wp2_concurrency.py`（或并入 persistence；线程/多进程/冲突/分支/restore）

### WP2-B
- `bioa/visualization/operations.py`（Operation taxonomy、`COMPATIBLE_CHART_CONVERSIONS={}`、Patch Allowlist、
  display filters vs `annotations.reference_lines` 分离、apply_patch）
- `bioa/visualization/intent.py`（Intent schema + 确定性解析：颜色/参考线/过滤/标注/科学重算/歧义澄清/控制意图）
- 相关 `models.py`/`validators.py` 扩展（`annotations.reference_lines` 结构校验）与 `tests/test_wp2_operations.py`

### WP2-C — 分三小步
- **C1 Volcano MVP**
  - `bioa/visualization/data.py`（volcano adapter；源数据 ownership/hash 校验；display filter vs reference lines）
  - `bioa/visualization/service.py`（staged render/publish/commit 协调、reconcile_visualization_artifacts、
    缺失历史 artifact 重生成、版本创建/恢复渲染/导出入口）
  - `bioa/visualization/exporters.py`（export copies；只读 version；metadata IDs）
  - `bioa/visualization/registry.py`（chart_type→adapter/renderer 映射）
  - `bioa/presentation/renderers/volcano.py` 必要向后兼容扩展（reference lines / display filter 参数与 metadata）
  - `tests/test_wp2_volcano_mvp.py`、`tests/test_wp2_render_persistence.py`（staged/reconcile/缺失重生成/export 不改 version）
- **C2 PCA**
  - PCA adapter（矩阵来源、group provenance/确认）、`pca.py` 向后兼容扩展、测试 `tests/test_wp2_pca.py`
- **C3 Enrichment Dotplot**
  - enrichment adapter、新 `bioa/presentation/renderers/enrichment_dotplot.py` + registry 注册、测试 `tests/test_wp2_enrichment.py`

### WP2-D
- `bioa/agent/project_chat.py` 最小可视化/控制请求路由接线（不重写模块）
- `bioa/presentation/rerender.py`（DE 阈值语义清理、兼容双写适配/委托）
- `bioa/ui/tui.py`（最小提示/版本信息/可选 `/viz`）
- `tests/test_wp2_agent_flow.py`、`tests/test_wp2_tui.py`；既有回归测试更新说明

---

## 8. 已定决策、阈值/渲染选择与遗留事项

### 已定（owner review 修订 + 既有方向）
- 四阶段 WP2-A → B → C1 → C2 → C3 → D；方案 A；Python SVG + StyleSpec 复用；无 Plotly/第二引擎/第二样式词表。
- **版本化冻结 schema snapshots** 替代 latest ORM 校验；fresh v1 baseline + 顺序迁移。
- **并发 create_version 控制**：per-viz 锁 + SQLite `BEGIN IMMEDIATE`（不假设 SELECT FOR UPDATE）+ 唯一约束 +
  `VisualizationVersionConflictError` + parent 校验 + 单调版本号 + restore 后分支。
- **Reference lines vs display filters vs scientific recalculation 三者分离**（§5.2.2–5.2.4）；
  裸阈值歧义必须澄清一个 question，不静默映射。此前 review 中“display filter 移动参考线并重分类且不隐藏点”的单一映射
  已废弃；现在 `annotations.reference_lines.*` 管阈值线/视觉分类（不隐藏点），`filters.display_only.*` 管隐藏/过滤点，
  科学重算走分析提案。
- **Staged artifact publication**：渲染到唯一 staging → 校验/hash → 成功后才持久化版本 → 短临界区发布 final 文件 +
  DB commit；普通异常清理；崩溃/孤儿由 reconcile 恢复；缺失历史 artifact 由不可变 spec 重生成且不改 version 行；
  不声称跨文件/SQLite 原子性。
- **Chart identity：** 一个 visualization_id 一种 chart_type；跨图表新建 visualization；MVP `COMPATIBLE_CHART_CONVERSIONS` 为空。
- **Initial v1：** 懒创建基线 v1（成功渲染后持久化，吸收 legacy 样式快照）；首个 patch → v2；历史/导出/恢复只创建 v1。
- **Ownership/Integrity：** project/result/artifact 归属与 SHA-256/data_ref 校验强制；缺失/不匹配报 stale/integrity error。
- **Restore/Branch：** restore 只切 current 指针；后续版本 parent=当前恢复版本，version=max+1，保留分支与全部历史。
- **Render artifact vs export copy：** export 是独立副本；不修改 version/canonical artifact；export 元数据含 IDs。
- **Router：** 按 chart type 路由；混合技能未迁移图表 legacy；`visualize_de` legacy 过渡例外；DE 阈值改为
  reference_lines/display_filter/analysis 分流；目标解析确定性优先级。
- **兼容双写：** 权威状态在版本表；WP2-D 双写 legacy metadata/provenance/Artifact/project memory 展示键；
  不改科学源产物、不重算科学 summary 计数。
- **C1/C2/C3 分步交付**，每步独立测试/commit/评审。

### 未解决的架构级决策（Unresolved architectural decisions）
- **无阻塞性未决架构决策。** 所有 owner review 要求（版本快照、并发控制、参考线/过滤分离、staged publication、
  chart identity、ownership/integrity、export 语义、restore/分支、C1/C2/C3 分步）均已在本设计定案。
- 明确推迟（非本 WP 决策）：
  1. 任何 `CHART_TYPE_CHANGE` 就地兼容转换（MVP 注册表为空；未来如启用需另行设计评审，且不得违反 chart identity）。
  2. eager 分析完成时自动创建 visualization（当前定为懒创建；如未来需要可单独加钩子，不影响版本语义）。
  3. Plotly/交互式图表、MVP-2 图表（heatmap/MA/GSEA）、更多导出格式。

### 留给实现者的细节（不改约束）
- 表列具体 SQL 类型/索引命名/DDL 文本、锁文件具体位置（项目工作区/注入 root）；但必须满足 snapshot 列清单、
  唯一约束、并发/冲突/恢复语义。
- `VisualizationAnnotations`/`reference_lines` Pydantic 结构的内部组织与校验实现细节；保持 v1 兼容字段。
- 颜色名/HEX 解析映射、clarification 文本措辞、版本/构建 metadata 字段命名具体细节（需包含必需 ID）。
- PCA group 来源在具体项目上下文中的解析实现（必须记录 provenance 并按确认状态门控）。
- export 文件名/可选格式转换器调用细节；失败时明确报错并清理部分导出文件。

---

## 9. 验收标准（各阶段 DoD）

- **WP2-A：** 冻结 `SCHEMA_SNAPSHOTS`（v1/v2；缺失版本报错；未来 ORM 模型不影响 v1/v2 校验）；fresh v1 baseline +
  顺序迁移；v1/legacy→v2 数据保留；并发 create_version（线程/多进程）无重复版本号/冲突异常明确/current 一致/
  parent 归属校验/restore 分支；版本行不可变；ownership/artifact hash/data_ref 校验；chart identity/chart_type 不一致拒绝；
  初始 v1 仅成功渲染后持久化；既有 WP0/WP1 迁移/兼容测试（适应新版本号）通过。
- **WP2-B：** operation/allowlist/reference_lines vs display_filters vs scientific recalculation/歧义澄清测试通过；
  `annotations.reference_lines` 与 `filters.display_only` 独立；无新增样式词表；无效/危险路径不落库。
- **WP2-C1：** Volcano 完整流程（lazy v1 + 改色/参考线/display filter/高亮/重渲染/导出/stale/缺失重生成/reconcile/export 不改 version）
  通过；R 未被调用；源产物/AnalysisResult 不变；staged publication 失败/孤儿/缺失行为符合 §5.3.1；不像素比较。
- **WP2-C2：** PCA adapter/renderer 扩展/group provenance 确认门控/过滤不改源/metadata/render/export 通过。
- **WP2-C3：** enrichment_dotplot adapter/新 renderer 注册/过滤与标注/metadata/export 通过；不影响 C1/C2。
- **WP2-D：** 多轮对话全部版本化、控制意图（创建/恢复/历史/导出）、目标解析、歧义澄清、分析变更分流、chart identity、
  TUI no-rerun/版本消息、兼容双写回归通过；既有测试除已知 9 个环境限制外全通过；`--audit-skills`、benchmark、
  WP1 CI hash audit 保持通过。

---

## 10. 反目标检查清单（实现/评审逐项确认）

- [ ] 可视化请求绝不调用 `SkillExecutor`/R runner（除明确科学重算走分析提案并有测试）。
- [ ] 不改写 `AnalysisResult`、不重算/改写科学 summary、不改写源 CSV/JSON（hash/bytes 测试）。
- [ ] display filter 隐藏点但不动参考线/源数据；reference_lines 移线/视觉分类但不隐藏点；二者不混淆；歧义先澄清。
- [ ] 阈值“重新计算/科学重算”走分析提案，绝不静默当 display filter/参考线。
- [ ] 版本行不可变（无 update/delete）；restore 只切 current；后续创建形成分支；无效 patch/渲染失败不落库。
- [ ] 历史 schema 校验仅用冻结 snapshot，绝不读取未来 ORM metadata；fresh 创建 v1 baseline 后顺序迁移。
- [ ] create_version 并发受锁 + SQLite BEGIN IMMEDIATE + 唯一约束保护；冲突抛 VisualizationVersionConflictError；
      parent 属于同 visualization；版本号单调递增；current 一致。
- [ ] 渲染到唯一 staging→校验/hash→成功后短事务发布/持久化；普通异常清理 staging；崩溃/孤儿 reconcile 不删引用文件；
      缺失历史 artifact 由 spec 重生成而不修改 version 行；不声称跨文件/DB 原子性。
- [ ] chart_type 不可变且 DB 与每个 version spec 一致；跨图表创建新 visualization；MVP 不原地转换。
- [ ] ownership/artifact hash/data_ref 校验覆盖创建/版本/重渲染/再生成；不静默修复源数据。
- [ ] export 仅写副本/不改 any VisualizationVersion/canonical artifact；metadata 含 AnalysisResult ID + version ID/number + spec schema。
- [ ] PCA group provenance/确认门控；未确认不静默着色/过滤。
- [ ] 不使用 Plotly/第二套样式系统/第二套渲染引擎；不导入 `bioa.ui` 到领域层；不重写 project_chat。
- [ ] 不破坏 27 Skills、现有 TUI/CLI 与 WP0/WP1 测试（已知 9 个本地环境限制除外）。
