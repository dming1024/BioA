"""Feasibility spike: native inline images inside a Textual transcript.

Goal
----
BioA's ``TerminalImage`` widget currently shows images as half-block art in the
conversation and relies on ``/view`` for full-resolution native display.  For
iterative visualization work ("make the points bigger", "change palette") the
user needs to see the *real* PNG inline, every turn, without leaving the TUI.

This spike prototypes a dependency-free Kitty Terminal Graphics Protocol
(TGP) inline widget that behaves like ordinary text inside Textual's
compositor:

* The image lives in the terminal *via Unicode placeholders*: every cell of
  the widget renders ``U+10EEEE`` + row/column diacritics + an image-id
  diacritic, with the foreground colour encoding the low 24 bits of the image
  id.  Because the placeholder cells are part of Textual's cell grid, the
  compositor's diffing, scrolling, cropping and resize logic apply unchanged —
  the image scrolls with the transcript and is clipped at the viewport edge.
* The PNG payload and the virtual placement (``a=p,...,U=1``) are written to
  Textual's driver output queue (not raw stdout) during render, so they are
  ordered before the frame that references them.  Previously v0.2.1 rejected
  inline native images because raw ``os.write(stdout, ...)`` races with
  Textual's diff refreshes; the placeholder + driver-queue approach avoids
  that race.
* ``set_image()`` supports in-place updates (new file, or a figure rewritten
  by BioA's presentation-only re-render); old image ids are freed with
  ``a=d,I=<id>``.  The same cleanup runs on unmount.

Usage
-----
    .venv/bin/python dev/terminal_image_poc/native_inline_spike.py --selftest
    .venv/bin/python dev/terminal_image_poc/native_inline_spike.py --pty-selftest
    .venv/bin/python dev/terminal_image_poc/native_inline_spike.py --show

``--show`` needs a Kitty-compatible terminal (Kitty, WezTerm, Ghostty,
Konsole, ...).  Set ``BIOA_IMAGE_PROTOCOL=kitty`` to force the spike in a
terminal that does not advertise the protocol (for manual experiments only).

This file is a spike and is not imported by BioA.  See
``dev/terminal_image_poc/NATIVE_INLINE_SPIKE.md`` for findings.
"""

from __future__ import annotations

import argparse
import base64
import io
import itertools
import os
import random
import sys
import threading
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rich.measure import Measurement  # noqa: E402
from rich.segment import Segment  # noqa: E402
from rich.style import Style  # noqa: E402
from rich.text import Text  # noqa: E402

from bioa.ui.terminal_image import _fit_cells, detect_image_protocol  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"

_PLACEHOLDER = 0x10EEEE
_TGP_START = "\x1b_G"
_TGP_END = "\x1b\\"

