"""Minimal stdlib SVG drawing helpers for deterministic renderers."""

from __future__ import annotations

import html
import math
from typing import Any


def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def fmt(value: float, digits: int = 2) -> str:
    if value is None:
        return ""
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.{digits}f}"


class SVG:
    def __init__(self, width: float, height: float, *, background: str = "#FFFFFF"):
        self.width = width
        self.height = height
        self.background = background
        self.parts: list[str] = []

    def rect(self, x: float, y: float, w: float, h: float, *, fill: str = "none",
             stroke: str = "none", stroke_width: float = 1.0, opacity: float = 1.0,
             rx: float = 0.0) -> None:
        self.parts.append(
            f'<rect x="{fmt(x)}" y="{fmt(y)}" width="{fmt(max(w, 0))}" height="{fmt(max(h, 0))}" '
            f'fill="{esc(fill)}" stroke="{esc(stroke)}" stroke-width="{fmt(stroke_width)}" '
            f'opacity="{fmt(opacity)}" rx="{fmt(rx)}"/>'
        )

    def line(self, x1: float, y1: float, x2: float, y2: float, *, stroke: str = "#333333",
             stroke_width: float = 1.0, dash: str | None = None, opacity: float = 1.0) -> None:
        dash_attr = f' stroke-dasharray="{esc(dash)}"' if dash else ""
        self.parts.append(
            f'<line x1="{fmt(x1)}" y1="{fmt(y1)}" x2="{fmt(x2)}" y2="{fmt(y2)}" '
            f'stroke="{esc(stroke)}" stroke-width="{fmt(stroke_width)}" '
            f'opacity="{fmt(opacity)}"{dash_attr}/>'
        )

    def circle(self, cx: float, cy: float, r: float, *, fill: str = "#333333",
               stroke: str = "none", stroke_width: float = 1.0, opacity: float = 1.0) -> None:
        self.parts.append(
            f'<circle cx="{fmt(cx)}" cy="{fmt(cy)}" r="{fmt(r)}" fill="{esc(fill)}" '
            f'stroke="{esc(stroke)}" stroke-width="{fmt(stroke_width)}" opacity="{fmt(opacity)}"/>'
        )

    def text(self, x: float, y: float, text: Any, *, size: float = 12.0, fill: str = "#222222",
             anchor: str = "middle", weight: str = "normal", rotate: float | None = None,
             family: str = "sans-serif") -> None:
        transform = f' transform="rotate({fmt(rotate)} {fmt(x)} {fmt(y)})"' if rotate else ""
        self.parts.append(
            f'<text x="{fmt(x)}" y="{fmt(y)}" font-size="{fmt(size)}" fill="{esc(fill)}" '
            f'text-anchor="{esc(anchor)}" font-weight="{esc(weight)}" '
            f'font-family="{esc(family)}"{transform}>{esc(text)}</text>'
        )

    def path(self, d: str, *, fill: str = "none", stroke: str = "#333333",
             stroke_width: float = 1.0, opacity: float = 1.0) -> None:
        self.parts.append(
            f'<path d="{d}" fill="{esc(fill)}" stroke="{esc(stroke)}" '
            f'stroke-width="{fmt(stroke_width)}" opacity="{fmt(opacity)}"/>'
        )

    def to_svg(self, *, metadata: dict[str, Any] | None = None) -> str:
        meta_comment = ""
        if metadata:
            import json

            meta_comment = f"<!-- bioa-metadata: {json.dumps(metadata, ensure_ascii=False)} -->\n"
        bg = ""
        if self.background and self.background != "none":
            bg = f'<rect x="0" y="0" width="{fmt(self.width)}" height="{fmt(self.height)}" fill="{esc(self.background)}"/>\n'
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f"{meta_comment}"
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{fmt(self.width * 100)}" '
            f'height="{fmt(self.height * 100)}" viewBox="0 0 {fmt(self.width * 100)} {fmt(self.height * 100)}">\n'
            f"{bg}{''.join(self.parts)}\n</svg>\n"
        )


def nice_ticks(vmin: float, vmax: float, count: int = 5) -> list[float]:
    if not math.isfinite(vmin) or not math.isfinite(vmax):
        return [0.0, 1.0]
    if vmin == vmax:
        vmin, vmax = vmin - 1, vmax + 1
    span = vmax - vmin
    raw = span / max(count - 1, 1)
    mag = 10 ** math.floor(math.log10(abs(raw))) if raw else 1.0
    norm = raw / mag
    step = (1 if norm <= 1 else 2 if norm <= 2 else 5 if norm <= 5 else 10) * mag
    start = math.floor(vmin / step) * step
    ticks: list[float] = []
    value = start
    while value <= vmax + step * 0.5:
        if value >= vmin - step * 0.5:
            ticks.append(round(value, 10))
        value += step
    return ticks


def color_scale(value: float, lo: float, hi: float, colors: list[str]) -> str:
    """Interpolate hex color along a palette."""
    if hi <= lo:
        return colors[len(colors) // 2]
    t = max(0.0, min(1.0, (value - lo) / (hi - lo)))
    pos = t * (len(colors) - 1)
    i = min(int(pos), len(colors) - 2)
    frac = pos - i
    c1 = _hex_rgb(colors[i])
    c2 = _hex_rgb(colors[i + 1])
    rgb = [round(c1[k] + (c2[k] - c1[k]) * frac) for k in range(3)]
    return "#" + "".join(f"{v:02x}" for v in rgb)


def _hex_rgb(color: str) -> tuple[int, int, int]:
    c = color.lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def plot_area(svg: SVG, style: dict[str, Any], *, left: float = 75, top: float = 45,
              right: float = 110, bottom: float = 65) -> tuple[float, float, float, float]:
    """Draw plot frame/grid and return the inner plotting rectangle."""
    W, H = svg.width * 100, svg.height * 100
    x0, y0 = left, top
    x1, y1 = W - right, H - bottom
    fg = style.get("foreground", "#222222")
    grid = style.get("grid", "#DDDDDD")
    if style.get("show_grid", False):
        for i in range(1, 5):
            yy = y0 + (y1 - y0) * i / 5
            svg.line(x0, yy, x1, yy, stroke=grid, stroke_width=0.8)
            xx = x0 + (x1 - x0) * i / 5
            svg.line(xx, y0, xx, y1, stroke=grid, stroke_width=0.8)
    svg.line(x0, y1, x1, y1, stroke=fg, stroke_width=1.2)
    svg.line(x0, y0, x0, y1, stroke=fg, stroke_width=1.2)
    return x0, y0, x1, y1
