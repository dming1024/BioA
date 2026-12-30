# WP2-C1 Volcano MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 WP2-C1（Volcano MVP）：Volcano 数据适配器与注册表、Volcano renderer 的 reference lines/display filter/labels 支持、staged artifact publication（唯一 staging → 校验/hash → 短临界区发布 + version 持久化）、孤儿对账与缺失历史图重生成、以及 export copies；全程不调用 R/SkillExecutor、不改源 CSV/JSON 与 AnalysisResult。

**Architecture:** 在 `bioa/visualization/` 增加 `data.py`（ChartAdapter/VolcanoAdapter）、`registry.py`（chart_type→adapter/renderer 注册表）、`publication.py`（staging/final 发布、reconcile、缺失图重生成）与 `exporters.py`（只读导出副本）；扩展现有 `service.py` 提供 volcano 创建/应用 intent/恢复高层 API；最小扩展 `presentation/renderers/volcano.py`（reference lines、display filter 后的可见表、top-N 标签与 metadata）与 `versioning.py`（可选 `version_id`/`pre_commit` hooks）。复用 `StyleSpec`、`RendererRegistry`、`FigureArtifact`，不新增渲染引擎/样式词表/Plotly。

**Tech Stack:** Python 3.13 (`.venv/bin/python`), Pydantic 2.x, SQLAlchemy 2.x/SQLite, pytest。

**Spec:** `docs/superpowers/specs/2026-12-30-wp2-visualization-intelligence-design.md`（§5.1.4–5.1.7, §5.3.1–5.3.6, §5.3.7, §8–§10；design review revisions 4/5 与 clarifications）

**Scope:** 本计划只覆盖 **WP2-C1 (Volcano MVP)**。不得实现 PCA adapter/renderer 扩展（C2）、enrichment_dotplot（C3）、`project_chat.py`/TUI/legacy rerender 路由/兼容双写（WP2-D）、DB migration/schema 改动（WP2-A 已完成）。不得调用 R/SkillExecutor。

## Global Constraints

- 只使用 `.venv/bin/python`；所有测试用 `tmp_path`/内存；绝不读取/修改真实 `data/bioa.db`、真实 workspace 或历史结果文件。
- 不调用 R / `SkillExecutor` / `bioa.execution.runner`；不修改科学算法、`AnalysisResult` schema、`project_chat.py`、`presentation/rerender.py`；不引入 Plotly/第二渲染引擎/新样式词表；`bioa/visualization` 不 import `bioa.agent`/`bioa.ui`。
- **Staged publication（强制）：**
  - staging：`<output_root>/visualizations/.staging/<unique>/render.svg`（`tempfile.mkdtemp` 唯一目录）；final canonical：`<output_root>/visualizations/<visualization_id>/v<version_number>/<renderer>.svg`。
  - 渲染到 staging → 校验 SVG XML 可解析 + 必需 metadata + 计算 SHA-256 → 仅渲染成功后进入短 critical section（既有 `visualization_write_lock` + SQLite `BEGIN IMMEDIATE`）发布 final + 持久化版本 + 更新 current + commit（通过 versioning `pre_commit` hook 实现）；普通异常/失败清理 staging 与新发布 final，不产生版本。
  - final 文件发布使用独占发布（`os.link` 原子失败 if exists；不支持硬链接的文件系统回退 `O_CREAT|O_EXCL` copy），绝不覆盖已有 final。
  - 不声称跨文件系统/SQLite 事务原子性；崩溃窗口：staging 残留由 TTL 清理；final 已发布但 DB 未提交成为孤儿由 reconcile 清理；绝不删除任何 version 引用文件。
  - 缺失历史 artifact 重生成：从不可变 version `spec_json` + 源 AnalysisResult 确定性重渲染到 staging/cache，校验重生成 SHA-256 与 version `output_artifact_refs` 记录一致后才原子恢复 canonical 文件（文件内容相同，**不更新 version 行任何字段**）；hash 不一致抛 `VisualizationArtifactIntegrityError`，不覆盖。
- **Metadata（canonical SVG 内嵌 `<!-- bioa-metadata: {...} -->`）必需键：**
  `visualization_id`, `visualization_version_id`, `visualization_version_number`, `spec_schema_version`,
  `analysis_result_id`, `source_result_id`（= analysis_result_id）, `data_ref`（`{artifact_id, content_hash}`）,
  `adapter_version`, `renderer`, `analysis_rerun`（False）, `display_filters`（dict）,
  `reference_lines`（`{padj_threshold, logfc_threshold, source: "spec"|"result_default"}`）,
  `n_total`, `n_visible`, `n_filtered_out`, `n_up`, `n_down`, `n_not_significant`,
  `labeled_genes`（list[str]）, `top_n_up`, `top_n_down`。
  Volcano renderer 自身 metadata 仍保留 `renderer`, `n_points`, `n_up`, `n_down`, `n_not_significant`,
  `padj_cutoff`, `lfc_cutoff`, `highlight_genes`, `style`, 以及 source path（由 `load_display_table`/adapter）。