# Combining diacritics used by Kitty's Unicode placeholder specification to
# encode row/column indices and the high byte of the image id (Unicode data
# from the Kitty graphics protocol specification, 297 entries).
_DIACRITICS: tuple[int, ...] = (
    0x00305, 0x0030d, 0x0030e, 0x00310, 0x00312, 0x0033d, 0x0033e, 0x0033f, 0x00346, 0x0034a, 0x0034b, 0x0034c, 0x00350, 0x00351, 0x00352, 0x00357,
    0x0035b, 0x00363, 0x00364, 0x00365, 0x00366, 0x00367, 0x00368, 0x00369, 0x0036a, 0x0036b, 0x0036c, 0x0036d, 0x0036e, 0x0036f, 0x00483, 0x00484,
    0x00485, 0x00486, 0x00487, 0x00592, 0x00593, 0x00594, 0x00595, 0x00597, 0x00598, 0x00599, 0x0059c, 0x0059d, 0x0059e, 0x0059f, 0x005a0, 0x005a1,
    0x005a8, 0x005a9, 0x005ab, 0x005ac, 0x005af, 0x005c4, 0x00610, 0x00611, 0x00612, 0x00613, 0x00614, 0x00615, 0x00616, 0x00617, 0x00657, 0x00658,
    0x00659, 0x0065a, 0x0065b, 0x0065d, 0x0065e, 0x006d6, 0x006d7, 0x006d8, 0x006d9, 0x006da, 0x006db, 0x006dc, 0x006df, 0x006e0, 0x006e1, 0x006e2,
    0x006e4, 0x006e7, 0x006e8, 0x006eb, 0x006ec, 0x00730, 0x00732, 0x00733, 0x00735, 0x00736, 0x0073a, 0x0073d, 0x0073f, 0x00740, 0x00741, 0x00743,
    0x00745, 0x00747, 0x00749, 0x0074a, 0x007eb, 0x007ec, 0x007ed, 0x007ee, 0x007ef, 0x007f0, 0x007f1, 0x007f3, 0x00816, 0x00817, 0x00818, 0x00819,
    0x0081b, 0x0081c, 0x0081d, 0x0081e, 0x0081f, 0x00820, 0x00821, 0x00822, 0x00823, 0x00825, 0x00826, 0x00827, 0x00829, 0x0082a, 0x0082b, 0x0082c,
    0x0082d, 0x00951, 0x00953, 0x00954, 0x00f82, 0x00f83, 0x00f86, 0x00f87, 0x0135d, 0x0135e, 0x0135f, 0x017dd, 0x0193a, 0x01a17, 0x01a75, 0x01a76,
    0x01a77, 0x01a78, 0x01a79, 0x01a7a, 0x01a7b, 0x01a7c, 0x01b6b, 0x01b6d, 0x01b6e, 0x01b6f, 0x01b70, 0x01b71, 0x01b72, 0x01b73, 0x01cd0, 0x01cd1,
    0x01cd2, 0x01cda, 0x01cdb, 0x01ce0, 0x01dc0, 0x01dc1, 0x01dc3, 0x01dc4, 0x01dc5, 0x01dc6, 0x01dc7, 0x01dc8, 0x01dc9, 0x01dcb, 0x01dcc, 0x01dd1,
    0x01dd2, 0x01dd3, 0x01dd4, 0x01dd5, 0x01dd6, 0x01dd7, 0x01dd8, 0x01dd9, 0x01dda, 0x01ddb, 0x01ddc, 0x01ddd, 0x01dde, 0x01ddf, 0x01de0, 0x01de1,
    0x01de2, 0x01de3, 0x01de4, 0x01de5, 0x01de6, 0x01dfe, 0x020d0, 0x020d1, 0x020d4, 0x020d5, 0x020d6, 0x020d7, 0x020db, 0x020dc, 0x020e1, 0x020e7,
    0x020e9, 0x020f0, 0x02cef, 0x02cf0, 0x02cf1, 0x02de0, 0x02de1, 0x02de2, 0x02de3, 0x02de4, 0x02de5, 0x02de6, 0x02de7, 0x02de8, 0x02de9, 0x02dea,
    0x02deb, 0x02dec, 0x02ded, 0x02dee, 0x02def, 0x02df0, 0x02df1, 0x02df2, 0x02df3, 0x02df4, 0x02df5, 0x02df6, 0x02df7, 0x02df8, 0x02df9, 0x02dfa,
    0x02dfb, 0x02dfc, 0x02dfd, 0x02dfe, 0x02dff, 0x0a66f, 0x0a67c, 0x0a67d, 0x0a6f0, 0x0a6f1, 0x0a8e0, 0x0a8e1, 0x0a8e2, 0x0a8e3, 0x0a8e4, 0x0a8e5,
    0x0a8e6, 0x0a8e7, 0x0a8e8, 0x0a8e9, 0x0a8ea, 0x0a8eb, 0x0a8ec, 0x0a8ed, 0x0a8ee, 0x0a8ef, 0x0a8f0, 0x0a8f1, 0x0aab0, 0x0aab2, 0x0aab3, 0x0aab7,
    0x0aab8, 0x0aabe, 0x0aabf, 0x0aac1, 0x0fe20, 0x0fe21, 0x0fe22, 0x0fe23, 0x0fe24, 0x0fe25, 0x0fe26, 0x10a0f, 0x10a38, 0x1d185, 0x1d186, 0x1d187,
    0x1d188, 0x1d189, 0x1d1aa, 0x1d1ab, 0x1d1ac, 0x1d1ad, 0x1d242, 0x1d243, 0x1d244,
)

