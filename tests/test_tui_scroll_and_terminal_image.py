"""Tests for TUI scrolling, F2 removal and terminal image rendering."""

from __future__ import annotations

import io
import time
from pathlib import Path

import pytest
from PIL import Image
from rich.console import Console

from bioa.core.config import Settings
from bioa.execution.image_view import (
    TERMINAL_IMAGE_MAX_HEIGHT,
    TERMINAL_IMAGE_WIDTH,
    requests_terminal_image_view,
)
from bioa.services import create_project, init_runtime, send_message
from bioa.ui.classic import print_turn
from bioa.ui.terminal_image import render_image_text
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import AssistantMessage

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


def _make_image(path: Path, size: tuple[int, int] = (400, 300)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (40, 120, 200)).save(path)
    return path


def test_requests_terminal_image_view_detection():
    assert requests_terminal_image_view("在终端查看结果图片")
    assert requests_terminal_image_view("显示 top_genes.png")
    assert requests_terminal_image_view("把图片渲染到终端")
    # Analysis / plotting requests must still go to the planner.
    assert not requests_terminal_image_view("比较 treated 和 control 做差异分析并画图")
    assert not requests_terminal_image_view("重新画图")
    assert not requests_terminal_image_view("查看 counts.csv")
    # A request to draw a figure must route to analysis, not display_image.
    assert not requests_terminal_image_view("画差异基因热图，展示前 12 个显著基因")
    assert not requests_terminal_image_view("帮我画一张火山图并展示显著基因")
    assert requests_terminal_image_view("看看我画好的热图")


def test_render_image_text_has_fixed_cell_box():
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        image = _make_image(Path(td) / "wide.png", (800, 200))
        text = render_image_text(image)
        lines = text.plain.splitlines()
        assert len(lines) >= 1
        assert len(lines) <= TERMINAL_IMAGE_MAX_HEIGHT
        assert all(len(line) <= TERMINAL_IMAGE_WIDTH for line in lines)
        # Wide image uses the full fixed width.
        assert max(len(line) for line in lines) == TERMINAL_IMAGE_WIDTH
        # A tall image is constrained to the fixed height box.
        tall = _make_image(Path(td) / "tall.png", (200, 1200))
        tall_lines = render_image_text(tall).plain.splitlines()
        assert len(tall_lines) == TERMINAL_IMAGE_MAX_HEIGHT
        assert max(len(line) for line in tall_lines) <= TERMINAL_IMAGE_WIDTH


