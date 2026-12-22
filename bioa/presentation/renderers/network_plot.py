from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.renderers.common import col, to_float
from bioa.presentation.svg import plot_area


class NetworkPlotRenderer(Renderer):
    name = "network_plot"

    def _load(self, result: Any):
        header, rows, meta = load_display_table(result)
        si = col(header, ("source", "from", "node1", "gene1", "a"))
        ti = col(header, ("target", "to", "node2", "gene2", "b"))
        wi = col(header, ("weight", "score", "combined_score", "w"))
        if si is None or ti is None:
            raise ValueError("network_plot requires source and target columns")
        edges = []
        for r in rows:
            if si >= len(r) or ti >= len(r):
                continue
            src, dst = r[si].strip(), r[ti].strip()
            if not src or not dst or src == dst:
                continue
            w = to_float(r[wi]) if wi is not None and wi < len(r) else 1.0
            edges.append((src, dst, w if w is not None else 1.0))
        if not edges:
            raise ValueError("network_plot: no valid edges")
        return edges, meta

    def validate(self, result: Any) -> list[str]:
        try:
            self._load(result)
        except ValueError as exc:
            return [str(exc)]
        return []

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        edges, meta = self._load(result)
        max_nodes = int(params.get("max_nodes", 60))
        nodes: list[str] = []
        for s, t, _ in edges:
            for n in (s, t):
                if n not in nodes and len(nodes) < max_nodes:
                    nodes.append(n)
        node_set = {n: i for i, n in enumerate(nodes)}
        edges = [e for e in edges if e[0] in node_set and e[1] in node_set]
        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st, right=40, bottom=40)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        radius = min(x1 - x0, y1 - y0) * 0.42
        n = max(len(nodes), 1)
        pos = {
            node: (cx + radius * math.cos(2 * math.pi * i / n), cy + radius * math.sin(2 * math.pi * i / n))
            for i, node in enumerate(nodes)
        }
        fg = st.get("foreground", "#222222")
        weights = [abs(w) for _, _, w in edges] or [1.0]
        wmin, wmax = min(weights), max(weights)
        for src, dst, w in edges:
            thickness = 0.8 + 3.0 * ((abs(w) - wmin) / (wmax - wmin) if wmax > wmin else 0.5)
            svg.line(*pos[src], *pos[dst], stroke=st.get("neutral", "#999999"), stroke_width=thickness, opacity=0.5)
        palette = st.get("palette") or ["#0072B2"]
        fs = max(8.0, st["font_size"] * 0.62)
        for i, node in enumerate(nodes):
            px, py = pos[node]
            svg.circle(px, py, 5, fill=palette[i % len(palette)], stroke=fg, stroke_width=0.8)
            svg.text(px + 7, py - 6, node, size=fs, fill=fg, anchor="start")
        svg.text((x0 + x1) / 2, 22, st.get("title") or f"Network ({len(nodes)} nodes, {len(edges)} edges)",
                 size=max(12, st["font_size"] * 1.05), fill=fg, weight="bold")
        metadata = {"renderer": "network_plot", "n_nodes": len(nodes), "n_edges": len(edges),
                    "nodes": nodes, "style": st, **meta}
        return FigureArtifact(renderer="network_plot", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
