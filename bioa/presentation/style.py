"""Visualization StyleSpec & theme presets (Roadmap Phase 5.3).

Themes are visual presets and do NOT claim to satisfy all submission rules of
the named journals.  Presets align with the existing R style system
(``agent/style.py`` / ``plot_style.R``) so natural-language style requests and
Python renderers share one vocabulary.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

STYLE_THEMES = (
    "classic", "minimal", "nature", "lancet", "cell", "dark", "nejm", "jama",
    "aaas", "jco",
)
STYLE_PALETTES = (
    "npg", "lancet", "nejm", "jama", "aaas", "jco", "okabe_ito", "viridis",
    "heat", "set1", "pastel", "custom_blue_red",
)


class StyleSpec(BaseModel):
    theme: str = "classic"
    palette: str | None = None
    font_family: str = "sans"
    font_size: int = 15
    figure_width: float = 6.0
    figure_height: float = 6.0
    dpi: int = 300
    background: str = "white"
    show_grid: bool = False
    label_size: float = 3.0
    highlight_genes: list[str] = Field(default_factory=list)
    # Extra fields accepted from the legacy style object
    label_rotation: bool = False
    label_size_pt: float | None = None
    up_color: str | None = None
    down_color: str | None = None
    neutral_color: str | None = None
    title: str | None = None

    @field_validator("theme")
    @classmethod
    def _theme(cls, value: str) -> str:
        if value not in STYLE_THEMES:
            raise ValueError(f"theme must be one of {STYLE_THEMES}")
        return value

    @field_validator("palette")
    @classmethod
    def _palette(cls, value: str | None) -> str | None:
        if value is not None and value not in STYLE_PALETTES:
            raise ValueError(f"palette must be one of {STYLE_PALETTES}")
        return value

    @field_validator("background")
    @classmethod
    def _background(cls, value: str) -> str:
        if value not in {"white", "transparent", "dark"}:
            raise ValueError("background must be white, transparent or dark")
        return value

    @field_validator("font_family")
    @classmethod
    def _font(cls, value: str) -> str:
        if value not in {"sans", "serif"}:
            raise ValueError("font_family must be sans or serif")
        return value

    def resolved(self) -> dict[str, Any]:
        preset = theme_preset(self.theme)
        data = self.model_dump()
        bg = self.background
        if bg == "transparent":
            preset = dict(preset)
            preset["background"] = "none"
        elif bg == "dark":
            preset = dict(preset)
            preset["background"] = "#1E1E1E"
            preset["foreground"] = "#f0f0f0"
            preset["grid"] = "#555555"
        if self.palette:
            preset["palette"] = list(_PALETTES[self.palette])
        out = {**data, **preset}
        out["theme"] = self.theme
        out["background"] = preset["background"]
        out["figure_width"] = self.figure_width
        out["figure_height"] = self.figure_height
        out["font_size"] = self.font_size
        out["dpi"] = self.dpi
        out["show_grid"] = self.show_grid
        out["label_size"] = self.label_size
        out["font_family"] = self.font_family
        out["highlight_genes"] = list(self.highlight_genes)
        return out


_PALETTES: dict[str, list[str]] = {
    "npg": ["#E64B35", "#4DBBD5", "#00A087", "#3C5488", "#F39B7F", "#8491B4",
            "#91D1C2", "#DC0000", "#7E6148", "#B09C85"],
    "lancet": ["#00468B", "#ED0000", "#42B9EB", "#0099B4", "#925E9F", "#759AAF",
               "#FDAF91", "#AD002A", "#ADB6B6", "#1B1919"],
    "nejm": ["#BC3C29", "#0072B5", "#E18727", "#20854E", "#7876B1", "#6F99AD",
             "#FFDC91", "#EE4C97"],
    "jama": ["#374E55", "#DF8F44", "#00A1D5", "#B24745", "#79AF97", "#6A6599",
             "#80796B"],
    "aaas": ["#3B4992", "#EE0000", "#008B45", "#631879", "#008280", "#BB0021",
             "#5F559B", "#A20056", "#808180"],
    "jco": ["#0073C2", "#EFC000", "#868686", "#CD534C", "#7AA6DC", "#003C67",
            "#8F7700", "#3B3B3B"],
    "okabe_ito": ["#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9", "#D55E00",
                  "#F0E442", "#000000"],
    "viridis": ["#440154", "#414487", "#2A788E", "#22A884", "#7AD151", "#FDE725"],
    "heat": ["#2166AC", "#67A9CF", "#D1E5F0", "#FDDBC7", "#EF8A62", "#B2182B"],
    "set1": ["#E41A1C", "#377EB8", "#4DAF4A", "#984EA3", "#FF7F00", "#FFFF33",
             "#A65628", "#F781BF"],
    "pastel": ["#AEC6CF", "#FFB347", "#B39EB5", "#77DD77", "#FF6961", "#FDFD96",
               "#CFCFC4", "#F49AC1"],
    "custom_blue_red": ["#2166AC", "#4393C3", "#92C5DE", "#F7F7F7", "#F4A582",
                        "#D6604D", "#B2182B"],
}

_THEME_PRESETS: dict[str, dict[str, Any]] = {
    "classic": {
        "background": "#FFFFFF", "foreground": "#222222", "grid": "#DDDDDD",
        "up": "#C0392B", "down": "#2471A3", "neutral": "#999999",
        "palette": _PALETTES["npg"], "font_scale": 1.0,
    },
    "minimal": {
        "background": "#FFFFFF", "foreground": "#222222", "grid": "#EEEEEE",
        "up": "#D95F02", "down": "#1B9E77", "neutral": "#BDBDBD",
        "palette": _PALETTES["npg"], "font_scale": 0.95,
    },
    "nature": {
        "background": "#FFFFFF", "foreground": "#111111", "grid": "#E5E5E5",
        "up": "#E64B35", "down": "#3C5488", "neutral": "#B0B0B0",
        "palette": _PALETTES["npg"], "font_scale": 0.95,
    },
    "cell": {
        "background": "#FFFFFF", "foreground": "#111111", "grid": "#EAEAEA",
        "up": "#D62728", "down": "#1F77B4", "neutral": "#AAAAAA",
        "palette": _PALETTES["set1"], "font_scale": 0.95,
    },
    "lancet": {
        "background": "#FFFFFF", "foreground": "#1B1919", "grid": "#E6E6E6",
        "up": "#ED0000", "down": "#00468B", "neutral": "#ADB6B6",
        "palette": _PALETTES["lancet"], "font_scale": 1.0,
    },
    "nejm": {
        "background": "#FFFFFF", "foreground": "#111111", "grid": "#E8E8E8",
        "up": "#BC3C29", "down": "#0072B5", "neutral": "#999999",
        "palette": _PALETTES["nejm"], "font_scale": 0.95,
    },
    "jama": {
        "background": "#FFFFFF", "foreground": "#222222", "grid": "#E8E8E8",
        "up": "#B24745", "down": "#374E55", "neutral": "#9A9A9A",
        "palette": _PALETTES["jama"], "font_scale": 1.0,
    },
    "aaas": {
        "background": "#FFFFFF", "foreground": "#111111", "grid": "#EAEAEA",
        "up": "#EE0000", "down": "#3B4992", "neutral": "#808180",
        "palette": _PALETTES["aaas"], "font_scale": 0.95,
    },
    "jco": {
        "background": "#FFFFFF", "foreground": "#222222", "grid": "#ECECEC",
        "up": "#CD534C", "down": "#0073C2", "neutral": "#868686",
        "palette": _PALETTES["jco"], "font_scale": 1.0,
    },
    "dark": {
        "background": "#1E1E1E", "foreground": "#F0F0F0", "grid": "#555555",
        "up": "#FF6B6B", "down": "#4DABF7", "neutral": "#888888",
        "palette": _PALETTES["okabe_ito"], "font_scale": 1.0,
    },
}

STYLE_PRESETS = list(_THEME_PRESETS)


def theme_preset(theme: str) -> dict[str, Any]:
    preset = dict(_THEME_PRESETS.get(theme, _THEME_PRESETS["classic"]))
    preset["palette"] = list(preset["palette"])
    return preset


def resolve_style(style: StyleSpec | dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(style, StyleSpec):
        spec = style
    elif isinstance(style, dict):
        spec = StyleSpec(**{k: v for k, v in style.items() if k in StyleSpec.model_fields})
    else:
        spec = StyleSpec()
    return spec.resolved()
