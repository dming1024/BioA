from pathlib import Path

import pytest
from sqlalchemy import select

from bioa.agent.memory import upsert_project_field
from bioa.core.config import Settings
from bioa.db import base as db_base
from bioa.db.models import (
    Artifact,
    ProjectFile,
    ProjectMessage,
    ProjectContext,
    Task,
)
from bioa.services import (
    create_project,
    delete_project,
    init_runtime,
    input_history_file,
    list_projects,
    project_cleanup_preview,
    reset_project,
)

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


def _seed_project(settings: Settings, name: str, tmp_path: Path):
    data_root = tmp_path / f"{name}_data"
    data_root.mkdir(parents=True, exist_ok=True)
    raw = data_root / "counts.csv"
    raw.write_text("gene,S1\ng1,10\n")
    results = data_root / "BioA_results"
    results.mkdir()
    (results / "de_result.csv").write_text("gene,logFC\ng1,1\n")
    project = create_project(name, str(data_root))
    with db_base.SessionLocal() as db:
        task = Task(project_id=project.id, title="demo", analysis_type="demo", state="completed")
        db.add(task)
        db.flush()
        db.add(
            ProjectMessage(
                project_id=project.id,
                task_id=task.id,
                role="user",
                message_type="text",
                content="hello",
            )
        )
        db.add(Artifact(task_id=task.id, kind="table", path=str(results / "de_result.csv")))
        db.add(
            ProjectFile(
                project_id=project.id,
                path=str(raw),
                rel_path="counts.csv",
                role="counts",
            )
        )
        upsert_project_field(db, project_id=project.id, key="param:method", value="edger")
        db.commit()
        task_id = task.id
    history = input_history_file(settings, project.id)
    assert history is not None
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text('["hello"]', encoding="utf-8")
    workspace = Path(settings.data_dir) / "workspaces" / project.id
    workspace.mkdir(parents=True)
    (workspace / "run.log").write_text("log")
    return project, task_id, data_root, results, history, workspace


def test_cleanup_preview_counts_and_paths(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project, _task_id, data_root, _results, history, workspace = _seed_project(
        settings, "preview", tmp_path
    )
    preview = project_cleanup_preview("preview", settings)
    assert preview.project_id == project.id
    assert preview.name == "preview"
    assert preview.messages == 1
    assert preview.tasks == 1
    assert preview.artifacts == 1
    assert preview.contexts >= 1
    assert preview.project_files == 1
    assert preview.input_history_path == str(history)
    assert preview.input_history_exists is True
    assert preview.workspace_exists is True
    assert preview.results_path == str(data_root / "BioA_results")
    assert preview.results_exists is True
    assert str(workspace) == preview.workspace_path

    with pytest.raises(LookupError):
        project_cleanup_preview("missing", settings)


def test_delete_project_clears_db_and_app_files_but_keeps_raw_data(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project, task_id, data_root, results, history, workspace = _seed_project(
        settings, "doomed", tmp_path
    )
    other = create_project("keep")

    result = delete_project("doomed", settings=settings)
    assert result.action == "delete"
    assert result.project_id == project.id
    assert result.removed_messages == 1
    assert result.removed_tasks == 1
    assert result.removed_artifacts == 1
    assert result.preserved_results_dir == str(results)
    assert result.removed_results_dir is None

    remaining = {p.name for p in list_projects()}
    assert remaining == {"keep"}
    assert {p.id for p in list_projects()} == {other.id}
    assert not history.exists()
    assert not workspace.exists()
    assert results.is_dir()  # generated results preserved by default
    assert (data_root / "counts.csv").is_file()  # raw data untouched

    with db_base.SessionLocal() as db:
        for model in (ProjectMessage, Task, Artifact, ProjectFile, ProjectContext):
            rows = db.execute(
                select(model).where(
                    model.task_id == task_id
                    if hasattr(model, "task_id")
                    else model.project_id == project.id
                )
            ).all()
            assert rows == []


def test_delete_project_with_purge_results_removes_only_results_dir(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project, _task_id, data_root, results, _history, _workspace = _seed_project(
        settings, "purge", tmp_path
    )
    result = delete_project(project.id, settings=settings, purge_results=True)
    assert result.removed_results_dir == str(results)
    assert result.preserved_results_dir is None
    assert not results.exists()
    assert (data_root / "counts.csv").is_file()
    assert all(p.name != "purge" for p in list_projects())


def test_reset_project_keeps_project_and_data_root_but_clears_state(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project, task_id, data_root, results, history, workspace = _seed_project(
        settings, "resettable", tmp_path
    )
    result = reset_project("resettable", settings=settings)
    assert result.action == "reset"
    assert result.removed_messages == 1
    assert result.removed_tasks == 1
    assert result.removed_artifacts == 1
    assert result.preserved_results_dir == str(results)

    projects = list_projects()
    assert len(projects) == 1
    assert projects[0].id == project.id
    assert projects[0].data_root == str(data_root)
    assert not history.exists()
    assert not workspace.exists()
    assert results.is_dir()
    assert (data_root / "counts.csv").is_file()

    preview = project_cleanup_preview(project.id, settings)
    assert preview.messages == 0
    assert preview.tasks == 0
    assert preview.artifacts == 0
    assert preview.project_files == 0
    assert preview.pending is False
    assert preview.contexts == 1  # preserved confirmed data_root memory

    with db_base.SessionLocal() as db:
        rows = db.execute(
            select(ProjectMessage).where(ProjectMessage.project_id == project.id)
        ).all()
        assert rows == []
        ctx = db.execute(
            select(ProjectContext).where(
                ProjectContext.project_id == project.id,
                ProjectContext.field_key == "data_root",
            )
        ).scalar_one_or_none()
        assert ctx is not None
        assert ctx.value_json["value"] == str(data_root)
        assert db.get(Task, task_id) is None


def test_reset_latest_project_without_name_and_purge_results(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    first, *_ = _seed_project(settings, "first", tmp_path)
    second, _task_id, _root, results, _hist, _ws = _seed_project(
        settings, "second", tmp_path
    )
    result = reset_project(None, settings=settings, purge_results=True)
    assert result.project_id == second.id
    assert result.removed_results_dir == str(results)
    assert not results.exists()
    names = {p.name for p in list_projects()}
    assert names == {"first", "second"}
    assert all(p.id != first.id or p.name == "first" for p in list_projects())
