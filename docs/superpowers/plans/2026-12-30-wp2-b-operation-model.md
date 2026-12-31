# WP2-B Visualization Operation Model Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 WP2-B：VisualizationOperation taxonomy、结构化 VisualizationIntent（`bioa.visualization_intent/v1`）、按 chart type 的 Patch Allowlist / `apply_patch`，以及 **reference lines vs display filters vs scientific recalculation** 的严格语义分界与确定性自然语言解析。

**Architecture:** 在现有 `bioa/visualization/models.py` / `validators.py` / `errors.py` 中扩展 `ReferenceLines` / `VisualizationAnnotations` 校验与 `VisualizationPatchError`；新增 `bioa/visualization/operations.py`（operation enum、allowlist、validate/apply patch、控制操作枚举）与 `bioa/visualization/intent.py`（Intent schema + 无 LLM 必需规则解析 + validate/apply）。样式词表只引用 `bioa/presentation/style.py`（不新增第三套词表）；不实现渲染器/adapter/agent 接线（分别属于 WP2-C / WP2-D）。

**Tech Stack:** Python 3.13 (`.venv/bin/python`), Pydantic 2.x, pytest。

**Spec:** `docs/superpowers/specs/2026-12-30-wp2-visualization-intelligence-design.md`（§5.1.6, §5.2, §8–§10；owner review revision 3）

**Scope:** 本计划只覆盖 WP2-B。不得实现 Volcano/PCA/Enrichment adapter/renderer/文件发布（WP2-C）、`project_chat.py`/TUI/legacy rerender 改动（WP2-D）、migration/DB schema 改动（已完成 WP2-A）。

## Global Constraints

- 只使用 `.venv/bin/python`；不得读取/修改真实 `data/bioa.db`、历史结果或真实用户 workspace；测试只用 temp/内存对象。
- **Reference lines vs display filters vs scientific recalculation 必须严格分离：**
  - `filters.display_only.max_padj` (number ∈ [0,1])、`filters.display_only.min_abs_logfc` (number ≥ 0) = 仅隐藏/过滤当前可视化中的点，不改源数据/summary。
  - `annotations.reference_lines.padj_threshold` (number ∈ [0,1])、`annotations.reference_lines.logfc_threshold` (number ≥ 0) = 仅改变视觉阈值线/视觉分类（不隐藏点），不改源数据/summary。
  - 科学重算（改变统计方法/contrast/用新阈值重新计算显著基因）→ `ANALYSIS_UPDATE` / `NEW_ANALYSIS`，**不生成 spec patch**。
  - 裸句如“把显著性阈值改为 0.01”（无“参考线/只显示/过滤/重新计算”等限定）必须 `needs_clarification=True`，只问一个澄清问题；不得静默映射为 filter 或 reference line 或重算。
- Operation enum 值（精确）：`STYLE_UPDATE`, `DISPLAY_FILTER`, `PLOT_TRANSFORM`, `ANNOTATION_UPDATE`, `CHART_TYPE_CHANGE`, `ANALYSIS_UPDATE`, `NEW_ANALYSIS`。`EXECUTABLE_OPERATIONS = {STYLE_UPDATE, DISPLAY_FILTER, PLOT_TRANSFORM, ANNOTATION_UPDATE}`；`ANALYSIS_UPDATE`/`NEW_ANALYSIS` 永不产生 patch；`CHART_TYPE_CHANGE` 的 `COMPATIBLE_CHART_CONVERSIONS` 在 MVP 为空字典且绝不原地改 `chart_type`。
- 控制意图（不属于 patch operation）：`CREATE_VISUALIZATION`, `RESTORE_VERSION`, `LIST_VERSIONS`, `EXPORT`。
- Intent schema：`bioa.visualization_intent/v1`，`extra="forbid"`；operation 与 control 互斥（clarification-only intent 允许两者皆 None，但 `needs_clarification=True` 且必须有 `clarification_question`；clarification 时 patch 必须为空）。
- 明确禁止的 patch 路径：`analysis_result_id`, `data_ref`, `chart_type`, 任意 `parameters`/科学参数（method/contrast/...）、未知路径、任意代码/表达式。值错误/未知路径/operation 与 path 前缀不匹配抛 `VisualizationPatchError`（继承 `VisualizationValidationError`）。
- 初始允许的 chart-specific 路径（按设计 §5.2.3）：
  - volcano: `filters.display_only.max_padj`, `filters.display_only.min_abs_logfc`;
    `annotations.highlight_genes`, `annotations.top_n_up`, `annotations.top_n_down`,
    `annotations.reference_lines.padj_threshold`, `annotations.reference_lines.logfc_threshold`。
  - 所有 chart type 允许的 `style.*`：`theme`, `palette`, `font_family`, `font_size`, `figure_width`,
    `figure_height`, `dpi`, `background`, `show_grid`, `label_size`, `label_rotation`,
    `label_size_pt`, `up_color`, `down_color`, `neutral_color`, `title`（`style.highlight_genes` 不在 allowlist；
    canonical 为 `annotations.highlight_genes`）。
  - `transforms` 初始为空（PLOT_TRANSFORM 枚举存在但未注册路径 → 请求应被拒绝/不可执行）。
  - pca/enrichment_dotplot 的 chart-specific filter/annotation 路径在 WP2-C2/C3 扩展，本计划仅允许 style（和未来可注册的公共路径）。
