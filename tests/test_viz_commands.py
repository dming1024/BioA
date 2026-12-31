"""D2: minimal /viz slash commands for TUI and classic shell.

All tests use temporary directories/SQLite only and forbid R, SkillExecutor and
subprocess during /viz turns.  The slash commands delegate to the existing
conversational visualization flow via natural-language translations.
"""

from __future__ import annotations

import csv
import io
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from bioa.agent.memory import upsert_project_field
from bioa.core.config import Settings
from bioa.db import base as db_base
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.services import (
    create_project,
    history,
    init_runtime,
    resolve_project,
    send_message,
    translate_visualization_slash_command,
)
from bioa.visualization import (
    VisualizationControl,
    parse_visualization_intent,
)
from bioa.visualization.versioning import list_versions

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots="",
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path / 'bioa.db'}",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _forbid_r_execution(monkeypatch):
    calls: list[tuple] = []

    def _fail(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("R/SkillExecutor/runner/subprocess must not be called")

    import bioa.execution.runner as runner
    from bioa.skills.executor import SkillExecutor

    monkeypatch.setattr(runner, "run_skill", _fail)
    monkeypatch.setattr(subprocess, "Popen", _fail)
    monkeypatch.setattr(SkillExecutor, "run", _fail)
    monkeypatch.setattr(SkillExecutor, "execute", _fail)
    return calls


def _seed_de_result(env) -> None:
    store_root = env.store_root
    source = store_root / "source" / "DE_result.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    with source.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 13):
            writer.writerow(
                [
                    f"UP{i:02d}",
                    f"{2.0 + i * 0.1:.2f}",
                    "1e-6",
                    f"{0.001 + i * 0.0001:.4f}",
                ]
            )
        for i in range(1, 9):
            writer.writerow(
                [
                    f"DN{i:02d}",
                    f"{-2.0 - i * 0.1:.2f}",
                    "2e-6",
                    f"{0.002 + i * 0.0001:.4f}",
                ]
            )
        for i in range(1, 11):
            writer.writerow([f"NS{i:02d}", "0.10", "0.5", "0.90"])
    artifact = ArtifactRecord.from_file("de_result", source, kind="table")
    result = AnalysisResult(
        result_id="res-de-1",
        project_id=env.project_id,
        skill_name="differential_expression",
        skill_version="0.1.0",
        status="SUCCESS",
        parameters={
            "contrast": "treated_vs_control",
            "padj_cutoff": 0.05,
            "lfc_cutoff": 1.0,
        },
        summary={"padj_cutoff": 0.05, "lfc_cutoff": 1.0, "n_up": 12, "n_down": 8},
        artifacts=[artifact],
    )
    ArtifactStore(store_root).save_result(result)
    with db_base.SessionLocal() as db:
        for key, value in (
            ("latest_result_id:differential_expression", "res-de-1"),
            (
                "latest_result:differential_expression",
                {"result_id": "res-de-1", "skill": "differential_expression"},
            ),
        ):
            upsert_project_field(
                db,
                project_id=env.project_id,
                key=key,
                value=value,
                status="file_verified",
                source="execution",
            )
        db.commit()


@pytest.fixture
def viz_env(tmp_path: Path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_root = tmp_path / "project_data"
    data_root.mkdir()
    project = create_project("viz_commands_project", str(data_root))
    env = SimpleNamespace(
        settings=settings,
        project=project,
        project_id=project.id,
        data_root=data_root,
        tmp_path=tmp_path,
        store_root=Path(settings.data_dir) / "workspaces" / project.id,
    )
    calls = _forbid_r_execution(monkeypatch)
    _seed_de_result(env)
    created = send_message(env.project_id, content="画火山图", settings=settings)
    assert created.state == "completed", created.assistant
    env.viz_id = created.execution["visualization_id"]
    updated = send_message(
        env.project_id,
        content="Change the upregulated genes to red.",
        settings=settings,
    )
    assert updated.state == "completed", updated.assistant
    assert updated.execution["version_number"] == 2
    env.canonical_v2 = Path(updated.artifacts[0]["path"])
    env.source_path = env.store_root / "source" / "DE_result.csv"
    env.source_bytes = env.source_path.read_bytes()
    env.result_json_path = (
        ArtifactStore(env.store_root).results_dir / "res-de-1.json"
    )
    env.result_bytes = env.result_json_path.read_bytes()
    env.calls = calls
    return env


def _versions(env):
    with db_base.SessionLocal() as db:
        return list_versions(db, env.viz_id)


def _current_version_number(env) -> int | None:
    from bioa.db.models import Visualization

    with db_base.SessionLocal() as db:
        viz = db.get(Visualization, env.viz_id)
        return viz.current_version_number if viz is not None else None


# ---------------------------------------------------------------------------
# Pure translation helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "/viz",
        "/viz help",
        "/viz HELP",
        "/viz unknown",
        "/viz history extra",
        "/viz list extra",
        "/viz restore 0",
        "/viz restore -1",
        "/viz restore abc",
        "/viz restore previous extra",
        "/viz restore 1 extra",
        "/viz undo extra",
        "/viz export jpg",
        "/viz export tif",
        "/viz export svg extra",
        "/viz export svg png",
        "/vizfoo history",
    ],
)
def test_translate_viz_slash_command_usage_for_help_and_invalid(text):
    result = translate_visualization_slash_command(text)
    assert result["action"] == "usage"
    assert "/viz" in result["text"]
    for token in ("history", "restore", "export"):
        assert token in result["text"]
    assert not result.get("content")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/viz history", "查看图表历史"),
        ("/viz list", "查看图表历史"),
        ("/viz HISTORY", "查看图表历史"),
        ("/viz restore", "恢复到上一版"),
        ("/viz restore previous", "恢复到上一版"),
        ("/viz restore PREVIOUS", "恢复到上一版"),
        ("/viz undo", "恢复到上一版"),
        ("/viz restore 1", "恢复到第 1 版"),
        ("/viz restore 12", "恢复到第 12 版"),
        ("/viz export", "导出当前图表为 SVG"),
        ("/viz export svg", "导出当前图表为 SVG"),
        ("/viz export SVG", "导出当前图表为 SVG"),
        ("/viz export png", "导出当前图表为 PNG"),
        ("/viz export pdf", "导出当前图表为 PDF"),
        ("/viz export tiff", "导出当前图表为 TIFF"),
    ],
)
def test_translate_viz_slash_command_valid_translations(text, expected):
    result = translate_visualization_slash_command(text)
    assert result == {"action": "message", "content": expected}


