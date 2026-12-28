"""Tests for formatted streaming Markdown, native image viewer and copy UX."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from PIL import Image
from rich.console import Console

from bioa.core.config import Settings
from bioa.services import TurnResult, create_project, init_runtime
from bioa.ui import terminal_image as ti
from bioa.ui.classic import ClassicCLI, print_turn
from bioa.ui.markdown_stream import markdown_to_plain, render_streaming_markdown
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import AssistantMessage, StreamingMessage, UserMessage

ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=str(tmp_path / "bioa_data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(ROOT / "skills"),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _make_png(path: Path, size=(120, 80), color=(10, 80, 160)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def test_streaming_markdown_hides_raw_syntax_and_preserves_text():
    text = "# 标题\n**加粗** 和 `code`\n\n- 项目 *一*\n- 项目二\n> 引用"
    rendered = render_streaming_markdown(text, streaming=True, cursor="▍")
    assert "标题" in rendered.plain and "**" not in rendered.plain
    assert "#" not in rendered.plain and "`" not in rendered.plain
    assert "加粗" in rendered.plain and "code" in rendered.plain
    assert "• 项目 一" in rendered.plain
    assert "▍" in rendered.plain
    finalized = render_streaming_markdown(text, streaming=False)
    assert "▍" not in finalized.plain
    assert markdown_to_plain("**加粗** 和 `code`") == "加粗 和 code"
    # Incomplete streamed markers are hidden instead of flashing raw syntax.
    partial = render_streaming_markdown("**还在加粗", streaming=True)
    assert "**" not in partial.plain and "还在加粗" in partial.plain


def test_streaming_markdown_code_fence_and_table():
    fenced = render_streaming_markdown(
        "before\n```python\nprint(1)\n```\nafter", streaming=False
    )
    assert "```" not in fenced.plain
    assert "print(1)" in fenced.plain
    table = render_streaming_markdown(
        "| gene | logFC |\n|---|---|\n| TP53 | 2.1 |", streaming=False
    )
    assert "TP53" in table.plain and "│" in table.plain
    assert "---" not in table.plain


def test_classic_streaming_prints_formatted_markdown(monkeypatch, tmp_path):
    """Even on a non-TTY console, streamed output is rendered as Markdown."""
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("classic_stream_fmt")
    stream = io.StringIO()
    console = Console(file=stream, width=100, force_terminal=False, color_system=None)
    cli = ClassicCLI(settings=settings, project=project, console=console)
    cli._on_progress({"type": "stream_start", "stream_id": "s1"})
    cli._on_progress(
        {"type": "stream_delta", "stream_id": "s1", "text": "# 结论\n**显著** 基因"}
    )
    # Non-TTY does not spam raw tokens; final rendering happens on turn print.
    assert "**" not in stream.getvalue()
    cli._on_progress({"type": "stream_end", "stream_id": "s1"})
    cli._streamed_text = []
    turn = TurnResult(
        project_id=project.id,
        state="idle",
        intent="question",
        action="message",
        skill=None,
        task_id=None,
        message_type="text",
        assistant="# 结论\n**显著** 基因",
    )
    print_turn(turn, console)
    out = stream.getvalue()
    assert "**" not in out and "# 结论" not in out
    assert "结论" in out and "显著" in out


@pytest.mark.asyncio
async def test_tui_streaming_widget_formats_markdown_live_and_final(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("stream_fmt_ui")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        widget = StreamingMessage()
        app.conversation.add_widget(widget)
        widget.set_text("## 结论\n**显著** 和 `TP53`")
        await pilot.pause(0.2)
        body = widget.query_one(".streaming-body")
        shown = body.content.plain
        assert "##" not in shown and "**" not in shown and "`" not in shown
        assert "结论" in shown and "显著" in shown and "▍" in shown
        await widget.finalize("## 结论\n**显著** 和 `TP53`")
        await pilot.pause(0.2)
        final_body = widget.query_one(".stream-body")
        assert "**" not in final_body.content.plain
        assert "▍" not in final_body.content.plain
        # /copy last copies user-friendly formatted text (no raw markers).
        app._clipboard = ""
        messages = app.conversation.transcript_text()
        assert "结论" in messages and "显著" in messages


@pytest.mark.asyncio
async def test_tui_copy_last_formatted_and_raw(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("copy_fmt_ui")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.conversation.add_widget(
            AssistantMessage("**重点** 和 `x`", kind="text")
        )
        await pilot.pause(0.2)
        app._clipboard = ""
        await app._cmd_copy("last")
        assert "重点" in app.clipboard and "**" not in app.clipboard
        app._clipboard = ""
        await app._cmd_copy("raw")
        assert "**重点**" in app.clipboard


def test_kitty_viewer_sends_original_png_bytes_unchanged(tmp_path, monkeypatch):
    image = _make_png(tmp_path / "orig.png", (80, 60))
    original = image.read_bytes()
    written: list[bytes] = []
    monkeypatch.setattr(ti.os, "write", lambda fd, data: written.append(data))
    ti._write_kitty_fullscreen(1, image, 100, 30, (40, 30))
    joined = b"".join(written)
    assert b"a=T,f=100" in joined
    # Original PNG payload is transmitted byte-for-byte (no resizing/conversion).
    import base64

    payload = base64.b64encode(original)
    assert payload[:64] in joined
    assert b"m=0;" in joined and joined.endswith(b"\x1b\\")
    assert "▀".encode("utf-8") not in joined  # no half-block conversion


def test_iterm_viewer_sends_original_png_bytes_unchanged(tmp_path, monkeypatch):
    image = _make_png(tmp_path / "orig.png", (80, 60))
    original = image.read_bytes()
    written: list[bytes] = []
    monkeypatch.setattr(ti.os, "write", lambda fd, data: written.append(data))
    ti._write_iterm_fullscreen(1, image, 100, 30, (40, 30))
    joined = b"".join(written)
    assert b"\x1b]1337;File=inline=1" in joined
    import base64

    assert base64.b64encode(original) in joined


def test_inline_tui_driver_suspends_before_viewer_and_resumes(tmp_path):
    events: list[str] = []

    class FakeDriver:
        can_suspend = False
        is_inline = True

        def stop_application_mode(self):
            events.append("stop")

        def start_application_mode(self):
            events.append("start")

    class FakeScreen:
        def refresh(self, **kwargs):
            events.append("screen-refresh")

    class FakeApp:
        def __init__(self):
            self._driver = FakeDriver()
            self.screen = FakeScreen()

        def refresh(self, **kwargs):
            events.append("app-refresh")

    app = FakeApp()

    def fake_run(image, **kwargs):
        events.append("viewer")
        return "kitty"

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ti, "_run_image_viewer", fake_run)
    try:
        ti.show_image_viewer(app, {"path": str(_make_png(tmp_path / "x.png"))})
    finally:
        monkeypatch.undo()
    assert events[0] == "stop"
    assert "viewer" in events
    assert events[-1] in ("app-refresh", "screen-refresh")
    assert events.index("start") > events.index("viewer")


def test_unsupported_driver_does_not_draw_unsuspended(tmp_path):
    calls: list[dict] = []

    class FakeDriver:
        can_suspend = False
        is_inline = False

    class FakeApp:
        _driver = FakeDriver()

    old = ti._run_image_viewer
    ti._run_image_viewer = lambda image, **kwargs: calls.append(image)
    try:
        ti.show_image_viewer(FakeApp(), {"path": str(tmp_path / "x.png")})
    finally:
        ti._run_image_viewer = old
    assert calls == []


def test_terminal_image_widget_keeps_inline_preview_with_native_protocol(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("BIOA_IMAGE_PROTOCOL", "kitty")
    from bioa.ui.widgets import TerminalImage

    image = _make_png(tmp_path / "fig.png")
    widget = TerminalImage({"path": str(image), "name": "fig.png"})
    # Preview rendering is deferred off the UI thread; the synchronous helper
    # still produces the same half-block preview content.
    preview = widget._preview_text(60, 24)
    assert "kitty" in preview.plain and "半块" in preview.plain
    assert "▀" in preview.plain


def test_image_color_mode_adaptive_and_ascii_fallback(tmp_path, monkeypatch):
    image = _make_png(tmp_path / "plot.png", (120, 80))
    assert ti.detect_image_color_mode(env={"TERM": "xterm-256color"}) == "256"
    assert ti.detect_image_color_mode(
        env={"TERM": "xterm", "COLORTERM": "truecolor"}
    ) == "truecolor"
    assert ti.detect_image_color_mode(env={"TERM": "dumb"}) == "ascii"
    assert ti.detect_image_color_mode(
        env={"TERM": "xterm-256color", "NO_COLOR": "1"}
    ) == "ascii"
    assert ti.detect_image_color_mode(
        env={"BIOA_IMAGE_COLOR": "16"}, console_color_system="truecolor"
    ) == "16"

    for mode in ("truecolor", "256", "16"):
        text = ti.render_image_text(image, width=30, max_height=8, color_mode=mode)
        assert "▀" in text.plain
        assert text.spans
        if mode in ("256", "16"):
            assert any("color(" in span.style for span in text.spans)
    ascii_text = ti.render_terminal_image(
        image, width=30, max_height=8, color_mode="ascii"
    )
    assert "▀" not in ascii_text.plain
    assert ascii_text.plain.strip()

    monkeypatch.setenv("TERM", "dumb")
    auto_ascii = ti.render_terminal_image(image, width=30, max_height=8)
    assert "▀" not in auto_ascii.plain
    assert auto_ascii.plain.strip()


def test_classic_console_without_color_uses_ascii_preview(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bioa.ui.classic import _console_image_renderable

    image = _make_png(tmp_path / "plot.png", (120, 80))
    # A TTY with colors disabled must still show an image via luminance ASCII
    # instead of invisible uncolored half blocks.
    monkeypatch.setenv("TERM", "dumb")
    fake_console = SimpleNamespace(is_terminal=True, color_system=None, width=80)
    renderable = _console_image_renderable(
        {"path": str(image), "name": "plot.png", "width": 30, "max_height": 8},
        fake_console,
    )
    assert "▀" not in renderable.plain
    assert renderable.plain.strip()
