"""Analysis Plan construction & Plan Card rendering (Roadmap Phase 6.4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bioa.core.schemas import AnalysisPlan, AnalysisPlanStep
from bioa.data.selection import selection_display_parts
from bioa.skills.contract import SkillContract

_ADAPT_LABELS = {
    "transcode_text": "编码转换",
    "transpose_table": "矩阵转置",
    "rename_columns": "列重命名",
    "rename_first_column": "特征列重命名",
    "select_columns": "列筛选",
    "reorder_columns": "列排序",
    "drop_blank_rows": "去除空行",
    "trim_values": "去除首尾空白",
    "rename_column_values": "分组值重命名",
    "filter_rows": "行筛选",
    "dedupe_first_column_sum": "重复基因求和聚合",
    "melt_group_indicator": "宽表分组转长表",
}


def build_analysis_plan(
    contract: SkillContract,
    *,
    research_question: str = "",
    dataset_name: str = "",
    detected_data: str = "",
    experimental_design: str = "",
    expression_type: str = "",
    parameters: dict[str, Any] | None = None,
    input_adaptation: str = "",
    warnings: list[str] | None = None,
    steps: list[AnalysisPlanStep] | None = None,
    plan_id: str | None = None,
) -> AnalysisPlan:
    params = dict(parameters or {})
    method = params.get("method")
    plan = AnalysisPlan(
        plan_id=plan_id or f"plan-{contract.name}",
        task_type=contract.name,
        research_question=research_question or contract.description or contract.name,
        dataset_name=dataset_name,
        detected_data=detected_data,
        experimental_design=experimental_design,
        expression_type=expression_type,
        skill=contract.name,
        skill_version=contract.version,
        method=str(method) if method is not None else (params.get("default_method") or "default"),
        parameters={k: v for k, v in params.items() if k != "style"},
        input_adaptation=input_adaptation,
        warnings=list(warnings or []),
        steps=steps or [AnalysisPlanStep(step_id="1", skill=contract.name, title=contract.description or contract.name,
                                        inputs={}, parameters=params)],
    )
    return plan


def plan_from_proposal(
    contract: SkillContract,
    proposal: dict[str, Any],
    *,
    research_question: str = "",
    dataset_name: str = "",
    detected_data: str = "",
    experimental_design: str = "",
    expression_type: str = "",
) -> AnalysisPlan:
    inputs = proposal.get("inputs") or {}
    params = dict(proposal.get("params") or {})
    for key, value in (proposal.get("defaults") or {}).items():
        params.setdefault(key, value)
    adaptation_parts: list[str] = []
    selection = proposal.get("sample_selection")
    if isinstance(selection, dict):
        parts = selection_display_parts(selection)
        if parts:
            adaptation_parts.append("样本筛选：" + "；".join(parts))
    for rec in proposal.get("adaptation") or []:
        source = Path(str(rec.get("source") or "")).name
        ops = rec.get("ops") or []
        labels = "/".join(_ADAPT_LABELS.get(op.get("op"), str(op.get("op"))) for op in ops)
        target = Path(str(rec.get("output") or "")).name
        adaptation_parts.append(f"{source} -> {target}" + (f" ({labels})" if labels else ""))
    warnings = list(proposal.get("warnings") or [])
    if not dataset_name and inputs:
        first = next(iter(inputs.values()))
        dataset_name = Path(str(first)).name
    if not detected_data:
        profiles = []
        for key, path in inputs.items():
            spec = contract.inputs.get(key)
            fmt = getattr(spec, "format", None) if spec else None
            if fmt:
                profiles.append(str(fmt))
        detected_data = ", ".join(sorted(set(profiles))) or "file input"
    return build_analysis_plan(
        contract,
        research_question=research_question,
        dataset_name=dataset_name,
        detected_data=detected_data,
        experimental_design=experimental_design,
        expression_type=expression_type or str(params.get("expression_type") or ""),
        parameters=params,
        input_adaptation="; ".join(adaptation_parts),
        warnings=warnings,
    )
