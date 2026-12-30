# WP2-A Visualization Persistence Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 WP2-A：版本化冻结 schema 快照与 migration v2（`visualizations` / `visualization_versions`）、不可变版本 repository、并发 `create_version()` 控制、ownership/artifact-hash 校验、chart type identity、以及懒创建基线 v1 的持久化/渲染发布接口。

**Architecture:** 按已批准设计（方案 A）在 `bioa/visualization/` 新增 `errors.py`、`versioning.py`、`service.py`，在 `bioa/db/` 增加两张 ORM 表并把迁移校验改为显式 `SCHEMA_SNAPSHOTS`（v1 冻结 17 表；v2 = v1 + 2 新表）。versions 只插入不可变；同一 visualization 写入用 per-visualization 锁 + SQLite `BEGIN IMMEDIATE` 短事务 + 唯一约束串行化；渲染/文件发布不在本阶段实现，WP2-A 通过可注入 `publisher` 回调保证“初始 v1 发布成功后才写库”，WP2-C1 接入真实 staged publication。

**Tech Stack:** Python 3.13 (`.venv/bin/python`), SQLAlchemy 2.x, SQLite, Pydantic 2.x, pytest。

**Spec:** `docs/superpowers/specs/2026-12-30-wp2-visualization-intelligence-design.md`

**Scope:** 本计划只覆盖 WP2-A。WP2-B / WP2-C1/C2/C3 / WP2-D 将在各自通过评审后单独写计划；不得在本计划中实现 operation/intent/renderer/agent 接线。

## Global Constraints

- 只使用 `.venv/bin/python`；不得读取/修改真实 `data/bioa.db`、历史结果或真实用户 workspace；所有测试使用 `tmp_path` 临时 SQLite/目录。
- 固定 schema 版本值：`BASELINE_SCHEMA_VERSION = 1`，`CURRENT_SCHEMA_VERSION = 2`；v1 baseline 为原 17 表；v2 = v1 + `visualizations` + `visualization_versions`。
- 历史数据库校验只能使用显式冻结的 `SCHEMA_SNAPSHOTS[version]`；不得用 `Base.metadata` / 最新 ORM 模型做校验；缺失 snapshot 抛 `SchemaMigrationError`。
- Fresh DB 必须先用冻结 v1 `BASELINE_DDL` 建 baseline 并设 `user_version=1`，再顺序执行 `MIGRATIONS` 到 v2；每步迁移同事务更新 `user_version`。
- ID 格式：visualization `viz-<12 hex>`；version `vviz-<12 hex>`；唯一约束名 `uq_viz_version_number`，列 `(visualization_id, version_number)`。
- `visualization_versions` 只插入不可变；repository 不提供任何 update/delete version 的 API；仅 `visualizations.current_version_id/current_version_number/updated_at` 可变。
- 一个 `visualization_id` 对应一种 `chart_type`；`visualizations.chart_type` 与每个 version `spec_json.chart_type` 必须一致；跨图表创建新 visualization（本阶段只校验，不实现转换）。
- `create_version()` 必须串行化同 visualization 写入：per-visualization 线程锁 + 跨进程 `fcntl.flock`（`lock_root` 下锁文件；无 `fcntl` 仅线程锁并记录不保证跨进程）+ SQLite 短写事务 `BEGIN IMMEDIATE` + 唯一约束；冲突抛 `VisualizationVersionConflictError`；不依赖 `SELECT ... FOR UPDATE`。
- 不引入 Plotly、第二渲染引擎或第二样式词表；不修改科学算法、`AnalysisResult` schema、`project_chat.py`；`bioa/visualization` 不得导入 `bioa.ui`。
- 本阶段不改变现有 `presentation/rerender.py` 行为。
- 每个任务按 TDD：先写失败测试 → 运行确认失败 → 最小实现 → 运行通过 → 只提交本任务文件。

## Review Focus

