"""Tests for token streaming, token usage tracking and results fallback."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from pathlib import Path

import pytest
from rich.console import Console

from bioa.agent.llm import OpenAICompatProvider, ToolCall, ToolResponse
from bioa.agent.progress import emit_usage, progress_scope
from bioa.cli import build_parser
from bioa.core.config import Settings
from bioa.services import TurnResult, create_project, init_runtime, project_view, send_message
from bioa.ui.classic import ClassicCLI
from bioa.ui.terminal_image import _encode_sixel, detect_image_protocol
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


class _SSEResponse:
    def __init__(self, lines: list[str]):
        self._lines = list(lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def readline(self):
        if not self._lines:
            return b""
        return (self._lines.pop(0) + "\n").encode("utf-8")


def _sse(obj) -> str:
    if obj == "[DONE]":
        return "data: [DONE]"
    return "data: " + json.dumps(obj, ensure_ascii=False)


def test_provider_streams_json_answer_tokens_and_usage(monkeypatch):
    lines = [
        _sse({"choices": [{"delta": {"content": '{"answer":"你'}}]}),
        _sse({"choices": [{"delta": {"content": '好，世界"}'}}]}),
        _sse({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}}),
        _sse("[DONE]"),
    ]
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda req, timeout=None: _SSEResponse(lines)
    )
    provider = OpenAICompatProvider(base_url="http://llm.local/v1", model="m")
    events: list[dict] = []
    with progress_scope(events.append):
        raw = provider.complete_json("SYS", "USR")
        # Streaming tools call with streamed answer_question arguments.
    assert raw == '{"answer":"你好，世界"}'
    assert "".join(
        e.get("text", "") for e in events if e.get("type") == "stream_delta"
    ) == "你好，世界"
    usage = [e for e in events if e.get("type") == "usage"]
    assert usage and usage[0]["total_tokens"] == 16

    lines2 = [
        _sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "answer_question",
                                        "arguments": '{"answer":"Hel',
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        ),
        _sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": 'lo 世界"}'}}
                            ]
                        }
                    }
                ]
            }
        ),
        _sse({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}}),
        _sse("[DONE]"),
    ]
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda req, timeout=None: _SSEResponse(lines2)
    )
    events.clear()
    with progress_scope(events.append):
        response = provider.complete_with_tools("SYS", "USR", [], "auto")
    assert response.tool_calls[0].arguments["answer"] == "Hello 世界"
    assert "".join(
        e.get("text", "") for e in events if e.get("type") == "stream_delta"
    ) == "Hello 世界"
    assert [e["total_tokens"] for e in events if e.get("type") == "usage"] == [25]


class _UsageProvider:
    def complete_with_tools(self, system, user, tools, tool_choice="auto"):
        emit_usage(
            prompt_tokens=120,
            completion_tokens=30,
            total_tokens=150,
            model="model-x",
        )
        return ToolResponse(
            content=None,
            tool_calls=[
                ToolCall(
                    name="answer_question",
                    arguments={"answer": "你好，我可以帮你分析。"},
                )
            ],
        )

    def complete_json(self, system, user):
        raise RuntimeError("not used")


def test_send_message_persists_token_usage(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("token_usage")
    turn = send_message(
        project.id, content="你好", settings=settings, llm=_UsageProvider()
    )
    assert turn.usage == {
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "total_tokens": 150,
        "calls": 1,
    }
    usage = project_view(project.id, settings)["token_usage"]
    assert usage["total_tokens"] == 150
    assert usage["calls"] == 1

    send_message(project.id, content="再来一次", settings=settings, llm=_UsageProvider())
    usage = project_view(project.id, settings)["token_usage"]
    assert usage["prompt_tokens"] == 240
    assert usage["total_tokens"] == 300
    assert usage["calls"] == 2


def test_classic_shell_mode_passthrough_history_and_cli_alias(tmp_path):
    args = build_parser().parse_args(["--shell"])
    assert args.classic is True

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("shell_mode", str(tmp_path))
    stream = io.StringIO()
    console = Console(
        file=stream, width=120, force_terminal=False, color_system=None
    )
    cli = ClassicCLI(settings=settings, project=project, console=console)
    cli._run_shell_command("echo SHELL-OK")
    assert "SHELL-OK" in stream.getvalue()
    cli._record_history("!echo history-ok")
    path = cli._history_path()
    assert path is not None and "!echo history-ok" in path.read_text(encoding="utf-8")


def test_image_protocol_detection_and_sixel_encoder():
    assert detect_image_protocol({"TERM": "xterm"}) == "halfblock"
    assert detect_image_protocol({"TERM": "xterm-kitty"}) == "kitty"
    assert detect_image_protocol({"TERM_PROGRAM": "iTerm.app"}) == "iterm2"
    assert detect_image_protocol({"TERM": "xterm-sixel"}) == "sixel"
    assert (
        detect_image_protocol({"TERM": "xterm", "BIOA_IMAGE_PROTOCOL": "kitty"})
        == "kitty"
    )

    from PIL import Image

    img = Image.new("RGB", (64, 32), (40, 120, 200))
    data = _encode_sixel(img)
    assert data.startswith(b"\x1bPq")
    assert data.endswith(b"\x1b\\")
    assert b"#0;2;" in data


@pytest.mark.asyncio
async def test_assistant_message_preserves_single_newlines(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("newline_preserve")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        text = "\n".join(f"第{i}行" for i in range(1, 21))
        widget = AssistantMessage(text, kind="text")
        app.conversation.add_widget(widget)
        await pilot.pause(0.4)
        body = widget.query_one(".msg-markdown")
        # Combined header line + 20 preserved lines (19 inner newlines).
        assert body.content.plain.count("\n") == 20
        assert widget.size.height >= 20


@pytest.mark.asyncio
async def test_tui_streams_tokens_live_and_shows_usage(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("stream_ui")
    started = threading.Event()
    release = threading.Event()

    def fake_send_message(project_id, *, progress=None, **kwargs):
        progress({"type": "stream_start", "stream_id": "s1"})
        progress({"type": "stream_delta", "stream_id": "s1", "text": "第一段"})
        started.set()
        release.wait(timeout=5)
        progress({"type": "stream_delta", "stream_id": "s1", "text": " 第二段"})
        progress({"type": "stream_end", "stream_id": "s1"})
        progress(
            {
                "type": "usage",
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "total_tokens": 150,
            }
        )
        return TurnResult(
            project_id=project_id,
            state="idle",
            intent="question",
            action="message",
            skill=None,
            task_id=None,
            message_type="text",
            assistant="第一段 第二段",
            usage={
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "total_tokens": 150,
                "calls": 1,
            },
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("测试流式输出")
        await pilot.pause(0.05)
        send_task = asyncio.create_task(app._on_send(None))
        deadline = time.monotonic() + 3
        while not started.is_set() and time.monotonic() < deadline:
            await pilot.pause(0.05)
        assert started.is_set()
        await pilot.pause(0.25)
        streams = list(app.query(StreamingMessage))
        assert streams, "streaming widget should appear while the turn runs"
        assert "第一段" in streams[0].plain_text()
        release.set()
        await asyncio.wait_for(send_task, timeout=3)
        for _ in range(60):
            if not app.busy:
                break
            await pilot.pause(0.05)
        await pilot.pause(0.2)
        active_streams = [
            w for w in app.query(StreamingMessage)
            if not getattr(w, "_finalized", False)
        ]
        assert not active_streams
        messages = [c for c in app.conversation.children if isinstance(c, AssistantMessage)]
        assert messages and "第一段 第二段" in messages[-1].plain_text()
        # Streamed text is finalized in place (no Markdown reflow / collapse).
        finalized = [w for w in app.query(StreamingMessage) if getattr(w, "_finalized", False)]
        assert finalized
        body = finalized[0].query_one(".stream-body")
        body_text = str(getattr(body.content, "plain", body.content))
        assert "第一段 第二段" in body_text and "▍" not in body_text
        status_right = app.status_bar.query_one("#status-right").content
        text = str(status_right.plain if hasattr(status_right, "plain") else status_right)
        assert "tok" in text and "↑120" in text and "↓30" in text


def _visible_texts(app) -> list[str]:
    texts: list[str] = []
    for child in app.conversation.children:
        plain = getattr(child, "plain_text", None)
        if callable(plain):
            try:
                texts.append(plain())
            except Exception:
                continue
    return texts


@pytest.mark.asyncio
async def test_tui_preserves_streamed_text_across_multiple_streams(
    tmp_path, monkeypatch
):
    """A second LLM stream in the same turn must not wipe the first one."""
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("multi_stream")

    def fake_send_message(project_id, *, progress=None, **kwargs):
        progress({"type": "stream_start", "stream_id": "s1"})
        progress({"type": "stream_delta", "stream_id": "s1", "text": "先说明规划思路"})
        progress({"type": "stream_end", "stream_id": "s1"})
        progress({"type": "stream_start", "stream_id": "s2"})
        progress({"type": "stream_delta", "stream_id": "s2", "text": "最终分析结论"})
        progress({"type": "stream_end", "stream_id": "s2"})
        return TurnResult(
            project_id=project_id,
            state="idle",
            intent="question",
            action="message",
            skill=None,
            task_id=None,
            message_type="text",
            assistant="最终分析结论",
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("测试多段流式")
        await pilot.pause(0.05)
        send_task = asyncio.create_task(app._on_send(None))
        await asyncio.wait_for(send_task, timeout=3)
        for _ in range(60):
            if not app.busy:
                break
            await pilot.pause(0.05)
        await pilot.pause(0.2)
        texts = "\n".join(_visible_texts(app))
        assert "先说明规划思路" in texts
        assert "最终分析结论" in texts
        assert "▍" not in texts


@pytest.mark.asyncio
async def test_tui_keeps_streamed_text_when_proposal_arrives(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("stream_proposal")
    proposal = {
        "skill": "differential_expression",
        "inputs": {},
        "params": {},
    }

    def fake_send_message(project_id, *, progress=None, **kwargs):
        progress({"type": "stream_start", "stream_id": "s1"})
        progress({"type": "stream_delta", "stream_id": "s1", "text": "我已整理好分析方案"})
        progress({"type": "stream_end", "stream_id": "s1"})
        return TurnResult(
            project_id=project_id,
            state="awaiting_execution_approval",
            intent="run_analysis",
            action="message",
            skill="differential_expression",
            task_id="task-stream-1",
            message_type="approval_request",
            assistant="待确认分析方案",
            proposal=proposal,
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("做差异分析")
        await pilot.pause(0.05)
        send_task = asyncio.create_task(app._on_send(None))
        await asyncio.wait_for(send_task, timeout=3)
        for _ in range(60):
            if not app.busy:
                break
            await pilot.pause(0.05)
        await pilot.pause(0.2)
        texts = "\n".join(_visible_texts(app))
        assert "我已整理好分析方案" in texts
        from bioa.ui.widgets import ProposalCard

        assert list(app.query(ProposalCard))
        assert "▍" not in texts


@pytest.mark.asyncio
async def test_background_result_does_not_wipe_foreground_stream(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("bg_stream")
    started = threading.Event()
    release = threading.Event()

    def fake_send_message(project_id, *, progress=None, **kwargs):
        progress({"type": "stream_start", "stream_id": "fg"})
        progress({"type": "stream_delta", "stream_id": "fg", "text": "前台回答进行中"})
        started.set()
        release.wait(timeout=5)
        progress({"type": "stream_delta", "stream_id": "fg", "text": "，完成。"})
        progress({"type": "stream_end", "stream_id": "fg"})
        return TurnResult(
            project_id=project_id,
            state="idle",
            intent="question",
            action="message",
            skill=None,
            task_id=None,
            message_type="text",
            assistant="前台回答进行中，完成。",
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("问一个问题")
        await pilot.pause(0.05)
        send_task = asyncio.create_task(app._on_send(None))
        deadline = time.monotonic() + 3
        while not started.is_set() and time.monotonic() < deadline:
            await pilot.pause(0.05)
        await pilot.pause(0.25)
        assert app._stream_widget is not None
        assert "前台回答进行中" in app._stream_widget.plain_text()
        # A background job finishing must not clear the foreground stream.
        background_turn = TurnResult(
            project_id=project.id,
            state="completed",
            intent="run_analysis",
            action="confirm",
            skill="differential_expression",
            task_id="task-bg-1",
            message_type="result",
            assistant="后台分析结果已完成",
            execution={"ok": True},
        )
        await app._render_turn_message(background_turn, from_background=True)
        await pilot.pause(0.15)
        assert app._stream_widget is not None
        assert not app._stream_widget._finalized
        assert "前台回答进行中" in app._stream_widget.plain_text()
        release.set()
        await asyncio.wait_for(send_task, timeout=3)
        for _ in range(60):
            if not app.busy:
                break
            await pilot.pause(0.05)
        await pilot.pause(0.2)
        texts = "\n".join(_visible_texts(app))
        assert "前台回答进行中，完成。" in texts
        assert "后台分析结果已完成" in texts
        assert "▍" not in texts


@pytest.mark.asyncio
async def test_tui_keeps_streamed_text_when_turn_errors(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("stream_error")

    def fake_send_message(project_id, *, progress=None, **kwargs):
        progress({"type": "stream_start", "stream_id": "s1"})
        progress({"type": "stream_delta", "stream_id": "s1", "text": "已经输出了部分内容"})
        raise RuntimeError("network broke")

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("出错的请求")
        await pilot.pause(0.05)
        send_task = asyncio.create_task(app._on_send(None))
        await asyncio.wait_for(send_task, timeout=3)
        for _ in range(60):
            if not app.busy:
                break
            await pilot.pause(0.05)
        await pilot.pause(0.2)
        texts = "\n".join(_visible_texts(app))
        assert "已经输出了部分内容" in texts
        assert "请求失败：network broke" in texts
        assert "▍" not in texts