# Randomised start to avoid colliding with ids left behind by other programs
# in the same terminal session; ids are 32-bit.
_ID_COUNTER = itertools.count(random.randint(1, 2**31))


def _new_image_id() -> int:
    value = next(_ID_COUNTER) & 0xFFFFFFFF
    return value or 1


def _tmux_wrap(sequence: str) -> str:
    """Wrap a graphics escape for tmux passthrough (doubled ESC)."""
    if os.environ.get("TMUX"):
        return "\x1bPtmux;" + sequence.replace("\x1b", "\x1b\x1b") + "\x1b\\"
    return sequence


def tgp_transfer_sequences(image_id: int, png_bytes: bytes) -> list[str]:
    """Return Kitty TGP escape sequences that upload a PNG under ``image_id``."""
    payload = base64.b64encode(png_bytes).decode("ascii")
    sequences: list[str] = []
    offset = 0
    while offset < len(payload):
        chunk = payload[offset : offset + 4096]
        offset += 4096
        more = 1 if offset < len(payload) else 0
        sequences.append(
            _tmux_wrap(
                f"{_TGP_START}i={image_id},m={more},f=100,q=2;{chunk}{_TGP_END}"
            )
        )
    return sequences


def tgp_placement_sequence(image_id: int, cols: int, rows: int) -> str:
    """Return the Unicode-placeholder virtual placement for ``image_id``."""
    return _tmux_wrap(
        f"{_TGP_START}a=p,i={image_id},c={cols},r={rows},U=1,q=2{_TGP_END}"
    )


def tgp_delete_sequence(image_id: int) -> str:
    """Return the delete command freeing image data and placements."""
    return _tmux_wrap(f"{_TGP_START}a=d,I={image_id},q=2{_TGP_END}")


def tgp_send_sequences(image_id: int, png_bytes: bytes, cols: int, rows: int) -> list[str]:
    return [
        *tgp_transfer_sequences(image_id, png_bytes),
        tgp_placement_sequence(image_id, cols, rows),
    ]


def placeholder_lines(image_id: int, cols: int, rows: int) -> list[str]:
    """Build the placeholder cell rows for a ``cols`` × ``rows`` grid."""
    if cols <= 0 or rows <= 0:
        return []
    if cols > len(_DIACRITICS) or rows > len(_DIACRITICS):
        raise ValueError(
            f"image grid {cols}x{rows} exceeds the {len(_DIACRITICS)} placeholder diacritics"
        )
    id_diacritic = chr(_DIACRITICS[(image_id >> 24) & 0xFF])
    col_diacritics = [chr(_DIACRITICS[c]) for c in range(cols)]
    row_diacritics = [chr(_DIACRITICS[r]) for r in range(rows)]
    base = chr(_PLACEHOLDER)
    return [
        "".join(base + row_diacritics[r] + col_diacritics[c] + id_diacritic for c in range(cols))
        for r in range(rows)
    ]


def placeholder_style(image_id: int) -> Style:
    r = (image_id >> 16) & 0xFF
    g = (image_id >> 8) & 0xFF
    b = image_id & 0xFF
    return Style(color=f"rgb({r},{g},{b})")


class _PlaceholderRenderable:
    """Rich renderable emitting placeholder cells for a TGP image."""

    def __init__(self, image_id: int, cols: int, rows: int) -> None:
        self._image_id = image_id
        self._cols = cols
        self._rows = rows

    def __rich_console__(self, console: Any, options: Any):
        style = placeholder_style(self._image_id)
        for line in placeholder_lines(self._image_id, self._cols, self._rows):
            yield Segment(line + "\n", style=style)

    def __rich_measure__(self, console: Any, options: Any) -> Measurement:
        return Measurement(self._cols, self._cols)