@pytest.mark.parametrize(
    ("text", "control", "args"),
    [
        ("/viz history", VisualizationControl.LIST_VERSIONS, {}),
        ("/viz list", VisualizationControl.LIST_VERSIONS, {}),
        ("/viz restore", VisualizationControl.RESTORE_VERSION, {"previous": True}),
        (
            "/viz restore previous",
            VisualizationControl.RESTORE_VERSION,
            {"previous": True},
        ),
        ("/viz undo", VisualizationControl.RESTORE_VERSION, {"previous": True}),
        (
            "/viz restore 3",
            VisualizationControl.RESTORE_VERSION,
            {"version_number": 3},
        ),
        ("/viz export", VisualizationControl.EXPORT, {"format": "svg"}),
        ("/viz export svg", VisualizationControl.EXPORT, {"format": "svg"}),
        ("/viz export png", VisualizationControl.EXPORT, {"format": "png"}),
        ("/viz export pdf", VisualizationControl.EXPORT, {"format": "pdf"}),
        ("/viz export tiff", VisualizationControl.EXPORT, {"format": "tiff"}),
    ],
)
def test_translated_viz_content_uses_existing_parser_controls(text, control, args):
    translated = translate_visualization_slash_command(text)
    assert translated["action"] == "message"
    intent = parse_visualization_intent(translated["content"], chart_type="volcano")
    assert intent.control is control
    assert intent.control_args == args


# ---------------------------------------------------------------------------
# Classic shell integration
# ---------------------------------------------------------------------------


def _classic_console():
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=200,
        force_terminal=False,
        color_system=None,
        highlight=False,
    )
    return console, stream


