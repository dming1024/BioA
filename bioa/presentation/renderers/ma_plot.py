from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import nice_ticks, plot_area
from bioa.presentation.renderers.common import col, to_float


class MAPlotRenderer(Renderer):
    name = "ma_plot"

    def _load(self, result: Any):
        header, rows, meta = load_display_table(result, preferred=("de_result",))
        li = col(header, ("logfc", "log2fc", "log2foldchange", "lfc"))
        ai = col(header, ("basemean", "aveexpr", "mean", "meanexpression", "average"))
        gi = col(header, ("gene", "gene_id", "symbol"))
        pi = col(header, ("padj", "fdr", "qvalue"))
        if li is None:
            raise ValueError("ma_plot: missing logFC column")
        pts = []
        for idx, r in enumerate(rows):
            lfc = to_float(r[li]) if li < len(r) else None
            if lfc is None:
                continue
            if ai is not None and ai < len(r):
                mean = to_float(r[ai])
                a = math.log2(mean + 1) if mean is not None and mean >= 0 else None
            else:
                a = None
            if a is None:
                a = idx * 1.0  # deterministic rank fallback when no mean column exists
            gene = r[gi] if gi is not None and gi < len(r) else ""
            padj = to_float(r[pi]) if pi is not None and pi < len(r) else None
            pts.append((gene, a, lfc, padj))
        if not pts:
            raise ValueError("ma_plot: no numeric rows")
        return header, pts, ai is not None, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._load(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        base_params = (result.parameters if hasattr(result, "parameters") else result.get("parameters", {}) if isinstance(result, dict) else {}) or {}
        header, pts, has_mean, meta = self._load(result)
        padj_cut = float(params.get("padj_cutoff", base_params.get("padj_cutoff", 0.05)))
        lfc_cut = float(params.get("lfc_cutoff", base_params.get("lfc_cutoff", 1.0)))
        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st)
        xmin, xmax = min(p[1] for p in pts), max(p[1] for p in pts)
        ymin, ymax = min(min(p[2] for p in pts), -lfc_cut), max(max(p[2] for p in pts), lfc_cut)
        if xmin == xmax:
            xmin, xmax = xmin - 1, xmax + 1
        ymin, ymax = ymin * 1.1, ymax * 1.1

        def sx(v: float) -> float:
            return x0 + (v - xmin) / (xmax - xmin) * (x1 - x0)

        def sy(v: float) -> float:
            return y1 - (v - ymin) / (ymax - ymin) * (y1 - y0)

        fg = st.get("foreground", "#222222")
        svg.line(x0, sy(0), x1, sy(0), stroke=fg, stroke_width=0.9, dash="4,3", opacity=0.7)
        svg.line(x0, sy(lfc_cut), x1, sy(lfc_cut), stroke=st.get("up", "#C0392B"), stroke_width=0.7, dash="2,3", opacity=0.6)
        svg.line(x0, sy(-lfc_cut), x1, sy(-lfc_cut), stroke=st.get("down", "#2471A3"), stroke_width=0.7, dash="2,3", opacity=0.6)
        n_up = n_down = n_ns = 0
        for gene, a, lfc, padj in pts:
            sig = (padj is not None and padj < padj_cut and abs(lfc) >= lfc_cut)
            if sig and lfc > 0:
                color = st.get("up", "#C0392B"); n_up += 1
            elif sig and lfc < 0:
                color = st.get("down", "#2471A3"); n_down += 1
            else:
                color = st.get("neutral", "#999999"); n_ns += 1
            svg.circle(sx(a), sy(lfc), 2.0, fill=color, opacity=0.75)
        for tick in nice_ticks(xmin, xmax, 6):
            if xmin <= tick <= xmax:
                svg.line(sx(tick), y1, sx(tick), y1 + 4, stroke=fg)
                svg.text(sx(tick), y1 + 18, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg)
        for tick in nice_ticks(ymin, ymax, 5):
            if ymin <= tick <= ymax:
                svg.line(x0 - 4, sy(tick), x0, sy(tick), stroke=fg)
                svg.text(x0 - 8, sy(tick) + 4, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg, anchor="end")
        svg.text((x0 + x1) / 2, svg.height * 100 - 10, "A (mean expression, log2 scale)" if has_mean else "A (rank fallback; no mean column)",
                 size=max(11, st["font_size"]), fill=fg)
        svg.text(16, (y0 + y1) / 2, "log2 fold change", size=max(11, st["font_size"]), fill=fg, rotate=-90)
        svg.text((x0 + x1) / 2, 22, st.get("title") or "MA Plot", size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        lx = x1 + 12
        for i, (label, color, n) in enumerate([("Up", st.get("up", "#C0392B"), n_up), ("Down", st.get("down", "#2471A3"), n_down), ("NS", st.get("neutral", "#999999"), n_ns)]):
            ly = y0 + 15 + i * 22
            svg.circle(lx, ly, 4, fill=color)
            svg.text(lx + 10, ly + 4, f"{label}: {n}", size=max(9, st["font_size"] * 0.72), fill=fg, anchor="start")
        metadata = {"renderer": "ma_plot", "n_points": len(pts), "n_up": n_up, "n_down": n_down,
                    "has_mean_column": has_mean, "style": st, **meta}
        return FigureArtifact(renderer="ma_plot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
