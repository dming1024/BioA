"""Tests for interactive analysis, subagent cards, copy and working dirs."""

from __future__ import annotations

import asyncio
import csv
import threading
import time
from pathlib import Path

import pytest
from rich.console import Console

from bioa.core.config import Settings
from bioa.services import (
    TurnResult,
    create_project,
    init_runtime,
    project_view,
    resolve_project,
    send_message,
)
from bioa.ui.render import stage_meta
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import (
    AssistantMessage,
    SubagentCard,
    SystemMessage,
    ThinkingIndicator,
    UserMessage,
)

ROOT = Path(__file__).resolve().parents[1]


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

    stream = io.StringIO()
    console = Console(
        file=stream, width=200, force_terminal=False, color_system=None, highlight=False
    )
    console.print(renderable)
    return stream.getvalue()


@pytest.mark.asyncio
async def test_tui_keeps_composer_usable_and_queues_supplements(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("interactive_queue")

    calls: list[str | None] = []
    started = threading.Event()
    release = threading.Event()

    def fake_send_message(
        project_id, *, content=None, action="message", progress=None, **kwargs
    ):
        calls.append(content)
        if progress is not None:
            progress({"stage": "llm", "message": "调用模型", "detail": "思考中"})
        if len(calls) == 1:
            started.set()
            release.wait(timeout=5)
        else:
            if progress is not None:
                progress(
                    {
                        "stage": "plan",
                        "message": "纳入补充要求",
                        "detail": "重新规划",
                    }
                )
            time.sleep(0.05)
        return TurnResult(
            project_id=project_id,
            state="idle",
            intent="text",
            action="message",
            skill=None,
            task_id=None,
            message_type="text",
            assistant=f"完成：{content}",
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("需求一")
        await pilot.pause(0.05)
        await pilot.press("enter")

        deadline = time.time() + 3
        while not started.is_set() and time.time() < deadline:
            await pilot.pause(0.02)
        assert started.is_set()
        assert app.busy is True
        # Dialog stays editable while the analysis/turn is running.
        assert app.composer.disabled is False

        app.composer.focus()
        app.composer.load_text("补充需求二")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.15)

        # The supplement was accepted immediately and queued (not rejected).
        assert app.busy is True
        assert len(app._pending_inputs) == 1
        assert app.composer.text == ""
        status = _plain(app.status_bar.query_one("#status-left").content)
        assert "+1 待处理" in status
        user_msgs = [c.plain_text() for c in app.conversation.children if isinstance(c, UserMessage)]
        assert any("补充需求二" in t for t in user_msgs)
        assert any(
            isinstance(c, SystemMessage) and "已加入队列" in c.plain_text()
            for c in app.conversation.children
        )

        release.set()
        deadline = time.time() + 5
        while (app.busy or app._pending_inputs) and time.time() < deadline:
            await pilot.pause(0.03)
        await pilot.pause(0.2)

        assert calls == ["需求一", "补充需求二"]
        assistants = [c.plain_text() for c in app.conversation.children if isinstance(c, AssistantMessage)]
        assert any("完成：需求一" in t for t in assistants)
        assert any("完成：补充需求二" in t for t in assistants)
        assert not app.busy
        assert app.composer.disabled is False


@pytest.mark.asyncio
async def test_thinking_indicator_categories_and_live_key_updates(tmp_path):
    assert stage_meta("llm") == ("思考", "◈")
    assert stage_meta("plan")[0] == "调度"
    assert stage_meta("r")[0] == "执行"

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("thinking_meta")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        indicator = ThinkingIndicator("BioA 正在思考")
        app.conversation.add_widget(indicator)
        indicator.set_stage("理解需求", detail="读取请求", stage="understand")
        indicator.set_stage(
            "R 脚本计算中：differential_expression",
            detail="已运行 1s · step 1",
            stage="r",
            key="r:de",
        )
        indicator.set_stage(
            "R 脚本计算中：differential_expression",
            detail="已运行 3s · step 2",
            stage="r",
            key="r:de",
        )
        await pilot.pause(0.1)
        assert len(indicator._events) == 2
        text = _plain(indicator.content)
        assert "[思考]" in text or "理解需求" in text
        assert "[调度]" in text or "R 脚本计算中" in text
        assert "已运行 3s · step 2" in text
        assert "step 1" not in text


@pytest.mark.asyncio
async def test_tui_background_job_presented_as_subagent_card_and_updates_main_chat(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("subagent_card", str(data_dir))
    planned = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert planned.state == "awaiting_execution_approval"

    started = threading.Event()
    release = threading.Event()

    def fake_send_message(project_id, *, content=None, action="confirm", progress=None, **kwargs):
        if progress is not None:
            progress(
                {
                    "stage": "r",
                    "message": "R 脚本计算中",
                    "detail": "已运行 1s",
                    "key": "r:differential_expression",
                }
            )
            progress(
                {
                    "stage": "r",
                    "message": "R 脚本计算中",
                    "detail": "已运行 2s",
                    "key": "r:differential_expression",
                }
            )
        started.set()
        release.wait(timeout=5)
        return TurnResult(
            project_id=project_id,
            state="completed",
            intent="run_analysis",
            action="confirm",
            skill="differential_expression",
            task_id="task-subagent-1",
            message_type="result",
            assistant="子代理分析结果：DE_result.csv",
            artifacts=[],
            execution={"ok": True},
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.pending_proposal is not None
        app.composer.focus()
        app.composer.load_text("确认")
        await pilot.pause(0.05)
        await pilot.press("enter")

        deadline = time.time() + 3
        while not started.is_set() and time.time() < deadline:
            await pilot.pause(0.02)
        await pilot.pause(0.2)
        assert started.is_set()

        cards = list(app.query(SubagentCard))
        assert len(cards) == 1
        card_text = cards[0].plain_text()
        assert "Subagent" in card_text and "子代理" in card_text
        assert "differential_expression" in card_text
        assert "R 脚本计算中" in card_text
        assert "已运行 2s" in card_text  # live in-place update, not duplicated
        assert "已运行 1s" not in card_text
        assert "运行中" in card_text
        # The main composer remains interactive while the subagent works.
        assert app.composer.disabled is False
        assert app.busy is False

        release.set()
        deadline = time.time() + 8
        while (app.active_jobs or app._tracked_jobs) and time.time() < deadline:
            await pilot.pause(0.05)
        await pilot.pause(0.25)

        assert not app.active_jobs
        card_text = cards[0].plain_text()
        assert "已完成" in card_text
        assert "结果已更新到主对话" in card_text

        sys_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any("子代理完成" in t and "后台任务完成" in t for t in sys_texts)
        assistant_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, AssistantMessage)
        ]
        assert any("子代理分析结果：DE_result.csv" in t for t in assistant_texts)


@pytest.mark.asyncio
async def test_tui_mouse_drag_autocopies_selection_without_writing_files(tmp_path):
    """Releasing a mouse drag copies the selected text (Claude/terminal-like)."""
    from textual import events

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("copy_drag")

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.conversation.mount(UserMessage("用户文本 user-copy-drag"))
        await app.conversation.mount(
            AssistantMessage("助手回复 assistant-copy-drag 第二行", kind="text")
        )
        await pilot.pause(0.2)
        app._clipboard = ""

        paragraph = app.query_one(".msg-markdown")
        screen = app.screen

        def _ev(cls, x, y, dx=0, dy=0):
            widget, _ = app.get_widget_at(x, y)
            return cls(widget, x, y, dx, dy, 1, False, False, False)

        x0, y0 = paragraph.region.x, paragraph.region.y
        x1, y1 = paragraph.region.x + max(1, paragraph.region.width - 1), paragraph.region.y + paragraph.region.height - 1
        screen._forward_event(_ev(events.MouseDown, x0, y0))
        screen._forward_event(_ev(events.MouseMove, x1, y1, dx=x1 - x0, dy=y1 - y0))
        screen._forward_event(_ev(events.MouseUp, x1, y1))
        await pilot.pause(0.25)

        assert "assistant-copy-drag" in (app.clipboard or "")
        assert "第二行" in (app.clipboard or "")
        status_after = _plain(app.status_bar.query_one("#status-left").content)
        assert "选中内容" in status_after
        assert "OSC 52" in status_after or "已复制" in status_after
        fallback = Path(settings.data_dir) / "clipboard" / "last_copy.txt"
        assert not fallback.exists()

        # /copy continues to work for the whole transcript.
        await app._cmd_copy("all")
        await pilot.pause(0.05)
        assert "user-copy-drag" in app.clipboard
        assert "assistant-copy-drag" in app.clipboard
        assert not fallback.exists()


@pytest.mark.asyncio
async def test_tui_right_click_copies_transcript_selection(tmp_path):
    """Right-clicking the transcript re-copies the active selection."""
    from textual import events

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("right_click_copy")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.conversation.mount(
            AssistantMessage("右键复制 right-click-copy", kind="text")
        )
        await pilot.pause(0.2)
        app._clipboard = ""
        app.conversation.text_select_all()
        await pilot.pause(0.05)
        paragraph = app.query_one(".msg-markdown")
        widget, _ = app.get_widget_at(paragraph.region.x, paragraph.region.y)
        app.screen._forward_event(
            events.MouseDown(
                widget,
                paragraph.region.x,
                paragraph.region.y,
                0,
                0,
                3,
                False,
                False,
                False,
            )
        )
        await pilot.pause(0.1)
        assert "right-click-copy" in (app.clipboard or "")


def test_chat_can_create_and_switch_to_new_working_directory(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    (tmp_path / "existing").mkdir()
    project = create_project("create_dir", str(tmp_path / "existing"))
    new_root = tmp_path / "brand_new_dir"

    turn = send_message(
        project.id,
        content=f"新建工作目录 {new_root}",
        settings=settings,
    )
    assert turn.intent == "set_data_root"
    assert new_root.is_dir()
    assert project_view(project.id, settings)["project"]["data_root"] == str(new_root.resolve())
    assert "已创建并确认工作目录" in turn.assistant

    # A bare relative directory name is created under the current working dir.
    turn2 = send_message(project.id, content="新建工作目录 nested_subdir", settings=settings)
    assert turn2.intent == "set_data_root"
    nested = new_root / "nested_subdir"
    assert nested.is_dir()
    assert project_view(project.id, settings)["project"]["data_root"] == str(nested.resolve())


@pytest.mark.asyncio
async def test_tui_cd_creates_missing_working_directory(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("cd_create", data_root=str(tmp_path))
    new_dir = tmp_path / "new_from_cd"
    assert not new_dir.exists()

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text(f"/cd {new_dir}")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert new_dir.is_dir()
        assert app.project["data_root"] == str(new_dir.resolve())
        sys_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any("已创建并切换工作目录" in t for t in sys_texts)
