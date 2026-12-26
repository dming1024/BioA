"""Render raster images as truecolor half-block art inside the terminal.

The rendered glyph grid is bounded by a fixed display box (60×24 character
cells by default) so figures always occupy a predictable amount of screen space
in both the Textual TUI and classic CLI, regardless of source resolution.
"""

from __future__ import annotations

import base64
import io
import os
import re
import select
import shutil
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any

from rich.text import Text

DEFAULT_WIDTH = 60
DEFAULT_MAX_HEIGHT = 24
DEFAULT_BACKGROUND = "#141413"
_ERROR = "#E06C75"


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


def render_image_text(
    path: str | Path,
    *,
    width: int = DEFAULT_WIDTH,
    max_height: int = DEFAULT_MAX_HEIGHT,
    background: str = DEFAULT_BACKGROUND,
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
    for row in range(rows):
        if row:
            text.append("\n")
        top_y = row * 2
        bottom_y = min(top_y + 1, rows * 2 - 1)
        for col in range(cols):
            top = pixels[col, top_y]
            bottom = pixels[col, bottom_y]
            text.append(
                "▀",
                style=f"{_hex(top)} on {_hex(bottom)}",
            )
    return text


def image_renderable(
    image: dict[str, Any] | None,
    *,
    width: int | None = None,
    max_height: int | None = None,
) -> Text:
    """Render a backend image descriptor into a Rich renderable."""
    if not isinstance(image, dict):
        return Text("（无图片信息）", style=_ERROR)
    raw_path = image.get("path")
    if not raw_path:
        return Text("（图片路径缺失）", style=_ERROR)
    return render_image_text(
        str(raw_path),
        width=int(width or image.get("width") or DEFAULT_WIDTH),
        max_height=int(max_height or image.get("max_height") or DEFAULT_MAX_HEIGHT),
    )


# ---------------------------------------------------------------------------
# Full-screen image viewer (Kitty / iTerm2 / Sixel / high-res half-block)
# ---------------------------------------------------------------------------

def detect_image_protocol(env: dict[str, str] | None = None) -> str:
    """Pick the best inline graphics protocol for the current terminal."""
    environ = os.environ if env is None else env
    override = (
        environ.get("BIOA_IMAGE_PROTOCOL")
        or environ.get("BIOA_TERMINAL_IMAGE_PROTOCOL")
        or ""
    ).strip().lower()
    aliases = {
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
    if override in aliases:
        return aliases[override]
    detected = (
        environ.get("BIOA_DETECTED_IMAGE_PROTOCOL", "").strip().lower()
    )
    if detected in aliases:
        return aliases[detected]
    term = environ.get("TERM", "").lower()
    term_program = environ.get("TERM_PROGRAM", "").lower()
    lc_terminal = environ.get("LC_TERMINAL", "").lower()
    if (
        environ.get("KITTY_WINDOW_ID")
        or "kitty" in term
        or "ghostty" in term
        or term_program in ("kitty", "ghostty")
    ):
        return "kitty"
    if (
        term_program in ("iterm.app", "wezterm")
        or lc_terminal in ("iterm2", "wezterm")
        or environ.get("ITERM_SESSION_ID")
    ):
        return "iterm2"
    if "sixel" in term or term_program in ("mlterm",):
        return "sixel"
    return "halfblock"


def probe_image_protocol(timeout: float = 0.35) -> str | None:
    """Ask the terminal for DA1 / Kitty-graphics support before starting TUI."""
    if os.environ.get("BIOA_IMAGE_PROTOCOL") or os.environ.get(
        "BIOA_TERMINAL_IMAGE_PROTOCOL"
    ):
        return None
    try:
        fd_in = sys.__stdin__.fileno()
        fd_out = sys.__stdout__.fileno()
        if not (os.isatty(fd_in) and os.isatty(fd_out)):
            return None
        old = termios.tcgetattr(fd_in)
        tty.setcbreak(fd_in)
        try:
            # DA1 (sixel terminals report parameter 4) + Kitty graphics query.
            os.write(
                fd_out,
                b"\x1b[c\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\",
            )
            data = b""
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
                if re.search(r"\x1b_G[^;\x1b]*;[^;\x1b]*OK", text) and re.search(
                    r"\x1b\[\?[0-9;]*c", text
                ):
                    break
        finally:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, old)
        text = data.decode("utf-8", "replace")
        if re.search(r"\x1b_G[^;\x1b]*;[^;\x1b]*OK", text):
            return "kitty"
        da1 = re.search(r"\x1b\[\?([0-9;]*)c", text)
        if da1 and "4" in da1.group(1).split(";"):
            return "sixel"
    except Exception:
        return None
    return None


def _load_rgb(path: Path):
    from PIL import Image

    with Image.open(path) as opened:
        opened.load()
        rgba = opened.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (20, 20, 19, 255))
        bg.alpha_composite(rgba)
        return bg.convert("RGB")


