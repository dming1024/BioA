"""Conversation-facing dataset standardization & interview flow.

Bridges the dialogue orchestrator (``project_chat``) with ``bioa.data``:
builds a ``DatasetSpec`` from the current task inputs/parameters, reconciles
values confirmed in task context, persists the spec, and exposes the next
``DataInterviewer`` clarification question (group assignment, expression
scale, method compatibility).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.data.dataset_spec import DatasetFile, DatasetSpec, FieldStatus
from bioa.data.group_table import detect_sample_group_columns, rank_group_columns
from bioa.data.interview import ClarificationQuestion, DataInterviewer
from bioa.data.profiler import DataProfiler, profile_columns
from bioa.data.table_io import TableIOError, read_any_table
from bioa.data.understanding import DataUnderstandingResult, build_data_understanding
from bioa.execution.adapters import sha256_file
from bioa.execution.preflight import resolve_profile

logger = logging.getLogger(__name__)

_MATRIX_PROFILES = {"counts_matrix", "expression_matrix"}
_GROUP_PROFILES = {"sample_group_table", "sample_metadata"}
_SAMPLE_ALIASES = {
    "sample", "sampleid", "sample_id", "samplename", "sample_name", "gsm", "id",
    "name", "样本", "样本id", "样本名", "样本编号", "barcode", "patient",
    "patientid", "caseid",
}
_GROUP_ALIASES = {
    "group", "condition", "treatment", "class", "status", "type", "label",
    "phenotype", "分组", "组别", "处理", "条件", "sampletype", "tissue",
    "subtype", "diseasetype", "cohort",
}
_CONFIRMED_STATUSES = {"user_confirmed", "file_verified", "user_provided"}
_BATCH_ALIASES = {"batch", "plate", "run", "lane", "center", "site", "批次", "测序批次", "板"}
_PAIRING_ALIASES = {
    "patient_id", "patientid", "patient", "subject_id", "subjectid", "subject",
    "donor_id", "donorid", "donor", "pair_id", "pairid", "individual_id",
    "个体", "病人", "患者", "受试者", "配对",
}
_TECHNICAL_REPLICATE_ALIASES = {
    "technical_replicate", "technicalreplicate", "technical_replicate_id",
    "tech_replicate", "techrep", "technical_rep",
}
_BIOLOGICAL_UNIT_ALIASES = {
    "biological_sample_id", "biologicalsampleid", "biological_sample",
    "biological_unit_id", "biologicalunitid", "biosample_id",
}
_REPLICATE_TYPE_ALIASES = {"replicate_type", "replicatetype"}
_TIMEPOINT_ALIASES = {
    "timepoint", "time_point", "visit", "visit_day", "day", "week", "month",
    "longitudinal", "time_series", "时间点", "随访时间",
}


def _find_named_column(header: list[str], aliases: set[str]) -> str | None:
    norm_aliases = {_norm(a) for a in aliases}
    for h in header:
        if _norm(h) in norm_aliases:
            return h
    return None


def _detect_scale_hint_from_matrix(path: str | Path, sample_columns: list[str] | None = None) -> str | None:
    """Infer a non-count scale label from filename/column hints (never counts)."""
    text = (Path(str(path)).name + " " + " ".join(sample_columns or [])).lower()
    if "fpkm" in text:
        return "fpkm"
    if "tpm" in text:
        return "tpm"
    if "logcpm" in text or "log2cpm" in text or "log2-cpm" in text or "log_cpm" in text:
        return "logcpm"
    return None


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def normalize_scale(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    mapping = {
        "counts": "counts", "count": "counts", "raw_counts": "counts", "原始计数": "counts",
        "tpm": "tpm", "fpkm": "fpkm",
        "logcpm": "logcpm", "log2cpm": "logcpm", "log2-cpm": "logcpm", "log2cpm": "logcpm",
        "log": "logcpm", "log2": "logcpm", "log转换": "logcpm",
        "other": "other", "其他": "other", "不确定": "other", "unknown": "other",
    }
    return mapping.get(text)


def parse_scale_answer(text: str | None) -> str | None:
    """Deterministically map a natural-language reply to an expression scale."""
    raw = (text or "").strip().lower()
    if not raw:
        return None
    # explicit exact tokens first
    exact = normalize_scale(raw)
    if exact:
        return exact
    if "tpm" in raw:
        return "tpm"
    if "fpkm" in raw:
        return "fpkm"
    if "log" in raw or "对数" in raw:
        return "logcpm"
    if any(k in raw for k in ("count", "raw", "原始", "测序计数", "整数")):
        return "counts"
    if any(k in raw for k in ("其他", "other", "不确定", "unknown")):
        return "other"
    return None


def parse_method_compat_answer(text: str | None) -> str | None:
    raw = (text or "").strip().lower()
    if not raw:
        return None
    if raw in {"1", "a", "limma"} or "limma" in raw or "改用" in raw or "推荐" in raw:
        return "switch_to_limma"
    if (
        raw in {"2", "b"}
        or "继续" in raw
        or "exploratory" in raw
        or "探索" in raw
        or "保持" in raw
        or "仍用" in raw
    ):
        return "continue_exploratory"
    if raw in {"3", "c"} or "改尺度" in raw or "修改" in raw or "change" in raw:
        return "change_scale"
    return None


def dataset_id_from_inputs(inputs: dict[str, str | Path]) -> str:
    """Deterministic dataset id matching ``execution.service`` input-hash semantics."""
    hashes: dict[str, str] = {}
    for key, raw in inputs.items():
        path = Path(str(raw))
        if path.is_file():
            try:
                hashes[key] = sha256_file(path)
            except OSError:
                continue
    payload = json.dumps(hashes, sort_keys=True).encode("utf-8")
    return "ds-" + hashlib.sha256(payload).hexdigest()[:12]


def parse_group_table(path: str | Path) -> dict[str, Any] | None:
    """Parse sample/group columns from a metadata table (deterministic)."""
    try:
        header, rows = read_any_table(path, max_rows=5000)
    except (TableIOError, OSError):
        return None
    norm_map = {_norm(h): h for h in header}
    sample_col, group_col = detect_sample_group_columns(header, rows)
    if sample_col is None or group_col is None:
        # Legacy alias-only fallback for unusual tables (kept for compatibility).
        if sample_col is None:
            for h in header:
                if _norm(h) in {_norm(a) for a in _SAMPLE_ALIASES}:
                    sample_col = h
                    break
        if group_col is None:
            for h in header:
                if _norm(h) in {_norm(a) for a in _GROUP_ALIASES}:
                    group_col = h
                    break
    if sample_col is None or group_col is None:
        return None
    raw_rankings = rank_group_columns(header, rows, sample_col=sample_col)
    group_rankings: list[dict[str, Any]] = []
    for idx, (score, col) in enumerate(raw_rankings):
        margin = (
            round(score - raw_rankings[idx + 1][0], 3)
            if idx + 1 < len(raw_rankings)
            else None
        )
        group_rankings.append({
            "column": col,
            "score": round(score, 3),
            "margin": margin,
            "evidence": [f"rank_group_columns score {score:.1f}"],
        })
    si, gi = header.index(sample_col), header.index(group_col)
    samples: list[str] = []
    groups: dict[str, list[str]] = {}
    for row in rows:
        if si >= len(row) or gi >= len(row):
            continue
        sample = row[si].strip()
        group = row[gi].strip()
        if not sample or not group:
            continue
        samples.append(sample)
        groups.setdefault(group, []).append(sample)
    if not groups:
        return None
    batch_col = _find_named_column(header, _BATCH_ALIASES)
    pairing_col = _find_named_column(header, _PAIRING_ALIASES)
    if pairing_col is not None and pairing_col in header:
        pi = header.index(pairing_col)
        subject_groups: dict[str, set[str]] = {}
        for row in rows:
            if pi >= len(row) or si >= len(row) or gi >= len(row):
                continue
            subject = row[pi].strip()
            group = row[gi].strip()
            if subject and group:
                subject_groups.setdefault(subject, set()).add(group)
        # A pairing column is only a pairing design when at least one subject
        # appears in more than one group (e.g. paired treated/control).  A
        # unique-per-sample subject_id is sample metadata, not a paired design.
        if not any(len(g) > 1 for g in subject_groups.values()):
            pairing_col = None
    technical_col = _find_named_column(header, _TECHNICAL_REPLICATE_ALIASES)
    biological_col = _find_named_column(header, _BIOLOGICAL_UNIT_ALIASES)
    replicate_type_col = _find_named_column(header, _REPLICATE_TYPE_ALIASES)
    timepoint_col = _find_named_column(header, _TIMEPOINT_ALIASES)
    return {
        "samples": samples,
        "groups": groups,
        "sample_column": sample_col,
        "group_column": group_col,
        "columns": list(header),
        "batch_column": batch_col,
        "pairing_column": pairing_col,
        "technical_replicate_column": technical_col,
        "biological_unit_column": biological_col,
        "replicate_type_column": replicate_type_col,
        "timepoint_column": timepoint_col,
        "source_file": str(Path(path).resolve()),
        "n_rows": len(rows),
        "n_cols": len(header),
        # read_any_table(max_rows=5000) does not report truncation; treat the
        # boundary count conservatively rather than claiming an exact total.
        "truncated": len(rows) >= 5000,
        "column_profiles": profile_columns(header, rows),
        "group_rankings": group_rankings,
    }


@dataclass
class DatasetFlowResult:
    spec: DatasetSpec
    interviewer: DataInterviewer
    question: ClarificationQuestion | None
    target_profile: str | None
    matrix_input: str | None
    group_input: str | None
    saved_path: str | None = None
    notes: list[str] = field(default_factory=list)
    understanding: DataUnderstandingResult | None = None
    understanding_path: str | None = None


def build_dataset_flow(
    inputs: dict[str, str | Path],
    *,
    contract: Any = None,
    param_values: dict[str, Any] | None = None,
    param_statuses: dict[str, str] | None = None,
    param_sources: dict[str, str] | None = None,
    method_compatibility: str | None = None,
    design_override: dict[str, Any] | None = None,
    adaptation_records: list[dict[str, Any]] | None = None,
    save_dir: str | Path | None = None,
    allow_questions: bool = True,
) -> DatasetFlowResult | None:
    """Build/persist a DatasetSpec and compute the next data clarification question.

    Returns ``None`` when the contract has no expression matrix input profile
    (non-matrix workflows are not affected).
    """
    param_values = dict(param_values or {})
    param_statuses = dict(param_statuses or {})
    param_sources = dict(param_sources or {})
    matrix_key: str | None = None
    matrix_profile: str | None = None
    group_key: str | None = None
    for key, raw in inputs.items():
        spec = contract.inputs.get(key) if contract is not None and key in contract.inputs else None
        profile = resolve_profile(spec) if spec is not None else None
        if profile in _MATRIX_PROFILES and matrix_key is None:
            matrix_key, matrix_profile = key, profile
        elif profile in _GROUP_PROFILES and group_key is None:
            group_key = key
    if matrix_key is None or matrix_profile is None:
        return None
    matrix_path = Path(str(inputs[matrix_key]))
    if not matrix_path.is_file():
        return None

    parsed_group = parse_group_table(inputs[group_key]) if group_key and Path(str(inputs[group_key])).is_file() else None
    sample_hints = parsed_group.get("samples") if parsed_group else None
    try:
        profile_result = DataProfiler(sample_hints=sample_hints).inspect(matrix_path)
    except Exception:
        return None

    spec = DatasetSpec(dataset_id=dataset_id_from_inputs(inputs))
    for key, raw in inputs.items():
        path = Path(str(raw))
        if not path.exists():
            continue
        input_spec = contract.inputs.get(key) if contract is not None and key in contract.inputs else None
        role = resolve_profile(input_spec) if input_spec is not None else key
        if path.is_file():
            spec.files.append(DatasetFile.from_path(path, role=role))

    interviewer = DataInterviewer(
        spec,
        target_profile=matrix_profile,
        design_required=group_key is not None,
        confirm_inferred_scale=False,
    )
    interviewer.apply_profile_result(profile_result)
    # Refine non-count scale from filename/column hints (TPM vs FPKM vs other).
    if profile_result.expression_scale_hint == "continuous_nonnegative":
        scale_hint = _detect_scale_hint_from_matrix(
            matrix_path, getattr(profile_result, "sample_columns", None)
        )
        if scale_hint:
            spec.set_inferred(
                "expression_scale", scale_hint, source="profiler",
                evidence=f"continuous_nonnegative values with filename/column hint={scale_hint}",
                confidence=0.5,
            )
        elif not spec.fields.get("expression_scale") or spec.expression_scale in (None, "counts"):
            spec.set_inferred(
                "expression_scale", "other", source="profiler",
                evidence="continuous non-negative values; TPM/FPKM scale must be confirmed",
                confidence=0.4,
            )
    elif profile_result.expression_scale_hint == "log_like":
        spec.set_inferred(
            "expression_scale", "logcpm", source="profiler",
            evidence="negative/small-range values suggest log-transformed expression",
            confidence=0.5,
        )

    # Experimental design: a user-supplied grouping table (or a clarified
    # answer) is a data-backed fact, not an LLM guess.
    design_meta = {}
    if parsed_group is not None:
        design_meta = {
            "columns": list(parsed_group.get("columns") or []),
            "batch_column": parsed_group.get("batch_column"),
            "pairing_column": parsed_group.get("pairing_column"),
            "technical_replicate_column": parsed_group.get("technical_replicate_column"),
            "biological_unit_column": parsed_group.get("biological_unit_column"),
            "replicate_type_column": parsed_group.get("replicate_type_column"),
            "timepoint_column": parsed_group.get("timepoint_column"),
            "replicate_classification": (
                "paired" if parsed_group.get("pairing_column") else
                ("technical_replicate_or_repeated_measure_candidate"
                 if (parsed_group.get("technical_replicate_column") or parsed_group.get("biological_unit_column"))
                 else "independent")
            ),
        }
    if isinstance(design_override, dict) and design_override.get("groups"):
        design_value = dict(design_override)
        for k, v in design_meta.items():
            design_value.setdefault(k, v)
        spec.set_user_provided("experimental_design", design_value, evidence="user clarification")
    elif parsed_group is not None:
        spec.set_user_provided(
            "experimental_design",
            {
                "groups": parsed_group["groups"],
                "n_samples": len(parsed_group["samples"]),
                "sample_column": parsed_group["sample_column"],
                "group_column": parsed_group["group_column"],
                "source_file": parsed_group["source_file"],
                **design_meta,
            },
            evidence=f"parsed from {Path(str(inputs[group_key])).name}",
        )
    if parsed_group is not None:
        spec.set_inferred(
            "sample_metadata",
            {
                "samples": parsed_group["samples"],
                "n_samples": len(parsed_group["samples"]),
                "groups": {g: len(s) for g, s in parsed_group["groups"].items()},
                "group_column": parsed_group["group_column"],
            },
            source="metadata_table",
            evidence=f"sample/group columns parsed from {Path(str(inputs[group_key])).name}",
            confidence=0.95,
        )

    # Expression scale: reconcile with task context (explicit / inferred).
    expr_value = param_values.get("expression_type")
    scale = normalize_scale(expr_value)
    scale_status = param_statuses.get("expression_type", "")
    if scale is not None:
        if scale_status in _CONFIRMED_STATUSES:
            source_name = param_sources.get("expression_type") or "task_parameter"
            spec.confirm(
                "expression_scale",
                scale,
                evidence=f"task parameter expression_type={expr_value} ({scale_status}, source={source_name})",
                source=source_name,
            )
        else:
            spec.set_inferred(
                "expression_scale",
                scale,
                source=param_sources.get("expression_type") or "parameter",
                evidence=f"task parameter expression_type={expr_value} ({scale_status or 'unspecified'})",
                confidence=0.6,
            )

    requested_method = param_values.get("method")
    method_status = param_statuses.get("method", "")
    source_info = dict(spec.source_information or {})
    adapter_record = None
    for rec in adaptation_records or []:
        if str(rec.get("input")) == str(group_key):
            adapter_record = rec
            break
    if parsed_group is not None:
        source_info["metadata_original_path"] = (
            adapter_record.get("source") if adapter_record else parsed_group.get("source_file")
        )
        source_info["metadata_original_sha256"] = (
            adapter_record.get("source_sha256") if adapter_record else None
        )
        source_info["metadata_normalized_path"] = (
            adapter_record.get("output") if adapter_record else str(inputs.get(group_key))
        )
        source_info["metadata_original_columns"] = list(parsed_group.get("columns") or [])
        source_info["batch_column"] = parsed_group.get("batch_column")
        source_info["pairing_column"] = parsed_group.get("pairing_column")
        source_info["technical_replicate_column"] = parsed_group.get("technical_replicate_column")
        source_info["biological_unit_column"] = parsed_group.get("biological_unit_column")
        source_info["timepoint_column"] = parsed_group.get("timepoint_column")
    source_info.update({
        "matrix_input": matrix_key,
        "matrix_profile": matrix_profile,
        "group_input": group_key,
        "profiler": {
            "orientation": profile_result.orientation,
            "expression_scale_hint": profile_result.expression_scale_hint,
            "scale_evidence": profile_result.scale_evidence,
            "gene_id_type": profile_result.gene_id_type,
            "duplicate_feature_ids": profile_result.duplicate_feature_ids,
            "missing_cells": profile_result.missing_cells,
        },
    })
    if (
        requested_method
        and str(requested_method).lower() in {"deseq2", "edger"}
        and method_status in _CONFIRMED_STATUSES
    ):
        source_info["requested_method"] = str(requested_method).lower()
    if method_compatibility:
        source_info["method_compatibility"] = method_compatibility
    spec.source_information = source_info

    question = interviewer.next_question() if allow_questions else None

    understanding: DataUnderstandingResult | None = None
    understanding_diagnostics: list[str] = []
    try:
        understanding = build_data_understanding(
            dataset_id=spec.dataset_id,
            files=spec.files,
            profile_result=profile_result,
            spec=spec,
            parsed_group=parsed_group,
        )
    except Exception as exc:  # understanding must never block the main flow
        understanding = None
        diagnostic = (
            f"data_understanding build failed for {spec.dataset_id}: "
            f"{type(exc).__name__}: {exc}"
        )
        understanding_diagnostics.append(diagnostic)
        logger.warning(diagnostic)
        if diagnostic not in spec.warnings:
            spec.warnings.append(diagnostic)

    saved_path: str | None = None
    understanding_path: str | None = None
    if save_dir is not None:
        try:
            target = Path(save_dir) / "datasets" / f"{spec.dataset_id}.json"
            spec.save(target)
            saved_path = str(target.resolve())
            spec.source_information["saved_path"] = saved_path
            if understanding is not None:
                try:
                    under_target = target.parent / f"{spec.dataset_id}.understanding.json"
                    understanding.save(under_target)
                    understanding_path = str(under_target.resolve())
                    spec.source_information["understanding_path"] = understanding_path
                except Exception as exc:
                    understanding_path = None
                    spec.source_information.pop("understanding_path", None)
                    diagnostic = (
                        f"data_understanding save failed for {spec.dataset_id}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    understanding_diagnostics.append(diagnostic)
                    logger.warning(diagnostic)
                    if diagnostic not in spec.warnings:
                        spec.warnings.append(diagnostic)
            spec.save(target)
        except OSError:
            saved_path = None

    notes = [
        f"dataset_spec {spec.dataset_id}: data_type={spec.data_type} "
        f"scale={spec.expression_scale} ({spec.field_status('expression_scale').value})"
    ]
    if understanding is not None:
        notes.append(
            f"data_understanding {spec.dataset_id}: "
            f"data_type={understanding.inferred_data_type} "
            f"({understanding.data_type_confidence.level}), "
            f"expression_type={understanding.inferred_expression_type} "
            f"({understanding.expression_type_confidence.level})"
        )
    if understanding_path:
        notes.append(f"data_understanding saved: {understanding_path}")
    notes.extend(understanding_diagnostics)
    return DatasetFlowResult(
        spec=spec,
        interviewer=interviewer,
        question=question,
        target_profile=matrix_profile,
        matrix_input=matrix_key,
        group_input=group_key,
        saved_path=saved_path,
        notes=notes,
        understanding=understanding,
        understanding_path=understanding_path,
    )


def format_question(question: ClarificationQuestion) -> str:
    """Render a data clarification question with numbered options."""
    lines = [question.question]
    if question.options:
        lines.append("")
        for idx, option in enumerate(question.options, start=1):
            lines.append(f"{idx}. {option.get('label')}（{option.get('value')}）")
        lines.append("")
        lines.append("请直接回复选项文字或对应值。")
    return "\n".join(lines)