def test_classic_viz_commands_repl_history_export_restore_and_invalid(viz_env):
    from bioa.ui.classic import CLASSIC_HELP, ClassicCLI

    env = viz_env
    console, stream = _classic_console()
    cli = ClassicCLI(
        settings=env.settings,
        project=resolve_project(env.project.name),
        console=console,
    )
    assert "/viz" in ClassicCLI._SLASH_COMMANDS
    assert "/viz" in CLASSIC_HELP

    # initial_content path (used by embedders) + scripted prompts (piped-like).
    prompts = iter(
        [
            "/viz export svg",
            "/viz restore previous",
            "/viz restore 2",
            "/exit",
        ]
    )
    cli._prompt = lambda: next(prompts)
    rc = cli.run_repl(initial_content="/viz history")
    assert rc == 0
    output = stream.getvalue()

    # /viz history via initial_content lists versions with IDs.
    assert env.viz_id in output
    assert "v1" in output and "v2" in output
    assert "分支" in output
    assert "AnalysisResult: res-de-1" in output

    # /viz export svg exports an independent SVG copy with IDs in message.
    assert "已导出当前图表为 SVG" in output
    exported = [
        p
        for p in env.tmp_path.rglob("*.svg")
        if "visualizations_exports" in p.parts and p.name.endswith("_v2.svg")
    ]
    assert len(exported) == 1
    assert exported[0].read_bytes() == env.canonical_v2.read_bytes()
    assert str(exported[0]) in output
    assert f"Visualization: {env.viz_id} v2" in output

    # /viz restore previous restores v1 without creating a version, then
    # /viz restore 2 restores v2 without creating a version.
    assert "已恢复到 v1" in output
    assert "已恢复到 v2" in output
    assert len(_versions(env)) == 2
    assert _current_version_number(env) == 2

    # Immutable sources/result/existing canonical v2 file.
    assert env.source_path.read_bytes() == env.source_bytes
    assert env.result_json_path.read_bytes() == env.result_bytes
    assert env.canonical_v2.read_bytes().startswith(b"<?xml")

    # Invalid command prints usage only: no turn, no version mutation.
    before_messages = len(history(env.project_id))
    before_versions = [(v.id, v.version_number) for v in _versions(env)]
    usage_console, usage_stream = _classic_console()
    cli.console = usage_console
    cli._handle_command("/viz export jpg")
    usage_out = usage_stream.getvalue()
    assert "用法：/viz" in usage_out
    assert "export" in usage_out
    assert len(history(env.project_id)) == before_messages
    assert [(v.id, v.version_number) for v in _versions(env)] == before_versions
    assert _current_version_number(env) == 2

    # /viz and /viz help likewise stay local.
    for command in ("/viz", "/viz help", "/viz restore 0"):
        before_messages = len(history(env.project_id))
        local_console, local_stream = _classic_console()
        cli.console = local_console
        cli._handle_command(command)
        assert "用法：/viz" in local_stream.getvalue()
        assert len(history(env.project_id)) == before_messages
        assert [(v.id, v.version_number) for v in _versions(env)] == before_versions

    assert env.calls == []


def test_classic_piped_viz_usage_has_no_side_effects(tmp_path):
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "BIOA_ENV": "test",
            "BIOA_DATA_DIR": str(tmp_path / "bioa_data"),
            "BIOA_DATABASE_URL": f"sqlite:///{tmp_path}/bioa.db",
            "BIOA_ALLOWED_DATA_ROOTS": str(tmp_path),
            "BIOA_SKILLS_DIR": str(SKILLS_DIR),
            "BIOA_LLM_PROVIDER": "disabled",
            "BIOA_LLM_BASE_URL": "",
            "BIOA_LLM_MODEL": "",
            "BIOA_LLM_API_KEY": "",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", str(data_dir), "--classic"],
        cwd=Path("/tmp"),
        env=env,
        input="/viz\n/viz export jpg\n/exit\n",
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "用法：/viz" in proc.stdout


# ---------------------------------------------------------------------------
# TUI integration
# ---------------------------------------------------------------------------


def _plain(renderable) -> str:
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=200,
        force_terminal=False,
        color_system=None,
        highlight=False,
    )
    console.print(renderable)
    return stream.getvalue()


async def _wait_idle(app, pilot, timeout: float = 120.0) -> None:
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


async def _submit(app, pilot, text: str) -> None:
    app.composer.focus()
    app.composer.load_text(text)
    await pilot.pause(0.05)
    await pilot.press("enter")
    await _wait_idle(app, pilot)