- **Volcano 语义：**
  - 必需列（大小写不敏感别名同现有 renderer）：gene/gene_id/symbol；logfc/log2foldchange/lfc；padj/fdr/qvalue（同时建议检查 pvalue 列存在；缺失 pvalue 可 warning/metadata 而不阻塞，因为 Python renderer 用 padj 纵轴；测试使用标准 `DE_result.csv` 含 gene,logFC,pvalue,padj）。非数值/非有限行跳过并计数 `n_invalid_skipped`；无有效行 -> `VisualizationDataIntegrityError`。
  - `filters.display_only.max_padj`：保留 `padj <= max_padj` 的点；`min_abs_logfc`：保留 `abs(logFC) >= min_abs_logfc` 的点；仅过滤内存视图（可见 rows），源文件绝不改。
  - `annotations.reference_lines.padj_threshold` / `.logfc_threshold`：默认值从 `result.summary` 或 `result.parameters` 的 `padj_cutoff`/`lfc_cutoff` 只读取（缺省 0.05/1.0），标记 `source="result_default"`；spec 显式设置则优先、标记 `source="spec"`；驱动阈值线与 Up/Down/NS 分类/图例计数，**不隐藏点**。
  - Display filter 与 reference lines 相互独立：只有 display filter 改变可见点；只有 reference lines 改变阈值线/分类；两者同时存在时 display filter 先决定可见 rows，renderer 对可见点按 reference lines 分类。
  - Labels：`annotations.highlight_genes`（匹配基因列，null 安全）∪ 按 reference lines 分类为 Up 的 top N（`annotations.top_n_up`）与 Down 的 top N（`annotations.top_n_down`）；排序按 `-log10(max(padj,1e-300))` 降序，同值按 gene 升序；metadata `labeled_genes` 为排序后的唯一 gene 列表。
- **Exceptions（`bioa/visualization/errors.py` 新增，继承现有 hierarchy）：**
  - `VisualizationPublicationError(VisualizationError)`（staging/final 发布失败、路径冲突、并发/既有 final 冲突、staging 内容校验失败等）
  - `VisualizationArtifactIntegrityError(VisualizationDataIntegrityError)`（重生成 hash 与 version 记录不一致）
- **Versioning hooks（backward-compatible扩展）：**
  - `versioning.create_visualization(..., version_id=None, pre_commit=None)` 与 `create_version(..., version_id=None, pre_commit=None)`：
    `pre_commit` 在锁 + `BEGIN IMMEDIATE` 短事务内、version 行 flush + current 指针更新之后、commmit 之前调用；返回 `Callable[[], None] | None` 清理回调；若 pre_commit 抛异常或 commit 异常：rollback，并调用已返回的 cleanup；既有调用（pre_commit=None）行为不变；所有 WP2-A/B 测试保持通过。
- **Adapter/Registry 接口（`data.py`/`registry.py`）：**
  ```python
  @dataclass(frozen=True)
  class VisualizationData:
      chart_type: str
      adapter_version: str
      header: tuple[str, ...]
      rows: tuple[tuple[str, ...], ...]   # visible rows after display filters
      metadata: dict[str, Any]
      def to_table(self) -> tuple[list[str], list[list[str]]]: ...
  class ChartAdapter(ABC):
      chart_type: str
      adapter_version: str
      @abstractmethod def validate(self, source, spec: VisualizationSpec) -> list[str]: ...
      @abstractmethod def load(self, source, spec: VisualizationSpec) -> VisualizationData: ...
  class VolcanoAdapter(ChartAdapter):
      chart_type = "volcano"; adapter_version = "bioa.viz_adapter/v1"
  ```
  `source` protocol/duck type 拥有 `result`, `artifact`, `artifact_path`, `sha256`（匹配现有 service.ValidatedResultArtifact）。
  `registry.py`: `ChartRegistration(chart_type, adapter, renderer_name, adapter_version)`, `register_chart(registration)`, `get_chart_registration(chart_type)`（未知抛 `VisualizationValidationError`）, `supported_volcano_chart_types()` / `supported_visualization_charts() -> tuple[str,...]`；模块 import 时注册 volcano（renderer_name="volcano"）。
- **High-level service APIs（`bioa/visualization/service.py` 扩展）：**
  ```python
  def create_visualization_from_result(db: Session, *, project_id: str, store_root: str | Path,
      output_root: str | Path, chart_type: str, data_ref: VisualizationDataRef | dict[str, Any],
      analysis_result_id: str | None = None, spec: VisualizationSpec | dict[str, Any] | None = None,
      user_request: str | None = None, lock_root: str | Path | None = None,
      allowed_roots: Sequence[str | Path] | None = None,
  ) -> tuple[Visualization, VisualizationVersion]: ...
  def apply_visualization_intent(db: Session, *, project_id: str, visualization_id: str,
      intent: VisualizationIntent, store_root: str | Path, output_root: str | Path,
      user_request: str | None = None, lock_root: str | Path | None = None,
      allowed_roots: Sequence[str | Path] | None = None,
      expected_parent_version_id: str | None = None, expected_version_number: int | None = None,
  ) -> VisualizationVersion: ...
  def restore_visualization_version(db: Session, *, visualization_id: str,
      version_id_or_number: str | int, store_root: str | Path, output_root: str | Path,
      lock_root: str | Path | None = None,
      allowed_roots: Sequence[str | Path] | None = None) -> VisualizationVersion: ...
  ```
- 不修改 WP2-A 的 `create_initial_visualization` 通用 publisher gate 行为（保留既有测试）；C1 新高层函数使用真实 staged publication。
- 每任务 TDD：RED→GREEN evidence；只提交本任务文件；不运行全量/R/conda 测试（controller 在隔离环境执行）。

## Review Focus

