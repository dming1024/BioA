"""Tests for Claude-style UX: live activity, blank startup, flexible /cd."""

from __future__ import annotations

import asyncio
import csv
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from rich.console import Console

from bioa.core.config import Settings
from bioa.services import (
    ProjectInfo,
    TurnResult,
    create_project,
    init_runtime,
    project_view,
    send_message,
    start_session,
)
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import ThinkingIndicator, UserMessage, WelcomeBanner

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


def test_service_emits_live_progress_for_plan_and_execution(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("progress_demo", str(data_dir))

    events: list[dict] = []
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
        progress=events.append,
    )
    assert turn.proposal is not None
    stages = [e["stage"] for e in events]
    messages = [e["message"] for e in events]
    assert "understand" in stages
    assert "discover" in stages
    assert "plan" in stages
    assert any("方案已生成" in m for m in messages)
    assert any(e.get("detail") and "2 个数据文件" in e["detail"] for e in events)

    exec_events: list[dict] = []
    turn = send_message(
        project.id,
        content=None,
        action="confirm",
        settings=settings,
        progress=exec_events.append,
    )
    assert turn.state == "completed", turn.assistant
    exec_stages = [e["stage"] for e in exec_events]
    exec_messages = [e["message"] for e in exec_events]
    for stage in ("prepare", "execute", "qc", "run", "r", "result", "interpret"):
        assert stage in exec_stages, exec_stages
    assert any("R 脚本计算中" in m for m in exec_messages)
    assert "de_result" in {a["artifact"] for a in turn.artifacts}


def test_blank_session_has_no_project_binding_or_history(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    old = create_project("old_project")
    send_message(old.id, content="你好", settings=settings)

    session = start_session()
    assert session.data_root is None
    view = project_view(session.id, settings)
    assert view["files"] == []
    assert view["context"] == []
    assert view["artifacts"] == []
    assert view["pending"] is None
    assert session.id != old.id


def test_relative_path_in_chat_switches_data_root(tmp_path, monkeypatch):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = start_session()
    monkeypatch.chdir(tmp_path)

    turn = send_message(project.id, content="./inputs", settings=settings)
    assert turn.intent == "set_data_root"
    view = project_view(project.id, settings)
    assert [f["name"] for f in view["files"]] == ["counts.csv", "group.csv"] or {
        f["name"] for f in view["files"]
    } == {"counts.csv", "group.csv"}


@pytest.mark.asyncio
async def test_tui_blank_startup_and_cd_command(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    old = create_project("old_project")
    send_message(old.id, content="旧会话消息", settings=settings)

    app = BioAApp(settings=settings)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.project["blank"] is True
        # Startup working directory defaults to the process CWD.
        assert app.project["data_root"] == str(Path.cwd().resolve())
        assert app.project["id"] != old.id
        welcome = _plain(app.query_one(WelcomeBanner).content)
        assert "项目" not in welcome and "描述你的分析需求" in welcome
        top = _plain(app.topbar.query_one("#top-project").content)
        assert "工作目录" in top and str(Path.cwd().resolve()) in top
        assert not list(app.query(UserMessage))

        app.composer.focus()
        app.composer.load_text(f"/cd {data_dir}")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert app.project["data_root"] == str(data_dir.resolve())
        view_files = {f["name"] for f in app.view["files"]}
        assert {"counts.csv", "group.csv"} <= view_files


@pytest.mark.asyncio
async def test_tui_shows_dynamic_progress_while_turn_runs(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("progress_ui")

    def fake_send_message(project_id, *, progress=None, **kwargs):
        assert progress is not None
        progress({"stage": "understand", "message": "理解需求", "detail": "测试"})
        time.sleep(0.35)
        progress({"stage": "discover", "message": "扫描工作目录", "detail": "发现 2 个数据文件"})
        time.sleep(0.35)
        progress({"stage": "plan", "message": "生成分析方案", "detail": "规则模式"})
        time.sleep(0.2)
        return TurnResult(
            project_id=project_id,
            state="idle",
            intent="text",
            action="message",
            skill=None,
            task_id=None,
            message_type="text",
            assistant="完成了",
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text("测试动态过程")
        await pilot.pause(0.05)
        from bioa.ui.widgets import Composer

        turn_task = asyncio.create_task(app._on_send(Composer.SendRequested()))
        await pilot.pause(0.2)
        indicator = app._thinking
        assert isinstance(indicator, ThinkingIndicator)
        text = _plain(indicator.content)
        assert "理解需求" in text
        await pilot.pause(0.45)
        text = _plain(indicator.content)
        assert "扫描工作目录" in text and "理解需求" in text
        await asyncio.wait_for(turn_task, timeout=5)
        deadline = time.time() + 5
        while (app.busy or app._thinking is not None) and time.time() < deadline:
            await pilot.pause(0.05)
        await pilot.pause(0.1)
        assert not app.busy and app._thinking is None


def test_classic_cli_starts_blank_and_supports_cd(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    env = os.environ.copy()
    env.update(
        {
            "BIOA_ENV": "test",
            "BIOA_DATA_DIR": str(tmp_path / "bioa_data"),
            "BIOA_DATABASE_URL": f"sqlite:///{tmp_path}/bioa.db",
            "BIOA_ALLOWED_DATA_ROOTS": str(tmp_path),
            "BIOA_SKILLS_DIR": str(ROOT / "skills"),
            "BIOA_LLM_PROVIDER": "disabled",
            "BIOA_LLM_BASE_URL": "",
            "BIOA_LLM_MODEL": "",
            "BIOA_LLM_API_KEY": "",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", "--classic"],
        cwd=Path("/tmp"),
        env=env,
        input=f"/cd {data_dir}\n/files\n/exit\n",
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "描述你的分析需求" in proc.stdout
    assert "已切换工作目录" in proc.stdout
    assert "counts.csv" in proc.stdout