- 样式词表：只使用/引用 `bioa.presentation.style` 的 `STYLE_THEMES`、`STYLE_PALETTES` 与 `StyleSpec` 字段；**不新增第三套词表**；`bioa/visualization` 不得导入 `bioa.agent` 或 `bioa.ui`。
- `annotations` 保持 `dict[str, Any]` 字段类型以兼容 WP2-A 测试（`model_copy(update={"annotations": {...}})` 等）；由 `spec_issues()` 通过 `VisualizationAnnotations` 模型校验已知字段（extra forbid）。`ReferenceLines` 为嵌套模型/结构 `{"reference_lines": {"padj_threshold": ..., "logfc_threshold": ...}}`。
- 颜色名映射（解析器输出规范 hex）：`red/红色 -> #D62728`, `blue/蓝色 -> #1F77B4`, `gray/grey/灰色 -> #9E9E9E`, `green/绿色 -> #2CA02C`, `orange/橙色 -> #FF7F0E`, `purple/紫色 -> #9467BD`, `yellow/黄色 -> #BCBD22`, `black/黑色 -> #000000`, `white/白色 -> #FFFFFF`；显式 `#RGB`/`#RRGGBB` 接受并规范化为大写/原样（测试用上述精确值）。
- 不修改科学算法、AnalysisResult schema、`project_chat.py`、`presentation/rerender.py`、migration/DB schema；不引入 Plotly/第二渲染引擎。
- 每任务 TDD：写失败测试 → 确认 RED → 最小实现 → GREEN → 只提交本任务文件。不得修改未跟踪/无关工作区文件（WP2-A 设计/计划 docs 已在分支提交）。

## Review Focus

1. **阈值歧义与三类语义误导：** “把显著性阈值改为 0.01”裸句必须澄清；带“参考线/阈值线”只改 reference_lines；带“只显示/过滤/隐藏”只改 display_only；带“重新计算/重跑/换方法/改 contrast”永不产生 patch。错误静默映射会污染科学/展示边界。
2. **Reference lines 与 display filters 相互独立：** 应用任一 patch 不得修改另一个键；`apply_patch` 返回新 spec 且原 spec 完全不变；两个值范围/类型正确校验（bool 不得当 number；[0,1] / ≥0）。
3. **Patch allowlist 安全与错误：** 禁止路径 (`analysis_result_id`, `data_ref`, `chart_type`, `parameters`, 未知 style/path)、chart 不兼容路径、operation 与路径前缀不匹配、越界值全部抛 `VisualizationPatchError` 且无副作用。
4. **分析/新分析/图表创建边界：** “重新计算/换方法/换 contrast” → `ANALYSIS_UPDATE`（patch 空）；“做富集/PCA 分析” → `NEW_ANALYSIS`；“画火山图/画富集点图” → `CREATE_VISUALIZATION` 控制（不调用 R）；“把火山图改成 PCA” → `CHART_TYPE_CHANGE` 且 MVP 不可执行、不原地改 chart_type。
5. **向后兼容与词表复用：** 现有 WP0/WP2-A specs（annotations 含 `top_n_up/top_n_down/highlight_genes`，filters 含 `min_abs_logfc/max_padj`，`model_copy(update=...)` 路径）继续校验通过；theme/palette 仅来自 `presentation.style`，不出现重复词表。

---

### Task 1: Reference Lines & Annotation Schema Validation

**Files:**
- Modify: `bioa/visualization/models.py`
- Modify: `bioa/visualization/validators.py`
- Modify: `bioa/visualization/errors.py`
- Modify: `bioa/visualization/__init__.py`
- Test: `tests/test_wp2_operations.py`（本任务开始该文件）

**Interfaces:**
- Consumes: WP2-A `VisualizationSpec`, `VisualizationFilters`, `spec_issues`, `validate_visualization_spec`, `VisualizationSpecError`, `VisualizationValidationError`。
- Produces:
  - `bioa.visualization.errors.VisualizationPatchError(VisualizationValidationError)`
  - `bioa.visualization.models.ReferenceLines(BaseModel)`：`extra="forbid"`, `padj_threshold: float | None = None`, `logfc_threshold: float | None = None`；校验 padj ∈ [0,1]、logfc ≥ 0（非 bool/number 类型错误）。
  - `bioa.visualization.models.VisualizationAnnotations(BaseModel)`：`extra="forbid"`, `highlight_genes: list[str] = []`, `top_n_up: int | None = None`, `top_n_down: int | None = None`, `reference_lines: ReferenceLines | None = None`；校验 highlight_genes 非空字符串/去重后顺序保持、top_n_* ∈ int ≥0、拒绝 bool-as-int。
  - `VisualizationSpec.annotations` 保持 `dict[str, Any]` 字段（兼容 WP2-A），但 `spec_issues(spec)` 使用 `VisualizationAnnotations.model_validate(spec.annotations or {})` 校验，并把错误加入 issues；`validate_visualization_spec` 对非法 annotations 抛 `VisualizationSpecError`。
  - `spec_issues` 同时校验 `filters.display_only` 已知键数值约束（保持既有行为），若 `reference_lines` 嵌套结构非法同样报 issues。

- [ ] **Step 1: 写失败测试（追加到 `tests/test_wp2_operations.py`）**