1. **Staged 发布失败/崩溃/孤儿：** 渲染失败、无效 SVG/metadata、hash 不匹配、final 已存在、DB 失败/commit 失败均不得留下版本行或未清理 staging/新 final；reconcile 只清 staging 过期与未引用 final，绝不删除 any version 引用文件；缺失历史图重生成不改 version 行。
2. **Display filter 与 reference lines 独立性：** display filter 真正隐藏可见点并更新 `n_total/n_visible/n_filtered_out`；reference lines 只移动线/改分类计数/标签、不改变 `n_points`；两者互不影响且源 CSV hash 不变；默认阈值来自 result summary 只读。
3. **Source ownership/integrity/stale：** 错 project/result/artifact、缺失/篡改源文件、`content_hash` 不匹配在创建/应用 intent/重生成/导出时均拒绝且不新建版本；源文件在创建后改动导致 stale。
4. **版本/恢复/导出不可变：** 每次 apply intent 生成单调递增版本与 parent；旧版本行逐字段不变；restore 只切 current 指针并在缺失文件时重生成；export 仅写独立副本，不修改任何 version/canonical 文件，metadata 含 AnalysisResult ID + visualization/version IDs + spec schema。
5. **Chart identity/renderer 兼容：** 仅 volcano 注册；未知 chart_type 拒绝；跨图表请求不在 C1 执行；旧 `VolcanoRenderer` 调用（`padj_cutoff`/`lfc_cutoff` params、path input）保持行为兼容；无 R 调用；WP2-A/B 测试不回归。

---

### Task 1: Volcano Data Adapter & Chart Registry

**Files:**
- Create: `bioa/visualization/data.py`
- Create: `bioa/visualization/registry.py`
- Modify: `bioa/visualization/__init__.py`（可选导出）
- Test: `tests/test_wp2_volcano_mvp.py`（本任务创建）

**Interfaces:**
- Consumes: `AnalysisResult`, `ArtifactRecord`, `bioa.data.table_io.read_any_table`, `VisualizationSpec`, `SUPPORTED_CHART_TYPES`, `VisualizationDataIntegrityError`, `VisualizationValidationError`.
- Produces: `VisualizationData`, `ChartAdapter`, `VolcanoAdapter`, `ADAPTER_VERSION="bioa.viz_adapter/v1"`, `ChartRegistration`, `register_chart`, `get_chart_registration`, `supported_visualization_charts`.

- [ ] **Step 1: 写失败测试（`tests/test_wp2_volcano_mvp.py` 初始部分）**

测试 helper `_source(tmp_path, rows, header=("gene","logFC","pvalue","padj"))` 创建临时 CSV/ArtifactRecord/AnalysisResult + `SimpleNamespace(result=..., artifact=..., artifact_path=..., sha256=...)`（或直接构造 `service.ValidatedResultArtifact`），以及 `_spec(...)` 构造合法 volcano `VisualizationSpec`（data_ref 匹配）。

```python
def test_volcano_adapter_validates_required_columns_and_numeric_rows(...)
    # valid file -> validate [] ; missing gene/logFC/padj -> issues nonempty
    # no numeric rows -> validate issues / load raises VisualizationDataIntegrityError
def test_volcano_adapter_metadata_reference_lines_default_and_spec_override(...)
    # result summary {"padj_cutoff":0.01,"lfc_cutoff":1.5}, spec no reference_lines
    # -> metadata reference_lines {"padj_threshold":0.01,"logfc_threshold":1.5,"source":"result_default"}
    # spec annotations reference_lines {"padj_threshold":0.001,"logfc_threshold":2.0}
    # -> source "spec", values 0.001/2.0; source dataframe/file untouched
def test_volcano_adapter_display_filters_only_hide_points_in_memory(...)
    # rows: 2 up/down sig, 2 null; display_only max_padj=0.01 hides padj>0.01;
    # min_abs_logfc=1.0 hides |logFC|<1; metadata n_total/n_visible/n_filtered_out
    # header/rows visible only; source file bytes/hash unchanged; reference_lines unchanged
def test_volcano_adapter_handles_invalid_rows_and_source_no_mutation(...)
    # non-numeric/NaN row skipped -> n_invalid_skipped; valid rows still loaded
    # header aliases (gene_id/log2FoldChange/FDR) accepted? (use canonical/aliases as implemented)
    # no pvalue column still loads (warning/metadata) if supported; if not, document required.
def test_chart_registry_registers_volcano_and_rejects_unknown_chart(...)
    # get_chart_registration("volcano").renderer_name == "volcano", adapter_version
    # get_chart_registration("pca") raises VisualizationValidationError
    # supported_visualization_charts() == ("volcano",)
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_volcano_mvp.py`
Expected: FAIL / ImportError（data/registry 不存在）

- [ ] **Step 3: 实现**

