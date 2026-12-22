from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import SVG, nice_ticks
from bioa.presentation.renderers.common import col, to_float, truncate


class EnrichmentPlotRenderer(Renderer):
    name = "enrichment_plot"

    def _load(self, result: Any):
        header, rows, meta = load_display_table(result)
        ti = col(header, ("term", "pathway", "description", "name", "gene_set", "term_name", "id"))
        pi = col(header, ("padj", "fdr", "qvalue", "adjusted_pvalue", "pvalue", "p_value", "pval", "p"))
        if ti is None or pi is None:
            raise ValueError("enrichment_plot requires term and pvalue/padj columns")
        items = []
        for r in rows:
            p = to_float(r[pi]) if pi < len(r) else None
            if p is None or p < 0:
                continue
            term = r[ti] if ti < len(r) else ""
            items.append((term, -math.log10(max(p, 1e-300)), p))
        if not items:
            raise ValueError("enrichment_plot: no valid rows")
        items.sort(key=lambda x: x[1], reverse=True)
        return items, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._load(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        items, meta = self._load(result)
        top_n = int(params.get("top_n", 15))
        items = items[:top_n]
        row_h = 24.0
        left, top, right, bottom = 240.0, 55.0, 70.0, 55.0
        width = max(st["figure_width"], (left + 400 + right) / 100.0)
        height = max(st["figure_height"], (top + row_h * len(items) + bottom) / 100.0)
        svg = SVG(width, height, background=st.get("background", "#FFFFFF"))
        fg = st.get("foreground", "#222222")
        fs = max(9.0, st["font_size"] * 0.68)
        max_val = max(i[1] for i in items) or 1.0
        plot_w = width * 100 - left - right
        svg.text((left + plot_w / 2), 26, st.get("title") or "Pathway Enrichment",
                 size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        palette = st.get("palette") or ["#0072B2"]
        for i, (term, score, p) in enumerate(items):
            y = top + i * row_h
            w = plot_w * score / max_val
            svg.rect(left, y, w, row_h - 6, fill=palette[i % len(palette)], opacity=0.8)
            svg.text(left - 8, y + row_h * 0.62, truncate(term, 34), size=fs, fill=fg, anchor="end")
            svg.text(left + w + 6, y + row_h * 0.62, f"{score:.1f}", size=fs, fill=fg, anchor="start")
        # x axis
        y_axis = top + len(items) * row_h
        svg.line(left, y_axis, left + plot_w, y_axis, stroke=fg)
        for tick in nice_ticks(0, max_val, 5):
            if 0 <= tick <= max_val:
                tx = left + plot_w * tick / max_val
                svg.line(tx, y_axis, tx, y_axis + 4, stroke=fg)
                svg.text(tx, y_axis + 18, f"{tick:g}", size=fs, fill=fg)
        svg.text(left + plot_w / 2, height * 100 - 10, "-log10(p-value / FDR)", size=max(10, st["font_size"] * 0.9), fill=fg)
        metadata = {
            "renderer": "enrichment_plot",
            "terms": [{"term": t, "score": round(s, 4), "p": p} for t, s, p in items],
            "style": st, **meta,
        }
        return FigureArtifact(renderer="enrichment_plot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
