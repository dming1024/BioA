"""Tests for the Claude-Code-style terminal experience upgrades."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from bioa.core.config import Settings
from bioa.services import TurnResult, create_project, init_runtime
from bioa.ui import terminal_image as ti
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import (
    AssistantMessage,
    Composer,
    ImageViewerScreen,
    TerminalImage,
)

ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp_path: Path, *, env: str = "test") -> Settings:
    return Settings(
        env=env,
        data_dir=str(tmp_path / "bioa_data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(ROOT / "skills"),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _make_png(path: Path, size=(320, 240), color=(60, 140, 220)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


@pytest.mark.asyncio
async def test_tui_ctrl_c_cancels_running_foreground_turn(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("cancel_turn")
    started = threading.Event()
    release = threading.Event()
    seen: dict[str, threading.Event | None] = {}

    def fake_send_message(
        project_id, *, content=None, action="message", progress=None,
        cancel_event=None, **kwargs
    ):
        seen["event"] = cancel_event
        started.set()
        while not (cancel_event and cancel_event.is_set()) and not release.is_set():
            time.sleep(0.02)
        return TurnResult(
            project_id=project_id,
            state="idle",
            intent="text",
            action="message",
            skill=None,
            task_id=None,
            message_type="text",
            assistant="已停止",
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("长时间任务")
        await pilot.pause(0.05)
        turn_task = asyncio.create_task(app._on_send(Composer.SendRequested()))
        deadline = time.time() + 3
        while not started.is_set() and time.time() < deadline:
            await pilot.pause(0.02)
        assert started.is_set()
        assert seen["event"] is not None and not seen["event"].is_set()
        await pilot.press("ctrl+c")
        await pilot.pause(0.1)
        assert seen["event"].is_set()
        await asyncio.wait_for(turn_task, timeout=3)
        for _ in range(50):
            if not app.busy:
                break
            await pilot.pause(0.02)
        release.set()
        await pilot.pause(0.1)
        assert not app.busy


@pytest.mark.asyncio
async def test_tui_composer_autosizes_for_multiline_input(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("composer_autosize")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("第一行\n第二行\n第三行\n第四行")
        await pilot.pause(0.4)
        assert app.composer.region.height >= 6
        app.composer.load_text("\n".join(f"第{i}行" for i in range(15)))
        await pilot.pause(0.4)
        assert app.composer.region.height == 10
        app.composer.load_text("")
        await pilot.pause(0.4)
        assert app.composer.region.height == 3


@pytest.mark.asyncio
async def test_tui_modal_image_viewer_halfblock_and_ascii(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_root = tmp_path / "proj_data"
    _make_png(data_root / "BioA_results" / "volcano.png")
    project = create_project("modal_viewer", str(data_root))
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await app._cmd_view("halfblock")
        assert isinstance(app.screen, ImageViewerScreen)
        body_widget = app.screen.query_one("#image-viewer-body")
        deadline = time.time() + 3.0
        while time.time() < deadline:
            await pilot.pause(0.02)
            if "▀" in body_widget.content.plain:
                break
        body = body_widget.content.plain
        assert "▀" in body
        await pilot.press("a")
        deadline = time.time() + 3.0
        while time.time() < deadline:
            await pilot.pause(0.02)
            ascii_body = body_widget.content.plain
            if "▀" not in ascii_body and ascii_body.strip():
                break
        ascii_body = body_widget.content.plain
        assert "▀" not in ascii_body
        assert ascii_body.strip()
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert not isinstance(app.screen, ImageViewerScreen)


@pytest.mark.asyncio
async def test_tui_native_viewer_failure_falls_back_to_visible_preview(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("image_fallback")
    image = _make_png(tmp_path / "fig.png")
    monkeypatch.setenv("BIOA_IMAGE_PROTOCOL", "kitty")
    monkeypatch.setattr(
        "bioa.ui.terminal_image.show_image_viewer", lambda app, img: None
    )
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.conversation.add_widget(
            AssistantMessage(
                "已在终端显示图片",
                kind="result",
                image={"path": str(image), "name": "fig.png"},
            )
        )
        widget = None
        deadline = time.time() + 3.0
        while time.time() < deadline:
            await pilot.pause(0.02)
            try:
                widget = app.query_one(".terminal-image")
            except Exception:
                continue
            if "▀" in widget.content.plain:
                break
        assert widget is not None
        # Native protocol terminals still keep a visible inline half-block
        # preview in the transcript (so images never disappear when the
        # terminal ignores/forwards-block graphics escapes).
        assert "▀" in widget.content.plain
        assert "kitty" in widget.content.plain
        await app._open_image_task(
            {"path": str(image), "name": "fig.png"}
        )
        assert isinstance(app.screen, ImageViewerScreen)
        body_widget = app.screen.query_one("#image-viewer-body")
        deadline = time.time() + 3.0
        while time.time() < deadline:
            await pilot.pause(0.02)
            if "▀" in body_widget.content.plain:
                break
        body = body_widget.content.plain
        assert "▀" in body
        await pilot.press("escape")
        await pilot.pause(0.3)
        # The transcript preview remains visible.
        widget = app.query_one(".terminal-image")
        assert "▀" in widget.content.plain


@pytest.mark.asyncio
async def test_tui_scroll_up_indicator_in_status_bar(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("scroll_indicator")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.pause()
        for idx in range(25):
            app.conversation.add_widget(
                AssistantMessage(f"消息 {idx} " * 10)
            )
        await pilot.pause(0.4)
        assert app.conversation.max_scroll_y > 0
        app.conversation.scroll_relative(y=-10, animate=False)
        await pilot.pause(0.25)
        assert app._scrolled_up is True
        right = app.status_bar.query_one("#status-right").content
        assert "已上滚" in str(getattr(right, "plain", right))
        app.conversation.scroll_end(animate=False)
        await pilot.pause(0.25)
        assert app._scrolled_up is False


def test_ascii_renderer_and_tmux_graphics_passthrough(tmp_path, monkeypatch):
    # tmux defaults to the always-visible half-block path unless forced.
    assert ti.detect_image_protocol({"TERM": "xterm-kitty", "TMUX": "/tmp/t,1,0"}) == "halfblock"
    assert (
        ti.detect_image_protocol(
            {"TERM": "xterm", "TMUX": "/tmp/t,1,0", "BIOA_IMAGE_PROTOCOL": "kitty"}
        )
        == "kitty"
    )
    from PIL import ImageDraw

    image = tmp_path / "gradient.png"
    img = Image.new("RGB", (160, 80), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    for x in range(160):
        draw.line([(x, 0), (x, 79)], fill=(int(x * 255 / 159), 80, 200))
    img.save(image)
    text = ti.render_ascii_image(image, width=40, max_height=10)
    lines = text.plain.splitlines()
    assert lines and len(lines) <= 10
    assert len(set(lines[0])) > 1  # gradient maps to multiple ramp chars

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    written: list[bytes] = []
    monkeypatch.setattr(ti.os, "write", lambda fd, data: written.append(data))
    ti._graphics_write(1, b"\x1b_Ga=T;abc\x1b\\")
    joined = b"".join(written)
    assert joined.startswith(b"\x1bPtmux;")
    assert b"\x1b\x1b_Ga=T;abc\x1b\x1b\\" in joined
    assert joined.endswith(b"\x1b\\")


def test_terminal_image_widget_shows_preview_even_in_native_protocol(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("BIOA_IMAGE_PROTOCOL", "kitty")
    image = _make_png(tmp_path / "fig.png")
    widget = TerminalImage({"path": str(image), "name": "fig.png"})
    # Construction is a cheap placeholder; Pillow decoding happens in a
    # worker thread once the widget is mounted.
    assert "正在渲染" in widget.content.plain
    # Native graphics protocols are an enhancement; the half-block preview
    # stays visible inline so the figure never disappears.
    preview = widget._preview_text(40, 10)
    assert "kitty" in preview.plain
    assert "▀" in preview.plain
    assert "半块" in preview.plain
    widget._fallback_blocks = True
    preview = widget._preview_text(40, 10)
    assert "▀" in preview.plain
    assert "半块" in preview.plain
