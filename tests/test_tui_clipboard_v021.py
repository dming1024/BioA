"""Phase 2 regression tests: native selection, clipboard fallbacks, Ctrl+C."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest
from textual import events

from bioa.core.config import Settings
from bioa.services import TurnResult, create_project, init_runtime, resolve_project
from bioa.ui import clipboard
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import AssistantMessage, SystemMessage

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


def _plain(renderable) -> str:
    import io

    from rich.console import Console

    stream = io.StringIO()
    Console(
        file=stream,
        width=200,
        force_terminal=False,
        color_system=None,
        highlight=False,
    ).print(renderable)
    return stream.getvalue()


def _mouse_event(cls, app, x, y, *, dx=0, dy=0, button=1, shift=False):
    widget, _ = app.get_widget_at(x, y)
    return cls(widget, x, y, dx, dy, button, shift, False, False)


async def _drag(app, pilot, start, end, *, shift=False):
    x0, y0 = start
    x1, y1 = end
    down = _mouse_event(
        events.MouseDown, app, x0, y0, button=1, shift=shift
    )
    if shift:
        await app.on_event(down)
    else:
        app.screen._forward_event(down)
    await pilot.pause(0.02)
    move = _mouse_event(
        events.MouseMove,
        app,
        x1,
        y1,
        dx=x1 - x0,
        dy=y1 - y0,
        button=1,
        shift=shift,
    )
    if shift:
        await app.on_event(move)
    else:
        app.screen._forward_event(move)
    await pilot.pause(0.02)
    up = _mouse_event(
        events.MouseUp, app, x1, y1, button=1, shift=shift
    )
    if shift:
        await app.on_event(up)
    else:
        app.screen._forward_event(up)
    await pilot.pause(0.2)


def _body_span(widget):
    region = widget.region
    return (
        (region.x, region.y),
        (region.x + max(1, region.width - 1), region.y + max(0, region.height - 1)),
    )


@pytest.mark.asyncio
async def test_drag_selection_autocopies_without_f2(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=resolve_project("drag_v021"))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.conversation.mount(
            AssistantMessage("拖选自动复制 alpha\n第二行 beta", kind="text")
        )
        await pilot.pause(0.2)
        app._clipboard = ""
        body = app.query_one(".msg-markdown")
        start, end = _body_span(body)
        await _drag(app, pilot, start, end)
        assert "alpha" in app.clipboard and "beta" in app.clipboard
        assert app._terminal_selection_mode is False
        status = _plain(app.status_bar.query_one("#status-left").content)
        assert "选中内容" in status


@pytest.mark.asyncio
async def test_drag_selection_across_paragraphs_and_messages(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=resolve_project("drag_multi_v021"))
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await app.conversation.mount(
            AssistantMessage(
                "第一段 first paragraph\n\n第二段 second paragraph", kind="text"
            )
        )
        await app.conversation.mount(
            AssistantMessage("第三段 third paragraph", kind="text")
        )
        await pilot.pause(0.25)
        app._clipboard = ""
        bodies = list(app.query(".msg-markdown"))
        assert len(bodies) == 2
        start, _ = _body_span(bodies[0])
        _, end = _body_span(bodies[1])
        await _drag(app, pilot, start, end)
        copied = app.clipboard or ""
        assert "first paragraph" in copied
        assert "second paragraph" in copied
        assert "third paragraph" in copied
        assert "\n" in copied


@pytest.mark.asyncio
async def test_selection_copy_chinese_emoji_code_indentation_and_table(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=resolve_project("copy_special_v021"))
    content = (
        "## 结果 🧬\n\n"
        "中文段落：你好，世界 🎉\n\n"
        "```python\n"
        "def f(x):\n"
        "    if x > 0:\n"
        "        return x + 1\n"
        "```\n\n"
        "| 基因 | logFC |\n"
        "|---|---|\n"
        "| TP53 | 2.31 |\n"
        "| BRCA1 | -1.80 |\n"
    )
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        await app.conversation.mount(AssistantMessage(content, kind="text"))
        await pilot.pause(0.25)
        app._clipboard = ""
        app.conversation.text_select_all()
        await pilot.pause(0.05)
        await pilot.press("ctrl+shift+c")
        await pilot.pause(0.05)
        copied = app.clipboard or ""
        assert "中文段落：你好，世界 🎉" in copied
        assert "结果 🧬" in copied
        assert "    if x > 0:" in copied
        assert "        return x + 1" in copied
        assert "```" not in copied
        assert "TP53" in copied and "2.31" in copied
        assert "基因" in copied and "logFC" in copied
        # Copying never writes temporary files under the data dir.
        data_dir = Path(settings.data_dir)
        if data_dir.exists():
            for path in data_dir.rglob("*"):
                if path.is_file() and "copy" in path.name.lower():
                    text = path.read_text(encoding="utf-8", errors="ignore")
                    assert "中文段落" not in text


@pytest.mark.asyncio
async def test_right_click_without_selection_does_not_copy(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=resolve_project("right_click_empty_v021"))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.conversation.mount(AssistantMessage("无选区文本", kind="text"))
        await pilot.pause(0.2)
        app._clipboard = "sentinel"
        app.screen.clear_selection()
        await pilot.pause(0.02)
        body = app.query_one(".msg-markdown")
        x, y = body.region.x, body.region.y
        event = _mouse_event(events.MouseDown, app, x, y, button=3)
        await app.conversation._on_mouse_down(event)
        await pilot.pause(0.05)
        assert app.clipboard == "sentinel"


def test_clipboard_helper_missing_and_osc52_disabled_report_failure(monkeypatch):
    monkeypatch.setattr(clipboard, "_system_clipboard_commands", lambda: [])
    monkeypatch.setenv("BIOA_OSC52", "0")
    assert clipboard.copy_to_system_clipboard("abc") is False

    class FakeApp:
        pass

    outcome = clipboard.copy_text_detailed(FakeApp(), "abc")
    assert outcome.system is False
    assert outcome.terminal is False
    assert outcome.internal is False
    assert clipboard.copy_text(FakeApp(), "abc") is False


def test_osc52_disable_skips_driver_write(monkeypatch):
    monkeypatch.setattr(clipboard, "_system_clipboard_commands", lambda: [])
    monkeypatch.setenv("BIOA_OSC52", "0")

    class _Driver:
        def __init__(self):
            self.written: list[str] = []

        def write(self, data):
            self.written.append(data)

        def flush(self):
            pass

    class _App:
        def __init__(self):
            self._driver = _Driver()
            self._clipboard = ""

    app = _App()
    outcome = clipboard.copy_text_detailed(app, "secret-text")
    assert outcome.terminal is False
    assert outcome.system is False
    assert outcome.internal is True
    assert app._driver.written == []
    assert app._clipboard == "secret-text"


def test_clipboard_helper_timeout_is_bounded(monkeypatch):
    cmd = [sys.executable, "-c", "import time; time.sleep(5)"]
    monkeypatch.setattr(clipboard, "_system_clipboard_commands", lambda: [cmd])
    started = time.monotonic()
    result = clipboard.copy_to_system_clipboard("timeout-text")
    elapsed = time.monotonic() - started
    assert result is False
    # Bounded by the write timeout (+ short kill/reap wait), never 5s.
    assert elapsed < 1.5


@pytest.mark.asyncio
async def test_osc52_unverified_is_not_reported_as_confirmed_copy(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path)
    init_runtime(settings)
    for name in (
        "KITTY_WINDOW_ID",
        "WEZTERM_EXECUTABLE",
        "GHOSTTY_RESOURCES_DIR",
        "ITERM_SESSION_ID",
        "TERM_PROGRAM",
        "LC_TERMINAL",
        "WT_SESSION",
        "TMUX",
        "STY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(clipboard, "copy_to_system_clipboard", lambda text: False)
    app = BioAApp(settings=settings, project=resolve_project("truthful_copy_v021"))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.conversation.mount(
            AssistantMessage("未确认终端 OSC52 复制文本", kind="text")
        )
        await pilot.pause(0.2)
        app.conversation.text_select_all()
        await pilot.pause(0.05)
        assert app._copy_screen_selection(clear=False, notify=True) is True
        await pilot.pause(0.05)
        status = _plain(app.status_bar.query_one("#status-left").content)
        assert "未确认支持" in status or "OSC 52" in status
        assert "已复制选中内容" not in status

        await app._cmd_copy("all")
        await pilot.pause(0.05)
        messages = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any(
            ("未能确认终端" in t or "未确认" in t) and "OSC 52" in t
            for t in messages
        )
        assert not any(
            "已复制对话历史到剪贴板" in t for t in messages
        )


@pytest.mark.asyncio
async def test_osc52_disabled_ui_reports_internal_clipboard_only(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path)
    init_runtime(settings)
    monkeypatch.setattr(clipboard, "_system_clipboard_commands", lambda: [])
    monkeypatch.setenv("BIOA_OSC52", "0")
    app = BioAApp(settings=settings, project=resolve_project("internal_copy_v021"))
    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.pause()
        app._copy_payload("secret", "测试内容")
        await pilot.pause(0.05)
        messages = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any(
            "应用内剪贴板" in t and "未发送系统/终端" in t for t in messages
        )
        assert not any("已复制测试内容到剪贴板" in t for t in messages)


@pytest.mark.asyncio
async def test_shift_drag_does_not_trigger_internal_auto_copy(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=resolve_project("shift_drag_v021"))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.conversation.mount(
            AssistantMessage("Shift 拖选不应触发内部复制 shift-drag-text", kind="text")
        )
        await pilot.pause(0.2)
        app._clipboard = "sentinel"
        body = app.query_one(".msg-markdown")
        start, end = _body_span(body)
        await _drag(app, pilot, start, end, shift=True)
        await pilot.pause(0.1)
        assert app.clipboard == "sentinel"


@pytest.mark.asyncio
async def test_ctrl_c_interrupts_running_turn_even_with_selection(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("ctrl_c_interrupt_v021")
    import threading

    seen: dict[str, threading.Event | None] = {}
    thread_started = threading.Event()
    release = threading.Event()

    def fake_send_message(
        project_id, *, content=None, action="message", progress=None,
        cancel_event=None, **kwargs
    ):
        seen["event"] = cancel_event
        thread_started.set()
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
        await app.conversation.mount(
            AssistantMessage("运行中可被中断的文本 interrupt-text", kind="text")
        )
        await pilot.pause(0.15)
        app._clipboard = "sentinel"
        app.conversation.text_select_all()
        app.composer.load_text("长时间任务")
        await pilot.pause(0.05)
        turn_task = asyncio.create_task(app._on_send(None))
        deadline = time.time() + 3
        while not thread_started.is_set() and time.time() < deadline:
            await pilot.pause(0.02)
        assert thread_started.is_set()
        assert seen["event"] is not None and not seen["event"].is_set()
        await pilot.press("ctrl+c")
        await pilot.pause(0.1)
        assert seen["event"].is_set()
        await asyncio.wait_for(turn_task, timeout=3)
        release.set()
        for _ in range(60):
            if not app.busy:
                break
            await pilot.pause(0.02)
        assert not app.busy
        # Ctrl+C cancelled the turn and did not copy the selected transcript.
        assert app.clipboard == "sentinel"


@pytest.mark.asyncio
async def test_no_copy_temp_files_created(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=resolve_project("no_temp_copy_v021"))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.conversation.mount(
            AssistantMessage("复制不落盘 no-temp-file-text", kind="text")
        )
        await pilot.pause(0.2)
        app._clipboard = ""
        app.conversation.text_select_all()
        await pilot.pause(0.05)
        await pilot.press("ctrl+shift+c")
        await pilot.pause(0.05)
        await app._cmd_copy("all")
        await pilot.pause(0.05)
        fallback = Path(settings.data_dir) / "clipboard" / "last_copy.txt"
        assert not fallback.exists()
        for path in Path(settings.data_dir).rglob("*"):
            if path.is_file():
                assert "no-temp-file-text" not in path.read_text(
                    encoding="utf-8", errors="ignore"
                )


def test_terminal_likely_supports_osc52_includes_windows_terminal(monkeypatch):
    for name in (
        "KITTY_WINDOW_ID",
        "WEZTERM_EXECUTABLE",
        "GHOSTTY_RESOURCES_DIR",
        "ITERM_SESSION_ID",
        "TERM_PROGRAM",
        "LC_TERMINAL",
        "WT_SESSION",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert clipboard.terminal_likely_supports_osc52() is False
    monkeypatch.setenv("WT_SESSION", "1234")
    assert clipboard.terminal_likely_supports_osc52() is True