1. **旧库/未来 ORM 兼容：** 有未来 ORM 表/列出现在 `Base.metadata` 时，v1/v2 旧库校验与升级仍必须成功且不丢行；不得因最新 ORM 校验失败。
2. **并发版本创建：** 多线程/多进程并发 `create_version` 产生 stale `expected_version_number` / 并发 parent 时，只能一个成功或明确抛 `VisualizationVersionConflictError`，不得丢更新/重复版本号/current 指针不一致；restore 后新版本形成分支且旧版本不变。
3. **错误来源/篡改：** 跨项目、错误 project 的 `AnalysisResult`、不属于该 result 的 artifact、缺失文件、被篡改 hash 或错误 `data_ref.content_hash` 必须在校验阶段拒绝，且不写任何 visualization/version 行。
4. **初始 v1 发布失败：** `publisher` 抛错（或返回无效结果）时不得留下 visualization/version 行；修复后重试可成功创建 v1 且 current 指针正确。
5. **chart identity 与恢复边界：** chart_type 不一致的 spec、parent 属于另一个 visualization、恢复不存在/跨 visualization 的版本都必须拒绝；恢复旧版后新建版本的 parent/version_number 正确。

---

### Task 1: Versioned Schema Snapshots + Visualization Tables + Migration v2

**Files:**
- Modify: `bioa/db/models.py`（新增 `Visualization`, `VisualizationVersion` ORM）
- Modify: `bioa/db/migrations.py`
- Test: `tests/test_db_migrations.py`

**Interfaces:**
- Consumes: 现有 `Migration`, `SchemaMigrationError`, `get_schema_version`, `validate_schema`, `migrate_database`, `BASELINE_SCHEMA`, `BASELINE_DDL`。
- Produces:
  - ORM: `bioa.db.models.Visualization`, `bioa.db.models.VisualizationVersion`
  - `bioa.db.migrations.SCHEMA_SNAPSHOTS: dict[int, dict[str, tuple[str, ...]]]`
  - `expected_schema_for_version(version: int) -> dict[str, set[str]]`（仅查 snapshot；缺失抛 `SchemaMigrationError`）
  - `CURRENT_SCHEMA_VERSION == 2`，`MIGRATIONS == (Migration(version=2, name="create visualization tables", upgrade=_add_visualization_tables),)`
  - 列契约：
    - `visualizations`: `id, project_id, analysis_result_id, chart_type, current_version_id, current_version_number, created_at, updated_at`
    - `visualization_versions`: `id, visualization_id, version_number, parent_version_id, operation, user_request, spec_json, renderer_metadata_json, output_artifact_refs_json, created_at`
    - `UNIQUE(visualization_id, version_number)` 名称 `uq_viz_version_number`

- [ ] **Step 1: 写失败测试（追加/更新 `tests/test_db_migrations.py`）**

测试辅助：新增 `_build_v1_database(path)`，用 `migrations_mod.BASELINE_DDL` 逐条执行并 `PRAGMA user_version = 1`（不调用 `Base.metadata.create_all`），返回 engine；另可插入一行 `Project` 验证数据保留。

必须包含的测试（先失败）：

```python
def test_schema_snapshots_exist_for_supported_versions():
    assert set(migrations_mod.SCHEMA_SNAPSHOTS) >= {1, 2}
    assert migrations_mod.SCHEMA_SNAPSHOTS[1] == migrations_mod.BASELINE_SCHEMA
    assert {"visualizations", "visualization_versions"} <= set(migrations_mod.SCHEMA_SNAPSHOTS[2])

def test_expected_schema_for_missing_version_raises():
    with pytest.raises(SchemaMigrationError, match="snapshot"):
        migrations_mod.expected_schema_for_version(999)

def test_future_orm_table_does_not_affect_v1_or_v2_validation(tmp_path):
    # add future Table to Base.metadata, then:
    # fresh migrate_database(engine) == 2; future table NOT in DB;
    # validate_schema(engine, version=1) and version=2 pass; cleanup metadata table.

def test_fresh_v2_database_has_visualization_tables_and_rows(tmp_path):
    # migrate_database(engine) == 2; get_schema_version == 2;
    # inspect columns for visualizations/visualization_versions exactly match snapshot[2];
    # ORM metadata columns for those two tables also equal snapshot[2].

def test_v1_database_upgrades_to_v2_with_rows_preserved(tmp_path):
    # create v1 DB with _build_v1_database, insert a Project row,
    # migrate_database == 2; Project row preserved; visualizations tables exist.

def test_missing_snapshot_for_current_version_raises(tmp_path, monkeypatch):
    # monkeypatch SCHEMA_SNAPSHOTS to {1: BASELINE_SCHEMA}; fresh migrate raises SchemaMigrationError match "snapshot"
```

