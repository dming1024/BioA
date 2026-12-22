"""Layered context management (Roadmap Phase 6.6).

Separates Project / Dataset / Task / Analysis / Presentation context so
follow-up requests resolve to the right object, e.g.:

* “换成 Nature 风格” → presentation context of the latest figure/result
  (does NOT restart differential expression);
* “对刚才的差异基因做 GSEA” → latest analysis result from
  differential_expression.
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class ContextScope(str, Enum):
    PROJECT = "project"
    DATASET = "dataset"
    TASK = "task"
    ANALYSIS = "analysis"
    PRESENTATION = "presentation"


_STYLE_KEYWORDS = ("风格", "样式", "主题", "配色", "字体", "字号", "style", "theme", "palette", "color", "颜色", "网格", "旋转", "高亮", "标注")
_DOWNSTREAM_MAP = {
    "gsea": "gsea_prerank",
    "富集": "enrichment_analysis",
    "enrichment": "enrichment_analysis",
    "ora": "enrichment_analysis",
    "热图": "deg_heatmap",
    "heatmap": "deg_heatmap",
    "火山图": "visualize_de",
    "volcano": "visualize_de",
    "可视化": "visualize_de",
    "生存": "survival_analysis",
    "survival": "survival_analysis",
    "wgcna": "wgcna_coexpression",
}


class ContextManager:
    def __init__(self):
        self._scopes: dict[ContextScope, dict[str, Any]] = {s: {} for s in ContextScope}

    # -- low-level access --------------------------------------------------
    def set(self, scope: ContextScope | str, key: str, value: Any) -> None:
        self._scopes[ContextScope(scope)][key] = value

    def get(self, scope: ContextScope | str, key: str, default: Any = None) -> Any:
        return self._scopes[ContextScope(scope)].get(key, default)

    def update(self, scope: ContextScope | str, values: dict[str, Any]) -> None:
        self._scopes[ContextScope(scope)].update(values)

    def scope(self, scope: ContextScope | str) -> dict[str, Any]:
        return dict(self._scopes[ContextScope(scope)])

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {s.value: dict(v) for s, v in self._scopes.items()}

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> "ContextManager":
        ctx = cls()
        for s in ContextScope:
            if isinstance(data.get(s.value), dict):
                ctx.update(s, data[s.value])
        return ctx

    # -- integration with legacy flat project memory ----------------------
    @classmethod
    def from_legacy_memory(cls, memory: dict[str, Any]) -> "ContextManager":
        ctx = cls()
        for key, value in (memory or {}).items():
            if key in ("project_name", "data_root", "last_task_id", "last_skill", "last_run_id"):
                ctx.set(ContextScope.PROJECT, key, value)
            elif key.startswith("input:"):
                ctx.set(ContextScope.DATASET, key.split(":", 1)[1], value)
            elif key.startswith("summary:"):
                ctx.set(ContextScope.ANALYSIS, f"summary:{key.split(':', 1)[1]}", value)
            elif key.startswith("params:"):
                skill = key.split(":", 1)[1]
                ctx.set(ContextScope.ANALYSIS, "skill_params", {**ctx.get(ContextScope.ANALYSIS, "skill_params", {}), skill: value})
            elif key.startswith("latest_artifact:"):
                ctx.set(ContextScope.ANALYSIS, key, value)
            elif key in ("style", "highlight_genes"):
                ctx.set(ContextScope.PRESENTATION, key, value)
            elif key.startswith("param:"):
                ctx.set(ContextScope.ANALYSIS, key, value)
        return ctx

    # -- reference resolution ---------------------------------------------
    def resolve_reference(self, content: str | None, *, last_skill: str | None = None) -> dict[str, Any]:
        """Interpret follow-up text against existing layered context."""
        text = (content or "").lower()
        analysis = self._scopes[ContextScope.ANALYSIS]
        presentation = self._scopes[ContextScope.PRESENTATION]

        if any(k in text for k in _STYLE_KEYWORDS):
            target_skill = last_skill or (self.get(ContextScope.PROJECT, "last_skill"))
            if not target_skill:
                for key in analysis:
                    if key.startswith("summary:"):
                        target_skill = key.split(":", 1)[1]
                        break
            return {
                "scope": ContextScope.PRESENTATION.value,
                "action": "modify_presentation",
                "skill": target_skill,
                "rerun_statistics": False,
                "latest_figure": presentation.get("latest_figure"),
                "style": presentation.get("style"),
            }

        if any(k in text for k in ("gsea", "富集", "enrichment", "ora", "热图", "heatmap", "火山图", "volcano", "可视化", "生存", "survival", "wgcna")) or "刚才" in text or "上面" in text or "previous" in text:
            downstream = None
            for kw, skill in _DOWNSTREAM_MAP.items():
                if kw in text:
                    downstream = skill
                    break
            upstream_summary = None
            upstream_result_id = None
            for src in ("differential_expression", last_skill or ""):
                if src and f"summary:{src}" in analysis:
                    upstream_summary = analysis[f"summary:{src}"]
                    upstream_result_id = analysis.get(f"latest_result_id:{src}")
                    break
            return {
                "scope": ContextScope.ANALYSIS.value,
                "action": "downstream_analysis" if downstream else "reuse_analysis",
                "skill": downstream,
                "upstream_skill": "differential_expression" if upstream_summary is not None else None,
                "upstream_result_id": upstream_result_id,
                "upstream_summary": upstream_summary,
                "rerun_statistics": True,
            }
        return {"scope": None, "action": "new_task", "rerun_statistics": True}

    def record_analysis(self, skill: str, *, result_id: str | None = None, summary: dict[str, Any] | None = None,
                        params: dict[str, Any] | None = None) -> None:
        if result_id:
            self.set(ContextScope.ANALYSIS, f"latest_result_id:{skill}", result_id)
            self.set(ContextScope.ANALYSIS, "latest_result_id", result_id)
        if summary is not None:
            self.set(ContextScope.ANALYSIS, f"summary:{skill}", summary)
        if params is not None:
            skill_params = dict(self.get(ContextScope.ANALYSIS, "skill_params", {}))
            skill_params[skill] = params
            self.set(ContextScope.ANALYSIS, "skill_params", skill_params)
        self.set(ContextScope.PROJECT, "last_skill", skill)

    def record_presentation(self, *, figure_id: str | None = None, style: dict[str, Any] | None = None) -> None:
        if figure_id:
            self.set(ContextScope.PRESENTATION, "latest_figure", figure_id)
        if style is not None:
            self.set(ContextScope.PRESENTATION, "style", dict(style))