def _png_bytes(path: Path) -> bytes:
    if path.suffix.lower() == ".png":
        return path.read_bytes()
    from PIL import Image

    with Image.open(path) as opened:
        opened.load()
        rgba = opened.convert("RGBA")
        buf = io.BytesIO()
        rgba.save(buf, format="PNG")
        return buf.getvalue()


def _pixel_size(path: Path) -> tuple[int, int]:
    from PIL import Image

    with Image.open(path) as opened:
        return opened.size


class NativeInlineImage:
    """Held-out factory placeholder so static imports stay lazy."""

    # Replaced below with the real Textual Widget subclass.  Keeping the
    # Textual import out of module import time lets ``--selftest`` run without
    # importing the UI stack first.
    def __new__(cls, *args: Any, **kwargs: Any):  # pragma: no cover - real class below
        return _build_widget_class()(*args, **kwargs)


_WIDGET_CLASS: type | None = None


def _build_widget_class() -> type:
    global _WIDGET_CLASS, NativeInlineImage
    if _WIDGET_CLASS is not None:
        return _WIDGET_CLASS

    from textual import events
    from textual.widget import Widget

    class _NativeInlineImage(Widget):
        """Inline image widget using Kitty TGP Unicode placeholders.

        Roughly 200 lines, no new dependency.  Decoding and file IO happen on a
        worker thread; protocol escapes are emitted through the Textual
        driver's write queue at render time so they are ordered before the
        frame that paints the placeholder cells.
        """

        DEFAULT_CSS = """
        _NativeInlineImage {
            width: auto;
            height: auto;
        }
        """

        def __init__(
            self,
            image: dict[str, Any] | str | Path,
            *,
            protocol: str | None = None,
            width: int = 60,
            max_height: int = 24,
            **kwargs: Any,
        ) -> None:
            super().__init__(**kwargs)
            self._image = image if isinstance(image, dict) else {"path": str(image)}
            self._protocol = protocol or detect_image_protocol()
            requested_width = self._image.get("width") or width
            requested_max_height = self._image.get("max_height") or max_height
            self._requested_width = max(8, int(requested_width))
            self._requested_max_height = max(4, int(requested_max_height))
            self._meta: dict[str, Any] = {}
            self._png: bytes | None = None
            self._stat_key: tuple[int, int] | None = None
            self._cols = self._requested_width
            self._rows = 4
            self._active_id: int | None = None
            self._sent_key: tuple[Any, ...] | None = None
            self._token = 0
            self._error: str | None = None
            self.styles.width = self._cols
            self.styles.height = self._rows
            self.styles.max_width = self._cols
            self.styles.max_height = self._rows

        # ------------------------------------------------------------- state
        @property
        def image_path(self) -> Path:
            return Path(str(self._image.get("path") or "")).expanduser()

        @property
        def active_image_id(self) -> int | None:
            return self._active_id

        @property
        def grid(self) -> tuple[int, int]:
            return self._cols, self._rows

        def on_mount(self) -> None:
            self._start_load()

        def on_unmount(self) -> None:
            self._release_active()

        def on_click(self, event: events.Click) -> None:
            opener = getattr(self.app, "_open_terminal_image", None)
            if callable(opener):
                try:
                    opener(self._image)
                    event.stop()
                except Exception:
                    pass

        def set_image(self, image: dict[str, Any] | str | Path) -> None:
            """Replace the image in place (models iterative style updates)."""
            self._release_active()
            self._image = image if isinstance(image, dict) else {"path": str(image)}
            self._meta = {}
            self._png = None
            self._stat_key = None
            self._error = None
            self._start_load()

        def _start_load(self) -> None:
            self._token += 1
            token = self._token
            path = self.image_path
            try:
                self.run_worker(
                    lambda: self._load_worker(token, path),
                    thread=True,
                    exclusive=True,
                    group="native-inline-image",
                    exit_on_error=False,
                )
            except Exception:
                # Not mounted/attached yet: load synchronously as a fallback
                # for direct construction outside a running app.
                self._load_worker(token, path, direct=True)
            self.refresh(layout=True)

        def _load_worker(self, token: int, path: Path, *, direct: bool = False) -> None:
            try:
                if not path.is_file():
                    raise FileNotFoundError(str(path))
                stat = path.stat()
                px_w, px_h = _pixel_size(path)
                png = _png_bytes(path)
                result = (token, (stat.st_mtime_ns, stat.st_size), (px_w, px_h), png, None)
            except Exception as exc:  # noqa: BLE001 - spike reports errors inline
                result = (token, None, None, None, str(exc))
            if direct:
                self._apply_load(*result)
                return
            try:
                self.app.call_from_thread(self._apply_load, *result)
            except Exception:
                pass

        def _apply_load(
            self,
            token: int,
            stat_key: tuple[int, int] | None,
            pixel_size: tuple[int, int] | None,
            png: bytes | None,
            error: str | None,
        ) -> None:
            if token != self._token or not getattr(self, "is_mounted", False):
                return
            if error or png is None or pixel_size is None:
                self._error = error or "无法读取图片"
                self._cols, self._rows = 8, 1
            else:
                px_w, px_h = pixel_size
                cols, rows = _fit_cells(
                    px_w, px_h, self._requested_width, self._requested_max_height
                )
                self._cols, self._rows = cols, rows
                self._png = png
                self._stat_key = stat_key
                self._meta = {
                    "pixel_width": px_w,
                    "pixel_height": px_h,
                    "size_bytes": stat_key[1] if stat_key else len(png),
                }
                self._error = None
            self.styles.width = self._cols
            self.styles.height = self._rows
            self.styles.max_width = self._cols
            self.styles.max_height = self._rows
            self.refresh(layout=True)

        # ----------------------------------------------------------- protocol
        def _emit(self, sequence: str) -> None:
            sink: Callable[[str], None] | None = getattr(
                self.app, "_native_image_sink", None
            )
            if callable(sink):
                sink(sequence)
                return
            driver = getattr(self.app, "_driver", None)
            write = getattr(driver, "write", None)
            if callable(write):
                try:
                    write(sequence)
                    return
                except Exception:
                    pass
            try:
                sys.__stdout__.write(sequence)
                sys.__stdout__.flush()
            except Exception:
                pass

        def _release_active(self) -> None:
            image_id = self._active_id
            if image_id is None:
                return
            self._active_id = None
            self._sent_key = None
            try:
                self._emit(tgp_delete_sequence(image_id))
            except Exception:
                pass

        def _ensure_sent(self) -> None:
            if self._png is None or self._cols <= 0 or self._rows <= 0:
                return
            key = (self._stat_key, self._cols, self._rows)
            if key == self._sent_key and self._active_id is not None:
                return
            if self._active_id is not None:
                # Grid or image changed: free the previous placement first.
                self._release_active()
            image_id = _new_image_id()
            for sequence in tgp_send_sequences(
                image_id, self._png, self._cols, self._rows
            ):
                self._emit(sequence)
            self._active_id = image_id
            self._sent_key = key

        # ------------------------------------------------------------ render
        def render(self) -> Any:
            if self._error:
                return Text(f"🖼 无法显示图片：{self._error}", style="#E06C75")
            if self._png is None:
                return Text("🖼 正在加载图片…", style="#8A8782")
            if self._protocol != "kitty":
                return Text(
                    f"🖼 原生内嵌需要 Kitty 协议（当前：{self._protocol}），请使用半块回退",
                    style="#E5C07B",
                )
            self._ensure_sent()
            assert self._active_id is not None
            return _PlaceholderRenderable(self._active_id, self._cols, self._rows)

        def get_content_width(self, container: Any, viewport: Any) -> int:
            return max(1, self._cols)

        def get_content_height(self, container: Any, viewport: Any, width: int) -> int:
            return max(1, self._rows)

    _NativeInlineImage.__name__ = "NativeInlineImage"
    _NativeInlineImage.__qualname__ = "NativeInlineImage"
    _WIDGET_CLASS = _NativeInlineImage
    NativeInlineImage = _NativeInlineImage  # type: ignore[assignment,misc]
    return _WIDGET_CLASS