同时更新已有测试中硬编码的旧假设：`migrate_database` 现在返回 2；fresh/升级后表集合 = `BASELINE_TABLES + {"visualizations","visualization_versions"}`；把 C2 的 future-v2 测试改为“future ORM 表不阻塞 v1→v2 升级”，并把 monkeypatch 多迁移测试的 `SCHEMA_SNAPSHOTS` 配齐到测试版本（不要在测试 runtime 依赖 ORM 校验）。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_db_migrations.py`
Expected: FAIL（`SCHEMA_SNAPSHOTS` 不存在 / v2 表缺失 / version 断言失败）

- [ ] **Step 3: 实现**

- `bioa/db/models.py` 新增：
  ```python
  class Visualization(Base):
      __tablename__ = "visualizations"
      id: Mapped[str] = mapped_column(String, primary_key=True, default=_viz_id)
      project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), nullable=False)
      analysis_result_id: Mapped[str] = mapped_column(String, nullable=False)
      chart_type: Mapped[str] = mapped_column(String, nullable=False)
      current_version_id: Mapped[str | None] = mapped_column(String)
      current_version_number: Mapped[int | None] = mapped_column(Integer)
      created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
      updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)

  class VisualizationVersion(Base):
      __tablename__ = "visualization_versions"
      id: Mapped[str] = mapped_column(String, primary_key=True, default=_viz_version_id)
      visualization_id: Mapped[str] = mapped_column(ForeignKey("visualizations.id"), nullable=False)
      version_number: Mapped[int] = mapped_column(Integer, nullable=False)
      parent_version_id: Mapped[str | None] = mapped_column(String)
      operation: Mapped[str] = mapped_column(String, nullable=False)
      user_request: Mapped[str | None] = mapped_column(Text)
      spec_json: Mapped[dict] = mapped_column(JSON, nullable=False)
      renderer_metadata_json: Mapped[dict | None] = mapped_column(JSON)
      output_artifact_refs_json: Mapped[list | None] = mapped_column(JSON)
      created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
      __table_args__ = (UniqueConstraint("visualization_id", "version_number", name="uq_viz_version_number"),)
  ```
  `_viz_id() -> "viz-"+uuid4().hex[:12]`，`_viz_version_id() -> "vviz-"+uuid4().hex[:12]`。
- `bioa/db/migrations.py`：
  - `CURRENT_SCHEMA_VERSION = 2`；保留 `BASELINE_SCHEMA_VERSION=1` 与 `BASELINE_SCHEMA`/`BASELINE_DDL` 不变。
  - 定义 `V2_SCHEMA` / `SCHEMA_SNAPSHOTS = {1: BASELINE_SCHEMA, 2: {**BASELINE_SCHEMA, "visualizations": (...), "visualization_versions": (...)}}`（列名按上面契约；v2 用独立拷贝，不可变常量）。
  - `expected_schema_for_version(version)` 仅查 `SCHEMA_SNAPSHOTS`，缺失抛 `SchemaMigrationError(f"no frozen schema snapshot for schema version {version}")`；删除 `_latest_orm_schema()` 及所有运行时 `Base.metadata` 引用。
  - 新增 `_validate_snapshot_coverage()`：`1..CURRENT_SCHEMA_VERSION` 都必须有 snapshot；`2..CURRENT_SCHEMA_VERSION` 必须有且仅有一个 migration 覆盖；缺失抛 `SchemaMigrationError`；在 `migrate_database()` 开头调用。
  - 新增 `_add_visualization_tables(conn)`：执行带 `CREATE TABLE IF NOT EXISTS` 的 DDL（列与 `SCHEMA_SNAPSHOTS[2]` 一致、外键与唯一约束同上）；`MIGRATIONS = (Migration(2, "create visualization tables", _add_visualization_tables),)`。
  - `migrate_database()`：legacy v0 先按 `version=1` snapshot 校验→标记 1；vN 按 snapshot N 校验；fresh 用 v1 `BASELINE_DDL` 建 baseline→设 1→按序应用迁移到 v2；每个迁移更新 user_version；末尾按目标 snapshot 校验。`validate_schema` 错误文案改为 `schema snapshot (version {version})`，保留 `missing tables`/`missing columns` 子串。
- 同步更新 `tests/test_db_migrations.py` 里的旧测试断言/ monkeypatch setup。

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_db_migrations.py`
Expected: PASS（所有迁移测试通过）

- [ ] **Step 5: Commit**

