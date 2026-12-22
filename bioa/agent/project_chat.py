"""Project-level conversational orchestrator: continuous analysis with context.

Flow per user turn:
  load durable memory + pending proposal + discovered files + artifact catalog
  -> interpret intent (LLM with rule fallback)
  -> answer question / cancel / plan analysis
  -> for analysis: create or reuse a Task, populate ScientificContext with
     current + inherited project context, compute readiness and propose
  -> on explicit confirmation: execute predefined skill script via shared
     execution service, persist artifacts/provenance, update project memory,
     interpret results (LLM with template fallback).
"""

from __future__ import annotations

import csv
import json
import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.orm import Session

from bioa.agent.context import (
    build_proposal,
    compute_readiness,
    get_context_map,
    list_context,
    required_keys,
    upsert_field,
)
from bioa.agent.extract import FieldPatch
from bioa.agent.interpret import (
    deterministic_answer,
    format_summary_warnings,
    interpret_result,
)
from bioa.agent.llm import DisabledProvider, LLMProvider
from bioa.agent.memory import (
    add_project_message,
    artifact_catalog,
    clear_pending_proposal,
    delete_project_field,
    get_project_value,
    list_project_artifacts,
    list_project_messages,
    list_project_context,
    memory_snapshot,
    pending_proposal,
    record_run_artifacts_in_memory,
    resolve_artifact_reference,
    update_memory_after_run,
    upsert_project_field,
)
from bioa.data.interview import DataInterviewer

from bioa.agent.dataset_flow import (
    build_dataset_flow,
    format_question as format_data_question,
    parse_method_compat_answer,
    parse_scale_answer,
)
from bioa.agent.interview import (
    is_affirmative,
    is_cancel,
    is_negative,
    next_question,
    starts_with_affirmative,
)
from bioa.agent.planner import match_inputs_with_llm, plan_with_llm
from bioa.agent.rules import (
    ProjectExtraction,
    requests_file_inspection,
    rule_project_extraction,
)
from bioa.agent.style import (
    is_clutter_request,
    merge_highlight_genes,
    merge_style,
    parse_style_text,
)
from bioa.core.config import Settings
from bioa.core.workflow import (
    WorkflowEngine,
    WorkflowPlan,
    build_workflow_plan,
)
from bioa.db.models import Artifact, Project, ProjectMessage, ProvenanceRecord, Task
from bioa.execution.discovery import (
    describe_file,
    discover_project_files,
    find_mentioned_file,
    match_inputs_from_files,
    scan_project_files,
)
from bioa.execution.adapters import sha256_file
from bioa.execution.file_preview import format_file_preview, preview_file
from bioa.execution.geo_metadata import (
    derive_group_table,
    parse_series_matrix,
)
from bioa.execution.paths import (
    PathNotAllowedError,
    combined_roots,
    ensure_allowed_files,
    path_is_allowed,
)
from bioa.execution.preflight import (
    describe_group_candidates,
    prepare_input_adaptation,
    profile_input,
    validate_contrast_against_group,
)
from bioa.execution.runner import ExecutionError
from bioa.execution.env_manager import EnvManager
from bioa.execution.r_packages import (
    PackageInstallReport,
    detect_r_package_request,
    extract_missing_r_packages,
    format_install_report,
    install_r_packages,
    package_status,
    rscript_path,
)
from bioa.execution.r_runtime import (
    detect_r_runtime_request,
    reason_r_missing_message,
)
from bioa.execution.service import (
    ExecutionOutcome,
    execute_and_record,
    migrate_project_outputs,
)
from bioa.execution.workspace import resolve_project_output_root
from bioa.skills.contract import (
    ParamSpec,
    SkillContract,
    SkillContractError,
    check_param_value,
    path_matches_input_spec,
)
from bioa.skills.registry import SkillRegistry, discover

logger = logging.getLogger("bioa.project_chat")

VALID_ACTIONS = ("message", "confirm", "cancel")
_TERMINAL_STATES = {"completed", "failed", "cancelled", "blocked"}

_DATA_ROOT_QUESTION = (
    "请提供数据存储目录的绝对路径（数据所在目录，目录中应包含 counts/group 等项目数据文件）。"
)
_PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/])(?:~|/)[^\s,;'\"()\[\]{}<>，。、；：！？\u4e00-\u9fff]+"
)
_DATA_FILE_SUFFIXES = {".csv", ".tsv", ".txt", ".gmt", ".rds", ".h5ad", ".xlsx"}
_DATA_FILE_GZ_SUFFIXES = (".csv.gz", ".tsv.gz", ".txt.gz", ".gmt.gz")


def _looks_like_data_file(path: Path) -> bool:
    name = path.name.lower()
    return (
        path.suffix.lower() in _DATA_FILE_SUFFIXES
        or name.endswith(_DATA_FILE_GZ_SUFFIXES)
    )
_DATA_ROOT_FILLER_WORDS = (
    "我的", "数据", "存放", "存储", "目录", "路径", "文件夹", "放在", "位于",
    "改到", "改为", "换成", "更新为", "确认", "使用", "请用", "请", "以上",
    "好的", "在", "是", "为", "的", "吧", "呢", "了", "一下", "，", ",",
    "。", ".", ":", "：", ";", "；", "!", "！", "?", "？", "'", '"',
    "“", "”", "‘", "’", "(", ")", "（", "）", "[", "]", "【", "】",
)


@dataclass(frozen=True)
class DataRootCandidate:
    raw: str
    resolved: str
    is_dir: bool


def _find_data_root_candidate(content: str | None) -> DataRootCandidate | None:
    text = content or ""
    invalid: DataRootCandidate | None = None
    for match in _PATH_TOKEN_RE.finditer(text):
        raw = match.group(0).strip().rstrip(".,;:)]}>，。；：！？）】")
        raw = re.sub(r"[\x00-\x1f\x7f]", "", raw)
        if not raw or "://" in raw:
            continue
        try:
            path = Path(raw).expanduser()
            resolved = str(path.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if path.is_file():
            # A user-supplied data file path implies its containing directory
            # is the data storage directory (e.g. an existing DE result table).
            if _looks_like_data_file(path):
                return DataRootCandidate(
                    raw=raw,
                    resolved=str(path.parent.resolve()),
                    is_dir=True,
                )
            continue
        if path.is_dir():
            return DataRootCandidate(raw=raw, resolved=resolved, is_dir=True)
        if _looks_like_data_file(path):
            continue
        if invalid is None:
            invalid = DataRootCandidate(raw=raw, resolved=resolved, is_dir=False)
    return invalid


def _is_data_root_only_message(content: str | None, raw_token: str) -> bool:
    rest = content or ""
    rest = rest.replace(raw_token, "")
    changed = True
    while changed:
        changed = False
        for word in _DATA_ROOT_FILLER_WORDS:
            if word and word in rest:
                rest = rest.replace(word, "")
                changed = True
    return not rest.strip(" \t\r\n.,;:!?，。；：！？'\"“”‘’()（）[]【】")


def _has_valid_data_root(project: Project) -> bool:
    return bool(project.data_root) and Path(project.data_root).expanduser().is_dir()


def _inputs_satisfied(contract: SkillContract, ctx_map: dict[str, Any]) -> bool:
    """True when every required input already has a usable task/project value."""
    for key, spec in contract.inputs.items():
        if not spec.required:
            continue
        row = ctx_map.get(key)
        if row is None:
            return False
        if row.status not in ("user_confirmed", "file_verified", "agent_inferred"):
            return False
        if not (row.value_json or {}).get("value"):
            return False
    return True


def _activate_data_root(
    db: Session, project: Project, resolved: str, source: str = "user_text"
) -> str:
    normalized = str(Path(resolved).expanduser().resolve())
    project.data_root = normalized
    upsert_project_field(
        db,
        project_id=project.id,
        key="data_root",
        value=normalized,
        status="user_confirmed",
        source=source,
        evidence=normalized,
    )
    db.flush()
    return normalized


@dataclass
class ProjectChatResult:
    project_id: str
    state: str
    intent: str
    action: str
    skill: str | None
    task_id: str | None
    assistant: ProjectMessage
    missing_fields: list[str] = field(default_factory=list)
    question: str | None = None
    proposal: dict[str, Any] | None = None
    context: list = field(default_factory=list)
    outcome: ExecutionOutcome | None = None
    execution: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    note: str | None = None


def _join_notes(*notes: str | None) -> str | None:
    items = [note for note in notes if note]
    return "; ".join(items) if items else None


def _param_ok(spec: ParamSpec, value: Any) -> bool:
    try:
        check_param_value(spec, value)
    except SkillContractError:
        return False
    return True


def _trusted_artifact_map(db: Session, project_id: str) -> tuple[set[str], dict[str, str]]:
    paths: set[str] = set()
    by_path: dict[str, str] = {}
    for artifact in list_project_artifacts(db, project_id):
        if artifact.kind == "log" or not artifact.path:
            continue
        paths.add(artifact.path)
        by_path[artifact.path] = artifact.id
        # Project-owned artifact directories (e.g. a multiple-output directory
        # such as outputs/tcga_download/expression_files/) are trusted as a
        # whole for downstream directory inputs.
        parent = Path(artifact.path).parent
        if parent != Path(artifact.path):
            paths.add(str(parent))
    return paths, by_path


def _augment_files_with_artifacts(
    files: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Expose tabular project artifacts (e.g. downloaded GEO files) to matching."""
    seen = {str(Path(f["path"]).resolve()) for f in files if f.get("path")}
    out = list(files)
    for artifact_name, entry in artifacts.items():
        raw_path = entry.get("path")
        if not raw_path:
            continue
        path = Path(str(raw_path))
        resolved = str(path.resolve())
        if resolved in seen:
            continue
        desc = describe_file(path, rel_path=artifact_name, name=path.name)
        if desc is None:
            continue
        desc["artifact"] = artifact_name
        out.append(desc)
        seen.add(resolved)
    return out


def _derive_group_from_series_matrix(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    files: list[dict[str, Any]],
    user_content: str | None,
    settings: Settings,
    notes: list[str],
) -> None:
    """Derive a sample/group table when a GEO series matrix provides metadata.

    Only triggers when ``group`` is a contract input and there is a series
    matrix candidate plus an existing counts input.  The grouping field is
    chosen from an explicit field name in the user's message or from the
    contrast group labels; otherwise the skill interview asks the user.
    """
    group_spec = contract.inputs.get("group")
    if group_spec is None:
        return
    ctx_map = get_context_map(db, task.id)
    counts_row = ctx_map.get("counts")
    counts_path = (
        (counts_row.value_json or {}).get("value") if counts_row is not None else None
    )
    if not isinstance(counts_path, str) or not Path(counts_path).is_file():
        return

    group_row = ctx_map.get("group")
    group_path = (
        (group_row.value_json or {}).get("value") if group_row is not None else None
    )
    if isinstance(group_path, str) and Path(group_path).is_file():
        prof = profile_input(group_path, group_spec)
        if prof.get("status") != "blocked":
            return
        notes.append(
            f"discarded incompatible group input {Path(group_path).name}: "
            + "; ".join(
                str(i.get("message")) for i in prof.get("issues", [])[:2]
                if i.get("severity") == "block"
            )
        )

    series_candidates = [
        f for f in files
        if f.get("path")
        and (
            f.get("role") == "series_matrix"
            or "series_matrix" in str(f.get("name", "")).lower()
        )
    ]
    if not series_candidates:
        return
    contrast_row = ctx_map.get("contrast")
    contrast = (
        (contrast_row.value_json or {}).get("value")
        if contrast_row is not None else None
    )
    if not isinstance(contrast, str):
        contrast = None

    out_path = (
        Path(settings.data_dir) / "workspaces" / project.id
        / "normalized" / contract.name / task.id
        / "group_from_series_matrix.csv"
    )
    for candidate in series_candidates:
        info, error = derive_group_table(
            candidate["path"],
            counts_path,
            out_path,
            contrast=contrast,
            user_text=user_content,
        )
        if info is None:
            if error:
                notes.append(f"group derivation from series_matrix skipped: {error}")
            continue
        required = set(required_keys(contract))
        upsert_field(
            db,
            task_id=task.id,
            key="group",
            value=info["path"],
            status="file_verified",
            source="derived",
            evidence=(
                f"derived from {candidate.get('rel_path') or candidate['name']} "
                f"field {info['group_field']!r} ({info['sample_id_source']})"
            ),
            is_required="group" in required,
        )
        sha = sha256_file(info["path"])
        db.add(
            Artifact(
                task_id=task.id,
                kind="table",
                path=str(Path(info["path"]).resolve()),
                sha256=sha,
                size_bytes=Path(info["path"]).stat().st_size,
                meta_json={
                    "artifact": "derived:group",
                    "source": "series_matrix_metadata",
                    "group_field": info["group_field"],
                    "sample_id_source": info["sample_id_source"],
                    "series_matrix": candidate["path"],
                },
            )
        )
        db.flush()
        groups = ", ".join(
            f"{k}({v})" for k, v in sorted(info["groups"].items())
        )
        notes.append(
            f"derived group table from series_matrix field {info['group_field']!r} "
            f"({info['n_samples']} samples: {groups})"
        )
        return


def _series_matrix_has_expression(path: str | Path) -> bool | None:
    meta = parse_series_matrix(path)
    if not meta:
        return None
    return bool(meta.get("has_expression"))


def _format_proposal_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _proposal_text(proposal: dict[str, Any], description: str | None = None) -> str:
    suffix = f"（{description}）" if description else ""
    lines = [f"准备执行技能 {proposal['skill']}{suffix}。", "输入："]
    if proposal["inputs"]:
        lines += [f"- {key}: {value}" for key, value in proposal["inputs"].items()]
    else:
        lines.append("- （无）")
    lines.append("参数：")
    if proposal["params"]:
        lines += [
            f"- {key}: {_format_proposal_value(value)}"
            for key, value in proposal["params"].items()
        ]
    else:
        lines.append("- （全部使用默认值）")
    if proposal["defaults_applied"]:
        defaults = proposal.get("defaults") or {}
        parts = [
            f"{name}={_format_proposal_value(defaults[name])}"
            if name in defaults
            else str(name)
            for name in proposal["defaults_applied"]
        ]
        lines.append("默认项：" + "、".join(parts))
    gc = proposal.get("group_candidates") or {}
    gc_fields = gc.get("fields") or []
    if gc_fields:
        source_name = gc.get("source") or "样本注释表"
        lines.append(f"可选分组字段（来自 {source_name}）：")
        for field in gc_fields:
            values = field.get("values") or {}
            shown = "、".join(
                f"{name} {count}" for name, count in list(values.items())[:10]
            )
            mark = "（当前使用）" if field.get("field") == gc.get("selected_field") else ""
            lines.append(f"- {field.get('field')}{mark}：{shown}")
        lines.append(
            "如需更换分组字段，直接说明字段名（例如“用 sex 分组”），"
            "或继续确认默认字段。"
        )
    adaptation = proposal.get("adaptation") or []
    if adaptation:
        lines.append("输入适配（原文件保持不变，将使用规范化副本）：")
        seen_details: set[str] = set()
        for rec in adaptation:
            labels = "、".join(
                _ADAPT_OP_LABELS.get(op.get("op"), str(op.get("op")))
                for op in rec.get("ops") or []
            )
            lines.append(
                f"- {rec['input']}: {Path(rec['source']).name} → "
                f"{Path(rec['output']).name}（{labels}）"
            )
            for detail in rec.get("details") or []:
                if detail and detail not in seen_details:
                    lines.append(f"  · {detail}")
                    seen_details.add(detail)
    ds = proposal.get("dataset_spec")
    if isinstance(ds, dict):
        scale_rec = (ds.get("fields") or {}).get("expression_scale") or {}
        design = ds.get("experimental_design") or {}
        groups = design.get("groups") if isinstance(design, dict) else None
        group_text = (
            "、".join(f"{k}({len(v) if isinstance(v, list) else v})" for k, v in groups.items())
            if isinstance(groups, dict) and groups
            else "NA"
        )
        lines.append(
            f"数据集画像：dataset_spec {ds.get('dataset_id')}；"
            f"data_type={ds.get('data_type')}；"
            f"表达尺度={ds.get('expression_scale')}({scale_rec.get('status', 'unknown')})；"
            f"分组={group_text}"
        )
    for warning in proposal.get("warnings") or []:
        lines.append(f"⚠ 风险提示：{warning}")
    plan_card = proposal.get("plan_card")
    if isinstance(plan_card, str) and plan_card.strip():
        lines.append("")
        lines.append(plan_card)
    lines.append("确认无误请回复“确认/运行”，或点击确认按钮。")
    return "\n".join(lines)


_ADAPT_OP_LABELS = {
    "transpose_table": "转置矩阵",
    "rename_columns": "重命名列",
    "rename_first_column": "重命名首列",
    "select_columns": "选择列",
    "reorder_columns": "调整列顺序",
    "drop_blank_rows": "丢弃空行",
    "trim_values": "清理空白",
    "rename_column_values": "标准化列值",
    "filter_rows": "过滤行",
    "dedupe_first_column_sum": "合并重复基因",
    "melt_group_indicator": "宽表转长表",
    "transcode_text": "转码 UTF-8",
}


def _adapt_inputs_if_needed(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    readiness,
    roots: list[str],
    trusted: set[str],
    settings: Settings,
    notes: list[str],
    provider: LLMProvider | None = None,
):
    """Profile inputs against declared formats and adapt if needed.

    Returns ``(readiness, adaptation_records, blocked_question)``.  Adapted
    files are written to the project normalized workspace, recorded as
    artifacts/provenance, and bound into task context; original files are
    never modified.
    """
    if not readiness.ready or not readiness.inputs:
        return readiness, None, None
    out_dir = (
        Path(settings.data_dir) / "workspaces" / project.id
        / "normalized" / contract.name / task.id
    )
    result = prepare_input_adaptation(
        contract, readiness.inputs, out_dir, provider=provider
    )
    if result["status"] == "ok":
        return readiness, None, None
    if result["status"] == "blocked":
        return readiness, result.get("records") or None, result.get("question") or (
            "输入数据无法自动适配为技能要求的格式。"
        )

    records = result["records"]
    if result.get("llm_planned"):
        notes.append("LLM composed input adaptation plan (validated by pre-flight)")
    required = set(required_keys(contract))
    for rec in records:
        key = rec["input"]
        source = readiness.inputs[key]
        label = "/".join(
            _ADAPT_OP_LABELS.get(op.get("op"), str(op.get("op")))
            for op in rec.get("ops") or []
        )
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=rec["output"],
            status="file_verified",
            source="adaptation",
            evidence=f"adapted from {source} via {label}",
            is_required=key in required,
        )
        out_path = Path(rec["output"])
        db.add(
            Artifact(
                task_id=task.id,
                kind="table",
                path=str(out_path),
                sha256=rec["output_sha256"],
                size_bytes=out_path.stat().st_size,
                meta_json={
                    "artifact": f"normalized:{key}",
                    "source": "adaptation",
                    "skill": contract.name,
                    "input_key": key,
                    "original_path": rec["source"],
                    "original_sha256": rec["source_sha256"],
                    "ops": rec.get("ops") or [],
                },
            )
        )
        db.add(
            ProvenanceRecord(
                task_id=task.id,
                record_type="input_adaptation",
                payload_json=rec,
            )
        )
        note_text = (
            f"adapted input {key}: {Path(source).name} -> {out_path.name} "
            f"({label})"
        )
        if note_text not in notes:
            notes.append(note_text)
    db.flush()
    trusted_after = set(trusted) | {rec["output"] for rec in records}
    ctx_map = get_context_map(db, task.id)
    readiness_after = compute_readiness(
        contract, ctx_map, roots, trusted_paths=trusted_after
    )
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted_after,
        notes=notes,
    )
    ctx_map = get_context_map(db, task.id)
    readiness_after = compute_readiness(
        contract, ctx_map, roots, trusted_paths=trusted_after
    )
    return readiness_after, records, None


def _field_norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def _proposal_group_candidates(
    contract: SkillContract,
    readiness,
    proposal: dict[str, Any],
    adaptation: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Describe available grouping fields for colData-like sample metadata."""
    source: str | None = None
    selected_field: str | None = None
    if contract.name == "metadata_group_table":
        source = readiness.inputs.get("metadata")
        selected_field = readiness.params.get("group_field")
    elif "group" in contract.inputs:
        source = readiness.inputs.get("group")
        if adaptation:
            rec = next(
                (r for r in adaptation if r.get("input") == "group"), None
            )
            if rec is not None:
                source = rec.get("source") or source
                for op in rec.get("ops") or []:
                    if op.get("op") == "select_columns":
                        cols = (op.get("params") or {}).get("columns") or []
                        if len(cols) >= 2:
                            selected_field = str(cols[1])
                    elif op.get("op") == "rename_columns" and selected_field is None:
                        mapping = (op.get("params") or {}).get("mapping") or {}
                        for old_name, new_name in mapping.items():
                            if new_name == "group":
                                selected_field = str(old_name)
                                break
    if not source:
        return None
    fields = describe_group_candidates(source)
    if not fields:
        return None
    # For an ordinary two-column sample/group table, the contrast question
    # already lists the groups; only surface the extra panel when there are
    # multiple grouping fields or when the skill is metadata_group_table.
    if contract.name != "metadata_group_table" and len(fields) <= 1:
        return None
    if selected_field:
        norm_sel = _field_norm(selected_field)
        for field in fields:
            if _field_norm(field["field"]) == norm_sel:
                selected_field = field["field"]
                break
    elif contract.name == "metadata_group_table":
        default = next(
            (f for f in fields if f.get("is_group_like")), fields[0]
        )
        selected_field = default["field"]
    return {
        "source": Path(source).name,
        "fields": fields[:8],
        "selected_field": selected_field,
    }


def _proposal_risk_warnings(
    contract: SkillContract, proposal: dict[str, Any]
) -> list[str]:
    """Surface risks when the user's explicit choices conflict with data assumptions."""
    warnings: list[str] = []
    if contract.name == "differential_expression":
        params = proposal.get("params") or {}
        method = str(params.get("method") or "").lower()
        expression_type = str(params.get("expression_type") or "counts").lower()
        if method in ("edger", "deseq2") and expression_type not in ("counts", ""):
            detail = (
                "输入矩阵被判定为非 counts"
                f"（expression_type={expression_type}），但已按你的指定保留 "
                f"method={method} 执行；该方法基于 counts 假设，"
                "会对非整数表达值取整并标记为 exploratory，结果可能不可靠，请谨慎解读。"
            )
            if expression_type in ("logcpm", "log2cpm", "log2-cpm"):
                detail += "输入疑似 log 尺度；若包含负值，该方法将无法运行并会明确报错。"
            warnings.append(detail)
    return warnings


def _contract_required_r_packages(contract: SkillContract) -> list[str]:
    return [
        str(pkg)
        for pkg in ((contract.dependencies or {}).get("r_packages") or [])
        if str(pkg).strip()
    ]


def _missing_contract_r_packages(contract: SkillContract) -> list[str]:
    """Required R packages declared by the skill that are not currently loadable."""
    required = _contract_required_r_packages(contract)
    if not required or rscript_path() is None:
        return []
    status = package_status(required)
    return [
        name for name in required
        if not bool((status.get(name) or {}).get("installed"))
    ]


_WORKFLOW_SKILL_MARKER = "__workflow__"


def _contract_ctx_values(
    contract: SkillContract,
    ctx_map: dict[str, Any],
    readiness: Any,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    values: dict[str, Any] = {}
    statuses: dict[str, str] = {}
    sources: dict[str, str] = {}
    for key in contract.params:
        row = ctx_map.get(key)
        if row is None:
            continue
        payload = getattr(row, "value_json", None)
        if isinstance(payload, dict) and payload.get("value") is not None:
            values[key] = payload["value"]
            statuses[key] = str(getattr(row, "status", "") or "")
            sources[key] = str(getattr(row, "source", "") or "")
    for key, value in (getattr(readiness, "params", {}) or {}).items():
        if key not in values and value is not None:
            values[key] = value
            statuses[key] = "default"
            sources[key] = "default"
    return values, statuses, sources


def _evaluate_dataset_flow(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    readiness: Any,
    ctx_map: dict[str, Any],
    settings: Settings | None,
    notes: list[str],
) -> tuple[Any, str | None]:
    """Build DatasetSpec + run DataInterviewer; returns (flow_result, question_text)."""
    if not getattr(readiness, "ready", False) or not getattr(readiness, "inputs", None):
        return None, None
    param_values, param_statuses, param_sources = _contract_ctx_values(contract, ctx_map, readiness)
    compat = get_project_value(db, project.id, f"data_compat:{task.id}")
    design = get_project_value(db, project.id, f"data_design:{task.id}")
    save_dir = (
        Path(settings.data_dir) / "workspaces" / project.id
        if settings is not None
        else None
    )
    try:
        flow = build_dataset_flow(
            readiness.inputs,
            contract=contract,
            param_values=param_values,
            param_statuses=param_statuses,
            param_sources=param_sources,
            method_compatibility=compat if isinstance(compat, str) else None,
            design_override=design if isinstance(design, dict) else None,
            save_dir=save_dir,
            allow_questions="expression_type" in contract.params,
        )
    except Exception:  # dataset flow must never block the main pipeline
        logger.exception("dataset flow evaluation failed")
        return None, None
    if flow is None:
        return None, None
    for note_text in flow.notes:
        if note_text not in notes:
            notes.append(note_text)
    spec = flow.spec
    summary = {
        "dataset_id": spec.dataset_id,
        "path": flow.saved_path,
        "data_type": spec.data_type,
        "expression_scale": spec.expression_scale,
        "expression_scale_status": spec.field_status("expression_scale").value,
        "experimental_design": {
            "groups": {
                k: (len(v) if isinstance(v, list) else v)
                for k, v in ((spec.experimental_design or {}).get("groups") or {}).items()
            }
        } if isinstance(spec.experimental_design, dict) else {},
        "field_status": {k: v.status.value for k, v in spec.fields.items()},
        "requires_confirmation": spec.requires_confirmation(),
    }
    upsert_project_field(
        db,
        project_id=project.id,
        key="last_dataset_id",
        value=spec.dataset_id,
        status="file_verified",
        source="dataset_flow",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"dataset_spec:{contract.name}",
        value=summary,
        status="file_verified",
        source="dataset_flow",
    )
    if flow.question is None:
        # Clear stale interview state once all data questions are resolved.
        delete_project_field(db, project.id, f"data_interview:{task.id}")
        return flow, None
    state = {
        "task_id": task.id,
        "skill": contract.name,
        "question_id": flow.question.id,
        "field": flow.question.field,
        "question": flow.question.question,
        "reason": flow.question.reason,
        "options": list(flow.question.options),
        "dataset_id": spec.dataset_id,
        "spec_path": flow.saved_path,
    }
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"data_interview:{task.id}",
        value=state,
        status="user_confirmed",
        source="dataset_flow",
    )
    if _pending_workflow_task(db, project.id, task.id):
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
            status="user_confirmed", source="agent",
        )
    else:
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=contract.name,
            status="user_confirmed", source="agent",
        )
    task.state = "interview"
    return flow, format_data_question(flow.question)