# ---------------------------------------------------------------------------
# Headless self-test
# ---------------------------------------------------------------------------


def selftest() -> int:
    fixture = FIXTURES / "sample_volcano.png"
    png = fixture.read_bytes()
    image_id = 0x12ABCDEF
    cols, rows = 40, 12

    # 1. Protocol sequences: chunks reassemble to the exact original PNG;
    #    placement uses Unicode virtual placement; delete frees by id.
    sequences = tgp_send_sequences(image_id, png, cols, rows)
    assert all(seq.startswith("\x1b_G") and seq.endswith("\x1b\\") for seq in sequences)
    b64_parts: list[str] = []
    for seq in sequences[:-1]:
        header, payload = seq[3:-2].split(";", 1)
        assert f"i={image_id}" in header and "f=100" in header and "q=2" in header
        b64_parts.append(payload)
    assert base64.b64decode("".join(b64_parts)) == png
    assert sequences[-1] == tgp_placement_sequence(image_id, cols, rows)
    assert "a=p" in sequences[-1] and "U=1" in sequences[-1]
    assert f"c={cols}" in sequences[-1] and f"r={rows}" in sequences[-1]
    delete_seq = tgp_delete_sequence(image_id)
    assert f"a=d,I={image_id}" in delete_seq

    # 2. Placeholder glyphs: exact grid, row/col diacritics, style colour id.
    lines = placeholder_lines(image_id, cols, rows)
    assert len(lines) == rows
    assert all(len(line) == cols * 4 for line in lines)
    first = lines[0]
    assert ord(first[0]) == _PLACEHOLDER
    assert ord(first[1]) == _DIACRITICS[0]
    assert ord(first[2]) == _DIACRITICS[0]
    assert ord(first[3]) == _DIACRITICS[(image_id >> 24) & 0xFF]
    style = placeholder_style(image_id)
    assert style.color is not None and style.color.triplet == (
        (image_id >> 16) & 0xFF,
        (image_id >> 8) & 0xFF,
        image_id & 0xFF,
    )
    # Large grids beyond the diacritic table fail loudly rather than silently.
    try:
        placeholder_lines(image_id, 500, 1)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError for oversized grid")

    # 3. tmux passthrough wrapper.
    old_tmux = os.environ.get("TMUX")
    os.environ["TMUX"] = "/tmp/tmux-1,1,0"
    try:
        wrapped = tgp_delete_sequence(image_id)
        assert wrapped.startswith("\x1bPtmux;") and "\x1b\x1b_G" in wrapped
    finally:
        if old_tmux is None:
            os.environ.pop("TMUX", None)
        else:
            os.environ["TMUX"] = old_tmux

    # 4. Headless Textual integration: mount, async load, emit, scroll,
    #    in-place update and unmount cleanup.
    import asyncio

    from textual.app import App, ComposeResult
    from textual.containers import VerticalScroll
    from textual.widgets import Static

    Native = _build_widget_class()

    class SpikeApp(App):
        CSS = "VerticalScroll { height: 1fr; }"

        def __init__(self) -> None:
            super().__init__()
            self._native_image_sink = self._records

        def _records(self, sequence: str) -> None:
            self.sink.append(sequence)

        def compose(self) -> ComposeResult:
            with VerticalScroll(id="conv"):
                for i in range(30):
                    yield Static(f"history message {i}")
                yield Native({"path": str(fixture), "width": 40, "max_height": 12}, protocol="kitty", id="img")
                for i in range(30):
                    yield Static(f"later message {i}")

    async def run_headless() -> None:
        app = SpikeApp()
        app.sink: list[str] = []
        async with app.run_test(size=(100, 30)) as pilot:
            widget = app.query_one("#img", Native)
            conv = app.query_one("#conv", VerticalScroll)
            # The image starts below the viewport.  Textual only renders
            # visible widgets, so an offscreen image must not upload anything
            # until scrolled into view.
            await pilot.pause(0.3)
            assert widget.active_image_id is None, "offscreen image should stay lazy"
            conv.scroll_to_widget(widget, animate=False)
            for _ in range(100):
                await pilot.pause(0.02)
                if widget.active_image_id is not None:
                    break
            assert widget.active_image_id is not None, "worker never finished loading"
            image_id = widget.active_image_id
            cols, rows = widget.grid
            assert 8 <= cols <= 40, (cols, rows)
            assert 0 < rows <= 12, (cols, rows)
            joined = "".join(app.sink)
            assert "f=100" in joined and "U=1" in joined and f"i={image_id}" in joined
            # Image upload + placement precede the frame write (same driver queue);
            # in the headless sink we can at least assert relative order.
            upload_pos = next(i for i, s in enumerate(app.sink) if "f=100" in s)
            placement_pos = next(i for i, s in enumerate(app.sink) if "a=p" in s)
            assert upload_pos < placement_pos
            # Renderable yields the exact placeholder grid.
            rendered = widget.render()
            assert isinstance(rendered, _PlaceholderRenderable)
            assert rendered._cols == cols and rendered._rows == rows

            # Scroll image out of view and back: no duplicate transfer/id churn.
            conv.scroll_end(animate=False)
            await pilot.pause()
            conv.scroll_home(animate=False)
            await pilot.pause()
            assert widget.active_image_id == image_id
            conv.scroll_to_widget(widget, animate=False)
            await pilot.pause()

            # In-place update (iterative style adjustment): old id freed, new id sent.
            edited = Path("/tmp/bioa_native_spike_updated.png")
            from PIL import Image

            Image.new("RGB", (640, 320), (220, 120, 40)).save(edited)
            widget.set_image({"path": str(edited), "width": 40, "max_height": 12})
            for _ in range(100):
                await pilot.pause(0.02)
                if widget.active_image_id not in (None, image_id):
                    break
            new_id = widget.active_image_id
            assert new_id is not None and new_id != image_id
            joined = "".join(app.sink)
            assert f"a=d,I={image_id}" in joined
            assert f"i={new_id}" in joined

            # Unmount cleanup frees the active image.
            await widget.remove()
            await pilot.pause()
            assert f"a=d,I={new_id}" in "".join(app.sink)

    asyncio.run(run_headless())
    print("native inline spike selftest OK:")
    print("  - TGP upload/placement/delete sequences verified byte-exact")
    print("  - Unicode placeholder grid + colour id encoding verified")
    print("  - Textual headless: async load, scroll, in-place update, unmount cleanup")
    return 0


