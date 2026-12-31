"""Conversational visualization flow (WP2-D core).

Bridges the deterministic project-chat turn loop with the WP2 visualization
domain layer (``bioa.visualization``): create a visualization from a saved
AnalysisResult, iterate on its immutable versions, restore/list versions and
export independent copies.  This module never runs R, never invokes
SkillExecutor or subprocesses, and never mutates AnalysisResult records,
source tables or existing version rows.

The public entry point is :func:`try_handle_visualization_turn`; returning
``None`` means the message is not a visualization request and the existing
analysis/proposal flow should handle it unchanged.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from bioa.agent.interview import is_affirmative, is_cancel, is_negative
from bioa.agent.memory import (
    add_project_message,
    delete_project_field,
    get_project_value,
    list_project_context,
    upsert_project_field,
)
from bioa.agent.progress import emit_progress
from bioa.data.table_io import TableIOError, read_any_table
from bioa.db.models import (
    Artifact,
    Project,
    ProvenanceRecord,
    Task,
    Visualization,
    VisualizationVersion,
)
from bioa.execution.outputs import resolve_output_root
from bioa.results.artifact_store import ArtifactStore
from bioa.visualization import (
    ANALYSIS_OPERATIONS,
    EXECUTABLE_OPERATIONS,
    VisualizationControl,
    VisualizationDataRef,
    VisualizationError,
    VisualizationIntent,
    VisualizationOperation,
    apply_visualization_intent,
    create_visualization_from_result,
    export_visualization,
    parse_visualization_intent,
    restore_visualization_version,
    validate_intent,
)
from bioa.visualization import versioning
from bioa.visualization.intent import (
    _CLARIFICATION_MIXED,
    _CLARIFICATION_THRESHOLD,
    _CLARIFICATION_UNKNOWN,
    _extract_annotation_patch,
    _extract_style_patch,
)
from bioa.visualization.models import SUPPORTED_CHART_TYPES

__all__ = [
    "PENDING_VISUALIZATION_CLARIFICATION_KEY",
    "LATEST_VISUALIZATION_KEY",
    "ensure_initial_visualization_for_result",
    "try_handle_visualization_turn",
]

logger = logging.getLogger(__name__)

PENDING_VISUALIZATION_CLARIFICATION_KEY = "pending_visualization_clarification"
LATEST_VISUALIZATION_KEY = "latest_visualization"

_VIZ_ID_RE = re.compile(r"\bviz-[A-Za-z0-9][A-Za-z0-9_-]*\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_.])-?(?:\d+(?:\.\d+)?|\.\d+)")

_CHART_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "enrichment_dotplot",
        re.compile(
            r"富集点图|(?<![a-z])enrichment\s+dot(?:\s*plot)?(?![a-z])|"
            r"(?<![a-z])dot\s*plot(?![a-z])",
            re.IGNORECASE,
        ),
    ),
    ("volcano", re.compile(r"火山|(?<![a-z])volcano(?![a-z])", re.IGNORECASE)),
    ("pca", re.compile(r"(?<![a-z])pca(?![a-z])|主成分", re.IGNORECASE)),
)

_ANALYSIS_FOLLOWUP_RE = re.compile(
    r"重新计算|重新分析|重新跑|重算|重跑|重新做|重新选择|重新定义|"
    r"换.{0,20}方法|换.{0,20}contrast|改.{0,20}对比|换.{0,20}对比|"
    r"用\s*(?:fdr|padj).{0,30}重新|"
    r"(?<![a-z])recalculat|(?<![a-z])re-?run|(?<![a-z])redo\s+analysis|"
    r"(?<![a-z])change\s+(?:method|contrast)",
    re.IGNORECASE,
)

_ANALYSIS_REQUEST_RE = re.compile(
    r"差异分析|差异表达(?:分析)?|differential\s+(?:expression\s+)?analysis|"
    r"做\s*(?:一个|一下|个)?\s*(?:差异|富集|质控|聚类|生存|gsea|pca)?\s*分析|"
    r"进行\s*(?:差异|富集|质控|聚类|生存|gsea|pca)?\s*分析|"
    r"重新分析|重新计算|重新跑|重新做|重新运行|"
    r"比较\s*[^\s，。,]+\s*(?:和|与|vs\.?|VS\.?)\s*[^\s，。,]+|"
    r"(?<![a-z])re-?run(?![a-z])|(?<![a-z])recalculat|"
    r"(?<![a-z])run\s+(?:differential|enrichment|analysis)|"
    r"(?<![a-z])analy[sz]e(?![a-z])",
    re.IGNORECASE,
)

_CANCEL_RE = re.compile(
    r"^\s*(?:取消|算了|不要了|不用了|放弃|cancel|never\s*mind)\s*[。.!！?？]*\s*$",
    re.IGNORECASE,
)

_THRESHOLD_ANSWER_CUE_RE = re.compile(
    r"参考线|虚线|参考阈值|(?<![a-z])reference\s*lines?(?![a-z])|"
    r"(?<![a-z])threshold\s*lines?(?![a-z])|"
    r"只显示|仅显示|只看|只保留|显示过滤|过滤|筛选|"
    r"(?<![a-z])show\s+only(?![a-z])|(?<![a-z])only\s+show(?![a-z])|"
    r"(?<![a-z])filter(?![a-z])",
    re.IGNORECASE,
)

_MIXED_STYLE_SELECTOR_RE = re.compile(
    r"^\s*(?:只?改?样式|只调整?样式|样式(?:部分)?|"
    r"style(?:\s+only)?|only\s+style)\s*[。.!！?？]*\s*$",
    re.IGNORECASE,
)
_MIXED_ANNOTATION_SELECTOR_RE = re.compile(
    r"^\s*(?:只?改?标注|只调整?标注|标注(?:部分)?|标签(?:部分)?|"
    r"annotation(?:\s+only)?|only\s+annotation|"
    r"highlight(?:\s+only)?|only\s+highlight)\s*[。.!！?？]*\s*$",
    re.IGNORECASE,
)

_VISUALIZATION_TEXT_RE = re.compile(
    r"导出|(?<![a-z])export(?![a-z])|恢复|还原|(?<![a-z])restore(?![a-z])|"
    r"撤销|(?<![a-z])undo(?![a-z])|列出|查看[^。！？!?\n]{0,12}(?:版本|历史)|"
    r"list[^。！？!?\n]{0,12}versions?|画|绘制|创建|生成|"
    r"(?<![a-z])(?:plot|draw|create)(?![a-z])|"
    r"颜色|色|高亮|highlight|标注|标记|label|只显示|仅显示|显示过滤|过滤|"
    r"阈值|参考线|虚线|样式|风格|主题|theme|style|palette|配色|字体|font|"
    r"网格|grid|标题|title|改成|改为|换成",
    re.IGNORECASE,
)

_GENE_COLUMNS = frozenset({"gene", "geneid", "symbol"})
_LOGFC_COLUMNS = frozenset({"logfc", "log2foldchange", "lfc"})
_PADJ_COLUMNS = frozenset({"padj", "fdr", "qvalue"})
_DE_EXTRA_COLUMNS = frozenset({"pvalue", "pval", "pvalueadj", "adjp"})
_MATRIX_INPUT_KEYS: tuple[str, ...] = (
    "normalized_matrix",
    "expression_matrix",
    "counts_matrix",
    "matrix",
    "counts",
)
_ENRICHMENT_PATHWAY_ALIASES = (
    "pathway", "term", "description", "name", "gene_set", "term_name", "id",
)
_ENRICHMENT_GENE_COUNT_ALIASES = (
    "n_genes", "n_overlap", "gene_count", "count", "overlap_size", "size",
    "ngenes",
)
_ENRICHMENT_FOLD_ALIASES = (
    "fold_enrichment", "fold", "fold_ratio", "enrichment_factor",
)
_ENRICHMENT_PADJ_ALIASES = (
    "padj", "p_adj", "fdr", "qvalue", "adjusted_pvalue",
)

_SENTINEL_FALLTHROUGH = object()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_column(name: Any) -> str:
    return str(name or "").strip().lower().replace("_", "").replace("-", "").replace(" ", "")


def _detect_chart_hint(text: str) -> str | None:
    for chart_type, pattern in _CHART_HINTS:
        if pattern.search(text or ""):
            return chart_type
    return None


def _chart_label(chart_type: Any) -> str:
    chart = str(chart_type or "").strip()
    if chart == "pca":
        return "PCA (pca)"
    if chart == "volcano":
        return "火山图 (volcano)"
    if chart == "enrichment_dotplot":
        return "富集点图 (enrichment_dotplot)"
    return chart or "未知"


def _make_result(db: Session, project: Project, **kwargs: Any):
    from bioa.agent.project_chat import ProjectChatResult

    kwargs.setdefault("project_id", project.id)
    kwargs.setdefault("context", list_project_context(db, project.id))
    return ProjectChatResult(**kwargs)


def _lookup_project_viz(
    db: Session, project_id: str, visualization_id: Any
) -> Visualization | None:
    if not isinstance(visualization_id, str) or not visualization_id.strip():
        return None
    viz = db.get(Visualization, visualization_id.strip())
    if viz is None or viz.project_id != project_id:
        return None
    return viz


def _safe_parse(
    text: str,
    *,
    chart_type: str,
    current_spec: Any = None,
    target_visualization_id: str | None = None,
) -> VisualizationIntent | None:
    chart = chart_type if chart_type in SUPPORTED_CHART_TYPES else "volcano"
    try:
        return parse_visualization_intent(
            text,
            chart_type=chart,
            current_spec=current_spec,
            target_visualization_id=target_visualization_id,
        )
    except (VisualizationError, ValueError):
        return None


def _is_viz_request_intent(intent: VisualizationIntent | None) -> bool:
    if intent is None:
        return False
    if intent.control is not None or intent.operation is not None:
        return True
    if intent.needs_clarification and intent.clarification_question in (
        _CLARIFICATION_THRESHOLD,
        _CLARIFICATION_MIXED,
    ):
        return True
    return False


def _probe_intent(
    text: str, chart_types: Iterable[str], chart_hint: str | None
) -> tuple[VisualizationIntent | None, str]:
    if chart_hint:
        types = [chart_hint]
    else:
        types = []
        for chart_type in chart_types:
            if chart_type in SUPPORTED_CHART_TYPES and chart_type not in types:
                types.append(chart_type)
        if not types:
            types = ["volcano"]
    fallback: VisualizationIntent | None = None
    fallback_type = types[0]
    for chart_type in types:
        intent = _safe_parse(text, chart_type=chart_type)
        if intent is None:
            continue
        if intent.operation in ANALYSIS_OPERATIONS:
            return intent, chart_type
        if intent.control is not None or intent.operation is not None:
            return intent, chart_type
        if intent.needs_clarification and intent.clarification_question in (
            _CLARIFICATION_THRESHOLD,
            _CLARIFICATION_MIXED,
        ):
            return intent, chart_type
        if fallback is None:
            fallback = intent
            fallback_type = chart_type
    return fallback, fallback_type


def _bound_result_ids(db: Session, project_id: str) -> set[str]:
    bound: set[str] = set()
    try:
        rows = list_project_context(db, project_id)
    except Exception:
        rows = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            bound.add(value.strip())
        elif isinstance(value, dict):
            rid = value.get("result_id") or value.get("analysis_result_id")
            if isinstance(rid, str) and rid.strip():
                bound.add(rid.strip())

    for row in rows:
        key = str(getattr(row, "field_key", "") or "")
        raw = getattr(row, "value_json", None)
        value = raw.get("value") if isinstance(raw, dict) else raw
        if key.startswith("latest_result_id:") or key in (
            "latest_result_id",
            "last_result_id",
        ):
            _add(value)
        elif key.startswith("latest_result:"):
            _add(value)
        elif key in ("last_result_ids", "latest_result_ids"):
            if isinstance(value, dict):
                for item in value.values():
                    _add(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    _add(item)
    return bound


def _resolve_target(
    db: Session, project: Project, pool: Sequence[Visualization]
) -> tuple[Visualization | None, list[Visualization]]:
    if not pool:
        return None, []
    if len(pool) == 1:
        return pool[0], []

    latest = get_project_value(db, project.id, LATEST_VISUALIZATION_KEY)
    latest_id = latest.get("visualization_id") if isinstance(latest, dict) else None
    if isinstance(latest_id, str):
        for viz in pool:
            if viz.id == latest_id:
                return viz, []

    bound = _bound_result_ids(db, project.id)
    matching = [viz for viz in pool if viz.analysis_result_id in bound]
    if len(matching) == 1:
        return matching[0], []
    if len(matching) > 1:
        return None, matching
    return None, list(pool)


def _project_paths(
    db: Session, project: Project, settings: Any
) -> tuple[Path, Path | None]:
    store_root = Path(settings.data_dir) / "workspaces" / project.id
    try:
        output_root = resolve_output_root(db, project, settings, create=True)
    except Exception:
        output_root = None
    return store_root, output_root


def _allowed_roots(
    roots: Sequence[str] | None,
    store_root: Path,
    output_root: Path | None,
) -> list[str]:
    allowed: list[str] = []
    for item in list(roots or []):
        if isinstance(item, (str, Path)) and str(item) not in allowed:
            allowed.append(str(item))
    for item in (store_root, output_root, getattr(store_root, "parent", None)):
        if item is None:
            continue
        text = str(item)
        if text not in allowed:
            allowed.append(text)
    return allowed


def _project_allowed_roots(
    project: Project,
    roots: Sequence[str] | None,
    store_root: Path,
    output_root: Path | None,
) -> list[str]:
    base = list(roots or [])
    data_root = getattr(project, "data_root", None)
    if data_root is not None and str(data_root).strip():
        if str(data_root) not in base:
            base.append(str(data_root))
    return _allowed_roots(base, store_root, output_root)


def _record_latest_visualization(
    db: Session,
    project: Project,
    visualization: Visualization,
    version: VisualizationVersion,
    operation: str,
) -> None:
    value = {
        "visualization_id": visualization.id,
        "chart_type": visualization.chart_type,
        "analysis_result_id": visualization.analysis_result_id,
        "current_version_id": version.id,
        "current_version_number": version.version_number,
        "updated_at": _now_iso(),
        "operation": operation,
        "status": "file_verified",
    }
    upsert_project_field(
        db,
        project_id=project.id,
        key=LATEST_VISUALIZATION_KEY,
        value=value,
        status="file_verified",
        source="visualization",
        evidence=f"{operation} {visualization.id} v{version.version_number}",
    )


def _canonical_artifacts(
    visualization: Visualization,
    version: VisualizationVersion,
    output_root: Path | None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    refs = version.output_artifact_refs_json or []
    if isinstance(refs, list):
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            raw_path = ref.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            path = Path(raw_path)
            if not path.is_absolute() and output_root is not None:
                path = Path(output_root) / path
            fmt = str(ref.get("format") or path.suffix.lstrip(".") or "svg").lower()
            size: int | None = None
            try:
                size = path.stat().st_size if path.is_file() else None
            except OSError:
                size = None
            items.append(
                {
                    "artifact": f"{visualization.chart_type}_v{version.version_number}",
                    "name": path.name,
                    "kind": "figure",
                    "format": fmt,
                    "path": str(path),
                    "sha256": ref.get("sha256"),
                    "size_bytes": size,
                    "visualization_id": visualization.id,
                    "version_id": version.id,
                    "version_number": version.version_number,
                    "analysis_result_id": visualization.analysis_result_id,
                }
            )
    if not items and output_root is not None:
        renderer = None
        if isinstance(version.renderer_metadata_json, dict):
            renderer = version.renderer_metadata_json.get("renderer")
        renderer = str(renderer or visualization.chart_type)
        try:
            from bioa.visualization.publication import canonical_artifact_path

            path = canonical_artifact_path(
                output_root,
                visualization.id,
                version.version_number,
                renderer,
            )
        except Exception:
            path = None
        if path is not None:
            size = None
            try:
                size = path.stat().st_size if path.is_file() else None
            except OSError:
                size = None
            items.append(
                {
                    "artifact": f"{visualization.chart_type}_v{version.version_number}",
                    "name": path.name,
                    "kind": "figure",
                    "format": "svg",
                    "path": str(path),
                    "sha256": None,
                    "size_bytes": size,
                    "visualization_id": visualization.id,
                    "version_id": version.id,
                    "version_number": version.version_number,
                    "analysis_result_id": visualization.analysis_result_id,
                }
            )
    return items


def _success_result(
    db: Session,
    project: Project,
    *,
    visualization: Visualization,
    version: VisualizationVersion,
    operation: str,
    message_prefix: str,
    output_root: Path | None,
    artifacts: list[dict[str, Any]] | None = None,
    update_latest: bool = True,
    extra_execution: dict[str, Any] | None = None,
    note: str | None = None,
):
    if update_latest:
        _record_latest_visualization(db, project, visualization, version, operation)
    if artifacts is None:
        artifacts = _canonical_artifacts(visualization, version, output_root)
    lines: list[str] = []
    if message_prefix:
        lines.append(message_prefix.strip())
    lines.append(f"AnalysisResult: {visualization.analysis_result_id}")
    lines.append(f"Visualization: {visualization.id} v{version.version_number}")
    for item in artifacts:
        fmt = str(item.get("format") or "file").upper()
        lines.append(f"- {fmt} 文件: {item.get('path')}")
    lines.append("说明：仅生成/更新可视化与版本记录，未重新运行分析（未重新运行差异分析）。")
    content = "\n".join(lines)
    payload = {
        "intent": "visualization",
        "operation": operation,
        "visualization_id": visualization.id,
        "version_id": version.id,
        "version_number": version.version_number,
        "chart_type": visualization.chart_type,
        "analysis_result_id": visualization.analysis_result_id,
        "analysis_rerun": False,
        "artifacts": artifacts,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        role="agent",
        message_type="result",
        content=content,
        payload=payload,
    )
    db.commit()
    execution: dict[str, Any] = {
        "ok": True,
        "analysis_rerun": False,
        "analysis_rerun_not_performed": True,
        "operation": operation,
        "visualization_id": visualization.id,
        "version_id": version.id,
        "version_number": version.version_number,
        "chart_type": visualization.chart_type,
        "analysis_result_id": visualization.analysis_result_id,
        "artifacts": artifacts,
    }
    if extra_execution:
        execution.update(extra_execution)
    return _make_result(
        db,
        project,
        state="completed",
        intent="visualization",
        action="message",
        skill=None,
        task_id=None,
        assistant=assistant,
        artifacts=artifacts,
        execution=execution,
        degraded=False,
        note=note or f"visualization {operation} {visualization.id} v{version.version_number}",
    )


def _terminal_result(
    db: Session,
    project: Project,
    *,
    message: str,
    operation: str,
    state: str = "failed",
    message_type: str = "error",
    visualization: Visualization | None = None,
    version: VisualizationVersion | None = None,
    chart_type: str | None = None,
    extra_execution: dict[str, Any] | None = None,
):
    payload = {
        "intent": "visualization",
        "operation": operation,
        "visualization_id": visualization.id if visualization is not None else None,
        "analysis_rerun": False,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        role="agent",
        message_type=message_type,
        content=message,
        payload=payload,
    )
    db.commit()
    execution: dict[str, Any] = {
        "ok": state != "failed",
        "analysis_rerun": False,
        "analysis_rerun_not_performed": True,
        "operation": operation,
        "visualization_id": visualization.id if visualization is not None else None,
        "version_id": version.id if version is not None else None,
        "version_number": version.version_number if version is not None else None,
        "chart_type": chart_type
        or (visualization.chart_type if visualization is not None else None),
        "analysis_result_id": (
            visualization.analysis_result_id if visualization is not None else None
        ),
    }
    if extra_execution:
        execution.update(extra_execution)
    return _make_result(
        db,
        project,
        state=state,
        intent="visualization",
        action="message",
        skill=None,
        task_id=None,
        assistant=assistant,
        artifacts=[],
        execution=execution,
        degraded=False,
        note=f"visualization {operation} {state}",
    )


def _ask_question(
    db: Session,
    project: Project,
    *,
    question: str,
    pending_value: dict[str, Any],
    visualization: Visualization | None = None,
    operation: str = "CLARIFICATION",
    extra_execution: dict[str, Any] | None = None,
):
    upsert_project_field(
        db,
        project_id=project.id,
        key=PENDING_VISUALIZATION_CLARIFICATION_KEY,
        value=pending_value,
        status="agent_inferred",
        source="visualization",
        evidence=f"visualization clarification {pending_value.get('kind')}",
    )
    payload = {
        "intent": "visualization_clarification",
        "kind": pending_value.get("kind"),
        "visualization_id": visualization.id if visualization is not None else None,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        role="agent",
        message_type="question",
        content=question,
        payload=payload,
    )
    db.commit()
    execution: dict[str, Any] = {
        "ok": True,
        "analysis_rerun": False,
        "operation": operation,
        "visualization_id": visualization.id if visualization is not None else None,
        "chart_type": visualization.chart_type if visualization is not None else None,
    }
    if extra_execution:
        execution.update(extra_execution)
    return _make_result(
        db,
        project,
        state="interview",
        intent="visualization_clarification",
        action="message",
        skill=None,
        task_id=None,
        assistant=assistant,
        question=question,
        missing_fields=[],
        execution=execution,
        degraded=False,
        note="visualization clarification required",
    )


def _pending_value(
    *,
    kind: str,
    visualization: Visualization | None,
    original_content: str,
    question: str | None = None,
    attempts: int = 0,
    candidate_ids: list[str] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "kind": kind,
        "visualization_id": visualization.id if visualization is not None else None,
        "chart_type": visualization.chart_type if visualization is not None else None,
        "original_content": original_content,
        "created_at": _now_iso(),
        "attempts": attempts,
    }
    if question:
        value["question"] = question
    if candidate_ids is not None:
        value["candidate_ids"] = list(candidate_ids)
    return value


# ---------------------------------------------------------------------------
# Create from saved AnalysisResult
# ---------------------------------------------------------------------------


def _artifact_priority(artifact: Any) -> int:
    name = str(getattr(artifact, "name", "") or "").strip().lower()
    if name in {"de_result", "de_results", "differential_expression"}:
        return 0
    if "de" in name and "result" in name:
        return 1
    kind = getattr(artifact, "artifact_type", None)
    kind_value = str(getattr(kind, "value", kind) or "").upper()
    if kind_value == "TABLE":
        return 2
    return 3


def _artifact_columns_compatible(path: Path) -> bool:
    try:
        header, _rows = read_any_table(path, max_rows=1)
    except (TableIOError, OSError, ValueError):
        return False
    normalized = {_norm_column(name) for name in header}
    return bool(
        normalized & _GENE_COLUMNS
        and normalized & _LOGFC_COLUMNS
        and normalized & _PADJ_COLUMNS
    )


def _pick_volcano_artifact(result: Any) -> Any | None:
    artifacts = list(getattr(result, "artifacts", None) or [])
    ordered = sorted(enumerate(artifacts), key=lambda pair: (_artifact_priority(pair[1]), pair[0]))
    for _index, artifact in ordered:
        raw_path = getattr(artifact, "file_path", None)
        if not raw_path:
            continue
        path = Path(str(raw_path))
        if not path.is_file():
            continue
        if _artifact_columns_compatible(path):
            return artifact
    return None


def _candidate_result_ids(
    db: Session,
    project: Project,
    store_root: Path,
    *,
    preferred_skills: Sequence[str] = ("differential_expression",),
) -> list[str]:
    ids: list[str] = []
    preferred = tuple(preferred_skills)

    def _add(value: Any) -> None:
        if isinstance(value, str) and value.strip() and value.strip() not in ids:
            ids.append(value.strip())
        elif isinstance(value, dict):
            rid = value.get("result_id") or value.get("analysis_result_id")
            if isinstance(rid, str) and rid.strip() and rid.strip() not in ids:
                ids.append(rid.strip())

    def _binding_rank(key: str) -> tuple[int, int]:
        if key.startswith("latest_result_id:"):
            skill = key.split(":", 1)[1]
            if skill in preferred:
                return (0, preferred.index(skill))
            return (1, 0)
        return (2, 0)

    rows = list_project_context(db, project.id)
    row_values: list[tuple[str, Any]] = []
    for row in rows:
        key = str(getattr(row, "field_key", "") or "")
        raw = getattr(row, "value_json", None)
        value = raw.get("value") if isinstance(raw, dict) else raw
        row_values.append((key, value))
    # Prefer relevant skill bindings, then other explicit result bindings.
    for key, value in sorted(row_values, key=lambda item: _binding_rank(item[0])):
        if key.startswith("latest_result_id:") or key in (
            "latest_result_id",
            "last_result_id",
        ):
            _add(value)
        elif key.startswith("latest_result:"):
            _add(value)
        elif key in ("last_result_ids", "latest_result_ids"):
            if isinstance(value, dict):
                for item in value.values():
                    _add(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    _add(item)

    try:
        index_rows = ArtifactStore(store_root).list_results()
    except Exception:
        index_rows = []
    preferred_entries = [
        entry
        for entry in reversed(index_rows)
        if isinstance(entry, dict) and entry.get("skill_name") in preferred
    ]
    other_entries = [
        entry
        for entry in reversed(index_rows)
        if isinstance(entry, dict) and entry.get("skill_name") not in preferred
    ]
    for entry in preferred_entries + other_entries:
        _add(entry.get("result_id"))
    return ids


def _resolve_volcano_source(
    db: Session, project: Project, settings: Any, store_root: Path
) -> tuple[tuple[str, VisualizationDataRef] | None, str | None]:
    store = ArtifactStore(store_root)
    for result_id in _candidate_result_ids(db, project, store_root):
        try:
            result = store.load_result(result_id)
        except (FileNotFoundError, OSError, ValueError):
            continue
        result_project = getattr(result, "project_id", "") or ""
        if result_project and result_project != project.id:
            continue
        artifact = _pick_volcano_artifact(result)
        if artifact is None:
            continue
        path = Path(str(artifact.file_path))
        try:
            data = path.read_bytes()
        except OSError:
            continue
        content_hash = "sha256:" + hashlib.sha256(data).hexdigest()
        data_ref = VisualizationDataRef(
            artifact_id=artifact.artifact_id,
            content_hash=content_hash,
            name=artifact.name,
        )
        return (result.result_id, data_ref), None
    return None, "未找到已保存的差异分析结果或可用的结果表格，无法创建火山图。"


def _resolve_allowed_file(
    raw_path: Any, allowed_roots: Sequence[str]
) -> Path | None:
    if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
        return None
    try:
        candidate = Path(str(raw_path)).resolve()
    except OSError:
        return None
    for root in allowed_roots:
        try:
            root_path = Path(str(root)).resolve()
        except OSError:
            continue
        if candidate.is_relative_to(root_path):
            return candidate if candidate.is_file() else None
    return None


def _sha256_ref(path: Path) -> str | None:
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                hasher.update(chunk)
    except OSError:
        return None
    return "sha256:" + hasher.hexdigest()


def _artifact_matrix_columns_compatible(path: Path) -> bool:
    try:
        header, _rows = read_any_table(path, max_rows=1)
    except (TableIOError, OSError, ValueError):
        return False
    if len(header) < 3:
        return False
    normalized = [_norm_column(name) for name in header]
    if normalized[0] not in _GENE_COLUMNS:
        return False
    sample_columns = normalized[1:]
    if any(not name for name in sample_columns):
        return False
    return not any(
        name in _LOGFC_COLUMNS
        or name in _PADJ_COLUMNS
        or name in _DE_EXTRA_COLUMNS
        for name in sample_columns
    )


def _pca_artifact_priority(artifact: Any) -> int:
    name = str(getattr(artifact, "name", "") or "").strip().lower()
    if name == "normalized_matrix":
        return 0
    if any(token in name for token in ("matrix", "expression", "counts")):
        return 1
    kind = getattr(artifact, "artifact_type", None)
    kind_value = str(getattr(kind, "value", kind) or "").upper()
    if kind_value == "TABLE":
        return 2
    return 3


def _pick_pca_artifact(
    result: Any, allowed_roots: Sequence[str]
) -> tuple[Any, Path] | None:
    artifacts = list(getattr(result, "artifacts", None) or [])
    ordered = sorted(
        enumerate(artifacts),
        key=lambda pair: (_pca_artifact_priority(pair[1]), pair[0]),
    )
    for _index, artifact in ordered:
        path = _resolve_allowed_file(
            getattr(artifact, "file_path", None), allowed_roots
        )
        if path is None:
            continue
        if _artifact_matrix_columns_compatible(path):
            return artifact, path
    return None


def _pick_pca_input(
    result: Any, allowed_roots: Sequence[str]
) -> tuple[str, Path] | None:
    provenance = getattr(result, "provenance", None)
    if not isinstance(provenance, Mapping):
        return None
    input_paths = provenance.get("input_paths")
    if not isinstance(input_paths, Mapping):
        return None
    for key in _MATRIX_INPUT_KEYS:
        if key not in input_paths:
            continue
        path = _resolve_allowed_file(input_paths.get(key), allowed_roots)
        if path is None:
            continue
        return key, path
    return None


def _resolve_pca_source(
    db: Session,
    project: Project,
    store_root: Path,
    output_root: Path | None,
    roots: Sequence[str] | None,
) -> tuple[tuple[str, VisualizationDataRef] | None, str | None]:
    store = ArtifactStore(store_root)
    allowed = _project_allowed_roots(project, roots, store_root, output_root)
    for result_id in _candidate_result_ids(
        db,
        project,
        store_root,
        preferred_skills=("normalize_expression", "explore_data"),
    ):
        try:
            result = store.load_result(result_id)
        except (FileNotFoundError, OSError, ValueError):
            continue
        result_project = getattr(result, "project_id", "") or ""
        if result_project and result_project != project.id:
            continue
        picked_artifact = _pick_pca_artifact(result, allowed)
        if picked_artifact is not None:
            artifact, path = picked_artifact
            content_hash = _sha256_ref(path)
            if content_hash is None:
                continue
            data_ref = VisualizationDataRef(
                artifact_id=artifact.artifact_id,
                content_hash=content_hash,
                name=artifact.name,
            )
            return (result.result_id, data_ref), None
        picked_input = _pick_pca_input(result, allowed)
        if picked_input is not None:
            key, path = picked_input
            content_hash = _sha256_ref(path)
            if content_hash is None:
                continue
            data_ref = VisualizationDataRef(
                artifact_id=f"input:{key}",
                content_hash=content_hash,
                name=key,
            )
            return (result.result_id, data_ref), None
    return (
        None,
        "未找到可用的 PCA 矩阵来源（已保存的 normalized_matrix 结果表格或 counts 输入），"
        "无法创建 PCA 图。",
    )


def _enrichment_artifact_priority(artifact: Any) -> int:
    name = str(getattr(artifact, "name", "") or "").strip().lower()
    if name in {"enrichment_result", "enrichment_results", "enrichment_result_table"}:
        return 0
    if "enrichment" in name and "result" in name:
        return 1
    if "enrichment" in name:
        return 2
    kind = getattr(artifact, "artifact_type", None)
    kind_value = str(getattr(kind, "value", kind) or "").upper()
    if kind_value == "TABLE":
        return 3
    return 4


def _artifact_enrichment_columns_compatible(path: Path) -> bool:
    try:
        header, _rows = read_any_table(path, max_rows=1)
    except (TableIOError, OSError, ValueError):
        return False
    normalized = {_norm_column(name) for name in header}
    pathway = {_norm_column(alias) for alias in _ENRICHMENT_PATHWAY_ALIASES}
    gene_count = {_norm_column(alias) for alias in _ENRICHMENT_GENE_COUNT_ALIASES}
    fold = {_norm_column(alias) for alias in _ENRICHMENT_FOLD_ALIASES}
    padj = {_norm_column(alias) for alias in _ENRICHMENT_PADJ_ALIASES}
    return bool(
        normalized & pathway
        and normalized & gene_count
        and normalized & fold
        and normalized & padj
    )


def _pick_enrichment_artifact(
    result: Any, allowed_roots: Sequence[str]
) -> tuple[Any, Path] | None:
    artifacts = list(getattr(result, "artifacts", None) or [])
    ordered = sorted(
        enumerate(artifacts),
        key=lambda pair: (_enrichment_artifact_priority(pair[1]), pair[0]),
    )
    for _index, artifact in ordered:
        path = _resolve_allowed_file(
            getattr(artifact, "file_path", None), allowed_roots
        )
        if path is None:
            continue
        if _artifact_enrichment_columns_compatible(path):
            return artifact, path
    return None


def _resolve_enrichment_source(
    db: Session,
    project: Project,
    store_root: Path,
    output_root: Path | None,
    roots: Sequence[str] | None,
) -> tuple[tuple[str, VisualizationDataRef] | None, str | None]:
    store = ArtifactStore(store_root)
    allowed = _project_allowed_roots(project, roots, store_root, output_root)
    for result_id in _candidate_result_ids(
        db,
        project,
        store_root,
        preferred_skills=("enrichment_analysis",),
    ):
        try:
            result = store.load_result(result_id)
        except (FileNotFoundError, OSError, ValueError):
            continue
        result_project = getattr(result, "project_id", "") or ""
        if result_project and result_project != project.id:
            continue
        picked = _pick_enrichment_artifact(result, allowed)
        if picked is None:
            continue
        artifact, path = picked
        content_hash = _sha256_ref(path)
        if content_hash is None:
            continue
        data_ref = VisualizationDataRef(
            artifact_id=artifact.artifact_id,
            content_hash=content_hash,
            name=artifact.name,
        )
        return (result.result_id, data_ref), None
    return (
        None,
        "未找到已保存的富集分析结果或可用的 enrichment_result 表格，无法创建富集点图。",
    )


def ensure_initial_visualization_for_result(
    db: Session,
    project: Project,
    *,
    analysis_result_id: str | None,
    settings: Any,
    roots: Sequence[str] | None = None,
    chart_type: str = "volcano",
    user_request: str | None = None,
) -> dict[str, Any]:
    """Create the initial Volcano v1 for a saved result, never raising.

    Idempotent for an existing ``(analysis_result_id, chart_type)``
    visualization.  All failures are returned as ``{"ok": False, "error":
    ...}`` so the caller's differential-expression result is never failed by a
    visualization problem.  Pure Python: no R, SkillExecutor or subprocess.
    """
    chart = str(chart_type or "volcano").strip() or "volcano"
    base: dict[str, Any] = {
        "ok": False,
        "created": False,
        "chart_type": chart,
        "analysis_result_id": analysis_result_id,
    }
    try:
        if chart != "volcano":
            return {**base, "error": f"auto-create does not support chart_type={chart!r}"}
        if not isinstance(analysis_result_id, str) or not analysis_result_id.strip():
            return {**base, "error": "缺少 AnalysisResult id，无法创建可视化。"}
        project_id = project.id
        store_root, output_root = _project_paths(db, project, settings)
        if output_root is None:
            return {**base, "error": "未配置可用的输出目录，无法创建可视化。"}

        existing = versioning.list_visualizations(
            db,
            project_id=project_id,
            analysis_result_id=analysis_result_id,
            chart_type=chart,
        )
        if existing:
            viz = existing[-1]
            current = versioning.get_current_version(db, viz.id)
            return {
                **base,
                "ok": True,
                "created": False,
                "visualization_id": viz.id,
                "version_id": current.id,
                "version_number": current.version_number,
                "artifacts": _canonical_artifacts(viz, current, output_root),
            }

        store = ArtifactStore(store_root)
        try:
            result = store.load_result(analysis_result_id)
        except (FileNotFoundError, OSError, ValueError) as exc:
            return {**base, "error": f"无法加载 AnalysisResult {analysis_result_id}: {exc}"}
        result_project = getattr(result, "project_id", "") or ""
        if result_project and result_project != project_id:
            return {**base, "error": "AnalysisResult 不属于当前项目，无法创建可视化。"}
        artifact = _pick_volcano_artifact(result)
        if artifact is None:
            return {**base, "error": "未找到可用于火山图的结果表格。"}
        path = Path(str(artifact.file_path))
        try:
            data = path.read_bytes()
        except OSError as exc:
            return {**base, "error": f"无法读取结果表格: {exc}"}
        content_hash = "sha256:" + hashlib.sha256(data).hexdigest()
        data_ref = VisualizationDataRef(
            artifact_id=artifact.artifact_id,
            content_hash=content_hash,
            name=artifact.name,
        )
        allowed = _allowed_roots(roots, store_root, output_root)
        viz, version = create_visualization_from_result(
            db,
            project_id=project_id,
            store_root=store_root,
            output_root=output_root,
            chart_type="volcano",
            data_ref=data_ref,
            analysis_result_id=analysis_result_id,
            user_request=user_request or "差异分析完成后自动创建初始火山图",
            allowed_roots=allowed,
            lock_root=output_root,
        )
        viz = versioning.get_visualization(db, viz.id)
        _record_latest_visualization(db, project, viz, version, "AUTO_CREATE")
        db.commit()
        return {
            **base,
            "ok": True,
            "created": True,
            "visualization_id": viz.id,
            "version_id": version.id,
            "version_number": version.version_number,
            "artifacts": _canonical_artifacts(viz, version, output_root),
            "warning": None,
        }
    except Exception as exc:  # visualization must never fail the DE result
        logger.exception("auto visualization creation failed")
        try:
            db.rollback()
        except Exception:
            pass
        return {**base, "error": f"{type(exc).__name__}: {exc}"}


def _handle_create(
    db: Session,
    project: Project,
    *,
    content: str,
    chart_type: str | None,
    settings: Any,
    roots: Sequence[str] | None,
):
    chart = str(chart_type or "").strip()
    if chart not in {"volcano", "pca", "enrichment_dotplot"}:
        emit_progress("visualization", "创建图表", detail="暂不支持该图表类型")
        message = (
            f"当前暂不支持从已保存结果直接创建 {_chart_label(chart)} 图表，"
            "未创建任何可视化。"
        )
        return _terminal_result(
            db,
            project,
            message=message,
            operation="CREATE_VISUALIZATION",
            chart_type=chart or None,
        )

    store_root, output_root = _project_paths(db, project, settings)
    if output_root is None:
        return _terminal_result(
            db,
            project,
            message="未配置可用的输出目录，无法创建可视化。",
            operation="CREATE_VISUALIZATION",
            chart_type=chart,
        )
    allowed = _project_allowed_roots(project, roots, store_root, output_root)
    if chart == "volcano":
        emit_progress(
            "visualization", "创建火山图", detail="从已保存差异分析结果生成 v1"
        )
        source, error = _resolve_volcano_source(db, project, settings, store_root)
        display_name = "火山图"
        default_error = "未找到已保存的差异分析结果，无法创建火山图。"
    elif chart == "pca":
        emit_progress(
            "visualization",
            "创建 PCA 图",
            detail="从已保存结果解析矩阵与分组来源生成 v1",
        )
        source, error = _resolve_pca_source(
            db, project, store_root, output_root, roots
        )
        display_name = "PCA 图"
        default_error = "未找到可用的 PCA 矩阵来源，无法创建 PCA 图。"
    else:
        emit_progress(
            "visualization",
            "创建富集点图",
            detail="从已保存富集分析结果生成 v1",
        )
        source, error = _resolve_enrichment_source(
            db, project, store_root, output_root, roots
        )
        display_name = "富集点图"
        default_error = "未找到已保存的富集分析结果，无法创建富集点图。"
    if error or source is None:
        return _terminal_result(
            db,
            project,
            message=error or default_error,
            operation="CREATE_VISUALIZATION",
            chart_type=chart,
        )
    result_id, data_ref = source
    db.commit()
    try:
        viz, version = create_visualization_from_result(
            db,
            project_id=project.id,
            store_root=store_root,
            output_root=output_root,
            chart_type=chart,
            data_ref=data_ref,
            analysis_result_id=result_id,
            user_request=content,
            allowed_roots=allowed,
            lock_root=output_root,
        )
    except (VisualizationError, OSError) as exc:
        return _terminal_result(
            db,
            project,
            message=f"创建{display_name}失败：{exc}",
            operation="CREATE_VISUALIZATION",
            chart_type=chart,
        )
    viz = versioning.get_visualization(db, viz.id)
    if chart == "volcano":
        prefix = f"已创建火山图可视化 {viz.id}（v1），来源分析结果 {result_id}。"
    else:
        prefix = (
            f"已创建 {display_name} 可视化 {viz.id}（v1），"
            f"来源分析结果 {result_id}。"
        )
    return _success_result(
        db,
        project,
        visualization=viz,
        version=version,
        operation="CREATE_VISUALIZATION",
        message_prefix=prefix,
        output_root=output_root,
        update_latest=True,
        extra_execution={"source_result_id": result_id},
    )


# ---------------------------------------------------------------------------
# Executable updates / restore / list / export
# ---------------------------------------------------------------------------


def _apply_executable(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    content: str,
    intent: VisualizationIntent,
    settings: Any,
    roots: Sequence[str] | None,
):
    operation = intent.operation.value if intent.operation is not None else "UPDATE"
    emit_progress(
        "visualization",
        "更新图表",
        detail=f"{operation}（{target.chart_type}，仅更新可视化不重跑分析）",
    )
    store_root, output_root = _project_paths(db, project, settings)
    if output_root is None:
        return _terminal_result(
            db,
            project,
            message="未配置可用的输出目录，无法更新可视化。",
            operation=operation,
            visualization=target,
            chart_type=target.chart_type,
        )
    allowed = _allowed_roots(roots, store_root, output_root)
    db.commit()
    try:
        version = apply_visualization_intent(
            db,
            project_id=project.id,
            visualization_id=target.id,
            intent=intent,
            store_root=store_root,
            output_root=output_root,
            user_request=content,
            allowed_roots=allowed,
            lock_root=output_root,
        )
    except (VisualizationError, OSError) as exc:
        return _terminal_result(
            db,
            project,
            message=f"更新图表失败：{exc}",
            operation=operation,
            visualization=target,
            chart_type=target.chart_type,
        )
    viz = versioning.get_visualization(db, target.id)
    if operation == VisualizationOperation.STYLE_UPDATE.value:
        prefix = "已更新图表样式并生成新版本。"
    elif operation == VisualizationOperation.DISPLAY_FILTER.value:
        prefix = "已更新显示过滤（仅隐藏当前图表中的点，不修改分析结果）并生成新版本。"
    elif operation == VisualizationOperation.ANNOTATION_UPDATE.value:
        prefix = "已更新图表标注/参考线并生成新版本。"
    elif operation == VisualizationOperation.PLOT_TRANSFORM.value:
        prefix = "已更新图表变换并生成新版本。"
    else:
        prefix = "已更新图表并生成新版本。"
    return _success_result(
        db,
        project,
        visualization=viz,
        version=version,
        operation=operation,
        message_prefix=prefix,
        output_root=output_root,
        update_latest=True,
    )


# ---------------------------------------------------------------------------
# Legacy differential_expression style/highlight compatibility projection
# ---------------------------------------------------------------------------


def _legacy_de_run_context(
    db: Session, project: Project, target: Visualization
) -> dict[str, Any] | None:
    if target.chart_type != "volcano":
        return None
    run = get_project_value(db, project.id, "latest_run:differential_expression")
    if not isinstance(run, dict) or not str(run.get("run_id") or "").strip():
        return None
    latest_rid = get_project_value(
        db, project.id, "latest_result_id:differential_expression"
    )
    if (
        isinstance(latest_rid, str)
        and latest_rid.strip()
        and latest_rid.strip() != target.analysis_result_id
    ):
        return None
    return run


def _legacy_style_summary_from_spec(spec: Any) -> dict[str, Any]:
    style = spec.style
    label_size: Any = style.label_size
    try:
        label_size = (
            int(label_size)
            if float(label_size).is_integer()
            else float(label_size)
        )
    except (TypeError, ValueError):
        pass
    return {
        "theme": style.theme,
        "palette": style.palette or "npg",
        "background": style.background,
        "font_family": style.font_family,
        "font_size": int(style.font_size),
        "label_size": label_size,
        "label_rotation": bool(style.label_rotation),
        "show_grid": bool(style.show_grid),
        "width": float(style.figure_width),
        "height": float(style.figure_height),
        "dpi": int(style.dpi),
    }


def _spec_highlight_genes(spec: Any) -> list[str]:
    annotations = spec.annotations if isinstance(spec.annotations, dict) else {}
    raw = annotations.get("highlight_genes")
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for token in raw:
        text = str(token).strip() if isinstance(token, str) else ""
        if text and text not in out:
            out.append(text)
    return out


def _legacy_compat_plan(
    content: str, spec: Any, intent: VisualizationIntent | None
) -> dict[str, Any] | None:
    """Return a style/highlight compatibility plan for legacied DE turns."""
    if intent is None:
        return None
    if intent.control is not None or intent.operation in ANALYSIS_OPERATIONS:
        return None
    if intent.needs_clarification:
        if intent.clarification_question != _CLARIFICATION_MIXED:
            return None
        lowered = (content or "").lower()
        style_patch = _extract_style_patch(content or "", lowered, spec)
        annotation_patch = _extract_annotation_patch(content or "", lowered, spec)
        if (
            style_patch
            and annotation_patch
            and set(annotation_patch) <= {"annotations.highlight_genes"}
        ):
            return {
                "combined": True,
                "operation": "STYLE_UPDATE",
                "style_patch": style_patch,
                "annotation_patch": annotation_patch,
                "intent": None,
            }
        return None
    if intent.operation is VisualizationOperation.STYLE_UPDATE:
        patch = dict(intent.patch or {})
        if not patch:
            return None
        return {
            "combined": False,
            "operation": "STYLE_UPDATE",
            "style_patch": patch,
            "annotation_patch": {},
            "intent": intent,
        }
    if intent.operation is VisualizationOperation.ANNOTATION_UPDATE:
        patch = dict(intent.patch or {})
        if patch and set(patch) <= {"annotations.highlight_genes"}:
            return {
                "combined": False,
                "operation": "ANNOTATION_UPDATE",
                "style_patch": {},
                "annotation_patch": patch,
                "intent": intent,
            }
    return None


def _apply_combined_visualization_patches(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    current: VisualizationVersion,
    current_spec: Any,
    style_patch: dict[str, Any],
    annotation_patch: dict[str, Any],
    operation: str,
    content: str,
    store_root: Path,
    output_root: Path,
    allowed: Sequence[str],
) -> VisualizationVersion:
    """Apply a style+highlight patch as ONE immutable version (compat only)."""
    from bioa.visualization import publication
    from bioa.visualization import service as viz_service
    from bioa.visualization.errors import VisualizationDataIntegrityError
    from bioa.visualization.models import new_version_id
    from bioa.visualization.operations import apply_patch
    from bioa.visualization.registry import get_chart_registration

    new_spec = apply_patch(
        current_spec,
        style_patch,
        operation=VisualizationOperation.STYLE_UPDATE,
    )
    new_spec = apply_patch(
        new_spec,
        annotation_patch,
        operation=VisualizationOperation.ANNOTATION_UPDATE,
    )
    if new_spec.visualization_id != target.id:
        raise VisualizationError(
            f"patched spec visualization_id {new_spec.visualization_id!r} "
            f"does not match {target.id!r}"
        )
    validated = viz_service._load_source_artifact_for_visualization(
        db,
        project_id=project.id,
        visualization=target,
        data_ref=new_spec.data_ref,
        store_root=store_root,
        allowed_roots=allowed,
    )
    registration = get_chart_registration(new_spec.chart_type)
    issues = registration.adapter.validate(validated, new_spec)
    if issues:
        raise VisualizationDataIntegrityError(
            "source data is invalid for visualization: "
            + "; ".join(str(issue) for issue in issues)
        )
    data = registration.adapter.load(validated, new_spec)
    versions = versioning.list_versions(db, target.id)
    expected_next = max((v.version_number for v in versions), default=0) + 1
    version_id = new_version_id()
    staged = publication.render_to_staging(
        output_root=output_root,
        spec=new_spec,
        data=data,
        registration=registration,
        version_id=version_id,
        version_number=expected_next,
        parent_version_id=current.id,
        extra_metadata=viz_service._extra_metadata_for(
            new_spec,
            version_id=version_id,
            version_number=expected_next,
        ),
    )
    try:
        _viz, version = publication.publish_staged_version(
            db,
            staged=staged,
            project_id=None,
            operation=operation,
            user_request=content,
            expected_parent_version_id=current.id,
            expected_version_number=expected_next,
            lock_root=output_root,
        )
    finally:
        staged.cleanup_staging()
    return version


def _legacy_compat_task(
    db: Session, project: Project, task_id: Any
) -> Task | None:
    if not isinstance(task_id, str) or not task_id.strip():
        return None
    task = db.get(Task, task_id.strip())
    if task is None or task.project_id != project.id:
        return None
    return task


def _legacy_previous_compat_state(
    db: Session, version: VisualizationVersion
) -> tuple[str | None, str | None, int]:
    """Return (previous_artifact_id, previous_checksum, rerender_version)."""
    previous_id = version.parent_version_id
    previous_checksum: str | None = None
    rerender_version = 1
    if not previous_id:
        return previous_id, previous_checksum, rerender_version
    previous_artifact = db.get(Artifact, previous_id)
    if previous_artifact is not None:
        previous_checksum = previous_artifact.sha256
        previous_meta = (
            previous_artifact.meta_json
            if isinstance(previous_artifact.meta_json, dict)
            else {}
        )
        try:
            rerender_version = int(previous_meta.get("rerender_version") or 0) + 1
        except (TypeError, ValueError):
            rerender_version = 1
        return previous_id, previous_checksum, rerender_version
    # First compat update after the initial WP2 version: fall back to the
    # immutable parent version's canonical artifact digest (bare hex).
    previous_version = db.get(VisualizationVersion, previous_id)
    if previous_version is not None:
        refs = previous_version.output_artifact_refs_json or []
        if isinstance(refs, list):
            for ref in refs:
                if isinstance(ref, dict) and ref.get("sha256"):
                    raw = str(ref["sha256"])
                    previous_checksum = (
                        raw.split(":", 1)[1]
                        if raw.lower().startswith("sha256:")
                        else raw
                    )
                    break
    return previous_id, previous_checksum, rerender_version


def _legacy_file_digest(path: Path) -> tuple[str, int] | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest(), len(data)


def _write_legacy_metadata_sidecars(
    output_root: Path | None, payload: dict[str, Any]
) -> list[str]:
    warnings: list[str] = []
    if output_root is None:
        return warnings
    root = Path(output_root)
    if not root.is_dir():
        return warnings
    try:
        meta_text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    except (TypeError, ValueError) as exc:
        message = f"metadata sidecar serialization failed: {exc}"
        logger.warning(message)
        return [message]
    for meta_name in ("metadata.json", "metadata_differential_expression.json"):
        try:
            (root / meta_name).write_text(meta_text, encoding="utf-8")
        except OSError as exc:
            message = f"metadata sidecar write failed ({meta_name}): {exc}"
            logger.warning(message)
            warnings.append(message)
    return warnings


def _build_legacy_de_compat_result(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    version: VisualizationVersion,
    run_ctx: dict[str, Any],
    output_root: Path,
    operation: str,
    note: str | None = None,
):
    spec = versioning.version_spec(version)
    style_summary = _legacy_style_summary_from_spec(spec)
    highlight = _spec_highlight_genes(spec)
    result_id = target.analysis_result_id
    run_id = str(run_ctx.get("run_id") or "") or None
    raw_task_id = (
        run_ctx.get("task_id") if isinstance(run_ctx.get("task_id"), str) else None
    )
    task_row = _legacy_compat_task(db, project, raw_task_id)
    task_id = task_row.id if task_row is not None else None

    prev_summary = get_project_value(db, project.id, "summary:differential_expression")
    new_summary = dict(prev_summary) if isinstance(prev_summary, dict) else {}
    new_summary["style"] = style_summary
    if highlight:
        new_summary["highlight_genes"] = list(highlight)
    else:
        new_summary.pop("highlight_genes", None)

    prev_params = get_project_value(db, project.id, "params:differential_expression")
    new_params = dict(prev_params) if isinstance(prev_params, dict) else {}
    if not new_params and isinstance(run_ctx.get("params"), dict):
        new_params = dict(run_ctx["params"])
    new_params["style"] = {
        **style_summary,
        **({"highlight_genes": list(highlight)} if highlight else {}),
    }
    new_params["highlight_genes"] = ",".join(highlight)

    artifacts = _canonical_artifacts(target, version, output_root)
    previous_version_id, previous_checksum, rerender_version = (
        _legacy_previous_compat_state(db, version)
    )
    figure_paths = [
        str(item.get("path"))
        for item in artifacts
        if isinstance(item.get("path"), str) and item.get("path")
    ]
    canonical_path = figure_paths[0] if figure_paths else None
    digest = _legacy_file_digest(Path(canonical_path)) if canonical_path else None
    canonical_sha = digest[0] if digest is not None else None
    canonical_size = digest[1] if digest is not None else None
    try:
        from bioa.presentation.rerender import FIGURE_TITLES

        volcano_title = FIGURE_TITLES.get("volcano", "火山图")
    except Exception:
        volcano_title = "火山图"
    renderer_name = (
        (version.renderer_metadata_json or {}).get("renderer")
        if isinstance(version.renderer_metadata_json, dict)
        else None
    ) or "volcano"
    figures_meta = [
        {
            "artifact": "volcano",
            "file": Path(str(item.get("path") or "")).name,
            "format": item.get("format") or "svg",
            "bytes": item.get("size_bytes"),
            "renderer": renderer_name,
            "title": volcano_title,
        }
        for item in artifacts
    ]
    new_summary["figures"] = figures_meta
    lineage = [
        {
            "artifact": "volcano",
            "artifact_id": version.id,
            "previous_artifact_id": previous_version_id,
            "previous_checksum": previous_checksum,
            "parent_result_id": result_id,
            "source_result_id": result_id,
            "source_run_id": run_id,
            "rerender_version": rerender_version,
            "analysis_rerun": False,
            "sha256": canonical_sha,
            "path": canonical_path,
            "visualization_id": target.id,
            "version_id": version.id,
            "version_number": version.version_number,
        }
    ]

    _record_latest_visualization(db, project, target, version, operation)

    # Dual-write ONLY display fields; scientific summary fields and latest_run
    # stay untouched.
    upsert_project_field(
        db,
        project_id=project.id,
        key="summary:differential_expression",
        value=new_summary,
        status="file_verified",
        source="presentation",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="params:differential_expression",
        value=new_params,
        status="user_confirmed",
        source="presentation",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="param:style",
        value=new_params["style"],
        status="user_confirmed",
        source="presentation",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="param:highlight_genes",
        value=new_params["highlight_genes"],
        status="user_confirmed",
        source="presentation",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="latest_presentation:differential_expression",
        value={
            "task_id": task_id,
            "updated_at": _now_iso(),
            "analysis_rerun": False,
            "run_id": run_id,
            "result_id": result_id,
            "style": style_summary,
            "figures": artifacts,
        },
        status="file_verified",
        source="presentation",
    )
    existing_last = get_project_value(db, project.id, "last_skill")
    if existing_last in (None, "differential_expression"):
        upsert_project_field(
            db,
            project_id=project.id,
            key="last_summary",
            value=new_summary,
            status="file_verified",
            source="presentation",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="last_skill",
            value="differential_expression",
            status="file_verified",
            source="presentation",
        )
        if task_id:
            upsert_project_field(
                db,
                project_id=project.id,
                key="last_task_id",
                value=task_id,
                status="file_verified",
                source="presentation",
            )

    # --- Legacy compatibility DB dual-write -----------------------------
    # A valid Task row is required for Artifact/ProvenanceRecord foreign keys;
    # when the legacy run context has no existing task we skip DB rows without
    # failing the visualization turn.
    if task_id is not None and canonical_path and canonical_sha is not None:
        artifact_id = version.id
        artifact_meta = {
            "artifact": "volcano",
            "artifact_id": artifact_id,
            "skill": "differential_expression",
            "run_id": run_id,
            "rerendered": True,
            "analysis_rerun": False,
            "style": style_summary,
            "source_result_id": result_id,
            "source_run_id": run_id,
            "parent_result_id": result_id,
            "previous_artifact_id": previous_version_id,
            "previous_checksum": previous_checksum,
            "rerender_version": rerender_version,
            "lineage": lineage[0],
            "visualization_id": target.id,
            "version_id": version.id,
            "version_number": version.version_number,
        }
        existing_artifact = db.get(Artifact, artifact_id)
        if existing_artifact is None:
            db.add(
                Artifact(
                    id=artifact_id,
                    task_id=task_id,
                    kind="figure",
                    path=canonical_path,
                    sha256=canonical_sha,
                    size_bytes=canonical_size or 0,
                    meta_json=artifact_meta,
                )
            )
            db.flush()
        presentation_payload = {
            "task_id": task_id,
            "updated_at": _now_iso(),
            "analysis_rerun": False,
            "source_result_id": result_id,
            "source_run_id": run_id,
            "result_id": result_id,
            "run_id": run_id,
            "skill": "differential_expression",
            "style": style_summary,
            "figures": figure_paths,
            "artifact_ids": [artifact_id],
            "lineage": lineage,
            "parameters": new_params,
            "visualization_id": target.id,
            "version_id": version.id,
            "version_number": version.version_number,
        }
        existing_updates = (
            db.query(ProvenanceRecord)
            .filter_by(task_id=task_id, record_type="presentation_update")
            .all()
        )
        already_recorded = any(
            isinstance(record.payload_json, dict)
            and (
                record.payload_json.get("version_id") == version.id
                or version.id in (record.payload_json.get("artifact_ids") or [])
            )
            for record in existing_updates
        )
        if not already_recorded:
            db.add(
                ProvenanceRecord(
                    task_id=task_id,
                    record_type="presentation_update",
                    payload_json=presentation_payload,
                )
            )
            db.flush()
        upsert_project_field(
            db,
            project_id=project.id,
            key="latest_artifact:volcano",
            value={
                "artifact_id": artifact_id,
                "artifact": "volcano",
                "kind": "figure",
                "path": canonical_path,
                "sha256": canonical_sha,
                "task_id": task_id,
                "skill": "differential_expression",
                "visualization_id": target.id,
                "version_id": version.id,
                "version_number": version.version_number,
            },
            status="file_verified",
            source="presentation",
        )

    metadata_payload = {
        "format": "bioa.visual_metadata/v1",
        "style": style_summary,
        "figures": figures_meta,
        "highlight_genes": list(highlight),
        "analysis_summary": new_summary,
        "visualization_id": target.id,
        "version_id": version.id,
        "version_number": version.version_number,
        "analysis_rerun": False,
    }

    execution = {
        "ok": True,
        "task_id": task_id,
        "run_id": run_id,
        "skill": "differential_expression",
        "rerendered": True,
        "analysis_rerun": False,
        "analysis_rerun_not_performed": True,
        "result_id": result_id,
        "source_result_id": result_id,
        "source_run_id": run_id,
        "params": new_params,
        "summary": new_summary,
        "style": style_summary,
        "figures": figures_meta,
        "artifacts": artifacts,
        "artifact_ids": [version.id],
        "lineage": lineage,
        "visualization_id": target.id,
        "version_id": version.id,
        "version_number": version.version_number,
        "operation": operation,
        "chart_type": target.chart_type,
        "analysis_result_id": result_id,
    }
    payload = {
        "task_id": task_id,
        "skill": "differential_expression",
        "summary": new_summary,
        "artifacts": artifacts,
        "degraded": False,
        "rerendered": True,
        "analysis_rerun": False,
        "style": style_summary,
        "result_id": result_id,
        "source_result_id": result_id,
        "run_id": run_id,
        "source_run_id": run_id,
        "artifact_ids": [version.id],
        "lineage": lineage,
        "params": new_params,
        "visualization_id": target.id,
        "version_id": version.id,
        "version_number": version.version_number,
        "operation": operation,
        "chart_type": target.chart_type,
        "analysis_result_id": result_id,
    }

    style_txt = ", ".join(f"{k}={v}" for k, v in style_summary.items())
    lines = [
        "已基于现有分析结果更新图表，**未重新运行统计分析**（统计参数与结果表保持不变）。",
        f"- 技能：`differential_expression`"
        + (f"（沿用结果 `{result_id}`）" if result_id else ""),
        f"- 当前样式：{style_txt}",
    ]
    if highlight:
        lines.append("- 高亮基因：" + "、".join(highlight))
    lines.append("- 更新后的图表：")
    for item in artifacts:
        lines.append(
            f"  - {item.get('name') or item.get('artifact')}（`{item.get('artifact')}`）：`{item.get('path')}`"
        )
    lines.append(f"AnalysisResult: {result_id}")
    lines.append(f"Visualization: {target.id} v{version.version_number}")
    lines.append("说明：仅更新可视化展示，未重新运行分析（未重新运行差异分析）。")
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task_id,
        role="agent",
        message_type="result",
        content="\n".join(lines),
        payload=payload,
    )
    db.commit()
    sidecar_warnings = _write_legacy_metadata_sidecars(output_root, metadata_payload)
    if sidecar_warnings:
        execution["warnings"] = sidecar_warnings
    return _make_result(
        db,
        project,
        state="completed",
        intent="visualization",
        action="message",
        skill="differential_expression",
        task_id=task_id,
        assistant=assistant,
        artifacts=artifacts,
        execution=execution,
        degraded=False,
        note=note or f"legacy-compatible visualization {operation} {target.id} v{version.version_number}",
    )

def _maybe_handle_legacy_de_compat(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    content: str,
    intent: VisualizationIntent | None,
    spec: Any,
    settings: Any,
    roots: Sequence[str] | None,
):
    run_ctx = _legacy_de_run_context(db, project, target)
    if run_ctx is None:
        return None
    plan = _legacy_compat_plan(content, spec, intent)
    if plan is None:
        return None
    store_root, output_root = _project_paths(db, project, settings)
    if output_root is None:
        return None
    allowed = _allowed_roots(roots, store_root, output_root)
    current = versioning.get_current_version(db, target.id)
    operation = str(plan["operation"])
    # Pending session state (e.g. the just-added user message) must be
    # committed before the visualization repository opens its short write
    # transaction.
    db.commit()
    try:
        if plan["combined"]:
            version = _apply_combined_visualization_patches(
                db,
                project,
                target=target,
                current=current,
                current_spec=spec,
                style_patch=plan["style_patch"],
                annotation_patch=plan["annotation_patch"],
                operation=operation,
                content=content,
                store_root=store_root,
                output_root=output_root,
                allowed=allowed,
            )
        else:
            version = apply_visualization_intent(
                db,
                project_id=project.id,
                visualization_id=target.id,
                intent=plan["intent"],
                store_root=store_root,
                output_root=output_root,
                user_request=content,
                allowed_roots=allowed,
                lock_root=output_root,
            )
    except Exception as exc:
        logger.info("legacy DE visualization compatibility update failed: %s", exc)
        return None
    viz = versioning.get_visualization(db, target.id)
    return _build_legacy_de_compat_result(
        db,
        project,
        target=viz,
        version=version,
        run_ctx=run_ctx,
        output_root=output_root,
        operation=operation,
    )


def _should_defer_to_legacy_presentation(
    db: Session, project: Project, text: str
) -> bool:
    """Keep style/highlight turns on a legacy non-DE figure skill legacy."""
    if _VIZ_ID_RE.search(text or ""):
        return False
    last_skill = get_project_value(db, project.id, "last_skill")
    if not isinstance(last_skill, str) or not last_skill.strip():
        return False
    if last_skill == "differential_expression":
        return False
    try:
        from bioa.presentation.rerender import supports_presentation_update

        if not supports_presentation_update(last_skill):
            return False
    except Exception:
        return False
    markers = (
        f"latest_run:{last_skill}",
        f"summary:{last_skill}",
        f"latest_presentation:{last_skill}",
        f"latest_result_id:{last_skill}",
    )
    if not any(
        get_project_value(db, project.id, key) is not None for key in markers
    ):
        return False
    if _detect_chart_hint(text):
        return False
    try:
        all_viz = versioning.list_visualizations(db, project_id=project.id)
    except Exception:
        all_viz = []
    probe, _probe_chart = _probe_intent(
        text,
        [viz.chart_type for viz in all_viz] or ["volcano"],
        None,
    )
    if probe is None:
        return False
    if probe.control is not None or probe.operation in ANALYSIS_OPERATIONS:
        return False
    if probe.operation in (
        VisualizationOperation.STYLE_UPDATE,
        VisualizationOperation.ANNOTATION_UPDATE,
    ):
        return True
    if (
        probe.needs_clarification
        and probe.clarification_question == _CLARIFICATION_MIXED
    ):
        return True
    return False


def _branch_paths(versions: Sequence[VisualizationVersion]) -> list[str]:
    by_id = {version.id: version for version in versions}
    children: dict[str | None, list[VisualizationVersion]] = {}
    for version in versions:
        parent = (
            version.parent_version_id
            if version.parent_version_id in by_id
            else None
        )
        children.setdefault(parent, []).append(version)
    paths: list[str] = []

    def _walk(version: VisualizationVersion, chain: list[VisualizationVersion]) -> None:
        kids = children.get(version.id, [])
        if not kids:
            paths.append(" -> ".join(f"v{node.version_number}" for node in chain))
            return
        for child in kids:
            _walk(child, chain + [child])

    for root in children.get(None, []):
        _walk(root, [root])
    return paths


def _handle_list_versions(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    output_root: Path | None,
):
    emit_progress("visualization", "查看图表版本", detail=f"列出 {target.id} 的版本")
    current = versioning.get_current_version(db, target.id)
    versions = versioning.list_versions(db, target.id)
    by_id = {version.id: version for version in versions}
    lines = [f"可视化 {target.id}（{target.chart_type}）共有 {len(versions)} 个版本："]
    version_rows: list[dict[str, Any]] = []
    for version in versions:
        parent_label = "-"
        if version.parent_version_id:
            parent = by_id.get(version.parent_version_id)
            parent_label = (
                f"v{parent.version_number}"
                if parent is not None
                else str(version.parent_version_id)
            )
        marker = " [当前 current]" if version.id == current.id else ""
        created = (
            version.created_at.isoformat()
            if hasattr(version.created_at, "isoformat")
            else str(version.created_at)
        )
        lines.append(
            f"- v{version.version_number}{marker} | parent={parent_label} | "
            f"operation={version.operation} | time={created}"
        )
        version_rows.append(
            {
                "version_id": version.id,
                "version_number": version.version_number,
                "parent_version_id": version.parent_version_id,
                "operation": version.operation,
                "created_at": created,
                "is_current": version.id == current.id,
            }
        )
    branches = _branch_paths(versions)
    lines.append("分支 (branch): " + " ; ".join(branches))
    lines.append(f"当前版本: v{current.version_number}")
    lines.append(
        "提示：恢复旧版本不会删除历史；在旧版本上继续修改会从当前版本分叉。"
    )
    prefix = "\n".join(lines)
    return _success_result(
        db,
        project,
        visualization=target,
        version=current,
        operation="LIST_VERSIONS",
        message_prefix=prefix,
        output_root=output_root,
        artifacts=[],
        update_latest=False,
        extra_execution={"versions": version_rows},
    )


def _handle_restore(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    intent: VisualizationIntent,
    settings: Any,
    roots: Sequence[str] | None,
):
    emit_progress("visualization", "恢复图表版本", detail=f"恢复 {target.id} 的历史版本")
    current = versioning.get_current_version(db, target.id)
    args = dict(intent.control_args or {})
    selector: str | int | None = None
    if "version_number" in args:
        selector = int(args["version_number"])
    elif "version_id" in args:
        selector = str(args["version_id"])
    else:
        parent_id = current.parent_version_id
        if parent_id:
            parent = db.get(VisualizationVersion, parent_id)
            if parent is not None and parent.visualization_id == target.id:
                selector = parent.id
        if selector is None:
            lower = [
                version
                for version in versioning.list_versions(db, target.id)
                if version.version_number < current.version_number
            ]
            if lower:
                selector = max(lower, key=lambda version: version.version_number).id
        if selector is None:
            message = (
                f"当前可视化 {target.id}（v{current.version_number}）没有可恢复的上一版本，"
                "图表保持不变；未重新运行分析（未重新运行差异分析）。\n"
                f"AnalysisResult: {target.analysis_result_id}\n"
                f"Visualization: {target.id} v{current.version_number}"
            )
            return _terminal_result(
                db,
                project,
                message=message,
                operation="RESTORE_VERSION",
                state="completed",
                message_type="text",
                visualization=target,
                version=current,
                chart_type=target.chart_type,
            )

    store_root, output_root = _project_paths(db, project, settings)
    if output_root is None:
        return _terminal_result(
            db,
            project,
            message="未配置可用的输出目录，无法恢复可视化版本。",
            operation="RESTORE_VERSION",
            visualization=target,
            version=current,
            chart_type=target.chart_type,
        )
    allowed = _allowed_roots(roots, store_root, output_root)
    db.commit()
    try:
        version = restore_visualization_version(
            db,
            visualization_id=target.id,
            version_id_or_number=selector,
            store_root=store_root,
            output_root=output_root,
            allowed_roots=allowed,
            lock_root=output_root,
        )
    except (VisualizationError, OSError) as exc:
        return _terminal_result(
            db,
            project,
            message=f"恢复版本失败：{exc}",
            operation="RESTORE_VERSION",
            visualization=target,
            chart_type=target.chart_type,
        )
    viz = versioning.get_visualization(db, target.id)
    prefix = f"已恢复到 v{version.version_number}，未创建新版本。"
    return _success_result(
        db,
        project,
        visualization=viz,
        version=version,
        operation="RESTORE_VERSION",
        message_prefix=prefix,
        output_root=output_root,
        update_latest=True,
        extra_execution={"restored_version_id": version.id},
    )


def _handle_export(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    intent: VisualizationIntent,
    settings: Any,
    roots: Sequence[str] | None,
):
    fmt = str((intent.control_args or {}).get("format") or "svg").lower()
    emit_progress(
        "visualization",
        "导出图表",
        detail=f"导出 {target.id} 当前版本为 {fmt.upper()}",
    )
    store_root, output_root = _project_paths(db, project, settings)
    if output_root is None:
        return _terminal_result(
            db,
            project,
            message="未配置可用的输出目录，无法导出图表。",
            operation="EXPORT",
            visualization=target,
            chart_type=target.chart_type,
        )
    allowed = _allowed_roots(roots, store_root, output_root)
    out_dir = Path(output_root) / "visualizations_exports" / target.id
    db.commit()
    try:
        result = export_visualization(
            db,
            visualization_id=target.id,
            out_dir=out_dir,
            store_root=store_root,
            output_root=output_root,
            formats=(fmt,),
            allowed_roots=allowed,
            lock_root=output_root,
        )
    except (VisualizationError, OSError) as exc:
        return _terminal_result(
            db,
            project,
            message=f"导出图表失败：{exc}",
            operation="EXPORT",
            visualization=target,
            chart_type=target.chart_type,
        )
    viz = versioning.get_visualization(db, target.id)
    version = db.get(VisualizationVersion, result.version_id)
    if version is None:
        version = versioning.get_current_version(db, target.id)
    artifacts: list[dict[str, Any]] = []
    for fmt_name, raw_path in (result.formats or {}).items():
        path = Path(str(raw_path))
        sha: str | None = None
        size: int | None = None
        try:
            data = path.read_bytes()
            sha = "sha256:" + hashlib.sha256(data).hexdigest()
            size = len(data)
        except OSError:
            sha = None
            size = None
        artifacts.append(
            {
                "artifact": path.name,
                "name": path.name,
                "kind": "figure",
                "format": fmt_name,
                "path": str(path),
                "sha256": sha,
                "size_bytes": size,
                "visualization_id": viz.id,
                "version_id": version.id,
                "version_number": version.version_number,
                "analysis_result_id": viz.analysis_result_id,
                "exported": True,
            }
        )
    prefix = (
        f"已导出当前图表为 {fmt.upper()}（独立副本；版本记录、原始图表文件和"
        "分析结果均未改变）。"
    )
    return _success_result(
        db,
        project,
        visualization=viz,
        version=version,
        operation="EXPORT",
        message_prefix=prefix,
        output_root=output_root,
        artifacts=artifacts,
        update_latest=True,
        extra_execution={"export_format": fmt, "export_dir": str(out_dir)},
    )


# ---------------------------------------------------------------------------
# Pending clarification resolution
# ---------------------------------------------------------------------------


def _resolve_pending_threshold(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any],
    content: str,
    settings: Any,
    roots: Sequence[str] | None,
    has_pending_proposal: bool = False,
):
    target = _lookup_project_viz(
        db, project.id, pending.get("visualization_id")
    )
    if target is None:
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return _terminal_result(
            db,
            project,
            message="待澄清的可视化已不存在，已清除待处理状态。",
            operation="CLARIFICATION",
        )

    if (
        _CANCEL_RE.match(content or "")
        or is_cancel(content)
        or is_affirmative(content)
        or is_negative(content)
    ):
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return None
    if (
        _ANALYSIS_FOLLOWUP_RE.search(content or "")
        or _looks_like_analysis_request(content or "")
    ):
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return None
    if has_pending_proposal and not _THRESHOLD_ANSWER_CUE_RE.search(content or ""):
        # A pending analysis proposal is waiting: unrelated statements (e.g.
        # "padj 阈值改为 0.01" or new requests) belong to that flow.
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return None

    try:
        current = versioning.get_current_version(db, target.id)
        spec = versioning.version_spec(current)
    except (VisualizationError, OSError) as exc:
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return _terminal_result(
            db,
            project,
            message=f"无法读取当前可视化版本：{exc}",
            operation="CLARIFICATION",
            visualization=target,
            chart_type=target.chart_type,
        )
    original = str(pending.get("original_content") or "")
    combined = f"{content}\n{original}" if original else str(content)
    intent = _safe_parse(
        combined,
        chart_type=target.chart_type,
        current_spec=spec,
        target_visualization_id=target.id,
    )
    if intent is not None and intent.operation in ANALYSIS_OPERATIONS:
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return None
    if (
        intent is not None
        and intent.operation in EXECUTABLE_OPERATIONS
        and not intent.needs_clarification
    ):
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return _apply_executable(
            db,
            project,
            target=target,
            content=original or content,
            intent=intent,
            settings=settings,
            roots=roots,
        )

    if has_pending_proposal:
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return None

    attempts = int(pending.get("attempts") or 0) + 1
    if attempts <= 1:
        question = str(pending.get("question") or _CLARIFICATION_THRESHOLD)
        question = (
            question
            + "\n请直接回复“参考线”“只显示”或“重新计算”。"
        )
        updated = dict(pending)
        updated["attempts"] = attempts
        updated["question"] = question
        return _ask_question(
            db,
            project,
            question=question,
            pending_value=updated,
            visualization=target,
            operation="CLARIFICATION",
        )

    delete_project_field(db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY)
    db.commit()
    version = current
    return _terminal_result(
        db,
        project,
        message=(
            "仍无法判断你想如何调整显著性阈值，未修改图表；"
            "未重新运行分析（未重新运行差异分析）。"
            "可重新描述为“参考线”“只显示”或“重新计算”。\n"
            f"AnalysisResult: {target.analysis_result_id}\n"
            f"Visualization: {target.id} v{version.version_number}"
        ),
        operation="CLARIFICATION",
        state="completed",
        message_type="text",
        visualization=target,
        version=version,
        chart_type=target.chart_type,
    )


def _resolve_pending_generic(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any],
    content: str,
    settings: Any,
    roots: Sequence[str] | None,
    has_pending_proposal: bool = False,
):
    target = _lookup_project_viz(
        db, project.id, pending.get("visualization_id")
    )
    text = (content or "").strip()
    choose_style = bool(_MIXED_STYLE_SELECTOR_RE.match(text))
    choose_annotation = bool(_MIXED_ANNOTATION_SELECTOR_RE.match(text))
    if target is None or (not choose_style and not choose_annotation):
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        if target is None:
            return None if has_pending_proposal else _SENTINEL_FALLTHROUGH
        if (
            has_pending_proposal
            or is_affirmative(text)
            or is_negative(text)
            or is_cancel(text)
            or _looks_like_analysis_request(text)
            or _ANALYSIS_FOLLOWUP_RE.search(text)
        ):
            return None
        # Let a clean follow-up request (e.g. a single-purpose style edit) be
        # processed normally by the caller.
        return _SENTINEL_FALLTHROUGH

    try:
        current = versioning.get_current_version(db, target.id)
        spec = versioning.version_spec(current)
    except (VisualizationError, OSError) as exc:
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return _terminal_result(
            db,
            project,
            message=f"无法读取当前可视化版本：{exc}",
            operation="CLARIFICATION",
            visualization=target,
            chart_type=target.chart_type,
        )

    original = str(pending.get("original_content") or "")
    lowered = original.lower()
    if choose_style:
        patch = _extract_style_patch(original, lowered, spec)
        operation = VisualizationOperation.STYLE_UPDATE
    else:
        patch = _extract_annotation_patch(original, lowered, spec)
        operation = VisualizationOperation.ANNOTATION_UPDATE
    delete_project_field(db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY)
    db.commit()
    if not patch:
        return _terminal_result(
            db,
            project,
            message=(
                "原请求中没有可应用的"
                + ("样式" if choose_style else "标注")
                + "修改，未修改图表；未重新运行分析（未重新运行差异分析）。\n"
                f"AnalysisResult: {target.analysis_result_id}\n"
                f"Visualization: {target.id} v{current.version_number}"
            ),
            operation="CLARIFICATION",
            state="completed",
            message_type="text",
            visualization=target,
            version=current,
            chart_type=target.chart_type,
        )
    try:
        intent = validate_intent(
            VisualizationIntent(
                operation=operation,
                patch=patch,
                target_visualization_id=target.id,
                raw_user_request=original,
            ),
            chart_type=target.chart_type,
        )
    except (VisualizationError, ValueError) as exc:
        return _terminal_result(
            db,
            project,
            message=f"无法应用选择的修改：{exc}",
            operation="CLARIFICATION",
            visualization=target,
            version=current,
            chart_type=target.chart_type,
        )
    return _apply_executable(
        db,
        project,
        target=target,
        content=original or text,
        intent=intent,
        settings=settings,
        roots=roots,
    )


def _resolve_pending_target(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any],
    content: str,
    settings: Any,
    roots: Sequence[str] | None,
):
    candidate_ids = [
        str(cid)
        for cid in (pending.get("candidate_ids") or [])
        if isinstance(cid, str)
    ]
    target: Visualization | None = None
    match = _VIZ_ID_RE.search(content or "")
    if match is not None and match.group(0) in candidate_ids:
        target = _lookup_project_viz(db, project.id, match.group(0))
    if target is None:
        stripped = (content or "").strip()
        if stripped.isdigit():
            index = int(stripped) - 1
            if 0 <= index < len(candidate_ids):
                target = _lookup_project_viz(db, project.id, candidate_ids[index])
    if target is None:
        delete_project_field(
            db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
        )
        db.commit()
        return _SENTINEL_FALLTHROUGH
    delete_project_field(db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY)
    db.commit()
    original = str(pending.get("original_content") or content)
    return _handle_target_request(
        db,
        project,
        target=target,
        content=original,
        settings=settings,
        roots=roots,
    )


# ---------------------------------------------------------------------------
# Target-specific dispatch
# ---------------------------------------------------------------------------


def _handle_target_request(
    db: Session,
    project: Project,
    *,
    target: Visualization,
    content: str,
    settings: Any,
    roots: Sequence[str] | None,
    memory_ctx: dict[str, Any] | None = None,
):
    try:
        current = versioning.get_current_version(db, target.id)
        spec = versioning.version_spec(current)
    except (VisualizationError, OSError) as exc:
        return _terminal_result(
            db,
            project,
            message=f"无法读取可视化 {target.id} 的当前版本：{exc}",
            operation="UPDATE",
            visualization=target,
            chart_type=target.chart_type,
        )
    try:
        intent = parse_visualization_intent(
            content,
            chart_type=target.chart_type,
            current_spec=spec,
            target_visualization_id=target.id,
        )
    except (VisualizationError, ValueError) as exc:
        return _terminal_result(
            db,
            project,
            message=(
                f"当前图表（{_chart_label(target.chart_type)}）不支持该修改：{exc}"
            ),
            operation="UPDATE",
            visualization=target,
            version=current,
            chart_type=target.chart_type,
        )

    if intent.operation in ANALYSIS_OPERATIONS:
        return None
    compat = _maybe_handle_legacy_de_compat(
        db,
        project,
        target=target,
        content=content,
        intent=intent,
        spec=spec,
        settings=settings,
        roots=roots,
    )
    if compat is not None:
        return compat
    if intent.control is VisualizationControl.CREATE_VISUALIZATION:
        return _handle_create(
            db,
            project,
            content=content,
            chart_type=intent.target_chart_type,
            settings=settings,
            roots=roots,
        )
    if intent.control is VisualizationControl.LIST_VERSIONS:
        store_root, output_root = _project_paths(db, project, settings)
        return _handle_list_versions(
            db, project, target=target, output_root=output_root
        )
    if intent.control is VisualizationControl.RESTORE_VERSION:
        return _handle_restore(
            db,
            project,
            target=target,
            intent=intent,
            settings=settings,
            roots=roots,
        )
    if intent.control is VisualizationControl.EXPORT:
        return _handle_export(
            db,
            project,
            target=target,
            intent=intent,
            settings=settings,
            roots=roots,
        )
    if intent.operation is VisualizationOperation.CHART_TYPE_CHANGE:
        return _terminal_result(
            db,
            project,
            message=(
                f"暂不支持原位切换图表类型（目标 {_chart_label(intent.target_chart_type)}），"
                "未修改图表；请创建新的可视化图表。"
            ),
            operation="CHART_TYPE_CHANGE",
            visualization=target,
            version=current,
            chart_type=target.chart_type,
        )
    if (
        intent.operation in EXECUTABLE_OPERATIONS
        and not intent.needs_clarification
    ):
        return _apply_executable(
            db,
            project,
            target=target,
            content=content,
            intent=intent,
            settings=settings,
            roots=roots,
        )
    if intent.needs_clarification:
        question = str(intent.clarification_question or "")
        if question == _CLARIFICATION_THRESHOLD:
            if _looks_like_analysis_request(content):
                return None
            pending = _pending_value(
                kind="threshold",
                visualization=target,
                original_content=content,
                question=question,
                attempts=0,
            )
            return _ask_question(
                db,
                project,
                question=question,
                pending_value=pending,
                visualization=target,
                operation="CLARIFICATION",
                extra_execution={"version_number": current.version_number},
            )
        if question == _CLARIFICATION_MIXED:
            pending = _pending_value(
                kind="generic",
                visualization=target,
                original_content=content,
                question=question,
                attempts=0,
            )
            question = (
                question
                + "\n请回复“样式”或“标注”应用其中一类修改，或拆分为单独的一条请求。"
            )
            return _ask_question(
                db,
                project,
                question=question,
                pending_value=pending,
                visualization=target,
                operation="CLARIFICATION",
            )
        if question == _CLARIFICATION_UNKNOWN:
            return None
        return None
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def try_handle_visualization_turn(
    db: Session,
    project: Project,
    *,
    content: str | None,
    action: str,
    attachments: dict[str, str] | None,
    settings: Any,
    roots: Sequence[str] | None = None,
    memory_ctx: dict[str, Any] | None = None,
    pending: dict[str, Any] | None = None,
):
    """Handle one conversational visualization turn or return ``None``.

    ``None`` means the message belongs to the existing analysis/proposal flow
    and must be processed unchanged.
    """
    if action != "message":
        return None
    text = (content or "").strip()
    if not text or attachments:
        return None

    has_pending_proposal = isinstance(pending, dict) and bool(pending)

    # --- pending clarification from the previous visualization turn ------
    pending_viz = get_project_value(
        db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
    )
    if isinstance(pending_viz, dict):
        kind = pending_viz.get("kind")
        if kind == "threshold":
            return _resolve_pending_threshold(
                db,
                project,
                pending=pending_viz,
                content=text,
                settings=settings,
                roots=roots,
                has_pending_proposal=has_pending_proposal,
            )
        if kind == "target":
            outcome = _resolve_pending_target(
                db,
                project,
                pending=pending_viz,
                content=text,
                settings=settings,
                roots=roots,
            )
            if outcome is not _SENTINEL_FALLTHROUGH:
                return outcome
        elif kind == "generic":
            outcome = _resolve_pending_generic(
                db,
                project,
                pending=pending_viz,
                content=text,
                settings=settings,
                roots=roots,
                has_pending_proposal=has_pending_proposal,
            )
            if outcome is not _SENTINEL_FALLTHROUGH:
                return outcome
        else:
            delete_project_field(
                db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY
            )
            db.commit()

    # An existing pending analysis proposal owns confirm/modify/new-analysis
    # turns unless the user was answering a visualization clarification above.
    if has_pending_proposal:
        return None

    # Style/highlight turns after a non-DE legacy figure skill (e.g.
    # visualize_de) remain on the legacy presentation-render path.
    if _should_defer_to_legacy_presentation(db, project, text):
        return None

    # --- explicit visualization id ---------------------------------------
    match = _VIZ_ID_RE.search(text)
    if match is not None:
        viz_id = match.group(0)
        viz = _lookup_project_viz(db, project.id, viz_id)
        if viz is None:
            return _terminal_result(
                db,
                project,
                message=f"未找到可视化 {viz_id}（或它不属于当前项目）。",
                operation="TARGET",
                chart_type=None,
            )
        hint = _detect_chart_hint(text)
        if hint and hint != viz.chart_type:
            return _terminal_result(
                db,
                project,
                message=(
                    f"图表类型不匹配：可视化 {viz.id} 是 {_chart_label(viz.chart_type)} 图表，"
                    f"而不是 {_chart_label(hint)}。"
                ),
                operation="TARGET",
                visualization=viz,
                chart_type=viz.chart_type,
            )
        return _handle_target_request(
            db,
            project,
            target=viz,
            content=text,
            settings=settings,
            roots=roots,
            memory_ctx=memory_ctx,
        )

    # --- probe the request without a target first ------------------------
    chart_hint = _detect_chart_hint(text)
    all_viz = versioning.list_visualizations(db, project_id=project.id)
    probe_pool = (
        [viz for viz in all_viz if viz.chart_type == chart_hint]
        if chart_hint
        else all_viz
    )
    probe, probe_chart = _probe_intent(
        text,
        [viz.chart_type for viz in probe_pool] or ([chart_hint] if chart_hint else []),
        chart_hint,
    )
    if probe is not None and probe.operation in ANALYSIS_OPERATIONS:
        return None
    if _looks_like_analysis_request(text) and (
        probe is None or probe.control is None
    ):
        return None
    if (
        probe is not None
        and probe.control is VisualizationControl.CREATE_VISUALIZATION
    ):
        return _handle_create(
            db,
            project,
            content=text,
            chart_type=probe.target_chart_type,
            settings=settings,
            roots=roots,
        )
    if not all_viz:
        return None
    if probe is not None and probe.operation is VisualizationOperation.CHART_TYPE_CHANGE:
        return _terminal_result(
            db,
            project,
            message=(
                f"暂不支持原位切换图表类型（目标 {_chart_label(probe.target_chart_type)}），"
                "未修改图表；请创建新的可视化图表。"
            ),
            operation="CHART_TYPE_CHANGE",
            chart_type=probe.target_chart_type,
        )

    pool = probe_pool if chart_hint else list(all_viz)
    if chart_hint and not pool:
        if _is_viz_request_intent(probe) or _looks_like_visualization_text(text):
            available = ", ".join(
                f"{viz.id}({viz.chart_type})" for viz in all_viz
            )
            return _terminal_result(
                db,
                project,
                message=(
                    f"当前项目没有 {_chart_label(chart_hint)} 类型的可视化图表"
                    f"（现有：{available}）。"
                ),
                operation="TARGET",
                chart_type=chart_hint,
            )
        return None

    target, ambiguous = _resolve_target(db, project, pool)
    if ambiguous:
        if not _is_viz_request_intent(probe):
            alt, alt_chart = _probe_intent(
                text,
                [viz.chart_type for viz in ambiguous],
                None,
            )
            if _is_viz_request_intent(alt):
                probe, probe_chart = alt, alt_chart
            else:
                return None
        if probe is not None and probe.operation in ANALYSIS_OPERATIONS:
            return None
        if (
            probe is not None
            and probe.control is VisualizationControl.CREATE_VISUALIZATION
        ):
            return _handle_create(
                db,
                project,
                content=text,
                chart_type=probe.target_chart_type,
                settings=settings,
                roots=roots,
            )
        lines = [
            "项目中有多个可视化图表，请说明要操作哪一个？",
        ]
        for idx, item in enumerate(ambiguous, start=1):
            lines.append(f"{idx}. {item.id}（{item.chart_type}）")
        lines.append("请回复可视化 id（例如 viz-...）或编号。")
        question = "\n".join(lines)
        pending_value = _pending_value(
            kind="target",
            visualization=None,
            original_content=text,
            question=question,
            candidate_ids=[item.id for item in ambiguous],
        )
        return _ask_question(
            db,
            project,
            question=question,
            pending_value=pending_value,
            operation="CLARIFICATION",
            extra_execution={"candidates": [item.id for item in ambiguous]},
        )
    if target is None:
        return None
    return _handle_target_request(
        db,
        project,
        target=target,
        content=text,
        settings=settings,
        roots=roots,
        memory_ctx=memory_ctx,
    )


def _looks_like_visualization_text(text: str) -> bool:
    return bool(_VISUALIZATION_TEXT_RE.search(text or ""))


def _looks_like_analysis_request(text: str) -> bool:
    return bool(_ANALYSIS_REQUEST_RE.search(text or ""))


def requests_visualization_control(
    db: Session, project_id: str, content: str | None
) -> bool:
    """True for visualization control/update turns when the project has WP2 charts.

    Used by project_chat's terminal-image branch so phrases such as
    "查看图表历史", "把富集点图只显示前 2 个通路" or chart-targeted updates
    reach the visualization flow when an actual visualization exists, without
    changing behavior for legacy projects or plain "show me the figure" turns.
    """
    text = (content or "").strip()
    if not text:
        return False
    try:
        all_viz = versioning.list_visualizations(db, project_id=project_id)
    except Exception:
        return False
    control_types = (
        VisualizationControl.LIST_VERSIONS,
        VisualizationControl.RESTORE_VERSION,
        VisualizationControl.EXPORT,
    )
    try:
        intent = parse_visualization_intent(text, chart_type="volcano")
    except (VisualizationError, ValueError):
        intent = None
    if intent is not None and intent.control in control_types:
        return bool(all_viz)
    if not all_viz:
        return False
    chart_hint = _detect_chart_hint(text)
    if chart_hint is None and not _VIZ_ID_RE.search(text):
        # Plain/mixed image-view turns (e.g. "显示结果图，字体大一点") must
        # stay on the terminal-image path unless they carry a chart hint or an
        # explicit visualization id.
        return False
    probe, _chart_type = _probe_intent(
        text, [viz.chart_type for viz in all_viz], chart_hint
    )
    if probe is None:
        return False
    if probe.control in (
        VisualizationControl.LIST_VERSIONS,
        VisualizationControl.RESTORE_VERSION,
        VisualizationControl.EXPORT,
        VisualizationControl.CREATE_VISUALIZATION,
    ):
        return True
    return (
        probe.operation in EXECUTABLE_OPERATIONS and not probe.needs_clarification
    )