```bash
git add bioa/db/models.py bioa/db/migrations.py tests/test_db_migrations.py
git commit -m "feat(bioa-2.0): add versioned schema snapshots and visualization tables"
```

---

### Task 2: Immutable Visualization Version Repository

**Files:**
- Create: `bioa/visualization/errors.py`
- Create: `bioa/visualization/versioning.py`
- Modify: `bioa/visualization/models.py`（加 `new_version_id()`）
- Modify: `bioa/visualization/__init__.py`（导出 `new_version_id` 与 errors 中异常）
- Test: `tests/test_wp2_persistence.py`

**Interfaces:**
- Consumes: Task 1 ORM 类；`VisualizationSpec`, `validate_visualization_spec`, `new_visualization_id`, `StyleSpec`。
- Produces:
  - `bioa/visualization/errors.py`:
    ```python
    class VisualizationError(RuntimeError): ...
    class VisualizationNotFoundError(VisualizationError): ...
    class VisualizationValidationError(VisualizationError): ...
    class VisualizationOwnershipError(VisualizationValidationError): ...
    class VisualizationDataIntegrityError(VisualizationValidationError): ...
    class VisualizationStaleError(VisualizationDataIntegrityError): ...
    class VisualizationChartTypeMismatchError(VisualizationValidationError): ...
    class VisualizationVersionConflictError(VisualizationError):
        def __init__(self, visualization_id: str, message: str, *,
                     expected_version_number: int | None = None,
                     actual_version_number: int | None = None,
                     expected_parent_version_id: str | None = None,
                     actual_parent_version_id: str | None = None) -> None: ...
        # 保存共同同名属性；str(exc) 含 message 与 visualization_id
    ```
  - `bioa/visualization/models.py`: `new_version_id() -> str` 返回 `f"vviz-{uuid.uuid4().hex[:12]}"`。
  - `bioa/visualization/versioning.py`:
    ```python
    def create_visualization(db: Session, *, project_id: str,
        spec: VisualizationSpec | dict[str, Any], operation: str = "CREATE",
        user_request: str | None = None,
        renderer_metadata: dict[str, Any] | None = None,
        output_artifact_refs: list[dict[str, Any]] | None = None,
        version_id: str | None = None,
        lock_root: str | Path | None = None,
    ) -> tuple[Visualization, VisualizationVersion]: ...
    def create_version(db: Session, *, visualization_id: str,
        spec: VisualizationSpec | dict[str, Any], operation: str,
        user_request: str | None = None,
        parent_version_id: str | None = None,
        expected_parent_version_id: str | None = None,
        expected_version_number: int | None = None,
        renderer_metadata: dict[str, Any] | None = None,
        output_artifact_refs: list[dict[str, Any]] | None = None,
        lock_root: str | Path | None = None,
    ) -> VisualizationVersion: ...
    def get_visualization(db: Session, visualization_id: str) -> Visualization: ...
    def get_version(db: Session, version_id: str) -> VisualizationVersion: ...
    def get_current_version(db: Session, visualization_id: str) -> VisualizationVersion: ...
    def list_versions(db: Session, visualization_id: str) -> list[VisualizationVersion]: ...
    def list_visualizations(db: Session, *, project_id: str | None = None,
        analysis_result_id: str | None = None,
        chart_type: str | None = None) -> list[Visualization]: ...
    def restore_version(db: Session, *, visualization_id: str,
        version_id_or_number: str | int,
        lock_root: str | Path | None = None) -> VisualizationVersion: ...
    def version_spec(version: VisualizationVersion) -> VisualizationSpec: ...
    ```
    行为规则：
    - `create_visualization`：`validate_visualization_spec(spec)`；`spec.visualization_id` 作为 `visualizations.id`；检查 project 存在（否则 `VisualizationOwnershipError`）；写 visualization（current=v1，number=1）与不可变 version 1（`parent_version_id=None`，`spec_json=spec.model_dump(mode="json")`，`id = version_id or new_version_id()`）；重复 id 抛 `VisualizationValidationError`；事务失败回滚。
    - `create_version`：验证 spec；查 visualization（不存在 `VisualizationNotFoundError`）；校验 `spec.chart_type == visualization.chart_type`（否则 `VisualizationChartTypeMismatchError`）、`spec.visualization_id == visualization.id` 与 `spec.analysis_result_id == visualization.analysis_result_id`（否则 `VisualizationValidationError`）；`operation` 非空。
      - `resolved_parent = parent_version_id or visualization.current_version_id`；若给出 parent，必须存在且 `parent.visualization_id == visualization_id`（否则 `VisualizationValidationError`）。
      - `expected_parent_version_id` 与当前 `visualization.current_version_id` 不一致 → `VisualizationVersionConflictError`。
      - `next_version = (max(version_number) or 0) + 1`；若 `expected_version_number` 给出且 != next → `VisualizationVersionConflictError`。
      - 在同一短事务中插入 version（id 用 `new_version_id()`）、更新 `current_version_id/current_version_number/updated_at`、提交；任何失败 rollback；不修改旧 version 行。
    - `restore_version`：目标可传 version id 或 version number；必须属于该 visualization（否则 `VisualizationValidationError`）；只更新 current 指针/`updated_at` 并提交，返回目标 version；版本行不变。
    - `list_versions` 按 version_number 升序；`list_visualizations` 支持过滤（无过滤时返回全部）。
    - `version_spec` 用 `validate_visualization_spec(version.spec_json)` 还原模型。
    - 不导出任何 `update_version`/`delete_version` API。

