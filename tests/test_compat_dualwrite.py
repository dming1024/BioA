"""Beta follow-up D3: legacy compatibility DB dual-write for DE style turns.

For migrated differential-expression style/highlight turns, WP2 visualization
versions remain authoritative while a legacy-compatible projection is written
to DB Artifact/ProvenanceRecord rows, ``latest_artifact:volcano`` memory and
``bioa.visual_metadata/v1`` sidecars.  Scientific source files, AnalysisResult
JSON and ``latest_run`` must stay byte-for-byte / value-for-value unchanged.

All tests use temporary directories and SQLite databases only, and forbid R,
SkillExecutor, runner and subprocess execution.
"""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bioa.agent.memory import (
    get_project_value,
    list_project_context,
    upsert_project_field,
)
from bioa.agent.visualization_flow import ensure_initial_visualization_for_result
from bioa.core.config import Settings
from bioa.db import base as db_base
from bioa.db.models import (
    Artifact,
    Project,
    ProvenanceRecord,
    Task,
    Visualization,
    VisualizationVersion,
)
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.services import create_project, init_runtime, send_message

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

STYLE_REQUEST = "把火山图换成 Nature 风格，把 g01 标出来"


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


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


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


def _de_rows() -> list[list[str]]:
    rows: list[list[str]] = [
        ["TP53", "3.20", "1e-8", "0.0001"],
        ["EGFR", "2.80", "2e-8", "0.0002"],
        ["g01", "4.00", "3e-8", "0.0003"],
        ["g02", "-3.50", "4e-8", "0.0004"],
    ]
    for i in range(5, 17):
        rows.append(
            [f"UP{i:02d}", f"{1.5 + i * 0.05:.2f}", "1e-5", f"{0.001 + i * 0.0001:.4f}"]
        )
    for i in range(17, 25):
        rows.append(
            [f"DN{i:02d}", f"{-1.5 - i * 0.05:.2f}", "2e-5", f"{0.002 + i * 0.0001:.4f}"]
        )
    for i in range(25, 61):
        rows.append([f"NS{i:02d}", "0.05", "0.8", "0.90"])
    return rows


def _context(project_id: str) -> dict:
    with db_base.SessionLocal() as db:
        return {
            row.field_key: (
                row.value_json.get("value")
                if isinstance(row.value_json, dict)
                else row.value_json
            )
            for row in list_project_context(db, project_id)
        }


def _presentation_updates(task_id: str) -> list[ProvenanceRecord]:
    with db_base.SessionLocal() as db:
        return list(
            db.query(ProvenanceRecord)
            .filter_by(task_id=task_id, record_type="presentation_update")
            .all()
        )