```python
def test_reference_lines_model_validates_ranges_and_types():
    # padj_threshold 0.01, logfc_threshold 1.5 ok; padj 1.5 / -0.1 / "0.1" / True -> ValidationError
    # logfc -1 / True / "1" -> ValidationError
def test_annotations_model_validates_known_fields_and_rejects_unknown():
    # {"highlight_genes": ["TP53","EGFR"], "top_n_up": 10, "top_n_down": 5,
    #  "reference_lines": {"padj_threshold": 0.01, "logfc_threshold": 1.0}} valid
    # unknown key {"nope": 1} -> ValidationError; top_n_up=-1 / True -> ValidationError;
    # highlight_genes with empty/non-str token -> ValidationError
def test_visualization_spec_validates_annotations_via_spec_issues():
    # valid spec with the above annotations passes validate_visualization_spec
    # invalid annotations {"reference_lines": {"padj_threshold": 2.0}} -> VisualizationSpecError
    # invalid filters.display_only.max_padj 2.0/min_abs_logfc -1 still VisualizationSpecError
    # existing spec annotations {"top_n_up":10,"top_n_down":10,"highlight_genes":["TP53"]} still valid
    # VisualizationSpec.model_validate/model_copy(update={"annotations": {...}}) compatibility:
    # model_copy update with {"top_n_up":5} passes spec_issues/validate_visualization_spec
def test_visualization_patch_error_is_validation_error_subclass():
    assert issubclass(VisualizationPatchError, VisualizationValidationError)
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_operations.py`
Expected: FAIL / ImportError（models/errors 尚未扩展）

- [ ] **Step 3: 实现**

- `errors.py` 加 `VisualizationPatchError` 并加入 `__all__`。
- `models.py` 加 `ReferenceLines`、`VisualizationAnnotations`（validators 用 field_validator 处理 bool-as-int、strip、去重）；导出。
- `validators.py` 的 `spec_issues` 校验 annotations dict：
  ```python
  try:
      VisualizationAnnotations.model_validate(spec.annotations or {})
  except ValidationError as exc:
      issues.append(f"invalid annotations: {exc}")
  ```
  保持现有 filters checks 不变（可复用参考线/字段校验错误格式）。
- `__init__.py` 导出新模型与 `VisualizationPatchError`（保留旧导出）。

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_operations.py tests/test_wp0_compatibility.py tests/test_wp2_service.py tests/test_wp2_persistence.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/models.py bioa/visualization/validators.py bioa/visualization/errors.py bioa/visualization/__init__.py tests/test_wp2_operations.py
git commit -m "feat(bioa-2.0): add reference line and annotation schema validation"
```

---

### Task 2: Operation Taxonomy, Patch Allowlist, validate_patch/apply_patch

**Files:**
- Create: `bioa/visualization/operations.py`
- Modify: `bioa/visualization/__init__.py`
- Test: `tests/test_wp2_operations.py`

**Interfaces:**
- Consumes: Task 1 `ReferenceLines`, `VisualizationAnnotations`, `VisualizationPatchError`; `VisualizationSpec`, `validate_visualization_spec`; `bioa.presentation.style.STYLE_THEMES`, `STYLE_PALETTES`, `StyleSpec`。
- Produces（`bioa/visualization/operations.py`）:
  ```python
  class VisualizationOperation(str, Enum):
      STYLE_UPDATE = "STYLE_UPDATE"
      DISPLAY_FILTER = "DISPLAY_FILTER"
      PLOT_TRANSFORM = "PLOT_TRANSFORM"
      ANNOTATION_UPDATE = "ANNOTATION_UPDATE"
      CHART_TYPE_CHANGE = "CHART_TYPE_CHANGE"
      ANALYSIS_UPDATE = "ANALYSIS_UPDATE"
      NEW_ANALYSIS = "NEW_ANALYSIS"

  class VisualizationControl(str, Enum):
      CREATE_VISUALIZATION = "CREATE_VISUALIZATION"
      RESTORE_VERSION = "RESTORE_VERSION"
      LIST_VERSIONS = "LIST_VERSIONS"
      EXPORT = "EXPORT"

  EXECUTABLE_OPERATIONS: frozenset[VisualizationOperation]
  ANALYSIS_OPERATIONS: frozenset[VisualizationOperation]
  COMPATIBLE_CHART_CONVERSIONS: dict[tuple[str, str], tuple[str, ...]] = {}  # MVP empty

  def allowed_patch_paths(chart_type: str) -> set[str]: ...
  def is_executable_operation(operation: VisualizationOperation | str, *, chart_type: str | None = None) -> bool: ...
  def validate_patch(operation: VisualizationOperation | str, *, chart_type: str, patch: Mapping[str, Any]) -> dict[str, Any]: ...
  def apply_patch(spec: VisualizationSpec, patch: Mapping[str, Any], *, operation: VisualizationOperation | str | None = None) -> VisualizationSpec: ...
  ```
- 行为：
  - `STYLE_UPDATE` 路径仅 `style.<allowed>`；`DISPLAY_FILTER` 仅 `filters.display_only.<allowed>`；`ANNOTATION_UPDATE` 仅 `annotations.<allowed>`；`PLOT_TRANSFORM` 仅已注册 transforms（初始无 → `VisualizationPatchError`）。
  - `STYLE_UPDATE` 字段校验：
    - `theme` ∈ `STYLE_THEMES`（import from `bioa.presentation.style`）；`palette` None 或 ∈ `STYLE_PALETTES`；
    - `font_family` ∈ {"sans","serif"}；`background` ∈ {"white","transparent","dark"}；
    - `font_size` int 6..200；`label_size` number ∈ [0.5, 20]；`label_size_pt` number 或 None ∈ [0.5, 50]；
    - `figure_width`/`figure_height` number ∈ [1, 50]；`dpi` int 50..1200；`show_grid`/`label_rotation` bool；
    - `up_color`/`down_color`/`neutral_color` 合法颜色（regex hex `#RGB`/`#RRGGBB` 或允许的命名颜色集合，统一小写判定）；`title` 非空 str。
  - chart-specific 路径（volcano）：
    - `filters.display_only.max_padj` number ∈ [0,1]；`filters.display_only.min_abs_logfc` number ≥ 0；
    - `annotations.reference_lines.padj_threshold` number ∈ [0,1]；`annotations.reference_lines.logfc_threshold` number ≥ 0；
    - `annotations.highlight_genes` list[str] 非空 token 去重；`annotations.top_n_up`/`top_n_down` int ≥ 0；
    - bool 不得作为 int/number 接受。
  - 明确禁止 `analysis_result_id`, `data_ref`, `chart_type`, `parameters`, `parameters.*`, 未知路径、非 str key、空 patch（executable operation）、operation 与 path 前缀不匹配、不支持的 chart type / PLOT_TRANSFORM / CHART_TYPE_CHANGE（MVP）→ `VisualizationPatchError`。
  - `validate_patch` 返回规范化 patch（deep copy；highlight_genes 去重后顺序保持；不修改调用方输入）。
  - `apply_patch`：
    - 若 operation None：禁止混合前缀，自动推断唯一前缀对应的 executable operation；否则 `VisualizationPatchError`；
    - 先 `validate_patch(operation, chart_type=spec.chart_type, patch=patch)`；
    - 深拷贝 spec.model_dump(mode="json")，按 dotted path 写入嵌套 dict；`annotations.reference_lines.*` 与 `filters.display_only.*` 分别独立嵌套，不互相影响；
    - 用 `VisualizationSpec.model_validate` + `validate_visualization_spec` 校验并返回新 spec；任何验证失败转 `VisualizationPatchError`；旧 spec 完全不修改。
    - 不修改 `analysis_result_id`/`data_ref`/`chart_type`。
  - `is_executable_operation`: STYLE_UPDATE/DISPLAY_FILTER/PLOT_TRANSFORM/ANNOTATION_UPDATE 且 chart_type ∈ SUPPORTED_CHART_TYPES → True；CHART_TYPE_CHANGE 仅当 `(chart_type, target)` 在 `COMPATIBLE_CHART_CONVERSIONS`（MVP 空 → False）；ANALYSIS_UPDATE/NEW_ANALYSIS → False。
  - 导出 `VisualizationOperation`, `VisualizationControl`, `EXECUTABLE_OPERATIONS`, `ANALYSIS_OPERATIONS`, `COMPATIBLE_CHART_CONVERSIONS`, `allowed_patch_paths`, `is_executable_operation`, `validate_patch`, `apply_patch` via `bioa/visualization/__init__.py`（可保留全部旧导出）。