- [ ] **Step 1: 写失败测试 `tests/test_wp2_persistence.py`**

以临时文件 SQLite 建库：`engine = create_engine(f"sqlite:///{tmp_path/'viz.db'}")`，`migrate_database(engine)`，`Session = sessionmaker(bind=engine, expire_on_commit=False)`，`db.add(Project(id="p1", name="P1")); db.commit()`。测试辅助 `_spec(viz_id=None, chart_type="volcano", result_id="res-1", artifact_id="art-1")` 构造合法 `VisualizationSpec`（`data_ref.content_hash="sha256:"+"a"*64`）。必须覆盖：

```python
def test_create_visualization_writes_v1_and_current_pointer(...)
def test_create_version_increments_and_preserves_previous_version_row(...)
    # snapshot v1 row fields before; create v2; assert v1 dict entirely unchanged; v2 parent==v1.id, number==2; current v2
def test_create_version_rejects_chart_type_mismatch_without_writing(...)
def test_create_version_rejects_visualization_or_result_identity_mismatch(...)
def test_create_version_rejects_parent_from_other_visualization(...)
def test_restore_version_switches_current_pointer_without_changing_history(...)
def test_restore_version_rejects_version_from_other_visualization_and_missing(...)
def test_list_versions_ascending_and_list_visualizations_filters(...)
def test_version_spec_roundtrips_and_repository_has_no_version_mutation_api(...)
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_persistence.py`
Expected: FAIL / ImportError（模块与函数尚不存在）

- [ ] **Step 3: 实现**（按上方接口与行为规则创建 `errors.py`、`versioning.py`，补 `new_version_id` 与导出）

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_persistence.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/errors.py bioa/visualization/versioning.py bioa/visualization/models.py bioa/visualization/__init__.py tests/test_wp2_persistence.py
git commit -m "feat(bioa-2.0): add immutable visualization version repository"
```

---

### Task 3: Concurrent Version Creation Control + Branching

**Files:**
- Modify: `bioa/visualization/versioning.py`
- Test: `tests/test_wp2_concurrency.py`

**Interfaces:**
- Consumes: Task 2 repository API（保留签名不变；`lock_root` 参数开始生效）。
- Produces:
  - `visualization_write_lock(visualization_id: str, lock_root: str | Path | None = None)` context manager（线程锁 + `lock_root` 下 `fcntl.flock`；无 `fcntl` 时仅线程锁）
  - `create_version` 与 `restore_version`/`create_visualization` 写入均在短事务内以 `BEGIN IMMEDIATE` 获取 SQLite 写锁；捕获唯一约束/预期冲突 → `VisualizationVersionConflictError`；成功后提交。
  - `VisualizationVersionConflictError` 在 expected 不匹配或唯一约束冲突时抛出，带 attributes。

- [ ] **Step 1: 写失败测试 `tests/test_wp2_concurrency.py`**

线程测试用同一临时 SQLite 文件、独立 Session/engine 连接、`lock_root=tmp_path`；多进程测试用 `subprocess` 启动 `.venv/bin/python -c <script>`（参考 `tests/test_wp0_compatibility.py` 的 `_MP_SAVE_SCRIPT` 模式，脚本调用 `bioa.visualization.versioning.create_version`）。必须覆盖：

```python
def test_concurrent_create_version_threads_unique_monotonic_and_current(...):
    # 8 threads barrier, each own Session, create_version(same viz, lock_root=tmp_path)
    # all succeed; version numbers {2..9}; current_version_number == 9;
    # get_current_version == version 9; all parents belong to same viz; rows 9