- `data.py`：`VisualizationData.to_table()` 返回 `(list(header), [list(r) for r in rows])`；类 `ChartAdapter`/`VolcanoAdapter` 按 Global Constraints 解析 CSV/别名列、finite points、display filters `padj <= max_padj` / `abs(logFC) >= min_abs_logfc`、metadata（`adapter_version`, `n_total`, `n_visible`, `n_filtered_out`, `n_invalid_skipped`, `source_sha256`, `source_path`, `display_filters`, `reference_lines`, `columns`）；`validate` 返回缺失列/无有效行等 blockers；`load` 同样先校验，失败抛 `VisualizationDataIntegrityError`；源文件只读不写。
- `registry.py`：dataclass `ChartRegistration`、`_REGISTRATIONS`、`register_chart`、`get_chart_registration`、`supported_visualization_charts`；import 时注册 `VolcanoAdapter()` renderer_name="volcano"。
- `__init__.py` 仅在必要时导出（避免循环导入；data/registry 不 import agent/ui）。

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_volcano_mvp.py tests/test_wp2_operations.py tests/test_wp2_persistence.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/data.py bioa/visualization/registry.py bioa/visualization/__init__.py tests/test_wp2_volcano_mvp.py
git commit -m "feat(bioa-2.0): add volcano visualization data adapter and registry"
```

---

### Task 2: Volcano Renderer Reference Lines, Classification & Top-N Labels

**Files:**
- Modify: `bioa/presentation/renderers/volcano.py`
- Modify: `bioa/visualization/errors.py`（如需要，加入 publication/artifact errors 在 Task 3；本任务仅 renderer）
- Test: `tests/test_wp2_volcano_mvp.py`

**Interfaces:**
- Consumes: 现有 `VolcanoRenderer.render(result, *, style=None, params=None)`；`load_display_table` 已支持 `(header, rows)` table tuple、path、AnalysisResult/dict；`RendererRegistry.render`；`FigureArtifact`；`StyleSpec`。
- Produces（`VolcanoRenderer` 向后兼容扩展）：
  - 输入 `result` 可为 path / AnalysisResult / dict / `(header, rows)`（Task1 `VisualizationData.to_table()`）。
  - `params` 新增可选键：`reference_lines: {"padj_threshold": float, "logfc_threshold": float, "source": str}`, `top_n_up: int`, `top_n_down: int`, `extra_metadata: dict`（合并进 metadata 与 SVG meta comment）；既有 `padj_cutoff`/`lfc_cutoff`/`highlight_genes` 继续支持（若 `reference_lines` 未提供则用 legacy `padj_cutoff`/`lfc_cutoff` 或 result params 或 defaults 0.05/1.0）。
  - 输出 `FigureArtifact` metadata 保留既有键，并新增：`reference_lines`（含 source；legacy 无 reference_lines 时 source="params"）, `labeled_genes`（排序唯一 list）, `top_n_up`, `top_n_down`；`n_points` 为传入 table 的点数（display-filter 后的可见数）；`n_up/n_down/n_not_significant` 按 reference thresholds 对可见点分类；`extra_metadata` 键合并（不覆盖 renderer 核心键？合并顺序: core then extra? 必需 IDs 不能丢；规定 `metadata = {**core, **extra_metadata}` 但 extra 不得覆盖 renderer/n_points 等？测试仅检查包含；实现: core 后更新 extra 中不存在键，或 extra 最后且不覆盖 `renderer/n_points/n_up...`；plan 规定 extra_metadata 仅补充，若冲突以 core 为准）。
  - 渲染行为：阈值线使用 reference thresholds；分类 `Up/Down/NS` 按 `abs(lfc) >= lfc_threshold and padj <= padj_threshold`（对 y floor 等价；保持现有 `yval >= -log10(padj_cut)` 语义；明确 padj 比较）与 `direction`；高亮/标签 = `highlight_genes` ∪ top N up/down 分类基因；标签绘制、图例计数不变逻辑扩展。
  - 无 `reference_lines`、无 `extra_metadata` 时行为与现有渲染器一致（现有 `tests/test_presentation_phase5.py`/`test_phase5_step3_execution.py` 相关调用不受影响）。

- [ ] **Step 1: 写失败测试（追加 `tests/test_wp2_volcano_mvp.py`）**

```python
def test_volcano_renderer_reference_lines_change_lines_and_classification_without_hiding(...)
    # table rows: up padj 1e-4 logFC 2.5; down padj 1e-4 logFC -2.5; null padj 0.5 logFC 0.1;
    # mid padj 0.02 logFC 2.2
    # render params reference_lines padj 0.05/lfc 1.0 -> n_points=4, n_up=1,n_down=1,n_ns=2
    # render params reference_lines padj 0.01 -> n_points still 4, n_up=0? (padj 1e-4 <=? yes 1e-4<=0.01 so up still; choose mid 0.02 -> NS? Wait padj 1e-4 < 0.01 so up still; make rows where threshold change reclassifies: sig at padj 0.02 lfc2.2 is NS under 0.01, Up under 0.05)
    # verify n_points unchanged, n_up/n_ns change; SVG contains threshold line coords? Avoid pixel; assert metadata reference_lines/source; style colors respected
def test_volcano_renderer_legacy_padj_cutoff_params_still_work(...)
    # render table with params {"padj_cutoff":0.05,"lfc_cutoff":1.0} -> same n_up/down counts; metadata padj_cutoff/lfc_cutoff
def test_volcano_renderer_top_n_labels_and_highlights(...)
    # 3 up genes sorted by y; top_n_up=2 -> labeled_genes top 2 + highlighted union; order/tie deterministic
    # top_n_down=1 + highlight_genes ["TP53"] -> union sorted list; metadata top_n_up/down/labeled_genes
def test_volcano_renderer_extra_metadata_merged_into_svg_and_artifact(...)
    # params extra_metadata {"visualization_id":"viz-1","visualization_version_id":"vviz-1",...}
    # fig.metadata contains keys; fig.svg contains '"visualization_id": "viz-1"' inside bioa-metadata comment
def test_volcano_renderer_empty_table_raises_value_error(...)
```

- [ ] **Step 2:** 运行确认失败（`test_wp2_volcano_mvp.py` 新 renderer 测试失败，例如 reference_lines/top_n/extra_metadata ignored）Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_volcano_mvp.py`

