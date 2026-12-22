"""Visualization style understanding and multi-turn refinement helpers.

The plotting skills expose a nested ``style`` object (theme, palette, font
size, label rotation, grid, figure size, DPI).  This module:

* detects natural-language style requests (Chinese and English);
* maps them deterministically to validated style patches so rule mode works
  without an LLM;
* merges partial style updates with the previous run's style so follow-up
  turns ("换个 Nature 风格", "字体大一点") only change the requested fields.

Analysis parameters and statistics are never touched here.
"""

from __future__ import annotations

import re
from typing import Any

STYLE_THEMES = (
    "classic", "minimal", "nature", "lancet", "cell", "dark", "nejm", "jama",
    "aaas", "jco",
)
STYLE_PALETTES = (
    "npg", "lancet", "nejm", "jama", "aaas", "jco", "okabe_ito", "viridis",
    "heat", "set1", "pastel", "custom_blue_red",
)
STYLE_DEFAULTS: dict[str, Any] = {
    "theme": "classic",
    "palette": "npg",
    "background": "white",
    "font_family": "sans",
    "font_size": 15,
    "label_size": 3,
    "label_rotation": False,
    "show_grid": False,
    "width": 6,
    "height": 6,
    "dpi": 300,
}

_THEME_PATTERNS: tuple[tuple[str, str], ...] = (
    ("nature", r"(?<![a-z])nature(?![a-z])|自然(?:风格|主题)?|nature\s*style"),
    ("lancet", r"(?<![a-z])lancet(?![a-z])|柳叶刀"),
    ("cell", r"cell\s*(?:press\s*)?(?:风格|主题|样式)|cell\s*(?:style|theme)|cellpress"),
    ("dark", r"(?<![a-z])dark(?![a-z])|深色(?:主题|风格|模式)|暗色(?:主题|风格)|暗黑|深色背景|暗色背景|黑色背景"),
    ("nejm", r"(?<![a-z])nejm(?![a-z])|新英格兰"),
    ("jama", r"(?<![a-z])jama(?![a-z])|美国医学会"),
    ("aaas", r"(?<![a-z])aaas(?![a-z])|(?<![a-z])science\s*(?:风格|主题|style)"),
    ("jco", r"(?<![a-z])jco(?![a-z])|临床肿瘤"),
    ("minimal", r"(?<![a-z])minimal(?:ist)?(?![a-z])|简约|简洁|极简"),
    ("classic", r"(?<![a-z])classic(?![a-z])|经典"),
)

_PALETTE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("okabe_ito", r"okabe[\s_-]*ito|okabe|色盲友好|colorblind"),
    ("npg", r"(?<![a-z])npg(?![a-z])"),
    ("viridis", r"viridis|翠绿紫|蓝绿紫"),
    ("custom_blue_red", r"custom[_\s-]*blue[_\s-]*red|blue[_\s-]*red|蓝红|红蓝"),
    ("set1", r"(?<![a-z])set\s*1(?![a-z])|set1|分类鲜明|标准分类色"),
    ("pastel", r"pastel|马卡龙|粉彩|柔和配色|糖果色"),
    ("heat", r"(?<![a-z])heat(?![a-z])|暖色|热力配色|红黄渐变"),
    ("lancet", r"(?<![a-z])lancet(?![a-z])|柳叶刀"),
    ("nejm", r"(?<![a-z])nejm(?![a-z])|新英格兰"),
    ("jama", r"(?<![a-z])jama(?![a-z])|美国医学会"),
    ("aaas", r"(?<![a-z])aaas(?![a-z])"),
    ("jco", r"(?<![a-z])jco(?![a-z])"),
)

_THEME_TO_PALETTE = {
    "nature": "npg",
    "lancet": "lancet",
    "nejm": "nejm",
    "jama": "jama",
    "aaas": "aaas",
    "jco": "jco",
}

_STYLE_CUE_RE = re.compile(
    r"风格|样式|主题|配色|色板|颜色|字体|字号|网格|旋转|标签|标注|标出|高亮|背景|透明|"
    r"衬线|highlight|style|theme|palette|font|grid|rotate|rotation|label|width|height|"
    r"background|transparent|serif|sans|"
    r"dpi|分辨率|nature|lancet|nejm|jama|aaas|jco|minimal|classic|okabe|npg|"
    r"viridis|pastel|set1|custom_blue_red|blue[_\s-]*red|"
    r"dark|深色|暗色|cell\s*(?:风格|主题|样式|style|theme)|"
    r"宽一点|高一点|调宽|调高|放大|缩小|大一点|小一点|大一些|小一些|"
    r"太乱|很乱|混乱|太挤|拥挤|重叠|看不清|太复杂|花哨|cluttered|messy|busy|overlap",
    re.IGNORECASE,
)

