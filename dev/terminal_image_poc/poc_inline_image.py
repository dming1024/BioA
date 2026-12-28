"""Standalone PoC: native inline image widget vs Textual compositor.

Usage::

    .venv/bin/python dev/terminal_image_poc/poc_inline_image.py --selftest
    .venv/bin/python dev/terminal_image_poc/poc_inline_image.py --show

``--show`` opens a scrollable Textual screen containing half-block previews
(safe Path B preview) and, when ``--native`` is passed, sends a raw Kitty
graphics escape after mount to demonstrate why direct terminal escape writes
from inside the Textual compositor are not safe without protocol-aware
lifecycle management (positioning/cleanup/residue).

This PoC intentionally does NOT add a runtime dependency on third-party image
widget packages; see README.md for the evaluation outcome.
"""

from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rich.text import Text  # noqa: E402

from bioa.ui.markdown_stream import render_streaming_markdown  # noqa: E402
from bioa.ui.terminal_image import (  # noqa: E402
    detect_image_protocol,
    image_metadata,
    render_cached_preview,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def selftest() -> int:
    fixtures = sorted(FIXTURES.glob("*.png"))
    assert fixtures, "fixtures missing"
    for path in fixtures:
        meta = image_metadata(path)
        assert meta["pixel_width"] and meta["pixel_height"], meta
        renderable, cached_meta = render_cached_preview(
            {"path": str(path)},
            width=40,
            max_height=12,
            protocol="halfblock",
        )
        assert "▀" in renderable.plain
        assert cached_meta["format"] == "PNG"
        print(
            f"{path.name}: {meta['pixel_width']}x{meta['pixel_height']} "
            f"{meta['size_bytes']} bytes protocol={detect_image_protocol()}"
        )
    print("PoC self-test OK (half-block fallback + metadata + cache)")
    return 0


def show(native: bool = False) -> int:
    from textual.app import App, ComposeResult
    from textual.containers import VerticalScroll
    from textual.widgets import Static

    class Preview(Static):
        def __init__(self, path: Path) -> None:
            self.path = path
            super().__init__(Text(f"Loading {path.name}…"))

        def on_mount(self) -> None:
            self.call_after_refresh(self._load)

        def _load(self) -> None:
            renderable, meta = render_cached_preview(
                {"path": str(self.path)}, width=60, max_height=16
            )
            caption = (
                f"🖼 {self.path.name} · {meta.get('pixel_width')}×"
                f"{meta.get('pixel_height')} · {meta.get('size_bytes')} bytes"
            )
            content = renderable.copy()
            content.append("\n")
            content.append_text(Text(caption))
            self.update(content)

    class PocApp(App):
        CSS = "Screen { background: #141413; } VerticalScroll { padding: 1 2; } Preview { height: auto; margin-bottom: 1; }"

        def compose(self) -> ComposeResult:
            with VerticalScroll():
                for path in sorted(FIXTURES.glob("*.png")):
                    yield Preview(path)

        def on_mount(self) -> None:
            if native and detect_image_protocol() == "kitty":
                path = FIXTURES / "sample_volcano.png"
                payload = base64.b64encode(path.read_bytes()).decode("ascii")
                # Experimental only: writing directly to the terminal while
                # Textual owns the compositor demonstrates positioning and
                # cleanup problems; do not use this pattern in BioA.
                try:
                    os.write(
                        sys.__stdout__.fileno(),
                        f"\x1b_Ga=T,f=100,t=d,q=2,c=40,r=12;{payload}\x1b\\".encode(
                            "ascii"
                        ),
                    )
                except OSError:
                    pass

    PocApp().run()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--native", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.show:
        return show(native=args.native)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
