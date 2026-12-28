"""Render raster images as half-block art inside the terminal.

Pure-Python, zero system dependencies: Pillow decodes/resizes images and the
renderer emits Unicode upper-half-block cells (``▀``) with adaptive color depth
(24-bit truecolor, xterm-256, 16-color ANSI, or ASCII luminance fallback).  The
rendered glyph grid is bounded by a fixed display box (60×24 character cells
by default) so figures always occupy a predictable amount of screen space in
both the Textual TUI and classic CLI, regardless of source resolution.
"""

from __future__ import annotations

import base64
import contextlib
import io
import logging
import os
import re
import select
import shutil
import sys
import termios
import threading
import time
import tty
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger("bioa.terminal_image")

from rich.text import Text

DEFAULT_WIDTH = 60
DEFAULT_MAX_HEIGHT = 24
DEFAULT_BACKGROUND = "#141413"
_ERROR = "#E06C75"

# Safety bounds: refuse to decode absurdly large images on the UI/worker thread.
DEFAULT_MAX_INPUT_PIXELS = 40_000_000
DEFAULT_MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_DISPLAY_WIDTH = 240
MAX_DISPLAY_MAX_HEIGHT = 120


def _max_input_pixels() -> int:
    raw = os.environ.get("BIOA_IMAGE_MAX_PIXELS", "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else DEFAULT_MAX_INPUT_PIXELS


def _check_input_limits(opened: Any, path: Path) -> None:
    """Raise ValueError when an image exceeds configured safety limits."""
    width, height = getattr(opened, "size", (0, 0))
    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸无效")
    limit = _max_input_pixels()
    if width * height > limit:
        raise ValueError(
            f"图片过大（{width}×{height}={width * height} 像素，上限 {limit}）"
        )
    try:
        size_bytes = path.stat().st_size
    except OSError:
        size_bytes = 0
    max_bytes = int(
        os.environ.get("BIOA_IMAGE_MAX_BYTES", DEFAULT_MAX_INPUT_BYTES)
        or DEFAULT_MAX_INPUT_BYTES
    )
    if max_bytes > 0 and size_bytes > max_bytes:
        raise ValueError(
            f"图片文件过大（{size_bytes / (1024 * 1024):.1f} MB，"
            f"上限 {max_bytes / (1024 * 1024):.0f} MB）"
        )


def _fit_cells(
    image_width: int, image_height: int, width: int, max_height: int
) -> tuple[int, int]:
    """Fit an image into a fixed ``width`` × ``max_height`` cell box.

    A terminal cell is roughly twice as tall as it is wide, and each cell packs
    two vertical pixels via the upper half-block glyph ``▀``.
    """
    if image_width <= 0 or image_height <= 0:
        return 1, 1
    cols = max(1, int(width))
    rows = max(1, int(round(cols * image_height / (2 * image_width))))
    if rows > max_height:
        rows = max(1, int(max_height))
        cols = max(1, int(round(rows * 2 * image_width / image_height)))
    return cols, rows


def _hex(color: tuple[int, int, int]) -> str:
    return f"#{color[0]:02x}{color[1]:02x}{color[2]:02x}"


_XTERM_16: tuple[tuple[int, int, int], ...] = (
    (0, 0, 0), (205, 0, 0), (0, 205, 0), (205, 205, 0),
    (0, 0, 238), (205, 0, 205), (0, 205, 205), (229, 229, 229),
    (127, 127, 127), (255, 0, 0), (0, 255, 0), (255, 255, 0),
    (92, 92, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
)


def _xterm_256_palette() -> tuple[tuple[int, int, int], ...]:
    palette: list[tuple[int, int, int]] = list(_XTERM_16)
    levels = (0, 95, 135, 175, 215, 255)
    for r in levels:
        for g in levels:
            for b in levels:
                palette.append((r, g, b))
    for i in range(24):
        v = 8 + i * 10
        palette.append((v, v, v))
    return tuple(palette)


_XTERM_256 = _xterm_256_palette()


def detect_image_color_mode(
    *,
    env: dict[str, str] | None = None,
    console_color_system: str | None = None,
    force_ascii: bool = False,
) -> str:
    """Choose an image rendering color mode for the active terminal.

    Returns ``truecolor``, ``256``, ``16`` or ``ascii``.  Images always remain
    visible even on terminals that ignore 24-bit SGR sequences or have colors
    disabled entirely.
    """
    if force_ascii:
        return "ascii"
    environ = os.environ if env is None else env
    explicit = (
        environ.get("BIOA_IMAGE_COLOR")
        or environ.get("BIOA_IMAGE_COLOR_MODE")
        or ""
    ).strip().lower()
    aliases = {
        "truecolor": "truecolor", "true": "truecolor", "24bit": "truecolor",
        "24-bit": "truecolor", "rgb": "truecolor",
        "256": "256", "256color": "256", "eight_bit": "256", "8bit": "256",
        "16": "16", "16color": "16", "standard": "16", "ansi": "16",
        "ascii": "ascii", "mono": "ascii", "text": "ascii", "none": "ascii",
        "off": "ascii", "0": "ascii",
    }
    if explicit in aliases:
        return aliases[explicit]
    if console_color_system is not None:
        cs = str(console_color_system).strip().lower()
        if cs in ("truecolor", "24bit", "24-bit", "auto"):
            return "truecolor"
        if "256" in cs or "eight" in cs:
            return "256"
        if cs in ("standard", "16", "16color"):
            return "16"
        if cs in ("none", ""):
            return "ascii"
    if str(environ.get("NO_COLOR") or "").strip():
        return "ascii"
    term = str(environ.get("TERM") or "").strip().lower()
    if term in ("dumb", "unknown"):
        return "ascii"
    textual = str(environ.get("TEXTUAL_COLOR_SYSTEM") or "").strip().lower()
    if textual:
        return aliases.get(textual, "truecolor")
    colorterm = str(environ.get("COLORTERM") or "").strip().lower()
    if colorterm in ("truecolor", "24bit", "24-bit"):
        return "truecolor"
    term_program = str(environ.get("TERM_PROGRAM") or "").strip().lower()
    if term_program in (
        "iterm.app", "wezterm", "vscode", "ghostty", "kitty", "hyper", "tabby",
    ):
        return "truecolor"
    if any(
        marker in term
        for marker in ("kitty", "alacritty", "wezterm", "foot", "direct", "contour")
    ):
        return "truecolor"
    if "256color" in term or term.startswith(("screen", "tmux")) or environ.get("TMUX"):
        return "256"
    if term in ("", "xterm"):
        # Modern SSH terminals usually support at least 256 colors; never drop
        # to a blank no-color image just because TERM is minimal.
        return "256"
    return "16"


def _nearest_color(
    color: tuple[int, int, int],
    palette: tuple[tuple[int, int, int], ...],
    cache: dict[tuple[int, int, int], int],
) -> int:
    cached = cache.get(color)
    if cached is not None:
        return cached
    r, g, b = color
    best_idx = 0
    best_dist = None
    for idx, (pr, pg, pb) in enumerate(palette):
        dist = (r - pr) * (r - pr) + (g - pg) * (g - pg) + (b - pb) * (b - pb)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_idx = idx
    cache[color] = best_idx
    return best_idx


def render_image_text(
    path: str | Path,
    *,
    width: int = DEFAULT_WIDTH,
    max_height: int = DEFAULT_MAX_HEIGHT,
    background: str = DEFAULT_BACKGROUND,
    color_mode: str = "truecolor",
) -> Text:
    """Render an image file into a Rich :class:`Text` of half-block cells."""
    p = Path(path).expanduser()
    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover - dependency is declared
        return Text(
            f"无法渲染图片（缺少 Pillow）：{exc}\n可执行：uv pip install pillow",
            style=_ERROR,
        )
    if not p.is_file():
        return Text(f"图片文件不存在：{p}", style=_ERROR)
    try:
        with Image.open(p) as opened:
            _check_input_limits(opened, p)
            opened.load()
            rgba = opened.convert("RGBA")
    except Exception as exc:
        return Text(f"无法读取图片 {p.name}：{exc}", style=_ERROR)

    src_w, src_h = rgba.size
    cols, rows = _fit_cells(src_w, src_h, width, max_height)
    try:
        resample = getattr(Image, "Resampling", Image).LANCZOS
    except Exception:  # pragma: no cover - very old Pillow
        resample = getattr(Image, "LANCZOS", 1)
    resized = rgba.resize((cols, max(1, rows * 2)), resample)

    bg = background.lstrip("#")
    bg_rgb = (
        int(bg[0:2], 16),
        int(bg[2:4], 16),
        int(bg[4:6], 16),
    )
    canvas = Image.new("RGBA", resized.size, (*bg_rgb, 255))
    canvas.alpha_composite(resized)
    rgb = canvas.convert("RGB")
    pixels = rgb.load()

    text = Text(no_wrap=True, overflow="crop")
    mode = str(color_mode or "truecolor").strip().lower()
    palette = None
    cache: dict[tuple[int, int, int], int] = {}
    if mode in ("256", "256color"):
        palette = _XTERM_256
        mode = "256"
    elif mode in ("16", "standard", "ansi", "16color"):
        palette = _XTERM_16
        mode = "16"
    else:
        mode = "truecolor"

    def _style(color: tuple[int, int, int]) -> str:
        if palette is None:
            return _hex(color)
        return f"color({_nearest_color(color, palette, cache)})"

    for row in range(rows):
        if row:
            text.append("\n")
        top_y = row * 2
        bottom_y = min(top_y + 1, rows * 2 - 1)
        for col in range(cols):
            top = pixels[col, top_y]
            bottom = pixels[col, bottom_y]
            if mode == "truecolor":
                style = f"{_hex(top)} on {_hex(bottom)}"
            else:
                style = f"{_style(top)} on {_style(bottom)}"
            text.append(
                "▀",
                style=style,
            )
    return text


def render_ascii_image(
    path: str | Path,
    *,
    width: int = DEFAULT_WIDTH,
    max_height: int = DEFAULT_MAX_HEIGHT,
    background: str = DEFAULT_BACKGROUND,
) -> Text:
    """Render an image as monochrome ASCII art.

    A last-resort fallback for terminals that cannot display 24-bit colour
    half-block cells: every character cell is still clearly visible.
    """
    p = Path(path).expanduser()
    try:
        from PIL import Image, ImageOps
    except Exception as exc:  # pragma: no cover - dependency is declared
        return Text(f"无法渲染图片（缺少 Pillow）：{exc}", style=_ERROR)
    if not p.is_file():
        return Text(f"图片文件不存在：{p}", style=_ERROR)
    try:
        with Image.open(p) as opened:
            _check_input_limits(opened, p)
            opened.load()
            rgba = opened.convert("RGBA")
    except Exception as exc:
        return Text(f"无法读取图片 {p.name}：{exc}", style=_ERROR)
    bg = background.lstrip("#")
    try:
        bg_rgb = (int(bg[0:2], 16), int(bg[2:4], 16), int(bg[4:6], 16))
    except Exception:
        bg_rgb = (20, 20, 19)
    canvas = Image.new("RGBA", rgba.size, (*bg_rgb, 255))
    canvas.alpha_composite(rgba)
    src_w, src_h = canvas.size
    cols, rows = _fit_cells(src_w, src_h, width, max_height)
    # Character cells are taller than wide; sample 2 vertical pixels per cell
    # then average down to one luminance per character.
    try:
        resample = getattr(Image, "Resampling", Image).BILINEAR
    except Exception:  # pragma: no cover - very old Pillow
        resample = getattr(Image, "BILINEAR", 2)
    gray = ImageOps.grayscale(
        canvas.convert("RGB").resize((cols, rows), resample)
    )
    ramp = " .:-=+*#%@"
    pixels = gray.load()
    text = Text(no_wrap=True, overflow="crop")
    for row in range(rows):
        if row:
            text.append("\n")
        for col in range(cols):
            value = pixels[col, row]
            idx = min(len(ramp) - 1, max(0, int(value * len(ramp) / 256)))
            text.append(ramp[idx], style="#E8E6E3")
    return text


def render_terminal_image(
    path: str | Path,
    *,
    width: int = DEFAULT_WIDTH,
    max_height: int = DEFAULT_MAX_HEIGHT,
    background: str = DEFAULT_BACKGROUND,
    color_mode: str | None = None,
    console_color_system: str | None = None,
    force_ascii: bool = False,
) -> Text:
    """Render an image with automatic color-depth fallback.

    On color-capable terminals this is a truecolor/256/16-color half-block
    preview; on color-less terminals (TERM=dumb, NO_COLOR, explicit ascii
    override) it automatically switches to visible luminance ASCII art.
    """
    mode = (
        str(color_mode).strip().lower()
        if color_mode is not None
        else detect_image_color_mode(
            console_color_system=console_color_system,
            force_ascii=force_ascii,
        )
    )
    if mode in ("ascii", "mono", "text", "none"):
        return render_ascii_image(
            path, width=width, max_height=max_height, background=background
        )
    return render_image_text(
        path,
        width=width,
        max_height=max_height,
        background=background,
        color_mode=mode,
    )


def image_renderable(
    image: dict[str, Any] | None,
    *,
    width: int | None = None,
    max_height: int | None = None,
    color_mode: str | None = None,
) -> Text:
    """Render a backend image descriptor into a Rich renderable."""
    if not isinstance(image, dict):
        return Text("（无图片信息）", style=_ERROR)
    raw_path = image.get("path")
    if not raw_path:
        return Text("（图片路径缺失）", style=_ERROR)
    return render_terminal_image(
        str(raw_path),
        width=int(width or image.get("width") or DEFAULT_WIDTH),
        max_height=int(max_height or image.get("max_height") or DEFAULT_MAX_HEIGHT),
        color_mode=color_mode,
    )


def _format_bytes(value: int) -> str:
    try:
        number = max(0, int(value))
    except (TypeError, ValueError):
        return "0 B"
    if number >= 1024 * 1024:
        return f"{number / (1024 * 1024):.1f} MB"
    if number >= 1024:
        return f"{number / 1024:.1f} KB"
    return f"{number} B"


def image_metadata(path: str | Path) -> dict[str, Any]:
    """Return lightweight metadata for an image without keeping it decoded."""
    p = Path(path).expanduser()
    meta: dict[str, Any] = {
        "path": str(p),
        "name": p.name,
        "pixel_width": None,
        "pixel_height": None,
        "format": p.suffix.lstrip(".").upper() or None,
        "size_bytes": None,
        "dpi": None,
        "error": None,
    }
    try:
        stat = p.stat()
        meta["size_bytes"] = stat.st_size
        meta["mtime_ns"] = stat.st_mtime_ns
    except OSError as exc:
        meta["error"] = f"图片文件不存在：{p}"
        return meta
    try:
        from PIL import Image

        with Image.open(p) as opened:
            meta["pixel_width"], meta["pixel_height"] = opened.size
            if opened.format:
                meta["format"] = str(opened.format).upper()
            dpi = opened.info.get("dpi")
            if isinstance(dpi, (tuple, list)) and dpi:
                meta["dpi"] = tuple(int(round(v)) for v in dpi[:2])
    except Exception as exc:
        meta["error"] = f"无法读取图片 {p.name}：{exc}"
    return meta


_PREVIEW_CACHE: "OrderedDict[tuple[Any, ...], tuple[Text, dict[str, Any]]]" = OrderedDict()
_PREVIEW_CACHE_LOCK = threading.Lock()
_PREVIEW_CACHE_MAX = 32


def clear_preview_cache() -> None:
    with _PREVIEW_CACHE_LOCK:
        _PREVIEW_CACHE.clear()


def render_cached_preview(
    image: dict[str, Any] | str | Path,
    *,
    width: int,
    max_height: int,
    protocol: str = "halfblock",
    ascii_mode: bool = False,
    color_mode: str | None = None,
) -> tuple[Text, dict[str, Any]]:
    """Render (and cache) an inline preview.

    Pure function safe to call from a worker thread.  Cache key includes the
    file path, mtime/size, terminal display box, rendering protocol and color
    mode so changed files or resized terminals never reuse stale output.
    """
    descriptor = image if isinstance(image, dict) else {"path": str(image)}
    raw_path = str(descriptor.get("path") or "")
    p = Path(raw_path).expanduser()
    width = max(8, min(int(width), MAX_DISPLAY_WIDTH))
    max_height = max(4, min(int(max_height), MAX_DISPLAY_MAX_HEIGHT))
    if not raw_path:
        return Text("（图片路径缺失）", style=_ERROR), {}
    if ascii_mode:
        resolved_mode = "ascii"
    elif color_mode:
        resolved_mode = str(color_mode).strip().lower()
    else:
        resolved_mode = detect_image_color_mode()
    try:
        st = p.stat()
        stat_key: tuple[Any, ...] = (st.st_mtime_ns, st.st_size)
    except OSError:
        stat_key = (None, None)
    key = (str(p), stat_key, width, max_height, protocol, ascii_mode, resolved_mode)
    with _PREVIEW_CACHE_LOCK:
        cached = _PREVIEW_CACHE.get(key)
        if cached is not None:
            _PREVIEW_CACHE.move_to_end(key)
            return cached
    meta = image_metadata(p)
    if not p.is_file():
        renderable = Text(f"图片文件不存在：{p}", style=_ERROR)
    else:
        try:
            if ascii_mode:
                renderable = render_ascii_image(
                    p, width=width, max_height=max_height
                )
            else:
                renderable = render_terminal_image(
                    p,
                    width=width,
                    max_height=max_height,
                    color_mode=resolved_mode,
                )
        except Exception as exc:
            renderable = Text(f"无法渲染图片：{exc}", style=_ERROR)
            meta = dict(meta)
            meta["error"] = str(exc)
    if p.is_file() and stat_key[0] is not None:
        with _PREVIEW_CACHE_LOCK:
            _PREVIEW_CACHE[key] = (renderable, meta)
            _PREVIEW_CACHE.move_to_end(key)
            while len(_PREVIEW_CACHE) > _PREVIEW_CACHE_MAX:
                _PREVIEW_CACHE.popitem(last=False)
    return renderable, meta


# ---------------------------------------------------------------------------
# Full-screen image viewer (Kitty / iTerm2 / Sixel / high-res half-block)
# ---------------------------------------------------------------------------

_PROTOCOL_ALIASES = {
    "kitty": "kitty",
    "iterm": "iterm2",
    "iterm2": "iterm2",
    "sixel": "sixel",
    "halfblock": "halfblock",
    "half-block": "halfblock",
    "blocks": "halfblock",
    "text": "halfblock",
    "none": "halfblock",
}
_INVALID_OVERRIDE_WARNED: set[str] = set()
_OVERRIDE_WARN_LOCK = threading.Lock()


@dataclass(frozen=True)
class TerminalCapabilities:
    terminal_program: str | None
    is_ssh: bool
    is_tmux: bool
    supports_kitty: bool
    supports_sixel: bool
    supports_iterm2: bool
    selected_image_protocol: str
    detection_source: str  # override / probe / heuristic / fallback
    note: str | None = None


def _normalize_protocol(value: str) -> str | None:
    return _PROTOCOL_ALIASES.get((value or "").strip().lower())


def _explicit_protocol_override(environ: dict[str, str]) -> tuple[str | None, str]:
    """Return (protocol, mode) for BIOA_IMAGE_PROTOCOL override.

    ``mode`` is ``"none"`` (not set), ``"override"`` (valid explicit protocol),
    ``"auto"`` (explicit auto detection) or ``"invalid"``.
    """
    raw = (
        environ.get("BIOA_IMAGE_PROTOCOL")
        or environ.get("BIOA_TERMINAL_IMAGE_PROTOCOL")
        or ""
    ).strip().lower()
    if not raw:
        return None, "none"
    if raw == "auto":
        return None, "auto"
    normalized = _normalize_protocol(raw)
    if normalized:
        return normalized, "override"
    with _OVERRIDE_WARN_LOCK:
        should_warn = raw not in _INVALID_OVERRIDE_WARNED
        _INVALID_OVERRIDE_WARNED.add(raw)
    if should_warn:
        logger.warning(
            "Ignoring invalid BIOA_IMAGE_PROTOCOL=%r; expected "
            "auto|kitty|iterm2|sixel|halfblock. Falling back to halfblock.",
            raw,
        )
    return None, "invalid"


def _heuristic_protocol(environ: dict[str, str]) -> tuple[str, str | None]:
    term = environ.get("TERM", "").lower()
    term_program = environ.get("TERM_PROGRAM", "").lower()
    lc_terminal = environ.get("LC_TERMINAL", "").lower()
    if (
        environ.get("KITTY_WINDOW_ID")
        or "kitty" in term
        or "ghostty" in term
        or term_program in ("kitty", "ghostty")
    ):
        return "kitty", None
    if (
        term_program in ("iterm.app", "wezterm", "warpterminal")
        or lc_terminal in ("iterm2", "wezterm")
        or environ.get("ITERM_SESSION_ID")
        or environ.get("WEZTERM_EXECUTABLE")
    ):
        return "iterm2", None
    if (
        "sixel" in term
        or term_program in ("mlterm",)
        or any(marker in term for marker in ("foot", "contour", "mlterm"))
    ):
        return "sixel", None
    return "halfblock", None


def detect_terminal_capabilities(
    env: dict[str, str] | None = None,
) -> TerminalCapabilities:
    """Detect terminal capabilities with explicit precedence rules.

    Order: explicit override > tmux conservative fallback > probe result
    (``BIOA_DETECTED_IMAGE_PROTOCOL``) > local env heuristic (never trusted
    over SSH) > ``halfblock``.  Invalid overrides warn once and fall back to
    the always-visible half-block path.
    """
    environ = os.environ if env is None else env
    is_ssh = bool(
        environ.get("SSH_CONNECTION")
        or environ.get("SSH_CLIENT")
        or environ.get("SSH_TTY")
    )
    is_tmux = bool(environ.get("TMUX") or environ.get("STY"))
    term_program = (
        environ.get("TERM_PROGRAM")
        or ("kitty" if environ.get("KITTY_WINDOW_ID") else None)
        or ("wezterm" if environ.get("WEZTERM_EXECUTABLE") else None)
        or ("iterm2" if environ.get("ITERM_SESSION_ID") else None)
        or ("windows-terminal" if environ.get("WT_SESSION") else None)
    )
    override, mode = _explicit_protocol_override(environ)
    if mode == "override" and override:
        selected, source, note = override, "override", "explicit BIOA_IMAGE_PROTOCOL"
    elif mode == "invalid":
        selected, source, note = (
            "halfblock",
            "fallback",
            "invalid BIOA_IMAGE_PROTOCOL ignored (defaulting to halfblock)",
        )
    elif is_tmux:
        selected, source, note = (
            "halfblock",
            "fallback",
            "tmux/screen defaults to halfblock unless BIOA_IMAGE_PROTOCOL is set",
        )
    else:
        detected = _normalize_protocol(
            environ.get("BIOA_DETECTED_IMAGE_PROTOCOL", "")
        )
        if detected:
            selected, source, note = detected, "probe", "terminal probe response"
        else:
            heuristic, _ = _heuristic_protocol(environ)
            if is_ssh:
                selected, source, note = (
                    "halfblock",
                    "fallback",
                    "SSH heuristic is unverified; set BIOA_IMAGE_PROTOCOL or rely on probe",
                )
            elif heuristic != "halfblock":
                selected, source, note = heuristic, "heuristic", "environment markers"
            else:
                selected, source, note = "halfblock", "fallback", None
    return TerminalCapabilities(
        terminal_program=term_program,
        is_ssh=is_ssh,
        is_tmux=is_tmux,
        supports_kitty=selected == "kitty",
        supports_sixel=selected == "sixel",
        supports_iterm2=selected == "iterm2",
        selected_image_protocol=selected,
        detection_source=source,
        note=note,
    )


def detect_image_protocol(env: dict[str, str] | None = None) -> str:
    """Pick the best inline graphics protocol for the current terminal."""
    return detect_terminal_capabilities(env).selected_image_protocol


def _tmux_enabled() -> bool:
    return bool(os.environ.get("TMUX"))


def _graphics_write(fd: int, data: bytes) -> None:
    """Write a native graphics payload, wrapping it for tmux passthrough.

    Inside tmux, escape sequences sent straight to the pty are consumed by
    tmux itself.  ``DCS tmux; ... ST`` with doubled ESC bytes passes the
    payload through to the outer terminal when ``allow-passthrough`` is on
    (the default in recent tmux).  Even when passthrough is disabled the
    wrapper is simply an unknown DCS sequence and the inline half-block
    fallback in the transcript remains visible.
    """
    if _tmux_enabled():
        data = b"\x1bPtmux;" + data.replace(b"\x1b", b"\x1b\x1b") + b"\x1b\\"
    os.write(fd, data)


def _termios_inputs() -> tuple[int, int, Any, Any] | None:
    """Return usable (fd_in, fd_out, in_stream, out_stream) for a terminal."""
    try:
        in_stream = sys.__stdin__
        fd_in = in_stream.fileno()
    except (OSError, ValueError, AttributeError):
        return None
    if not os.isatty(fd_in):
        return None
    for stream in (sys.__stdout__, sys.__stderr__):
        try:
            fd_out = stream.fileno()
        except (OSError, ValueError, AttributeError):
            continue
        if os.isatty(fd_out):
            return fd_in, fd_out, in_stream, stream
    return None


_PROBE_DONE = False
_PROBE_PENDING_INPUT = ""
_PROBE_PENDING_LOCK = threading.Lock()
_KITTY_RESPONSE_RE = re.compile(r"\x1b_G[^\x1b\x07]*(?:\x1b\\|\x07)")
_DA1_RESPONSE_RE = re.compile(r"\x1b\[\?([0-9;]*)c")
_PROBE_QUERY = b"\x1b[c\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\"


def take_probe_pending_input() -> str:
    """Return (and clear) user keystrokes captured while probing the terminal."""
    global _PROBE_PENDING_INPUT
    with _PROBE_PENDING_LOCK:
        value = _PROBE_PENDING_INPUT
        _PROBE_PENDING_INPUT = ""
    return value


def _clear_probe_pending_input() -> None:
    global _PROBE_PENDING_INPUT
    with _PROBE_PENDING_LOCK:
        _PROBE_PENDING_INPUT = ""


def _split_probe_output(text: str) -> tuple[str | None, str]:
    """Separate terminal query responses from user-typed leftover input."""
    kitty_ok = bool(re.search(r"\x1b_G[^;\x1b]*;[^;\x1b]*OK", text))
    da1 = _DA1_RESPONSE_RE.search(text)
    protocol: str | None = None
    if kitty_ok:
        protocol = "kitty"
    elif da1 and "4" in da1.group(1).split(";"):
        protocol = "sixel"
    leftover = _KITTY_RESPONSE_RE.sub("", text)
    leftover = _DA1_RESPONSE_RE.sub("", leftover)
    # Drop other terminal escape sequences (arrow keys, OSC, etc.) so only
    # ordinary typed characters are replayed to the composer.
    leftover = re.sub(r"\x1b\[[0-9;?]*[A-Za-z~]", "", leftover)
    leftover = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", leftover)
    leftover = re.sub(r"\x1b[OPQRS]", "", leftover)
    leftover = leftover.replace("\x1b", "")
    return protocol, leftover


def probe_image_protocol(timeout: float = 0.35) -> str | None:
    """Ask the terminal for DA1 / Kitty-graphics support before starting TUI.

    Safety guarantees:
    - skipped inside tmux/screen (conservative halfblock default);
    - skipped when input is already pending, so typed-ahead keys are not
      consumed;
    - any keystrokes typed while waiting are returned later via
      :func:`take_probe_pending_input` instead of being swallowed;
    - original termios attributes are always restored.
    """
    global _PROBE_DONE, _PROBE_PENDING_INPUT
    _override, mode = _explicit_protocol_override(os.environ)
    if mode == "override":
        return None
    if os.environ.get("TMUX") or os.environ.get("STY"):
        _PROBE_DONE = True
        return None
    _PROBE_DONE = True
    try:
        fds = _termios_inputs()
        if fds is None:
            return None
        fd_in, fd_out, _in_stream, _out_stream = fds
        try:
            if select.select([fd_in], [], [], 0)[0]:
                # User already typed something; do not consume it.
                return None
        except Exception:
            return None
        old = termios.tcgetattr(fd_in)
        tty.setcbreak(fd_in)
        data = b""
        try:
            os.write(fd_out, _PROBE_QUERY)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                remaining = max(0.0, deadline - time.monotonic())
                ready, _, _ = select.select([fd_in], [], [], remaining)
                if not ready:
                    break
                try:
                    chunk = os.read(fd_in, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                data += chunk
                text = data.decode("utf-8", "replace")
                if re.search(
                    r"\x1b_G[^;\x1b]*;[^;\x1b]*OK", text
                ) and _DA1_RESPONSE_RE.search(text):
                    break
        finally:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, old)
        text = data.decode("utf-8", "replace")
        protocol, leftover = _split_probe_output(text)
        if leftover:
            with _PROBE_PENDING_LOCK:
                _PROBE_PENDING_INPUT += leftover
        return protocol
    except Exception:
        return None


def ensure_image_protocol_probed() -> str | None:
    """Probe once on demand (e.g. classic mode or when launch probe failed)."""
    global _PROBE_DONE
    _override, mode = _explicit_protocol_override(os.environ)
    if mode == "override":
        return None
    detected_env = _normalize_protocol(
        os.environ.get("BIOA_DETECTED_IMAGE_PROTOCOL", "")
    )
    if detected_env:
        return detected_env
    if _PROBE_DONE:
        return None
    detected = probe_image_protocol()
    if detected:
        os.environ["BIOA_DETECTED_IMAGE_PROTOCOL"] = detected
    return detected


def _load_rgb(path: Path):
    from PIL import Image

    with Image.open(path) as opened:
        _check_input_limits(opened, path)
        opened.load()
        rgba = opened.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (20, 20, 19, 255))
        bg.alpha_composite(rgba)
        return bg.convert("RGB")


def _original_image_bytes(path: Path) -> bytes:
    """Return the original file bytes unchanged (for native image protocols)."""
    return path.read_bytes()


def _encode_png_bytes(path: Path) -> bytes:
    """Return PNG bytes for protocols that require PNG format.

    PNG files are sent byte-for-byte unchanged (no resize, crop, color or
    metadata modification).  Other formats are converted to PNG only because
    the Kitty protocol's ``f=100`` payload is defined as PNG.
    """
    from PIL import Image

    if path.suffix.lower() == ".png" and path.is_file():
        try:
            return _original_image_bytes(path)
        except OSError:
            pass
    with Image.open(path) as opened:
        _check_input_limits(opened, path)
        opened.load()
        rgb = opened.convert("RGBA")
        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        return buf.getvalue()


def _iterm_image_bytes(path: Path) -> bytes:
    """Send original bytes for formats iTerm2 inline images support natively."""
    if path.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif") and path.is_file():
        try:
            return _original_image_bytes(path)
        except OSError:
            pass
    return _encode_png_bytes(path)


def _encode_sixel(rgb: Any, *, max_colors: int = 256) -> bytes:
    """Encode a PIL RGB image as a Sixel DCS sequence."""
    from PIL import Image

    quantized = rgb.quantize(
        colors=max_colors,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.NONE,
    )
    palette = quantized.getpalette() or []
    width, height = quantized.size
    pixels = quantized.load()
    out: list[bytes] = [b"\x1bPq", f'"1;1;{width};{height}'.encode("ascii")]
    color_count = min(max_colors, max(1, len(palette) // 3))
    for idx in range(color_count):
        r, g, b = palette[idx * 3 : idx * 3 + 3]
        out.append(
            f"#{idx};2;{round(r * 100 / 255)};{round(g * 100 / 255)};"
            f"{round(b * 100 / 255)}".encode("ascii")
        )
    for band_top in range(0, height, 6):
        used: set[int] = set()
        for y in range(band_top, min(band_top + 6, height)):
            for x in range(width):
                used.add(int(pixels[x, y]))
        for color in sorted(used):
            out.append(f"#{color}".encode("ascii"))
            chars: list[str] = []
            for x in range(width):
                bits = 0
                for dy in range(6):
                    y = band_top + dy
                    if y < height and int(pixels[x, y]) == color:
                        bits |= 1 << dy
                chars.append(chr(63 + bits))
            run_char = chars[0]
            run_len = 1
            parts: list[str] = []
            for ch in chars[1:]:
                if ch == run_char:
                    run_len += 1
                else:
                    parts.append(
                        f"!{run_len}{run_char}" if run_len > 3 else run_char * run_len
                    )
                    run_char = ch
                    run_len = 1
            parts.append(
                f"!{run_len}{run_char}" if run_len > 3 else run_char * run_len
            )
            out.append("".join(parts).encode("ascii"))
            out.append(b"$")
        out.append(b"-")
    out.append(b"\x1b\\")
    return b"".join(out)


def _write_halfblock_fullscreen(fd: int, path: Path, cols: int, rows: int) -> None:
    from rich.console import Console

    color_system = os.environ.get("TEXTUAL_COLOR_SYSTEM", "").strip().lower()
    if color_system not in ("truecolor", "256", "standard"):
        color_system = "truecolor"
    mode = detect_image_color_mode(console_color_system=color_system)
    if mode == "ascii":
        color_system = None
    renderable = render_terminal_image(
        path,
        width=max(8, cols),
        max_height=max(4, rows),
        color_mode=mode,
    )
    stream = sys.__stdout__
    for candidate in (sys.__stdout__, sys.__stderr__):
        try:
            if candidate.fileno() == fd:
                stream = candidate
                break
        except (OSError, ValueError, AttributeError):
            continue
    force_terminal = bool(getattr(stream, "isatty", lambda: False)())
    console = Console(
        file=stream,
        force_terminal=force_terminal,
        color_system=color_system if force_terminal else None,
        width=cols,
        highlight=False,
    )
    console.print(renderable, end="")
    try:
        stream.flush()
    except Exception:
        pass


def _write_kitty_fullscreen(
    fd: int, path: Path, cols: int, rows: int, box: tuple[int, int]
) -> None:
    box_cols, box_rows = box
    left = max(1, (cols - box_cols) // 2 + 1)
    top = max(1, (rows - box_rows) // 2 + 1)
    os.write(fd, f"\x1b[{top};{left}H".encode("ascii"))
    encoded = base64.b64encode(_encode_png_bytes(path)).decode("ascii")
    chunks = [encoded[i : i + 4000] for i in range(0, len(encoded), 4000)]
    for idx, chunk in enumerate(chunks):
        more = 1 if idx < len(chunks) - 1 else 0
        if idx == 0:
            header = (
                f"\x1b_Ga=T,f=100,t=d,q=2,c={box_cols},r={box_rows},m={more};"
            )
        else:
            header = f"\x1b_Gm={more};"
        _graphics_write(fd, (header + chunk + "\x1b\\").encode("ascii"))


def _write_iterm_fullscreen(
    fd: int, path: Path, cols: int, rows: int, box: tuple[int, int]
) -> None:
    box_cols, box_rows = box
    data = _iterm_image_bytes(path)
    payload = base64.b64encode(data).decode("ascii")
    line = (
        f"\x1b]1337;File=inline=1;preserveAspectRatio=1;size={len(data)};"
        f"width={box_cols};height={box_rows}:{payload}\x07"
    )
    _graphics_write(fd, line.encode("ascii"))


def _write_sixel_fullscreen(
    fd: int, path: Path, cols: int, rows: int, box: tuple[int, int]
) -> None:
    rgb = _load_rgb(path)
    src_w, src_h = rgb.size
    # Approximate cell pixel geometry: 8x16 px. Fit the image into the box.
    max_w = max(1, box[0] * 8)
    max_h = max(1, box[1] * 16)
    scale = min(max_w / src_w, max_h / src_h)
    target = (max(1, int(src_w * scale)), max(1, int(src_h * scale)))
    resized = rgb.resize(target)
    seq = _encode_sixel(resized)
    left = max(0, (cols - box[0]) // 2)
    top = max(0, (rows - box[1]) // 2)
    os.write(fd, f"\x1b[{top + 1};{left + 1}H".encode("ascii"))
    _graphics_write(fd, seq)


def _wait_for_viewer_key(fd_in: int) -> None:
    """Block until the user presses a key, ignoring terminal query replies."""
    while True:
        ready, _, _ = select.select([fd_in], [], [], None)
        if not ready:
            continue
        try:
            first = os.read(fd_in, 1)
        except (OSError, BlockingIOError):
            return
        if not first:
            return
        if first != b"\x1b":
            return
        # ESC: either a key press or the start of an escape reply/sequence.
        extra_ready, _, _ = select.select([fd_in], [], [], 0.03)
        if not extra_ready:
            return
        try:
            rest = os.read(fd_in, 64)
        except (OSError, BlockingIOError):
            return
        if not rest:
            return
        # Terminal-generated replies (CPR, DA1, kitty graphics, OSC, XTVERSION)
        # are not user key presses; keep waiting.  An arrow key (ESC [ A...)
        # still closes the viewer.
        if (
            rest[:1] in (b"?", b"G", b"]", b"P", b">")
            or rest[:1].isdigit()
            or re.match(rb"\[[0-9;]*[Rc$y]", rest)
        ):
            continue
        return


def _run_image_viewer(
    image: dict[str, Any],
    *,
    fd_in: int | None = None,
    fd_out: int | None = None,
    protocol: str | None = None,
) -> str | None:
    """Display one image full-screen using the best terminal graphics protocol."""
    raw_path = image.get("path") if isinstance(image, dict) else None
    if not raw_path:
        return None
    path = Path(str(raw_path)).expanduser()
    if not path.is_file():
        return None
    if fd_in is None or fd_out is None:
        fds = _termios_inputs()
        if fds is None:
            return None
        fd_in, fd_out, _in_stream, _out_stream = fds
    if protocol is None:
        protocol = detect_image_protocol()
        if protocol == "halfblock":
            # Terminals often leave TERM=xterm even when they implement Sixel.
            # Probe on demand (only when the TUI is suspended / no other
            # component is reading stdin) before falling back to blocks.
            detected = ensure_image_protocol_probed()
            if detected:
                protocol = detect_image_protocol()
    if protocol == "halfblock":
        # Half-block rendering lives in the inline transcript / Textual modal
        # viewer; there is no reason to take over the terminal for it.
        return None
    try:
        from PIL import Image

        with Image.open(path) as opened:
            _check_input_limits(opened, path)
            img_w, img_h = opened.size
    except Exception:
        return None
    try:
        cols, term_rows = shutil.get_terminal_size((100, 30))
        cols = max(20, cols)
        term_rows = max(8, term_rows)
        rows = max(4, term_rows - 1)
        box = _fit_cells(img_w, img_h, cols, rows)
        os.write(fd_out, b"\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l")
        try:
            if protocol == "kitty":
                _write_kitty_fullscreen(fd_out, path, cols, rows, box)
            elif protocol == "iterm2":
                _write_iterm_fullscreen(fd_out, path, cols, rows, box)
            elif protocol == "sixel":
                _write_sixel_fullscreen(fd_out, path, cols, rows, box)
            else:
                _write_halfblock_fullscreen(fd_out, path, cols, rows)
            mode = (
                "原图直出（未做转换）"
                if protocol in ("kitty", "iterm2")
                else "Sixel 渲染"
                if protocol == "sixel"
                else "真彩色半块渲染"
            )
            prompt = (
                f" {path.name} · {protocol} · {mode} · "
                "按任意键返回 BioA "
            )
            prompt = prompt[:cols]
            os.write(
                fd_out,
                f"\x1b[{term_rows};1H\x1b[7m{prompt:<{cols}}\x1b[0m".encode(
                    "utf-8"
                ),
            )
            old = termios.tcgetattr(fd_in)
            try:
                tty.setcbreak(fd_in)
                try:
                    termios.tcflush(fd_in, termios.TCIFLUSH)
                except termios.error:
                    pass
                _wait_for_viewer_key(fd_in)
            finally:
                termios.tcsetattr(fd_in, termios.TCSADRAIN, old)
        finally:
            os.write(fd_out, b"\x1b[?25h\x1b[?1049l")
    except Exception:
        try:
            os.write(fd_out, b"\x1b[?25h\x1b[?1049l")
        except Exception:
            pass
        return None
    return protocol


class ImageViewerUnavailable(RuntimeError):
    """Raised when the active TUI driver cannot safely yield the terminal."""


@contextlib.contextmanager
def external_terminal_session(app: Any) -> Iterator[None]:
    """Temporarily hand terminal control to an external full-screen viewer.

    Textual's default inline driver (LinuxInlineDriver) reports
    ``can_suspend == False`` even though it already implements
    ``stop_application_mode``/``start_application_mode``.  In inline mode
    ``app.suspend()`` therefore raised and the old code fell back to drawing
    the viewer *on top of the still-running TUI*, which corrupted/overwrote
    the image.  Here we explicitly stop the inline driver (input thread,
    mouse capture, raw mode) before drawing and restart it afterwards.
    """
    driver = getattr(app, "_driver", None)
    if driver is None:
        # Non-TUI contexts (unit tests / already suspended) may call directly.
        yield
        return
    try:
        can_suspend = bool(getattr(driver, "can_suspend", False))
    except Exception:
        can_suspend = False
    if can_suspend:
        with app.suspend():
            yield
        return
    if bool(getattr(driver, "is_inline", False)):
        stop = getattr(driver, "stop_application_mode", None)
        start = getattr(driver, "start_application_mode", None)
        if callable(stop) and callable(start):
            stop()
            try:
                yield
            finally:
                started = False
                try:
                    start()
                    started = True
                finally:
                    refresh = getattr(app, "refresh", None)
                    if callable(refresh):
                        try:
                            refresh(repaint=True, layout=True)
                        except TypeError:
                            try:
                                refresh()
                            except Exception:
                                pass
                        except Exception:
                            pass
                    screen = getattr(app, "screen", None)
                    if screen is not None:
                        refresh_screen = getattr(screen, "refresh", None)
                        if callable(refresh_screen):
                            try:
                                refresh_screen(repaint=True, layout=True)
                            except Exception:
                                pass
            return
    raise ImageViewerUnavailable(
        "当前 TUI 驱动不支持安全地暂停终端（无法显示全屏原图）"
    )


def _driver_terminal_fds(app: Any) -> tuple[int, int] | None:
    """Return the TUI driver's (input, output) tty fds, if usable."""
    driver = getattr(app, "_driver", None)
    if driver is None:
        return None
    try:
        fd_in = int(driver.fileno)
        if not os.isatty(fd_in):
            return None
    except Exception:
        return None
    stream = getattr(driver, "_file", None)
    candidates = [stream, sys.__stdout__, sys.__stderr__]
    for candidate in candidates:
        try:
            fd_out = int(candidate.fileno())
        except Exception:
            continue
        if os.isatty(fd_out):
            return fd_in, fd_out
    return None


def show_image_viewer(app: Any, image: dict[str, Any]) -> str | None:
    """Show a full-screen image using the best protocol the terminal supports.

    Returns the protocol that displayed the image, or ``None`` when the viewer
    could not be shown (the caller should fall back to an in-TUI viewer).
    Never draws while the TUI still owns the terminal.
    """
    try:
        fds = _driver_terminal_fds(app)
        with external_terminal_session(app):
            return _run_image_viewer(
                image,
                fd_in=fds[0] if fds else None,
                fd_out=fds[1] if fds else None,
            )
    except ImageViewerUnavailable as exc:
        logger.debug("image viewer unavailable: %s", exc)
    except Exception:
        logger.debug("fullscreen image viewer failed", exc_info=True)
    return None


def show_image_viewer_terminal(image: dict[str, Any]) -> str | None:
    """Full-screen image viewer for the non-Textual classic shell mode."""
    return _run_image_viewer(image)