_CLUTTER_RE = re.compile(
    r"太乱|很乱|混乱|太挤|拥挤|重叠|看不清|太复杂|花哨|"
    r"cluttered|messy|too\s+busy|overlap",
    re.IGNORECASE,
)


def is_clutter_request(text: str | None) -> bool:
    return bool(_CLUTTER_RE.search(text or ""))

_HIGHLIGHT_STOPWORDS = {
    "a", "an", "and", "the", "gene", "genes", "plot", "figure", "chart", "style",
    "theme", "palette", "color", "colour", "label", "labels", "highlight",
    "mark", "annotate", "with", "using", "use", "to", "in", "on", "top", "vs",
    "nature", "lancet", "nejm", "jama", "aaas", "jco", "minimal", "classic",
    "npg", "okabe", "grid", "font", "fontsize", "size", "width", "height",
    "dpi", "rotate", "rotation", "true", "false",
    "p", "q", "fdr", "padj", "pvalue", "value", "values", "threshold",
    "cutoff", "red", "blue", "green", "yellow", "background", "transparent",
    "serif", "sans", "cell", "dark", "heat", "set1", "pastel", "viridis",
}


def has_style_cue(text: str | None) -> bool:
    if not text:
        return False
    return bool(_STYLE_CUE_RE.search(text))


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def merge_style(*styles: dict[str, Any] | None) -> dict[str, Any]:
    """Merge style dicts; later dicts win. Unknown/None values are ignored."""
    merged: dict[str, Any] = {}
    for style in styles:
        if not isinstance(style, dict):
            continue
        for key, value in style.items():
            if key in STYLE_DEFAULTS and value is not None:
                merged[key] = value
    return merged


def current_style(previous: dict[str, Any] | None) -> dict[str, Any]:
    return merge_style(STYLE_DEFAULTS, previous)


def _extract_highlight_genes(text: str) -> tuple[list[str] | None, bool]:
    """Return (gene tokens, clear_flag). ``gene tokens`` is None when absent."""
    cleared = bool(re.search(
        r"(?:取消|去掉|不要|移除|清除|停止)\s*(?:标注|标记|高亮|标出)|"
        r"(?:unhighlight|clear\s+highlights?|no\s+highlights?)",
        text, re.IGNORECASE,
    ))
    if cleared:
        return [], True

    patterns = (
        r"(?:把|将|给)\s*([A-Za-z][A-Za-z0-9_.-]*(?:\s*(?:[,，、/]|和|与|及|and)\s*[A-Za-z][A-Za-z0-9_.-]*)*)\s*(?:也|都)?\s*(?:标出(?:来)?|标注(?:出|上|来)?|标记|高亮|标一下|点上)",
        r"(?:标出(?:来)?|标注(?:出|上|来)?|标记|高亮|highlight|label|annotate|mark)\s*(?:一下)?\s*(?:基因|genes?)?\s*([A-Za-z][A-Za-z0-9_.-]*(?:\s*(?:[,，、/]|和|与|及|and)\s*[A-Za-z][A-Za-z0-9_.-]*)*)",
        r"([A-Za-z][A-Za-z0-9_.-]*(?:\s*(?:[,，、/]|和|与|及|and)\s*[A-Za-z][A-Za-z0-9_.-]*)*)\s*(?:标出(?:来)?|标注(?:出|上)?|标记|高亮)",
    )
    tokens: list[str] = []
    for idx, pattern in enumerate(patterns):
        for match in re.finditer(pattern, text, re.IGNORECASE):
            chunk = match.group(1) if idx < 2 else match.group(1)
            for token in re.split(r"\s*(?:[,，、/]|和|与|及|\band\b)\s*", chunk):
                token = token.strip(" .;:，。；：")
                if not token:
                    continue
                low = token.lower()
                if low in _HIGHLIGHT_STOPWORDS:
                    continue
                if len(token) < 2:
                    continue
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", token):
                    continue
                # Require gene-like shape: mixed case/digits OR known symbols are
                # hard to distinguish, so accept alphabetic tokens too but drop
                # pure filler words already filtered above.
                if token not in tokens:
                    tokens.append(token)
        if tokens:
            break
    return (tokens or None), False