- [ ] **Step 1: 写失败测试（追加到 `tests/test_wp2_operations.py`）**

```python
def test_enum_and_executable_sets_exact():
    assert [o.value for o in VisualizationOperation] == [
        "STYLE_UPDATE","DISPLAY_FILTER","PLOT_TRANSFORM","ANNOTATION_UPDATE",
        "CHART_TYPE_CHANGE","ANALYSIS_UPDATE","NEW_ANALYSIS"]
    assert EXECUTABLE_OPERATIONS == frozenset({...4...})
    assert ANALYSIS_OPERATIONS == frozenset({ANALYSIS_UPDATE, NEW_ANALYSIS})
    assert COMPATIBLE_CHART_CONVERSIONS == {}
    assert is_executable_operation("STYLE_UPDATE", chart_type="volcano") is True
    assert is_executable_operation("CHART_TYPE_CHANGE", chart_type="volcano") is False
    assert is_executable_operation("ANALYSIS_UPDATE", chart_type="volcano") is False
def test_allowed_patch_paths_volcano_and_style_vocab_only_from_presentation_style():
    paths = allowed_patch_paths("volcano")
    assert {"style.theme","style.up_color",...} <= paths
    assert {"filters.display_only.max_padj","filters.display_only.min_abs_logfc",
            "annotations.reference_lines.padj_threshold","annotations.reference_lines.logfc_threshold",
            "annotations.highlight_genes","annotations.top_n_up","annotations.top_n_down"} <= paths
    assert "style.highlight_genes" not in paths
    # every STYLE_THEMES accepted, "neon" rejected; every STYLE_PALETTES accepted, "notapalette" rejected
def test_validate_patch_accepts_style_and_volcano_paths_and_normalizes_without_mutation(...)
    # patch highlight_genes duplicates -> deduped preserving order; input dict unchanged
def test_validate_patch_rejects_forbidden_paths_values_operation_mismatch(...)
    # parametrized: analysis_result_id, data_ref.artifact_id, chart_type, parameters.method,
    # style.unknown, style.highlight_genes, filters.display_only.max_padj 1.5/bool,
    # annotations.reference_lines.padj_threshold -0.1, top_n_up True/-1,
    # display filter path under STYLE_UPDATE, annotation path under DISPLAY_FILTER,
    # empty patch, PLOT_TRANSFORM any patch, CHART_TYPE_CHANGE patch, unknown chart_type
def test_apply_patch_returns_new_valid_spec_and_keeps_reference_lines_display_filters_independent():
    # base spec; apply style color -> new spec style changed, old unchanged
    # apply annotations.reference_lines.padj_threshold=0.01 -> filters.display_only unchanged
    # apply filters.display_only.max_padj=0.01 -> reference_lines unchanged
    # apply annotations.highlight_genes ["TP53","EGFR","MYC"] -> valid; old spec unchanged
def test_apply_patch_rejects_invalid_without_changing_spec(...)
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_operations.py`
Expected: FAIL / ImportError（operations 模块不存在）