- [ ] **Step 3: 实现**（最小修改 `volcano.py`；不要重写 renderer/新引擎；保持所有现有 metadata 键）

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_volcano_mvp.py tests/test_presentation_phase5.py tests/test_wp2_operations.py`
Expected: PASS（若 presentation_phase5 需要 R/环境则按 controller 隔离环境验证；非 R 用例须通过）

- [ ] **Step 5: Commit**

```bash
git add bioa/presentation/renderers/volcano.py tests/test_wp2_volcano_mvp.py
git commit -m "feat(bioa-2.0): extend volcano renderer for reference lines, filters and labels"
```

---

### Task 3: Staged Publication Pipeline, Reconcile & Missing Artifact Regeneration

**Files:**
- Modify: `bioa/visualization/errors.py`
- Modify: `bioa/visualization/versioning.py`（新增 optional `version_id`/`pre_commit` hooks，保持既有行为）
- Create: `bioa/visualization/publication.py`
- Test: `tests/test_wp2_render_persistence.py`（新测试文件；另在 `tests/test_wp2_persistence.py` 增补 pre_commit/version_id 兼容用例）

**Interfaces:**
- New errors:
  - `VisualizationPublicationError(VisualizationError)`
  - `VisualizationArtifactIntegrityError(VisualizationDataIntegrityError)`
- Versioning hooks:
  - `create_visualization(db, *, ..., version_id: str | None = None, pre_commit: Callable[[Visualization, VisualizationVersion], Callable[[], None] | None] | None = None)`
  - `create_version(db, *, ..., version_id: str | None = None, pre_commit: Callable[[VisualizationVersion], Callable[[], None] | None] | None = None)`
  - hook semantics per Global Constraints (call after flush/current update, before commit; rollback/cleanup on exception/commit failure; old calls unaffected).
- Publication module:
  ```python
  STAGING_DIRNAME = ".staging"
  VISUALIZATIONS_DIRNAME = "visualizations"

  @dataclass(frozen=True)
  class StagedRender:
      visualization_id: str
      version_id: str
      version_number: int
      parent_version_id: str | None
      renderer: str
      staging_dir: Path
      staging_path: Path
      final_path: Path
      svg: str
      metadata: dict[str, Any]
      sha256: str
      def output_ref(self) -> dict[str, Any]: ...
      def cleanup_staging(self) -> None: ...

  @dataclass(frozen=True)
  class ReconcileReport:
      removed_staging_paths: list[str]
      removed_orphan_files: list[str]
      missing_referenced_files: list[dict[str, Any]]

  def canonical_artifact_path(output_root: str | Path, visualization_id: str, version_number: int, renderer: str = "volcano") -> Path: ...
  def render_to_staging(*, output_root, spec: VisualizationSpec, data: VisualizationData,
      registration: ChartRegistration, version_id: str, version_number: int,
      parent_version_id: str | None = None, extra_metadata: dict[str, Any] | None = None) -> StagedRender: ...
  def publish_staged_version(db: Session, *, staged: StagedRender, project_id: str | None,
      operation: str, user_request: str | None = None,
      expected_parent_version_id: str | None = None,
      expected_version_number: int | None = None,
      lock_root: str | Path | None = None) -> tuple[Visualization, VisualizationVersion]: ...
  def reconcile_visualization_artifacts(db: Session, *, output_root: str | Path,
      stale_staging_seconds: float = 3600.0) -> ReconcileReport: ...
  def regenerate_version_artifact(db: Session, *, version_id: str, store_root: str | Path,
      output_root: str | Path, allowed_roots: Sequence[str | Path] | None = None) -> Path: ...
  ```
  - `render_to_staging`: 合并 metadata：adapter `data.metadata`（`adapter_version`, `n_total`, `n_visible`, `n_filtered_out`, `n_invalid_skipped`, `source_sha256`, `reference_lines`, `display_filters`, `columns`）+ renderer `fig.metadata`（`renderer`, `n_points`, `n_up`, `n_down`, `n_not_significant`, `labeled_genes`, `style`, `highlight_genes`, `top_n_up/down`, `reference_lines`）+ required IDs/extra metadata（`visualization_id`, `visualization_version_id`, `visualization_version_number`, `spec_schema_version`, `analysis_result_id`, `source_result_id`, `data_ref: {artifact_id,content_hash}`, `analysis_rerun: False`；extra 与 core 冲突时以 ID/version/analysis_rerun 与 renderer 核心计数为准）；调用 renderer via registry（`registration.renderer_name`, table=`data.to_table()`, style=`spec.style`, params 从 spec filters/reference_lines/annotations highlight/topN + `extra_metadata`）；校验 SVG XML 可解析（`xml.etree.ElementTree.fromstring`）、非空、必需 metadata 键齐全（含预期 version_id/version_number）；检查 final path 不存在（否则 `VisualizationPublicationError`）；写 staging 文件（staging 内唯一临时文件 + 原子 replace）并计算 sha256；异常清理 staging；`StagedRender.cleanup_staging` 递归删除 staging dir。
  - `publish_staged_version`: if `version_number == 1` (initial) require project_id and call `versioning.create_visualization(... version_id=staged.version_id, pre_commit=hook, ...)`; else call `versioning.create_version(... version_id=staged.version_id, parent_version_id=staged.parent_version_id, expected_parent/version args, pre_commit=hook, ...)`. `hook` verifies `version.version_number == staged.version_number`/`version.id == staged.version_id` then publishes staged file to final path exclusively (`os.link`; fallback `O_CREAT|O_EXCL` copy) and returns cleanup that unlinks final; never overwrites existing final; after successful publish function cleans staging dir (finally). Return `(visualization, version)`.
  - `reconcile_visualization_artifacts`: staging dirs older than TTL removed; collect referenced paths from all version rows (`output_artifact_refs_json[].path` resolved); under `<output_root>/visualizations/<viz_id>/...` (excluding `.staging`) remove files not referenced; never delete referenced; collect referenced files that don't exist into `missing_referenced_files` (dict with visualization_id/version_id/path); no version row mutation.
  - `regenerate_version_artifact`: load version+visualization+spec; find recorded canonical SVG ref (`format=="svg"` or `.svg` ref) -> recorded path+sha256; validate source via `service.load_and_validate_result_artifact` (ownership/hash; allowed roots); get registry/adapter; `render_to_staging` with version_id/version_number/parent from version but **do not persist**; require `staged.sha256 == recorded_sha256` else raise `VisualizationArtifactIntegrityError` (no overwrite); if canonical file exists且 actual sha256 == recorded_sha256 return path unchanged; 若缺失或 existing bytes hash != recorded（损坏），在 staging hash 已验证等于 recorded 后原子 replace 恢复 recorded canonical 文件（内容哈希与记录一致）；清理 staging；**不更新 version 行任何字段**；返回 canonical path。

- [ ] **Step 1: 写失败测试 `tests/test_wp2_render_persistence.py`**

Helper `_db(tmp_path)`, `_staged_volcano(...)` create spec/data/source via Task1 helpers and service validation; `_create_initial_via_publication(db, ...)` helper in tests using `render_to_staging` + `publish_staged_version` to set up v1/v2.

Tests:
```python
def test_versioning_pre_commit_hooks_order_rollback_and_cleanup(tmp_path)
    # create_visualization/create_version pre_commit called inside transaction before commit
    # pre_commit raising -> no rows/current unchanged; returned cleanup called on commit failure (monkeypatch db.commit raise)
    # explicit version_id persisted matches
