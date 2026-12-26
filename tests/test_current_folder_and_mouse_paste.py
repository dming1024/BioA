"""Tests for current-folder data discovery and TUI mouse/clipboard paste."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from textual import events

from bioa.core.config import Settings
from bioa.services import create_project, init_runtime, project_view, send_message
from bioa.ui import clipboard
from bioa.ui.tui import BioAApp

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


def _write_fixtures(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    samples = [f"S{i}" for i in range(1, 9)]
    with (data_dir / "counts.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 61):
            row = []
            for s in samples:
                v = 40 + (i * 13) % 40
                if s in {"S5", "S6", "S7", "S8"}:
                    if i == 1:
                        v *= 8
                    elif i == 2:
                        v = max(1, v // 6)
                row.append(int(v))
            w.writerow([f"g{i:02d}", *row])
    with (data_dir / "group.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples:
            w.writerow([s, "treated" if s in {"S5", "S6", "S7", "S8"} else "control"])


def _file_names(project_id: str, settings: Settings) -> set[str]:
    return {f["name"] for f in project_view(project_id, settings)["files"]}


def test_chat_current_folder_scans_working_directory(tmp_path, monkeypatch):
    data_dir = tmp_path / "launch_dir"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("current_folder_scan")
    monkeypatch.chdir(data_dir)

    turn = send_message(project.id, content="文件就在当前文件夹下", settings=settings)

    assert turn.intent == "set_data_root"
    assert project_view(project.id, settings)["project"]["data_root"] == str(
        data_dir.resolve()
    )
    assert {"counts.csv", "group.csv"} <= _file_names(project.id, settings)


def test_chat_current_folder_finds_existing_bioa_results_tree(tmp_path, monkeypatch):
    data_root = tmp_path / "launch_dir"
    results = data_root / "BioA_results"
    _write_fixtures(results)
    (results / ".bioa_results").write_text("BioA results directory\n", encoding="utf-8")
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("current_folder_results", str(data_root))
    monkeypatch.chdir(data_root)

    turn = send_message(project.id, content="分析结果在当前目录的文件夹下", settings=settings)

    assert turn.intent == "set_data_root"
    assert {"counts.csv", "group.csv"} <= _file_names(project.id, settings)
    assert "BioA_results" in turn.assistant or "counts.csv" in turn.assistant


def test_chat_current_folder_tolerates_misspelled_folder_name(tmp_path, monkeypatch):
    data_dir = tmp_path / "launch_dir"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("current_folder_typo")
    monkeypatch.chdir(data_dir)

    turn = send_message(
        project.id,
        content="文件就在当前文件夹下的 wrnog 文件夹里",
        settings=settings,
    )

    assert turn.intent == "set_data_root"
    assert project_view(project.id, settings)["project"]["data_root"] == str(
        data_dir.resolve()
    )
    assert {"counts.csv", "group.csv"} <= _file_names(project.id, settings)


def test_chat_current_folder_subpath_and_combined_request(tmp_path, monkeypatch):
    data_dir = tmp_path / "launch_dir"
    inputs = data_dir / "inputs"
    _write_fixtures(inputs)
    settings = _settings(tmp_path)
    init_runtime(settings)
    monkeypatch.chdir(data_dir)

    project = create_project("current_folder_sub")
    turn = send_message(project.id, content="当前文件夹/inputs", settings=settings)
    assert turn.intent == "set_data_root"
    assert project_view(project.id, settings)["project"]["data_root"] == str(
        inputs.resolve()
    )

    project2 = create_project("current_folder_combined")
    turn2 = send_message(
        project2.id,
        content="文件就在当前文件夹下，wrnog 文件夹，比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn2.state == "awaiting_execution_approval", turn2.assistant
    assert turn2.proposal and turn2.proposal["skill"] == "differential_expression"
    assert {"counts.csv", "group.csv"} <= _file_names(project2.id, settings)


def test_read_system_clipboard_command_override(tmp_path, monkeypatch):
    clipboard_file = tmp_path / "clipboard.txt"
    clipboard_file.write_text("粘贴内容 /tmp/data", encoding="utf-8")
    monkeypatch.setenv("BIOA_CLIPBOARD_READ_COMMAND", f"cat {clipboard_file}")
    assert clipboard.read_text() == "粘贴内容 /tmp/data"
    monkeypatch.delenv("BIOA_CLIPBOARD_READ_COMMAND")
    monkeypatch.setattr(clipboard, "_system_clipboard_read_commands", lambda: [])

    class _App:
        clipboard = "应用内剪贴板"

    assert clipboard.read_text(_App()) == "应用内剪贴板"


def test_osc52_single_well_formed_sequence(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("STY", raising=False)
    monkeypatch.delenv("BIOA_OSC52_TERMINATOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    seq = clipboard._osc52_sequence("YWJj")
    assert seq == "\x1b]52;c;YWJj\x1b\\"
    assert seq.count("\x1b]52;") == 1

    monkeypatch.setenv("BIOA_OSC52_TERMINATOR", "bel")
    assert clipboard._osc52_sequence("YWJj") == "\x1b]52;c;YWJj\x07"

    monkeypatch.delenv("BIOA_OSC52_TERMINATOR")
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    tmux_seq = clipboard._osc52_sequence("YWJj")
    assert tmux_seq.startswith("\x1bPtmux;")
    assert tmux_seq.count("\x1b]52;") == 1

    monkeypatch.delenv("TMUX")
    monkeypatch.setenv("STY", "1234.pts-0.host")
    assert clipboard._osc52_sequence("YWJj").startswith("\x1bP\x1b]52;")


def test_copy_to_terminal_writes_one_sequence_and_syncs_app_clipboard(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("STY", raising=False)
    monkeypatch.delenv("BIOA_OSC52_TERMINATOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    class _Driver:
        def __init__(self):
            self.written = []
            self.flushes = 0

        def write(self, data):
            self.written.append(data)

        def flush(self):
            self.flushes += 1

    class _App:
        def __init__(self):
            self._driver = _Driver()
            self._clipboard = ""
            self.copy_calls = 0

        def copy_to_clipboard(self, text):
            self.copy_calls += 1
            self._clipboard = text

    app = _App()
    assert clipboard.copy_to_terminal_osc52(app, "hello")
    assert app._clipboard == "hello"
    # Real apps must not emit a second BEL-terminated OSC 52 through Textual.
    assert app.copy_calls == 0
    assert "".join(app._driver.written) == "\x1b]52;c;aGVsbG8=\x1b\\"
    assert app._driver.flushes == 1


@pytest.mark.asyncio
async def test_tui_shell_passthrough_command(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data = tmp_path / "work"
    data.mkdir()
    app = BioAApp(settings=settings, project=create_project("shell_passthrough", str(data)))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("!echo SHELL-OK-$((1+2))")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.3)
        texts = [
            str(getattr(child.content, "plain", child.content))
            for child in app.conversation.children
        ]
        assert any("SHELL-OK-3" in t for t in texts)


def test_tui_color_system_defaults_to_truecolor(monkeypatch):
    from bioa.cli import _tui_color_system

    monkeypatch.delenv("BIOA_TUI_COLOR_SYSTEM", raising=False)
    monkeypatch.delenv("TEXTUAL_COLOR_SYSTEM", raising=False)
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    assert _tui_color_system() == "truecolor"

    monkeypatch.setenv("BIOA_TUI_COLOR_SYSTEM", "256")
    assert _tui_color_system() == "256"

    monkeypatch.delenv("BIOA_TUI_COLOR_SYSTEM")
    monkeypatch.setenv("TERM", "screen-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    assert _tui_color_system() == "truecolor"


@pytest.mark.asyncio
async def test_tui_select_command_toggles_terminal_native_selection(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app._handle_command("/select")
        await pilot.pause(0.05)
        assert app._terminal_selection_mode is True
        texts = [
            str(getattr(child.content, "plain", child.content))
            for child in app.conversation.children
        ]
        assert any("终端原生选择模式" in t for t in texts)

        await app._handle_command("/mouse")
        await pilot.pause(0.05)
        assert app._terminal_selection_mode is False
        texts = [
            str(getattr(child.content, "plain", child.content))
            for child in app.conversation.children
        ]
        assert any("已恢复 TUI 鼠标操作" in t for t in texts)


@pytest.mark.asyncio
async def test_tui_right_click_pastes_clipboard_into_composer(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("before ")
        app.composer.move_cursor((0, len("before ")))
        monkeypatch.setattr(
            clipboard, "read_text", lambda app=None: "PASTED-RIGHT-CLICK"
        )

        region = app.composer.region
        x = region.x + 2
        y = region.y + 1
        widget, _ = app.get_widget_at(x, y)
        assert widget is app.composer
        app.screen._forward_event(events.MouseDown(widget, x, y, 0, 0, 3, False, False, False))
        await pilot.pause(0.1)

        assert app.composer.text == "before PASTED-RIGHT-CLICK"
        # Ctrl+V / action_paste uses the same OS clipboard path.
        app.composer.load_text("")
        app.composer.action_paste()
        await pilot.pause(0.05)
        assert app.composer.text == "PASTED-RIGHT-CLICK"


def test_terminal_likely_supports_osc52_detection(monkeypatch):
    for name in (
        "KITTY_WINDOW_ID",
        "WEZTERM_EXECUTABLE",
        "GHOSTTY_RESOURCES_DIR",
        "ITERM_SESSION_ID",
        "TERM_PROGRAM",
        "LC_TERMINAL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert clipboard.terminal_likely_supports_osc52() is False

    monkeypatch.setenv("TERM", "xterm-kitty")
    assert clipboard.terminal_likely_supports_osc52() is True

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    assert clipboard.terminal_likely_supports_osc52() is True

    monkeypatch.delenv("TERM_PROGRAM")
    monkeypatch.setenv("TERM", "screen-256color")
    assert clipboard.terminal_likely_supports_osc52() is False


def test_copy_text_detailed_separates_osc52_and_system_clipboard(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("STY", raising=False)
    monkeypatch.delenv("BIOA_OSC52_TERMINATOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    class _Driver:
        def __init__(self):
            self.written = []

        def write(self, data):
            self.written.append(data)

        def flush(self):
            pass

    class _App:
        def __init__(self):
            self._driver = _Driver()
            self._clipboard = ""

    monkeypatch.setattr(clipboard, "copy_to_system_clipboard", lambda text: False)
    outcome = clipboard.copy_text_detailed(_App(), "alpha")
    assert outcome.terminal is True
    assert outcome.internal is True
    assert outcome.system is False

    monkeypatch.setattr(clipboard, "copy_to_system_clipboard", lambda text: True)
    outcome = clipboard.copy_text_detailed(_App(), "beta")
    assert outcome.system is True


@pytest.mark.asyncio
async def test_tui_f2_toggles_terminal_native_selection_and_status(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await pilot.press("f2")
        await pilot.pause(0.05)
        assert app._terminal_selection_mode is True
        left = str(app.status_bar.query_one("#status-left").content)
        assert "原生选择模式" in left

        await pilot.press("f2")
        await pilot.pause(0.05)
        assert app._terminal_selection_mode is False
        left = str(app.status_bar.query_one("#status-left").content)
        assert "原生选择模式" not in left


@pytest.mark.asyncio
async def test_tui_auto_fallback_to_native_selection_once(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    for name in (
        "KITTY_WINDOW_ID",
        "WEZTERM_EXECUTABLE",
        "GHOSTTY_RESOURCES_DIR",
        "ITERM_SESSION_ID",
        "TERM_PROGRAM",
        "LC_TERMINAL",
        "TMUX",
        "STY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(clipboard, "copy_to_system_clipboard", lambda text: False)

    app = BioAApp(settings=settings)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        from bioa.ui.widgets import AssistantMessage

        await app.conversation.mount(AssistantMessage("拖选复制外部粘贴测试文本", kind="text"))
        await pilot.pause(0.1)
        # run_test uses a headless driver; simulate a real terminal session.
        monkeypatch.setattr(app, "_driver_is_headless", lambda: False)

        app.conversation.text_select_all()
        await pilot.pause(0.05)
        assert app._copy_screen_selection(clear=False, notify=True) is True
        await pilot.pause(0.05)

        assert app._terminal_selection_mode is True
        left = str(app.status_bar.query_one("#status-left").content)
        assert "原生选择模式" in left
        texts = app.conversation.transcript_text()
        assert "不支持 OSC 52" in texts and "终端原生选择模式" in texts

        # Restoring TUI mouse mode disables further automatic switching.
        app.action_toggle_selection_mode()
        await pilot.pause(0.05)
        assert app._terminal_selection_mode is False
        assert app._auto_native_fallback is False

        app.conversation.text_select_all()
        await pilot.pause(0.05)
        app._copy_screen_selection(clear=False, notify=True)
        await pilot.pause(0.05)
        assert app._terminal_selection_mode is False


@pytest.mark.asyncio
async def test_tui_auto_fallback_skipped_for_osc52_terminal(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("STY", raising=False)
    monkeypatch.setenv("TERM", "xterm-kitty")
    monkeypatch.setenv("KITTY_WINDOW_ID", "1")
    monkeypatch.setattr(clipboard, "copy_to_system_clipboard", lambda text: False)

    app = BioAApp(settings=settings)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        from bioa.ui.widgets import AssistantMessage

        await app.conversation.mount(AssistantMessage("kitty 终端复制测试文本", kind="text"))
        await pilot.pause(0.1)
        monkeypatch.setattr(app, "_driver_is_headless", lambda: False)
        app.conversation.text_select_all()
        await pilot.pause(0.05)
        app._copy_screen_selection(clear=False, notify=True)
        await pilot.pause(0.05)
        assert app._terminal_selection_mode is False