- [ ] **Step 3: 实现**（按上方接口/校验规则创建 `operations.py`；导出更新 `__init__.py`）

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_operations.py tests/test_wp0_compatibility.py tests/test_wp2_persistence.py tests/test_wp2_service.py tests/test_wp2_concurrency.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/operations.py bioa/visualization/__init__.py tests/test_wp2_operations.py
git commit -m "feat(bioa-2.0): add visualization operation taxonomy and patch allowlist"
```

---

### Task 3: Intent Schema & Deterministic Parser (Reference Lines vs Filters vs Recalc)

**Files:**
- Create: `bioa/visualization/intent.py`
- Modify: `bioa/visualization/__init__.py`
- Test: `tests/test_wp2_operations.py`

**Interfaces:**
- Consumes: Task 1 models, Task 2 operations (`VisualizationOperation`, `VisualizationControl`, `validate_patch`, `apply_patch`, `is_executable_operation`); `StyleSpec`, `STYLE_THEMES`, `STYLE_PALETTES`, `SUPPORTED_CHART_TYPES`。
- Produces（`bioa/visualization/intent.py`）:
  ```python
  VISUALIZATION_INTENT_SCHEMA_VERSION = "bioa.visualization_intent/v1"

  class VisualizationIntent(BaseModel):
      model_config = ConfigDict(extra="forbid")
      schema_version: str = VISUALIZATION_INTENT_SCHEMA_VERSION
      operation: VisualizationOperation | None = None
      control: VisualizationControl | None = None
      target_visualization_id: str | None = None
      target_chart_type: str | None = None
      patch: dict[str, Any] = Field(default_factory=dict)
      control_args: dict[str, Any] = Field(default_factory=dict)
      confidence: float | None = None
      needs_clarification: bool = False
      clarification_question: str | None = None
      raw_user_request: str | None = None
      normalized_request: str | None = None

  def validate_intent(intent: VisualizationIntent, *, chart_type: str | None = None) -> VisualizationIntent: ...
  def parse_visualization_intent(text: str, *, chart_type: str, current_spec: VisualizationSpec | None = None,
      target_visualization_id: str | None = None, confidence: float | None = None) -> VisualizationIntent: ...
  def apply_intent(spec: VisualizationSpec, intent: VisualizationIntent) -> VisualizationSpec: ...
  ```
- Intent model validation：
  - `schema_version` 必须等于常量；
  - `operation` 与 `control` 不能同时设置；若都 None 则必须 `needs_clarification=True` 且 `clarification_question` 非空且 `patch == {}`；
  - `needs_clarification=True` 时必须提供非空 `clarification_question` 且 `patch == {}`；
  - 若 `operation` ∈ ANALYSIS_OPERATIONS：`patch == {}`、`control is None`；
  - 若 `operation` ∈ EXECUTABLE_OPERATIONS：`patch` 非空（除非 needs_clarification）、`control is None`；
  - 若 `operation == CHART_TYPE_CHANGE`：`target_chart_type` 必须是非空 str 且 ∈ `SUPPORTED_CHART_TYPES`、`patch == {}`；
  - 若 `control` 设置：`operation is None`、`patch == {}`；`CREATE_VISUALIZATION` 必须 `target_chart_type ∈ SUPPORTED_CHART_TYPES`；`RESTORE_VERSION` 的 `control_args` 允许 `{"previous": True}` 或 `{"version_number": int≥1}` 或 `{"version_id": non-empty str}` 且只能一个；`EXPORT` 的 `control_args` 允许 `{"format": "svg"|"png"|"pdf"|"tiff"}`（默认 svg）；`LIST_VERSIONS` `control_args == {}`；未知 args 拒绝；
  - `confidence` 若设置 ∈ [0,1]；`target_visualization_id` 非空若设置；`target_chart_type` 若设置须 ∈ SUPPORTED_CHART_TYPES。
- `validate_intent(intent, *, chart_type=None)`：
  - executable operation 需要 chart_type 且调用 `validate_patch(operation, chart_type=chart_type, patch=intent.patch)`，返回 model_copy(update={"patch": normalized})；非法/缺 chart_type 抛 `VisualizationPatchError`；
  - CHART_TYPE_CHANGE 在 `COMPATIBLE_CHART_CONVERSIONS` 为空时不可作为 in-place patch（`is_executable_operation(...) == False`，但 intent 本身有效，供 WP2-D 路由创建新 visualization）；校验 target_chart_type 有效且 != chart_type；
  - ANALYSIS/control/clarification 原样验证返回。
- `apply_intent(spec, intent)`：
  - 先 `validate_intent(intent, chart_type=spec.chart_type)`；要求 `intent.operation` ∈ EXECUTABLE_OPERATIONS 且非 clarification/control/chart-change/analysis，否则抛 `VisualizationPatchError`；返回 `apply_patch(spec, validated.patch, operation=validated.operation)`；旧 spec 不变。
- **确定性解析器 `parse_visualization_intent`（无 LLM，chart_type 必填；先控制/分析/阈值分类，再样式/标注）：**
  1. **Control intents**（优先于 style/annotation，匹配则返回 control）：
     - 历史：`查看|列出|显示|list|show` + `历史|版本|versions|history` → `control=LIST_VERSIONS`；
     - 恢复：`恢复到?上一版|回到上一版|撤销上一步|undo|restore\s+(?:previous|last)` → `control=RESTORE_VERSION, control_args={"previous": True}`；
       `恢复到?第?\s*(\d+)\s*版|version\s*(\d+)|v(\d+)` → `control_args={"version_number": int}`；`恢复到\s*(vviz-[0-9a-f]+)` → `{"version_id": ...}`（可简单支持）；
     - 导出：`导出|export` + 图表/chart/plot/当前 → `control=EXPORT`, `control_args={"format": ...}`（识别 png/pdf/tiff/svg，大小写不敏感；默认 `"svg"`）；
     - 创建图表：`画|绘制|生成|展示|创建|plot|draw|create` + 图表关键词，且**不含** `分析|重新|run|analy` 等分析线索：
       火山/volcano → target_chart_type `"volcano"`；PCA/主成分 → `"pca"`；富集点图/点图/dotplot/enrichment dot → `"enrichment_dotplot"`；→ `control=CREATE_VISUALIZATION`。
  2. **Analysis / New analysis**：
     - `ANALYSIS_UPDATE` 线索：`重新计算|重新分析|重跑|重新做|重新选|重新定义|重定义|recalculate|re-?run|redo\s+.*analysis|换.*方法|改用\s*(?:deseq2|edger|limma)|change\s+method|换.*contrast|改.*对比|change\s+contrast`（涉及 DE 分析/统计阈值重算如 `用\s*(?:FDR|padj).*重新`）；→ `operation=ANALYSIS_UPDATE, patch={}`（若含 threshold 也要优先重算，不错当 display filter）。
     - `NEW_ANALYSIS` 线索：`做|运行|run|perform` + `富集分析|enrichment analysis|GSEA|PCA分析|降维分析`（非“画图/创建图”）→ `operation=NEW_ANALYSIS, patch={}`。
     - `CHART_TYPE_CHANGE`：`把?\s*(火山图|PCA|富集点图|volcano|pca|enrichment).*?(?:改成|换成|切换成|变成|改为|switch\s+to|convert\s+to).*?(火山图|PCA|富集点图|volcano|pca|enrichment)` → `operation=CHART_TYPE_CHANGE, target_chart_type=<target>, patch={}`（确保 target 与 source 不同；相同则忽略回落到其他解析/澄清）。
  3. **Threshold 三类严格分离（仅当文本包含 padj/FDR/显著性阈值/q值 或 logFC/|logFC|/倍数阈值 且提取到数值）：**
     - 提取数值 regex：小数/整数（例如 `0\.01`, `10`；百分比如 `1%` 可转 0.01？可选简单支持 `1%`→0.01）；padj 目标键 `annotations.reference_lines.padj_threshold` 或 `filters.display_only.max_padj`；logfc 目标键 `annotations.reference_lines.logfc_threshold` 或 `filters.display_only.min_abs_logfc`。
     - 判定优先级：
       a. 含科学重算线索（同 ANALYSIS_UPDATE 线索）→ 即使含“阈值/线”也返回 `ANALYSIS_UPDATE`（patch 空），避免把科学重算当展示；
       b. 含参考线线索（`阈值线|参考线|虚线|参考阈值|reference\s*line|threshold\s*line|画.*线|线.*(?:改|移|调|设)`）→ `operation=ANNOTATION_UPDATE`，patch 对应 `annotations.reference_lines.*`；
       c. 含显示过滤线索（`只显示|只看|仅显示|隐藏|过滤|筛选掉|去掉.*点|不显示|保留.*点|show\s+only|hide|filter(?:\s+out)?\s+(?:points|data)`）→ `operation=DISPLAY_FILTER`，patch 对应 `filters.display_only.*`；
       d. 以上线索都没有（裸句“把显著性阈值改为 0.01”）→ 返回 `VisualizationIntent(operation=None, control=None, patch={}, needs_clarification=True, clarification_question="你是想调整图表阈值参考线、过滤当前显示的点，还是重新计算差异分析？（前两者只更新图表，不改分析结果）")`；
       e. 同时出现参考线与过滤线索且无重算线索 → 也 `needs_clarification=True`（只问一个问题）。
     - 若文本既涉及 padj 又涉及 logfc 阈值且同一类线索 → patch 含两个键；若混合不同类别 → 澄清/ANALYSIS_UPDATE 按安全优先级。
  4. **Style updates**（若以上未命中控制/分析/阈值，且文本含样式/颜色线索）：
     - 颜色短语（中文/英文，示例必须命中）：
       - 上调/up/upregulated + 颜色 → `style.up_color`；
       - 下调/down/downregulated + 颜色 → `style.down_color`；
       - 其他/其余/非显著/不显著/neutral/not significant/NS + 颜色 → `style.neutral_color`；
       - 颜色可为中文名（红/红色/蓝/蓝色/灰/灰色/绿/绿色/橙/橙色/紫/紫色/黄/黄色/黑/黑色/白/白色）或英文名/hex；映射按 Global Constraints 表，hex 保留（`#rrggbb` 小写或原样大写？统一 `str.upper()`? 规定 `#RGB`/`#RRGGBB` 保持原大小写但在验证器接受；测试用 `#D62728` 等映射值）。
       - 支持同一句多个（“上调红色，下调蓝色，其他灰色”）→ 三个 patch 键；operation `STYLE_UPDATE`。
     - 主题/色板：识别 `STYLE_THEMES` 名称 + “风格/主题/样式/theme/style”（如“换个 nature 风格”→ `style.theme="nature"` 并按现有映射同时 `style.palette="npg"` 若未显式指定色板；“lancet 风格”→ theme lancet + palette lancet）；识别 `STYLE_PALETTES` 名称 + “配色/色板/palette/colors” → `style.palette`；dark theme → `style.theme="dark"`, `style.background="dark"`（对齐现有 agent 语义）。
     - 背景/字体/字号/标签/网格/旋转/尺寸/DPI 等沿用 `bioa/agent/style.py` 的自然语言语义（**把 regex 逻辑复制/整理到本模块，但不得 import `bioa.agent`；词表/范围直接引用 presentation.style**）：
       - `font_size` 绝对或相对（相对基于 `current_spec.style.font_size`，默认 15；+3/-3，clamp 8..36）；
       - `label_size` 绝对/±1（clamp 1..12）；`label_rotation` bool；`show_grid` bool；`background` transparent/white/dark；
       - `figure_width`/`figure_height` 绝对或 ±1（clamp 2..30）；`dpi`（clamp 72..1200）；`font_family` sans/serif；`title`（如 `标题改成/设为 xxx`）；
       - 所有内部 key 映射为 `style.figure_width`/`style.figure_height` 等规范路径，不用旧 `width/height`。
     - 无 current_spec 时相对调整用 StyleSpec 默认值。
  5. **Annotation highlight patterns**（若样式/阈值未命中，或文本仅包含标注线索；若同时有颜色 style 与 “只标记” 标注 → 可返回一条 Intent? 单 operation 限制下优先识别明确操作：若同时存在 style color 与 highlight，保守问一个澄清或选择 ANNOTATION_UPDATE？规范每次请求分类为一个 operation。规定：同一请求混合多个 operation 前缀时，若无法归为单一 operation → `needs_clarification=True`（一个问题）除非阈值/重算规则优先；单测覆盖单一操作示例。为实现简单：先命中阈值/控制/分析；然后 if 同时命中 style 与 annotation patterns → needs_clarification；else style -> STYLE_UPDATE; else annotation -> ANNOTATION_UPDATE。）：
     - `取消|去掉|不要|清除|移除` + `标注|标记|高亮|highlight` → `annotations.highlight_genes=[]`；
     - `只?标记|标注|高亮|highlight|label|mark` + gene tokens（支持 `、`, `,`, `，`, `和`, `与`, `及`, `and` 分隔；过滤停用词/短于2字符/非 gene-like）→ `annotations.highlight_genes=[...]`（去重保持顺序）；若文本含 `也|还|同时|加上|add` 且 current_spec 有已有 highlight_genes → 追加合并（去重），否则替换；
     - `标注|标出|label|highlight` + `top\s*(\d+)` + `上调|up` → `annotations.top_n_up=n`；+ `下调|down` → `annotations.top_n_down=n`。
       - 当文本同时含 “只标记” 且没有 top_n → highlight_genes 列表；若同时有 top_n 与 genes → 可同时生成两个 annotation patch keys（同一 operation ANNOTATION_UPDATE 合法）。
  6. **无匹配/范围外** → 返回 clarification intent（operation=None, control=None, needs_clarification=True, question="请说明想调整图表样式/阈值参考线/显示过滤/标注，还是重新进行分析？"）。
  7. 最后 `return validate_intent(intent, chart_type=chart_type)`（对 executable patch 做 allowlist/值校验；若解析出的 patch 对 chart_type 不允许（如 pca + reference_lines）→ 视情况抛 `VisualizationPatchError` 或返回澄清；规定：对已明确解析为 volcano-only 路径但不允许的 chart → 抛 `VisualizationPatchError`；对未识别 → clarification）。
