"""Figure composition & management (Roadmap Phase 5.5)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, RendererRegistry, default_registry,
)
from bioa.presentation.svg import SVG, esc
from bioa.presentation.style import resolve_style


@dataclass
class FigurePanel:
    label: str
    figure: FigureArtifact


class FigureManager:
    def __init__(self, registry: RendererRegistry | None = None):
        self.registry = registry or default_registry()

    def render(
        self,
        result: Any,
        renderer: str,
        *,
        style: Any = None,
        params: dict[str, Any] | None = None,
    ) -> FigureArtifact:
        """Render a figure from an existing AnalysisResult (no statistics are re-run)."""
        fig = self.registry.render(renderer, result, style=style, params=params)
        if hasattr(result, "result_id"):
            fig.metadata.setdefault("source_result_id", result.result_id)
        return fig

    def rerender_style(
        self,
        result: Any,
        renderer: str,
        style: Any,
        *,
        params: dict[str, Any] | None = None,
    ) -> FigureArtifact:
        """Change visual style only; analysis result is untouched."""
        return self.render(result, renderer, style=style, params=params)

    def compose(
        self,
        panels: list[FigurePanel],
        *,
        style: Any = None,
        cols: int = 2,
        title: str | None = None,
    ) -> FigureArtifact:
        if not panels:
            raise ValueError("compose requires at least one panel")
        st = resolve_style(style)
        cols = max(1, min(cols, len(panels)))
        rows = (len(panels) + cols - 1) // cols
        panel_w = st["figure_width"] * 100
        panel_h = st["figure_height"] * 100
        gap_x, gap_y, margin = 40.0, 30.0, 25.0
        W = margin * 2 + cols * panel_w + (cols - 1) * gap_x
        H = margin * 2 + (rows * panel_h) + (rows - 1) * gap_y + (30 if title else 0)
        svg = SVG(W / 100.0, H / 100.0, background=st.get("background", "#FFFFFF"))
        fg = st.get("foreground", "#222222")
        if title:
            svg.text(W / 2, 26, title, size=st["font_size"] * 1.2, fill=fg, weight="bold")
        top_offset = 40.0 if title else 0.0
        for idx, panel in enumerate(panels):
            r, c = divmod(idx, cols)
            x = margin + c * (panel_w + gap_x)
            y = margin + top_offset + r * (panel_h + gap_y)
            inner = _svg_inner(panel.figure.svg)
            if inner is None:
                continue
            svg.parts.append(
                f'<svg x="{x:.1f}" y="{y:.1f}" width="{panel_w:.1f}" height="{panel_h:.1f}" '
                f'viewBox="0 0 {panel_w:.1f} {panel_h:.1f}">{inner}</svg>'
            )
            svg.text(x - 8, y + 18, panel.label, size=st["font_size"] * 1.3, fill=fg, weight="bold", anchor="start")
        metadata = {
            "renderer": "figure_composition",
            "panels": [{"label": p.label, "renderer": p.figure.renderer,
                        "source_result_id": p.figure.metadata.get("source_result_id")} for p in panels],
            "cols": cols, "rows": rows, "style": st,
        }
        return FigureArtifact(renderer="composition", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)


def _svg_inner(svg_text: str) -> str | None:
    start = svg_text.find(">", svg_text.find("<svg"))
    end = svg_text.rfind("</svg>")
    if start == -1 or end == -1:
        return None
    return svg_text[start + 1:end]