def test_backend_resolves_latest_and_named_image(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_root = tmp_path / "project_data"
    results = data_root / "BioA_results"
    image = _make_image(results / "deg_volcano.png")
    project = create_project("img_view", str(data_root))

    turn = send_message(project.id, content="在终端查看结果图片", settings=settings)
    assert turn.intent == "display_image"
    assert turn.image is not None
    assert Path(turn.image["path"]).resolve() == image.resolve()
    assert turn.image["width"] == TERMINAL_IMAGE_WIDTH
    assert turn.image["max_height"] == TERMINAL_IMAGE_MAX_HEIGHT

    named = send_message(project.id, content="查看 deg_volcano.png", settings=settings)
    assert named.image is not None
    assert Path(named.image["path"]).resolve() == image.resolve()

    missing = send_message(project.id, content="查看 not_there.png", settings=settings)
    assert missing.image is None
    assert "未找到图片" in missing.assistant


def test_semantic_image_type_selects_matching_figure(tmp_path):
    import os
    import time

    settings = _settings(tmp_path)
    init_runtime(settings)
    data_root = tmp_path / "project_data"
    results = data_root / "BioA_results"
    results.mkdir(parents=True)
    volcano_old = _make_image(results / "volcano_old.png")
    gsea = _make_image(results / "gsea_plot.png")
    volcano_new = _make_image(results / "volcano_463a.png")
    now = time.time()
    os.utime(volcano_old, (now - 300, now - 300))
    os.utime(gsea, (now - 200, now - 200))
    os.utime(volcano_new, (now - 100, now - 100))
    project = create_project("img_semantic", str(data_root))

    turn = send_message(project.id, content="给我看下火山图", settings=settings)
    assert turn.intent == "display_image"
    assert turn.image is not None
    assert Path(turn.image["path"]).resolve() == volcano_new.resolve()

    # Asking about a missing figure type should not silently show another plot.
    missing = send_message(project.id, content="给我看下热图", settings=settings)
    assert missing.image is None
    assert "未找到与" in missing.assistant and "volcano_463a.png" in missing.assistant


def test_classic_print_turn_renders_image(tmp_path):
    image = _make_image(tmp_path / "plot.png", (400, 300))
    from bioa.services import TurnResult

    turn = TurnResult(
        project_id="p",
        state="idle",
        intent="display_image",
        action="message",
        skill=None,
        task_id=None,
        message_type="result",
        assistant="已在终端渲染图片",
        image={"path": str(image), "name": "plot.png", "width": 40, "max_height": 12},
    )
    stream = io.StringIO()
    console = Console(
        file=stream, width=120, force_terminal=False, color_system=None
    )
    print_turn(turn, console)
    output = stream.getvalue()
    assert "▀" in output
    block_lines = [line for line in output.splitlines() if "▀" in line]
    assert block_lines
    assert all(len(line.rstrip()) <= 40 for line in block_lines)


@pytest.mark.asyncio
async def test_tui_scrolls_conversation_and_hint_drops_f2(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("scroll_test")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.pause()
        for idx in range(30):
            app.conversation.add_widget(AssistantMessage(f"消息 {idx} " * 12))
        await pilot.pause(0.4)
        assert app.conversation.max_scroll_y > 0
        app.composer.focus()
        await pilot.pause()
        bottom = app.conversation.scroll_y
        await pilot.press("pageup")
        await pilot.pause(0.1)
        assert app.conversation.scroll_y < bottom
        await pilot.press("pagedown")
        await pilot.pause(0.1)
        assert app.conversation.scroll_y > bottom - app.conversation.size.height
        await pilot.press("ctrl+home")
        await pilot.pause(0.1)
        assert app.conversation.scroll_y == 0
        await pilot.press("ctrl+end")
        await pilot.pause(0.1)
        assert app.conversation.scroll_y == app.conversation.max_scroll_y

        hint = app.input_area.query_one("#input-hint").content
        hint_text = hint.plain if hasattr(hint, "plain") else str(hint)
        assert "F2" not in hint_text
        assert "PgUp" not in hint_text and "PgDn" not in hint_text
        assert "滚轮" in hint_text and "滚动条" in hint_text
        assert "↑↓" in hint_text and "历史" in hint_text


@pytest.mark.asyncio
async def test_tui_mounts_terminal_image_widget(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("tui_image")
    image = _make_image(tmp_path / "fig.png", (400, 300))
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        app.conversation.add_widget(
            AssistantMessage(
                "已在终端渲染图片",
                kind="result",
                image={
                    "path": str(image),
                    "name": "fig.png",
                    "width": TERMINAL_IMAGE_WIDTH,
                    "max_height": TERMINAL_IMAGE_MAX_HEIGHT,
                },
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
        lines = widget.content.plain.splitlines()
        assert len(lines) >= 1
        assert all(len(line) <= TERMINAL_IMAGE_WIDTH for line in lines)
        assert "▀" in lines[0]


@pytest.mark.asyncio
async def test_tui_terminal_image_fits_small_viewport(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("tui_image_small")
    image = _make_image(tmp_path / "tall.png", (400, 600))
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(70, 18)) as pilot:
        await pilot.pause()
        app.conversation.add_widget(
            AssistantMessage(
                "已在终端渲染图片",
                kind="result",
                image={
                    "path": str(image),
                    "name": "tall.png",
                    "width": TERMINAL_IMAGE_WIDTH,
                    "max_height": TERMINAL_IMAGE_MAX_HEIGHT,
                },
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
        lines = widget.content.plain.splitlines()
        assert lines
        assert "▀" in lines[0]
        # The rendered figure must fit inside the visible conversation area
        # (both width and height) instead of being clipped off-screen.
        assert len(lines) <= app.conversation.size.height - 2
        own_width = widget.size.width
        assert max(len(line) for line in lines) <= own_width


@pytest.mark.asyncio
async def test_tui_mouse_wheel_and_scrollbar_scroll_conversation(tmp_path):
    from textual import events

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("mouse_scroll")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.pause()
        for idx in range(30):
            app.conversation.add_widget(AssistantMessage(f"消息 {idx} " * 12))
        await pilot.pause(0.4)
        assert app.conversation.max_scroll_y > 0

        # Mouse wheel over the transcript scrolls it up.
        app.conversation.scroll_end(animate=False)
        await pilot.pause(0.1)
        bottom = app.conversation.scroll_y
        x = app.conversation.region.x + 4
        y = app.conversation.region.y + 3
        widget, _ = app.get_widget_at(x, y)
        app.screen._forward_event(
            events.MouseScrollUp(widget, x, y, 0, 1, 0, False, False, False)
        )
        await pilot.pause(0.2)
        assert app.conversation.scroll_y < bottom

        # The right-hand scrollbar is visible and can be clicked to page.
        scrollbar = app.conversation._vertical_scrollbar
        assert scrollbar is not None and scrollbar.display
        region = scrollbar.region
        assert region.width >= 2
        app.conversation.scroll_end(animate=False)
        await pilot.pause(0.1)
        before = app.conversation.scroll_y
        app.screen._forward_event(
            events.MouseDown(
                scrollbar, region.x, region.y, 0, 0, 1, False, False, False
            )
        )
        await pilot.pause(0.05)
        app.screen._forward_event(
            events.MouseUp(
                scrollbar, region.x, region.y, 0, 0, 1, False, False, False
            )
        )
        await pilot.pause(0.2)
        assert app.conversation.scroll_y < before


def test_tui_mouse_enabled_by_default(monkeypatch):
    from bioa.cli import _tui_mouse_enabled

    monkeypatch.delenv("BIOA_TUI_MOUSE", raising=False)
    assert _tui_mouse_enabled() is True
    monkeypatch.setenv("BIOA_TUI_MOUSE", "0")
    assert _tui_mouse_enabled() is False
    monkeypatch.setenv("BIOA_TUI_MOUSE", "1")
    assert _tui_mouse_enabled() is True


def test_tui_alt_screen_mode_enabled_by_default(monkeypatch):
    from bioa.cli import _tui_inline_enabled

    monkeypatch.delenv("BIOA_TUI_INLINE", raising=False)
    assert _tui_inline_enabled() is False
    monkeypatch.setenv("BIOA_TUI_INLINE", "1")
    assert _tui_inline_enabled() is True
    monkeypatch.setenv("BIOA_TUI_INLINE", "0")
    assert _tui_inline_enabled() is False


def test_launch_tui_defaults_to_alt_screen_and_keeps_inline_opt_in(
    tmp_path, monkeypatch
):
    import bioa.cli as cli
    import bioa.ui.terminal_image as terminal_image
    import bioa.ui.tui as tui_mod

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("inline_launch")
    monkeypatch.setattr(terminal_image, "probe_image_protocol", lambda: None)

    runs: list[dict] = []

    class FakeApp:
        def __init__(self, **kwargs):
            self.project = {"id": project.id}
            self._shell_mode_requested = False

        def run(self, **kwargs):
            runs.append(kwargs)

    monkeypatch.setattr(tui_mod, "BioAApp", FakeApp)

    monkeypatch.delenv("BIOA_TUI_INLINE", raising=False)
    monkeypatch.delenv("BIOA_TUI_MOUSE", raising=False)
    assert cli._launch_tui(settings, project) == 0
    assert "inline" not in runs[-1]
    assert runs[-1]["mouse"] is True

    monkeypatch.setenv("BIOA_TUI_INLINE", "1")
    assert cli._launch_tui(settings, project) == 0
    assert runs[-1]["inline"] is True
    assert runs[-1]["inline_no_clear"] is True
    assert runs[-1]["mouse"] is True


@pytest.mark.asyncio
async def test_tui_follows_bottom_until_user_scrolls_up(tmp_path):
    """Pinned-to-bottom follow: new content follows the bottom only when the
    user has not scrolled away; scrolling back down re-engages follow."""
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("follow_bottom")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        for idx in range(20):
            app.conversation.add_widget(AssistantMessage(f"初始消息 {idx} " * 8))
        await pilot.pause(0.4)
        assert app.conversation.max_scroll_y > 0
        assert app.conversation.scroll_y == app.conversation.max_scroll_y

        # User scrolls up: new content must not yank the viewport back down.
        app.conversation.scroll_relative(y=-10, animate=False)
        await pilot.pause(0.15)
        pinned_up = app.conversation.scroll_y
        assert pinned_up < app.conversation.max_scroll_y
        app.conversation.add_widget(AssistantMessage("新消息 A " * 8))
        await pilot.pause(0.25)
        assert app.conversation.scroll_y == pytest.approx(pinned_up, abs=1)

        # Returning to the bottom re-engages auto-follow.
        app.conversation.scroll_end(animate=False)
        await pilot.pause(0.15)
        app.conversation.add_widget(AssistantMessage("新消息 B " * 8))
        await pilot.pause(0.25)
        assert app.conversation.scroll_y == app.conversation.max_scroll_y


@pytest.mark.asyncio
async def test_tui_steady_cursor_avoids_idle_repaint_timer(tmp_path):
    """The composer cursor must not blink by default (blink triggers full
    inline repaints while idle); opt-in via BIOA_TUI_CURSOR_BLINK=1."""
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("steady_cursor")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.pause()
        assert app.composer.cursor_blink is False