- `apply_intent` 行为：参照 Task 2/上面的 `apply_intent` 定义；`validate_intent` 后只接受 executable operation；否则抛 `VisualizationPatchError`；委托 `apply_patch`。

- [ ] **Step 1: 写失败测试（追加到 `tests/test_wp2_operations.py`）**

```python
def test_intent_schema_validates_version_exclusivity_clarification_control_args():
    # valid style intent; analysis intent (patch {}); control intent (patch {});
    # clarification intent (operation=None, control=None, question, patch {})
    # invalid: both operation+control; neither and not clarification; clarification missing question / nonempty patch;
    # operation+patch incompatible; CHART_TYPE_CHANGE missing/invalid target; control CREATE missing target;
    # RESTORE args two variants; EXPORT invalid format; confidence 1.2; extra field forbidden
def test_color_style_parsing_examples():
    # "把上调基因改成红色。" -> STYLE_UPDATE patch {"style.up_color": "#D62728"}
    # "把下调基因改成蓝色。" -> #1F77B4; "其他改成灰色。" -> #9E9E9E
    # "上调红色，下调蓝色，其他灰色" -> all three keys
    # "把上调基因改成 #123456" -> "#123456"; explicit hex preserved
def test_style_theme_palette_relative_font_grid_parsing():
    # "换个 nature 风格" -> style.theme="nature", style.palette="npg"
    # "字体大一点" with current_spec font_size=15 -> style.font_size=18
    # "不要网格/去掉网格" -> style.show_grid=False; "旋转标签" -> style.label_rotation=True
    # "宽度改成 8" -> style.figure_width=8; "DPI 设为 300" -> style.dpi=300
    # theme/palette accepted exactly from presentation.style; unknown "neon" not parsed/stays clarification
def test_reference_line_vs_display_filter_vs_recalc():
    # "把阈值线改到 0.01" -> ANNOTATION_UPDATE {"annotations.reference_lines.padj_threshold": 0.01}
    # "参考线 logFC 设成 2" -> ANNOTATION_UPDATE {"annotations.reference_lines.logfc_threshold": 2.0}
    # "只显示 padj < 0.01 的点" -> DISPLAY_FILTER {"filters.display_only.max_padj": 0.01}
    # "过滤掉 padj>0.01 的点" -> same display filter
    # "只显示 |logFC| > 2 的点" -> DISPLAY_FILTER {"filters.display_only.min_abs_logfc": 2.0}
    # "用 FDR 0.01 重新计算差异分析" -> ANALYSIS_UPDATE patch {}
    # "把显著性阈值改为0.01并重新计算" -> ANALYSIS_UPDATE patch {}
    # "把显著性阈值改为 0.01" (bare) -> needs_clarification True, operation None, control None, patch {},
    #   question mentions 参考线/过滤/重新计算
def test_highlight_and_top_n_annotation_parsing():
    # "只标记 TP53、EGFR 和 MYC" -> ANNOTATION_UPDATE {"annotations.highlight_genes": ["TP53","EGFR","MYC"]}
    # "取消标注/清除高亮" -> {"annotations.highlight_genes": []}
    # "标注 top 10 上调基因" -> {"annotations.top_n_up": 10}; "...下调..." -> top_n_down
    # with current_spec highlight ["TP53"]: "同时标记 BRCA1" -> ["TP53","BRCA1"]; "只标记 EGFR" -> ["EGFR"]
def test_control_intents_and_analysis_boundaries():
    # "查看图表历史" -> LIST_VERSIONS; "恢复到上一版"/"撤销上一步" -> RESTORE previous True;
    # "恢复到第2版" -> version_number 2; "导出当前图表" -> EXPORT format svg;
    # "导出当前图表为PNG" -> format png;
    # "画火山图" -> CREATE_VISUALIZATION target_chart_type volcano; "画富集点图" -> enrichment_dotplot;
    # "做富集分析"/"运行GSEA分析" -> NEW_ANALYSIS patch {};
    # "换用 limma 重新分析" / "改用 edger 重新跑" / "换 contrast 重新分析" -> ANALYSIS_UPDATE patch {};
    # "把火山图改成 PCA" -> CHART_TYPE_CHANGE target_chart_type pca patch {};
    # validate_intent on chart change shows not executable (COMPATIBLE_CHART_CONVERSIONS empty)
def test_parse_validates_against_chart_allowlist_and_apply_intent_sequence():
    # parse "把阈值线改到 0.01" on chart_type="volcano" valid; on "pca" raises VisualizationPatchError
    # sequential apply_intent(style color) -> apply_intent(reference line) -> apply_intent(display filter)
    # verify reference_lines and display_only independent; original spec unchanged each time
    # apply_intent with ANALYSIS_UPDATE / clarification / control / CHART_TYPE_CHANGE raises VisualizationPatchError
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_operations.py`
Expected: FAIL / ImportError（intent 模块不存在）

