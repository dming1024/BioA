"""Horizontal logFC bar chart for ranked DE genes (presentation-only)."""

from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact,
    Renderer,
    load_display_table,
    resolve_style_for,
)
from bioa.presentation.renderers.common import col, to_float, truncate
from bioa.presentation.svg import SVG, nice_ticks


class DEGenesBarRenderer(Renderer):
    name = "deg_bar"

    def _load(self, result: Any):
        header, rows, meta = load_display_table(result, preferred=("de_result",))
        gi = col(header, ("gene", "gene_id", "symbol"))
        li = col(header, ("logfc", "log2foldchange", "log2fc", "lfc"))
        pi = col(header, ("padj", "fdr", "qvalue"))
        if gi is None or li is None:
            raise ValueError("deg_bar requires gene and logFC columns")
        records: list[tuple[str, float, float | None]] = []
        for r in rows:
            if gi >= len(r) or li >= len(r):
                continue
            lfc = to_float(r[li])
            if lfc is None or not math.isfinite(lfc):
                continue
            padj = to_float(r[pi]) if pi is not None and pi < len(r) else None
            records.append((r[gi], lfc, padj))
        if not records:
            raise ValueError("deg_bar: no numeric logFC rows")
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
        base_params = {}
        if isinstance(result, dict):
            base_params = result.get("parameters") or {}
        elif hasattr(result, "parameters"):
            base_params = result.parameters or {}
        records, meta = self._load(result)
        padj_cut = float(params.get("padj_cutoff", base_params.get("padj_cutoff", 0.05)))
        lfc_cut = float(params.get("lfc_cutoff", base_params.get("lfc_cutoff", 1.0)))
        top_n = int(params.get("top_n", 20) or 20)
        top_n = max(1, min(top_n, len(records)))
        raw_hl = params.get("highlight_genes") or st.get("highlight_genes") or []
        if isinstance(raw_hl, str):
            highlight = [g.strip() for g in raw_hl.replace(";", ",").split(",") if g.strip()]
        else:
            highlight = [str(g).strip() for g in raw_hl if str(g).strip()]

        def is_sig(rec):
            gene, lfc, padj = rec
            if padj is None:
                return abs(lfc) > lfc_cut
            return padj < padj_cut and abs(lfc) > lfc_cut

        sig = [r for r in records if is_sig(r)]
        ns = [r for r in records if not is_sig(r)]
        sig.sort(key=lambda r: (r[2] if r[2] is not None else 1.0, -abs(r[1]), r[0]))
        ns.sort(key=lambda r: (r[2] if r[2] is not None else 1.0, -abs(r[1]), r[0]))
        selected = (sig + ns)[:top_n]
        selected_genes = {r[0] for r in selected}
        extra = [r for r in records if r[0] in highlight and r[0] not in selected_genes]
        selected.extend(extra)
        selected.sort(key=lambda r: r[1])
        n_up = sum(1 for r in sig if r[1] > 0)
        n_down = sum(1 for r in sig if r[1] < 0)

        row_h = 22.0
        left, top, right, bottom = 150.0, 60.0, 70.0, 60.0
        width = max(st["figure_width"], (left + 420 + right) / 100.0)
        height = max(st["figure_height"], (top + row_h * len(selected) + bottom) / 100.0)
        svg = SVG(width, height, background=st.get("background", "#FFFFFF"))
        fg = st.get("foreground", "#222222")
        fs = max(8.0, st["font_size"] * 0.62)
        plot_w = width * 100 - left - right
        vals = [r[1] for r in selected]
        vmax = max(max((abs(v) for v in vals), default=1.0), lfc_cut) * 1.15
        mid = left + plot_w / 2

        def sx(v: float) -> float:
            return mid + (v / vmax) * (plot_w / 2)

        svg.text((left + plot_w / 2), 26, st.get("title") or "Top DE genes by significance",
                 size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        svg.line(mid, top - 6, mid, top + row_h * len(selected), stroke=fg, stroke_width=0.9)
        svg.line(sx(-lfc_cut), top - 6, sx(-lfc_cut), top + row_h * len(selected),
                 stroke=fg, stroke_width=0.7, dash="3,3", opacity=0.6)
        svg.line(sx(lfc_cut), top - 6, sx(lfc_cut), top + row_h * len(selected),
                 stroke=fg, stroke_width=0.7, dash="3,3", opacity=0.6)
        for i, (gene, lfc, padj) in enumerate(selected):
            y = top + i * row_h
            color = st.get("up", "#C0392B") if lfc > 0 else st.get("down", "#2471A3")
            x0, x1 = (mid, sx(lfc)) if lfc >= 0 else (sx(lfc), mid)
            svg.rect(x0, y + 2, max(x1 - x0, 1.0), row_h - 7, fill=color, opacity=0.82)
            svg.text(left - 8, y + row_h * 0.68, truncate(gene, 22), size=fs, fill=fg, anchor="end")
            if gene in highlight:
                svg.text(left - 8, y + row_h * 0.68, truncate(gene, 22), size=fs,
                         fill=fg, anchor="end", weight="bold")
                svg.circle(sx(lfc), y + row_h * 0.52, 3.2, fill=fg)
        y_axis = top + len(selected) * row_h
        svg.line(left, y_axis, left + plot_w, y_axis, stroke=fg)
        for tick in nice_ticks(-vmax, vmax, 5):
            if -vmax <= tick <= vmax:
                tx = sx(tick)
                svg.line(tx, y_axis, tx, y_axis + 4, stroke=fg)
                svg.text(tx, y_axis + 18, f"{tick:g}", size=fs, fill=fg)
        svg.text(mid, height * 100 - 10, "log2 fold change",
                 size=max(10, st["font_size"] * 0.9), fill=fg)
        metadata = {
            "renderer": "deg_bar",
            "n_plotted": len(selected),
            "n_up": n_up,
            "n_down": n_down,
            "top_genes": [r[0] for r in sorted(selected, key=lambda r: -abs(r[1]))[:10]],
            "highlight_genes": highlight,
            "style": st,
            **meta,
        }
        return FigureArtifact(renderer="deg_bar", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
