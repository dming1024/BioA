from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import nice_ticks, plot_area
from bioa.presentation.renderers.common import to_float


def _power_iteration(matrix: list[list[float]], iterations: int = 200) -> tuple[list[float], float]:
    n = len(matrix)
    v = [1.0 / math.sqrt(n)] * n if n else []
    for _ in range(iterations):
        w = [sum(matrix[i][j] * v[j] for j in range(n)) for i in range(n)]
        norm = math.sqrt(sum(x * x for x in w))
        if norm < 1e-12:
            return v, 0.0
        v = [x / norm for x in w]
    lam = sum(v[i] * sum(matrix[i][j] * v[j] for j in range(n)) for i in range(n))
    return v, max(lam, 0.0)


class PCARenderer(Renderer):
    name = "pca"

    def _matrix(self, result: Any):
        header, rows, meta = load_display_table(result)
        if len(header) < 3:
            raise ValueError("pca requires at least 2 sample columns")
        samples = header[1:]
        features: list[list[float]] = []
        for r in rows:
            vals = [to_float(r[j]) if j < len(r) else None for j in range(1, len(header))]
            if any(v is None for v in vals):
                continue
            features.append([math.log2(max(float(v), 0.0) + 1.0) for v in vals])
        if len(features) < 2:
            raise ValueError("pca requires at least 2 numeric feature rows")
        return samples, features, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._matrix(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        samples, features, meta = self._matrix(result)
        n = len(samples)
        # center each feature across samples
        centered = []
        for row in features:
            mean = sum(row) / n
            centered.append([v - mean for v in row])
        cov = [[0.0] * n for _ in range(n)]
        denom = max(len(centered) - 1, 1)
        for i in range(n):
            for j in range(n):
                cov[i][j] = sum(row[i] * row[j] for row in centered) / denom
        total_var = sum(cov[i][i] for i in range(n))
        v1, lam1 = _power_iteration(cov)
        if total_var <= 1e-12:
            lam1 = lam2 = 0.0
            v1 = [1.0 if i == 0 else 0.0 for i in range(n)]
            v2 = [1.0 if i == 1 else 0.0 for i in range(n)]
        else:
            # deflate
            cov2 = [
                [cov[i][j] - lam1 * v1[i] * v1[j] for j in range(n)] for i in range(n)
            ]
            v2, lam2 = _power_iteration(cov2)
        xs = [v1[i] * math.sqrt(lam1) for i in range(n)]
        ys = [v2[i] * math.sqrt(lam2) for i in range(n)]
        pct1 = 100 * lam1 / total_var if total_var > 0 else 0.0
        pct2 = 100 * lam2 / total_var if total_var > 0 else 0.0
        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st)
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
        if xmin == xmax:
            xmin, xmax = xmin - 1, xmax + 1
        if ymin == ymax:
            ymin, ymax = ymin - 1, ymax + 1
        pad_x, pad_y = (xmax - xmin) * 0.12, (ymax - ymin) * 0.12
        xmin, xmax, ymin, ymax = xmin - pad_x, xmax + pad_x, ymin - pad_y, ymax + pad_y

        def sx(v: float) -> float:
            return x0 + (v - xmin) / (xmax - xmin) * (x1 - x0)

        def sy(v: float) -> float:
            return y1 - (v - ymin) / (ymax - ymin) * (y1 - y0)

        fg = st.get("foreground", "#222222")
        palette = st.get("palette") or ["#0072B2"]
        raw_groups = params.get("group_assignments")
        group_assignments: dict[str, str] = {}
        if isinstance(raw_groups, dict) and raw_groups:
            if all(
                isinstance(raw_groups.get(sample), str) and raw_groups.get(sample) != ""
                for sample in samples
            ):
                group_assignments = {sample: raw_groups[sample] for sample in samples}
        group_names = sorted(set(group_assignments.values()))
        group_colors = (
            {name: palette[i % len(palette)] for i, name in enumerate(group_names)}
            if group_assignments
            else {}
        )
        raw_highlight = params.get("highlight_samples")
        highlight_samples = (
            sorted({value for value in raw_highlight if isinstance(value, str)})
            if isinstance(raw_highlight, (list, tuple, set))
            else []
        )
        highlight_set = set(highlight_samples)
        raw_show_labels = params.get("show_labels", True)
        show_labels = raw_show_labels if isinstance(raw_show_labels, bool) else True
        if -ymin / (ymax - ymin) <= 1:
            svg.line(x0, sy(0), x1, sy(0), stroke=fg, stroke_width=0.6, opacity=0.4, dash="3,3")
        if -xmin / (xmax - xmin) <= 1:
            svg.line(sx(0), y0, sx(0), y1, stroke=fg, stroke_width=0.6, opacity=0.4, dash="3,3")
        for i, sample in enumerate(samples):
            cx, cy = sx(xs[i]), sy(ys[i])
            color = (
                group_colors[group_assignments[sample]]
                if group_assignments
                else palette[i % len(palette)]
            )
            svg.circle(cx, cy, 5, fill=color, stroke=fg, stroke_width=0.8, opacity=0.85)
            if sample in highlight_set:
                svg.circle(cx, cy, 8, fill="none", stroke=fg, stroke_width=1.5)
            if show_labels or sample in highlight_set:
                svg.text(cx + 7, cy - 6, sample, size=max(9, st["font_size"] * 0.65), fill=fg, anchor="start")
        if group_colors:
            legend_size = max(9, st["font_size"] * 0.72)
            lx = x1 + 12
            for i, name in enumerate(group_names):
                ly = y0 + 15 + i * 20
                svg.circle(lx, ly, 4, fill=group_colors[name])
                svg.text(lx + 10, ly + 4, name, size=legend_size, fill=fg, anchor="start")
        for tick in nice_ticks(xmin, xmax, 5):
            if xmin <= tick <= xmax:
                svg.line(sx(tick), y1, sx(tick), y1 + 4, stroke=fg)
                svg.text(sx(tick), y1 + 18, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg)
        for tick in nice_ticks(ymin, ymax, 5):
            if ymin <= tick <= ymax:
                svg.line(x0 - 4, sy(tick), x0, sy(tick), stroke=fg)
                svg.text(x0 - 8, sy(tick) + 4, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg, anchor="end")
        svg.text((x0 + x1) / 2, svg.height * 100 - 10, f"PC1 ({pct1:.1f}%)", size=max(11, st["font_size"]), fill=fg)
        svg.text(16, (y0 + y1) / 2, f"PC2 ({pct2:.1f}%)", size=max(11, st["font_size"]), fill=fg, rotate=-90)
        svg.text((x0 + x1) / 2, 22, st.get("title") or "PCA", size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        metadata = {
            "renderer": "pca", "samples": samples, "pc1_variance_explained": round(pct1, 4),
            "pc2_variance_explained": round(pct2, 4), "n_features": len(centered),
            "coordinates": [{"sample": s, "x": round(xs[i], 6), "y": round(ys[i], 6)} for i, s in enumerate(samples)],
            "group_assignments": group_assignments,
            "group_colors": group_colors,
            "highlight_samples": highlight_samples,
            "show_labels": show_labels,
            "style": st, **meta,
        }
        extra = params.get("extra_metadata")
        if isinstance(extra, dict):
            for key, value in extra.items():
                metadata.setdefault(key, value)
        return FigureArtifact(renderer="pca", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