def _pending_workflow_task(db: Session, project_id: str, task_id: str) -> bool:
    req = get_project_value(db, project_id, f"workflow_request:{task_id}")
    return isinstance(req, str) and bool(req.strip())


def _proposal_from_context(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    ctx_map,
    roots: list[str],
    trusted: set[str],
    settings: Settings,
    notes: list[str],
    provider: LLMProvider | None = None,
):
    readiness = compute_readiness(
        contract, ctx_map, roots, trusted_paths=trusted
    )
    adaptation = None
    blocked_question = None
    if readiness.ready:
        readiness, adaptation, blocked_question = _adapt_inputs_if_needed(
            db,
            project=project,
            task=task,
            contract=contract,
            readiness=readiness,
            roots=roots,
            trusted=trusted,
            settings=settings,
            notes=notes,
            provider=provider,
        )
    data_flow = None
    if readiness.ready and blocked_question is None:
        data_flow, data_question = _evaluate_dataset_flow(
            db,
            project=project,
            task=task,
            contract=contract,
            readiness=readiness,
            ctx_map=ctx_map,
            settings=settings,
            notes=notes,
        )
        if data_question:
            blocked_question = data_question
    if (
        readiness.ready
        and blocked_question is None
        and readiness.params.get("contrast")
    ):
        blocked_question = validate_contrast_against_group(
            contract, readiness.inputs, readiness.params
        )
    proposal = build_proposal(contract, readiness) if (readiness.ready and blocked_question is None) else None
    if proposal is not None:
        if adaptation:
            proposal["adaptation"] = adaptation
        if data_flow is not None:
            proposal["dataset_spec"] = data_flow.spec.model_dump(mode="json")
            proposal["dataset_spec_id"] = data_flow.spec.dataset_id
        risk_warnings = _proposal_risk_warnings(contract, proposal)
        if risk_warnings:
            proposal["warnings"] = risk_warnings
        legacy_r = rscript_path()
        required_r = _contract_required_r_packages(contract)
        if legacy_r is None:
            legacy_missing = list(required_r)
        else:
            legacy_missing = _missing_contract_r_packages(contract)
        env_res = EnvManager(settings).resolve(
            contract,
            legacy_missing=legacy_missing,
            legacy_rscript=legacy_r,
        )
        if env_res.backend == "mamba":
            proposal["analysis_environment"] = env_res.to_dict()
            if env_res.needs_create:
                missing_txt = (
                    "当前 R 环境缺少：" + "、".join(env_res.missing_packages)
                    if env_res.missing_packages else ""
                )
                suffix = f"（{missing_txt}）" if missing_txt else ""
                proposal["missing_r_packages"] = list(env_res.missing_packages)
                proposal.setdefault("warnings", []).append(
                    f"技能需要分析环境 profile={env_res.profile!r}{suffix}，"
                    "当前尚未就绪。确认执行时将使用 mamba/conda 自动创建或补装"
                    "（可能需要数分钟）；如不希望自动创建，可回复“取消”。"
                )
            elif not env_res.available:
                proposal.setdefault("warnings", []).append(
                    f"分析环境 profile={env_res.profile!r} 不可用：{env_res.reason}"
                )
        elif legacy_r is None:
            proposal.setdefault("warnings", []).append(
                "当前环境未检测到 R 运行时（Rscript），分析技能需要 R 才能执行。"
                "请先在终端运行 `BioA --install-r` 安装 R（或手动安装），"
                "安装后用 `BioA --doctor` 检查。"
            )
        elif legacy_missing:
            proposal["missing_r_packages"] = legacy_missing
            proposal.setdefault("warnings", []).append(
                "当前缺少技能所需 R 包："
                + "、".join(legacy_missing)
                + "。确认执行时将自动尝试安装（优先 Conda，其次 CRAN/Bioconductor）；"
                "如不希望自动安装，可回复“取消”。"
            )
        candidates = _proposal_group_candidates(
            contract, readiness, proposal, adaptation
        )
        if candidates:
            proposal["group_candidates"] = candidates
        try:
            from bioa.core.plan_card import plan_from_proposal

            proposal["plan_card"] = plan_from_proposal(
                contract,
                proposal,
                research_question=contract.description or contract.name,
            ).render_card()
        except Exception:
            pass
    return readiness, proposal, blocked_question


def _run_artifacts_payload(outcome: ExecutionOutcome) -> list[dict[str, Any]]:
    return [
        {
            "artifact": artifact.artifact,
            "kind": artifact.kind,
            "path": str((outcome.workspace / artifact.path).resolve()),
            "size_bytes": artifact.size_bytes,
            "sha256": artifact.sha256,
        }
        for artifact in outcome.result.artifacts
    ]


