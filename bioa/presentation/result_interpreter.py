"""Structured result interpretation (Roadmap Phase 5.6 / professional reading).

Deterministic interpreter that only cites numbers present in the
``AnalysisResult`` (summary / parameters / validation).  It never invents
statistics.  An optional ``provider`` callable may enrich narrative text, but
all quantitative facts remain those of the result.
"""

from __future__ import annotations

from typing import Any, Callable

from pydantic import BaseModel, Field


class InterpretationResult(BaseModel):
    result_id: str | None = None
    skill: str = ""
    title: str = ""
    summary: str = ""
    key_findings: list[str] = Field(default_factory=list)
    statistics: dict[str, Any] = Field(default_factory=dict)
    interpretation: str = ""
    limitations: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    language: str = "zh"


def _summary_of(result: Any) -> dict[str, Any]:
    if hasattr(result, "model_dump"):
        data = result.model_dump(by_alias=True)
    elif isinstance(result, dict):
        data = result
    else:
        data = {}
    summary = data.get("summary") or {}
    return summary if isinstance(summary, dict) else {}


def _get(result: Any, attr: str, default: Any = None) -> Any:
    if isinstance(result, dict):
        return result.get(attr, default)
    return getattr(result, attr, default)


class ResultInterpreter:
    def __init__(self, *, provider: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None):
        self.provider = provider

    def interpret(self, result: Any, *, language: str = "zh") -> InterpretationResult:
        skill = str(_get(result, "skill_name", "") or _get(result, "skill", ""))
        summary = _summary_of(result)
        params = _get(result, "parameters", {}) or {}
        validation = _get(result, "validation", {}) or {}
        result_id = _get(result, "result_id")
        artifacts = _get(result, "artifacts", []) or []
        art_names = [
            (a.get("name") if isinstance(a, dict) else getattr(a, "name", None))
            for a in artifacts
        ]

        statistics: dict[str, Any] = {}
        for key in (
            "n_tested", "n_significant", "n_up", "n_down", "method", "contrast",
            "expression_type", "inference_type", "treatment", "control",
        ):
            if key in summary and summary[key] is not None:
                statistics[key] = summary[key]

        findings: list[str] = []
        limitations: list[str] = []
        suggestions: list[str] = []

        if skill == "differential_expression" or (
            not skill and "n_significant" in summary
        ):
            method = summary.get("method") or params.get("method") or "unknown"
            contrast = summary.get("contrast") or params.get("contrast") or "unknown"
            expr_type = summary.get("expression_type") or params.get("expression_type") or "unknown"
            inference = summary.get("inference_type") or params.get("inference_type")
            if not inference:
                inference = "exploratory" if expr_type not in ("counts", "unknown") else "unknown"
            findings.append(f"统计方法：{method}；对比方向：{contrast}（logFC>0 表示前者相对后者上调）。")
            if "n_tested" in summary:
                findings.append(f"共检验 {summary.get('n_tested')} 个基因。")
            if any(k in summary for k in ("n_significant", "n_up", "n_down")):
                findings.append(
                    f"按阈值 padj<{params.get('padj_cutoff', 0.05)}、|logFC|>={params.get('lfc_cutoff', 1.0)}："
                    f"显著基因 {summary.get('n_significant', 'NA')} 个"
                    f"（上调 {summary.get('n_up', 'NA')}，下调 {summary.get('n_down', 'NA')}）。"
                )
            findings.append(f"表达量尺度：{expr_type}；推断类型：{inference}。")
            if expr_type != "counts":
                limitations.append(
                    f"输入表达尺度为 {expr_type} 而非原始 counts；以 counts 为前提的方法可能不适用，结果应视为探索性。"
                )
            if inference == "exploratory" or expr_type != "counts":
                limitations.append("结果为探索性（exploratory），不可直接作为确证性结论。")
            input_qc = validation.get("input_qc") or {}
            for issue in input_qc.get("issues") or []:
                if issue.get("severity") == "WARNING":
                    limitations.append(f"输入质控提示：{issue.get('message')}")
                elif issue.get("severity") == "BLOCKER":
                    limitations.append(f"输入质控阻断项：{issue.get('message')}")
            output_qc = validation.get("output_qc") or {}
            for issue in output_qc.get("issues") or []:
                if issue.get("severity") == "WARNING":
                    limitations.append(f"输出质控提示：{issue.get('message')}")
            if summary.get("n_significant") == 0:
                suggestions.append("当前阈值下无显著基因，可结合生物学背景检查阈值、样本量或对比方向。")
                suggestions.append("可查看 QC 与可视化结果（火山图/MA 图）确认数据质量。")
            else:
                suggestions.append("可对差异基因列表进行富集分析（enrichment_analysis）或 GSEA（gsea_prerank）。")
                suggestions.append("可使用火山图、热图、MA 图等展示结果，并调整样式而无需重跑统计。")
            stats = dict(statistics)
            title = "差异表达分析结果解读"
            summary_line = (
                f"{contrast} 差异分析（{method}）完成："
                f"检验 {statistics.get('n_tested', 'NA')} 个基因，"
                f"显著 {statistics.get('n_significant', 'NA')} 个"
                f"（上调 {statistics.get('n_up', 'NA')}，下调 {statistics.get('n_down', 'NA')}）。"
            )
            interp = " ".join(findings)
        else:
            title = f"{skill or '分析'}结果解读"
            stats = dict(statistics)
            for key, value in summary.items():
                if isinstance(value, (int, float, str)) and key not in stats:
                    stats.setdefault(key, value)
            if summary:
                findings.append("结果摘要：" + "；".join(f"{k}={v}" for k, v in list(summary.items())[:8]) + "。")
            else:
                findings.append("该技能未提供结构化 summary，仅列出已生成产物。")
            if art_names:
                findings.append("产物：" + "、".join(str(a) for a in art_names if a) + "。")
            for issue in (validation.get("output_qc") or {}).get("issues") or []:
                if issue.get("severity") in ("WARNING", "BLOCKER"):
                    limitations.append(str(issue.get("message")))
            summary_line = f"{skill or '分析'} 已完成，共生成 {len([a for a in art_names if a])} 个产物。"
            interp = " ".join(findings)
            suggestions.append("可基于结果进一步做下游分析或重新渲染图表，无需重跑统计。")

        if not limitations:
            limitations.append("结果解释需结合实验设计与生物学背景；统计显著不等同于因果或临床结论。")

        if self.provider is not None:
            try:
                facts = {
                    "skill": skill, "summary": summary, "parameters": params,
                    "statistics": stats, "limitations": limitations,
                }
                out = self.provider(interp, facts)
                if isinstance(out, dict):
                    if isinstance(out.get("interpretation"), str) and out["interpretation"].strip():
                        interp = out["interpretation"].strip()
                    extra_lims = out.get("limitations")
                    if isinstance(extra_lims, list):
                        limitations.extend(str(x) for x in extra_lims if str(x).strip())
            except Exception:
                pass

        return InterpretationResult(
            result_id=result_id, skill=skill, title=title, summary=summary_line,
            key_findings=findings, statistics=stats, interpretation=interp,
            limitations=limitations, suggestions=suggestions, language=language,
        )
