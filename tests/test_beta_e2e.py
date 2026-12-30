"""Beta Sprint B3: WP4 end-to-end integration tests.

Covers:
* Scenario A: real differential_expression flow with data understanding/group
  confirmation -> validated DE -> AnalysisResult -> auto Volcano v1 + PNG preview.
* Scenario B: conversational visualization iteration (versions, filter,
  reference line, top-N, restore/branch, list, export) without R or source /
  AnalysisResult mutation.
* Legacy DE style/highlight compatibility projection (dual-write display fields
  only, latest_run and scientific counts untouched).
* Missing-group counts-only workflow (mapping answer or attached group file).
* Threshold ambiguity clarification and recalculation routing.

All tests use temporary directories and SQLite files only.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bioa.agent.context import Readiness
from bioa.agent.memory import (
    clear_pending_proposal,
    delete_project_field,
    get_project_value,
    list_project_context,
    list_project_messages,
    upsert_project_field,
)
from bioa.agent import project_chat as project_chat_module
from bioa.agent.visualization_flow import (
    PENDING_VISUALIZATION_CLARIFICATION_KEY,
    try_handle_visualization_turn,
)
from bioa.core.config import Settings
from bioa.db import base as db_base
from bioa.db.models import Project, Task, Visualization
from bioa.execution.r_packages import rscript_path
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover
from bioa.visualization.versioning import (
    list_versions,
    list_visualizations,
    version_spec,
)

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
SAMPLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
TREATED = {"S4", "S5", "S6"}
HAS_R = rscript_path() is not None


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


def _write_counts(data_dir: Path, *, with_group: bool = True) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "counts.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *SAMPLES])
        for i in range(1, 61):
            row: list[int] = []
            for sample in SAMPLES:
                value = 40 + (i * 17) % 50
                if sample in TREATED and i == 1:
                    value *= 8
                elif sample in TREATED and i == 2:
                    value = max(1, value // 8)
                row.append(int(value))
            writer.writerow([f"g{i:02d}", *row])
    if with_group:
        _write_group(data_dir / "group.csv")


def _write_group(path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for sample in SAMPLES:
            writer.writerow([sample, "treated" if sample in TREATED else "control"])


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


def _seed_de_equivalent(tmp_path: Path):
    """Seed an equivalent post-DE project state without running R."""
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_root = tmp_path / "project_data"
    _write_counts(data_root)
    project = create_project("beta-equiv", str(data_root))
    project_id = project.id
    store_root = Path(settings.data_dir) / "workspaces" / project_id

    source = store_root / "source" / "DE_result.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    with source.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj"])
        writer.writerows(_de_rows())
    artifact = ArtifactRecord.from_file("de_result", source, kind="table")
    result_id = "res-de-equiv"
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
        run_id="run-equiv-1",
    )
    store = ArtifactStore(store_root)
    store.save_result(result)
    result_json_path = store.results_dir / f"{result_id}.json"
    with db_base.SessionLocal() as db:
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
                "dataset_id": "ds-equiv",
                "skill": "differential_expression",
                "run_id": "run-equiv-1",
            },
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project_id,
            key="latest_run:differential_expression",
            value={
                "run_id": "run-equiv-1",
                "skill": "differential_expression",
                "params": params,
                "dataset_id": "ds-equiv",
            },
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
        upsert_project_field(
            db,
            project_id=project_id,
            key="param:contrast",
            value="treated_vs_control",
            status="user_confirmed",
            source="execution",
        )
        db.commit()
    return SimpleNamespace(
        settings=settings,
        project_id=project_id,
        data_root=data_root,
        tmp_path=tmp_path,
        store_root=store_root,
        result=result,
        result_id=result_id,
        source_table=source,
        result_json_path=result_json_path,
    )


def _create_initial_via_helper(env):
    from bioa.agent.visualization_flow import ensure_initial_visualization_for_result

    with db_base.SessionLocal() as db:
        project = db.get(Project, env.project_id)
        outcome = ensure_initial_visualization_for_result(
            db,
            project,
            analysis_result_id=env.result_id,
            settings=env.settings,
            roots=[str(env.data_root), str(env.store_root)],
            chart_type="volcano",
            user_request="差异分析完成后自动生成初始火山图",
        )
        db.commit()
    assert outcome["ok"] is True, outcome
    assert outcome["created"] is True, outcome
    return outcome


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


def _visualizations(project_id: str) -> list[Visualization]:
    with db_base.SessionLocal() as db:
        return list_visualizations(db, project_id=project_id)


def _versions(viz_id: str) -> list[dict]:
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


def _canonical_path(versions: list[dict], number: int) -> Path:
    version = next(v for v in versions if v["number"] == number)
    ref = next(r for r in version["refs"] if isinstance(r, dict) and r.get("path"))
    raw = Path(str(ref["path"]))
    return raw


def _export_metadata(svg_text: str) -> dict:
    match = re.search(r"<!-- bioa-metadata: (.*?) -->", svg_text, re.S)
    assert match is not None, "exported SVG has no embedded metadata"
    return json.loads(match.group(1))


# ---------------------------------------------------------------------------
# Scenario A — real differential_expression end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_R, reason="R runtime required for validated DE skill")
def test_scenario_a_de_e2e_understanding_auto_volcano_and_preview(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("beta_e2e_a", str(data_dir))
    counts_path = data_dir / "counts.csv"
    group_path = data_dir / "group.csv"
    counts_hash = _sha(counts_path)
    group_hash = _sha(group_path)

    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "differential_expression"
    proposal = turn.proposal
    assert proposal is not None

    # Proposal UX: compact data understanding + group confirmation statement.
    du = proposal.get("data_understanding")
    assert isinstance(du, dict), proposal
    assert du["schema_version"] == "bioa.data_understanding/v1"
    assert du["dataset_id"] == proposal["dataset_spec_id"]
    assert du["inferred_data_type"] == "counts_matrix"
    assert du["data_type_confidence"]["level"] == "HIGH"
    assert du["inferred_expression_type"] == "counts"
    assert du["expression_type_confidence"]["level"] == "HIGH"
    assert du["candidate_gene_column"] == "gene"
    assert du["candidate_sample_columns"] == SAMPLES
    assert du["candidate_group_column"] == "group"
    assert du["candidate_group_columns"][0]["column"] == "group"
    assert "expression_scale" in du["required_user_confirmations"]
    assert du["warnings"] == []
    assert du["evidence"]
    assert du["groups"]["treated"]["n_samples"] == 3
    assert set(du["groups"]["treated"]["samples"]) == {"S4", "S5", "S6"}
    assert du["groups"]["control"]["n_samples"] == 3
    confirmation = du["group_confirmation"]
    assert confirmation["required_on_approval"] is True
    assert "未重新推断分组" in confirmation["statement"]

    understanding_path = Path(du["understanding_path"])
    assert understanding_path.is_file()
    assert understanding_path.name == f"{du['dataset_id']}.understanding.json"
    assert understanding_path.parent.name == "datasets"
    assert du["understanding_sha256"] == _sha(understanding_path)
    saved_understanding = json.loads(understanding_path.read_text(encoding="utf-8"))
    assert saved_understanding["schema_version"] == "bioa.data_understanding/v1"
    assert saved_understanding["inferred_data_type"] == "counts_matrix"

    assert "数据理解" in turn.assistant
    assert "确认本方案将同时确认样本分组" in turn.assistant
    assert "未重新推断分组" in turn.assistant
    assert "counts_matrix" in turn.assistant
    assert "候选基因列" in turn.assistant
    assert "候选分组列" in turn.assistant
    assert "column_profiles" not in turn.assistant

    ctx = _context(project.id)
    for key in (
        "data_understanding:differential_expression",
        f"data_understanding:{du['dataset_id']}",
    ):
        assert key in ctx
        assert ctx[key]["understanding_sha256"] == du["understanding_sha256"]
        assert ctx[key]["understanding_path"] == str(understanding_path)
    spec_summary = ctx["dataset_spec:differential_expression"]
    assert spec_summary["data_understanding_path"] == str(understanding_path)
    assert spec_summary["data_understanding_sha256"] == _sha(understanding_path)
    assert spec_summary["dataset_spec_sha256"] == _sha(Path(spec_summary["path"]))

    # Confirm -> validated DE runs, AnalysisResult persists, Volcano auto-created.
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    assert _sha(counts_path) == counts_hash
    assert _sha(group_path) == group_hash

    names = [a["artifact"] for a in turn.artifacts]
    assert set(names) == {"de_result", "de_summary", "volcano"}
    assert all("visualizations" not in Path(a["path"]).parts for a in turn.artifacts)

    # Existing DE volcano PNG attached as terminal image descriptor.
    assert turn.image is not None
    image_path = Path(turn.image["path"])
    assert image_path.is_file() and image_path.suffix == ".png"
    assert image_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    volcano_artifact = next(a for a in turn.artifacts if a["artifact"] == "volcano")
    assert Path(volcano_artifact["path"]).resolve() == image_path.resolve()

    result_id = turn.execution["result_id"]
    result_json_path = (
        Path(settings.data_dir) / "workspaces" / project.id / "results" / f"{result_id}.json"
    )
    assert result_json_path.is_file()
    result_bytes_before = result_json_path.read_bytes()
    stored = ArtifactStore(Path(settings.data_dir) / "workspaces" / project.id).load_result(
        result_id
    )
    assert stored.result_id == result_id

    vizs = _visualizations(project.id)
    assert len(vizs) == 1
    viz = vizs[0]
    assert viz.chart_type == "volcano"
    assert viz.analysis_result_id == result_id
    assert viz.current_version_number == 1
    versions = _versions(viz.id)
    assert len(versions) == 1
    assert versions[0]["number"] == 1
    assert versions[0]["operation"] == "CREATE"
    assert versions[0]["parent"] is None

    ctx = _context(project.id)
    latest = ctx["latest_visualization"]
    assert latest["visualization_id"] == viz.id
    assert latest["chart_type"] == "volcano"
    assert latest["analysis_result_id"] == result_id
    assert latest["current_version_number"] == 1
    assert latest["current_version_id"] == versions[0]["id"]
    assert latest["status"] == "file_verified"

    assert "AnalysisResult:" in turn.assistant
    assert f"Visualization: {viz.id} v1" in turn.assistant
    assert "未重新运行分析" in turn.assistant

    # No legacy visualize_de R skill was triggered.
    with db_base.SessionLocal() as db:
        tasks = db.query(Task).filter(Task.project_id == project.id).all()
        assert all(t.analysis_type != "visualize_de" for t in tasks)

    # Generic confirmation recorded the dataset groups explicitly.
    confirmation_ctx = ctx.get("data_understanding_confirmation:differential_expression")
    assert confirmation_ctx and confirmation_ctx["confirmed"] is True
    assert confirmation_ctx["groups"] == {"treated": 3, "control": 3}
    assert confirmation_ctx["groups_source"] == "understanding_summary"
    assert confirmation_ctx["group_file_verification"]["verified"] is True
    assert confirmation_ctx["understanding_sha256"] == du["understanding_sha256"]

    # Execution manifest/provenance bind the dataset/understanding hashes.
    manifest_path = Path(turn.execution["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["data_understanding_path"] == str(understanding_path)
    assert manifest["data_understanding_sha256"] == _sha(understanding_path)
    assert manifest["dataset_spec_sha256"] == spec_summary["dataset_spec_sha256"]
    assert stored.provenance["data_understanding_sha256"] == _sha(understanding_path)
    assert stored.provenance["dataset_spec_sha256"] == spec_summary["dataset_spec_sha256"]

    # Source/result immutability after confirm.
    assert _sha(counts_path) == counts_hash
    assert _sha(group_path) == group_hash
    assert result_json_path.read_bytes() == result_bytes_before


# ---------------------------------------------------------------------------
# Scenario B — visualization iteration without R
# ---------------------------------------------------------------------------


def test_scenario_b_visualization_versions_filter_restore_list_export_no_r(
    tmp_path, monkeypatch
):
    env = _seed_de_equivalent(tmp_path)
    initial = _create_initial_via_helper(env)
    calls = _forbid_r_execution(monkeypatch)
    viz_id = initial["visualization_id"]

    counts_path = env.data_root / "counts.csv"
    group_path = env.data_root / "group.csv"
    hashes = {
        "counts": _sha(counts_path),
        "group": _sha(group_path),
        "de_result": _sha(env.source_table),
        "result_json": _sha(env.result_json_path),
    }
    versions = _versions(viz_id)
    assert [v["number"] for v in versions] == [1]
    snapshots = {1: versions[0]}
    svg_bytes = {1: _canonical_path(versions, 1).read_bytes()}
    assert snapshots[1]["operation"] == "CREATE"

    def run_turn(content: str):
        turn = send_message(env.project_id, content=content, settings=env.settings)
        assert turn.state == "completed", (content, turn.assistant)
        assert turn.execution_ok is True
        assert turn.execution["analysis_rerun"] is False
        assert "AnalysisResult:" in turn.assistant
        assert "未重新运行分析" in turn.assistant
        return turn

    def assert_old_versions_immutable():
        current = _versions(viz_id)
        for number, snapshot in snapshots.items():
            found = next(v for v in current if v["number"] == number)
            assert found == snapshot, f"version v{number} mutated"
            assert _canonical_path(current, number).read_bytes() == svg_bytes[number]

    # v2: style (role color)
    turn = run_turn("Change the upregulated genes to red.")
    assert turn.execution["visualization_id"] == viz_id
    assert turn.execution["version_number"] == 2
    assert turn.execution["operation"] == "STYLE_UPDATE"
    assert f"Visualization: {viz_id} v2" in turn.assistant
    versions = _versions(viz_id)
    v2 = versions[-1]
    assert v2["number"] == 2
    assert v2["parent"] == snapshots[1]["id"]
    assert v2["spec"]["style"]["up_color"] == "#D62728"
    snapshots[2] = v2
    svg_bytes[2] = _canonical_path(versions, 2).read_bytes()
    assert_old_versions_immutable()

    # v3: highlight (annotation)
    turn = run_turn("Highlight TP53 and EGFR.")
    assert turn.execution["version_number"] == 3
    assert turn.execution["operation"] == "ANNOTATION_UPDATE"
    versions = _versions(viz_id)
    v3 = versions[-1]
    assert v3["number"] == 3 and v3["parent"] == v2["id"]
    assert v3["spec"]["annotations"]["highlight_genes"] == ["TP53", "EGFR"]
    assert v3["spec"]["style"]["up_color"] == "#D62728"
    v3_text = _canonical_path(versions, 3).read_text(encoding="utf-8")
    assert "TP53" in v3_text and "EGFR" in v3_text
    snapshots[3] = v3
    svg_bytes[3] = _canonical_path(versions, 3).read_bytes()
    assert_old_versions_immutable()

    # v4: display filter
    turn = run_turn("Show only genes with adjusted p-value below 0.01.")
    assert turn.execution["version_number"] == 4
    assert turn.execution["operation"] == "DISPLAY_FILTER"
    versions = _versions(viz_id)
    v4 = versions[-1]
    assert v4["spec"]["filters"]["display_only"]["max_padj"] == 0.01
    assert v4["spec"]["annotations"]["highlight_genes"] == ["TP53", "EGFR"]
    snapshots[4] = v4
    svg_bytes[4] = _canonical_path(versions, 4).read_bytes()
    assert_old_versions_immutable()

    # v5: reference line
    turn = run_turn("Change the significance reference line to 0.01.")
    assert turn.execution["version_number"] == 5
    assert turn.execution["operation"] == "ANNOTATION_UPDATE"
    versions = _versions(viz_id)
    v5 = versions[-1]
    assert v5["spec"]["annotations"]["reference_lines"]["padj_threshold"] == 0.01
    snapshots[5] = v5
    svg_bytes[5] = _canonical_path(versions, 5).read_bytes()
    assert_old_versions_immutable()

    # v6: top-N label
    turn = run_turn("Label the top 10 upregulated genes.")
    assert turn.execution["version_number"] == 6
    assert turn.execution["operation"] == "ANNOTATION_UPDATE"
    versions = _versions(viz_id)
    v6 = versions[-1]
    assert v6["spec"]["annotations"]["top_n_up"] == 10
    snapshots[6] = v6
    svg_bytes[6] = _canonical_path(versions, 6).read_bytes()
    assert_old_versions_immutable()

    # Restore previous (v5): pointer moves, no new version row.
    restored = run_turn("恢复到上一版")
    assert restored.execution["operation"] == "RESTORE_VERSION"
    assert restored.execution["version_number"] == 5
    assert f"Visualization: {viz_id} v5" in restored.assistant
    versions = _versions(viz_id)
    assert len(versions) == 6
    assert _context(env.project_id)["latest_visualization"]["current_version_number"] == 5
    assert_old_versions_immutable()

    # Branch from restored v5 -> v7 with parent v5 (v6 remains on the other branch).
    turn = run_turn("把下调基因改成蓝色")
    assert turn.execution["version_number"] == 7
    assert turn.execution["operation"] == "STYLE_UPDATE"
    versions = _versions(viz_id)
    v7 = versions[-1]
    assert v7["number"] == 7
    assert v7["parent"] == v5["id"]
    assert v7["spec"]["style"]["down_color"] == "#1F77B4"
    snapshots[7] = v7
    svg_bytes[7] = _canonical_path(versions, 7).read_bytes()
    assert_old_versions_immutable()

    # List/history: no version change.
    listed = run_turn("查看图表历史")
    assert listed.execution["operation"] == "LIST_VERSIONS"
    assert listed.execution["version_number"] == 7
    assert len(_versions(viz_id)) == 7
    for token in ("v1", "v2", "v3", "v4", "v5", "v6", "v7", "分支", "当前", "parent"):
        assert token in listed.assistant, token
    assert _context(env.project_id)["latest_visualization"]["current_version_number"] == 7

    # Export SVG: independent copy, metadata IDs, no version/pointer change.
    exported = run_turn("导出 SVG")
    assert exported.execution["operation"] == "EXPORT"
    assert exported.execution["version_number"] == 7
    assert len(_versions(viz_id)) == 7
    assert _context(env.project_id)["latest_visualization"]["current_version_number"] == 7
    export_artifacts = [a for a in exported.artifacts if a.get("exported")]
    assert len(export_artifacts) == 1
    export_path = Path(export_artifacts[0]["path"])
    assert export_path.is_file() and export_path.suffix == ".svg"
    assert "visualizations_exports" in export_path.parts
    assert export_path.parent.name == viz_id
    export_text = export_path.read_text(encoding="utf-8")
    assert export_text.startswith("<?xml")
    meta = _export_metadata(export_text)
    assert meta["visualization_id"] == viz_id
    assert meta["visualization_version_id"] == v7["id"]
    assert meta["visualization_version_number"] == 7
    assert meta["analysis_result_id"] == env.result_id
    assert meta["renderer"] == "volcano"
    assert meta["analysis_rerun"] is False
    assert_old_versions_immutable()

    assert calls == []
    assert _sha(counts_path) == hashes["counts"]
    assert _sha(group_path) == hashes["group"]
    assert _sha(env.source_table) == hashes["de_result"]
    assert _sha(env.result_json_path) == hashes["result_json"]


# ---------------------------------------------------------------------------
# Legacy DE style/highlight compatibility adapter
# ---------------------------------------------------------------------------


def test_legacy_de_style_compat_dual_write_and_relative_font(tmp_path, monkeypatch):
    env = _seed_de_equivalent(tmp_path)
    initial = _create_initial_via_helper(env)
    calls = _forbid_r_execution(monkeypatch)
    viz_id = initial["visualization_id"]
    counts_hash = _sha(env.data_root / "counts.csv")
    group_hash = _sha(env.data_root / "group.csv")
    de_hash = _sha(env.source_table)
    result_hash = _sha(env.result_json_path)
    ctx_before = _context(env.project_id)
    latest_run_before = dict(ctx_before["latest_run:differential_expression"])
    summary_before = dict(ctx_before["summary:differential_expression"])

    turn = send_message(
        env.project_id,
        content="把火山图换成 Nature 风格，把 g01 标出来",
        settings=env.settings,
    )
    assert turn.skill == "differential_expression"
    assert turn.state == "completed", turn.assistant
    assert turn.proposal is None
    ex = turn.execution
    assert ex["ok"] is True
    assert ex["rerendered"] is True
    assert ex["analysis_rerun"] is False
    assert ex["run_id"] == "run-equiv-1"
    assert ex["summary"]["style"]["theme"] == "nature"
    assert ex["summary"]["style"]["palette"] == "npg"
    assert ex["summary"]["highlight_genes"] == ["g01"]
    assert "figure_width" not in ex["summary"]["style"]
    assert ex["summary"]["style"]["width"] == 6.0
    assert ex["summary"]["style"]["height"] == 6.0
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
        assert ex["summary"][key] == summary_before[key]
    assert ex["params"]["style"]["theme"] == "nature"
    assert ex["params"]["highlight_genes"] == "g01"
    assert ex["params"]["method"] == "edger"
    assert ex["params"]["contrast"] == "treated_vs_control"
    figs = [a for a in turn.artifacts if a.get("kind") == "figure"]
    assert figs
    fig_path = Path(figs[0]["path"])
    assert fig_path.is_file() and fig_path.suffix == ".svg"
    assert "g01" in fig_path.read_text(encoding="utf-8")
    assert "未重新运行统计分析" in turn.assistant
    assert "未重新运行分析" in turn.assistant
    assert "AnalysisResult:" in turn.assistant
    assert f"Visualization: {viz_id} v2" in turn.assistant
    assert turn.execution["visualization_id"] == viz_id
    assert turn.execution["operation"] == "STYLE_UPDATE"
    assert turn.execution["version_number"] == 2
    assert turn.execution["artifact_ids"]
    assert turn.execution["lineage"][0]["analysis_rerun"] is False

    ctx = _context(env.project_id)
    assert ctx["latest_run:differential_expression"] == latest_run_before
    summary_after = ctx["summary:differential_expression"]
    assert summary_after["style"]["theme"] == "nature"
    assert summary_after["highlight_genes"] == ["g01"]
    for key in ("n_tested", "n_significant", "n_up", "n_down", "method", "contrast"):
        assert summary_after[key] == summary_before[key]
    assert ctx["params:differential_expression"]["style"]["theme"] == "nature"
    assert ctx["param:style"]["theme"] == "nature"
    presentation = ctx["latest_presentation:differential_expression"]
    assert presentation["analysis_rerun"] is False
    assert presentation["style"]["theme"] == "nature"
    assert ctx["latest_visualization"]["current_version_number"] == 2

    # Relative edit keeps previous style + highlights and reuses the same run.
    turn = send_message(env.project_id, content="字体大一点", settings=env.settings)
    assert turn.skill == "differential_expression"
    assert turn.state == "completed", turn.assistant
    assert turn.proposal is None
    ex = turn.execution
    assert ex["analysis_rerun"] is False
    assert ex["run_id"] == "run-equiv-1"
    assert ex["summary"]["style"]["theme"] == "nature"
    assert ex["summary"]["style"]["font_size"] == 18
    assert ex["summary"]["highlight_genes"] == ["g01"]
    assert ex["params"]["style"]["font_size"] == 18
    assert ex["params"]["highlight_genes"] == "g01"
    assert f"Visualization: {viz_id} v3" in turn.assistant
    ctx = _context(env.project_id)
    assert ctx["latest_run:differential_expression"] == latest_run_before
    assert ctx["summary:differential_expression"]["style"]["font_size"] == 18
    assert ctx["summary:differential_expression"]["n_significant"] == summary_before["n_significant"]
    assert ctx["latest_visualization"]["current_version_number"] == 3
    assert len(_versions(viz_id)) == 3

    assert calls == []
    assert _sha(env.data_root / "counts.csv") == counts_hash
    assert _sha(env.data_root / "group.csv") == group_hash
    assert _sha(env.source_table) == de_hash
    assert _sha(env.result_json_path) == result_hash


def test_legacy_visualize_de_style_turn_stays_legacy_not_wp2(tmp_path, monkeypatch):
    env = _seed_de_equivalent(tmp_path)
    _create_initial_via_helper(env)
    calls = _forbid_r_execution(monkeypatch)
    with db_base.SessionLocal() as db:
        upsert_project_field(
            db,
            project_id=env.project_id,
            key="latest_run:visualize_de",
            value={"run_id": "run-viz-1", "skill": "visualize_de", "params": {"top_n": 3}},
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=env.project_id,
            key="summary:visualize_de",
            value={"style": {"theme": "classic"}, "n_plotted": 3},
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=env.project_id,
            key="latest_presentation:visualize_de",
            value={"analysis_rerun": False, "style": {"theme": "classic"}},
            status="file_verified",
            source="presentation",
        )
        upsert_project_field(
            db,
            project_id=env.project_id,
            key="last_skill",
            value="visualize_de",
            status="file_verified",
            source="execution",
        )
        db.commit()
    vizs = _visualizations(env.project_id)
    assert len(vizs) == 1
    viz_id = vizs[0].id
    versions_before = _versions(viz_id)
    with db_base.SessionLocal() as db:
        project = db.get(Project, env.project_id)
        for message in ("换成 Nature 风格，把 g03 标出来", "字体大一点"):
            outcome = try_handle_visualization_turn(
                db,
                project,
                content=message,
                action="message",
                attachments={},
                settings=env.settings,
                roots=[str(env.data_root), str(env.store_root)],
            )
            assert outcome is None, (message, outcome)
    assert _versions(viz_id) == versions_before
    assert calls == []


# ---------------------------------------------------------------------------
# Data understanding confirmation / missing-group workflow
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["mapping", "attachment"])
def test_missing_group_question_then_mapping_or_attachment(tmp_path, mode):
    data_dir = tmp_path / "project"
    _write_counts(data_dir, with_group=False)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project(f"beta_missing_{mode}", str(data_dir))
    counts_hash = _sha(data_dir / "counts.csv")

    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "interview", turn.assistant
    assert turn.proposal is None
    assert turn.skill == "differential_expression"
    assert "group" in (turn.question or "")
    assert "分组" in (turn.question or "")
    assert "不会自动推断分组" in (turn.question or "")
    assert _visualizations(project.id) == []
    ctx = _context(project.id)
    assert "data_understanding:differential_expression" not in ctx
    assert "latest_visualization" not in ctx
    store = ArtifactStore(Path(settings.data_dir) / "workspaces" / project.id)
    assert store.list_results() == []

    if mode == "mapping":
        turn = send_message(
            project.id,
            content="treated: S4,S5,S6; control: S1,S2,S3",
            settings=settings,
        )
    else:
        group_file = data_dir / "attached_group.csv"
        _write_group(group_file)
        turn = send_message(
            project.id,
            content="使用附件中的分组文件",
            attachments={"group": str(group_file)},
            settings=settings,
        )

    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "differential_expression"
    proposal = turn.proposal
    assert proposal is not None
    spec = proposal["dataset_spec"]
    groups = spec["experimental_design"]["groups"]
    assert set(groups) == {"treated", "control"}
    assert set(groups["treated"]) == {"S4", "S5", "S6"}
    assert set(groups["control"]) == {"S1", "S2", "S3"}

    du = proposal["data_understanding"]
    assert du["inferred_data_type"] == "counts_matrix"
    assert du["inferred_expression_type"] == "counts"
    assert du["groups"]["treated"]["n_samples"] == 3
    assert du["groups"]["control"]["n_samples"] == 3
    assert "未重新推断分组" in du["group_confirmation"]["statement"]
    assert Path(du["understanding_path"]).is_file()
    assert du["understanding_sha256"] == _sha(Path(du["understanding_path"]))
    assert "数据理解" in turn.assistant
    assert "确认本方案将同时确认样本分组" in turn.assistant
    assert "未重新推断分组" in turn.assistant
    assert "treated" in turn.assistant and "control" in turn.assistant
    assert _sha(data_dir / "counts.csv") == counts_hash


def test_missing_group_invalid_mappings_are_rejected_with_retry(tmp_path, monkeypatch):
    data_dir = tmp_path / "project"
    _write_counts(data_dir, with_group=False)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("beta_bad_mapping", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "interview"
    assert turn.proposal is None

    duplicate = send_message(
        project.id,
        content="treated: S4,S5,S6; control: S6,S1,S2,S3",
        settings=settings,
    )
    assert duplicate.state == "interview", duplicate.assistant
    assert duplicate.proposal is None
    assert "重复" in (duplicate.question or "")
    assert "S6" in (duplicate.question or "")
    assert "分组" in (duplicate.question or "")

    partial = send_message(
        project.id,
        content="treated: S4,S5,S6; control: S1,S2",
        settings=settings,
    )
    assert partial.state == "interview", partial.assistant
    assert partial.proposal is None
    assert "缺少" in (partial.question or "")
    assert "S3" in (partial.question or "")

    unknown = send_message(
        project.id,
        content="treated: S4,S5,S99; control: S1,S2,S3,S6",
        settings=settings,
    )
    assert unknown.state == "interview", unknown.assistant
    assert unknown.proposal is None
    assert "不在 counts" in (unknown.question or "")

    single_group = send_message(
        project.id,
        content="treated: S1,S2,S3,S4,S5,S6",
        settings=settings,
    )
    assert single_group.state == "interview", single_group.assistant
    assert single_group.proposal is None
    assert "至少需要两个分组" in (single_group.question or "")

    # Unenumerable counts columns must never bypass sample validation.
    monkeypatch.setattr(
        project_chat_module, "_counts_sample_columns", lambda *a, **kwargs: []
    )
    unenumerable = send_message(
        project.id,
        content="treated: S4,S5,S6; control: S1,S2,S3",
        settings=settings,
    )
    assert unenumerable.state == "interview", unenumerable.assistant
    assert unenumerable.proposal is None
    assert "无法读取 counts 样本列" in (unenumerable.question or "")

    ctx = _context(project.id)
    assert "data_understanding:differential_expression" not in ctx
    assert "dataset_spec:differential_expression" not in ctx
    assert "latest_visualization" not in ctx
    assert _visualizations(project.id) == []
    store = ArtifactStore(Path(settings.data_dir) / "workspaces" / project.id)
    assert store.list_results() == []


def test_invalid_group_attachment_rejected_then_valid_attachment_recovers(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts(data_dir, with_group=False)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("beta_bad_attach", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "interview"

    partial = tmp_path / "partial_group.csv"
    partial.write_text(
        "sample,group\nS1,control\nS2,control\nS4,treated\n", encoding="utf-8"
    )
    bad_partial = send_message(
        project.id,
        content="使用附件分组",
        attachments={"group": str(partial)},
        settings=settings,
    )
    assert bad_partial.state == "interview", bad_partial.assistant
    assert bad_partial.proposal is None
    assert "校验失败" in (bad_partial.question or "")
    assert "缺少" in (bad_partial.question or "")
    assert "分组" in (bad_partial.question or "")

    malformed = tmp_path / "malformed_group.csv"
    malformed.write_text("foo\n1\n2\n", encoding="utf-8")
    bad_parse = send_message(
        project.id,
        content="使用附件分组",
        attachments={"group": str(malformed)},
        settings=settings,
    )
    assert bad_parse.state == "interview", bad_parse.assistant
    assert bad_parse.proposal is None
    assert "无法解析" in (bad_parse.question or "")
    assert "分组" in (bad_parse.question or "")

    ctx = _context(project.id)
    assert "data_understanding:differential_expression" not in ctx
    assert "dataset_spec:differential_expression" not in ctx
    assert "latest_visualization" not in ctx

    valid = data_dir / "valid_attached_group.csv"
    _write_group(valid)
    recovered = send_message(
        project.id,
        content="使用附件分组",
        attachments={"group": str(valid)},
        settings=settings,
    )
    assert recovered.state == "awaiting_execution_approval", recovered.assistant
    assert recovered.skill == "differential_expression"
    assert recovered.proposal is not None
    groups = recovered.proposal["dataset_spec"]["experimental_design"]["groups"]
    assert set(groups) == {"treated", "control"}
    assert set(groups["treated"]) == {"S4", "S5", "S6"}
    assert set(groups["control"]) == {"S1", "S2", "S3"}
    du = recovered.proposal["data_understanding"]
    assert du["groups"]["treated"]["n_samples"] == 3
    assert "未重新推断分组" in du["group_confirmation"]["statement"]
    assert Path(du["understanding_path"]).is_file()


def test_attached_group_metadata_columns_preserved(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts(data_dir, with_group=False)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("beta_group_metadata", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "interview"

    attached = tmp_path / "group_with_design.csv"
    with attached.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group", "batch", "subject_id"])
        writer.writerows(
            [
                ["S1", "control", "B1", "P1"],
                ["S2", "control", "B1", "P2"],
                ["S3", "control", "B2", "P3"],
                ["S4", "treated", "B1", "P1"],
                ["S5", "treated", "B1", "P2"],
                ["S6", "treated", "B2", "P3"],
            ]
        )
    turn = send_message(
        project.id,
        content="使用附件分组",
        attachments={"group": str(attached)},
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    proposal = turn.proposal
    assert proposal is not None
    materialized = Path(proposal["inputs"]["group"])
    assert materialized.is_file()
    assert materialized.parent.name == "inputs"
    assert materialized.read_bytes() == attached.read_bytes()
    with materialized.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == ["sample", "group", "batch", "subject_id"]
        rows = list(reader)
    assert len(rows) == 6
    by_sample = {row["sample"]: row for row in rows}
    assert by_sample["S1"]["batch"] == "B1"
    assert by_sample["S4"]["subject_id"] == "P1"
    assert by_sample["S6"]["batch"] == "B2"

    spec = proposal["dataset_spec"]
    design = spec["experimental_design"]
    assert design["batch_column"] == "batch"
    assert design["pairing_column"] == "subject_id"
    assert design["replicate_classification"] == "paired"
    assert set(design["groups"]) == {"treated", "control"}
    du = proposal["data_understanding"]
    assert du["groups"]["treated"]["n_samples"] == 3
    assert du["groups"]["control"]["n_samples"] == 3
    assert "未重新推断分组" in du["group_confirmation"]["statement"]
    saved = json.loads(Path(du["understanding_path"]).read_text(encoding="utf-8"))
    exp_value = saved["fields"]["experimental_design"]["value"]
    assert exp_value["batch_column"] == "batch"
    assert exp_value["pairing_column"] == "subject_id"


def test_stale_project_understanding_not_bound_to_new_task(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("beta_stale_understanding", str(data_dir))
    contract = discover(SKILLS_DIR).get("differential_expression")

    stale_path = tmp_path / "stale.understanding.json"
    stale_path.write_text(
        json.dumps(
            {
                "schema_version": "bioa.data_understanding/v1",
                "dataset_id": "ds-stale",
                "files": [],
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    stale_sha = _sha(stale_path)
    stale_summary = {
        "schema_version": "bioa.data_understanding/v1",
        "dataset_id": "ds-stale",
        "understanding_path": str(stale_path),
        "understanding_sha256": stale_sha,
        "groups": {
            "control": {"n_samples": 2, "samples": ["S1", "S2"]},
            "treated": {"n_samples": 4, "samples": ["S3", "S4", "S5", "S6"]},
        },
    }
    with db_base.SessionLocal() as db:
        upsert_project_field(
            db,
            project_id=project.id,
            key="data_understanding:differential_expression",
            value=stale_summary,
            status="file_verified",
            source="dataset_flow",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="data_understanding:ds-stale",
            value=stale_summary,
            status="file_verified",
            source="dataset_flow",
        )
        task = Task(
            project_id=project.id,
            title="new de",
            analysis_type="differential_expression",
            state="awaiting_execution_approval",
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        task_id = task.id
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_dataset_id:{task_id}",
            value="ds-current",
            status="file_verified",
            source="dataset_flow",
        )
        db.commit()
        project_row = db.get(Project, project.id)
        task_row = db.get(Task, task_id)
        assert (
            project_chat_module._task_data_understanding(
                db,
                project_row,
                contract_name="differential_expression",
                task_id=task_id,
                task_dataset_id="ds-current",
            )
            is None
        )
        readiness = Readiness(
            inputs={
                "counts": str(data_dir / "counts.csv"),
                "group": str(data_dir / "group.csv"),
            },
            params={"contrast": "treated_vs_control"},
        )
        assert (
            project_chat_module._record_data_understanding_confirmation(
                db,
                project=project_row,
                contract=contract,
                task=task_row,
                readiness=readiness,
                task_dataset_id="ds-current",
            )
            is None
        )
        db.commit()
        assert (
            get_project_value(
                db, project.id, "data_understanding_confirmation:differential_expression"
            )
            is None
        )

        # Task-scoped understanding for the current dataset is used and verified.
        current_summary = {
            "schema_version": "bioa.data_understanding/v1",
            "dataset_id": "ds-current",
            "understanding_path": None,
            "understanding_sha256": "cur-sha",
            "groups": {
                "control": {"n_samples": 3, "samples": ["S1", "S2", "S3"]},
                "treated": {"n_samples": 3, "samples": ["S4", "S5", "S6"]},
            },
        }
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_data_understanding:{task_id}",
            value=current_summary,
            status="file_verified",
            source="dataset_flow",
        )
        db.commit()
        resolved = project_chat_module._task_data_understanding(
            db,
            project_row,
            contract_name="differential_expression",
            task_id=task_id,
            task_dataset_id="ds-current",
        )
        assert resolved == current_summary
        record = project_chat_module._record_data_understanding_confirmation(
            db,
            project=project_row,
            contract=contract,
            task=task_row,
            readiness=readiness,
            task_dataset_id="ds-current",
        )
        assert record is not None
        assert record["dataset_id"] == "ds-current"
        assert record["understanding_sha256"] == "cur-sha"
        assert record["groups"] == {"control": 3, "treated": 3}
        assert record["group_file_verification"]["verified"] is True
        db.commit()
        # Project-level stale summary remains untouched.
        assert (
            get_project_value(
                db, project.id, "data_understanding:differential_expression"
            )["dataset_id"]
            == "ds-stale"
        )
        # Project-level fallback is allowed only when dataset ids match.
        matched = dict(current_summary, dataset_id="ds-match")
        upsert_project_field(
            db,
            project_id=project.id,
            key="data_understanding:differential_expression",
            value=matched,
            status="file_verified",
            source="dataset_flow",
        )
        db.commit()
        assert (
            project_chat_module._task_data_understanding(
                db,
                project_row,
                contract_name="differential_expression",
                task_id="task-without-scope",
                task_dataset_id="ds-match",
            )
            == matched
        )
        assert (
            project_chat_module._task_data_understanding(
                db,
                project_row,
                contract_name="differential_expression",
                task_id="task-without-scope",
                task_dataset_id="ds-other",
            )
            is None
        )


def test_confirmation_record_uses_understanding_groups_over_file(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("beta_confirm_groups", str(data_dir))
    contract = discover(SKILLS_DIR).get("differential_expression")
    readiness = Readiness(
        inputs={
            "counts": str(data_dir / "counts.csv"),
            "group": str(data_dir / "group.csv"),
        },
        params={"contrast": "Drug_vs_Vehicle"},
    )
    with db_base.SessionLocal() as db:
        project_row = db.get(Project, project.id)
        task = Task(
            project_id=project.id,
            title="override de",
            analysis_type="differential_expression",
            state="awaiting_execution_approval",
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_dataset_id:{task.id}",
            value="ds-override",
            status="file_verified",
            source="dataset_flow",
        )
        override_summary = {
            "schema_version": "bioa.data_understanding/v1",
            "dataset_id": "ds-override",
            "understanding_sha256": "override-sha",
            "groups": {
                "Drug": {"n_samples": 4, "samples": ["S1", "S2", "S4", "S5"]},
                "Vehicle": {"n_samples": 2, "samples": ["S3", "S6"]},
            },
            "group_confirmation": {
                "statement": "确认本方案将同时确认样本分组：Drug(4)、Vehicle(2)；未重新推断分组。"
            },
        }
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_data_understanding:{task.id}",
            value=override_summary,
            status="file_verified",
            source="dataset_flow",
        )
        db.commit()
        task_row = db.get(Task, task.id)
        record = project_chat_module._record_data_understanding_confirmation(
            db,
            project=project_row,
            contract=contract,
            task=task_row,
            readiness=readiness,
            task_dataset_id="ds-override",
        )
        assert record is not None
        assert record["groups"] == {"Drug": 4, "Vehicle": 2}
        assert record["groups_source"] == "understanding_summary"
        assert record["dataset_id"] == "ds-override"
        verification = record["group_file_verification"]
        assert verification["checked"] is True
        assert verification["verified"] is False
        assert verification["file_groups"] == {"control": 3, "treated": 3}
        assert verification["mismatch"]["confirmed_groups"] == {
            "Drug": 4,
            "Vehicle": 2,
        }
        assert record["warnings"]

        # design_override groups are used when the understanding summary has no groups.
        task2 = Task(
            project_id=project.id,
            title="design override de",
            analysis_type="differential_expression",
            state="awaiting_execution_approval",
        )
        db.add(task2)
        db.commit()
        db.refresh(task2)
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_dataset_id:{task2.id}",
            value="ds-override-2",
            status="file_verified",
            source="dataset_flow",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_data_understanding:{task2.id}",
            value={
                "schema_version": "bioa.data_understanding/v1",
                "dataset_id": "ds-override-2",
                "understanding_sha256": "override-sha-2",
                "groups": {},
            },
            status="file_verified",
            source="dataset_flow",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"data_design:{task2.id}",
            value={
                "groups": {
                    "Drug": ["S1", "S2", "S4", "S5"],
                    "Vehicle": ["S3", "S6"],
                },
                "parsed": True,
                "raw": "Drug: S1,S2,S4,S5; Vehicle: S3,S6",
            },
            status="user_confirmed",
            source="data_interview",
        )
        db.commit()
        task2_row = db.get(Task, task2.id)
        record2 = project_chat_module._record_data_understanding_confirmation(
            db,
            project=project_row,
            contract=contract,
            task=task2_row,
            readiness=readiness,
            task_dataset_id="ds-override-2",
        )
        assert record2 is not None
        assert record2["groups"] == {"Drug": 4, "Vehicle": 2}
        assert record2["groups_source"] == "data_design_override"
        assert record2["group_file_verification"]["verified"] is False

        # Same per-group counts but different sample membership must not verify.
        task3 = Task(
            project_id=project.id,
            title="swapped samples de",
            analysis_type="differential_expression",
            state="awaiting_execution_approval",
        )
        db.add(task3)
        db.commit()
        db.refresh(task3)
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_dataset_id:{task3.id}",
            value="ds-swapped",
            status="file_verified",
            source="dataset_flow",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_data_understanding:{task3.id}",
            value={
                "schema_version": "bioa.data_understanding/v1",
                "dataset_id": "ds-swapped",
                "understanding_sha256": "swap-sha",
                "groups": {
                    "control": {"n_samples": 3, "samples": ["S4", "S5", "S6"]},
                    "treated": {"n_samples": 3, "samples": ["S1", "S2", "S3"]},
                },
            },
            status="file_verified",
            source="dataset_flow",
        )
        db.commit()
        task3_row = db.get(Task, task3.id)
        record3 = project_chat_module._record_data_understanding_confirmation(
            db,
            project=project_row,
            contract=contract,
            task=task3_row,
            readiness=readiness,
            task_dataset_id="ds-swapped",
        )
        assert record3 is not None
        assert record3["groups"] == {"control": 3, "treated": 3}
        verification3 = record3["group_file_verification"]
        assert verification3["verified"] is False
        assert verification3["mismatch"]["counts_match"] is True
        assert verification3["mismatch"]["sample_sets_match"] is False
        assert verification3["mismatch"]["confirmed_samples"]["control"] == [
            "S4",
            "S5",
            "S6",
        ]
        assert verification3["mismatch"]["file_samples"]["control"] == [
            "S1",
            "S2",
            "S3",
        ]
        assert record3["warnings"]


# ---------------------------------------------------------------------------
# Threshold ambiguity and recalculation routing
# ---------------------------------------------------------------------------


def test_threshold_ambiguity_followups_and_recalc_routing(tmp_path, monkeypatch):
    env = _seed_de_equivalent(tmp_path)
    _create_initial_via_helper(env)
    calls = _forbid_r_execution(monkeypatch)
    viz_id = _visualizations(env.project_id)[0].id

    asked = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked.message_type == "question"
    assert asked.state == "interview"
    assert asked.execution_ok is not False
    assert "参考线" in (asked.question or "")
    assert "过滤" in (asked.question or "") and "重新计算" in (asked.question or "")
    assert len(_versions(viz_id)) == 1
    assert _context(env.project_id)[PENDING_VISUALIZATION_CLARIFICATION_KEY]["kind"] == "threshold"

    ref = send_message(env.project_id, content="参考线", settings=env.settings)
    assert ref.state == "completed", ref.assistant
    assert ref.execution["operation"] == "ANNOTATION_UPDATE"
    assert ref.execution["version_number"] == 2
    versions = _versions(viz_id)
    assert versions[-1]["spec"]["annotations"]["reference_lines"]["padj_threshold"] == 0.01
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env.project_id)

    asked2 = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked2.message_type == "question"
    filt = send_message(env.project_id, content="仅显示", settings=env.settings)
    assert filt.state == "completed", filt.assistant
    assert filt.execution["operation"] == "DISPLAY_FILTER"
    assert filt.execution["version_number"] == 3
    versions = _versions(viz_id)
    assert versions[-1]["spec"]["filters"]["display_only"]["max_padj"] == 0.01
    assert len(versions) == 3

    asked3 = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked3.message_type == "question"
    filt2 = send_message(env.project_id, content="显示过滤", settings=env.settings)
    assert filt2.state == "completed", filt2.assistant
    assert filt2.execution["operation"] == "DISPLAY_FILTER"
    assert len(_versions(viz_id)) == 4

    asked4 = send_message(
        env.project_id, content="把显著性阈值改为0.01", settings=env.settings
    )
    assert asked4.message_type == "question"
    recalc = send_message(env.project_id, content="重新计算", settings=env.settings)
    assert PENDING_VISUALIZATION_CLARIFICATION_KEY not in _context(env.project_id)
    assert len(_versions(viz_id)) == 4
    assert recalc.intent != "visualization"
    assert (recalc.execution or {}).get("operation") not in (
        "ANNOTATION_UPDATE",
        "DISPLAY_FILTER",
        "STYLE_UPDATE",
    )
    assert f"Visualization: {viz_id} v" not in (recalc.assistant or "")
    assert calls == []


# ---------------------------------------------------------------------------
# Auto-create helper idempotency + error safety
# ---------------------------------------------------------------------------


def test_ensure_initial_visualization_idempotent_and_error_safe(tmp_path):
    env = _seed_de_equivalent(tmp_path)
    first = _create_initial_via_helper(env)
    assert first["version_number"] == 1
    assert len(first["artifacts"]) >= 1
    assert first["artifacts"][0]["kind"] == "figure"
    assert Path(first["artifacts"][0]["path"]).is_file()
    assert first["artifacts"][0]["visualization_id"] == first["visualization_id"]

    from bioa.agent.visualization_flow import ensure_initial_visualization_for_result

    with db_base.SessionLocal() as db:
        project = db.get(Project, env.project_id)
        second = ensure_initial_visualization_for_result(
            db,
            project,
            analysis_result_id=env.result_id,
            settings=env.settings,
            roots=[str(env.data_root), str(env.store_root)],
        )
    assert second["ok"] is True
    assert second["created"] is False
    assert second["visualization_id"] == first["visualization_id"]
    assert second["version_number"] == 1
    assert len(_visualizations(env.project_id)) == 1

    with db_base.SessionLocal() as db:
        project = db.get(Project, env.project_id)
        failed = ensure_initial_visualization_for_result(
            db,
            project,
            analysis_result_id="res-does-not-exist",
            settings=env.settings,
            roots=[str(env.data_root), str(env.store_root)],
        )
    assert failed["ok"] is False
    assert failed["created"] is False
    assert failed.get("error")
    assert len(_visualizations(env.project_id)) == 1
    assert _context(env.project_id)["latest_visualization"]["visualization_id"] == first[
        "visualization_id"
    ]
