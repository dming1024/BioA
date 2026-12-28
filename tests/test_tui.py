import asyncio
import csv
import io
import time
from pathlib import Path

import pytest
from rich.console import Console

from bioa.core.config import Settings
from bioa.services import create_project, init_runtime, list_projects, project_view, resolve_project
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import (
    AssistantMessage,
    ProposalCard,
    SystemMessage,
    ThinkingIndicator,
    UserMessage,
    WelcomeBanner,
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
    stream = io.StringIO()
    console = Console(
        file=stream, width=200, force_terminal=False, color_system=None, highlight=False
    )
    console.print(renderable)
    return stream.getvalue()


async def _wait_idle(app: BioAApp, pilot, timeout: float = 120.0) -> None:
    await pilot.pause(0.05)
    deadline = time.time() + timeout
    while (
        app.busy
        or app._thinking is not None
        or app.active_jobs
        or app._tracked_jobs
    ) and time.time() < deadline:
        await pilot.pause(0.05)
    await pilot.pause(0.2)
    assert not app.busy, "turn did not finish in time"
    assert not app.active_jobs, "background job did not finish in time"


async def _submit(app: BioAApp, pilot, text: str) -> None:
    app.composer.focus()
    app.composer.load_text(text)
    await pilot.pause(0.05)
    await pilot.press("enter")
    await _wait_idle(app, pilot)


@pytest.mark.asyncio
async def test_tui_welcome_slash_autocomplete_help_and_sidebar(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("ui_demo")

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        welcome = app.query_one(WelcomeBanner)
        welcome_text = _plain(welcome.content)
        assert "ui_demo" in welcome_text
        assert "个数据文件" not in welcome_text and "条上下文" not in welcome_text
        # Clean Claude-style startup: project sidebar is hidden by default.
        assert app.sidebar.display is False
        assert "ui_demo" in _plain(app.topbar.query_one("#top-project").content)

        app.composer.focus()
        await pilot.press(*list("/he"))
        await pilot.pause(0.1)
        assert app.slash_menu.display is True
        assert app._slash_ids == ["/help"]

        await pilot.press("tab")
        await pilot.pause(0.1)
        assert app.composer.text == "/help "
        assert app.slash_menu.display is False

        before = len(app.conversation.children)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert len(app.conversation.children) == before + 1

        # Slash menu navigation and dismiss
        app.composer.load_text("/")
        await pilot.pause(0.1)
        assert app.slash_menu.display is True
        from bioa.ui.tui import COMMAND_SPECS

        assert len(app._slash_ids) == len(COMMAND_SPECS)
        await pilot.press("down", "down")
        await pilot.pause(0.05)
        assert app._slash_index == 2
        await pilot.press("escape")
        await pilot.pause(0.05)
        assert app.slash_menu.display is False

        # Sidebar is opt-in: first Ctrl+B opens it, second Ctrl+B hides it.
        await pilot.press("ctrl+b")
        await pilot.pause(0.05)
        assert app.sidebar.display is True
        sidebar_text = _plain(app.sidebar.query_one("#sidebar-content").content)
        assert "上下文" not in sidebar_text
        await pilot.press("ctrl+b")
        await pilot.pause(0.05)
        assert app.sidebar.display is False


@pytest.mark.asyncio
async def test_tui_propose_cancel_confirm_execute_and_history_reload(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("flow_demo", data_root=str(data_dir))

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        app.composer.focus()
        request = "比较 treated 和 control 做差异分析，用 edger"
        app.composer.load_text(request)
        await pilot.press("enter")
        # Message is accepted -> proposal card appears (rules mode has all inputs).
        await _wait_idle(app, pilot)
        assert app.pending_proposal is not None
        assert app.pending_proposal["skill"] == "differential_expression"
        assert isinstance(app.active_card, ProposalCard)
        cards = list(app.query(ProposalCard))
        assert len(cards) == 1 and cards[0].active
        assert any(isinstance(c, UserMessage) for c in app.conversation.children)

        # Cancel via card button
        await pilot.click("#proposal-cancel")
        await _wait_idle(app, pilot)
        assert app.pending_proposal is None
        assert app.active_card is None
        assert project_view(project.id, settings)["pending"] is None
        assert not list(app.query(AssistantMessage))  # cancel note suppressed

        # Ask again, confirm via button -> real R execution through service layer.
        app.composer.load_text(request)
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        assert app.pending_proposal is not None
        await pilot.click("#proposal-confirm")
        await _wait_idle(app, pilot, timeout=180)
        assert app.pending_proposal is None
        assert app.active_card is None
        view = project_view(project.id, settings)
        assert view["pending"] is None
        names = {a["artifact"] for a in view["artifacts"]}
        assert "de_result" in names
        results = list(app.query(AssistantMessage))
        assert results and results[-1]._kind == "result"
        assert "就绪" in _plain(app.status_bar.query_one("#status-left").content)

    # A fresh app on the same project restores history + artifacts, with no active card.
    app2 = BioAApp(settings=settings, project=project)
    async with app2.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        assert app2.pending_proposal is None
        assert list(app2.query(AssistantMessage))  # completed result restored
        assert list(app2.query(ProposalCard))  # historical proposal shown as resolved
        assert all(not c.active for c in app2.query(ProposalCard))
        assert "de_result" in {a["artifact"] for a in app2.view["artifacts"]}


@pytest.mark.asyncio
async def test_tui_pending_proposal_restored_on_restart(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("resume_demo", data_root=str(data_dir))

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "比较 treated 和 control 做差异分析，用 edger")
        assert app.pending_proposal is not None

    app2 = BioAApp(settings=settings, project=project)
    async with app2.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        assert app2.pending_proposal is not None
        active = [c for c in app2.query(ProposalCard) if c.active]
        assert len(active) == 1
        assert app2.active_card is active[0]
        # Confirm naturally by typing 确认 (same as backend natural-language approval).
        await _submit(app2, pilot, "确认")
        await _wait_idle(app2, pilot, timeout=180)
        assert app2.pending_proposal is None
        assert "de_result" in {a["artifact"] for a in project_view(project.id, settings)["artifacts"]}
        card = active[0]
        assert card.active is False
        assert any("已确认执行" in _plain(static.content) for static in card.query("Static"))


@pytest.mark.asyncio
async def test_tui_new_use_files_attach_and_unknown_command(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("default")

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, f"/new lab1 {data_dir}")
        assert app.project["name"] == "lab1"
        assert app.project["data_root"] == str(data_dir.resolve())

        await _submit(app, pilot, "/files")
        sys_msgs = [c for c in app.conversation.children if c.__class__.__name__ == "SystemMessage"]
        assert sys_msgs
        assert "counts.csv" in _plain(sys_msgs[-1].content)

        counts = data_dir / "counts.csv"
        await _submit(app, pilot, f"/attach counts={counts}")
        assert app.attachments == {"counts": str(counts.resolve())}
        assert app.input_area.query_one("#attachment-line").display is True
        await _submit(app, pilot, "/clear-attach")
        assert app.attachments == {}
        assert app.input_area.query_one("#attachment-line").display is False

        await _submit(app, pilot, "/no-such-command")
        sys_msgs = [c for c in app.conversation.children if c.__class__.__name__ == "SystemMessage"]
        assert "未知命令" in _plain(sys_msgs[-1].content)

        await _submit(app, pilot, "/use default")
        assert app.project["name"] == "default"

        await _submit(app, pilot, "/projects")
        sys_msgs = [c for c in app.conversation.children if c.__class__.__name__ == "SystemMessage"]
        assert "lab1" in _plain(sys_msgs[-1].content)


@pytest.mark.asyncio
async def test_tui_input_history_up_down_and_persistence(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("history_demo")

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/help")
        await _submit(app, pilot, "/status")
        app.composer.focus()
        app.composer.load_text("半截输入")
        await pilot.pause(0.05)

        await pilot.press("up")
        await pilot.pause(0.05)
        assert app.composer.text == "/status"
        await pilot.press("up")
        await pilot.pause(0.05)
        assert app.composer.text == "/help"
        await pilot.press("down")
        await pilot.pause(0.05)
        assert app.composer.text == "/status"
        await pilot.press("down")
        await pilot.pause(0.05)
        assert app.composer.text == "半截输入"

        # Editing a recalled entry resets navigation; Up starts from the end.
        await pilot.press("up")
        await pilot.pause(0.05)
        await pilot.press("x")
        await pilot.pause(0.05)
        assert app.composer.text == "/statusx"
        assert app._history_index is None
        await pilot.press("up")
        await pilot.pause(0.05)
        assert app.composer.text == "/status"

    # History persists across app restarts for the same project.
    app2 = BioAApp(settings=settings, project=project)
    async with app2.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app2.composer.focus()
        await pilot.press("up")
        await pilot.pause(0.05)
        assert app2.composer.text == "/status"
        await pilot.press("up")
        await pilot.pause(0.05)
        assert app2.composer.text == "/help"


@pytest.mark.asyncio
async def test_tui_copy_selection_and_slash_copy(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("copy_demo")

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/help")
        await app.conversation.mount(UserMessage("请复制我 hello-copy"))
        await app.conversation.mount(
            AssistantMessage(
                "这是助手回复 assistant-copy",
                kind="result",
                artifacts=[
                    {
                        "kind": "report",
                        "artifact": "demo_report",
                        "path": "/tmp/demo_report.csv",
                        "size_bytes": 10,
                    }
                ],
                meta={"skill": "demo", "state": "completed"},
            )
        )
        await app.conversation.mount(
            ProposalCard(
                {
                    "skill": "demo",
                    "inputs": {"counts": "/tmp/counts.csv"},
                    "params": {"method": "edger"},
                },
                active=False,
                task_id="abc12345",
            )
        )
        await pilot.pause(0.15)

        transcript = app.conversation.transcript_text()
        for needle in (
            "请复制我 hello-copy",
            "assistant-copy",
            "demo_report",
            "待确认分析方案",
            "counts",
            "斜杠命令",
        ):
            assert needle in transcript

        # Mouse/select-all selection + Ctrl+Shift+C copies selected text.
        app.conversation.text_select_all()
        await pilot.pause(0.05)
        await pilot.press("ctrl+shift+c")
        await pilot.pause(0.05)
        assert "请复制我 hello-copy" in app.clipboard
        assert "assistant-copy" in app.clipboard
        assert "待确认分析方案" in app.clipboard
        assert "斜杠命令" in app.clipboard
        assert not app.screen.selections

        # Composer selection + Ctrl+Shift+C copies instead of clearing input.
        app.composer.focus()
        app.composer.load_text("composer-copy")
        app.composer.select_all()
        await pilot.pause(0.05)
        await pilot.press("ctrl+shift+c")
        await pilot.pause(0.05)
        assert app.clipboard == "composer-copy"
        assert app.composer.text == "composer-copy"

        # Ctrl+C keeps interrupt/clear semantics: with no task running it
        # clears the composer instead of copying.
        app._clipboard = ""
        await pilot.press("ctrl+c")
        await pilot.pause(0.05)
        assert app.composer.text == ""
        assert app.clipboard == ""
        await pilot.pause(0.05)
        assert app.composer.text == ""

        # /copy copies the whole visible conversation history.
        await _submit(app, pilot, "/copy")
        assert "请复制我 hello-copy" in app.clipboard
        assert "assistant-copy" in app.clipboard
        assert "待确认分析方案" in app.clipboard
        assert any(
            isinstance(child, SystemMessage)
            and "已发送对话历史到终端 OSC 52" in _plain(child.content)
            for child in app.conversation.children
        )

        # /copy last copies only the latest assistant reply.
        await _submit(app, pilot, "/copy last")
        assert "assistant-copy" in app.clipboard
        assert "请复制我 hello-copy" not in app.clipboard


@pytest.mark.asyncio
async def test_tui_reset_and_delete_project_commands(tmp_path):
    from bioa.db import base as db_base
    from bioa.db.models import ProjectMessage

    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    doomed = create_project("doomed", str(data_dir))
    other = create_project("other", str(data_dir))
    with db_base.SessionLocal() as db:
        db.add(
            ProjectMessage(
                project_id=doomed.id,
                role="user",
                message_type="text",
                content="历史消息应该被清理",
            )
        )
        db.commit()

    app = BioAApp(settings=settings, project=doomed)
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        assert any(isinstance(c, UserMessage) for c in app.conversation.children)

        # /reset requires --yes and shows a preview first.
        await _submit(app, pilot, "/reset")
        sys_msgs = [
            c for c in app.conversation.children if c.__class__.__name__ == "SystemMessage"
        ]
        assert any("重置项目确认" in _plain(m.content) for m in sys_msgs)
        assert any(m.role == "user" for m in history_entries(doomed.id))
        assert app.project["name"] == "doomed"

        # /reset --yes clears history/tasks/records but keeps the project.
        await _submit(app, pilot, "/reset --yes")
        assert app.project["name"] == "doomed"
        assert not any(m.role == "user" for m in history_entries(doomed.id))
        assert any(
            c.__class__.__name__ == "SystemMessage"
            and "已重置项目" in _plain(c.content)
            for c in app.conversation.children
        )
        assert not any(isinstance(c, UserMessage) for c in app.conversation.children)
        assert app._input_history == []

        # /delete without --yes only previews.
        await _submit(app, pilot, "/delete doomed")
        assert {p.name for p in list_projects()} == {"doomed", "other"}
        sys_msgs = [
            c for c in app.conversation.children if c.__class__.__name__ == "SystemMessage"
        ]
        assert any("删除项目确认" in _plain(m.content) for m in sys_msgs)

        # /delete --yes removes the current project and switches to the remaining one.
        await _submit(app, pilot, "/delete doomed --yes")
        assert app.project["name"] == "other"
        assert {p.name for p in list_projects()} == {"other"}
        assert any(
            c.__class__.__name__ == "SystemMessage"
            and "已删除项目" in _plain(c.content)
            for c in app.conversation.children
        )
        assert str(other.id) == str(app.project["id"])


def history_entries(project_id: str):
    from bioa.services import history

    return history(project_id, limit=None)