def test_render_to_staging_validates_svg_metadata_and_cleans_on_failure(tmp_path)
    # valid StagedRender fields/metadata/required keys; final_path under output_root/visualizations/.../v1/volcano.svg
    # renderer error/empty/invalid metadata -> VisualizationPublicationError; staging dir removed/no final file
    # final_path exists preexisting -> VisualizationPublicationError, not overwritten
def test_publish_staged_version_initial_and_next_persist_metadata_and_file(tmp_path)
    # staged v1 -> publish(v1) creates viz/version/current, final file exists, sha matches, metadata refs include path/sha/format/renderer
    # staged v2 with parent v1/expected version 2 -> publish creates v2 parent v1 current2; old row unchanged
    # commit failure (monkeypatch) -> no new version, published final removed, staging cleaned
def test_publish_staged_version_conflict_discards_staging_without_orphan(tmp_path)
    # expected_version_number wrong/parent wrong -> VisualizationVersionConflictError; no file/version; staging cleaned if caller finally
def test_reconcile_removes_stale_staging_and_orphan_final_keeps_referenced_and_reports_missing(tmp_path)
    # create version with referenced final; create stale staging dir old mtime; create unreferenced file under visualizations/viz/v9/volcano.svg;
    # reconcile -> removes staging & orphan, keeps referenced, missing_referenced_files lists deleted referenced when simulated; version rows unchanged
def test_regenerate_missing_artifact_restores_bytes_without_mutating_version_row(tmp_path)
    # create version; delete canonical file; snapshot version row dict; regenerate -> file restored exact hash/metadata, version row unchanged
    # corrupt existing canonical file (different bytes) -> regenerate deterministically restores recorded bytes/hash (replace), version row unchanged
    # source changed (remove/modify bytes) -> VisualizationStaleError/DataIntegrityError, no version change
    # mismatch deterministic render vs recorded hash (mutate execution? monkeypatch adapter/renderer output) -> VisualizationArtifactIntegrityError, no overwrite
```

- [ ] **Step 2:** Run `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_render_persistence.py` confirm RED.

- [ ] **Step 3: 实现** errors/versioning hooks/publication.py per interfaces.

- [ ] **Step 4:** Run `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_render_persistence.py tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py tests/test_wp2_volcano_mvp.py` PASS.

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/errors.py bioa/visualization/versioning.py bioa/visualization/publication.py tests/test_wp2_render_persistence.py tests/test_wp2_persistence.py
git commit -m "feat(bioa-2.0): add staged visualization artifact publication and reconciliation"
```

---

### Task 4: Volcano MVP Service Flow (Create / Apply Intent / Restore)

**Files:**
- Modify: `bioa/visualization/service.py`
- Modify: `bioa/visualization/__init__.py`（导出新增高层 API 如合适）
- Test: `tests/test_wp2_volcano_mvp.py`

**Interfaces:**
- Consumes: WP2-A `load_and_validate_result_artifact`, `_prepare_spec`/`_build_default_spec` helpers（internal）、`versioning`（get/list/restore/create with pre_commit/version_id）、WP2-B `validate_intent`/`apply_intent`/`VisualizationIntent`, Task1 registry/VolcanoAdapter, Task3 publication.
- Produces:
  ```python
  def create_visualization_from_result(db: Session, *, project_id: str,
      store_root: str | Path, output_root: str | Path, chart_type: str,
      data_ref: VisualizationDataRef | dict[str, Any],
      analysis_result_id: str | None = None,
      spec: VisualizationSpec | dict[str, Any] | None = None,
      user_request: str | None = None,
      lock_root: str | Path | None = None,
      allowed_roots: Sequence[str | Path] | None = None,
  ) -> tuple[Visualization, VisualizationVersion]: ...
  def apply_visualization_intent(db: Session, *, project_id: str, visualization_id: str,
      intent: VisualizationIntent, store_root: str | Path, output_root: str | Path,
      user_request: str | None = None, lock_root: str | Path | None = None,
      allowed_roots: Sequence[str | Path] | None = None,
      expected_parent_version_id: str | None = None,
      expected_version_number: int | None = None,
  ) -> VisualizationVersion: ...
  def restore_visualization_version(db: Session, *, visualization_id: str,
      version_id_or_number: str | int, store_root: str | Path, output_root: str | Path,
      lock_root: str | Path | None = None,
      allowed_roots: Sequence[str | Path] | None = None,
  ) -> VisualizationVersion: ...
  ```
