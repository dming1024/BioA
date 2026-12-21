"""Tests for project-folder output layout and legacy workspace migration."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from sqlalchemy import select

from bioa.core.config import Settings
from bioa.execution.workspace import (
    RESULTS_MARKER,
    resolve_project_output_root,
)
from bioa.services import create_project, init_runtime, project_view, send_message
from bioa.db import models
from bioa.db import base as db_base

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


def test_results_written_into_project_results_folder(tmp_path):
    data_dir = tmp_path / "project"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("proj_out", str(data_dir))

    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval"
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant

    results_root = data_dir / "BioA_results"
    assert (results_root / RESULTS_MARKER).is_file()
    paths = {a["artifact"]: Path(a["path"]).resolve() for a in turn.artifacts}
    assert set(paths) == {"de_result", "de_summary", "volcano"}
    for path in paths.values():
        assert results_root.resolve() in path.parents, path
    assert paths["de_result"] == (
        results_root / "differential_expression" / "DE_result.csv"
    ).resolve()
    assert paths["volcano"].parent == (
        results_root / "differential_expression"
    ).resolve()
    # Run archive stays in the installation data directory.
    runs_dir = (
        Path(settings.data_dir) / "workspaces" / project.id / "_runs"
    )
    assert runs_dir.is_dir() and any(p.is_dir() for p in runs_dir.iterdir())

    # Generated results must not be re-discovered as project input files.
    view = project_view(project.id, settings)
    assert {f["name"] for f in view["files"]} == {"counts.csv", "group.csv"}
    # Even a file placed inside the results directory is ignored by discovery.
    (results_root / "fake_counts.csv").write_text(
        "gene,S1,S2\ng1,1,2\ng2,3,4\n", encoding="utf-8"
    )
    view2 = project_view(project.id, settings)
    assert "fake_counts.csv" not in {f["name"] for f in view2["files"]}


def test_output_mode_app_keeps_legacy_workspace(tmp_path):
    data_dir = tmp_path / "project"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path, output_mode="app")
    init_runtime(settings)
    project = create_project("proj_app", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    legacy = (
        Path(settings.data_dir)
        / "workspaces"
        / project.id
        / "outputs"
        / "differential_expression"
        / "DE_result.csv"
    )
    assert legacy.is_file()
    assert not (data_dir / "BioA_results").exists()


def test_resolve_project_output_root_falls_back_when_not_writable(tmp_path, monkeypatch):
    data_dir = tmp_path / "ro"
    data_dir.mkdir()
    monkeypatch.setattr("bioa.execution.workspace.os.access", lambda *a, **k: False)
    assert resolve_project_output_root(data_dir) is None
    assert resolve_project_output_root(
        data_dir, mode="project", create=True
    ) is None
    assert resolve_project_output_root(tmp_path, mode="app") is None
    assert resolve_project_output_root(None) is None
    assert resolve_project_output_root(data_dir / "missing", create=True) is None


def test_legacy_workspace_outputs_are_migrated_on_next_turn(tmp_path):
    data_dir = tmp_path / "project"
    _write_fixtures(data_dir)
    legacy_settings = _settings(tmp_path, output_mode="app")
    init_runtime(legacy_settings)
    project = create_project("proj_migrate", str(data_dir))
    send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=legacy_settings,
    )
    turn = send_message(project.id, content="确认", settings=legacy_settings)
    assert turn.state == "completed", turn.assistant
    old_path = Path(
        next(a["path"] for a in turn.artifacts if a["artifact"] == "de_result")
    )
    assert old_path.is_file()
    assert "BioA_results" not in old_path.parts

    # Switch to default project output mode; the next conversation turn
    # migrates artifacts, memory references and message payloads.
    settings = _settings(tmp_path, output_mode="project")
    from bioa.services import init_runtime as reinit

    reinit(settings)
    turn = send_message(project.id, content="查看有哪些产物", settings=settings)
    new_path = (
        data_dir / "BioA_results" / "differential_expression" / "DE_result.csv"
    ).resolve()
    assert new_path.is_file()

    view = project_view(project.id, settings)
    artifact_paths = {Path(a["path"]).resolve() for a in view["artifacts"]}
    assert new_path in artifact_paths
    assert old_path.resolve() not in artifact_paths
    with db_base.SessionLocal() as db:
        ctx = db.execute(
            select(models.ProjectContext).where(
                models.ProjectContext.project_id == project.id,
                models.ProjectContext.field_key == "latest_artifact:de_result",
            )
        ).scalar_one()
        assert ctx.value_json["value"]["path"] == str(new_path)
        msgs = list(
            db.execute(
                select(models.ProjectMessage).where(
                    models.ProjectMessage.project_id == project.id
                )
            ).scalars()
        )
        assert all(str(old_path) not in m.content for m in msgs)
