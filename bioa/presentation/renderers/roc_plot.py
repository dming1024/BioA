from __future__ import annotations

from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import nice_ticks, plot_area
from bioa.presentation.renderers.common import col, to_float

_POS = {"1", "true", "yes", "case", "positive", "pos", "responder", "dead", "event"}
_NEG = {"0", "false", "no", "control", "negative", "neg", "nonresponder", "alive", "censor"}


class ROCPlotRenderer(Renderer):
    name = "roc_plot"

    def _load(self, result: Any):
        header, rows, meta = load_display_table(result)
        li = col(header, ("label", "status", "event", "group", "y", "truth", "outcome"))
        si = col(header, ("score", "probability", "prob", "risk", "value", "expression", "prediction"))
        if li is None or si is None:
            raise ValueError("roc_plot requires label and score columns")
        pairs: list[tuple[str, float]] = []
        for r in rows:
            label = r[li].strip().lower() if li < len(r) else ""
            score = to_float(r[si]) if si < len(r) else None
            if score is None:
                continue
            if label in _POS:
                pairs.append(("pos", score))
            elif label in _NEG:
                pairs.append(("neg", score))
        if not pairs or all(p[0] == "pos" for p in pairs) or all(p[0] == "neg" for p in pairs):
            raise ValueError("roc_plot requires both positive and negative labels")
        return pairs, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._load(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        pairs, meta = self._load(result)
        n_pos = sum(1 for l, _ in pairs if l == "pos")
        n_neg = len(pairs) - n_pos
        ordered = sorted(pairs, key=lambda p: p[1], reverse=True)
        thresholds = [ordered[0][1]] + [ordered[i][1] for i in range(1, len(ordered)) if ordered[i][1] != ordered[i - 1][1]]
        points = [(0.0, 0.0)]
        for thr in thresholds:
            tp = sum(1 for l, s in pairs if l == "pos" and s >= thr)
            fp = sum(1 for l, s in pairs if l == "neg" and s >= thr)
            points.append((fp / n_neg, tp / n_pos))
        points.append((1.0, 1.0))
        auc = 0.0
        for i in range(1, len(points)):
            x0p, y0p = points[i - 1]
            x1p, y1p = points[i]
            auc += (x1p - x0p) * (y0p + y1p) / 2
        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st)

        def sx(v: float) -> float:
            return x0 + v * (x1 - x0)

        def sy(v: float) -> float:
            return y1 - v * (y1 - y0)

        fg = st.get("foreground", "#222222")
        svg.line(sx(0), sy(0), sx(1), sy(1), stroke=st.get("neutral", "#999999"), stroke_width=1, dash="4,3")
        d = " ".join(f"{'M' if i == 0 else 'L'} {sx(x):.2f} {sy(y):.2f}" for i, (x, y) in enumerate(points))
        svg.path(d, stroke=st.get("up", "#C0392B"), stroke_width=2.2)
        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            svg.text(sx(frac), y1 + 18, f"{frac:.2f}", size=max(9, st["font_size"] * 0.7), fill=fg)
            svg.text(x0 - 8, sy(frac) + 4, f"{frac:.2f}", size=max(9, st["font_size"] * 0.7), fill=fg, anchor="end")
        svg.text((x0 + x1) / 2, svg.height * 100 - 10, "False positive rate", size=max(11, st["font_size"]), fill=fg)
        svg.text(16, (y0 + y1) / 2, "True positive rate", size=max(11, st["font_size"]), fill=fg, rotate=-90)
        svg.text((x0 + x1) / 2, 22, f"ROC (AUC = {auc:.3f})", size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        metadata = {"renderer": "roc_plot", "auc": round(auc, 6), "n_positive": n_pos,
                    "n_negative": n_neg, "style": st, **meta}
        return FigureArtifact(renderer="roc_plot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