# ---------------------------------------------------------------------------
# PTY integration test: real Textual LinuxDriver output
# ---------------------------------------------------------------------------


def _run_pty_demo(script: Path) -> tuple[bytes, int]:
    """Run ``--demo-autoquit`` in a PTY and return captured bytes + exit code."""
    import fcntl
    import pty
    import select
    import struct
    import subprocess
    import termios
    import time

    master, slave = pty.openpty()
    winsize = struct.pack("HHHH", 30, 100, 0, 0)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, winsize)
    env = dict(os.environ)
    env.update(
        {
            "TERM": "xterm-256color",
            "TEXTUAL_COLOR_SYSTEM": "truecolor",
            "BIOA_IMAGE_PROTOCOL": "kitty",
            "COLUMNS": "100",
            "LINES": "30",
        }
    )
    env.pop("TMUX", None)
    proc = subprocess.Popen(
        [sys.executable, str(script), "--demo-autoquit"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
    )
    os.close(slave)
    captured = bytearray()
    deadline = time.time() + 8.0
    while time.time() < deadline:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            captured.extend(chunk)
        if proc.poll() is not None:
            # Drain remaining output.
            while True:
                ready, _, _ = select.select([master], [], [], 0.05)
                if not ready:
                    break
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
            break
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=2)
    os.close(master)
    return bytes(captured), proc.returncode or 0


