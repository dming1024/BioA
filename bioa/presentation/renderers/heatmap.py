from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, resolve_style_for,
)
from bioa.presentation.svg import SVG, color_scale
from bioa.presentation.renderers.common import to_float


class HeatmapRenderer(Renderer):
    name = "heatmap"

    def _parse(self, result: Any):
        header, rows, meta = load_display_table(result)
        if len(header) < 2:
            raise ValueError("heatmap requires a matrix with at least one sample column")
        parsed: list[tuple[str, list[float]]] = []
        for r in rows:
            vals = [to_float(r[j]) if j < len(r) else None for j in range(1, len(header))]
            if any(v is None for v in vals):
                continue
            parsed.append((r[0], [float(v) for v in vals]))
        if not parsed:
            raise ValueError("heatmap: no numeric matrix rows")
        return header, parsed, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._parse(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        header, parsed, meta = self._parse(result)
        top_n = int(params.get("top_n", 50))
        if top_n > 0 and len(parsed) > top_n:
            def variance(vals: list[float]) -> float:
                mean = sum(vals) / len(vals)
                return sum((v - mean) ** 2 for v in vals)
            parsed = sorted(parsed, key=lambda item: variance(item[1]), reverse=True)[:top_n]
        zscore = params.get("zscore", True)
        matrix: list[list[float]] = []
        for _, vals in parsed:
            if zscore:
                mean = sum(vals) / len(vals)
                sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / max(len(vals) - 1, 1)) or 1.0
                matrix.append([(v - mean) / sd for v in vals])
            else:
                matrix.append(list(vals))
        n_rows, n_cols = len(matrix), len(header) - 1
        flat = [v for row in matrix for v in row]
        lo, hi = (min(flat), max(flat)) if zscore else (min(flat), max(flat))
        colors = params.get("colors") or ["#2166AC", "#F7F7F7", "#B2182B"]
        cell = float(params.get("cell_size", min(34.0, max(14.0, 520.0 / max(n_rows, n_cols)))))
        left, top = 140.0, 80.0
        width = max(st["figure_width"], (left + cell * n_cols + 90) / 100.0)
        height = max(st["figure_height"], (top + cell * n_rows + 90) / 100.0)
        svg = SVG(width, height, background=st.get("background", "#FFFFFF"))
        fg = st.get("foreground", "#222222")
        fs = max(8.0, min(11.0, st.get("font_size", 15) * 0.7))
        svg.text((left + cell * n_cols / 2) / 100.0 * 100, 30, st.get("title") or params.get("title") or "Heatmap",
                 size=st.get("font_size", 15), fill=fg, weight="bold")
        for j, sample in enumerate(header[1:]):
            svg.text(left + j * cell + cell / 2, top - 8, sample, size=fs, fill=fg, rotate=-45)
        for i, (gene, _) in enumerate(parsed):
            svg.text(left - 8, top + i * cell + cell * 0.7, gene, size=fs, fill=fg, anchor="end")
            for j in range(n_cols):
                color = color_scale(matrix[i][j], lo, hi, colors)
                svg.rect(left + j * cell, top + i * cell, cell - 1, cell - 1, fill=color)
        # colorbar
        bx = left + n_cols * cell + 20
        bh = min(180.0, n_rows * cell)
        steps = 40
        for s in range(steps):
            v = lo + (hi - lo) * (1 - s / (steps - 1))
            svg.rect(bx, top + s * bh / steps, 14, bh / steps + 0.5, fill=color_scale(v, lo, hi, colors))
        svg.text(bx + 20, top + 8, f"{hi:.1f}", size=fs, fill=fg, anchor="start")
        svg.text(bx + 20, top + bh, f"{lo:.1f}", size=fs, fill=fg, anchor="start")
        svg.text(bx + 7, top + bh + 22, "z" if zscore else "value", size=fs, fill=fg)
        metadata = {
            "renderer": "heatmap", "n_rows": n_rows, "n_cols": n_cols, "zscore": zscore,
            "genes": [g for g, _ in parsed], "samples": list(header[1:]), "style": st, **meta,
        }
        return FigureArtifact(renderer="heatmap", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