def _seed_de_with_initial_viz(tmp_path: Path, *, task_mode: str = "exists"):
    """Seed a post-DE project + initial WP2 volcano v1 without running R."""
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_root = tmp_path / "project_data"
    data_root.mkdir(parents=True, exist_ok=True)
    project = create_project("compat-dualwrite", str(data_root))
    project_id = project.id
    store_root = Path(settings.data_dir) / "workspaces" / project_id

    source = store_root / "source" / "DE_result.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    with source.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj"])
        writer.writerows(_de_rows())
    artifact = ArtifactRecord.from_file("de_result", source, kind="table")
    result_id = "res-de-compat"
    summary = {
        "method": "edger",
        "contrast": "treated_vs_control",
        "expression_type": "counts",
        "inference_type": "confirmatory",
        "n_tested": 60,
        "n_significant": 2,
        "n_up": 1,
        "n_down": 1,
        "padj_cutoff": 0.05,
        "lfc_cutoff": 1.0,
    }
    params = {
        "contrast": "treated_vs_control",
        "method": "edger",
        "expression_type": "counts",
        "min_count": 10,
        "padj_cutoff": 0.05,
        "lfc_cutoff": 1.0,
    }
    result = AnalysisResult(
        result_id=result_id,
        project_id=project_id,
        skill_name="differential_expression",
        skill_version="0.1.0",
        status="SUCCESS",
        parameters=params,
        summary=summary,
        artifacts=[artifact],
        run_id="run-compat-1",
    )
    store = ArtifactStore(store_root)
    store.save_result(result)
    result_json_path = store.results_dir / f"{result_id}.json"

    with db_base.SessionLocal() as db:
        task_id: str | None = None
        if task_mode == "exists":
            task = Task(
                project_id=project_id,
                title="DE style turn",
                analysis_type="differential_expression",
                state="completed",
            )
            db.add(task)
            db.flush()
            task_id = task.id
        elif task_mode == "missing_row":
            task_id = "task-does-not-exist"
        run_value: dict = {
            "run_id": "run-compat-1",
            "skill": "differential_expression",
            "params": params,
            "dataset_id": "ds-compat",
        }
        if task_id is not None:
            run_value["task_id"] = task_id
        upsert_project_field(
            db,
            project_id=project_id,
            key="latest_result_id:differential_expression",
            value=result_id,
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project_id,
            key="latest_result:differential_expression",
            value={
                "result_id": result_id,
                "dataset_id": "ds-compat",
                "skill": "differential_expression",
                "run_id": "run-compat-1",
            },
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project_id,
            key="latest_run:differential_expression",
            value=run_value,
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project_id,
            key="summary:differential_expression",
            value=summary,
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project_id,
            key="params:differential_expression",
            value=params,
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project_id,
            key="last_skill",
            value="differential_expression",
            status="file_verified",
            source="execution",
        )
        db.commit()

    with db_base.SessionLocal() as db:
        project_row = db.get(Project, project_id)
        initial = ensure_initial_visualization_for_result(
            db,
            project_row,
            analysis_result_id=result_id,
            settings=settings,
            roots=[str(data_root), str(store_root)],
            chart_type="volcano",
            user_request="差异分析完成后自动生成初始火山图",
        )
        db.commit()
    assert initial["ok"] is True and initial["created"] is True, initial
    output_root = data_root / "BioA_results"
    output_root.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        settings=settings,
        project_id=project_id,
        data_root=data_root,
        store_root=store_root,
        result_id=result_id,
        result_json_path=result_json_path,
        source_table=source,
        task_id=task_id,
        initial=initial,
        output_root=output_root,
        tmp_path=tmp_path,
    )