def pty_selftest() -> int:
    script = Path(__file__).resolve()
    data, code = _run_pty_demo(script)
    placeholder = chr(_PLACEHOLDER).encode("utf-8")
    assert b"\x1b_G" in data, "no Kitty graphics escape emitted"
    assert b"f=100" in data, "no PNG transfer emitted"
    assert b"U=1" in data, "no unicode-placeholder placement emitted"
    assert placeholder in data, "no U+10EEEE placeholder cells emitted"
    assert b"a=d,I=" in data, "image was not freed on exit/unmount"
    upload_at = data.find(b"f=100")
    placement_at = data.find(b"U=1")
    placeholder_at = data.find(placeholder)
    delete_at = data.find(b"a=d,I=")
    assert 0 <= upload_at < placement_at < placeholder_at < delete_at, (
        "escape ordering is wrong: upload must precede placement, which must "
        "precede placeholder cells, and delete must come last"
    )
    print(f"native inline spike PTY selftest OK ({len(data)} bytes captured):")
    print("  - real Textual LinuxDriver emitted TGP upload + U=1 placement")
    print("  - placeholder cells rendered through the compositor")
    print("  - cleanup delete sequence emitted on shutdown")
    return 0


# ---------------------------------------------------------------------------
# Interactive demo
# ---------------------------------------------------------------------------


