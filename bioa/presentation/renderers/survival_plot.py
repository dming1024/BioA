from __future__ import annotations

from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import nice_ticks, plot_area
from bioa.presentation.renderers.common import col, to_float

_TRUTHY = {"1", "dead", "deceased", "event", "yes", "true", "positive"}


class SurvivalPlotRenderer(Renderer):
    name = "survival_plot"

    def _load(self, result: Any):
        header, rows, meta = load_display_table(result)
        ti = col(header, ("time", "os_time", "os.time", "survival_time", "futime", "follow_up"))
        ei = col(header, ("event", "status", "os_status", "os.status", "dead", "vital_status"))
        gi = col(header, ("group", "condition", "arm", "cohort", "treatment"))
        if ti is None or ei is None:
            raise ValueError("survival_plot requires time and event columns")
        records: list[tuple[float, int, str]] = []
        for r in rows:
            t = to_float(r[ti]) if ti < len(r) else None
            if t is None or t < 0:
                continue
            raw_e = r[ei].strip().lower() if ei < len(r) else ""
            if raw_e in _TRUTHY:
                e = 1
            else:
                ev = to_float(raw_e)
                e = 1 if ev == 1 else 0
            group = r[gi].strip() if gi is not None and gi < len(r) else "all"
            records.append((t, e, group or "all"))
        if not records:
            raise ValueError("survival_plot: no valid time/event rows")
        return records, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._load(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        records, meta = self._load(result)
        groups: dict[str, list[tuple[float, int]]] = {}
        for t, e, g in records:
            groups.setdefault(g, []).append((t, e))
        curves: dict[str, list[tuple[float, float]]] = {}
        summary: dict[str, dict[str, Any]] = {}
        median_max: dict[str, float] = {}
        max_time = max(t for t, _, _ in records)
        for g, items in groups.items():
            times = sorted({t for t, _ in items})
            surv = 1.0
            curve = [(0.0, 1.0)]
            median = None
            for t in times:
                at_risk = sum(1 for tt, _ in items if tt >= t)
                events = sum(1 for tt, e in items if tt == t and e == 1)
                if at_risk > 0 and events > 0:
                    surv *= (1 - events / at_risk)
                    curve.append((t, surv))
                    if median is None and surv <= 0.5:
                        median = t
            curves[g] = curve
            summary[g] = {"n": len(items), "events": sum(e for _, e in items), "median_survival": median}
        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st)

        def sx(v: float) -> float:
            return x0 + (v / max_time) * (x1 - x0) if max_time > 0 else x0

        def sy(v: float) -> float:
            return y1 - v * (y1 - y0)

        fg = st.get("foreground", "#222222")
        palette = st.get("palette") or ["#0072B2"]
        for i, (g, curve) in enumerate(curves.items()):
            color = palette[i % len(palette)]
            d_parts = []
            for k, (t, s) in enumerate(curve):
                if k == 0:
                    d_parts.append(f"M {sx(t):.2f} {sy(s):.2f}")
                else:
                    prev_t = curve[k - 1][0]
                    d_parts.append(f"L {sx(t):.2f} {sy(curve[k - 1][1]):.2f} L {sx(t):.2f} {sy(s):.2f}")
            d_parts.append(f"L {sx(max_time):.2f} {sy(curve[-1][1]):.2f}")
            svg.path(" ".join(d_parts), stroke=color, stroke_width=2.0)
            # legend
            ly = y0 + 15 + i * 22
            svg.line(x1 + 10, ly, x1 + 30, ly, stroke=color, stroke_width=2)
            svg.text(x1 + 35, ly + 4, g, size=max(9, st["font_size"] * 0.72), fill=fg, anchor="start")
        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            svg.line(x0 - 4, sy(frac), x0, sy(frac), stroke=fg)
            svg.text(x0 - 8, sy(frac) + 4, f"{frac:.2f}", size=max(9, st["font_size"] * 0.7), fill=fg, anchor="end")
        for tick in nice_ticks(0, max_time, 5):
            if 0 <= tick <= max_time:
                svg.line(sx(tick), y1, sx(tick), y1 + 4, stroke=fg)
                svg.text(sx(tick), y1 + 18, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg)
        svg.text((x0 + x1) / 2, svg.height * 100 - 10, "Time", size=max(11, st["font_size"]), fill=fg)
        svg.text(16, (y0 + y1) / 2, "Survival probability", size=max(11, st["font_size"]), fill=fg, rotate=-90)
        svg.text((x0 + x1) / 2, 22, st.get("title") or "Kaplan-Meier Survival", size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        metadata = {"renderer": "survival_plot", "groups": summary, "max_time": max_time, "style": st, **meta}
        return FigureArtifact(renderer="survival_plot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