def test_legacy_compat_dual_write_db_artifact_provenance_and_sidecars(tmp_path, monkeypatch):
    env = _seed_de_with_initial_viz(tmp_path, task_mode="exists")
    assert env.task_id is not None
    viz_id = env.initial["visualization_id"]
    v1_id = env.initial["version_id"]
    v1_path = Path(env.initial["artifacts"][0]["path"])
    v1_sha = _sha(v1_path)

    # Scientific display-adjacent/source files that must stay untouched.
    de_summary = env.output_root / "de_summary.json"
    de_summary.write_text('{"n_tested": 60, "n_significant": 2}\n', encoding="utf-8")
    counts_before = {
        "result_json": _sha(env.result_json_path),
        "source_table": _sha(env.source_table),
        "de_summary": _sha(de_summary),
    }
    ctx_before = _context(env.project_id)
    latest_run_before = dict(ctx_before["latest_run:differential_expression"])
    summary_before = dict(ctx_before["summary:differential_expression"])

    calls = _forbid_r_execution(monkeypatch)
    turn = send_message(
        env.project_id,
        content=STYLE_REQUEST,
        settings=env.settings,
    )
    assert turn.skill == "differential_expression"
    assert turn.state == "completed", turn.assistant
    assert turn.proposal is None
    ex = turn.execution
    assert ex["ok"] is True
    assert ex["rerendered"] is True
    assert ex["analysis_rerun"] is False
    assert ex["run_id"] == "run-compat-1"
    assert ex["task_id"] == env.task_id
    assert ex["version_number"] == 2
    assert ex["visualization_id"] == viz_id
    version_id = ex["version_id"]

    figs = [a for a in turn.artifacts if a.get("kind") == "figure"]
    assert figs
    canonical_path = Path(figs[0]["path"])
    assert canonical_path.is_file() and canonical_path.suffix == ".svg"
    canonical_sha = _sha(canonical_path)
    canonical_size = canonical_path.stat().st_size

    # --- DB Artifact row -------------------------------------------------
    with db_base.SessionLocal() as db:
        artifact = db.get(Artifact, version_id)
        assert artifact is not None
        assert artifact.id == version_id  # consistent with execution artifact_ids
        assert ex["artifact_ids"] == [version_id]
        assert artifact.task_id == env.task_id
        assert artifact.kind == "figure"
        assert artifact.path == str(canonical_path)
        assert artifact.sha256 == canonical_sha
        assert artifact.size_bytes == canonical_size
        meta = artifact.meta_json or {}
        assert meta["artifact"] == "volcano"
        assert meta["artifact_id"] == version_id
        assert meta["skill"] == "differential_expression"
        assert meta["run_id"] == "run-compat-1"
        assert meta["rerendered"] is True
        assert meta["analysis_rerun"] is False
        assert meta["style"]["theme"] == "nature"
        assert meta["source_result_id"] == env.result_id
        assert meta["source_run_id"] == "run-compat-1"
        assert meta["parent_result_id"] == env.result_id
        assert meta["previous_artifact_id"] == v1_id
        assert meta["previous_checksum"] == v1_sha
        assert meta["rerender_version"] == 1
        assert meta["visualization_id"] == viz_id
        assert meta["version_id"] == version_id
        assert meta["version_number"] == 2
        lineage = meta["lineage"]
        assert lineage["artifact"] == "volcano"
        assert lineage["artifact_id"] == version_id
        assert lineage["previous_artifact_id"] == v1_id
        assert lineage["previous_checksum"] == v1_sha
        assert lineage["parent_result_id"] == env.result_id
        assert lineage["source_result_id"] == env.result_id
        assert lineage["source_run_id"] == "run-compat-1"
        assert lineage["rerender_version"] == 1
        assert lineage["analysis_rerun"] is False
        assert lineage["sha256"] == canonical_sha
        assert lineage["path"] == str(canonical_path)
        assert lineage["visualization_id"] == viz_id
        assert lineage["version_id"] == version_id
        assert lineage["version_number"] == 2
        # Execution lineage mirrors DB lineage.
        assert ex["lineage"][0]["artifact_id"] == version_id
        assert ex["lineage"][0]["previous_artifact_id"] == v1_id
        assert ex["lineage"][0]["previous_checksum"] == v1_sha
        assert ex["lineage"][0]["rerender_version"] == 1
        assert ex["lineage"][0]["analysis_rerun"] is False

    # --- Project memory latest_artifact:volcano --------------------------
    ctx = _context(env.project_id)
    assert ctx["latest_run:differential_expression"] == latest_run_before
    latest_artifact = ctx["latest_artifact:volcano"]
    assert latest_artifact["artifact_id"] == version_id
    assert latest_artifact["artifact"] == "volcano"
    assert latest_artifact["kind"] == "figure"
    assert latest_artifact["path"] == str(canonical_path)
    assert latest_artifact["sha256"] == canonical_sha
    assert latest_artifact["task_id"] == env.task_id
    assert latest_artifact["skill"] == "differential_expression"
    assert latest_artifact["visualization_id"] == viz_id
    assert latest_artifact["version_id"] == version_id
    assert latest_artifact["version_number"] == 2

    # --- DB ProvenanceRecord presentation_update -------------------------
    updates = _presentation_updates(env.task_id)
    assert len(updates) == 1
    payload = updates[0].payload_json or {}
    assert payload["task_id"] == env.task_id
    assert isinstance(payload["updated_at"], str) and payload["updated_at"]
    assert payload["analysis_rerun"] is False
    assert payload["source_result_id"] == env.result_id
    assert payload["source_run_id"] == "run-compat-1"
    assert payload["result_id"] == env.result_id
    assert payload["run_id"] == "run-compat-1"
    assert payload["skill"] == "differential_expression"
    assert payload["style"]["theme"] == "nature"
    assert payload["figures"] == [str(canonical_path)]
    assert payload["artifact_ids"] == [version_id]
    assert payload["lineage"][0]["previous_artifact_id"] == v1_id
    assert payload["lineage"][0]["previous_checksum"] == v1_sha
    assert payload["lineage"][0]["rerender_version"] == 1
    assert payload["parameters"]["style"]["theme"] == "nature"
    assert payload["parameters"]["highlight_genes"] == "g01"
    assert payload["visualization_id"] == viz_id
    assert payload["version_id"] == version_id
    assert payload["version_number"] == 2

    # --- Presentation metadata sidecars ----------------------------------
    sidecar_paths = [
        env.output_root / "metadata.json",
        env.output_root / "metadata_differential_expression.json",
    ]
    for sidecar in sidecar_paths:
        assert sidecar.is_file(), sidecar
        meta_payload = json.loads(sidecar.read_text(encoding="utf-8"))
        assert meta_payload["format"] == "bioa.visual_metadata/v1"
        assert meta_payload["style"]["theme"] == "nature"
        assert meta_payload["highlight_genes"] == ["g01"]
        assert meta_payload["visualization_id"] == viz_id
        assert meta_payload["version_id"] == version_id
        assert meta_payload["version_number"] == 2
        assert meta_payload["analysis_rerun"] is False
        assert meta_payload["figures"]
        fig = meta_payload["figures"][0]
        assert fig["artifact"] == "volcano"
        assert fig["file"] == canonical_path.name
        assert fig["format"] == "svg"
        assert fig["bytes"] == canonical_size
        assert fig["renderer"] == "volcano"
        assert fig["title"] == "火山图"
        analysis = meta_payload["analysis_summary"]
        assert analysis["style"]["theme"] == "nature"
        assert analysis["highlight_genes"] == ["g01"]
        for key in (
            "method",
            "contrast",
            "n_tested",
            "n_significant",
            "n_up",
            "n_down",
            "padj_cutoff",
            "lfc_cutoff",
        ):
            assert analysis[key] == summary_before[key]

    # --- Immutability / scientific state ---------------------------------
    summary_after = ctx["summary:differential_expression"]
    assert summary_after["style"]["theme"] == "nature"
    for key in ("method", "contrast", "n_tested", "n_significant", "n_up", "n_down"):
        assert summary_after[key] == summary_before[key]
    assert ctx["latest_visualization"]["current_version_number"] == 2
    assert ctx["latest_presentation:differential_expression"]["analysis_rerun"] is False
    assert _sha(env.result_json_path) == counts_before["result_json"]
    assert _sha(env.source_table) == counts_before["source_table"]
    assert _sha(de_summary) == counts_before["de_summary"]
    assert calls == []