def test_concurrent_expected_version_only_one_wins(...):
    # two threads create_version(... expected_version_number=2)
    # exactly one success; other raises VisualizationVersionConflictError;
    # versions == [1,2]; current == 2
def test_concurrent_expected_parent_conflict(...):
    # wrong expected_parent_version_id -> VisualizationVersionConflictError
def test_create_version_rejects_parent_from_other_visualization(...)
def test_restore_then_create_version_creates_branch(...):
    # v1,v2,v3; restore v1; create v4 -> parent v1, number 4;
    # restore v2; create v5 -> parent v2, number 5; all 5 rows unchanged except current
def test_multiprocess_concurrent_create_version_uses_cross_process_lock(...):
    # parent creates viz v1; spawn 4 subprocesses with barrier flag file;
    # each create_version same viz lock_root=tmp_path; all ok with unique numbers;
    # DB current_version_number == max; version count == 5
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_concurrency.py`
Expected: FAIL（并发时重复版本号/冲突/current 不一致或锁参数未生效）

- [ ] **Step 3: 实现并发控制**

- 在 `versioning.py` 加模块级 `_ROOT_LOCKS_GUARD`、`_THREAD_LOCKS`、`visualization_write_lock()`：
  - `lock_root is not None`：`mkdir(parents=True, exist_ok=True)`，锁文件 `Path(lock_root) / f".viz_{visualization_id}.lock"`；在线程锁内 `open(..., "a+b")` + `fcntl.flock(LOCK_EX)`（`try/import fcntl`；无则只线程锁）。
  - `lock_root is None`：只按 visualization_id 使用进程内线程锁；文档注明无跨进程保证。
- 写操作流程：进入 lock 上下文 → 使用 SQLAlchemy `db.execute(text("BEGIN IMMEDIATE"))` 开启短写事务（若 session 已有未提交事务则先处理/回滚并文档注明 repository 写函数拥有短事务）→ 读取/校验 visualization & parent & max(version_number) → 检查 expected 参数 → 插入/更新/提交；异常时 rollback 并清理 session 状态；捕获唯一约束冲突转为 `VisualizationVersionConflictError`。渲染不在本函数内。
- 确保 restore/create_version 在锁内重新读取当前指针（避免陈旧对象）；返回 ORM 对象前 `db.refresh(...)` 或 `expire_all` 读取最新值。

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_concurrency.py tests/test_wp2_persistence.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/versioning.py tests/test_wp2_concurrency.py
git commit -m "feat(bioa-2.0): serialize concurrent visualization version creation"
```

---

### Task 4: Ownership/Integrity Validation + Initial v1 Publication Gate

**Files:**
- Create: `bioa/visualization/service.py`
- Test: `tests/test_wp2_service.py`

**Interfaces:**
- Consumes: `ArtifactStore`, `AnalysisResult`, `ArtifactRecord`, `VisualizationSpec`, `VisualizationDataRef`, `new_visualization_id`, `new_version_id`, `versioning.create_visualization`, Task 1 ORM/tables.
- Produces:
  ```python
  def normalize_sha256(value: str | None) -> str | None:
      # None/"" -> None; accepts bare 64-hex or "sha256:<64-hex>"; returns lowercase "sha256:<hex>";
      # malformed nonempty -> VisualizationDataIntegrityError
  @dataclass(frozen=True)
  class ValidatedResultArtifact:
      result: AnalysisResult
      artifact: ArtifactRecord
      artifact_path: Path
      sha256: str
  def load_and_validate_result_artifact(db: Session, *, project_id: str,
      analysis_result_id: str, data_ref: VisualizationDataRef | dict[str, Any],
      store_root: str | Path) -> ValidatedResultArtifact: ...
  @dataclass(frozen=True)
  class PublicationRequest:
      visualization_id: str
      version_id: str
      version_number: int
      parent_version_id: str | None
      spec: VisualizationSpec
      operation: str
      user_request: str | None
  @dataclass(frozen=True)
  class PublishedArtifacts:
      renderer_metadata: dict[str, Any] = field(default_factory=dict)
      output_artifact_refs: list[dict[str, Any]] = field(default_factory=list)
  Publisher = Callable[[PublicationRequest], PublishedArtifacts]
  def create_initial_visualization(db: Session, *, project_id: str,
      store_root: str | Path,
      chart_type: str,
      data_ref: VisualizationDataRef | dict[str, Any],
      publisher: Publisher,
      spec: VisualizationSpec | dict[str, Any] | None = None,
      user_request: str | None = None,
      lock_root: str | Path | None = None,
  ) -> tuple[Visualization, VisualizationVersion]: ...
  ```