- Behavior:
  - `create_visualization_from_result`: resolve result id via validation; prepare spec (default if None), require `spec.chart_type` registered in registry (unknown chart -> `VisualizationValidationError`); adapter validate/load; render_to_staging (version_id=new_version_id, version_number=1, parent None, extra metadata IDs); publish_staged_version(project_id=... operation="CREATE" user_request...); cleanup staging in finally; failures before publish leave no rows; DB failure cleans final/staging. Returns `(visualization, version)`.
  - `apply_visualization_intent`: load visualization/current spec; reject non-executable/control/analysis/clarification via `apply_intent` (`VisualizationPatchError`); ensure new spec visualization_id/analysis_result_id/chart_type unchanged; validate source artifact ownership/hash (`load_and_validate_result_artifact` with visualization.analysis_result_id/data_ref/store_root); registration must match chart_type; adapter validate/load; compute `current = get_current_version`, `expected_next = max(v.version_number for v in list_versions)+1`, `parent_version_id = current.id`; render_to_staging(version_number=expected_next, parent_version_id, version_id=new_version_id, extra metadata); publish_staged_version(project_id=None, operation=intent.operation.value, user_request=user_request or intent.raw_user_request, expected_parent_version_id=expected_parent_version_id or current.id? careful optimistic expected args: if caller passed expected_parent/version use them else defaults current.id/expected_next; pass both so concurrency protected), cleanup staging finally; return version; source/AnalysisResult never modified; no R.
  - `restore_visualization_version`: resolve target version belonging viz (`versioning.get_version` or list by number; if version_id_or_number int lookup; if str get and verify visualization_id; else ValidationError); if target's canonical referenced files missing, call `regenerate_version_artifact` before switching pointer; then `versioning.restore_version(..., version_id_or_number=target.id, lock_root=...)`; return restored version; does not create new version/alter history.
  - `apply_visualization_intent` should accept parsed/validated intent; parse itself not done here (WP2-D uses parser). Caller may pass intent with operation enum/control etc.
- [ ] **Step 1: 写失败测试（追加 `tests/test_wp2_volcano_mvp.py`）**