def test_legacy_compat_second_turn_new_artifact_provenance_and_lineage(tmp_path, monkeypatch):
    env = _seed_de_with_initial_viz(tmp_path, task_mode="exists")
    assert env.task_id is not None
    viz_id = env.initial["visualization_id"]
    v1_id = env.initial["version_id"]
    calls = _forbid_r_execution(monkeypatch)

    first = send_message(env.project_id, content=STYLE_REQUEST, settings=env.settings)
    assert first.state == "completed", first.assistant
    first_ex = first.execution
    v2_id = first_ex["version_id"]
    assert v2_id != v1_id and first_ex["version_number"] == 2
    v2_path = Path(first.artifacts[0]["path"])
    v2_sha = _sha(v2_path)
    v2_bytes = v2_path.read_bytes()
    ctx_after_first = _context(env.project_id)
    latest_run_after_first = dict(ctx_after_first["latest_run:differential_expression"])
    summary_after_first = dict(ctx_after_first["summary:differential_expression"])

    with db_base.SessionLocal() as db:
        first_artifact = db.get(Artifact, v2_id)
        assert first_artifact is not None
        first_artifact_meta = json.loads(json.dumps(first_artifact.meta_json))
    first_updates = _presentation_updates(env.task_id)
    assert len(first_updates) == 1
    first_provenance_payload = json.loads(json.dumps(first_updates[0].payload_json))

    # Second style/highlight turn (relative font edit) -> new immutable v3.
    second = send_message(env.project_id, content="字体大一点", settings=env.settings)
    assert second.state == "completed", second.assistant
    second_ex = second.execution
    assert second_ex["analysis_rerun"] is False
    assert second_ex["version_number"] == 3
    v3_id = second_ex["version_id"]
    assert v3_id not in (v1_id, v2_id)
    v3_path = Path(second.artifacts[0]["path"])
    v3_sha = _sha(v3_path)
    assert v3_path != v2_path

    with db_base.SessionLocal() as db:
        second_artifact = db.get(Artifact, v3_id)
        assert second_artifact is not None
        second_meta = second_artifact.meta_json or {}
        assert second_artifact.task_id == env.task_id
        assert second_artifact.path == str(v3_path)
        assert second_artifact.sha256 == v3_sha
        assert second_artifact.size_bytes == v3_path.stat().st_size
        assert second_meta["artifact"] == "volcano"
        assert second_meta["rerendered"] is True
        assert second_meta["analysis_rerun"] is False
        assert second_meta["style"]["theme"] == "nature"
        assert second_meta["style"]["font_size"] == 18
        assert second_meta["previous_artifact_id"] == v2_id
        assert second_meta["previous_checksum"] == v2_sha
        assert second_meta["rerender_version"] == 2
        assert second_meta["visualization_id"] == viz_id
        assert second_meta["version_id"] == v3_id
        assert second_meta["version_number"] == 3
        second_lineage = second_meta["lineage"]
        assert second_lineage["previous_artifact_id"] == v2_id
        assert second_lineage["previous_checksum"] == v2_sha
        assert second_lineage["rerender_version"] == 2
        assert second_lineage["analysis_rerun"] is False
        # Old immutable artifact row is untouched.
        old_artifact = db.get(Artifact, v2_id)
        assert old_artifact is not None
        assert old_artifact.meta_json == first_artifact_meta
        assert old_artifact.path == str(v2_path)
        assert old_artifact.sha256 == v2_sha
        # Two versioned provenance rows (one per immutable WP2 version).
        updates = (
            db.query(ProvenanceRecord)
            .filter_by(task_id=env.task_id, record_type="presentation_update")
            .all()
        )
        assert len(updates) == 2
        payloads = {u.payload_json.get("version_id"): u.payload_json for u in updates}
        assert set(payloads) == {v2_id, v3_id}
        assert payloads[v2_id] == first_provenance_payload
        assert payloads[v3_id]["analysis_rerun"] is False
        assert payloads[v3_id]["figures"] == [str(v3_path)]
        assert payloads[v3_id]["artifact_ids"] == [v3_id]
        assert payloads[v3_id]["style"]["font_size"] == 18
        assert payloads[v3_id]["lineage"][0]["previous_artifact_id"] == v2_id
        assert payloads[v3_id]["lineage"][0]["previous_checksum"] == v2_sha
        assert payloads[v3_id]["lineage"][0]["rerender_version"] == 2
        assert payloads[v3_id]["visualization_id"] == viz_id
        assert payloads[v3_id]["version_id"] == v3_id
        assert payloads[v3_id]["version_number"] == 3

    ctx = _context(env.project_id)
    # Scientific/legacy run state unchanged across both turns.
    assert ctx["latest_run:differential_expression"] == latest_run_after_first
    summary_after_second = ctx["summary:differential_expression"]
    assert summary_after_second["style"]["theme"] == "nature"
    assert summary_after_second["style"]["font_size"] == 18
    assert summary_after_second["highlight_genes"] == ["g01"]
    for key in ("method", "contrast", "n_tested", "n_significant", "n_up", "n_down"):
        assert summary_after_second[key] == summary_after_first[key]
    assert ctx["latest_visualization"]["current_version_number"] == 3
    latest_presentation = ctx["latest_presentation:differential_expression"]
    assert latest_presentation["analysis_rerun"] is False
    assert latest_presentation["figures"][0]["version_id"] == v3_id

    latest_artifact = ctx["latest_artifact:volcano"]
    assert latest_artifact["artifact_id"] == v3_id
    assert latest_artifact["path"] == str(v3_path)
    assert latest_artifact["sha256"] == v3_sha
    assert latest_artifact["version_id"] == v3_id
    assert latest_artifact["version_number"] == 3

    meta_payload = json.loads(
        (env.output_root / "metadata_differential_expression.json").read_text(
            encoding="utf-8"
        )
    )
    assert meta_payload["style"]["font_size"] == 18
    assert meta_payload["style"]["theme"] == "nature"
    assert meta_payload["highlight_genes"] == ["g01"]
    assert meta_payload["version_id"] == v3_id
    assert meta_payload["version_number"] == 3
    assert meta_payload["analysis_rerun"] is False
    assert meta_payload["analysis_summary"]["style"]["font_size"] == 18
    assert meta_payload["analysis_summary"]["n_tested"] == summary_after_first["n_tested"]

    # Old canonical SVG bytes unchanged; no R/SkillExecutor/subprocess.
    assert v2_path.read_bytes() == v2_bytes
    assert calls == []


