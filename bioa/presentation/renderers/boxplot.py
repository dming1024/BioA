from __future__ import annotations

from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import nice_ticks, plot_area
from bioa.presentation.renderers.common import quantile, to_float, truncate


class BoxplotRenderer(Renderer):
    name = "boxplot"

    def _groups(self, result: Any):
        header, rows, meta = load_display_table(result)
        groups: list[tuple[str, list[float]]] = []
        for j in range(1, len(header)):
            vals = [v for v in (to_float(r[j]) if j < len(r) else None for r in rows) if v is not None]
            if vals:
                groups.append((header[j], vals))
        if not groups:
            # single-column table: treat rows as one group
            name = header[0] if header else "value"
            vals = [v for v in (to_float(r[0]) if r else None for r in rows) if v is not None]
            if vals:
                groups = [(name, vals)]
        if not groups:
            raise ValueError("boxplot: no numeric values")
        return header, groups, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._groups(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        header, groups, meta = self._groups(result)
        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st)
        all_vals = [v for _, vals in groups for v in vals]
        vmin, vmax = min(all_vals), max(all_vals)
        if vmin == vmax:
            vmin, vmax = vmin - 1, vmax + 1

        def sy(v: float) -> float:
            return y1 - (v - vmin) / (vmax - vmin) * (y1 - y0)

        fg = st.get("foreground", "#222222")
        palette = st.get("palette") or ["#0072B2"]
        n = len(groups)
        for i, (label, vals) in enumerate(groups):
            cx = x0 + (i + 0.5) * (x1 - x0) / n
            bw = min(70.0, (x1 - x0) / n * 0.5)
            q1, med, q3 = quantile(vals, 0.25), quantile(vals, 0.5), quantile(vals, 0.75)
            iqr = q3 - q1
            lo = max(vmin, min(vals))
            hi = min(vmax, max(vals))
            color = palette[i % len(palette)]
            svg.line(cx, sy(lo), cx, sy(q1), stroke=fg)
            svg.line(cx, sy(q3), cx, sy(hi), stroke=fg)
            svg.line(cx - bw / 3, sy(lo), cx + bw / 3, sy(lo), stroke=fg)
            svg.line(cx - bw / 3, sy(hi), cx + bw / 3, sy(hi), stroke=fg)
            svg.rect(cx - bw / 2, sy(q3), bw, max(sy(q1) - sy(q3), 1), fill=color, stroke=fg, opacity=0.75)
            svg.line(cx - bw / 2, sy(med), cx + bw / 2, sy(med), stroke=fg, stroke_width=2)
            svg.text(cx, y1 + 18, truncate(label, 14), size=max(9, st["font_size"] * 0.65), fill=fg)
        for tick in nice_ticks(vmin, vmax, 5):
            if vmin <= tick <= vmax:
                svg.line(x0 - 4, sy(tick), x0, sy(tick), stroke=fg)
                svg.text(x0 - 8, sy(tick) + 4, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg, anchor="end")
        svg.text((x0 + x1) / 2, 22, st.get("title") or "Boxplot", size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        metadata = {"renderer": "boxplot", "groups": [g for g, _ in groups],
                    "n_groups": len(groups), "style": st, **meta}
        return FigureArtifact(renderer="boxplot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