def parse_style_text(
    text: str | None,
    *,
    current: dict[str, Any] | None = None,
    include_highlights: bool = True,
) -> tuple[dict[str, Any], list[str] | None, bool]:
    """Parse a natural-language style request.

    Returns ``(style_patch, highlight_genes, highlight_clear)``.  ``style_patch``
    contains only the style keys explicitly requested.
    """
    raw = text or ""
    lowered = raw.lower()
    base = current_style(current)
    patch: dict[str, Any] = {}

    # --- theme / palette -------------------------------------------------
    theme: str | None = None
    for name, pattern in _THEME_PATTERNS:
        if re.search(pattern, lowered):
            theme = name
            break
    palette: str | None = None
    palette_cue = bool(re.search(
        r"配色|色板|颜色|palette|colou?r|色系|色调", lowered, re.IGNORECASE,
    ))
    for name, pattern in _PALETTE_PATTERNS:
        if re.search(pattern, lowered):
            # Common-word palette names require an explicit palette cue.
            if name == "heat" and not palette_cue and not re.search(
                r"暖色|热力配色|红黄渐变", lowered
            ):
                continue
            # For names that are both theme and palette (lancet etc.), only
            # treat as an explicit palette when a palette cue or a clear
            # "配色" phrasing is present, unless it is npg/okabe_ito (palette
            # only names).
            if name in _THEME_TO_PALETTE.values() and name in ("lancet", "nejm", "jama", "aaas", "jco"):
                if palette_cue or not any(
                    re.search(p, lowered) for t, p in _THEME_PATTERNS if t == name
                ):
                    palette = name
            else:
                palette = name
            break
    theme_cue = theme is not None and bool(re.search(
        r"风格|样式|主题|style|theme|杂志|期刊|背景|模式", lowered, re.IGNORECASE,
    ))
    if theme is not None and (theme_cue or palette is None):
        patch["theme"] = theme
        if theme == "dark":
            patch["background"] = "dark"
        if palette is None and theme in _THEME_TO_PALETTE:
            patch["palette"] = _THEME_TO_PALETTE[theme]
    if palette is not None:
        patch["palette"] = palette

    # --- background ------------------------------------------------------
    if re.search(r"透明(?:背景|底)?|背景透明|transparent", lowered):
        patch["background"] = "transparent"
    elif re.search(r"(?:白色|白底)背景?|白底", lowered):
        patch["background"] = "white"
    elif re.search(r"(?:深色|暗色|黑色|暗黑)背景|background\s*(?:=|is|:)?\s*dark|dark\s+background", lowered):
        patch["background"] = "dark"
        patch.setdefault("theme", "dark")

    # --- font family -----------------------------------------------------
    if re.search(r"sans[\s-]*serif|无衬线|非衬线|(?<![a-z])sans(?![a-z])", lowered):
        patch["font_family"] = "sans"
    elif re.search(r"serif|衬线", lowered):
        patch["font_family"] = "serif"

    # --- font size -------------------------------------------------------
    if "font_size" in base or "字体" in raw or "字号" in raw or "font" in lowered:
        m = re.search(
            r"(?:字体(?:大小|尺寸)?|字号|font[\s_-]*size|base[\s_-]*size|font)"
            r"[^\d\n]{0,12}(\d{1,2}(?:\.\d+)?)",
            lowered,
        )
        if not m:
            m = re.search(r"(\d{1,2}(?:\.\d+)?)\s*(?:pt|px|号)\s*(?:字体|字号)?", lowered)
        if m:
            patch["font_size"] = int(round(_clamp(float(m.group(1)), 8, 36)))
        else:
            inc = bool(re.search(
                r"字体.{0,4}(?:大一点|大点|大一些|调大|增大|放大|大字|偏大)|"
                r"字体.{0,4}太小|font.{0,12}(?:too small|bigger|larger|increase)|"
                r"(?:调大|增大|放大)\s*(?:字体|字号)|larger font|bigger font",
                lowered,
            ))
            dec = bool(re.search(
                r"字体.{0,4}(?:小一点|小点|小一些|调小|减小|缩小|偏小)|"
                r"字体.{0,4}太大|font.{0,12}(?:too large|smaller|decrease)|"
                r"(?:调小|减小|缩小)\s*(?:字体|字号)|smaller font",
                lowered,
            ))
            if inc and not dec:
                patch["font_size"] = int(round(_clamp(base["font_size"] + 3, 8, 36)))
            elif dec and not inc:
                patch["font_size"] = int(round(_clamp(base["font_size"] - 3, 8, 36)))

    # --- label size ------------------------------------------------------
    m = re.search(
        r"(?:label[\s_-]*size|标签字号|标注字号|标签大小|标注大小)"
        r"[^\d\n]{0,12}(\d+(?:\.\d+)?)",
        lowered,
    )
    if m:
        patch["label_size"] = round(_clamp(float(m.group(1)), 1, 12), 2)
    else:
        if re.search(r"(?:标签|标注|label).{0,4}(?:大|调大|增大|放大|大一点|大点)", lowered):
            patch["label_size"] = round(_clamp(float(base["label_size"]) + 1, 1, 12), 2)
        elif re.search(r"(?:标签|标注|label).{0,4}(?:小|调小|缩小|小一点|小点)", lowered):
            patch["label_size"] = round(_clamp(float(base["label_size"]) - 1, 1, 12), 2)

    # --- label rotation --------------------------------------------------
    if re.search(r"(?:不要|不用|取消|去掉|关闭)\s*(?:旋转|倾斜)|(?:no|without)\s*rotat|horizontal labels", lowered):
        patch["label_rotation"] = False
    elif re.search(r"旋转|倾斜|斜着|横过来|rotat(?:e|ion)|label_rotation", lowered):
        patch["label_rotation"] = True

    # --- grid ------------------------------------------------------------
    if re.search(r"(?:不要|去掉|关闭|隐藏|无|移除)\s*网格|(?:no|without|remove)\s+grid|grid\s*off", lowered):
        patch["show_grid"] = False
    elif re.search(r"网格|grid", lowered):
        patch["show_grid"] = True

    # --- figure size / dpi ----------------------------------------------
    m = re.search(
        r"(?:宽度?|图片宽|figure\s*width|width)\s*(?:=|为|改成|改为|设为|调到|调成|:)?\s*(\d+(?:\.\d+)?)",
        lowered,
    )
    if m:
        patch["width"] = round(_clamp(float(m.group(1)), 2, 30), 2)
    elif re.search(r"(?:调宽|宽一点|宽一些|加宽|wider)", lowered):
        patch["width"] = round(_clamp(float(base["width"]) + 1, 2, 30), 2)
    m = re.search(
        r"(?:高度?|图片高|figure\s*height|height)\s*(?:=|为|改成|改为|设为|调到|调成|:)?\s*(\d+(?:\.\d+)?)",
        lowered,
    )
    if m:
        patch["height"] = round(_clamp(float(m.group(1)), 2, 30), 2)
    elif re.search(r"(?:调高|高一点|高一些|加高|taller)", lowered):
        patch["height"] = round(_clamp(float(base["height"]) + 1, 2, 30), 2)
    m = re.search(r"(?:dpi|分辨率)\s*(?:=|为|改成|设为|调到|:)?\s*(\d{2,4})", lowered)
    if m:
        patch["dpi"] = int(round(_clamp(float(m.group(1)), 72, 1200)))

    if is_clutter_request(lowered):
        patch["show_grid"] = False
        patch["label_rotation"] = True

    highlight_genes: list[str] | None = None
    highlight_clear = False
    if include_highlights:
        highlight_genes, highlight_clear = _extract_highlight_genes(raw)
    return patch, highlight_genes, highlight_clear


def previous_style_from_params(params: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    style = params.get("style")
    result = dict(style) if isinstance(style, dict) else {}
    # Legacy flat palette fallback when style.palette was not set.
    if "palette" not in result and isinstance(params.get("palette"), str):
        result["palette"] = params["palette"]
    return result


def merge_highlight_genes(
    existing: str | None,
    new_genes: list[str] | None,
    *,
    clear: bool = False,
    text: str | None = None,
) -> str | None:
    if clear:
        return ""
    if not new_genes:
        return existing
    existing_list = [
        token.strip()
        for token in re.split(r"[,，;；\s]+", existing or "")
        if token.strip()
    ]
    additive = bool(re.search(r"(?:也|还|同时|加上|以及|外加|and also)", text or ""))
    tokens = existing_list + new_genes if additive else list(new_genes)
    seen: list[str] = []
    for token in tokens:
        if token and token not in seen:
            seen.append(token)
    return ",".join(seen)