@pytest.mark.parametrize("task_mode", ["absent", "missing_row"])
def test_legacy_compat_task_id_missing_or_missing_task_row_skips_db_rows_gracefully(
    tmp_path, monkeypatch, task_mode
):
    env = _seed_de_with_initial_viz(tmp_path, task_mode=task_mode)
    calls = _forbid_r_execution(monkeypatch)
    ctx_before = _context(env.project_id)
    latest_run_before = dict(ctx_before["latest_run:differential_expression"])
    result_hash = _sha(env.result_json_path)
    source_hash = _sha(env.source_table)

    turn = send_message(env.project_id, content=STYLE_REQUEST, settings=env.settings)
    assert turn.state == "completed", turn.assistant
    assert turn.skill == "differential_expression"
    ex = turn.execution
    assert ex["ok"] is True
    assert ex["rerendered"] is True
    assert ex["analysis_rerun"] is False
    assert ex["version_number"] == 2
    # Effective task id is absent when the legacy task row does not exist.
    assert ex["task_id"] is None

    with db_base.SessionLocal() as db:
        assert db.query(Artifact).count() == 0
        assert (
            db.query(ProvenanceRecord)
            .filter_by(record_type="presentation_update")
            .count()
            == 0
        )
    ctx = _context(env.project_id)
    assert "latest_artifact:volcano" not in ctx
    assert ctx["latest_run:differential_expression"] == latest_run_before
    assert ctx["latest_visualization"]["current_version_number"] == 2
    assert _sha(env.result_json_path) == result_hash
    assert _sha(env.source_table) == source_hash
    assert calls == []