- 行为：
  - `load_and_validate_result_artifact`：
    - DB 中 `Project` 不存在、`ArtifactStore(store_root)` 找不到 result、result.project_id 非空且 != project_id、artifact_id 不在 result.artifacts → `VisualizationOwnershipError`；
    - artifact 文件不存在/非普通文件 → `VisualizationDataIntegrityError`；
    - 计算实际 `sha256:<hex>`；artifact.checksum 与 data_ref.content_hash 用 `normalize_sha256`：
      - 两者都缺失 → `VisualizationDataIntegrityError`；
      - artifact.checksum 记录值存在且 != 实际 → `VisualizationDataIntegrityError`；
      - data_ref.content_hash 记录值存在且 != 实际 → `VisualizationStaleError`。
  - `create_initial_visualization`：
    - 先调用 `load_and_validate_result_artifact` 得到 `ValidatedResultArtifact`；
    - 若 `spec is None`：构造 `VisualizationSpec(visualization_id=new_visualization_id(), analysis_result_id=analysis_result_id, chart_type=chart_type, data_ref=VisualizationDataRef(artifact_id=artifact.artifact_id, content_hash=validated.sha256, name=artifact.name))`；
    - 若传入 spec：`validate_visualization_spec`；要求 `spec.chart_type == chart_type`（否则 `VisualizationChartTypeMismatchError`）、`spec.analysis_result_id == analysis_result_id` 与 `spec.data_ref.artifact_id == artifact.artifact_id`（否则 `VisualizationValidationError`）；若 `spec.data_ref.content_hash` 为空则 copy 填入 validated.sha256；若提供的 hash != validated.sha256 → `VisualizationStaleError`；
    - 预生成 `version_id = new_version_id()`；构造 `PublicationRequest(..., version_number=1, parent_version_id=None, operation="CREATE")`，调用 `publisher(request)`；
      - publisher 抛异常 → 原样传播，不创建任何 DB 行；
      - publisher 返回非 `PublishedArtifacts` 或字段类型不对 → `VisualizationValidationError`，不创建 DB 行；
    - 仅在 publisher 成功后调用 `versioning.create_visualization(... renderer_metadata=result.renderer_metadata, output_artifact_refs=result.output_artifact_refs, lock_root=lock_root)`；返回 `(visualization, version)`。注意：`create_visualization` 生成 version id 与 `PublicationRequest.version_id` 必须一致 → `versioning.create_initial_visualization` 需支持传入 `version_id` 或 service 先构造 spec 并使用 repository 传入 `version_id`（在 Task 2 `create_visualization` 增加 `version_id: str | None = None` 可选参数；本任务允许小改该签名并同步 Task 2 测试，默认 None = 自动生成）。

- [ ] **Step 1: 写失败测试 `tests/test_wp2_service.py`**

使用 `tmp_path` 搭真实 `ArtifactStore`：创建 csv 文件、`AnalysisResult`（`project_id="p1"`, skill_name="demo", artifact `ArtifactRecord.from_file("de_result", csv)`）并通过 `store.save_result` 保存；创建 DB（`migrate_database`）并插入 `Project(id="p1")`；`data_ref` 用 artifact.artifact_id 与 `"sha256:"+sha256(bytes)`。必须覆盖：