Setup: tmp DB with `migrate_database` + Project; tmp ArtifactStore with AnalysisResult (artifact name `de_result`, CSV rows e.g. GUP1 logFC 2.5 padj 0.001, GUP2 2.2 padj 0.02, GDOWN1 -2.5 0.001, GNUL1 0.1 0.8, TP53 2.8 1e-5, EGFR -2.4 0.001, MYC 2.3 0.0005; pvalue column); output_root tmp.
Tests:
```python
def test_create_visualization_from_result_v1_persists_rendered_artifact_and_metadata(...)
    # returns viz/version; v1 current; final svg exists; sha matches output ref;
    # metadata required keys + reference_lines source result_default from summary or 0.05/1.0;
    # source csv bytes/hash unchanged; AnalysisResult result JSON bytes unchanged; no R runner called (spy/monkeypatch)
def test_apply_intent_creates_sequential_versions_with_reference_lines_and_display_filters_independent(...)
    # apply parse("把上调基因改成红色") -> v2 parent v1 style.up_color #D62728, metadata v2;
    # apply parse("把阈值线改到 0.01") -> v3 reference_lines.padj_threshold 0.01, filters.display_only unchanged,
    #   metadata n_points unchanged (all rows), n_up/down/NS reclassified vs reference_lines source spec
    # apply parse("只显示 padj < 0.01 的点") -> v4 filters.display_only.max_padj 0.01, reference_lines still 0.01,
    #   metadata n_total/n_visible/n_filtered_out correct (e.g. rows padj<=0.01 visible), n_points=visible;
    #   source csv bytes unchanged; previous version rows byte/field unchanged
def test_apply_intent_highlight_and_bare_threshold_clarification_and_analysis_update(...)
    # "只标记 TP53、EGFR 和 MYC" -> v+1 annotations highlight; metadata labeled_genes includes those + topN if any
    # bare "把显著性阈值改为 0.01" parse returns clarification; apply raises VisualizationPatchError; version count unchanged
    # "用 FDR 0.01 重新计算差异分析" -> ANALYSIS_UPDATE intent; apply raises VisualizationPatchError; no version; R not called
def test_apply_intent_rejects_stale_source_and_unknown_chart_without_new_version(...)
    # tamper source CSV bytes after creation -> apply intent raises VisualizationStaleError; no new version/file
    # create_visualization_from_result chart_type="pca" -> VisualizationValidationError (unregistered C1) no rows/files
def test_restore_then_branch_and_missing_artifact_regeneration(...)
    # versions v1..v4; restore v2 pointer; delete v4 canonical file then regenerate -> file restored/hash, v4 row unchanged
    # restore version from another visualization -> VisualizationValidationError
    # next apply intent after restore v2 creates v5 parent v2 version_number max+1 (branch); history all intact
def test_no_r_execution_on_any_visualization_flow(...)
    # monkeypatch bioa.execution.runner.run_skill / subprocess.Popen to raise AssertionError; run create + apply flows -> pass
```
- [ ] **Step 2:** confirm RED.
- [ ] **Step 3:** implement service functions (keep existing WP2-A functions/tests intact).
- [ ] **Step 4:** Run `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_volcano_mvp.py tests/test_wp2_render_persistence.py tests/test_wp2_service.py tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_operations.py` PASS.
- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/service.py bioa/visualization/__init__.py tests/test_wp2_volcano_mvp.py
git commit -m "feat(bioa-2.0): add volcano visualization create, intent apply and restore flow"
```

---

### Task 5: Export Copies, Docs & Verification

**Files:**
- Create: `bioa/visualization/exporters.py`
- Modify: `docs/engineering/ADR-002-visualization-separation.md`
- Modify: `docs/engineering/BIOA_2_WORK_MEMO.md`
- Test: `tests/test_wp2_export.py`

**Interfaces:**
- Consumes: `versioning.get_visualization/get_current_version/get_version/version_spec`, Task3 `regenerate_version_artifact`, `FigureArtifact`（现有 `RendererRegistry` 的 `FigureArtifact.export` 转换器支持 png/pdf/tiff，当转换器可用时）, `VisualizationValidationError`.
- Produces（`exporters.py`）:
  ```python
  EXPORT_FORMATS = ("svg", "png", "pdf", "tiff")

  @dataclass(frozen=True)
  class ExportResult:
      visualization_id: str
      version_id: str
      version_number: int
      analysis_result_id: str
      formats: dict[str, str]  # format -> absolute path
      metadata: dict[str, Any]

  def export_visualization(db: Session, *, visualization_id: str,
      out_dir: str | Path, store_root: str | Path, output_root: str | Path,
      version_id_or_number: str | int | None = None,
      formats: Sequence[str] = ("svg",), allowed_roots: Sequence[str | Path] | None = None,
      lock_root: str | Path | None = None) -> ExportResult: ...
  ```
  - Resolve version: None -> current; int -> version_number within viz; str -> version id belonging viz (else `VisualizationValidationError`); formats normalized lowercase lstrip "."; invalid/empty -> `VisualizationValidationError`; allowed `svg/png/pdf/tiff`.
  - Ensure canonical SVG ref exists & hash matches; if missing/corrupt call `regenerate_version_artifact` (never update version row); read canonical SVG; verify embedded metadata has required IDs (or use recorded metadata); export copies to `out_dir` with stem `f"{visualization_id}_v{version_number}"` using temp file + replace for SVG; non-svg conversions via `FigureArtifact(renderer=..., svg=svg_text).export(out_dir, name=stem, formats=formats)` (or equivalently existing converter); on failure remove newly created partial export files and raise `VisualizationPublicationError` or RuntimeError? Define `VisualizationPublicationError` for export failure/converter missing with clear message; do not touch version/canonical. Return `ExportResult` with `metadata` containing required IDs (`analysis_result_id`, `visualization_id`, `version_id`, `version_number`, `spec_schema_version`, `adapter_version`, `renderer`, `analysis_rerun=False`) and `formats`.
  - Export **never creates/modifies/deletes `VisualizationVersion` or canonical render file**; export copies are independent within `out_dir`.
- Tests (new `tests/test_wp2_export.py`):
```python
def test_export_visualization_writes_independent_svg_copy_with_metadata_ids(...)
    # export current; copied svg exists, bytes == canonical, contains analysis_result_id/visualization_id/version_id/number;
    # result.formats["svg"] path under out_dir; original canonical/version row unchanged; no new version rows
def test_export_selected_version_by_number_and_id_and_invalid_versions(...)
    # export version_number / version_id; invalid/foreign id -> VisualizationValidationError
def test_export_regenerates_missing_canonical_without_mutating_version_row(...)
    # delete canonical; export; canonical restored + copy exists; version row unchanged
def test_export_unsupported_format_or_converter_failure_is_explicit_and_cleans_partial(...)
    # invalid format raises; non-svg with monkeypatched converter unavailable raises VisualizationPublicationError;
    # no partial export files left; version/canonical unchanged
```
- Docs:
  - `ADR-002`: add WP2-C1 section documenting Volcano adapter/registry, renderer semantics (reference lines vs display filters, labels), staged publication/reconcile/regeneration/no cross-fs atomicity claim, export copies vs canonical artifacts, C2/C3/D not started.
  - `BIOA_2_WORK_MEMO.md`: Session WP2-C1 completion record (commits/files/decisions/tests; WP2-C2/C3/D not started; real DB untouched; full suite status from controller actual; known 9 env failures not passed).
- Verification (implementer non-R focused only):
```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_wp2_volcano_mvp.py tests/test_wp2_render_persistence.py tests/test_wp2_export.py \
  tests/test_wp2_operations.py tests/test_wp0_compatibility.py \
  tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py tests/test_db_migrations.py
.venv/bin/python -m bioa.cli --audit-skills --json
.venv/bin/python -m bioa.cli --benchmark --json
```
Controller will run phase5 + full suite in sanitized env afterward.
- [ ] **Step 1:** write failing export tests; confirm RED.
- [ ] **Step 2:** implement exporters; run tests PASS.
- [ ] **Step 3:** update docs; run focused tests/audit/benchmark; clean `benchmarks/reports/` if created; commit only changed files:
```bash
git add bioa/visualization/exporters.py docs/engineering/ADR-002-visualization-separation.md docs/engineering/BIOA_2_WORK_MEMO.md tests/test_wp2_export.py
git commit -m "feat(bioa-2.0): add visualization export copies and WP2-C1 documentation"
```
(or include export tests in `tests/test_wp2_volcano_mvp.py` per actual created file; report exact).
