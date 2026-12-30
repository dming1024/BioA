"""B1 WP2-D: conversational visualization flow in project chat.

All tests use temporary directories and SQLite only.  The flow must never
invoke R, SkillExecutor or subprocesses and must never mutate the saved
AnalysisResult or source table bytes.
"""

from __future__ import annotations

import csv
import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bioa.agent.memory import (
    add_project_message,
    clear_pending_proposal,
    delete_project_field,
    get_project_value,
    list_project_context,
    list_project_messages,
    upsert_project_field,
)
from bioa.agent.visualization_flow import (
    PENDING_VISUALIZATION_CLARIFICATION_KEY,
    try_handle_visualization_turn,
)
from bioa.core.config import Settings
from bioa.db import base as db_base
from bioa.db.models import Project, Visualization
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.services import create_project, init_runtime, send_message
from bioa.visualization import (
    VisualizationDataRef,
    create_visualization_from_result,
)
from bioa.visualization.versioning import (
    list_versions,
    list_visualizations,
    version_spec,
)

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


@pytest.fixture
def flow_env(tmp_path: Path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_root = tmp_path / "project_data"
    data_root.mkdir()
    project = create_project("viz_flow_project", str(data_root))
    return SimpleNamespace(
        settings=settings,
        project_id=project.id,
        data_root=data_root,
        tmp_path=tmp_path,
        store_root=Path(settings.data_dir) / "workspaces" / project.id,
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


_DE_HEADER = ["gene", "logFC", "pvalue", "padj"]


def _de_rows() -> list[list[str]]:
    rows: list[list[str]] = []
    # 12 significantly up, 8 significantly down, 10 not significant.
    for i in range(1, 13):
        rows.append(
            [f"UP{i:02d}", f"{2.0 + i * 0.1:.2f}", "1e-6", f"{0.001 + i * 0.0001:.4f}"]
        )
    for i in range(1, 9):
        rows.append(
            [f"DN{i:02d}", f"{-2.0 - i * 0.1:.2f}", "2e-6", f"{0.002 + i * 0.0001:.4f}"]
        )
    for i in range(1, 11):
        rows.append([f"NS{i:02d}", "0.10", "0.5", "0.90"])
    return rows


def _write_counts_group(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    with (root / "counts.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *samples])
        for i in range(1, 61):
            row = []
            for j, sample in enumerate(samples):
                value = 40 + (i * 17) % 50
                if sample in {"S4", "S5", "S6"} and i == 1:
                    value *= 8
                elif sample in {"S4", "S5", "S6"} and i == 2:
                    value = max(1, value // 8)
                row.append(int(value))
            writer.writerow([f"g{i:02d}", *row])
    with (root / "group.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for sample in samples:
            writer.writerow(
                [sample, "treated" if sample in {"S4", "S5", "S6"} else "control"]
            )


def _seed_de_result(
    env,
    *,
    result_id: str = "res-de-1",
    bind: bool = True,
    rows: list[list[str]] | None = None,
):
    store_root = env.store_root
    source = store_root / "source" / "DE_result.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    with source.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(_DE_HEADER)
        writer.writerows(rows if rows is not None else _de_rows())
    artifact = ArtifactRecord.from_file("de_result", source, kind="table")
    result = AnalysisResult(
        result_id=result_id,
        project_id=env.project_id,
        skill_name="differential_expression",
        skill_version="0.1.0",
        status="SUCCESS",
        parameters={"contrast": "treated_vs_control", "padj_cutoff": 0.05, "lfc_cutoff": 1.0},
        summary={"padj_cutoff": 0.05, "lfc_cutoff": 1.0, "n_up": 12, "n_down": 8},
        artifacts=[artifact],
    )
    store = ArtifactStore(store_root)
    store.save_result(result)
    if bind:
        with db_base.SessionLocal() as db:
            upsert_project_field(
                db,
                project_id=env.project_id,
                key="latest_result_id:differential_expression",
                value=result_id,
                status="file_verified",
                source="execution",
            )
            upsert_project_field(
                db,
                project_id=env.project_id,
                key="latest_result:differential_expression",
                value={
                    "result_id": result_id,
                    "skill": "differential_expression",
                },
                status="file_verified",
                source="execution",
            )
            db.commit()
    source_bytes = source.read_bytes()
    return SimpleNamespace(
        result=result,
        result_id=result_id,
        artifact=artifact,
        artifact_path=source,
        source_bytes=source_bytes,
        source_sha256="sha256:" + hashlib.sha256(source_bytes).hexdigest(),
        result_json_path=store.results_dir / f"{result_id}.json",
        store=store,
    )


def _context(env) -> dict:
    with db_base.SessionLocal() as db:
        return {
            row.field_key: (
                row.value_json.get("value") if isinstance(row.value_json, dict) else row.value_json
            )
            for row in list_project_context(db, env.project_id)
        }


def _visualizations(env) -> list[Visualization]:
    with db_base.SessionLocal() as db:
        return list_visualizations(db, project_id=env.project_id)


def _versions(env, viz_id: str) -> list[dict]:
    with db_base.SessionLocal() as db:
        out = []
        for version in list_versions(db, viz_id):
            out.append(
                {
                    "id": version.id,
                    "number": version.version_number,
                    "parent": version.parent_version_id,
                    "operation": version.operation,
                    "user_request": version.user_request,
                    "spec": version_spec(version).model_dump(mode="json"),
                    "refs": list(version.output_artifact_refs_json or []),
                    "created_at": version.created_at,
                }
            )
        return out


def _current_version_number(env, viz_id: str) -> int | None:
    with db_base.SessionLocal() as db:
        viz = db.get(Visualization, viz_id)
        return viz.current_version_number if viz is not None else None


def _create_via_chat(env, content: str = "画火山图"):
    turn = send_message(env.project_id, content=content, settings=env.settings)
    assert turn.state == "completed", turn.assistant
    return turn


def _call_flow(env, content: str, *, action: str = "message", attachments=None):
    with db_base.SessionLocal() as db:
        project = db.get(Project, env.project_id)
        return try_handle_visualization_turn(
            db,
            project,
            content=content,
            action=action,
            attachments=dict(attachments or {}),
            settings=env.settings,
            roots=[str(env.data_root), str(env.store_root)],
        )


def _canonical_path_from_turn(turn) -> Path:
    return Path(turn.artifacts[0]["path"])


# ---------------------------------------------------------------------------
# Create v1 readiness + no R
# ---------------------------------------------------------------------------


def test_visualization_create_v1_from_saved_de_result_without_r(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    seeded = _seed_de_result(env)
    result_bytes_before = seeded.result_json_path.read_bytes()

    turn = send_message(env.project_id, content="画火山图", settings=env.settings)

    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    assert turn.message_type == "result"
    assert turn.skill is None
    assert "AnalysisResult: res-de-1" in turn.assistant
    assert "未重新运行分析" in turn.assistant
    assert "未重新运行差异分析" in turn.assistant
    execution = turn.execution
    assert execution["analysis_rerun"] is False
    assert execution["chart_type"] == "volcano"
    assert execution["operation"] == "CREATE_VISUALIZATION"
    assert execution["version_number"] == 1
    assert execution["analysis_result_id"] == "res-de-1"
    viz_id = execution["visualization_id"]
    version_id = execution["version_id"]
    assert viz_id.startswith("viz-")
    assert version_id.startswith("vviz-")
    assert f"Visualization: {viz_id} v1" in turn.assistant

    assert len(turn.artifacts) == 1
    artifact = turn.artifacts[0]
    assert artifact["format"] == "svg"
    assert artifact["kind"] == "figure"
    assert artifact["visualization_id"] == viz_id
    assert artifact["version_id"] == version_id
    assert artifact["version_number"] == 1
    assert artifact["analysis_result_id"] == "res-de-1"
    assert artifact["name"]
    canonical = Path(artifact["path"])
    assert canonical.is_file()
    assert canonical.read_bytes().startswith(b"<?xml")

    vizs = _visualizations(env)
    assert [v.id for v in vizs] == [viz_id]
    assert vizs[0].analysis_result_id == "res-de-1"
    assert vizs[0].chart_type == "volcano"
    assert vizs[0].current_version_number == 1
    versions = _versions(env, viz_id)
    assert len(versions) == 1
    assert versions[0]["operation"] == "CREATE"
    assert versions[0]["parent"] is None

    ctx = _context(env)
    latest = ctx["latest_visualization"]
    assert latest["visualization_id"] == viz_id
    assert latest["chart_type"] == "volcano"
    assert latest["analysis_result_id"] == "res-de-1"
    assert latest["current_version_number"] == 1
    assert latest["current_version_id"] == version_id
    assert latest["updated_at"]
    assert latest["status"] == "file_verified"

    # User and assistant messages are both persisted across the domain commit.
    with db_base.SessionLocal() as db:
        messages = list_project_messages(db, env.project_id)
        assert any(
            m.role == "user" and m.content == "画火山图" for m in messages
        )
        assert any(
            m.role == "agent"
            and m.message_type == "result"
            and f"Visualization: {viz_id} v1" in (m.content or "")
            for m in messages
        )

    # Inputs are read-only; no analysis rerun.
    assert seeded.artifact_path.read_bytes() == seeded.source_bytes
    assert seeded.result_json_path.read_bytes() == result_bytes_before
    assert calls == []


def test_visualization_flow_result_shape_and_context_for_snapshot(flow_env):
    env = flow_env
    _seed_de_result(env)
    _create_via_chat(env)
    with db_base.SessionLocal() as db:
        project = db.get(Project, env.project_id)
        result = try_handle_visualization_turn(
            db,
            project,
            content="画火山图",
            action="message",
            attachments={},
            settings=env.settings,
            roots=[str(env.data_root), str(env.store_root)],
        )
        assert result is not None
        assert result.project_id == env.project_id
        assert result.state == "completed"
        assert result.intent == "visualization"
        assert result.action == "message"
        assert result.skill is None
        assert result.task_id is None
        assert result.assistant.role == "agent"
        assert result.assistant.message_type == "result"
        assert result.question is None
        assert result.missing_fields == []
        assert result.artifacts and "path" in result.artifacts[0]
        assert result.execution["ok"] is True
        assert result.execution["analysis_rerun"] is False
        assert result.context
        keys = {row.field_key for row in result.context}
        assert "latest_visualization" in keys


def test_visualization_create_missing_source_and_pca_unsupported_friendly(flow_env):
    env = flow_env
    turn = send_message(env.project_id, content="画火山图", settings=env.settings)
    assert turn.state == "failed"
    assert turn.execution_ok is False
    assert turn.message_type == "error"
    assert "未找到" in turn.assistant or "没有" in turn.assistant
    assert turn.execution["analysis_rerun"] is False
    assert _visualizations(env) == []
    viz_dir = env.data_root / "BioA_results" / "visualizations"
    assert not list(viz_dir.rglob("*.svg")) if viz_dir.exists() else True

    turn = send_message(env.project_id, content="画 PCA 图", settings=env.settings)
    assert turn.state == "failed"
    assert turn.execution_ok is False
    assert "PCA" in turn.assistant
    assert _visualizations(env) == []


# ---------------------------------------------------------------------------
# Multi-turn immutable updates
# ---------------------------------------------------------------------------


def test_visualization_multi_turn_updates_are_immutable_and_no_r(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    seeded = _seed_de_result(env)
    result_bytes = seeded.result_json_path.read_bytes()
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]
    v1_versions = _versions(env, viz_id)
    canonical_v1 = _canonical_path_from_turn(first)
    canonical_v1_bytes = canonical_v1.read_bytes()

    updates = [
        (
            "Change the upregulated genes to red.",
            "STYLE_UPDATE",
            lambda spec: spec["style"]["up_color"] == "#D62728",
        ),
        (
            "Highlight TP53 and EGFR.",
            "ANNOTATION_UPDATE",
            lambda spec: spec["annotations"]["highlight_genes"] == ["TP53", "EGFR"],
        ),
        (
            "Show only genes with adjusted p-value below 0.01.",
            "DISPLAY_FILTER",
            lambda spec: spec["filters"]["display_only"]["max_padj"] == 0.01,
        ),
        (
            "Change the significance reference line to 0.01.",
            "ANNOTATION_UPDATE",
            lambda spec: spec["annotations"]["reference_lines"]["padj_threshold"]
            == 0.01,
        ),
        (
            "Label the top 10 upregulated genes.",
            "ANNOTATION_UPDATE",
            lambda spec: spec["annotations"]["top_n_up"] == 10,
        ),
    ]
    snapshots = [v1_versions]
    for expected_number, (text, operation, check) in enumerate(updates, start=2):
        turn = send_message(env.project_id, content=text, settings=env.settings)
        assert turn.state == "completed", (text, turn.assistant)
        assert turn.execution_ok is True
        assert turn.execution["analysis_rerun"] is False
        assert turn.execution["visualization_id"] == viz_id
        assert turn.execution["version_number"] == expected_number
        assert turn.execution["operation"] == operation
        assert turn.execution["chart_type"] == "volcano"
        assert f"Visualization: {viz_id} v{expected_number}" in turn.assistant
        assert "AnalysisResult: res-de-1" in turn.assistant
        assert "未重新运行分析" in turn.assistant
        versions = _versions(env, viz_id)
        assert len(versions) == expected_number
        # Old version rows, specs and artifact refs stay byte-for-byte stable.
        for idx, old_snapshot in enumerate(snapshots):
            assert versions[idx] == old_snapshot[0], (text, idx)
        snapshots.append(versions[-1:])
        assert check(versions[-1]["spec"]), (text, versions[-1]["spec"])
        assert versions[-1]["operation"] == operation
        assert versions[-1]["parent"] == versions[-2]["id"]
        assert _context(env)["latest_visualization"]["current_version_number"] == expected_number

    assert canonical_v1.read_bytes() == canonical_v1_bytes
    assert seeded.artifact_path.read_bytes() == seeded.source_bytes
    assert seeded.result_json_path.read_bytes() == result_bytes
    assert calls == []


def test_visualization_multi_turn_chinese_phrases(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    _seed_de_result(env)
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]

    updates = [
        ("把上调基因改成红色", "STYLE_UPDATE", lambda s: s["style"]["up_color"] == "#D62728"),
        (
            "高亮 TP53 和 EGFR",
            "ANNOTATION_UPDATE",
            lambda s: s["annotations"]["highlight_genes"] == ["TP53", "EGFR"],
        ),
        (
            "只显示 padj < 0.01 的基因",
            "DISPLAY_FILTER",
            lambda s: s["filters"]["display_only"]["max_padj"] == 0.01,
        ),
        (
            "把显著性参考线改为 0.01",
            "ANNOTATION_UPDATE",
            lambda s: s["annotations"]["reference_lines"]["padj_threshold"] == 0.01,
        ),
        (
            "标记上调基因前 10 个",
            "ANNOTATION_UPDATE",
            lambda s: s["annotations"]["top_n_up"] == 10,
        ),
    ]
    for expected_number, (text, operation, check) in enumerate(updates, start=2):
        turn = send_message(env.project_id, content=text, settings=env.settings)
        assert turn.state == "completed", (text, turn.assistant)
        assert turn.execution["version_number"] == expected_number
        assert turn.execution["operation"] == operation
        versions = _versions(env, viz_id)
        assert len(versions) == expected_number
        assert check(versions[-1]["spec"]), (text, versions[-1]["spec"])
    assert calls == []


# ---------------------------------------------------------------------------
# Restore / list versions / branch semantics
# ---------------------------------------------------------------------------


def test_visualization_restore_list_versions_branch_and_no_previous(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    _seed_de_result(env)
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]
    send_message(
        env.project_id,
        content="Change the upregulated genes to red.",
        settings=env.settings,
    )
    send_message(
        env.project_id, content="Highlight TP53 and EGFR.", settings=env.settings
    )
    versions = _versions(env, viz_id)
    assert [v["number"] for v in versions] == [1, 2, 3]
    v2_id = versions[1]["id"]

    listed = send_message(env.project_id, content="查看图表历史", settings=env.settings)
    assert listed.state == "completed", listed.assistant
    assert listed.execution["operation"] == "LIST_VERSIONS"
    assert listed.execution["analysis_rerun"] is False
    assert listed.execution["version_number"] == 3
    text = listed.assistant
    for token in ("v1", "v2", "v3", "parent", "CREATE", "STYLE_UPDATE", "ANNOTATION_UPDATE", "当前", "分支"):
        assert token in text, token
    assert len(_versions(env, viz_id)) == 3

    restored = send_message(
        env.project_id, content="恢复到上一版", settings=env.settings
    )
    assert restored.state == "completed", restored.assistant
    assert restored.execution["operation"] == "RESTORE_VERSION"
    assert restored.execution["visualization_id"] == viz_id
    assert restored.execution["version_number"] == 2
    assert restored.execution["analysis_rerun"] is False
    assert f"Visualization: {viz_id} v2" in restored.assistant
    assert "v2" in restored.assistant
    # Restore never creates a new version row.
    assert len(_versions(env, viz_id)) == 3
    assert _current_version_number(env, viz_id) == 2
    assert _context(env)["latest_visualization"]["current_version_number"] == 2

    # A new update after restore branches from the restored version v2.
    branched = send_message(
        env.project_id, content="把下调基因改成蓝色", settings=env.settings
    )
    assert branched.state == "completed", branched.assistant
    assert branched.execution["version_number"] == 4
    versions = _versions(env, viz_id)
    assert len(versions) == 4
    assert versions[3]["parent"] == v2_id
    assert versions[2]["parent"] == v2_id
    assert versions[2]["operation"] == "ANNOTATION_UPDATE"
    assert versions[3]["operation"] == "STYLE_UPDATE"

    branch_list = send_message(env.project_id, content="list versions", settings=env.settings)
    assert branch_list.state == "completed", branch_list.assistant
    assert "分支" in branch_list.assistant
    assert "v4" in branch_list.assistant

    # A fresh visualization v1 has no previous version to restore.
    second = _create_via_chat(env)
    second_id = second.execution["visualization_id"]
    assert second_id != viz_id
    assert len(_versions(env, second_id)) == 1
    no_prev = send_message(
        env.project_id, content="Restore the previous plot.", settings=env.settings
    )
    assert no_prev.state == "completed", no_prev.assistant
    assert no_prev.execution_ok is True
    assert "没有可恢复的上一版本" in no_prev.assistant
    assert no_prev.execution["analysis_rerun"] is False
    assert no_prev.execution["visualization_id"] == second_id
    assert no_prev.execution["version_number"] == 1
    assert len(_versions(env, second_id)) == 1
    assert _current_version_number(env, second_id) == 1
    assert calls == []


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def test_visualization_export_svg_independent_copy(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    seeded = _seed_de_result(env)
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]
    updated = send_message(
        env.project_id,
        content="Change the upregulated genes to red.",
        settings=env.settings,
    )
    assert updated.state == "completed", updated.assistant
    assert updated.execution["version_number"] == 2
    versions_before = _versions(env, viz_id)
    canonical = Path(updated.artifacts[0]["path"])
    canonical_bytes = canonical.read_bytes()
    result_bytes = seeded.result_json_path.read_bytes()

    turn = send_message(
        env.project_id, content="Export this figure as SVG.", settings=env.settings
    )
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    assert turn.execution["operation"] == "EXPORT"
    assert turn.execution["analysis_rerun"] is False
    assert turn.execution["visualization_id"] == viz_id
    assert turn.execution["version_number"] == 2
    assert f"Visualization: {viz_id} v2" in turn.assistant
    assert "AnalysisResult: res-de-1" in turn.assistant
    assert "未重新运行分析" in turn.assistant

    assert len(turn.artifacts) == 1
    exported = turn.artifacts[0]
    assert exported["format"] == "svg"
    assert exported["exported"] is True
    export_path = Path(exported["path"])
    assert export_path.is_file()
    assert export_path.resolve() != canonical.resolve()
    assert export_path.read_bytes() == canonical_bytes
    assert export_path.parent.name == viz_id
    assert "visualizations_exports" in str(export_path)
    assert export_path.name == f"{viz_id}_v2.svg"

    # Export must not change versions, canonical artifact, or result/source.
    assert _versions(env, viz_id) == versions_before
    assert canonical.read_bytes() == canonical_bytes
    assert seeded.artifact_path.read_bytes() == seeded.source_bytes
    assert seeded.result_json_path.read_bytes() == result_bytes
    latest = _context(env)["latest_visualization"]
    assert latest["visualization_id"] == viz_id
    assert latest["current_version_number"] == 2
    assert latest["operation"] == "EXPORT"

    # Format-only export phrases are recognized as export controls too.
    for phrase in ("导出 SVG", "export SVG"):
        fmt_turn = send_message(
            env.project_id, content=phrase, settings=env.settings
        )
        assert fmt_turn.state == "completed", (phrase, fmt_turn.assistant)
        assert fmt_turn.execution_ok is True
        assert fmt_turn.execution["operation"] == "EXPORT"
        assert fmt_turn.execution["version_number"] == 2
        assert f"Visualization: {viz_id} v2" in fmt_turn.assistant
        assert fmt_turn.artifacts and Path(fmt_turn.artifacts[0]["path"]).is_file()
        assert fmt_turn.artifacts[0]["format"] == "svg"
    assert _versions(env, viz_id) == versions_before
    assert canonical.read_bytes() == canonical_bytes
    assert seeded.artifact_path.read_bytes() == seeded.source_bytes
    assert seeded.result_json_path.read_bytes() == result_bytes
    assert calls == []


# ---------------------------------------------------------------------------
# Threshold clarification
# ---------------------------------------------------------------------------


def test_visualization_threshold_clarification_followups_and_cancel(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    _seed_de_result(env)
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]

    asked = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked.message_type == "question"
    assert asked.state == "interview"
    assert asked.execution_ok is not False
    assert asked.question and "参考线" in asked.question
    assert asked.execution["analysis_rerun"] is False
    assert len(_versions(env, viz_id)) == 1
    pending = _context(env)[PENDING_VISUALIZATION_CLARIFICATION_KEY]
    assert pending["kind"] == "threshold"
    assert pending["visualization_id"] == viz_id
    assert pending["attempts"] == 0

    reference = send_message(env.project_id, content="参考线", settings=env.settings)
    assert reference.state == "completed", reference.assistant
    assert reference.execution["version_number"] == 2
    assert reference.execution["operation"] == "ANNOTATION_UPDATE"
    assert f"Visualization: {viz_id} v2" in reference.assistant
    assert (
        _versions(env, viz_id)[-1]["spec"]["annotations"]["reference_lines"][
            "padj_threshold"
        ]
        == 0.01
    )
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)

    asked_en = send_message(
        env.project_id,
        content="change the significance threshold to 0.01",
        settings=env.settings,
    )
    assert asked_en.message_type == "question"
    assert asked_en.question
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY in _context(env)
    assert len(_versions(env, viz_id)) == 2
    filtered = send_message(env.project_id, content="只显示", settings=env.settings)
    assert filtered.state == "completed", filtered.assistant
    assert filtered.execution["version_number"] == 3
    assert filtered.execution["operation"] == "DISPLAY_FILTER"
    assert (
        _versions(env, viz_id)[-1]["spec"]["filters"]["display_only"]["max_padj"]
        == 0.01
    )
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)

    # Follow-up meaning recalculation returns None so existing analysis flow runs.
    asked_recalc = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked_recalc.message_type == "question"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY in _context(env)
    result = _call_flow(env, "重新计算")
    assert result is None
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert len(_versions(env, viz_id)) == 3

    # Ambiguous follow-up re-asks once, then clears pending to avoid loops.
    reasked = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert reasked.message_type == "question"
    again = send_message(env.project_id, content="随便", settings=env.settings)
    assert again.message_type == "question"
    assert _context(env)[PENDING_VISUALIZATION_CLARIFICATION_KEY]["attempts"] == 1
    assert len(_versions(env, viz_id)) == 3
    cleared = send_message(env.project_id, content="还是随便", settings=env.settings)
    assert cleared.message_type != "question"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert len(_versions(env, viz_id)) == 3

    # Cancel clears a pending visualization clarification and leaves history intact.
    pending_cancel = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert pending_cancel.message_type == "question"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY in _context(env)
    cancelled = send_message(env.project_id, content="取消", settings=env.settings)
    assert cancelled.state == "cancelled"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert len(_versions(env, viz_id)) == 3
    assert calls == []


# ---------------------------------------------------------------------------
# Analysis recalc / generic messages must fall through untouched
# ---------------------------------------------------------------------------


def test_visualization_flow_returns_none_for_recalc_and_generic_messages(flow_env):
    env = flow_env
    _seed_de_result(env)
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]
    before = _versions(env, viz_id)

    for message in (
        "用 FDR 0.01 重新计算显著基因",
        "重新计算",
        "换方法",
        "换 contrast",
        "比较 treated 和 control 做差异分析",
        "比较 treated 和 control 做差异分析，把 g01 标出来",
        "用 FDR 0.05 做差异分析",
        "帮我看看这个结果",
    ):
        result = _call_flow(env, message)
        assert result is None, message
        assert len(_versions(env, viz_id)) == 1
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert _versions(env, viz_id) == before


def test_visualization_flow_no_visualization_generic_messages_return_none(flow_env):
    env = flow_env
    _seed_de_result(env, bind=False)
    with db_base.SessionLocal() as db:
        messages_before = len(list_project_messages(db, env.project_id))
    for message in (
        "比较 treated 和 control 做差异分析",
        "可视化 top 3 差异基因",
        "把火山图换成 Nature 风格",
        "把火山图换成 Nature 风格，把 g01 标出来",
        "我想看看结果",
    ):
        assert _call_flow(env, message) is None, message
    with db_base.SessionLocal() as db:
        assert len(list_project_messages(db, env.project_id)) == messages_before
    assert _visualizations(env) == []
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)


# ---------------------------------------------------------------------------
# Target resolution: ambiguity, explicit id, mismatch and unknown id
# ---------------------------------------------------------------------------


def test_visualization_target_ambiguity_errors_and_explicit_id(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    _seed_de_result(env)
    first = _create_via_chat(env)
    second = _create_via_chat(env)
    viz1 = first.execution["visualization_id"]
    viz2 = second.execution["visualization_id"]
    assert viz1 != viz2

    with db_base.SessionLocal() as db:
        delete_project_field(db, env.project_id, "latest_visualization")
        db.commit()

    ambiguous = send_message(
        env.project_id, content="把上调基因改成红色", settings=env.settings
    )
    assert ambiguous.message_type == "question"
    assert ambiguous.state == "interview"
    assert ambiguous.execution_ok is not False
    assert ambiguous.question and viz1 in ambiguous.question and viz2 in ambiguous.question
    assert ambiguous.question.count("？") <= 1
    assert len(_versions(env, viz1)) == 1
    assert len(_versions(env, viz2)) == 1

    # Answering with an explicit viz id resolves and replays the original request.
    chosen = send_message(
        env.project_id,
        content=f"把 {viz2} 的上调基因改成红色",
        settings=env.settings,
    )
    assert chosen.state == "completed", chosen.assistant
    assert chosen.execution["visualization_id"] == viz2
    assert chosen.execution["version_number"] == 2
    assert chosen.execution["operation"] == "STYLE_UPDATE"
    assert len(_versions(env, viz1)) == 1
    assert len(_versions(env, viz2)) == 2
    assert _versions(env, viz2)[-1]["spec"]["style"]["up_color"] == "#D62728"

    # Unknown explicit viz id is a friendly error, not an exception.
    unknown = send_message(
        env.project_id,
        content="把 viz-deadbeef 的上调基因改成红色",
        settings=env.settings,
    )
    assert unknown.state == "failed"
    assert unknown.execution_ok is False
    assert "viz-deadbeef" in unknown.assistant
    assert "未找到" in unknown.assistant or "不存在" in unknown.assistant
    assert len(_versions(env, viz1)) == 1
    assert len(_versions(env, viz2)) == 2

    # Explicit chart mismatch / PCA target without a PCA visualization.
    mismatch = send_message(
        env.project_id, content="导出 PCA 图表", settings=env.settings
    )
    assert mismatch.state == "failed"
    assert "PCA" in mismatch.assistant
    assert len(_versions(env, viz1)) == 1
    assert len(_versions(env, viz2)) == 2

    unsupported_create = send_message(
        env.project_id, content="画 PCA 图", settings=env.settings
    )
    assert unsupported_create.state == "failed"
    assert "PCA" in unsupported_create.assistant
    assert len(_visualizations(env)) == 2

    change = send_message(
        env.project_id, content="把火山图改成 PCA", settings=env.settings
    )
    assert change.state == "failed"
    assert "PCA" in change.assistant
    assert len(_versions(env, viz2)) == 2
    assert calls == []


def test_visualization_target_resolves_from_result_binding_without_latest_memory(flow_env):
    env = flow_env
    seeded = _seed_de_result(env)
    with db_base.SessionLocal() as db:
        viz, version = create_visualization_from_result(
            db,
            project_id=env.project_id,
            store_root=env.store_root,
            output_root=env.data_root / "BioA_results",
            chart_type="volcano",
            data_ref=VisualizationDataRef(
                artifact_id=seeded.artifact.artifact_id,
                content_hash=seeded.source_sha256,
                name=seeded.artifact.name,
            ),
            analysis_result_id=seeded.result_id,
            user_request="画火山图",
            allowed_roots=[str(env.data_root), str(env.store_root)],
        )
        db.commit()
        viz_id = viz.id
    assert "latest_visualization" not in _context(env)

    turn = send_message(
        env.project_id, content="把上调基因改成红色", settings=env.settings
    )
    assert turn.state == "completed", turn.assistant
    assert turn.execution["visualization_id"] == viz_id
    assert turn.execution["version_number"] == 2
    assert turn.execution["operation"] == "STYLE_UPDATE"
    assert _versions(env, viz_id)[-1]["spec"]["style"]["up_color"] == "#D62728"
    assert _context(env)["latest_visualization"]["visualization_id"] == viz_id

# ---------------------------------------------------------------------------
# Review fixes: mixed clarification and pending proposal interaction
# ---------------------------------------------------------------------------


def test_visualization_mixed_style_annotation_clarification_followups(flow_env, monkeypatch):
    env = flow_env
    calls = _forbid_r_execution(monkeypatch)
    _seed_de_result(env)
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]
    assert len(_versions(env, viz_id)) == 1

    mixed = send_message(
        env.project_id,
        content="把上调基因改成红色并高亮 TP53",
        settings=env.settings,
    )
    assert mixed.message_type == "question"
    assert mixed.state == "interview"
    assert mixed.execution_ok is not False
    assert mixed.question and "样式" in mixed.question and "标注" in mixed.question
    assert len(_versions(env, viz_id)) == 1
    pending = _context(env)[PENDING_VISUALIZATION_CLARIFICATION_KEY]
    assert pending["kind"] == "generic"
    assert pending["visualization_id"] == viz_id

    style_only = send_message(env.project_id, content="样式", settings=env.settings)
    assert style_only.state == "completed", style_only.assistant
    assert style_only.execution_ok is True
    assert style_only.execution["version_number"] == 2
    assert style_only.execution["operation"] == "STYLE_UPDATE"
    spec2 = _versions(env, viz_id)[-1]["spec"]
    assert spec2["style"]["up_color"] == "#D62728"
    assert "highlight_genes" not in (spec2.get("annotations") or {})
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)

    mixed2 = send_message(
        env.project_id,
        content="把上调基因改成红色并高亮 TP53",
        settings=env.settings,
    )
    assert mixed2.message_type == "question"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY in _context(env)
    annotation_only = send_message(
        env.project_id, content="标注", settings=env.settings
    )
    assert annotation_only.state == "completed", annotation_only.assistant
    assert annotation_only.execution["version_number"] == 3
    assert annotation_only.execution["operation"] == "ANNOTATION_UPDATE"
    spec3 = _versions(env, viz_id)[-1]["spec"]
    assert spec3["annotations"]["highlight_genes"] == ["TP53"]
    assert spec3["style"]["up_color"] == "#D62728"

    # English mixed request asks one question; a clean follow-up request works.
    mixed_en = send_message(
        env.project_id,
        content="change upregulated genes to red and highlight TP53",
        settings=env.settings,
    )
    assert mixed_en.message_type == "question"
    assert len(_versions(env, viz_id)) == 3
    clean = send_message(
        env.project_id, content="把下调基因改成蓝色", settings=env.settings
    )
    assert clean.state == "completed", clean.assistant
    assert clean.execution["version_number"] == 4
    assert clean.execution["operation"] == "STYLE_UPDATE"
    assert _versions(env, viz_id)[-1]["spec"]["style"]["down_color"] == "#1F77B4"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert calls == []


def test_visualization_flow_pending_proposal_interaction_and_confirm(
    flow_env, monkeypatch
):
    env = flow_env
    _write_counts_group(env.data_root)
    _seed_de_result(env)
    first = _create_via_chat(env)
    viz_id = first.execution["visualization_id"]

    # A pending visualization threshold clarification falls through for a new
    # analysis request instead of re-asking and dropping the request.
    asked = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked.message_type == "question"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY in _context(env)
    analysis = send_message(
        env.project_id,
        content="比较 treated 和 control 做差异分析",
        settings=env.settings,
    )
    assert analysis.state == "awaiting_execution_approval", analysis.assistant
    assert analysis.skill == "differential_expression"
    assert analysis.proposal is not None
    assert (
        analysis.proposal.get("params", {}).get("padj_cutoff")
        or analysis.proposal.get("defaults", {}).get("padj_cutoff")
    ) == 0.05
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert len(_versions(env, viz_id)) == 1

    # With a pending proposal, a padj threshold edit modifies the proposal
    # instead of being captured as a visualization clarification.
    modified = send_message(
        env.project_id, content="padj 阈值改为 0.01", settings=env.settings
    )
    assert modified.state == "awaiting_execution_approval", modified.assistant
    assert modified.proposal is not None
    assert modified.proposal["params"]["padj_cutoff"] == 0.01
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert len(_versions(env, viz_id)) == 1

    # "确认" reaches the pending proposal confirmation flow (fake executor keeps
    # this test R-free) rather than re-asking a visualization question.
    import bioa.agent.project_chat as project_chat_module

    confirmed_calls = []

    def _fake_execute(db, **kwargs):
        contract = kwargs["contract"]
        project = kwargs["project"]
        task = kwargs["task"]
        confirmed_calls.append(contract.name)
        clear_pending_proposal(db, project.id)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="result",
            content="confirmed fake execution",
        )
        return project_chat_module.ProjectChatResult(
            project_id=project.id,
            state="completed",
            intent="confirm",
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            execution={"ok": True, "skill": contract.name, "analysis_rerun": True},
            context=list_project_context(db, project.id),
        )

    monkeypatch.setattr(project_chat_module, "_execute_task", _fake_execute)
    confirmed = send_message(env.project_id, content="确认", settings=env.settings)
    assert confirmed_calls == ["differential_expression"]
    assert confirmed.state == "completed", confirmed.assistant
    assert confirmed.assistant == "confirmed fake execution"
    assert len(_versions(env, viz_id)) == 1
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)

    # Without a pending proposal, "确认" still clears a pending viz question
    # rather than re-asking it.
    asked_again = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked_again.message_type == "question"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY in _context(env)
    confirm_without_proposal = send_message(
        env.project_id, content="确认", settings=env.settings
    )
    assert confirm_without_proposal.message_type != "question"
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env)
    assert len(_versions(env, viz_id)) == 1