def _demo_app(autoquit: bool = False):
    from textual.app import App, ComposeResult
    from textual.containers import VerticalScroll
    from textual.widgets import Static

    Native = _build_widget_class()
    fixture = FIXTURES / "sample_volcano.png"
    heatmap = FIXTURES / "sample_heatmap.png"
    workdir = Path("/tmp/bioa_native_spike")
    workdir.mkdir(parents=True, exist_ok=True)

    class DemoApp(App):
        BINDINGS = [
            ("u", "restyle", "样式调整(原地更新)"),
            ("a", "append_image", "追加新图"),
            ("q", "quit_demo", "退出"),
        ]
        CSS = """
        Screen { background: #141413; }
        VerticalScroll { padding: 1 2; }
        .caption { color: #8a8782; height: auto; margin: 0 0 1 0; }
        """

        def __init__(self) -> None:
            super().__init__()
            self._count = 0
            self._style_index = 0

        def compose(self) -> ComposeResult:
            protocol = detect_image_protocol()
            with VerticalScroll(id="conv"):
                yield Static(
                    f"BioA native inline image spike · protocol={protocol} · "
                    "u=样式调整(原地更新) a=追加新图 q=退出",
                    classes="caption",
                )
                yield Native(
                    {"path": str(fixture), "width": 60, "max_height": 20},
                    id="main-image",
                )
                yield Static(
                    "🖼 sample_volcano.png · 模拟可视化结果（按 u 调整配色）",
                    classes="caption",
                    id="main-caption",
                )

        def on_mount(self) -> None:
            if autoquit:
                self.set_timer(0.8, self.action_quit_demo)

        def action_quit_demo(self) -> None:
            self.exit()

        def action_restyle(self) -> None:
            from PIL import Image

            widget = self.query_one("#main-image", Native)
            self._style_index += 1
            path = workdir / f"volcano_style_{self._style_index}.png"
            with Image.open(fixture) as src:
                img = src.convert("RGB")
                r, g, b = img.split()
                img = Image.merge("RGB", (b, r, g))
                img.save(path)
            widget.set_image({"path": str(path), "width": 60, "max_height": 20})
            self.query_one("#main-caption", Static).update(
                f"🖼 样式调整 #{self._style_index}（同一 widget 原地更新）"
            )

        def action_append_image(self) -> None:
            conv = self.query_one("#conv", VerticalScroll)
            self._count += 1
            conv.mount(
                Native(
                    {"path": str(heatmap), "width": 60, "max_height": 20},
                ),
                Static(f"🖼 sample_heatmap.png · 第 {self._count} 轮追加", classes="caption"),
            )
            conv.scroll_end(animate=False)

    return DemoApp()


def show() -> int:
    app = _demo_app()
    app.run()
    return 0


def demo_autoquit() -> int:
    app = _demo_app(autoquit=True)
    app.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--pty-selftest", action="store_true")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--demo-autoquit", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.pty_selftest:
        return pty_selftest()
    if args.show:
        return show()
    if args.demo_autoquit:
        return demo_autoquit()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
