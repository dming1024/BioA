"""Unified project state view and deterministic resume resolution."""

from __future__ import annotations

import csv
from pathlib import Path

from bioa.agent.project_state import (
    ProjectStateView,
    build_project_state,
    is_resume_request,
    resume_decision,
)
from bioa.core.config import Settings
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots="",
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
        output_mode="project",
    )


def _write_fixtures(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    treated = {"S4", "S5", "S6"}
    genes = [f"g{i:02d}" for i in range(1, 31)]
    with (root / "counts.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for idx, g in enumerate(genes, start=1):
            base = 40 + (idx * 17) % 50
            w.writerow([
                g,
                *[
                    int(base * (8 if (s in treated and idx == 1) else 1))
                    for s in samples
                ],
            ])
    with (root / "group.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples:
            w.writerow([s, "treated" if s in treated else "control"])


def test_resume_request_detection_and_priority():
    registry = discover(SKILLS_DIR)
    pending = {"skill": "explore_data", "task_id": "t1", "state": "awaiting_execution_approval"}
    assert is_resume_request("继续", pending=pending, registry=registry)
    assert is_resume_request("继续跑数据质控探索", pending=pending, registry=registry)
    assert is_resume_request("恢复刚才的分析", pending=pending, registry=registry)
    # Explicit different skill must not be hijacked by pending confirmation.
    assert not is_resume_request("继续做差异分析", pending=pending, registry=registry)
    assert not is_resume_request("重新开始", pending=pending, registry=registry)
    assert not is_resume_request("继续", pending=None, registry=registry)
    assert is_resume_request(
        "继续", pending=None, registry=registry, workflow_status="failed"
    )

    view = ProjectStateView(
        project_id="p", pending=pending, pending_kind="proposal",
        workflow={"id": "wf1", "status": "failed"},
    )
    assert resume_decision(view)["kind"] == "pending_proposal"
    view.pending = None
    view.pending_kind = None
    assert resume_decision(view)["kind"] == "workflow_checkpoint"
    view.workflow = {"id": "wf1", "status": "completed"}
    assert resume_decision(view)["kind"] == "none"


def test_side_question_preserves_pending_then_resume_confirms(tmp_path):
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("state_resume_proj", str(data_dir))

    turn = send_message(project.id, content="先做数据质控探索", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "explore_data"
    assert turn.proposal is not None

    side = send_message(project.id, content="当前做到哪一步了？", settings=settings)
    assert side.intent == "question"
    assert side.state == "awaiting_execution_approval"

    view = build_project_state(_db(), project.id)
    assert view.pending is not None
    assert view.pending_kind == "proposal"
    assert view.resume["kind"] == "pending_proposal"
    assert view.resume["skill"] == "explore_data"
    assert view.inputs  # durable input paths are visible in the graph view

    resumed = send_message(
        project.id, content="继续跑数据质控探索", settings=settings
    )
    assert resumed.state == "completed", resumed.assistant
    assert resumed.skill == "explore_data"
    assert resumed.execution and resumed.execution.get("ok") is True


def _db():
    from bioa.db import base as db_base

    return db_base.SessionLocal()