def test_legacy_compat_sidecar_write_failure_does_not_fail_turn(tmp_path, monkeypatch):
    env = _seed_de_with_initial_viz(tmp_path, task_mode="exists")
    assert env.task_id is not None
    calls = _forbid_r_execution(monkeypatch)
    # Force metadata.json rewrite to fail (directory in place of a file).
    (env.output_root / "metadata.json").mkdir()

    turn = send_message(env.project_id, content=STYLE_REQUEST, settings=env.settings)
    assert turn.state == "completed", turn.assistant
    ex = turn.execution
    assert ex["ok"] is True
    assert ex["rerendered"] is True
    assert ex["warnings"], "sidecar write failure should be reported as a warning"
    assert any("metadata" in str(item) for item in ex["warnings"])

    with db_base.SessionLocal() as db:
        assert db.get(Artifact, ex["version_id"]) is not None
        assert (
            db.query(ProvenanceRecord)
            .filter_by(task_id=env.task_id, record_type="presentation_update")
            .count()
            == 1
        )
    # The other sidecar can still be written independently.
    other = env.output_root / "metadata_differential_expression.json"
    assert other.is_file()
    assert json.loads(other.read_text(encoding="utf-8"))["format"] == "bioa.visual_metadata/v1"
    assert calls == []


def test_legacy_compat_dual_write_idempotent_for_same_version(tmp_path, monkeypatch):
    env = _seed_de_with_initial_viz(tmp_path, task_mode="exists")
    assert env.task_id is not None
    calls = _forbid_r_execution(monkeypatch)
    turn = send_message(env.project_id, content=STYLE_REQUEST, settings=env.settings)
    assert turn.state == "completed", turn.assistant
    version_id = turn.execution["version_id"]

    from bioa.agent.visualization_flow import _build_legacy_de_compat_result

    with db_base.SessionLocal() as db:
        project_row = db.get(Project, env.project_id)
        target = db.get(Visualization, turn.execution["visualization_id"])
        version = db.get(VisualizationVersion, version_id)
        run_ctx = get_project_value(
            db, env.project_id, "latest_run:differential_expression"
        )
        assert project_row is not None and target is not None and version is not None
        _build_legacy_de_compat_result(
            db,
            project_row,
            target=target,
            version=version,
            run_ctx=run_ctx,
            output_root=env.output_root,
            operation="STYLE_UPDATE",
        )
        assert db.query(Artifact).count() == 1
        assert (
            db.query(ProvenanceRecord)
            .filter_by(task_id=env.task_id, record_type="presentation_update")
            .count()
            == 1
        )
    assert calls == []
