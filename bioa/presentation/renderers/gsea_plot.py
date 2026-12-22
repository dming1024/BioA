from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import nice_ticks, plot_area
from bioa.presentation.renderers.common import col, to_float, truncate


class GSEAPlotRenderer(Renderer):
    name = "gsea_plot"

    def _load(self, result: Any):
        header, rows, meta = load_display_table(result)
        si = col(header, ("nes", "es", "enrichment_score", "score", "metric"))
        ni = col(header, ("term", "pathway", "name", "gene_set", "gene", "ont", "id"))
        if si is None:
            raise ValueError("gsea_plot requires a score column (NES/ES/score/metric)")
        items = []
        for idx, r in enumerate(rows):
            v = to_float(r[si]) if si < len(r) else None
            if v is None:
                continue
            label = r[ni] if ni is not None and ni < len(r) else str(idx + 1)
            items.append((label, v))
        if not items:
            raise ValueError("gsea_plot: no numeric score rows")
        label_col_name = (header[ni].strip().lower() if ni is not None and ni < len(header) else "")
        has_labels = ni is not None and label_col_name not in {"gene", "gene_id", "geneid", "symbol", "ensembl", "entrez", "id"}
        return items, has_labels, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._load(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        items, has_labels, meta = self._load(result)
        top_n = int(params.get("top_n", 15))
        if has_labels:
            items = sorted(items, key=lambda x: abs(x[1]), reverse=True)[:top_n]
            return self._render_bars(items, st, meta, params)
        return self._render_line(items, st, meta, params)

    def _render_bars(self, items, st, meta, params):
        from bioa.presentation.svg import SVG
        row_h = 24.0
        left, top, right, bottom = 240.0, 55.0, 70.0, 55.0
        width = max(st["figure_width"], (left + 400 + right) / 100.0)
        height = max(st["figure_height"], (top + row_h * len(items) + bottom) / 100.0)
        svg = SVG(width, height, background=st.get("background", "#FFFFFF"))
        fg = st.get("foreground", "#222222")
        fs = max(9.0, st["font_size"] * 0.68)
        max_abs = max(abs(v) for _, v in items) or 1.0
        plot_w = width * 100 - left - right
        mid = left + plot_w / 2
        svg.text((left + plot_w / 2), 26, st.get("title") or "GSEA",
                 size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        svg.line(mid, top - 6, mid, top + len(items) * row_h, stroke=fg, stroke_width=0.8)
        for i, (label, score) in enumerate(items):
            y = top + i * row_h
            w = plot_w / 2 * abs(score) / max_abs
            color = st.get("up", "#C0392B") if score > 0 else st.get("down", "#2471A3")
            if score >= 0:
                svg.rect(mid, y, w, row_h - 6, fill=color, opacity=0.8)
            else:
                svg.rect(mid - w, y, w, row_h - 6, fill=color, opacity=0.8)
            svg.text(left - 8, y + row_h * 0.62, truncate(label, 34), size=fs, fill=fg, anchor="end")
        metadata = {"renderer": "gsea_plot", "terms": [{"term": l, "score": round(v, 4)} for l, v in items],
                    "style": st, **meta}
        return FigureArtifact(renderer="gsea_plot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)

    def _render_line(self, items, st, meta, params):
        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st)
        vals = [v for _, v in items]
        vmin, vmax = min(vals), max(vals)
        if vmin == vmax:
            vmin, vmax = vmin - 1, vmax + 1
        n = max(len(vals) - 1, 1)

        def sx(i: int) -> float:
            return x0 + i / n * (x1 - x0)

        def sy(v: float) -> float:
            return y1 - (v - vmin) / (vmax - vmin) * (y1 - y0)

        fg = st.get("foreground", "#222222")
        d = " ".join(f"{'M' if i == 0 else 'L'} {sx(i):.2f} {sy(v):.2f}" for i, v in enumerate(vals))
        svg.path(d, stroke=st.get("up", "#C0392B"), stroke_width=2.0)
        if vmin <= 0 <= vmax:
            svg.line(x0, sy(0), x1, sy(0), stroke=fg, stroke_width=0.7, dash="3,3")
        svg.text((x0 + x1) / 2, svg.height * 100 - 10, "Rank", size=max(11, st["font_size"]), fill=fg)
        svg.text(16, (y0 + y1) / 2, params.get("y_label", "Enrichment score"), size=max(11, st["font_size"]), fill=fg, rotate=-90)
        svg.text((x0 + x1) / 2, 22, st.get("title") or "GSEA Running Score", size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        metadata = {"renderer": "gsea_plot", "n_points": len(vals), "min": vmin, "max": vmax, "style": st, **meta}
        return FigureArtifact(renderer="gsea_plot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