def _encode_png_bytes(path: Path) -> bytes:
    from PIL import Image

    suffix = path.suffix.lower()
    if suffix in (".png", ".jpg", ".jpeg", ".webp") and path.is_file():
        try:
            return path.read_bytes()
        except OSError:
            pass
    rgb = _load_rgb(path)
    buf = io.BytesIO()
    rgb.save(buf, format="PNG")
    return buf.getvalue()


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
    renderable = render_image_text(
        path, width=max(8, cols), max_height=max(4, rows)
    )
    stream = sys.__stdout__
    console = Console(
        file=stream,
        force_terminal=True,
        color_system=color_system,
        width=cols,
        highlight=False,
    )
    console.print(renderable, end="")
    stream.flush()


def _write_kitty_fullscreen(
    fd: int, path: Path, cols: int, rows: int, box: tuple[int, int]
) -> None:
    box_cols, box_rows = box
    left = max(1, (cols - box_cols) // 2 + 1)
    top = max(1, (rows - box_rows) // 2 + 1)
    os.write(fd, f"\x1b[{top};{left}H".encode("ascii"))
    encoded = base64.b64encode(_encode_png_bytes(path)).decode("ascii")
    chunks = [encoded[i : i + 4096] for i in range(0, len(encoded), 4096)]
    for idx, chunk in enumerate(chunks):
        more = 1 if idx < len(chunks) - 1 else 0
        if idx == 0:
            header = (
                f"\x1b_Ga=T,f=100,t=d,q=2,c={box_cols},r={box_rows},m={more};"
            )
        else:
            header = f"\x1b_Gm={more};"
        os.write(fd, (header + chunk + "\x1b\\").encode("ascii"))


def _write_iterm_fullscreen(
    fd: int, path: Path, cols: int, rows: int, box: tuple[int, int]
) -> None:
    box_cols, box_rows = box
    data = _encode_png_bytes(path)
    payload = base64.b64encode(data).decode("ascii")
    line = (
        f"\x1b]1337;File=inline=1;preserveAspectRatio=1;size={len(data)};"
        f"width={box_cols};height={box_rows}:{payload}\x07"
    )
    os.write(fd, line.encode("ascii"))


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
    os.write(fd, seq)


def _run_image_viewer(image: dict[str, Any]) -> None:
    raw_path = image.get("path") if isinstance(image, dict) else None
    if not raw_path:
        return
    path = Path(str(raw_path)).expanduser()
    if not path.is_file():
        return
    try:
        fd_in = sys.__stdin__.fileno()
        fd_out = sys.__stdout__.fileno()
        if not (os.isatty(fd_in) and os.isatty(fd_out)):
            return
    except (OSError, ValueError):
        return
    protocol = detect_image_protocol()
    try:
        from PIL import Image

        with Image.open(path) as opened:
            img_w, img_h = opened.size
    except Exception:
        return
    try:
        cols, term_rows = shutil.get_terminal_size((100, 30))
        cols = max(20, cols)
        term_rows = max(8, term_rows)
        rows = max(4, term_rows - 1)
        box = _fit_cells(img_w, img_h, cols, rows)
        os.write(
            fd_out,
            b"\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l",
        )
        try:
            if protocol == "kitty":
                _write_kitty_fullscreen(fd_out, path, cols, rows, box)
            elif protocol == "iterm2":
                _write_iterm_fullscreen(fd_out, path, cols, rows, box)
            elif protocol == "sixel":
                _write_sixel_fullscreen(fd_out, path, cols, rows, box)
            else:
                _write_halfblock_fullscreen(fd_out, path, cols, rows)
            prompt = (
                f" {path.name} · {protocol} · 图像已按终端可用空间完整显示 · "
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
                os.read(fd_in, 1)
            finally:
                termios.tcsetattr(fd_in, termios.TCSADRAIN, old)
        finally:
            os.write(fd_out, b"\x1b[?25h\x1b[?1049l")
    except Exception:
        try:
            os.write(fd_out, b"\x1b[?25h\x1b[?1049l")
        except Exception:
            pass


def show_image_viewer(app: Any, image: dict[str, Any]) -> None:
    """Show a full-screen image using the best protocol the terminal supports."""
    try:
        with app.suspend():
            _run_image_viewer(image)
    except Exception:
        _run_image_viewer(image)


def show_image_viewer_terminal(image: dict[str, Any]) -> None:
    """Full-screen image viewer for the non-Textual classic shell mode."""
    _run_image_viewer(image)