- [ ] **Step 3: 实现**（创建 `intent.py`；导出更新 `__init__.py`；不得 import `bioa.agent`/`bioa.ui`）

- [ ] **Step 4: 运行通过**

Run: `.venv/bin/python -m pytest -q --tb=short tests/test_wp2_operations.py tests/test_wp0_compatibility.py tests/test_wp2_persistence.py tests/test_wp2_service.py tests/test_wp2_concurrency.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bioa/visualization/intent.py bioa/visualization/__init__.py tests/test_wp2_operations.py
git commit -m "feat(bioa-2.0): add visualization intent schema and deterministic parser"
```

---

### Task 4: Intent Application Integration + Docs + Verification

**Files:**
- Modify: `docs/engineering/ADR-002-visualization-separation.md`
- Modify: `docs/engineering/BIOA_2_WORK_MEMO.md`
- Test: `tests/test_wp2_operations.py`（补充集成/边界测试，如有遗漏）
- （`intent.py`/`operations.py` 若 Task 3 尚未覆盖 `apply_intent` 集成可补齐）

- [ ] **Step 1: 补充集成/边界测试并确认通过（若已存在则校验覆盖）**

`tests/test_wp2_operations.py` 至少应覆盖：
- `parse_visualization_intent` + `validate_intent` + `apply_intent` 完整串接（style/color、reference line、display filter、highlight；旧 spec 不变；两个阈值语义独立）；
- `needs_clarification` 裸阈值/混合请求不产生 patch，`apply_intent` 拒绝；
- 禁止路径/越界/operation 不匹配全拒；
- 现有 WP0/WP2-A specs 与 `model_copy(update={"annotations": ...})` 兼容。