@pytest.mark.asyncio
async def test_tui_viz_slash_commands(viz_env):
    from bioa.ui.tui import COMMAND_SPECS, BioAApp
    from bioa.ui.widgets import AssistantMessage, SystemMessage

    env = viz_env
    assert any(
        spec[0] == "/viz"
        and "history" in spec[1]
        and "restore" in spec[1]
        and "export" in spec[1]
        for spec in COMMAND_SPECS
    )

    app = BioAApp(settings=env.settings, project=resolve_project(env.project.name))
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        # Registered in slash autocomplete.
        app.composer.focus()
        app.composer.load_text("/vi")
        await pilot.pause(0.1)
        assert app.slash_menu.display is True
        assert "/viz" in app._slash_ids
        app.composer.load_text("")
        await pilot.pause(0.05)

        def _assistant_texts() -> list[str]:
            return [
                child.plain_text()
                for child in app.conversation.children
                if isinstance(child, AssistantMessage)
            ]

        def _system_texts() -> list[str]:
            return [
                child.plain_text()
                for child in app.conversation.children
                if isinstance(child, SystemMessage)
            ]

        # Local usage: no turn, no version/message mutation.
        _submit_usage = _submit
        messages_before = len(history(env.project_id))
        versions_before = [(v.id, v.version_number) for v in _versions(env)]
        assistant_before = len(_assistant_texts())
        transcript_before = len(app.conversation.children)
        await _submit_usage(app, pilot, "/viz")
        await _submit_usage(app, pilot, "/viz help")
        await _submit_usage(app, pilot, "/viz export jpg")
        await _submit_usage(app, pilot, "/viz restore abc")
        assert len(history(env.project_id)) == messages_before
        assert len(_assistant_texts()) == assistant_before
        usage_systems = [
            text for text in _system_texts() if "用法：/viz" in text
        ]
        assert len(usage_systems) == 4
        assert len(app.conversation.children) >= transcript_before + 4
        assert [(v.id, v.version_number) for v in _versions(env)] == versions_before

        # /viz history runs the normal turn and renders versions/IDs.
        await _submit_usage(app, pilot, "/viz history")
        histories = _assistant_texts()
        assert histories
        history_text = histories[-1]
        assert env.viz_id in history_text
        assert "v1" in history_text and "v2" in history_text
        assert "分支" in history_text
        assert "AnalysisResult: res-de-1" in history_text
        assert "执行成功" in history_text
        assert len(_versions(env)) == 2

        # /viz export svg exports an independent copy and shows paths/IDs.
        await _submit_usage(app, pilot, "/viz export svg")
        export_text = _assistant_texts()[-1]
        assert "已导出当前图表为 SVG" in export_text
        assert env.viz_id in export_text
        assert "v2" in export_text
        assert "AnalysisResult: res-de-1" in export_text
        exported = [
            p
            for p in env.tmp_path.rglob("*.svg")
            if "visualizations_exports" in p.parts and p.name.endswith("_v2.svg")
        ]
        assert len(exported) == 1
        assert exported[0].read_bytes() == env.canonical_v2.read_bytes()
        assert str(exported[0]) in export_text
        assert len(_versions(env)) == 2

        # /viz restore previous restores v1 (no new version row).
        await _submit_usage(app, pilot, "/viz restore previous")
        restore_text = _assistant_texts()[-1]
        assert "已恢复到 v1" in restore_text
        assert env.viz_id in restore_text
        assert "执行成功" in restore_text
        assert len(_versions(env)) == 2
        assert _current_version_number(env) == 1

        # /viz restore 2 restores the numbered version.
        await _submit_usage(app, pilot, "/viz restore 2")
        restore2_text = _assistant_texts()[-1]
        assert "已恢复到 v2" in restore2_text
        assert len(_versions(env)) == 2
        assert _current_version_number(env) == 2

        assert env.source_path.read_bytes() == env.source_bytes
        assert env.result_json_path.read_bytes() == env.result_bytes

        # Invalid subcommand after real turns still creates no turn/version.
        messages_before = len(history(env.project_id))
        versions_before = [(v.id, v.version_number) for v in _versions(env)]
        assistant_before = len(_assistant_texts())
        await _submit_usage(app, pilot, "/viz bogus")
        assert len(history(env.project_id)) == messages_before
        assert len(_assistant_texts()) == assistant_before
        assert any("用法：/viz" in text for text in _system_texts())
        assert [(v.id, v.version_number) for v in _versions(env)] == versions_before

    assert env.calls == []