```python
def test_load_and_validate_result_artifact_success(...)
def test_validation_rejects_missing_project_or_result_or_artifact(...)
    # missing project, missing result_id, artifact_id not in result, result.project_id mismatch
    # -> VisualizationOwnershipError
def test_validation_rejects_missing_artifact_file(...)  # VisualizationDataIntegrityError
def test_validation_rejects_recorded_hash_mismatch_and_missing_hashes(...)
    # artifact.checksum mismatch / both hashes missing -> DataIntegrityError;
    # data_ref.content_hash mismatch -> VisualizationStaleError
def test_normalize_sha256_accepts_bare_and_prefixed_and_rejects_bad(...)
def test_create_initial_visualization_persists_v1_after_publisher_success(...)
    # fake publisher records PublicationRequest and returns PublishedArtifacts(
    #   renderer_metadata={"renderer":"volcano"},
    #   output_artifact_refs=[{"path":"/tmp/x.svg","sha256":"sha256:"+"b"*64,"format":"svg"}])
    # assert v1/version spec stored, current_version_id/number == 1, request.version_number==1,
    # request.operation=="CREATE", request.version_id == version.id
def test_publisher_failure_leaves_no_db_rows_and_retry_succeeds(...)
    # publisher raises RuntimeError -> pytest.raises; count Visualization/VisualizationVersion == 0;
    # retry with working publisher creates v1
def test_invalid_publisher_return_leaves_no_db_rows(...)
def test_create_initial_visualization_validates_spec_identity_and_hash(...)
    # wrong chart_type -> VisualizationChartTypeMismatchError; wrong result/artifact ->
    # VisualizationValidationError; mismatched content_hash -> VisualizationStaleError; all no rows
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_service.py`
Expected: FAIL / ImportError

- [ ] **Step 3: 实现**（创建 `service.py`；调用 `versioning.create_visualization(..., version_id=request.version_id, ...)`（该可选参数已在 Task 2 定义））

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_service.py tests/test_wp2_persistence.py tests/test_wp2_concurrency.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/service.py bioa/visualization/versioning.py tests/test_wp2_service.py tests/test_wp2_persistence.py
git commit -m "feat(bioa-2.0): add visualization ownership, integrity and initial version gate"
```

---

### Task 5: Docs + Focused/Full Verification

**Files:**
- Modify: `docs/engineering/ADR-003-db-migration.md`
- Modify: `docs/engineering/ADR-002-visualization-separation.md`
- Modify: `docs/engineering/BIOA_2_WORK_MEMO.md`

- [ ] **Step 1: 更新文档**

- ADR-003：说明已改为 `SCHEMA_SNAPSHOTS` 冻结版本快照（v1 17 表、v2 + visualizations/visualization_versions）；历史校验不再用最新 ORM；fresh v1 baseline + 顺序迁移；v2 migration。
- ADR-002：记录 WP2-A 表、insert-only 版本、并发控制（per-viz lock + `BEGIN IMMEDIATE` + unique constraint + `VisualizationVersionConflictError`）、chart identity、ownership/artifact hash 校验、初始 v1 publisher gate；说明 staged file publication/renderer 在 WP2-C1。
- `BIOA_2_WORK_MEMO.md`：新增 Session WP2-A 完成记录（文件、测试、决策、限制；注明未开始 WP2-B、真实 DB 未动）。

- [ ] **Step 2: 聚焦测试**

Run:
```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_db_migrations.py tests/test_wp0_compatibility.py \
  tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py
```
Expected: PASS（0 failed）。

- [ ] **Step 3: 回退/相关回归与静态检查**

Run:
```bash
.venv/bin/python -m pytest -q --tb=short tests/test_phase5_step3_execution.py
.venv/bin/python -m bioa.cli --audit-skills --json
.venv/bin/python -m bioa.cli --benchmark --json
```
Expected: PASS（audit ok true/27/0/0；benchmark 8/8；不依赖 R 的步骤必须实际通过）。

- [ ] **Step 4: 全量测试（按既有环境约定）**

Run（隔离环境避免旧测试 conda/clipboard 非 hermetic；若存在 `WSLENV` 与 R wrapper 按工作备忘录 §4）:
```bash
.venv/bin/python -m pytest -q --tb=short $(cat /tmp/review_groupA.txt)
.venv/bin/python -m pytest -q --tb=short $(cat /tmp/review_groupB.txt)
```
Expected: 所有非已知环境测试通过；本地 9 个 GEO/TCGA Windows R/UNC 测试仍可能失败——必须如实记录，不能记为通过；如原云端 Linux+R 环境可用则在该环境复跑并记录。不得碰真实 `data/bioa.db`。

- [ ] **Step 5: Commit docs**

```bash
git add docs/engineering/ADR-003-db-migration.md docs/engineering/ADR-002-visualization-separation.md docs/engineering/BIOA_2_WORK_MEMO.md
git commit -m "docs(bioa-2.0): record WP2-A persistence and migration snapshots"
```