- [ ] **Step 2: 更新文档**

- `docs/engineering/ADR-002-visualization-separation.md`：记录 WP2-B operation taxonomy、Intent schema（`bioa.visualization_intent/v1`）、Patch Allowlist、reference lines vs display filters vs scientific recalculation 分离（含 owner review revision 3 语义）、MVP `COMPATIBLE_CHART_CONVERSIONS={}` / chart identity，无第三套样式词表。
- `docs/engineering/BIOA_2_WORK_MEMO.md`：新增 Session WP2-B 完成记录（文件、决策、测试；注明 WP2-C/D 未开始、真实 DB 未触碰；更新测试计数）。

- [ ] **Step 3: 聚焦测试（implementer 运行非 R 套件）**

```bash
.venv/bin/python -m pytest -q --tb=short \
  tests/test_wp2_operations.py tests/test_wp0_compatibility.py \
  tests/test_wp2_persistence.py tests/test_wp2_concurrency.py tests/test_wp2_service.py \
  tests/test_db_migrations.py
```
Expected: PASS（0 failed）。

- [ ] **Step 4: Commit**

```bash
git add docs/engineering/ADR-002-visualization-separation.md docs/engineering/BIOA_2_WORK_MEMO.md tests/test_wp2_operations.py
git commit -m "docs(bioa-2.0): record WP2-B operation model and intent semantics"
```

> Controller 后续在隔离环境运行 `tests/test_visualization_style.py`、`tests/test_phase5_step3_execution.py`、`--audit-skills`、`--benchmark` 与全量回归（按 WP2-A 相同流程；已知 9 个本地 Windows R/UNC 环境失败不记为通过；云端 Linux+R 环境如可用另行复跑）。
