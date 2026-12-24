"""Tests for unified user-specified results directories and background jobs."""

from __future__ import annotations

import csv
import io
import threading
import time
from pathlib import Path

import pytest
from rich.console import Console

from bioa.core.config import Settings
from bioa.execution.workspace import RESULTS_MARKER
from bioa.services import (
    TurnResult,
    cancel_job,
    clear_jobs,
    create_project,
    get_job,
    init_runtime,
    list_jobs,
    project_view,
    send_message,
    set_output_dir,
    start_background_turn,
    wait_for_job,
)
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import AssistantMessage, SystemMessage

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
SAMPLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
TREATED = {"S4", "S5", "S6"}


def _write_fixtures(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    genes = [f"g{i:02d}" for i in range(1, 61)]
    base = {g: 40 + (i * 17) % 50 for i, g in enumerate(genes)}
    with (root / "counts.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *SAMPLES])
        for g in genes:
            row = []
            for s in SAMPLES:
                v = base[g]
                if s in TREATED and g == "g01":
                    v *= 8
                elif s in TREATED and g == "g02":
                    v = max(1, v // 8)
                row.append(int(v))
            w.writerow([g, *row])
    with (root / "group.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in SAMPLES:
            w.writerow([s, "treated" if s in TREATED else "control"])


def _settings(tmp_path: Path, **overrides) -> Settings:
    data = dict(
        env="test",
        allowed_data_roots="",
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )
    data.update(overrides)
    return Settings(**data)


def _plain(renderable) -> str:
    stream = io.StringIO()
    console = Console(
        file=stream, width=200, force_terminal=False, color_system=None, highlight=False
    )
    console.print(renderable)
    return stream.getvalue()


def _turn(**kwargs) -> TurnResult:
    base = dict(
        project_id="p",
        state="completed",
        intent="run_analysis",
        action="confirm",
        skill="differential_expression",
        task_id="task-12345678",
        message_type="result",
        assistant="后台分析完成",
        artifacts=[],
        execution={"ok": True},
    )
    base.update(kwargs)
    return TurnResult(**base)


def test_chat_output_dir_instruction_and_shared_flat_results(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    out_dir = tmp_path / "my_results"
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("out_instruction", str(data_dir))

    turn = send_message(
        project.id,
        content=f"分析结果保存到 {out_dir}",
        settings=settings,
    )
    assert turn.intent == "set_output_dir"
    assert out_dir.is_dir()
    assert (out_dir / RESULTS_MARKER).is_file()
    view = project_view(project.id, settings)
    assert view["output_dir"] == str(out_dir.resolve())
    assert view["output_dir_custom"] is True

    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval"
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    paths = {a["artifact"]: Path(a["path"]).resolve() for a in turn.artifacts}
    assert paths["de_result"] == (out_dir / "DE_result.csv").resolve()
    assert paths["de_summary"] == (out_dir / "de_summary.json").resolve()
    assert paths["volcano"].parent == out_dir.resolve()
    assert not (out_dir / "differential_expression").exists()
    run_id = turn.execution["run_id"]
    assert (out_dir / f"run_manifest_{run_id}.json").is_file()

    # A second skill writes into the SAME shared folder, not a new subfolder.
    turn = send_message(project.id, content="先做数据质控探索", settings=settings)
    assert turn.state == "awaiting_execution_approval"
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    qc_paths = {a["artifact"]: Path(a["path"]).resolve() for a in turn.artifacts}
    assert qc_paths["qc_summary"] == (out_dir / "qc_summary.json").resolve()
    assert not (out_dir / "explore_data").exists()
    # Previous skill's artifacts remain untouched in the same folder.
    assert (out_dir / "DE_result.csv").is_file()


def test_combined_message_sets_output_dir_without_confusing_data_root(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    out_dir = tmp_path / "combined_out"
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("combined_out_proj", str(data_dir))

    turn = send_message(
        project.id,
        content=(
            "比较 treated 和 control 做差异分析，用 edger，"
            f"结果保存到 {out_dir}"
        ),
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert out_dir.is_dir()
    view = project_view(project.id, settings)
    assert view["output_dir"] == str(out_dir.resolve())
    assert view["project"]["data_root"] == str(data_dir.resolve())
    assert turn.proposal and turn.proposal["skill"] == "differential_expression"


def test_set_output_dir_service_and_default_reset(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("out_service", str(data_dir))
    custom = tmp_path / "custom_out"

    set_output_dir(project.id, str(custom))
    assert project_view(project.id, settings)["output_dir"] == str(custom.resolve())
    set_output_dir(project.id, "default")
    view = project_view(project.id, settings)
    assert view["output_dir_custom"] is False
    assert view["output_dir"] == str((data_dir / "BioA_results").resolve())


def test_output_dir_setting_env_and_programmatic_override(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    env_out = tmp_path / "env_results"
    settings = _settings(tmp_path, output_dir=str(env_out))
    init_runtime(settings)
    project = create_project("env_out_proj", str(data_dir))
    view = project_view(project.id, settings)
    assert view["output_dir"] == str(env_out.resolve())

    custom = tmp_path / "custom_results"
    set_output_dir(project.id, str(custom))
    assert project_view(project.id, settings)["output_dir"] == str(custom.resolve())


def test_background_turn_job_lifecycle_and_cancellation(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("bg_service", str(data_dir))
    started = threading.Event()
    progress_seen = threading.Event()

    def fake_send(project_id, *, content=None, action="confirm", progress=None,
                  cancel_event=None, **kwargs):
        started.set()
        if progress is not None:
            progress({"stage": "r", "message": "R 脚本计算中", "detail": "后台执行"})
        progress_seen.set()
        while cancel_event is None or not cancel_event.is_set():
            time.sleep(0.02)
        return _turn(
            project_id=project_id,
            state="failed",
            message_type="error",
            assistant="cancelled by user",
            execution={"ok": False},
        )

    job = start_background_turn(
        project.id,
        action="confirm",
        settings=settings,
        label="后台测试",
        send_fn=fake_send,
    )
    try:
        assert job.status == "running"
        assert started.wait(2)
        assert progress_seen.wait(2)
        info = get_job(job.job_id)
        assert info is not None and info.current_message == "R 脚本计算中"
        assert list_jobs(project.id, active_only=True)[0].job_id == job.job_id
        assert cancel_job(job.job_id) is True
        done = wait_for_job(job.job_id, timeout=5)
        assert done is not None
        assert done.status == "cancelled"
        assert done.finished is True
        assert cancel_job(job.job_id) is False
    finally:
        clear_jobs(project.id)


@pytest.mark.asyncio
async def test_tui_output_command_sets_shared_results_directory(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    out_dir = tmp_path / "tui_out"
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("tui_out_proj", str(data_dir))

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.composer.focus()
        app.composer.load_text(f"/output {out_dir}")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert out_dir.is_dir()
        assert (out_dir / RESULTS_MARKER).is_file()
        view = project_view(project.id, settings)
        assert view["output_dir"] == str(out_dir.resolve())
        assert app.project["output_dir"] == str(out_dir.resolve())

        app.composer.load_text("/output")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.15)
        sys_msgs = [
            c for c in app.conversation.children if isinstance(c, SystemMessage)
        ]
        assert sys_msgs and str(out_dir) in _plain(sys_msgs[-1].content)

        app.composer.load_text("/output default")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.2)
        view = project_view(project.id, settings)
        assert view["output_dir_custom"] is False
        assert view["output_dir"] == str((data_dir / "BioA_results").resolve())


@pytest.mark.asyncio
async def test_tui_confirmed_skill_runs_in_background_and_ui_stays_interactive(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("tui_bg", str(data_dir))
    # Build a real pending proposal through the service layer (planning only).
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval"

    started = threading.Event()
    release = threading.Event()
    calls: list[tuple[str | None, str]] = []

    def fake_send_message(project_id, *, content=None, action="message", progress=None, **kwargs):
        calls.append((content, action))
        if action == "confirm" or content == "确认":
            if progress is not None:
                progress(
                    {
                        "stage": "r",
                        "message": "R 脚本计算中",
                        "detail": "后台执行，不阻塞输入",
                    }
                )
            started.set()
            release.wait(timeout=10)
            return _turn(
                project_id=project_id,
                skill="differential_expression",
                task_id="task-bg-0001",
                assistant="后台分析完成：DE_result.csv",
                artifacts=[
                    {
                        "artifact": "de_result",
                        "kind": "table",
                        "path": str(data_dir / "DE_result.csv"),
                        "size_bytes": 10,
                    }
                ],
            )
        return _turn(
            project_id=project_id,
            state="idle",
            intent="text",
            action="message",
            skill=None,
            task_id=None,
            message_type="text",
            assistant="你好！后台任务仍在运行。",
            artifacts=[],
            execution=None,
        )

    monkeypatch.setattr("bioa.ui.tui.send_message", fake_send_message)

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.pending_proposal is not None
        assert app.active_card is not None

        app.composer.focus()
        app.composer.load_text("确认")
        await pilot.pause(0.05)
        await pilot.press("enter")

        deadline = time.time() + 3
        while not started.is_set() and time.time() < deadline:
            await pilot.pause(0.02)
        assert started.is_set()
        await pilot.pause(0.15)

        # The dialog is NOT locked: composer remains usable, no busy flag.
        assert app.composer.disabled is False
        assert app.busy is False
        assert app.active_jobs and app.active_jobs[0].skill == "differential_expression"
        assert "后台" in _plain(
            app.status_bar.query_one("#status-left").content
        )

        # /jobs works while the background skill is executing.
        app.composer.focus()
        app.composer.load_text("/jobs")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.2)
        job_id = app.active_jobs[0].job_id
        sys_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any(job_id[:8] in text for text in sys_texts)
        assert any("运行中" in text for text in sys_texts)

        # /status also reports the background job without blocking interaction.
        app.composer.load_text("/status")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.15)
        sys_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any("后台任务" in text and "1 个运行中" in text for text in sys_texts)

        # Normal chat stays interactive and complete while the job runs.
        app.composer.load_text("你好")
        await pilot.pause(0.05)
        await pilot.press("enter")
        deadline = time.time() + 5
        while app.busy and time.time() < deadline:
            await pilot.pause(0.03)
        await pilot.pause(0.1)
        assistant_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, AssistantMessage)
        ]
        assert any("你好！后台任务仍在运行" in t for t in assistant_texts)
        assert app.active_jobs  # still running

        # Completing the background job posts a notification + result widget.
        release.set()
        deadline = time.time() + 8
        while (
            (app.active_jobs or app._tracked_jobs)
            and time.time() < deadline
        ):
            await pilot.pause(0.05)
        await pilot.pause(0.2)
        assert not app.active_jobs
        assistant_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, AssistantMessage)
        ]
        assert any("后台分析完成：DE_result.csv" in t for t in assistant_texts)
        sys_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any("后台任务完成" in t for t in sys_texts)
        assert app.composer.disabled is False
        assert not app.busy