def _execution_payload(outcome: ExecutionOutcome, task_id: str) -> dict[str, Any]:
    result = outcome.result
    return {
        "task_id": task_id,
        "run_id": outcome.run_id,
        "skill": result.skill,
        "ok": result.ok,
        "exit_code": result.exit_code,
        "params": result.params,
        "inputs": result.inputs,
        "input_hashes": result.input_hashes,
        "summary": outcome.summary,
        "artifacts": _run_artifacts_payload(outcome),
        "workspace": str(outcome.workspace),
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def _preview_table(contract: SkillContract, workspace: Path) -> list[dict[str, Any]]:
    for output in contract.outputs:
        if output.kind != "table":
            continue
        path = Path(workspace) / output.path
        if not path.is_file():
            continue
        try:
            with path.open(newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                rows = []
                for idx, row in enumerate(reader):
                    if idx >= 5:
                        break
                    rows.append({k: v for k, v in row.items() if k is not None})
                return rows
        except OSError:
            continue
    return []


def _resolve_input_patch_value(
    raw: str,
    *,
    project: Project,
    db: Session,
    files: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Return (resolved absolute path or artifact ref, note) without allow-list."""
    value = raw.strip()
    if value.startswith(("artifact:", "latest:")):
        artifact = resolve_artifact_reference(db, project.id, value)
        if artifact is None:
            return None, f"unresolved artifact reference {value!r}"
        path = Path(artifact.path)
        if not path.is_file():
            return None, f"artifact file missing: {value!r}"
        return str(path.resolve()), None
    candidate = Path(value)
    if not candidate.is_absolute():
        found = find_mentioned_file(files, value)
        if found is not None:
            candidate = Path(found["path"])
        elif project.data_root:
            candidate = Path(project.data_root) / value
    if not (candidate.is_file() or candidate.is_dir()):
        return None, f"input path not found: {value!r}"
    return str(candidate.resolve()), None


def _ctx_value(rows: dict[str, Any], key: str) -> Any:
    row = rows.get(key)
    if row is None:
        return None
    payload = getattr(row, "value_json", None)
    if isinstance(payload, dict):
        return payload.get("value")
    return None


def _previous_style(
    memory_ctx: dict[str, Any],
    existing_ctx: dict[str, Any],
    skill: str,
) -> dict[str, Any]:
    """Latest style for this skill/project (summary < param:style < params:skill)."""
    merged: dict[str, Any] = {}
    summary = _ctx_value(memory_ctx, f"summary:{skill}")
    if isinstance(summary, dict) and isinstance(summary.get("style"), dict):
        merged = merge_style(merged, summary["style"])
    param_style = _ctx_value(memory_ctx, "param:style")
    if isinstance(param_style, dict):
        merged = merge_style(merged, param_style)
    skill_params = _ctx_value(memory_ctx, f"params:{skill}")
    if isinstance(skill_params, dict) and isinstance(skill_params.get("style"), dict):
        merged = merge_style(merged, skill_params["style"])
    existing = _ctx_value(existing_ctx, "style")
    if isinstance(existing, dict):
        merged = merge_style(merged, existing)
    return merged


def _previous_highlight(
    memory_ctx: dict[str, Any],
    existing_ctx: dict[str, Any],
    skill: str,
) -> str:
    value = _ctx_value(existing_ctx, "highlight_genes")
    if isinstance(value, str):
        return value
    skill_params = _ctx_value(memory_ctx, f"params:{skill}")
    if isinstance(skill_params, dict) and isinstance(skill_params.get("highlight_genes"), str):
        return skill_params["highlight_genes"]
    value = _ctx_value(memory_ctx, "param:highlight_genes")
    if isinstance(value, str):
        return value
    return ""


def _apply_style_refinement(
    db: Session,
    *,
    task: Task,
    contract: SkillContract,
    extraction: ProjectExtraction,
    content: str | None,
    memory_ctx: dict[str, Any],
    notes: list[str],
) -> None:
    """Detect natural-language plotting style edits and merge them into extraction.

    Deterministic wording (e.g. "字体太大" -> decrease, "换个 Nature 风格") is
    authoritative over model guesses; previous style values are used as the
    baseline for relative edits so multi-turn refinement only changes what the
    user asked for.
    """
    if "style" not in contract.params and "highlight_genes" not in contract.params:
        return
    existing_ctx = get_context_map(db, task.id)
    prev_style = _previous_style(memory_ctx, existing_ctx, contract.name)
    rule_patch, rule_genes, clear = parse_style_text(content, current=prev_style)
    clutter = is_clutter_request(content)
    if clutter:
        rule_patch.setdefault("show_grid", False)
        rule_patch.setdefault("label_rotation", True)

    kept: list[FieldPatch] = []
    llm_style: dict[str, Any] | None = None
    llm_highlight: FieldPatch | None = None
    for patch in extraction.params:
        if patch.key == "style":
            if patch.source == "rule":
                continue
            if isinstance(patch.value, dict):
                llm_style = merge_style(llm_style, patch.value)
            continue
        if patch.key == "highlight_genes":
            if patch.source == "rule":
                continue
            llm_highlight = patch
            continue
        kept.append(patch)

    final_style: dict[str, Any] = {}
    if llm_style:
        final_style = merge_style(final_style, llm_style)
    if rule_patch:
        final_style = merge_style(final_style, rule_patch)
    if final_style and "style" in contract.params:
        spec = contract.params["style"]
        try:
            check_param_value(spec, final_style)
        except SkillContractError:
            final_style = {
                k: v for k, v in final_style.items() if k in spec.properties
            }
        if final_style:
            kept.append(
                FieldPatch(
                    "style",
                    final_style,
                    "user_confirmed",
                    "rule" if rule_patch else "llm",
                    "visualization style request in user message",
                )
            )
            notes.append(
                "style refinement: "
                + ", ".join(
                    f"{k}={v}" for k, v in final_style.items()
                )
            )

    if llm_highlight is not None and not (rule_genes is not None or clear):
        value = llm_highlight.value
        if isinstance(value, str) and value.strip():
            tokens = [
                t.strip().lower()
                for t in re.split(r"[,，;；\s]+", value)
                if t.strip()
            ]
            lowered_content = (content or "").lower()
            if any(token in lowered_content for token in tokens):
                llm_highlight = FieldPatch(
                    "highlight_genes",
                    value,
                    "user_confirmed",
                    llm_highlight.source,
                    "highlight genes in user message",
                )
        kept.append(llm_highlight)
    if "highlight_genes" in contract.params and (rule_genes is not None or clear):
        prev_highlights = _previous_highlight(
            memory_ctx, existing_ctx, contract.name
        )
        value = merge_highlight_genes(
            prev_highlights, rule_genes, clear=clear, text=content
        )
        if value is not None:
            kept.append(
                FieldPatch(
                    "highlight_genes",
                    value,
                    "user_confirmed",
                    "rule",
                    "highlight request in user message",
                )
            )
            notes.append(
                "highlight genes: " + (value if value else "(cleared)")
            )

    if clutter:
        # "The figure is too cluttered" -> simplify existing annotations:
        # cap top_n to 10 (when currently larger) and keep at most one
        # highlighted gene from the previous style/highlight metadata.
        if "top_n" in contract.params:
            existing_top = _ctx_value(existing_ctx, "top_n")
            if not isinstance(existing_top, (int, float)):
                skill_params = _ctx_value(memory_ctx, f"params:{contract.name}")
                if isinstance(skill_params, dict):
                    existing_top = skill_params.get("top_n")
            if not isinstance(existing_top, (int, float)):
                spec = contract.params["top_n"]
                existing_top = spec.default if isinstance(spec.default, (int, float)) else 20
            new_top = int(existing_top)
            if new_top > 10:
                new_top = 10
            else:
                new_top = max(3, new_top)
            if new_top != existing_top:
                kept.append(
                    FieldPatch(
                        "top_n",
                        new_top,
                        "user_confirmed",
                        "rule",
                        "simplify cluttered figure: reduce top_n",
                    )
                )
                notes.append(f"clutter simplification: top_n={new_top}")
        if "highlight_genes" in contract.params and rule_genes is None and not clear:
            prev_hl = _previous_highlight(memory_ctx, existing_ctx, contract.name)
            tokens = [
                t.strip()
                for t in re.split(r"[,，;；\s]+", prev_hl or "")
                if t.strip()
            ]
            if len(tokens) > 1:
                kept.append(
                    FieldPatch(
                        "highlight_genes",
                        tokens[0],
                        "user_confirmed",
                        "rule",
                        "simplify cluttered figure: keep first highlighted gene",
                    )
                )
                notes.append(
                    f"clutter simplification: highlight_genes={tokens[0]}"
                )
        notes.append("clutter simplification: hide grid and rotate labels")
    extraction.params = kept

def _apply_extraction(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    extraction: ProjectExtraction,
    attachment_paths: dict[str, Path],
    roots: list[str],
    files: list[dict[str, Any]],
    notes: list[str],
    trusted: set[str],
) -> None:
    required = set(required_keys(contract))
    ctx_map = get_context_map(db, task.id)

    # 1) structured attachments always win for this turn
    for key, path in attachment_paths.items():
        ctx_map[key] = upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=str(path),
            status="file_verified",
            source="attachment",
            evidence=None,
            is_required=key in required,
        )

    # 2) extracted input patches
    for patch in extraction.inputs:
        if patch.key in attachment_paths:
            continue
        resolved, problem = _resolve_input_patch_value(
            str(patch.value), project=project, db=db, files=files
        )
        if resolved is None:
            notes.append(f"ignored {patch.key}: {problem}")
            continue
        if not path_is_allowed(resolved, roots) and resolved not in trusted:
            notes.append(f"ignored {patch.key} path (outside allowed roots): {patch.value}")
            continue
        existing = ctx_map.get(patch.key)
        if (
            existing is not None
            and existing.status == "user_confirmed"
            and patch.status == "agent_inferred"
        ):
            continue
        ctx_map[patch.key] = upsert_field(
            db,
            task_id=task.id,
            key=patch.key,
            value=resolved,
            status=patch.status,
            source=patch.source,
            evidence=patch.evidence,
            is_required=patch.key in required,
        )

    # 3) extracted param patches
    for patch in extraction.params:
        if patch.key not in contract.params:
            continue
        existing = ctx_map.get(patch.key)
        if (
            existing is not None
            and existing.status == "user_confirmed"
            and patch.status == "agent_inferred"
        ):
            continue
        ctx_map[patch.key] = upsert_field(
            db,
            task_id=task.id,
            key=patch.key,
            value=patch.value,
            status=patch.status,
            source=patch.source,
            evidence=patch.evidence,
            is_required=patch.key in required,
        )


def _inherit_project_context(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    roots: list[str],
    files: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
    memory_ctx: dict[str, Any],
    notes: list[str],
) -> None:
    required = set(required_keys(contract))
    ctx_map = get_context_map(db, task.id)

    # inputs
    for key, spec in contract.inputs.items():
        existing = ctx_map.get(key)
        had_inferred = existing is not None and existing.status == "agent_inferred"
        if existing is not None and not had_inferred:
            continue
        # a) previously confirmed input for this project
        mem_row = memory_ctx.get(f"input:{key}")
        mem_value = (mem_row.value_json or {}).get("value") if mem_row is not None else None
        inherited = False
        if isinstance(mem_value, str):
            resolved_path: str | None = None
            if mem_value.startswith(("artifact:", "latest:")):
                artifact = resolve_artifact_reference(db, project.id, mem_value)
                if artifact is not None and Path(artifact.path).is_file():
                    resolved_path = str(Path(artifact.path).resolve())
            else:
                candidate = Path(mem_value)
                if (
                    path_matches_input_spec(spec, candidate)
                    and path_is_allowed(candidate, roots)
                ):
                    resolved_path = str(candidate.resolve())
            if resolved_path is not None:
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=resolved_path,
                    status="user_confirmed",
                    source="project_context",
                    evidence="inherited from project context",
                    is_required=key in required,
                )
                inherited = True
                notes.append(f"inherited input {key} from project context")
        if inherited:
            continue
        if had_inferred:
            # Keep LLM-inferred inputs for explicit confirmation unless a
            # confirmed project-context value can replace them.
            continue
        # b) latest upstream artifact whose logical name equals the input key
        entry = artifacts.get(key)
        if entry is not None and Path(entry["path"]).is_file():
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=str(Path(entry["path"]).resolve()),
                status="file_verified",
                source="artifact",
                evidence=f"latest:{key}",
                is_required=key in required,
            )
            notes.append(f"using latest artifact {key} from previous task")
            continue
        # c) directory/path inputs can bind directly to the confirmed data root
        # when it is a folder of per-sample expression files.
        if spec.kind in ("directory", "path") and project.data_root:
            root_candidate = Path(project.data_root)
            if (
                root_candidate.is_dir()
                and path_matches_input_spec(spec, root_candidate)
                and path_is_allowed(root_candidate, roots)
            ):
                profile = profile_input(root_candidate, spec)
                observed = profile.get("observed") or {}
                # A single matrix file is matched as a file in step (d); only
                # auto-bind the directory itself when it holds multiple files
                # (per-sample layout) or the skill explicitly needs a directory.
                if (
                    spec.kind == "directory"
                    and profile.get("status") != "blocked"
                ) or (
                    spec.kind == "path"
                    and profile.get("status") != "blocked"
                    and observed.get("kind") == "directory"
                    and int(observed.get("n_files", 0) or 0) >= 2
                ):
                    upsert_field(
                        db,
                        task_id=task.id,
                        key=key,
                        value=str(root_candidate.resolve()),
                        status="user_confirmed",
                        source="discovery",
                        evidence=f"project data_root {root_candidate.name}",
                        is_required=key in required,
                    )
                    notes.append(
                        f"auto-discovered input {key}: project data_root "
                        f"({root_candidate.name})"
                    )
                    continue
        # d) deterministic discovery from the project data directory
        if files:
            assigned_paths: set[str] = set()
            for other_key, other_row in ctx_map.items():
                if other_key == key or other_row is None:
                    continue
                other_value = (other_row.value_json or {}).get("value")
                if isinstance(other_value, str) and other_value:
                    try:
                        assigned_paths.add(str(Path(other_value).resolve()))
                    except OSError:
                        pass
            candidate_files = [
                f
                for f in files
                if str(Path(f["path"]).resolve()) not in assigned_paths
            ]
            if not spec.required and key == "gene_sets":
                candidate_files = [f for f in candidate_files if f["suffix"] == ".gmt"]
            matched = match_inputs_from_files(
                contract, candidate_files, key=key
            )
            if key in matched:
                found = find_mentioned_file(files, matched[key])
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=matched[key],
                    status="user_confirmed",
                    source="discovery",
                    evidence=found["rel_path"] if found else matched[key],
                    is_required=key in required,
                )
                notes.append(
                    f"auto-discovered input {key}: "
                    f"{(found['rel_path'] if found else matched[key])}"
                )
                continue

    # params from project memory (only valid against this contract)
    ctx_map = get_context_map(db, task.id)
    for key, spec in contract.params.items():
        existing = ctx_map.get(key)
        had_inferred = existing is not None and existing.status == "agent_inferred"
        if existing is not None and not had_inferred:
            if spec.type == "object":
                cur_val = (existing.value_json or {}).get("value")
                prev_val = None
                if key == "style":
                    prev_val = _previous_style(memory_ctx, {}, contract.name)
                else:
                    prev_val = _ctx_value(memory_ctx, f"param:{key}")
                if isinstance(cur_val, dict) and isinstance(prev_val, dict):
                    merged = (
                        merge_style(prev_val, cur_val)
                        if key == "style"
                        else {**prev_val, **cur_val}
                    )
                    if merged != cur_val:
                        upsert_field(
                            db,
                            task_id=task.id,
                            key=key,
                            value=merged,
                            status=existing.status,
                            source=existing.source,
                            evidence="merged with previous style",
                            is_required=key in required,
                        )
                        notes.append(f"merged {key} with previous style")
            continue
        mem_row = memory_ctx.get(f"param:{key}")
        mem_value_override = None
        if mem_row is None and key == "style":
            mem_value_override = _previous_style(memory_ctx, {}, contract.name)
        if mem_row is not None:
            value = (mem_row.value_json or {}).get("value")
            if value is not None and _param_ok(spec, value):
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=value,
                    status="user_confirmed",
                    source="project_context",
                    evidence="inherited from project context",
                    is_required=key in required,
                )
                continue
            if had_inferred:
                continue
        elif mem_value_override and _param_ok(spec, mem_value_override):
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=mem_value_override,
                status="user_confirmed",
                source="project_context",
                evidence="inherited style from project context",
                is_required=key in required,
            )
            continue
        elif had_inferred:
            continue
        sug_row = memory_ctx.get(f"suggested_param:{key}")
        if sug_row is None:
            continue
        value = (sug_row.value_json or {}).get("value")
        if value is None or not _param_ok(spec, value):
            continue
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=value,
            status="agent_inferred",
            source="upstream_summary",
            evidence="inferred from upstream summary; confirm in proposal",
            is_required=key in required,
        )
        notes.append(
            f"inferred {key}={value} from upstream summary (confirm in proposal)"
        )

    for key, row in get_context_map(db, task.id).items():
        if row.source == "upstream_summary" and row.status == "agent_inferred":
            value = (row.value_json or {}).get("value")
            note_text = (
                f"inferred {key}={value} from upstream summary (confirm in proposal)"
            )
            if note_text not in notes:
                notes.append(note_text)


def _cancel_pending(db: Session, project_id: str, pending: dict[str, Any] | None) -> None:
    if pending is not None:
        task = db.get(Task, pending["task_id"])
        if task is not None and task.state not in _TERMINAL_STATES:
            task.state = "cancelled"
        delete_project_field(db, project_id, f"data_interview:{pending['task_id']}")
        delete_project_field(db, project_id, f"workflow_request:{pending['task_id']}")
    clear_pending_proposal(db, project_id)
    db.flush()


def _record_expression_suggestion(
    db: Session, project_id: str, summary: dict[str, Any] | None
) -> str | None:
    """Persist an expression_type suggestion derived from a run summary."""
    expr = summary.get("expression") if isinstance(summary, dict) else None
    if not isinstance(expr, dict):
        return None
    all_integer = expr.get("all_integer")
    all_nonnegative = expr.get("all_nonnegative")
    if not isinstance(all_integer, bool) or not isinstance(all_nonnegative, bool):
        return None
    if all_integer and all_nonnegative:
        delete_project_field(db, project_id, "suggested_param:expression_type")
        return None
    value = "other"
    upsert_project_field(
        db,
        project_id=project_id,
        key="suggested_param:expression_type",
        value=value,
        status="agent_inferred",
        source="upstream_summary",
        evidence="expression values are not non-negative integer counts",
    )
    return value


def _infer_expression_type_from_matrix(
    path: Path, max_rows: int = 50, max_samples: int = 30
) -> str | None:
    """Classify sampled matrix values as counts, logcpm or other.

    Returns None when the file cannot be sampled or contains non-numeric cells.
    Negative values or non-integer values in a small log-like range (<= 30)
    indicate an already log2-scale matrix (e.g. batch_correction output).
    """
    try:
        if path.name.lower().endswith(".gz"):
            import gzip

            fh = gzip.open(path, "rt", newline="", encoding="utf-8-sig", errors="replace")
        else:
            fh = path.open(newline="", encoding="utf-8-sig", errors="replace")
        with fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header or len(header) < 2:
                return None
            saw_value = False
            non_integer = False
            saw_negative = False
            max_value = float("-inf")
            for row_idx, row in enumerate(reader):
                if row_idx >= max_rows:
                    break
                for cell in row[1 : 1 + max_samples]:
                    text = cell.strip()
                    if not text:
                        continue
                    try:
                        value = float(text)
                    except ValueError:
                        return None
                    saw_value = True
                    if not math.isfinite(value):
                        continue
                    max_value = max(max_value, value)
                    if value < 0:
                        saw_negative = True
                    if abs(value - round(value)) > 1e-9:
                        non_integer = True
            if not saw_value:
                return None
            if not non_integer and not saw_negative:
                return "counts"
            if saw_negative or max_value <= 30:
                return "logcpm"
            return "other"
    except OSError:
        return None


def _matrix_looks_non_count(path: Path, max_rows: int = 50, max_samples: int = 30) -> bool:
    """Sample a few expression-matrix rows and report non-count values."""
    inferred = _infer_expression_type_from_matrix(path, max_rows, max_samples)
    return inferred is not None and inferred != "counts"


def _maybe_infer_expression_type(
    db: Session,
    *,
    task: Task,
    contract: SkillContract,
    roots: list[str],
    trusted: set[str],
    notes: list[str],
) -> None:
    """Infer expression_type=other when sampled counts values are non-integer.

    Only runs for skills that declare ``expression_type`` and never overrides a
    user-confirmed or upstream-summary value. The suggestion is exposed in the
    proposal (status=agent_inferred, source=data_inspection) so the user still
    explicitly confirms it before execution.
    """
    if "expression_type" not in contract.params:
        return
    ctx_map = get_context_map(db, task.id)
    row = ctx_map.get("expression_type")
    if row is not None and row.status == "user_confirmed":
        return
    if row is not None and row.source == "upstream_summary":
        return
    counts_row = ctx_map.get("counts")
    value = (counts_row.value_json or {}).get("value") if counts_row is not None else None
    if not isinstance(value, str) or not Path(value).is_file():
        return
    if not (path_is_allowed(value, roots) or value in trusted):
        return
    if row is not None and row.source == "data_inspection" and row.status == "agent_inferred":
        return
    inferred_type = _infer_expression_type_from_matrix(Path(value))
    if inferred_type is None or inferred_type == "counts":
        return
    upsert_field(
        db,
        task_id=task.id,
        key="expression_type",
        value=inferred_type,
        status="agent_inferred",
        source="data_inspection",
        evidence=(
            f"sampled values in {Path(value).name} are not non-negative integer counts "
            f"(inferred {inferred_type})"
        ),
        is_required="expression_type" in set(required_keys(contract)),
    )
    note_text = (
        f"inferred expression_type={inferred_type} from sampled expression values "
        "(confirm in proposal)"
    )
    if note_text not in notes:
        notes.append(note_text)


def _resolve_handoff_input_path(
    db: Session,
    *,
    project: Project,
    target_contract: SkillContract,
    target_key: str,
    source_artifact: str,
    artifact_map: dict[str, Any],
    outcome_workspace: Path,
    exclude_paths: set[str],
    roots: list[str],
) -> tuple[str | None, str]:
    """Resolve one downstream input from upstream outputs, artifacts or data_root."""
    upstream = artifact_map.get(source_artifact)
    if upstream is not None:
        path = (outcome_workspace / upstream.path).resolve()
        if path.is_file():
            return str(path), f"upstream output {source_artifact}"
        upstream = None

    # Multiple-output directories are registered as ``<artifact>:<file_name>``.
    # A downstream input that expects a path/directory can consume the parent
    # directory (e.g. tcga_download expression_files -> expression_import source).
    spec = target_contract.inputs.get(target_key)
    if upstream is None and spec is not None and spec.kind in ("directory", "path"):
        prefix = f"{source_artifact}:"
        matching = [
            item for name, item in artifact_map.items()
            if str(name).startswith(prefix)
        ]
        if matching:
            dirs = {
                (outcome_workspace / item.path).resolve().parent
                for item in matching
            }
            if len(dirs) == 1:
                directory = next(iter(dirs))
                if directory.is_dir():
                    return str(directory), (
                        f"upstream output {source_artifact} "
                        f"({len(matching)} files)"
                    )

    # Fall back to compatible project artifacts or discovered files (e.g. a
    # downloaded GEO supplementary counts file or a data_root counts matrix).
    catalog = artifact_catalog(db, project.id)
    discovered = scan_project_files(project, roots) if project.data_root else []
    entries = _augment_files_with_artifacts(discovered, catalog)
    entries = [
        entry for entry in entries
        if str(Path(entry["path"]).resolve()) not in exclude_paths
    ]
    matched = match_inputs_from_files(target_contract, entries, key=target_key)
    candidate = matched.get(target_key)
    if candidate and Path(candidate).is_file():
        resolved = str(Path(candidate).resolve())
        label = next(
            (
                str(entry.get("artifact") or entry.get("name"))
                for entry in entries
                if str(Path(entry["path"]).resolve()) == resolved
            ),
            Path(resolved).name,
        )
        return resolved, f"project artifact {label}"
    return None, ""


def _infer_handoff_params(
    db: Session,
    *,
    target_task: Task,
    target_contract: SkillContract,
    source_contract: SkillContract,
    outcome_summary: dict[str, Any] | None,
    resolved_inputs: dict[str, str],
    required: set[str],
) -> dict[str, Any]:
    """Carry forward safe optional parameter suggestions from upstream results."""
    suggested: dict[str, Any] = {}
    if "expression_type" not in target_contract.params:
        return suggested
    summary = outcome_summary or {}
    expr = summary.get("expression") if isinstance(summary.get("expression"), dict) else {}
    non_count = False
    evidence = ""
    if isinstance(expr.get("all_integer"), bool):
        non_count = not (expr.get("all_integer") and expr.get("all_nonnegative"))
        evidence = f"non-count expression values in upstream {source_contract.name} summary"
    elif "counts" in resolved_inputs:
        counts_path = Path(resolved_inputs["counts"])
        if counts_path.is_file() and _matrix_looks_non_count(counts_path):
            non_count = True
            evidence = (
                f"non-integer expression values in {counts_path.name} "
                "(inferred by sampling; confirm in proposal)"
            )
    if non_count:
        upsert_field(
            db,
            task_id=target_task.id,
            key="expression_type",
            value="other",
            status="agent_inferred",
            source="upstream_summary",
            evidence=evidence,
            is_required="expression_type" in required,
        )
        suggested["expression_type"] = "other"
    return suggested


def _prepare_skill_handoffs(
    db: Session,
    *,
    project: Project,
    outcome: ExecutionOutcome,
    settings: Settings,
) -> tuple[str, dict[str, Any]] | None:
    """Generic follow-up skill wiring declared via ``handoff`` in skill.md."""
    try:
        registry = discover(settings.skills_dir, extra_dirs=[getattr(settings, "community_skills_dir", "")])
    except SkillContractError:
        return None
    source_name = outcome.result.skill
    if source_name not in registry:
        return None
    source_contract = registry.get(source_name)
    if not source_contract.handoff:
        return None

    artifact_map = {a.artifact: a for a in outcome.result.artifacts}
    exclude_paths = {
        str((outcome.workspace / artifact.path).resolve())
        for artifact in outcome.result.artifacts
    }
    roots = combined_roots(project.data_root, settings.allowed_root_list())
    summary = outcome.summary or {}

    def _artifact_present(name: str) -> bool:
        return name in artifact_map or any(
            str(key).startswith(f"{name}:") for key in artifact_map
        )

    for handoff in source_contract.handoff:
        if handoff.when_outputs and not all(
            _artifact_present(name) for name in handoff.when_outputs
        ):
            continue
        if handoff.skill not in registry:
            continue
        target_contract = registry.get(handoff.skill)
        resolved: dict[str, str] = {}
        provenance: dict[str, str] = {}
        for target_key, source_artifact in handoff.inputs.items():
            if target_key not in target_contract.inputs:
                continue
            path, label = _resolve_handoff_input_path(
                db,
                project=project,
                target_contract=target_contract,
                target_key=target_key,
                source_artifact=source_artifact,
                artifact_map=artifact_map,
                outcome_workspace=outcome.workspace,
                exclude_paths=exclude_paths,
                roots=roots,
            )
            if path is not None:
                resolved[target_key] = path
                provenance[target_key] = label
        missing_required = [
            key
            for key, spec in target_contract.inputs.items()
            if spec.required and key not in resolved
        ]
        if missing_required:
            continue

        target_task = Task(
            project_id=project.id,
            title=f"续接 {handoff.skill}（来自 {source_name}）",
            analysis_type=handoff.skill,
            state="interview",
        )
        db.add(target_task)
        db.flush()
        db.refresh(target_task)
        required = set(required_keys(target_contract))
        for key, path in resolved.items():
            upsert_field(
                db,
                task_id=target_task.id,
                key=key,
                value=path,
                status="file_verified",
                source="artifact",
                evidence=f"handoff {provenance.get(key, key)}",
                is_required=key in required,
            )
        suggested = _infer_handoff_params(
            db,
            target_task=target_task,
            target_contract=target_contract,
            source_contract=source_contract,
            outcome_summary=summary,
            resolved_inputs=resolved,
            required=required,
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=target_task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=handoff.skill,
            status="user_confirmed",
            source="agent",
        )

        lines = [f"下一步可以直接续接 {handoff.skill}：上游产物已准备好。"]
        for key, path in resolved.items():
            label = provenance.get(key)
            suffix = f"（{label}）" if label else ""
            lines.append(f"- {key}: {Path(path).name}{suffix}")
        group_info = summary.get("group") if isinstance(summary.get("group"), dict) else {}
        groups = group_info.get("groups") if isinstance(group_info.get("groups"), dict) else {}
        if group_info.get("present") and groups:
            group_text = "、".join(f"{k} ({v})" for k, v in groups.items())
            field = group_info.get("field")
            lines.append(
                f"检测到分组（字段 {field}）：{group_text}。"
                if field
                else f"检测到分组：{group_text}。"
            )
        if suggested.get("expression_type"):
            lines.append(
                "已根据表达值分布推断 expression_type=other（非 counts，默认建议走 "
                "limma-trend 并标记为 exploratory；若你明确指定 edgeR/DESeq2，"
                "会按你的指定执行并提示风险），会在提案参数中列出，确认前请留意。"
            )
        try:
            roots = combined_roots(project.data_root, settings.allowed_root_list())
            trusted, _ = _trusted_artifact_map(db, project.id)
            ctx_map = get_context_map(db, target_task.id)
            readiness = compute_readiness(
                target_contract, ctx_map, roots, trusted_paths=trusted
            )
            if readiness.ready:
                lines.append("请确认是否执行，或继续补充参数。")
            else:
                lines.append(next_question(target_contract, readiness))
        except Exception:  # pragma: no cover - defensive
            pass
        info = {
            "skill": handoff.skill,
            "task_id": target_task.id,
            "inputs": resolved,
            "suggested_params": suggested,
            "from_skill": source_name,
        }
        return "\n".join(lines), info
    return None


def _execute_with_r_package_install(
    execute: Callable[[], ExecutionOutcome],
    *,
    install: Callable[[list[str]], PackageInstallReport] | None = None,
    max_retries: int = 2,
) -> tuple[ExecutionOutcome, list[PackageInstallReport]]:
    """Run ``execute`` and auto-install missing R packages before retrying."""
    installer = install or install_r_packages
    reports: list[PackageInstallReport] = []
    retries = 0
    while True:
        outcome = execute()
        if outcome.result.ok or retries >= max_retries:
            return outcome, reports
        missing = extract_missing_r_packages(
            "\n".join(
                part
                for part in (outcome.result.stderr, outcome.result.stdout)
                if part
            )
        )
        if not missing:
            return outcome, reports
        try:
            report = installer(missing)
        except Exception:
            logger.exception("automatic R package installation failed")
            return outcome, reports
        reports.append(report)
        if not report.ok:
            return outcome, reports
        retries += 1


def _execute_task(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    settings: Settings,
    llm: LLMProvider | None,
    user_msg: ProjectMessage,
    user_content: str | None,
    intent: str,
    extraction_degraded: bool,
    note: str | None,
) -> ProjectChatResult:
    roots = combined_roots(project.data_root, settings.allowed_root_list())
    trusted, artifact_by_path = _trusted_artifact_map(db, project.id)
    extra_notes: list[str] = []
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=extra_notes,
    )
    if extra_notes:
        note = _join_notes(note, *extra_notes)
    ctx_map = get_context_map(db, task.id)
    readiness = compute_readiness(
        contract, ctx_map, roots, trusted_paths=trusted
    )
    if not readiness.ready:
        task.state = "interview"

        question = next_question(contract, readiness)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"missing_fields": readiness.missing},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=readiness.missing,
            question=question,
            proposal=None,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=note,
        )

    raw_inputs: dict[str, str] = {}
    allowed_inputs: dict[str, Path] = {}
    artifact_inputs: dict[str, Path] = {}
    for key, raw_path in readiness.inputs.items():
        resolved = Path(raw_path)
        if raw_path in trusted:
            artifact_inputs[key] = resolved
            artifact_id = artifact_by_path.get(raw_path)
            raw_inputs[key] = (
                f"artifact:{artifact_id}" if artifact_id else raw_path
            )
        else:
            allowed_inputs[key] = resolved
            raw_inputs[key] = raw_path
    # Enforce allow-list for non-artifact inputs.
    ensure_allowed_files({k: str(v) for k, v in allowed_inputs.items()}, roots)
    inputs_resolved: dict[str, Path] = {**artifact_inputs, **allowed_inputs}

    task.state = "executing"
    clear_pending_proposal(db, project.id)
    db.flush()
    output_root = resolve_project_output_root(
        project.data_root,
        mode=settings.output_mode,
        dirname=settings.results_dirname,
        create=True,
    )
    legacy_r = rscript_path()
    required_r = _contract_required_r_packages(contract)
    legacy_missing_pkgs = (
        list(required_r) if legacy_r is None else _missing_contract_r_packages(contract)
    )
    env_manager = EnvManager(settings)
    env_res = env_manager.resolve(
        contract,
        legacy_missing=legacy_missing_pkgs,
        legacy_rscript=legacy_r,
    )
    if (
        env_res.backend == "mamba"
        and env_res.needs_create
        and getattr(settings, "analysis_env_autocreate", True)
    ):
        try:
            env_res = env_manager.ensure_env(
                contract,
                legacy_missing=legacy_missing_pkgs,
                legacy_rscript=legacy_r,
            )
        except Exception as exc:
            env_res.needs_create = False
            env_res.available = False
            env_res.reason = f"分析环境准备异常：{exc}"
        if env_res.available:
            note = _join_notes(
                note,
                f"analysis environment ready: profile={env_res.profile}",
            )
    if env_res.backend == "mamba" and not env_res.available:
        task.state = "failed"
        content = (
            "执行失败：分析环境准备失败："
            + (env_res.reason or "未知错误")
            + "\n可运行 `BioA --doctor` 检查 mamba/conda、网络与镜像配置，"
            "或设置 BIOA_ANALYSIS_ENV_BACKEND=legacy 使用当前 Rscript。"
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=content,
            payload={
                "task_id": task.id,
                "skill": contract.name,
                "error": "analysis_environment_failed",
                "analysis_environment": env_res.to_dict(),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=_join_notes(note, "analysis environment failed"),
        )
    if env_res.backend == "legacy" and legacy_r is None:
        task.state = "failed"
        content = "执行失败：" + reason_r_missing_message()
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=content,
            payload={
                "task_id": task.id,
                "skill": contract.name,
                "error": "r_runtime_missing",
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=_join_notes(note, "R runtime missing"),
        )

    preinstall_reports: list[PackageInstallReport] = []
    if (
        getattr(settings, "auto_install_r_packages", True)
        and env_res.backend != "mamba"
    ):
        missing_r_packages = _missing_contract_r_packages(contract)
        if missing_r_packages:
            try:
                pre_report = install_r_packages(
                    missing_r_packages, backend=getattr(settings, "pkg_backend", "auto")
                )
            except Exception as exc:  # keep task state persisting cleanly
                pre_report = PackageInstallReport(
                    requested=list(missing_r_packages),
                    failed=list(missing_r_packages),
                    reasons={name: f"自动安装异常：{exc}" for name in missing_r_packages},
                    error=f"自动安装异常：{exc}",
                )
            preinstall_reports.append(pre_report)
            if not pre_report.ok:
                task.state = "failed"
                content = (
                    "执行失败：缺少技能所需 R 包，自动安装未成功。\n"
                    + format_install_report(pre_report)
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task.id,
                    role="agent",
                    message_type="error",
                    content=content,
                    payload={
                        "task_id": task.id,
                        "skill": contract.name,
                        "error": "r_package_install_failed",
                    },
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state=task.state,
                    intent=intent,
                    action="confirm",
                    skill=contract.name,
                    task_id=task.id,
                    assistant=assistant,
                    context=list_project_context(db, project.id),
                    degraded=extraction_degraded,
                    note=_join_notes(note, "R package auto-install failed"),
                )
            note = _join_notes(
                note,
                "auto-installed required R packages: "
                + ", ".join(pre_report.installed or []),
            )

    def _install_missing_packages(pkgs: list[str]) -> PackageInstallReport:
        return install_r_packages(
            pkgs, backend=getattr(settings, "pkg_backend", "auto")
        )

    try:
        outcome, install_reports = _execute_with_r_package_install(
            lambda: execute_and_record(
                db,
                task,
                contract,
                inputs_resolved,
                readiness.params,
                settings.data_dir,
                confirmed_by="user_turn",
                trigger_message_id=user_msg.id,
                project_output_root=output_root,
                environment=env_res.to_dict(include_env=True),
            ),
            install=_install_missing_packages,
        )
    except (SkillContractError, ExecutionError) as exc:
        task.state = "failed"
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=f"执行失败：{exc}",
            payload={"task_id": task.id, "skill": contract.name},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=_join_notes(note, str(exc)),
        )

    execution = _execution_payload(outcome, task.id)
    artifacts = _run_artifacts_payload(outcome)
    install_notes = [
        format_install_report(r) for r in (*preinstall_reports, *install_reports)
    ]
    if not outcome.result.ok:
        task.state = "failed"
        stderr_tail = (outcome.result.stderr or "").strip()[-500:]
        stdout_tail = (outcome.result.stdout or "").strip()[-500:]
        detail = stderr_tail or stdout_tail
        log_path = outcome.workspace / "logs" / f"{contract.name}.log"
        if not log_path.is_file():
            log_path = outcome.run_workspace / "logs" / "run.log"
        content = (
            f"执行失败（exit_code={outcome.result.exit_code}）。"
            + (f"错误信息：{detail}" if detail else "请检查输入或参数后重试。")
            + f" 日志：{log_path}"
        )
        risk_warnings = _proposal_risk_warnings(contract, {"params": readiness.params})
        if risk_warnings:
            content += "\n\n" + "\n".join(
                f"⚠ 风险提示：{warning}" for warning in risk_warnings
            )
        if install_notes:
            content += "\n\nR 包自动安装尝试：\n" + "\n\n".join(install_notes)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=content,
            payload={"task_id": task.id, "skill": contract.name},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            outcome=outcome,
            execution=execution,
            artifacts=artifacts,
            degraded=extraction_degraded,
            note=_join_notes(note, *install_notes),
        )
    if install_notes:
        note = _join_notes(note, *install_notes)

    task.state = "completed"
    recorded = record_run_artifacts_in_memory(
        db,
        project_id=project.id,
        task_id=task.id,
        skill=contract.name,
        artifacts=outcome.result.artifacts,
        workspace=outcome.workspace,
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="last_run_id",
        value=outcome.run_id,
        status="file_verified",
        source="execution",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"latest_run:{contract.name}",
        value={
            "run_id": outcome.run_id,
            "task_id": task.id,
            "skill": contract.name,
            "params": outcome.result.params,
        },
        status="file_verified",
        source="execution",
    )
    if getattr(outcome, "result_id", None):
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"latest_result_id:{contract.name}",
            value=outcome.result_id,
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"latest_result:{contract.name}",
            value={
                "result_id": outcome.result_id,
                "dataset_id": getattr(outcome, "dataset_id", None),
                "skill": contract.name,
                "run_id": outcome.run_id,
            },
            status="file_verified",
            source="execution",
        )
    update_memory_after_run(
        db,
        project_id=project.id,
        task_id=task.id,
        skill=contract.name,
        inputs={k: str(v) for k, v in readiness.inputs.items()},
        raw_inputs=raw_inputs,
        params=outcome.result.params,
        summary=outcome.summary,
        artifacts=recorded,
    )
    _record_expression_suggestion(db, project.id, outcome.summary)
    preview = _preview_table(contract, outcome.run_workspace)
    artifact_names = [a.artifact for a in outcome.result.artifacts]
    text, interpret_degraded, interpret_note = interpret_result(
        skill=contract.name,
        summary=outcome.summary,
        artifact_names=artifact_names,
        preview=preview,
        provider=None if isinstance(llm, DisabledProvider) else llm,
        user_message=user_content,
        skill_instructions=contract.instructions or None,
    )
    if contract.name == "differential_expression":
        warning_text = format_summary_warnings(outcome.summary)
        if warning_text and warning_text not in text:
            text = text.rstrip() + "\n\n" + warning_text + "。"
    followup_question: str | None = None
    followup_info: dict[str, Any] | None = None
    if contract.handoff:
        prepared = _prepare_skill_handoffs(
            db, project=project, outcome=outcome, settings=settings
        )
        if prepared is not None:
            followup_question, followup_info = prepared
            text = text + "\n\n" + followup_question
    if contract.name == "geo_download":
        sm_path = next(
            (a["path"] for a in artifacts if a.get("artifact") == "series_matrix"),
            None,
        )
        has_expr = _series_matrix_has_expression(sm_path) if sm_path else None
        supp_names = [
            str(a.get("artifact", "")).split(":", 1)[-1]
            for a in artifacts
            if str(a.get("artifact", "")).startswith("supplementary:")
        ]
        if has_expr is False:
            guidance = "注意：主 series matrix 只有样本元数据（不含表达矩阵）。"
            if supp_names:
                guidance += (
                    f"补充文件 {', '.join(supp_names[:3])} 可作为下游 counts 矩阵。"
                )
            guidance += (
                "下一步可以先拆分 series matrix 提取样本元数据并按分组字段生成分组表，"
                "再结合补充 counts 做差异分析。"
            )
            text = text + "\n\n" + guidance
    payload: dict[str, Any] = {
        "task_id": task.id,
        "skill": contract.name,
        "summary": outcome.summary,
        "artifacts": artifacts,
        "degraded": interpret_degraded,
    }
    if followup_info is not None:
        payload["followup"] = followup_info
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="result",
        content=text,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent=intent,
        action="confirm",
        skill=contract.name,
        task_id=task.id,
        assistant=assistant,
        question=followup_question,
        context=list_project_context(db, project.id),
        outcome=outcome,
        execution=execution,
        artifacts=artifacts,
        degraded=extraction_degraded or interpret_degraded,
        note=_join_notes(note, interpret_note),
    )


def _fill_missing_inputs_with_llm(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    files: list[dict[str, Any]],
    roots: list[str],
    provider: LLMProvider | None,
    user_message: str | None,
    notes: list[str],
) -> None:
    """Use the LLM to semantically map discovered files to still-missing inputs."""
    if provider is None or isinstance(provider, DisabledProvider) or not files:
        return
    trusted, _ = _trusted_artifact_map(db, project.id)
    ctx_map = get_context_map(db, task.id)
    missing_keys: list[str] = []
    for key, spec in contract.inputs.items():
        if not spec.required:
            continue
        row = ctx_map.get(key)
        value = (row.value_json or {}).get("value") if row is not None else None
        present = (
            row is not None
            and isinstance(value, str)
            and path_matches_input_spec(spec, value)
            and (path_is_allowed(value, roots) or value in trusted)
        )
        if not present:
            missing_keys.append(key)
    if not missing_keys:
        return
    matched, note = match_inputs_with_llm(
        contract,
        files,
        provider,
        user_message=user_message,
        only_keys=missing_keys,
    )
    required = set(required_keys(contract))
    for key, path in matched.items():
        found = find_mentioned_file(files, path)
        evidence = found["rel_path"] if found else path
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=path,
            status="user_confirmed",
            source="llm_discovery",
            evidence=f"LLM matched discovered file: {evidence}",
            is_required=key in required,
        )
        notes.append(f"LLM matched input {key}: {evidence}")
    if note:
        notes.append(note)


def _resume_task_after_data_root(
    db: Session,
    *,
    project: Project,
    pending: dict[str, Any],
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    path_prefix: str,
    note: str | None,
    provider: LLMProvider | None = None,
    settings: Settings | None = None,
) -> ProjectChatResult:
    """Continue a pending task once the user confirms the data directory."""
    task = db.get(Task, pending["task_id"])
    if task is None:
        clear_pending_proposal(db, project.id)
        question = "待确认的任务不存在，请重新描述你的分析需求。"
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="text",
            content=question,
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="idle",
            intent="run_analysis",
            action="message",
            skill=None,
            task_id=None,
            assistant=assistant,
            question=question,
            context=list_project_context(db, project.id),
        )
    if pending.get("workflow") or pending.get("skill") == _WORKFLOW_SKILL_MARKER:
        request_text = get_project_value(
            db, project.id, f"workflow_request:{task.id}"
        ) or (task.title or "")
        return _continue_workflow_planning(
            db,
            project=project,
            task=task,
            registry=registry,
            files=files,
            roots=roots,
            settings=settings or getattr(project, "_bioa_settings", None),
            provider=provider,
            request_text=request_text,
            notes=[note] if note else [],
        )
    contract = registry.get(pending["skill"])
    task.state = "understanding"
    task.analysis_type = contract.name
    required = set(required_keys(contract))
    notes: list[str] = [note] if note else []
    ctx_map = get_context_map(db, task.id)

    # Fill missing or stale required inputs by re-running deterministic
    # discovery against the newly confirmed data directory.
    for key in contract.inputs:
        row = ctx_map.get(key)
        value = (row.value_json or {}).get("value") if row is not None else None
        valid = (
            row is not None
            and row.status in ("file_verified", "user_confirmed")
            and isinstance(value, str)
            and path_matches_input_spec(contract.inputs[key], value)
            and path_is_allowed(value, roots)
        )
        if valid:
            continue
        matched = match_inputs_from_files(contract, files, key=key)
        if key not in matched:
            continue
        found = find_mentioned_file(files, matched[key])
        ctx_map[key] = upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=matched[key],
            status="user_confirmed",
            source="discovery",
            evidence=found["rel_path"] if found else matched[key],
            is_required=key in required,
        )
        notes.append(
            f"auto-discovered input {key}: "
            f"{(found['rel_path'] if found else matched[key])}"
        )

    # Inherit known parameters from durable project memory.
    memory_ctx = {row.field_key: row for row in list_project_context(db, project.id)}
    for key, spec in contract.params.items():
        if key in ctx_map:
            continue
        mem_row = memory_ctx.get(f"param:{key}")
        if mem_row is None:
            continue
        value = (mem_row.value_json or {}).get("value")
        if value is None or not _param_ok(spec, value):
            continue
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=value,
            status="user_confirmed",
            source="project_context",
            evidence="inherited from project context",
            is_required=key in required,
        )

    _fill_missing_inputs_with_llm(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        roots=roots,
        provider=provider,
        user_message=None,
        notes=notes,
    )
    if settings is not None:
        _derive_group_from_series_matrix(
            db,
            project=project,
            task=task,
            contract=contract,
            files=files,
            user_content=None,
            settings=settings,
            notes=notes,
        )

    trusted, _ = _trusted_artifact_map(db, project.id)
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=notes,
    )
    ctx_map = get_context_map(db, task.id)
    result_settings = settings
    if result_settings is None:
        try:
            from bioa.core.config import get_settings

            result_settings = get_settings()
        except Exception:  # pragma: no cover - defensive
            result_settings = None
    if result_settings is not None:
        readiness, proposal, adaptation_blocked = _proposal_from_context(
            db,
            project=project,
            task=task,
            contract=contract,
            ctx_map=ctx_map,
            roots=roots,
            trusted=trusted,
            settings=result_settings,
            notes=notes,
            provider=provider,
        )
    else:
        readiness = compute_readiness(contract, ctx_map, roots, trusted_paths=trusted)
        proposal = build_proposal(contract, readiness) if readiness.ready else None
        if proposal is not None:
            risk_warnings = _proposal_risk_warnings(contract, proposal)
            if risk_warnings:
                proposal["warnings"] = risk_warnings
        adaptation_blocked = None
    note_text = _join_notes(*notes)

    if adaptation_blocked:
        task.state = "interview"
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=path_prefix + adaptation_blocked,
            payload={"missing_fields": [], "adaptation_blocked": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_analysis",
            action="message",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=[],
            question=path_prefix + adaptation_blocked,
            context=list_project_context(db, project.id),
            note=note_text,
        )

    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="approval_request",
            content=path_prefix + _proposal_text(proposal, contract.description),
            payload={"proposal": proposal},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_analysis",
            action="message",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            proposal=proposal,
            context=list_project_context(db, project.id),
            note=note_text,
        )

    task.state = "interview"
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_task_id",
        value=task.id,
        status="user_confirmed",
        source="agent",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_skill",
        value=contract.name,
        status="user_confirmed",
        source="agent",
    )

    question = path_prefix + next_question(contract, readiness)
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="question",
        content=question,
        payload={"missing_fields": readiness.missing},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent="run_analysis",
        action="message",
        skill=contract.name,
        task_id=task.id,
        assistant=assistant,
        missing_fields=readiness.missing,
        question=question,
        context=list_project_context(db, project.id),
        note=note_text,
    )


_FILE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])("
    r"/(?:[^\s,;'\"()，。、；：！？\u4e00-\u9fff]+)"
    r"|[A-Za-z0-9_][A-Za-z0-9_./-]*\."
    r"(?:csv|tsv|txt|gmt|json|md|xlsx|rds|h5ad)"
    r"(?!\.gz)(?:\.gz)?"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _handle_r_runtime_request(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any] | None,
    content: str | None,
    settings: Settings | None = None,
) -> ProjectChatResult:
    script = rscript_path()
    runtime_profile: str | None = None
    if not script and settings is not None:
        hit = EnvManager(settings).existing_profile_rscript()
        if hit:
            script, runtime_profile = hit
    if script:
        from bioa.execution.r_runtime import detect_r_version

        version = detect_r_version(script) or "R"
        profile_note = f"，profile={runtime_profile}" if runtime_profile else ""
        reply = (
            f"当前环境已安装 R 运行时：{script}（{version}{profile_note}）。\n"
            "如需安装分析所需的 R 包，可以说“帮我安装 R 包 xxx”，"
            "或运行 `BioA --install-r-packages`。"
        )
        payload = {"intent": "r_runtime_help", "r_available": True}
        note = "R runtime already available"
    else:
        reply = reason_r_missing_message()
        payload = {"intent": "r_runtime_help", "r_available": False}
        note = "R runtime missing; returned installation guidance"
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=pending["task_id"] if pending else None,
        role="agent",
        message_type="text",
        content=reply,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=pending["state"] if pending else "idle",
        intent="r_runtime_help",
        action="message",
        skill=pending["skill"] if pending else None,
        task_id=pending["task_id"] if pending else None,
        assistant=assistant,
        context=list_project_context(db, project.id),
        degraded=False,
        note=note,
    )


def _handle_r_package_install(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any] | None,
    packages: list[str],
    note: str | None = None,
) -> ProjectChatResult:
    """Install requested R packages and persist the conversation outcome."""
    requested = [str(p).strip() for p in packages if str(p).strip()]
    if not requested:
        question = (
            "请告诉我要安装哪些 R 包（例如：安装 R 包 pROC，"
            "或一次安装多个：安装 pROC 和 ggplot2）。"
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"intent": "install_r_package", "missing_fields": ["packages"]},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=pending["state"] if pending else "idle",
            intent="install_r_package",
            action="message",
            skill=None,
            task_id=None,
            assistant=assistant,
            missing_fields=["packages"],
            question=question,
            context=list_project_context(db, project.id),
            degraded=False,
            note=_join_notes(note, "no R package names provided"),
        )

    try:
        report: PackageInstallReport = install_r_packages(requested)
    except Exception as exc:  # keep the conversation alive on installer errors
        logger.exception("R package installation failed unexpectedly")
        report = PackageInstallReport(
            requested=requested,
            failed=list(requested),
            reasons={name: f"安装过程异常：{exc}" for name in requested},
            error=f"安装过程异常：{exc}",
        )
    text = format_install_report(report)
    payload = {
        "intent": "install_r_package",
        "packages": requested,
        "installed": report.installed,
        "already_present": report.already_present,
        "failed": report.failed,
        "versions": report.versions,
        "reasons": report.reasons,
        "conflict": report.conflict,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        role="agent",
        message_type="text" if report.ok else "error",
        content=text,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=pending["state"] if pending else "idle",
        intent="install_r_package",
        action="message",
        skill=None,
        task_id=None,
        assistant=assistant,
        context=list_project_context(db, project.id),
        degraded=False,
        note=_join_notes(
            note,
            f"R package install ok={report.ok}: "
            f"installed={report.installed}, already={report.already_present}, "
            f"failed={report.failed}",
        ),
    )


def _find_inspection_target(
    content: str | None,
    files: list[dict[str, Any]],
    roots: list[str],
) -> Path | None:
    text = content or ""
    lower = text.lower()
    # 1) explicit path or filename token in the message
    for match in _FILE_REF_RE.finditer(text):
        token = match.group(1).strip().rstrip(".,;:)]}>，。；：！？）】").strip("'\"")
        if not token:
            continue
        if token.startswith("/"):
            candidate = Path(token)
            if candidate.is_file() and path_is_allowed(candidate, roots):
                return candidate.resolve()
        else:
            found = find_mentioned_file(files, token)
            if found is not None:
                candidate = Path(found["path"])
                if candidate.is_file() and path_is_allowed(candidate, roots):
                    return candidate.resolve()
    # 2) discovered filename mentioned bare anywhere in the message
    for item in sorted(files, key=lambda f: -len(f["name"])):
        if item["name"].lower() in lower:
            candidate = Path(item["path"])
            if candidate.is_file() and path_is_allowed(candidate, roots):
                return candidate.resolve()
    return None


def _handle_question(
    db: Session,
    project: Project,
    *,
    extraction: ProjectExtraction,
    content: str | None,
    memory: dict[str, Any],
    pending: dict[str, Any] | None,
) -> ProjectChatResult:
    answer = extraction.answer
    note = extraction.note
    degraded = extraction.degraded
    if not answer:
        answer = deterministic_answer(content, memory, project_name=project.name)
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=pending["task_id"] if pending else None,
        role="agent",
        message_type="text",
        content=answer,
        payload={
            "intent": "question",
            "skill": extraction.skill,
            "llm": not degraded,
        },
    )
    db.commit()
    state = pending["state"] if pending else "idle"
    return ProjectChatResult(
        project_id=project.id,
        state=state,
        intent="question",
        action="message",
        skill=extraction.skill,
        task_id=pending["task_id"] if pending else memory.get("last_task_id"),
        assistant=assistant,
        context=list_project_context(db, project.id),
        degraded=degraded,
        note=note,
    )


def _data_interview_state(
    db: Session, project_id: str, pending: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not pending:
        return None
    state = get_project_value(db, project_id, f"data_interview:{pending['task_id']}")
    if isinstance(state, dict) and state.get("question_id"):
        return state
    return None


def _apply_data_interview_answer(
    db: Session,
    *,
    project: Project,
    state: dict[str, Any],
    contract: SkillContract,
    content: str,
) -> tuple[bool, str | None, list[str]]:
    """Record a user's answer to a DataInterviewer question into task context.

    Returns ``(ok, retry_message, notes)``.
    """
    task_id = str(state.get("task_id"))
    field = str(state.get("field") or state.get("question_id") or "")
    qid = str(state.get("question_id") or field)
    required = set(required_keys(contract))
    notes: list[str] = []
    if qid == "expression_scale" or field == "expression_scale":
        scale = parse_scale_answer(content)
        if scale is None:
            return (
                False,
                "未能识别表达量尺度。请回复 counts / tpm / fpkm / logcpm / other（或“原始 counts”“TPM”等）。",
                notes,
            )
        upsert_field(
            db,
            task_id=task_id,
            key="expression_type",
            value=scale,
            status="user_confirmed",
            source="data_interview",
            evidence=f"user clarification: {content}",
            is_required="expression_type" in required,
        )
        notes.append(f"data interview confirmed expression_type={scale}")
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        return True, None, notes

    if qid == "experimental_design" or field == "experimental_design":
        design = DataInterviewer._parse_design(content)  # noqa: SLF001 - deterministic parser
        if not design.get("parsed") or not design.get("groups"):
            return (
                False,
                "请说明样本分组，例如：treated: S1,S2; control: S3,S4。",
                notes,
            )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"data_design:{task_id}",
            value=design,
            status="user_confirmed",
            source="data_interview",
            evidence=f"user clarification: {content}",
        )
        notes.append("data interview confirmed experimental_design")
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        return True, None, notes

    if qid == "method_compatibility" or field == "method_compatibility":
        action = parse_method_compat_answer(content)
        if action is None:
            return (
                False,
                "请选择：改用 limma（推荐）/ 仍按原方法执行并标注探索性 / 修改表达尺度。",
                notes,
            )
        if action == "switch_to_limma":
            upsert_field(
                db,
                task_id=task_id,
                key="method",
                value="limma",
                status="user_confirmed",
                source="data_interview",
                evidence="user chose limma after scale/method compatibility check",
                is_required="method" in required,
            )
            compat_value = "switched_to_limma"
            notes.append("data interview switched method to limma")
        elif action == "continue_exploratory":
            if "inference_type" in contract.params:
                upsert_field(
                    db,
                    task_id=task_id,
                    key="inference_type",
                    value="exploratory",
                    status="user_confirmed",
                    source="data_interview",
                    evidence="user kept count-based method on non-count input; marked exploratory",
                    is_required="inference_type" in required,
                )
            compat_value = "exploratory_confirmed"
            notes.append("data interview kept method as exploratory")
        else:  # change_scale
            upsert_field(
                db,
                task_id=task_id,
                key="expression_type",
                value=None,
                status="missing",
                source="data_interview",
                evidence="user requested to change expression scale",
                is_required="expression_type" in required,
            )
            delete_project_field(db, project.id, f"data_compat:{task_id}")
            notes.append("data interview requested expression scale correction")
            delete_project_field(db, project.id, f"data_interview:{task_id}")
            return True, None, notes
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"data_compat:{task_id}",
            value=compat_value,
            status="user_confirmed",
            source="data_interview",
        )
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        return True, None, notes

    delete_project_field(db, project.id, f"data_interview:{task_id}")
    return True, None, notes


def _resume_task_after_data_interview(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    notes: list[str] | None = None,
) -> ProjectChatResult:
    """Recompute readiness/proposal for a single-skill task after data clarification."""
    task.state = "understanding"
    task.analysis_type = contract.name
    turn_notes: list[str] = list(notes or [])
    trusted, _ = _trusted_artifact_map(db, project.id)
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=turn_notes,
    )
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, blocked_question = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=contract,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=turn_notes,
        provider=provider,
    )
    note = _join_notes(*turn_notes)
    if blocked_question:
        task.state = "interview"
        upsert_project_field(db, project_id=project.id, key="pending_task_id", value=task.id,
                             status="user_confirmed", source="agent")
        upsert_project_field(db, project_id=project.id, key="pending_skill", value=contract.name,
                             status="user_confirmed", source="agent")
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="question", content=blocked_question,
            payload={"missing_fields": [], "adaptation_blocked": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="clarify_dataset",
            action="message", skill=contract.name, task_id=task.id,
            assistant=assistant, missing_fields=[], question=blocked_question,
            context=list_project_context(db, project.id), note=note,
        )
    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        upsert_project_field(db, project_id=project.id, key="pending_task_id", value=task.id,
                             status="user_confirmed", source="agent")
        upsert_project_field(db, project_id=project.id, key="pending_skill", value=contract.name,
                             status="user_confirmed", source="agent")
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="approval_request",
            content=_proposal_text(proposal, contract.description),
            payload={"proposal": proposal},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="modify_analysis",
            action="message", skill=contract.name, task_id=task.id,
            assistant=assistant, proposal=proposal,
            context=list_project_context(db, project.id), note=note,
        )
    task.state = "interview"
    upsert_project_field(db, project_id=project.id, key="pending_task_id", value=task.id,
                         status="user_confirmed", source="agent")
    upsert_project_field(db, project_id=project.id, key="pending_skill", value=contract.name,
                         status="user_confirmed", source="agent")
    question = next_question(contract, readiness)
    assistant = add_project_message(
        db, project_id=project.id, task_id=task.id, role="agent",
        message_type="question", content=question,
        payload={"missing_fields": readiness.missing},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id, state=task.state, intent="modify_analysis",
        action="message", skill=contract.name, task_id=task.id,
        assistant=assistant, missing_fields=list(readiness.missing),
        question=question, context=list_project_context(db, project.id), note=note,
    )


def _handle_data_interview_answer_turn(
    db: Session,
    *,
    project: Project,
    pending: dict[str, Any],
    state: dict[str, Any],
    content: str,
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    artifacts: list[dict[str, Any]],
    memory: dict[str, Any],
    memory_ctx: dict[str, Any],
    settings: Settings,
    provider: LLMProvider | None,
) -> ProjectChatResult:
    import bioa.agent.project_chat as _self  # late-bound for test monkeypatching

    task_id = str(state.get("task_id") or pending["task_id"])
    task = db.get(Task, task_id)
    if task is None:
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="text",
            content="待澄清的任务不存在，请重新描述你的分析需求。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="idle", intent="clarify_dataset", action="message",
            skill=None, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    is_workflow = bool(pending.get("workflow")) or str(task.analysis_type or "").startswith("workflow_")
    contract_name = "differential_expression" if is_workflow else pending["skill"]
    contract = registry.get(contract_name)
    ok, retry_message, notes = _apply_data_interview_answer(
        db, project=project, state=state, contract=contract, content=content
    )
    if not ok:
        question = _self.format_data_question_from_state(state)
        prompt = f"{question}\n\n{retry_message}" if retry_message else question
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="question", content=prompt,
            payload={"data_interview": True, "field": state.get("field")},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="interview", intent="clarify_dataset",
            action="message", skill=contract_name, task_id=task.id,
            assistant=assistant, question=prompt,
            context=list_project_context(db, project.id),
            note="data interview answer not understood; re-asked",
        )
    if is_workflow:
        request_text = get_project_value(db, project.id, f"workflow_request:{task.id}")
        if not isinstance(request_text, str) or not request_text.strip():
            request_text = content
        return _continue_workflow_planning(
            db,
            project=project,
            task=task,
            registry=registry,
            files=files,
            roots=roots,
            settings=settings,
            provider=provider,
            request_text=f"{request_text}\n{content}",
            notes=notes,
        )
    return _resume_task_after_data_interview(
        db,
        project=project,
        task=task,
        contract=contract,
        roots=roots,
        settings=settings,
        provider=provider,
        notes=notes,
    )


def format_data_question_from_state(state: dict[str, Any]) -> str:
    """Re-render a stored DataInterviewer question (used on unparsed answers)."""
    from bioa.data.interview import ClarificationQuestion

    question = ClarificationQuestion(
        id=str(state.get("question_id") or ""),
        field=str(state.get("field") or ""),
        question=str(state.get("question") or "请确认数据信息。"),
        options=list(state.get("options") or []),
        reason=state.get("reason"),
    )
    return format_data_question(question)


# ---------------------------------------------------------------------------
# Workflow integration (Phase 7 in conversational main flow)
# ---------------------------------------------------------------------------

_WORKFLOW_LABEL = "workflow_bulk_rnaseq"


def _is_workflow_request(content: str | None) -> bool:
    text = (content or "").strip().lower()
    if not text:
        return False
    if any(k in text for k in ("工作流", "workflow", "pipeline", "完整流程", "全流程", "标准流程", "一键分析")):
        return True
    if re.search(r"(完整|全|标准|一键).{0,20}流程", text):
        return True
    if "流程" in text and any(k in text for k in ("差异", "富集", "gsea", "bulk", "rna-seq", "rnaseq", "可视化")):
        return True
    return False


def _is_workflow_resume_request(content: str | None) -> bool:
    text = (content or "").strip().lower()
    if not text:
        return False
    return any(
        k in text
        for k in ("继续工作流", "重试工作流", "恢复工作流", "继续执行工作流", "resume workflow", "retry workflow")
    )


def _workflow_state_dir(settings: Settings, project_id: str) -> Path:
    return Path(settings.data_dir) / "workspaces" / project_id / "workflows"


def _build_workflow_plan(
    registry: SkillRegistry,
    primary_proposal: dict[str, Any],
    research_question: str,
) -> WorkflowPlan | None:
    if "differential_expression" not in registry:
        return None
    steps: list[dict[str, Any]] = []
    primary_inputs = dict(primary_proposal.get("inputs") or {})
    primary_params = dict(primary_proposal.get("params") or {})
    for key, value in (primary_proposal.get("defaults") or {}).items():
        primary_params.setdefault(key, value)

    explore_added = False
    if "explore_data" in registry:
        explore_contract = registry.get("explore_data")
        explore_inputs = {k: v for k, v in primary_inputs.items() if k in explore_contract.inputs}
        if all(
            not spec.required or key in explore_inputs
            for key, spec in explore_contract.inputs.items()
        ):
            steps.append({
                "step_id": "explore",
                "skill": "explore_data",
                "title": "Data exploration",
                "inputs": explore_inputs,
                "parameters": {},
            })
            explore_added = True

    de_contract = registry.get("differential_expression")
    de_inputs = {k: v for k, v in primary_inputs.items() if k in de_contract.inputs}
    steps.append({
        "step_id": "de",
        "skill": "differential_expression",
        "title": "Differential expression",
        "depends_on": ["explore"] if explore_added else [],
        "inputs": de_inputs,
        "parameters": primary_params,
    })

    downstream = (
        ("enrichment", "enrichment_analysis", "Enrichment analysis"),
        ("gsea", "gsea_prerank", "GSEA"),
        ("visualize", "visualize_de", "Visualization"),
    )
    for step_id, skill_name, title in downstream:
        if skill_name not in registry:
            continue
        contract = registry.get(skill_name)
        step_inputs: dict[str, str] = {}
        ok = True
        for key, spec in contract.inputs.items():
            if not spec.required:
                continue
            if key == "de_result" or "de_result" in str(spec.format or ""):
                step_inputs[key] = "@de:de_result"
            else:
                ok = False
                break
        if not ok:
            continue
        steps.append({
            "step_id": step_id,
            "skill": skill_name,
            "title": title,
            "depends_on": ["de"],
            "inputs": step_inputs,
            "parameters": {},
        })
    try:
        return build_workflow_plan(
            research_question=research_question or "Bulk RNA-seq workflow",
            steps=steps,
            context={"template": "bulk_rnaseq"},
        )
    except Exception:
        logger.exception("failed to build bulk rnaseq workflow plan")
        return None


def _workflow_card_text(plan: WorkflowPlan, primary_proposal: dict[str, Any]) -> str:
    lines = [
        "BioA Workflow Plan",
        "",
        f"Task: {plan.research_question or 'Bulk RNA-seq workflow'}",
        f"Selected Workflow: {_WORKFLOW_LABEL}",
        "Steps:",
    ]
    for idx, step in enumerate(plan.steps, start=1):
        dep = f"（depends on {', '.join(step.depends_on)}）" if step.depends_on else ""
        lines.append(f"{idx}. {step.step_id}: {step.skill} — {step.title}{dep}")
    primary_card = primary_proposal.get("plan_card")
    if isinstance(primary_card, str) and primary_card.strip():
        lines.append("")
        lines.append("Primary step details (differential_expression):")
        lines.append(primary_card)
    return "\n".join(lines)


def _format_workflow_proposal_text(
    proposal: dict[str, Any], plan: WorkflowPlan, description: str | None = None
) -> str:
    return _proposal_text(proposal, description or "完整 bulk RNA-seq 工作流")


def _workflow_plan_payload(plan: WorkflowPlan) -> dict[str, Any]:
    return {
        "template": "bulk_rnaseq",
        "workflow_id": plan.workflow_id,
        "research_question": plan.research_question,
        "steps": [
            {
                "step_id": step.step_id,
                "skill": step.skill,
                "title": step.title,
                "depends_on": list(step.depends_on),
                "parameters": dict(step.parameters),
                "inputs": dict(step.inputs),
            }
            for step in plan.steps
        ],
    }


def _handle_workflow_request(
    db: Session,
    *,
    project: Project,
    content: str | None,
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    pending: dict[str, Any] | None,
    explicit_skill: str | None,
) -> ProjectChatResult:
    if explicit_skill is not None:
        raise ValueError("workflow request cannot combine with explicit skill")
    if "differential_expression" not in registry:
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="text",
            content="当前技能库缺少 differential_expression，无法规划 bulk RNA-seq 工作流。",
            payload={"intent": "run_workflow"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="idle", intent="run_workflow", action="message",
            skill=None, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    if pending is not None and not pending.get("workflow"):
        _cancel_pending(db, project.id, pending)
        pending = None
    if pending is not None and pending.get("workflow"):
        task = db.get(Task, pending["task_id"])
        if task is None:
            clear_pending_proposal(db, project.id)
            pending = None
    if pending is not None and pending.get("workflow"):
        task = db.get(Task, pending["task_id"])
        request_text = get_project_value(db, project.id, f"workflow_request:{task.id}") or content or ""
        request_text = f"{request_text}\n{content or ''}".strip()
    else:
        task = Task(
            project_id=project.id,
            title=((content or "bulk RNA-seq workflow").strip()[:80] or "workflow"),
            analysis_type=_WORKFLOW_LABEL,
            state="understanding",
        )
        db.add(task)
        db.flush()
        db.refresh(task)
        request_text = (content or "运行完整 bulk RNA-seq 工作流").strip()
    return _continue_workflow_planning(
        db,
        project=project,
        task=task,
        registry=registry,
        files=files,
        roots=roots,
        settings=settings,
        provider=provider,
        request_text=request_text,
        notes=[],
    )


def _continue_workflow_planning(
    db: Session,
    *,
    project: Project,
    task: Task,
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    request_text: str,
    notes: list[str] | None = None,
) -> ProjectChatResult:
    notes = list(notes or [])
    task.analysis_type = _WORKFLOW_LABEL
    task.state = "understanding"
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"workflow_request:{task.id}",
        value=request_text,
        status="user_confirmed",
        source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_task_id", value=task.id,
        status="user_confirmed", source="agent",
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
        status="user_confirmed", source="agent",
    )
    if "differential_expression" not in registry:
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content="当前技能库缺少 differential_expression，无法规划工作流。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    primary = registry.get("differential_expression")
    trusted, _ = _trusted_artifact_map(db, project.id)
    memory_ctx = {row.field_key: row for row in list_project_context(db, project.id)}
    artifacts = artifact_catalog(db, project.id)
    previous_skill = memory_ctx.get("last_skill")
    last_skill = (
        (previous_skill.value_json or {}).get("value")
        if previous_skill is not None
        else None
    )

    extraction = rule_project_extraction(
        request_text,
        registry=registry,
        pending=None,
        last_skill=last_skill,
        files=files,
        explicit_skill="differential_expression",
    )
    _apply_extraction(
        db,
        project=project,
        task=task,
        contract=primary,
        extraction=extraction,
        attachment_paths={},
        roots=roots,
        files=files,
        notes=notes,
        trusted=trusted,
    )

    required = set(required_keys(primary))
    ctx_map = get_context_map(db, task.id)
    for key, spec in primary.inputs.items():
        row = ctx_map.get(key)
        value = (row.value_json or {}).get("value") if row is not None else None
        valid = (
            row is not None
            and row.status in ("file_verified", "user_confirmed")
            and isinstance(value, str)
            and path_matches_input_spec(spec, value)
            and (path_is_allowed(value, roots) or value in trusted)
        )
        if valid:
            continue
        matched = match_inputs_from_files(primary, files, key=key)
        if key not in matched:
            continue
        found = find_mentioned_file(files, matched[key])
        ctx_map[key] = upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=matched[key],
            status="user_confirmed",
            source="discovery",
            evidence=found["rel_path"] if found else matched[key],
            is_required=key in required,
        )
        notes.append(
            f"workflow auto-discovered input {key}: {found['rel_path'] if found else matched[key]}"
        )

    _inherit_project_context(
        db,
        project=project,
        task=task,
        contract=primary,
        roots=roots,
        files=files,
        artifacts=artifacts,
        memory_ctx=memory_ctx,
        notes=notes,
    )
    _maybe_infer_expression_type(
        db, task=task, contract=primary, roots=roots, trusted=trusted, notes=notes
    )
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, blocked_question = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=primary,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=notes,
        provider=provider,
    )
    note_text = _join_notes(*notes)
    if blocked_question:
        task.state = "interview"
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
            status="user_confirmed", source="agent",
        )
        data_state = _data_interview_state(
            db, project.id, {"task_id": task.id, "skill": _WORKFLOW_SKILL_MARKER}
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=blocked_question,
            payload={
                "missing_fields": [],
                "adaptation_blocked": True,
                "data_interview": data_state is not None,
                "workflow": True,
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_workflow",
            action="message",
            skill=_WORKFLOW_LABEL,
            task_id=task.id,
            assistant=assistant,
            missing_fields=[],
            question=blocked_question,
            context=list_project_context(db, project.id),
            note=note_text,
        )
    if not (readiness.ready and proposal is not None):
        task.state = "interview"
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
            status="user_confirmed", source="agent",
        )
        question = next_question(primary, readiness)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"missing_fields": list(readiness.missing), "workflow": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_workflow",
            action="message",
            skill=_WORKFLOW_LABEL,
            task_id=task.id,
            assistant=assistant,
            missing_fields=list(readiness.missing),
            question=question,
            context=list_project_context(db, project.id),
            note=note_text,
        )

    plan = _build_workflow_plan(registry, proposal, request_text)
    if plan is None:
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content="无法基于当前技能库与输入构建 bulk RNA-seq 工作流。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id), note=note_text,
        )

    wf_proposal = dict(proposal)
    wf_proposal["skill"] = _WORKFLOW_LABEL
    wf_proposal["workflow"] = _workflow_plan_payload(plan)
    wf_proposal["plan_card"] = _workflow_card_text(plan, proposal)
    wf_warnings = list(proposal.get("warnings") or [])
    wf_warnings.append(
        f"工作流包含 {len(plan.steps)} 个步骤（{' -> '.join(s.skill for s in plan.steps)}）；"
        "任一步骤失败将停止其下游步骤，已完成步骤的结果会保留，可回复“继续工作流”从断点恢复。"
    )
    wf_proposal["warnings"] = wf_warnings

    upsert_project_field(
        db,
        project_id=project.id,
        key=f"pending_workflow_plan:{task.id}",
        value=plan.model_dump(mode="json"),
        status="file_verified",
        source="workflow",
    )
    task.state = "awaiting_execution_approval"
    upsert_project_field(
        db, project_id=project.id, key="pending_task_id", value=task.id,
        status="user_confirmed", source="agent",
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
        status="user_confirmed", source="agent",
    )
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="approval_request",
        content=_format_workflow_proposal_text(wf_proposal, plan),
        payload={"proposal": wf_proposal, "workflow": plan.summary()},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent="run_workflow",
        action="message",
        skill=_WORKFLOW_LABEL,
        task_id=task.id,
        assistant=assistant,
        proposal=wf_proposal,
        context=list_project_context(db, project.id),
        note=note_text,
    )


def _resolve_workflow_step_environment(
    settings: Settings, contract: SkillContract
) -> tuple[dict[str, Any] | None, str | None]:
    legacy_r = rscript_path()
    required_r = _contract_required_r_packages(contract)
    legacy_missing = list(required_r) if legacy_r is None else _missing_contract_r_packages(contract)
    env_manager = EnvManager(settings)
    env_res = env_manager.resolve(
        contract, legacy_missing=legacy_missing, legacy_rscript=legacy_r
    )
    if (
        env_res.backend == "mamba"
        and env_res.needs_create
        and getattr(settings, "analysis_env_autocreate", True)
    ):
        try:
            env_res = env_manager.ensure_env(
                contract, legacy_missing=legacy_missing, legacy_rscript=legacy_r
            )
        except Exception as exc:
            env_res.available = False
            env_res.needs_create = False
            env_res.reason = f"分析环境准备异常：{exc}"
    if env_res.backend == "mamba" and not env_res.available:
        return None, f"分析环境 profile={env_res.profile!r} 不可用：{env_res.reason}"
    if env_res.backend == "legacy" and legacy_r is None:
        return None, reason_r_missing_message()
    if env_res.backend == "mamba":
        return env_res.to_dict(include_env=True), None
    return None, None


def _handle_workflow_confirm(
    db: Session,
    *,
    project: Project,
    task: Task,
    pending: dict[str, Any],
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    user_msg: ProjectMessage,
) -> ProjectChatResult:
    plan_payload = get_project_value(db, project.id, f"pending_workflow_plan:{task.id}")
    if not isinstance(plan_payload, dict) or task.state != "awaiting_execution_approval":
        request_text = get_project_value(db, project.id, f"workflow_request:{task.id}")
        if not isinstance(request_text, str) or not request_text.strip():
            request_text = task.title or "运行完整 bulk RNA-seq 工作流"
        return _continue_workflow_planning(
            db,
            project=project,
            task=task,
            registry=registry,
            files=files,
            roots=roots,
            settings=settings,
            provider=provider,
            request_text=request_text,
            notes=[],
        )
    try:
        plan = WorkflowPlan.model_validate(plan_payload)
    except Exception as exc:
        clear_pending_proposal(db, project.id)
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content=f"工作流计划损坏，无法执行：{exc}",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="confirm", action="confirm",
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    clear_pending_proposal(db, project.id)
    delete_project_field(db, project.id, f"pending_workflow_plan:{task.id}")
    task.state = "executing"
    db.flush()
    output_root = resolve_project_output_root(
        project.data_root,
        mode=settings.output_mode,
        dirname=settings.results_dirname,
        create=True,
    )
    return _execute_workflow_plan(
        db,
        project=project,
        task=task,
        plan=plan,
        registry=registry,
        settings=settings,
        user_msg=user_msg,
        output_root=output_root,
        resume=False,
    )


def _execute_workflow_plan(
    db: Session,
    *,
    project: Project,
    task: Task,
    plan: WorkflowPlan,
    registry: SkillRegistry,
    settings: Settings,
    user_msg: ProjectMessage | None,
    output_root: Path | None,
    resume: bool = False,
) -> ProjectChatResult:
    step_outputs: dict[str, dict[str, str]] = {}
    step_result_ids: dict[str, str] = {}
    step_records: list[dict[str, Any]] = []
    all_artifacts: list[dict[str, Any]] = []
    execution_notes: list[str] = []
    state_dir = _workflow_state_dir(settings, project.id)
    state_dir.mkdir(parents=True, exist_ok=True)
    action = "confirm"

    if resume:
        # Restore artifact/result references of already succeeded steps so
        # downstream steps can consume them after a checkpoint resume.
        for step in plan.steps:
            if step.status != "succeeded":
                continue
            metrics = (step.result_summary or {}).get("metrics") or {}
            arts = metrics.get("artifacts") if isinstance(metrics, dict) else None
            if isinstance(arts, dict):
                step_outputs[step.step_id] = {str(k): str(v) for k, v in arts.items()}
            rid = metrics.get("result_id") if isinstance(metrics, dict) else None
            if rid:
                step_result_ids[step.step_id] = str(rid)

    def _exit_artifacts(outcome: ExecutionOutcome) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for art in outcome.result.artifacts:
            path = Path(art.path)
            if not path.is_absolute():
                path = Path(outcome.workspace) / path
            mapping[art.artifact] = str(path.resolve())
        return mapping

    def step_runner(step: Any, current_plan: WorkflowPlan) -> dict[str, Any]:
        contract = registry.get(step.skill)
        inputs: dict[str, Path] = {}
        for key, raw in (step.inputs or {}).items():
            text = str(raw)
            if text.startswith("@"):
                ref = text[1:]
                if ":" not in ref:
                    return {"status": "failed", "error": f"invalid upstream reference {text!r}"}
                upstream_step, artifact_name = ref.split(":", 1)
                upstream_path = (step_outputs.get(upstream_step) or {}).get(artifact_name)
                if not upstream_path or not Path(upstream_path).is_file():
                    return {
                        "status": "failed",
                        "error": f"upstream artifact {upstream_step}:{artifact_name} is unavailable",
                    }
                inputs[key] = Path(upstream_path)
            else:
                path = Path(text)
                if not path.exists():
                    return {"status": "failed", "error": f"input {key!r} not found: {text}"}
                inputs[key] = path
        environment, env_error = _resolve_workflow_step_environment(settings, contract)
        if env_error:
            return {"status": "failed", "error": env_error}
        task.state = "executing"
        db.flush()
        upstream_ids = [
            step_result_ids[d] for d in step.depends_on if d in step_result_ids
        ]

        def _run() -> ExecutionOutcome:
            return execute_and_record(
                db,
                task,
                contract,
                inputs,
                dict(step.parameters or {}),
                settings.data_dir,
                confirmed_by="user_turn",
                trigger_message_id=user_msg.id if user_msg is not None else None,
                project_output_root=output_root,
                environment=environment,
                upstream_result_ids=upstream_ids or None,
            )

        try:
            if getattr(settings, "auto_install_r_packages", True):
                def _install(pkgs: list[str]) -> PackageInstallReport:
                    return install_r_packages(
                        pkgs, backend=getattr(settings, "pkg_backend", "auto")
                    )

                outcome, install_reports = _execute_with_r_package_install(
                    _run, install=_install
                )
            else:
                outcome, install_reports = _run(), []
        except (SkillContractError, ExecutionError) as exc:
            return {"status": "failed", "error": str(exc)}
        except Exception as exc:  # contain step failure; downstream stops
            logger.exception("workflow step %s failed", step.step_id)
            return {"status": "failed", "error": str(exc)}

        if not outcome.result.ok:
            detail = (outcome.result.stderr or outcome.result.stdout or "").strip()[-600:]
            return {
                "status": "failed",
                "error": detail or f"step {step.skill} failed (exit_code={outcome.result.exit_code})",
                "summary": outcome.summary or {},
            }
        artifacts_payload = _run_artifacts_payload(outcome)
        all_artifacts.extend(artifacts_payload)
        recorded = record_run_artifacts_in_memory(
            db,
            project_id=project.id,
            task_id=task.id,
            skill=contract.name,
            artifacts=outcome.result.artifacts,
            workspace=outcome.workspace,
        )
        update_memory_after_run(
            db,
            project_id=project.id,
            task_id=task.id,
            skill=contract.name,
            inputs={k: str(v) for k, v in inputs.items()},
            raw_inputs={k: str(v) for k, v in inputs.items()},
            params=outcome.result.params,
            summary=outcome.summary,
            artifacts=recorded,
        )
        upsert_project_field(
            db, project_id=project.id, key="last_run_id", value=outcome.run_id,
            status="file_verified", source="workflow",
        )
        upsert_project_field(
            db, project_id=project.id, key=f"latest_run:{contract.name}",
            value={
                "run_id": outcome.run_id,
                "task_id": task.id,
                "skill": contract.name,
                "params": outcome.result.params,
            },
            status="file_verified", source="workflow",
        )
        if outcome.result_id:
            upsert_project_field(
                db, project_id=project.id, key=f"latest_result_id:{contract.name}",
                value=outcome.result_id, status="file_verified", source="workflow",
            )
            upsert_project_field(
                db, project_id=project.id, key=f"latest_result:{contract.name}",
                value={
                    "result_id": outcome.result_id,
                    "dataset_id": getattr(outcome, "dataset_id", None),
                    "skill": contract.name,
                    "run_id": outcome.run_id,
                },
                status="file_verified", source="workflow",
            )
        step_output_map = _exit_artifacts(outcome)
        step_outputs[step.step_id] = step_output_map
        if outcome.result_id:
            step_result_ids[step.step_id] = outcome.result_id
        step_records.append({
            "step_id": step.step_id,
            "skill": contract.name,
            "status": "succeeded",
            "run_id": outcome.run_id,
            "result_id": outcome.result_id,
            "artifacts": artifacts_payload,
        })
        for report in install_reports:
            text = format_install_report(report)
            if text:
                execution_notes.append(text)
        return {
            "status": "succeeded",
            "result_ref": outcome.result_id or outcome.run_id,
            "summary": outcome.summary or {},
            "metrics": {
                "run_id": outcome.run_id,
                "result_id": outcome.result_id,
                "artifacts": step_output_map,
            },
        }

    engine = WorkflowEngine(step_runner=step_runner)
    try:
        final_plan = engine.run(plan, state_dir=state_dir, resume=resume)
    except Exception as exc:
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content=f"工作流执行异常：{exc}",
            payload={"workflow_id": plan.workflow_id, "status": "failed"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action=action,
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id),
            note=_join_notes(*execution_notes),
        )

    workflow_succeeded = final_plan.status == "succeeded"
    task.state = "completed" if workflow_succeeded else "failed"
    result_ids = [
        rid for sid in (s.step_id for s in final_plan.steps) if (rid := step_result_ids.get(sid))
    ]
    workflow_summary = {
        **final_plan.summary(),
        "template": "bulk_rnaseq",
        "task_id": task.id,
        "result_ids": result_ids,
        "artifacts_count": len(all_artifacts),
    }
    try:
        db.add(
            ProvenanceRecord(
                task_id=task.id,
                record_type="workflow_run",
                payload_json=workflow_summary,
            )
        )
    except Exception:
        logger.exception("failed to record workflow provenance")
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_id", value=final_plan.workflow_id,
        status="file_verified", source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_status", value=final_plan.status,
        status="file_verified", source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_task_id", value=task.id,
        status="file_verified", source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_summary", value=workflow_summary,
        status="file_verified", source="workflow",
    )

    lines: list[str] = []
    if workflow_succeeded:
        lines.append(f"工作流执行完成：{_WORKFLOW_LABEL}（共 {len(final_plan.steps)} 个步骤）。")
    elif final_plan.status == "partial":
        lines.append(f"工作流部分完成：{_WORKFLOW_LABEL}（部分步骤失败/被跳过，已完成结果已保留）。")
    elif final_plan.status == "cancelled":
        lines.append(f"工作流已取消：{_WORKFLOW_LABEL}（已完成步骤结果已保留）。")
    else:
        lines.append(f"工作流执行失败：{_WORKFLOW_LABEL}。")
    for step in final_plan.steps:
        line = f"- [{step.status}] {step.skill}"
        summary = step.result_summary or {}
        if step.status == "succeeded" and summary:
            detail_parts: list[str] = []
            if summary.get("method"):
                detail_parts.append(f"method={summary['method']}")
            if summary.get("n_significant") is not None:
                detail_parts.append(f"n_significant={summary['n_significant']}")
            if summary.get("n_tested") is not None:
                detail_parts.append(f"n_tested={summary['n_tested']}")
            metrics = summary.get("metrics") if isinstance(summary.get("metrics"), dict) else {}
            arts = metrics.get("artifacts") if isinstance(metrics, dict) else None
            if isinstance(arts, dict) and arts:
                detail_parts.append("artifacts=" + ",".join(sorted(arts)))
            if detail_parts:
                line += "（" + "；".join(detail_parts) + "）"
        elif step.error:
            line += f"：{step.error}"
        lines.append(line)
    if not workflow_succeeded:
        lines.append("已完成步骤的结果与产物已保存；修复问题后可回复“继续工作流”从断点恢复。")
    if execution_notes:
        lines.append("")
        lines.append("R 包自动安装记录：")
        lines.extend(execution_notes)
    content_text = "\n".join(lines)

    results_payload = [
        {
            "step_id": step.step_id,
            "skill": step.skill,
            "status": step.status,
            "result_id": step_result_ids.get(step.step_id),
            "result_ref": step.result_ref,
            "summary": step.result_summary,
            "error": step.error,
        }
        for step in final_plan.steps
    ]
    execution_payload = {
        "ok": workflow_succeeded,
        "workflow": final_plan.summary(),
        "summary": workflow_summary,
        "workflow_id": final_plan.workflow_id,
        "status": final_plan.status,
        "results": results_payload,
        "result_ids": result_ids,
        "artifacts": all_artifacts,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="result" if final_plan.status in ("succeeded", "partial") else "error",
        content=content_text,
        payload={
            "intent": "run_workflow",
            "workflow_id": final_plan.workflow_id,
            "status": final_plan.status,
            "summary": workflow_summary,
            "results": results_payload,
            "artifacts": all_artifacts,
            "result_ids": result_ids,
        },
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent="run_workflow",
        action=action,
        skill=_WORKFLOW_LABEL,
        task_id=task.id,
        assistant=assistant,
        context=list_project_context(db, project.id),
        execution=execution_payload,
        artifacts=all_artifacts,
        note=_join_notes(
            f"workflow {final_plan.workflow_id} status={final_plan.status}",
            *execution_notes,
        ),
    )


def _handle_workflow_resume(
    db: Session,
    *,
    project: Project,
    registry: SkillRegistry,
    settings: Settings,
    user_msg: ProjectMessage,
) -> ProjectChatResult:
    workflow_id = get_project_value(db, project.id, "last_workflow_id")
    status = get_project_value(db, project.id, "last_workflow_status")
    if not workflow_id or status not in ("partial", "failed", "cancelled"):
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="text",
            content="当前没有可恢复的工作流（仅部分完成、失败或取消的工作流支持断点续跑）。",
            payload={"intent": "run_workflow"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="idle", intent="run_workflow", action="message",
            skill=None, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    path = _workflow_state_dir(settings, project.id) / f"{workflow_id}.json"
    if not path.is_file():
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="error",
            content=f"找不到工作流 {workflow_id} 的断点文件：{path}",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    try:
        plan = WorkflowPlan.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as exc:
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="error",
            content=f"工作流断点文件损坏：{exc}",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    task_id = get_project_value(db, project.id, "last_workflow_task_id")
    task = db.get(Task, task_id) if task_id else None
    if task is None:
        task = Task(
            project_id=project.id,
            title=f"Resume workflow {workflow_id}",
            analysis_type=_WORKFLOW_LABEL,
            state="understanding",
        )
        db.add(task)
        db.flush()
        db.refresh(task)
    task.state = "executing"
    clear_pending_proposal(db, project.id)
    db.flush()
    output_root = resolve_project_output_root(
        project.data_root,
        mode=settings.output_mode,
        dirname=settings.results_dirname,
        create=True,
    )
    return _execute_workflow_plan(
        db,
        project=project,
        task=task,
        plan=plan,
        registry=registry,
        settings=settings,
        user_msg=user_msg,
        output_root=output_root,
        resume=True,
    )


def handle_project_chat(
    db: Session,
    project: Project,
    *,
    content: str | None,
    action: str,
    attachments: dict[str, str],
    explicit_skill: str | None,
    settings: Settings,
    llm: LLMProvider | None,
) -> ProjectChatResult:
    if action not in VALID_ACTIONS:
        raise ValueError(f"invalid action {action!r}")

    registry = discover(settings.skills_dir, extra_dirs=[getattr(settings, "community_skills_dir", "")])
    if explicit_skill is not None and explicit_skill not in registry:
        raise ValueError(
            f"未知技能 {explicit_skill!r}；可用技能：{', '.join(registry.names())}"
        )
    extra_roots = list(settings.allowed_root_list())
    if attachments:
        # Explicitly attached files are authorized for this turn even when the
        # project has no confirmed data directory (CLI ``--attach`` workflow).
        for raw in attachments.values():
            candidate = Path(raw).expanduser()
            if candidate.is_file():
                extra_roots.append(str(candidate.resolve()))
    roots = combined_roots(project.data_root, extra_roots)
    # Migrate legacy installation-workspace outputs into the project folder
    # before loading artifacts/memory so every downstream view sees new paths.
    legacy_outputs = Path(settings.data_dir) / "workspaces" / project.id / "outputs"
    if legacy_outputs.is_dir():
        target_root = resolve_project_output_root(
            project.data_root,
            mode=settings.output_mode,
            dirname=settings.results_dirname,
            create=True,
        )
        if target_root is not None:
            try:
                migrate_project_outputs(db, project.id, settings.data_dir, target_root)
            except Exception:  # pragma: no cover - migration must not block chat
                logger.exception("failed to migrate legacy project outputs")
    files = discover_project_files(db, project, roots)
    artifacts = artifact_catalog(db, project.id)
    files = _augment_files_with_artifacts(files, artifacts)
    memory = memory_snapshot(db, project.id)
    pending = pending_proposal(db, project.id)
    memory_ctx = {
        row.field_key: row for row in list_project_context(db, project.id)
    }
    recent = [
        {"role": msg.role, "content": msg.content[:1000]}
        for msg in list_project_messages(db, project.id, limit=12)
    ]

    cancel_requested = action == "cancel" or (
        action == "message" and not attachments and is_cancel(content)
    )
    user_content = content if content is not None else (
        "(confirm)" if action == "confirm" else "(cancel)" if action == "cancel" else ""
    )
    user_msg = add_project_message(
        db,
        project_id=project.id,
        task_id=pending["task_id"] if pending else None,
        role="user",
        message_type="text",
        content=user_content,
    )

    if cancel_requested:
        _cancel_pending(db, project.id, pending)
        cancel_text = (
            "已取消待确认的分析方案。"
            if pending is not None
            else "当前没有待确认的分析方案。"
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="text",
            content=cancel_text,
            payload={"intent": "cancel"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="cancelled" if pending else "idle",
            intent="cancel",
            action="cancel",
            skill=(None if pending.get("workflow") else pending["skill"]) if pending else None,
            task_id=pending["task_id"] if pending else None,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=False,
        )

    # --- explicit R runtime installation/help request --------------------
    if action == "message" and content and detect_r_runtime_request(content):
        return _handle_r_runtime_request(
            db,
            project,
            pending=pending,
            content=content,
            settings=settings,
        )

    # --- explicit R package installation request -------------------------
    if action == "message" and content:
        detected_packages = detect_r_package_request(content)
        if detected_packages is not None:
            return _handle_r_package_install(
                db,
                project,
                pending=pending,
                packages=detected_packages,
                note="deterministic R package install request",
            )

    # --- conversational data-directory confirmation ---------------------
    data_root_candidate = (
        _find_data_root_candidate(content)
        if action == "message" and content and not attachments
        else None
    )
    if data_root_candidate is not None:
        path_only = _is_data_root_only_message(content, data_root_candidate.raw)
        if data_root_candidate.is_dir:
            resolved = _activate_data_root(
                db, project, data_root_candidate.resolved, source="user_text"
            )
            roots = combined_roots(project.data_root, settings.allowed_root_list())
            files = discover_project_files(db, project, roots)
            files = _augment_files_with_artifacts(files, artifacts)
            memory = memory_snapshot(db, project.id)
            memory_ctx = {
                row.field_key: row for row in list_project_context(db, project.id)
            }
            path_prefix = f"已确认数据存储路径：{resolved}。\n"
            path_note = f"confirmed data_root: {resolved}"
            if path_only:
                if pending is not None and pending.get("workflow"):
                    wf_task = db.get(Task, pending["task_id"])
                    if wf_task is not None:
                        request_text = get_project_value(
                            db, project.id, f"workflow_request:{wf_task.id}"
                        ) or (content or "")
                        return _continue_workflow_planning(
                            db,
                            project=project,
                            task=wf_task,
                            registry=registry,
                            files=files,
                            roots=roots,
                            settings=settings,
                            provider=(
                                None
                                if llm is None or isinstance(llm, DisabledProvider)
                                else llm
                            ),
                            request_text=request_text,
                            notes=[path_note] if path_note else [],
                        )
                if pending is not None:
                    return _resume_task_after_data_root(
                        db,
                        project=project,
                        pending=pending,
                        registry=registry,
                        files=files,
                        roots=roots,
                        path_prefix=path_prefix,
                        note=path_note,
                        provider=(
                            None
                            if llm is None or isinstance(llm, DisabledProvider)
                            else llm
                        ),
                        settings=settings,
                    )
                file_names = [f["name"] for f in files]
                if file_names:
                    files_text = "发现数据文件：" + "、".join(file_names[:10]) + "。"
                else:
                    files_text = (
                        "目录中暂未发现支持的数据文件"
                        "（.csv/.tsv/.txt/.gmt/.rds/.h5ad/.xlsx）。"
                    )
                reply = (
                    path_prefix
                    + files_text
                    + "请告诉我你想执行的分析（例如“比较 treated 和 control 做差异分析”）。"
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    role="agent",
                    message_type="text",
                    content=reply,
                    payload={
                        "intent": "set_data_root",
                        "data_root": resolved,
                        "files": file_names,
                    },
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state="idle",
                    intent="set_data_root",
                    action="message",
                    skill=None,
                    task_id=None,
                    assistant=assistant,
                    question=reply,
                    context=list_project_context(db, project.id),
                    note=path_note,
                )
            # Otherwise the message contains both a data directory and an
            # analysis request; continue planning with the refreshed files.
        else:
            if (not _has_valid_data_root(project) or pending is not None or path_only):
                task_id = pending["task_id"] if pending else None
                skill_name = pending["skill"] if pending else None
                if task_id:
                    task = db.get(Task, task_id)
                    if task is not None and task.state not in _TERMINAL_STATES:
                        task.state = "interview"
                question = (
                    f"数据存储路径不存在或不是目录：{data_root_candidate.resolved}。"
                    "请提供有效的数据目录绝对路径。"
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task_id,
                    role="agent",
                    message_type="question",
                    content=question,
                    payload={"missing_fields": ["data_root"]},
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state="interview" if pending else "idle",
                    intent="provide_data_root",
                    action="message",
                    skill=skill_name,
                    task_id=task_id,
                    assistant=assistant,
                    missing_fields=["data_root"],
                    question=question,
                    context=list_project_context(db, project.id),
                    note=f"invalid data_root candidate: {data_root_candidate.resolved}",
                )

    # --- direct read-only file inspection --------------------------------
    # "查看 group_table.csv" must read the file and answer with its structure,
    # not be routed to an analysis skill (explore_data etc.).
    if (
        action == "message"
        and content
        and not attachments
        and project.data_root
    ):
        inspection_target = _find_inspection_target(content, files, roots)
        if inspection_target is not None and requests_file_inspection(
            content, has_target=True
        ):
            try:
                preview = preview_file(inspection_target, roots=roots)
                answer = format_file_preview(preview)
                payload = {
                    "intent": "inspect_file",
                    "file": {
                        "path": str(inspection_target),
                        "name": inspection_target.name,
                    },
                    "preview": preview,
                }
                inspect_note = f"inspected file {inspection_target.name}"
            except (OSError, PermissionError) as exc:
                answer = f"无法查看文件 {inspection_target.name}：{exc}"
                payload = {
                    "intent": "inspect_file",
                    "file": {"path": str(inspection_target)},
                }
                inspect_note = f"failed to inspect {inspection_target.name}: {exc}"
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="text",
                content=answer,
                payload=payload,
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=pending["state"] if pending else "idle",
                intent="inspect_file",
                action=action,
                skill=pending["skill"] if pending else None,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                context=list_project_context(db, project.id),
                degraded=False,
                note=inspect_note,
            )

    # --- DataInterviewer clarification answer in pending task -----------
    if action == "message" and content and not attachments:
        data_state = _data_interview_state(db, project.id, pending)
        if data_state is not None:
            return _handle_data_interview_answer_turn(
                db,
                project=project,
                pending=pending,
                state=data_state,
                content=content,
                registry=registry,
                files=files,
                roots=roots,
                artifacts=artifacts,
                memory=memory,
                memory_ctx=memory_ctx,
                settings=settings,
                provider=(
                    None
                    if llm is None or isinstance(llm, DisabledProvider)
                    else llm
                ),
            )

    # --- workflow resume / planning triggers ----------------------------
    workflow_provider = (
        None if llm is None or isinstance(llm, DisabledProvider) else llm
    )
    if action == "message" and content and not attachments and explicit_skill is None:
        if _is_workflow_resume_request(content):
            return _handle_workflow_resume(
                db,
                project=project,
                registry=registry,
                settings=settings,
                user_msg=user_msg,
            )
        if _is_workflow_request(content):
            return _handle_workflow_request(
                db,
                project=project,
                content=content,
                registry=registry,
                files=files,
                roots=roots,
                settings=settings,
                provider=workflow_provider,
                pending=pending,
                explicit_skill=explicit_skill,
            )
    # Continue a pending workflow interview (e.g. missing contrast answer)
    if (
        action == "message"
        and content
        and not attachments
        and pending is not None
        and pending.get("workflow")
        and not is_affirmative(content)
        and not is_negative(content)
    ):
        wf_task = db.get(Task, pending["task_id"])
        if wf_task is not None:
            request_text = get_project_value(
                db, project.id, f"workflow_request:{wf_task.id}"
            ) or ""
            return _continue_workflow_planning(
                db,
                project=project,
                task=wf_task,
                registry=registry,
                files=files,
                roots=roots,
                settings=settings,
                provider=workflow_provider,
                request_text=f"{request_text}\n{content}".strip(),
                notes=[],
            )

    wants_reject = (
        action == "message"
        and not attachments
        and pending is not None
        and is_negative(content)
    )
    if wants_reject:
        task = db.get(Task, pending["task_id"])
        if task is None:
            clear_pending_proposal(db, project.id)
            pending = None
        elif pending.get("workflow"):
            question = (
                "请直接说明要修改的工作流内容或参数（例如“对比改为 treated_vs_control”），"
                "或回复“取消”放弃当前方案。"
            )
            assistant = add_project_message(
                db, project_id=project.id, task_id=task.id, role="agent",
                message_type="question", content=question,
                payload={"missing_fields": [], "workflow": True},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id, state=task.state, intent="run_workflow",
                action=action, skill=_WORKFLOW_LABEL, task_id=task.id,
                assistant=assistant, question=question,
                context=list_project_context(db, project.id),
            )
        else:
            contract = registry.get(pending["skill"])
            trusted, _ = _trusted_artifact_map(db, project.id)
            ctx_map = get_context_map(db, task.id)
            readiness = compute_readiness(
                contract, ctx_map, roots, trusted_paths=trusted
            )
            if (
                not readiness.missing_inputs
                and not readiness.missing_params
                and readiness.inferred_required
            ):
                key = readiness.inferred_required[0]
                row = ctx_map[key]
                value = (row.value_json or {}).get("value")
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=value,
                    status="missing",
                    source="user_text",
                    evidence="user rejected inferred value",
                    is_required=key in set(required_keys(contract)),
                )
                ctx_map = get_context_map(db, task.id)
                readiness = compute_readiness(
                    contract, ctx_map, roots, trusted_paths=trusted
                )
                task.state = "interview"
                question = "好的，已清除该推断值。" + next_question(contract, readiness)
            else:
                task.state = task.state if task.state in _TERMINAL_STATES else "interview"
                question = "请告诉我需要修改哪个参数或输入，以及新的值。"
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": readiness.missing},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=task.state,
                intent="modify_analysis",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=readiness.missing,
                question=question,
                context=list_project_context(db, project.id),
                degraded=False,
            )

    wants_confirm = action == "confirm" or (
        action == "message"
        and not attachments
        and is_affirmative(content)
    )

    if wants_confirm:
        if pending is None:
            assistant = add_project_message(
                db,
                project_id=project.id,
                role="agent",
                message_type="text",
                content="当前没有待确认的分析方案。请先描述你想做的分析。",
                payload={"intent": "confirm"},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="idle",
                intent="confirm",
                action=action,
                skill=None,
                task_id=None,
                assistant=assistant,
                context=list_project_context(db, project.id),
            )
        task = db.get(Task, pending["task_id"])
        if task is None:
            clear_pending_proposal(db, project.id)
            assistant = add_project_message(
                db,
                project_id=project.id,
                role="agent",
                message_type="error",
                content="待确认的任务不存在，已清除待确认状态。",
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="idle",
                intent="confirm",
                action=action,
                skill=None,
                task_id=None,
                assistant=assistant,
                context=list_project_context(db, project.id),
            )
        if pending.get("workflow") or pending.get("skill") == _WORKFLOW_SKILL_MARKER:
            return _handle_workflow_confirm(
                db,
                project=project,
                task=task,
                pending=pending,
                registry=registry,
                files=files,
                roots=roots,
                settings=settings,
                provider=(
                    None
                    if llm is None or isinstance(llm, DisabledProvider)
                    else llm
                ),
                user_msg=user_msg,
            )
        contract = registry.get(pending["skill"])
        trusted, _ = _trusted_artifact_map(db, project.id)
        ctx_map = get_context_map(db, task.id)
        readiness = compute_readiness(
            contract, ctx_map, roots, trusted_paths=trusted
        )
        if (
            not _has_valid_data_root(project)
            and not readiness.ready
            and contract.inputs
            and not _inputs_satisfied(contract, ctx_map)
        ):
            task.state = "interview"
            upsert_project_field(
                db,
                project_id=project.id,
                key="pending_task_id",
                value=task.id,
                status="user_confirmed",
                source="agent",
            )
            upsert_project_field(
                db,
                project_id=project.id,
                key="pending_skill",
                value=contract.name,
                status="user_confirmed",
                source="agent",
            )
            question = _DATA_ROOT_QUESTION
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": ["data_root"]},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="interview",
                intent="confirm",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=["data_root"],
                question=question,
                context=list_project_context(db, project.id),
                degraded=False,
            )
        # Allow "yes" to confirm the first inferred required field, but never
        # execute directly: after confirming the field the user must still see
        # and approve the full proposal (inputs, params, defaults, adaptation).
        confirmed_inferred_key: str | None = None
        if (
            not readiness.ready
            and action == "message"
            and not readiness.missing_inputs
            and not readiness.missing_params
            and readiness.inferred_required
        ):
            key = readiness.inferred_required[0]
            row = ctx_map[key]
            value = (row.value_json or {}).get("value")
            required = set(required_keys(contract))
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=value,
                status="user_confirmed",
                source="user_text",
                evidence="user confirmed in interview",
                is_required=key in required,
            )
            confirmed_inferred_key = key
            ctx_map = get_context_map(db, task.id)
            readiness = compute_readiness(
                contract, ctx_map, roots, trusted_paths=trusted
            )
        if not readiness.ready:
            task.state = "interview"
    
            question = next_question(contract, readiness)
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": readiness.missing},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=task.state,
                intent="confirm",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=readiness.missing,
                question=question,
                context=list_project_context(db, project.id),
                degraded=False,
            )
        blocked_question = validate_contrast_against_group(
            contract, readiness.inputs, readiness.params
        )
        if blocked_question:
            task.state = "interview"
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=blocked_question,
                payload={"missing_fields": [], "adaptation_blocked": True},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=task.state,
                intent="confirm",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=[],
                question=blocked_question,
                context=list_project_context(db, project.id),
                degraded=False,
            )
        if confirmed_inferred_key is not None and readiness.ready:
            turn_notes: list[str] = [
                f"confirmed inferred {confirmed_inferred_key}="
                f"{readiness.params.get(confirmed_inferred_key)}"
            ]
            confirm_provider = (
                None
                if llm is None or isinstance(llm, DisabledProvider)
                else llm
            )
            readiness, proposal, adaptation_blocked = _proposal_from_context(
                db,
                project=project,
                task=task,
                contract=contract,
                ctx_map=get_context_map(db, task.id),
                roots=roots,
                trusted=trusted,
                settings=settings,
                notes=turn_notes,
                provider=confirm_provider,
            )
            if adaptation_blocked:
                task.state = "interview"
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task.id,
                    role="agent",
                    message_type="question",
                    content=adaptation_blocked,
                    payload={"missing_fields": [], "adaptation_blocked": True},
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state=task.state,
                    intent="modify_analysis",
                    action=action,
                    skill=contract.name,
                    task_id=task.id,
                    assistant=assistant,
                    missing_fields=[],
                    question=adaptation_blocked,
                    context=list_project_context(db, project.id),
                    degraded=False,
                    note=_join_notes(*turn_notes),
                )
            if readiness.ready and proposal is not None:
                task.state = "awaiting_execution_approval"
                upsert_project_field(
                    db,
                    project_id=project.id,
                    key="pending_task_id",
                    value=task.id,
                    status="user_confirmed",
                    source="agent",
                )
                upsert_project_field(
                    db,
                    project_id=project.id,
                    key="pending_skill",
                    value=contract.name,
                    status="user_confirmed",
                    source="agent",
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task.id,
                    role="agent",
                    message_type="approval_request",
                    content=_proposal_text(proposal, contract.description),
                    payload={"proposal": proposal},
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state=task.state,
                    intent="modify_analysis",
                    action=action,
                    skill=contract.name,
                    task_id=task.id,
                    assistant=assistant,
                    proposal=proposal,
                    context=list_project_context(db, project.id),
                    degraded=False,
                    note=_join_notes(*turn_notes),
                )
        return _execute_task(
            db,
            project=project,
            task=task,
            contract=contract,
            settings=settings,
            llm=llm,
            user_msg=user_msg,
            user_content=content,
            intent="confirm",
            extraction_degraded=False,
            note=None,
        )

    # --- planning / extraction ------------------------------------------
    provider = None if isinstance(llm, DisabledProvider) else llm
    if provider is None:
        extraction = rule_project_extraction(
            content,
            registry=registry,
            pending=pending,
            last_skill=memory.get("last_skill"),
            files=files,
            explicit_skill=explicit_skill,
        )
        extraction.degraded = True
        extraction.note = _join_notes(
            "LLM disabled; used rule-based planning", extraction.note
        )
    else:
        extraction = plan_with_llm(
            content,
            action=action,
            attachments=attachments,
            pending=pending,
            registry=registry,
            memory=memory,
            files=files,
            artifacts=artifacts,
            recent_messages=recent,
            provider=provider,
            last_skill=memory.get("last_skill"),
            explicit_skill=explicit_skill,
        )
        if (
            not attachments
            and extraction.skill is None
            and extraction.intent not in ("cancel", "question")
            and not (extraction.answer or "").strip()
        ):
            rule_extraction = rule_project_extraction(
                content,
                registry=registry,
                pending=pending,
                last_skill=memory.get("last_skill"),
                files=files,
                explicit_skill=explicit_skill,
            )
            if rule_extraction.skill is not None:
                rule_extraction.degraded = extraction.degraded
                fallback_note = (
                    "no data directory confirmed yet; used deterministic skill detection"
                    if not _has_valid_data_root(project)
                    else "LLM returned no skill; used deterministic skill detection"
                )
                rule_extraction.note = _join_notes(
                    extraction.note, fallback_note
                )
                extraction = rule_extraction

    if extraction.intent == "cancel":
        _cancel_pending(db, project.id, pending)
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="text",
            content="已取消待确认的分析方案。",
            payload={"intent": "cancel"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="cancelled" if pending else "idle",
            intent="cancel",
            action=action,
            skill=pending["skill"] if pending else None,
            task_id=pending["task_id"] if pending else None,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=extraction.note,
        )

    if extraction.intent == "question":
        return _handle_question(
            db,
            project,
            extraction=extraction,
            content=content,
            memory=memory,
            pending=pending,
        )

    if extraction.intent == "install_r_package":
        packages = list(extraction.install_packages or [])
        if not packages:
            detected = detect_r_package_request(content)
            packages = list(detected or [])
        return _handle_r_package_install(
            db,
            project,
            pending=pending,
            packages=packages,
            note=extraction.note,
        )

    if extraction.skill is None or extraction.skill not in registry:
        if not _has_valid_data_root(project) and extraction.intent != "question":
            question = _DATA_ROOT_QUESTION
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": ["data_root"]},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="interview" if pending else "idle",
                intent=extraction.intent,
                action=action,
                skill=None,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                missing_fields=["data_root"],
                question=question,
                context=list_project_context(db, project.id),
                degraded=extraction.degraded,
                note=_join_notes(
                    extraction.note, "waiting for data directory confirmation"
                ),
            )
        descriptions = "、".join(
            f"{name}: {registry.get(name).description.split('.')[0]}"
            for name in registry.names()
        )
        used_inputs = [
            f"{k.split(':', 1)[1]}={v}"
            for k, v in memory.items()
            if k.startswith("input:") and isinstance(v, str)
        ]
        file_names = [f["name"] for f in files]
        hint = (
            "我还不确定要执行哪个分析技能。"
            + (f"我看到项目中的数据文件：{'、'.join(file_names[:6])}。" if file_names else "")
            + (f"当前已知参数/输入：{'、'.join(used_inputs[:4])}。" if used_inputs else "")
            + f"可用技能：{descriptions}。"
            "请描述你的目标（例如“先做数据质控探索”、“比较 treated 和 control 做差异分析”、"
            "“用 GSEA 做基因集富集分析”或“做样本聚类并画热图”）。"
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=pending["task_id"] if pending else None,
            role="agent",
            message_type="question",
            content=hint,
            payload={"intent": extraction.intent},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=pending["state"] if pending else "idle",
            intent=extraction.intent,
            action=action,
            skill=None,
            task_id=pending["task_id"] if pending else None,
            assistant=assistant,
            question=hint,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=extraction.note,
        )

    contract = registry.get(extraction.skill)
    notes: list[str] = [extraction.note or ""]

    # Validate attachments before touching state.
    unknown_att = set(attachments) - set(contract.inputs)
    if unknown_att:
        raise ValueError(f"unknown attachment key(s): {sorted(unknown_att)}")
    try:
        attachment_paths = (
            ensure_allowed_files(attachments, roots) if attachments else {}
        )
    except PathNotAllowedError:
        raise
    for key, path in attachment_paths.items():
        if not path_matches_input_spec(contract.inputs[key], path):
            raise ValueError(f"attachment {key!r} not found: {path}")

    # Reuse pending task only when continuing with the same skill.
    reuse = (
        pending is not None
        and pending.get("skill") == contract.name
        and extraction.intent in ("modify_analysis", "run_analysis")
    )
    if reuse:
        task = db.get(Task, pending["task_id"])
        if task is None:
            reuse = False
    if not reuse:
        if pending is not None:
            old_task = db.get(Task, pending["task_id"])
            if old_task is not None and old_task.state not in _TERMINAL_STATES:
                old_task.state = "cancelled"
            clear_pending_proposal(db, project.id)
        title = (content or contract.description or contract.name).strip()[:80]
        task = Task(
            project_id=project.id,
            title=title or contract.name,
            analysis_type=contract.name,
            state="understanding",
        )
        db.add(task)
        db.flush()
        db.refresh(task)
    else:
        task.state = "understanding"
        task.analysis_type = contract.name
        db.flush()

    trusted, _ = _trusted_artifact_map(db, project.id)
    _apply_style_refinement(
        db,
        task=task,
        contract=contract,
        extraction=extraction,
        content=content,
        memory_ctx=memory_ctx,
        notes=notes,
    )
    _apply_extraction(
        db,
        project=project,
        task=task,
        contract=contract,
        extraction=extraction,
        attachment_paths=attachment_paths,
        roots=roots,
        files=files,
        notes=notes,
        trusted=trusted,
    )
    # A message like "正确，用 limma" both confirms the pending inferred value
    # and applies the extra edit, avoiding a repeated confirmation loop.
    if reuse and starts_with_affirmative(content):
        ctx_after = get_context_map(db, task.id)
        required = set(required_keys(contract))
        for key in required_keys(contract):
            row = ctx_after.get(key)
            if row is None or row.status != "agent_inferred":
                continue
            value = (row.value_json or {}).get("value")
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=value,
                status="user_confirmed",
                source="user_text",
                evidence="user confirmed with additional instruction",
                is_required=key in required,
            )
            notes.append(f"confirmed inferred {key}={value}")
            break

    _inherit_project_context(
        db,
        project=project,
        task=task,
        contract=contract,
        roots=roots,
        files=files,
        artifacts=artifacts,
        memory_ctx=memory_ctx,
        notes=notes,
    )

    _fill_missing_inputs_with_llm(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        roots=roots,
        provider=provider,
        user_message=content,
        notes=notes,
    )
    _derive_group_from_series_matrix(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        user_content=content,
        settings=settings,
        notes=notes,
    )

    # Skills without declared file inputs (e.g. geo_download), or whose required
    # inputs are already satisfied by inherited artifacts, do not need a data_root.
    ctx_after_inherit = get_context_map(db, task.id)
    needs_data_root = (
        contract.inputs
        and not _inputs_satisfied(contract, ctx_after_inherit)
    )
    if not _has_valid_data_root(project) and not attachments and needs_data_root:
        task.state = "interview"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        question = _DATA_ROOT_QUESTION
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"missing_fields": ["data_root"]},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="interview",
            intent=extraction.intent,
            action=action,
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=["data_root"],
            question=question,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=_join_notes(*notes, "waiting for data directory confirmation"),
        )

    trusted, _ = _trusted_artifact_map(db, project.id)
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=notes,
    )
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, adaptation_blocked = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=contract,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=notes,
        provider=provider,
    )
    note = _join_notes(*notes)

    if adaptation_blocked:
        task.state = "interview"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=adaptation_blocked,
            payload={"missing_fields": [], "adaptation_blocked": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=extraction.intent,
            action=action,
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=[],
            question=adaptation_blocked,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=note,
        )

    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="approval_request",
            content=_proposal_text(proposal, contract.description),
            payload={"proposal": proposal},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=extraction.intent,
            action=action,
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            proposal=proposal,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=note,
        )

    task.state = "interview"
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_task_id",
        value=task.id,
        status="user_confirmed",
        source="agent",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_skill",
        value=contract.name,
        status="user_confirmed",
        source="agent",
    )

    question = next_question(contract, readiness)
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="question",
        content=question,
        payload={"missing_fields": readiness.missing},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent=extraction.intent,
        action=action,
        skill=contract.name,
        task_id=task.id,
        assistant=assistant,
        missing_fields=readiness.missing,
        question=question,
        context=list_project_context(db, project.id),
        degraded=extraction.degraded,
        note=note,
    )
