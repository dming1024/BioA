"""WP2-C1 Task 3: staged publication, reconcile and artifact regeneration tests."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, Visualization, VisualizationVersion
from bioa.presentation.renderer_registry import FigureArtifact
from bioa.presentation.renderers.volcano import VolcanoRenderer
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization.data import ADAPTER_VERSION, VisualizationData
from bioa.visualization.errors import (
    VisualizationArtifactIntegrityError,
    VisualizationDataIntegrityError,
    VisualizationPublicationError,
    VisualizationStaleError,
    VisualizationVersionConflictError,
)
from bioa.visualization.models import (
    VisualizationDataRef,
    VisualizationSpec,
    new_version_id,
    new_visualization_id,
)
from bioa.visualization.publication import (
    STAGING_DIRNAME,
    VISUALIZATIONS_DIRNAME,
    ReconcileReport,
    StagedRender,
    canonical_artifact_path,
    publish_staged_version,
    reconcile_visualization_artifacts,
    regenerate_version_artifact,
    render_to_staging,
)
from bioa.visualization.registry import get_chart_registration
from bioa.visualization.service import load_and_validate_result_artifact
from bioa.visualization.versioning import (
    create_version,
    create_visualization,
    get_current_version,
    get_visualization,
    list_versions,
)

_VERSION_COLUMNS = (
    "id, visualization_id, version_number, parent_version_id, operation, "
    "user_request, spec_json, renderer_metadata_json, output_artifact_refs_json, "
    "created_at"
)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'render_pub.db'}")
    try:
        migrate_database(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        session = Session()
        session.add(Project(id="p1", name="P1"))
        session.commit()
        try:
            yield session
        finally:
            session.close()
    finally:
        engine.dispose()


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass
class _Env:
    store_root: Path
    store: ArtifactStore
    result: AnalysisResult
    artifact: ArtifactRecord
    file_path: Path
    sha256: str
    source_bytes: bytes


def _make_env(
    tmp_path: Path,
    *,
    rows=None,
    result_id: str = "res-volcano-1",
    project_id: str = "p1",
) -> _Env:
    store_root = tmp_path / "ws"
    store = ArtifactStore(store_root)
    file_path = store_root / "source" / "DE_result.csv"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    rows = rows or [
        ("TP53", 2.5, 1e-4, 0.001),
        ("EGFR", -2.0, 1e-3, 0.01),
        ("MYC", 0.1, 0.5, 0.8),
        ("BRCA1", 2.0, 1e-3, 0.02),
    ]
    with file_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj"])
        for row in rows:
            writer.writerow(["" if value is None else value for value in row])
    source_bytes = file_path.read_bytes()
    artifact = ArtifactRecord.from_file("de_result", file_path)
    result = AnalysisResult(
        result_id=result_id,
        project_id=project_id,
        skill_name="demo",
        summary={"padj_cutoff": 0.05, "lfc_cutoff": 1.0},
        parameters={},
        artifacts=[artifact],
    )
    store.save_result(result)
    return _Env(
        store_root=store_root,
        store=store,
        result=result,
        artifact=artifact,
        file_path=file_path,
        sha256=_sha256_bytes(source_bytes),
        source_bytes=source_bytes,
    )


def _spec(
    env: _Env,
    *,
    visualization_id: str | None = None,
    filters: dict | None = None,
    annotations: dict | None = None,
    style: dict | None = None,
) -> VisualizationSpec:
    return VisualizationSpec(
        visualization_id=visualization_id or new_visualization_id(),
        analysis_result_id=env.result.result_id,
        chart_type="volcano",
        data_ref=VisualizationDataRef(
            artifact_id=env.artifact.artifact_id,
            content_hash=env.sha256,
            name=env.artifact.name,
        ),
        filters=filters or {},
        annotations=annotations or {},
        style=style or {},
    )


def _load_volcano(db, env: _Env, spec: VisualizationSpec):
    validated = load_and_validate_result_artifact(
        db,
        project_id="p1",
        analysis_result_id=spec.analysis_result_id,
        data_ref=spec.data_ref,
        store_root=env.store_root,
    )
    registration = get_chart_registration(spec.chart_type)
    data = registration.adapter.load(validated, spec)
    return validated, registration, data


def _render_staged(
    db,
    env: _Env,
    spec: VisualizationSpec,
    *,
    output_root: Path,
    version_id: str | None = None,
    version_number: int = 1,
    parent_version_id: str | None = None,
    extra_metadata: dict | None = None,
) -> StagedRender:
    _, registration, data = _load_volcano(db, env, spec)
    return render_to_staging(
        output_root=output_root,
        spec=spec,
        data=data,
        registration=registration,
        version_id=version_id or new_version_id(),
        version_number=version_number,
        parent_version_id=parent_version_id,
        extra_metadata=extra_metadata,
    )


def _version_row(db, version_id: str) -> dict:
    db.expire_all()
    row = (
        db.execute(
            text(
                f"SELECT {_VERSION_COLUMNS} FROM visualization_versions WHERE id = :id"
            ),
            {"id": version_id},
        )
        .mappings()
        .one()
    )
    return dict(row)


def _version_rows(db) -> list[dict]:
    db.expire_all()
    rows = db.execute(
        text(
            f"SELECT {_VERSION_COLUMNS} FROM visualization_versions "
            "ORDER BY visualization_id, version_number"
        )
    ).mappings()
    return [dict(row) for row in rows]


def _staging_entries(output_root: Path) -> list[Path]:
    staging = output_root / VISUALIZATIONS_DIRNAME / STAGING_DIRNAME
    if not staging.is_dir():
        return []
    return sorted(staging.iterdir())


def _file_sha256(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


# ---------------------------------------------------------------------------
# Versioning pre_commit hooks
# ---------------------------------------------------------------------------


def test_versioning_pre_commit_hooks_order_rollback_and_cleanup(db, monkeypatch):
    events: list[object] = []
    cleanups: list[str] = []
    original_commit = db.commit

    def recording_commit():
        events.append("commit")
        original_commit()

    monkeypatch.setattr(db, "commit", recording_commit)

    hook_spec = {
        "analysis_result_id": "res-hook",
        "chart_type": "volcano",
        "data_ref": {
            "artifact_id": "art-hook",
            "content_hash": "sha256:" + "b" * 64,
        },
        "visualization_id": "viz-hook-001",
    }

    def initial_hook(viz, version):
        assert viz.id == "viz-hook-001"
        assert version.id == "vviz-hook-0001"
        assert version.version_number == 1
        assert viz.current_version_id == version.id
        # Row is already flushed inside the transaction.
        assert db.query(VisualizationVersion).filter_by(id=version.id).count() == 1
        events.append("hook_initial")
        return lambda: cleanups.append("initial")

    viz, v1 = create_visualization(
        db,
        project_id="p1",
        spec=hook_spec,
        version_id="vviz-hook-0001",
        pre_commit=initial_hook,
    )
    assert events == ["hook_initial", "commit"]
    assert v1.id == "vviz-hook-0001"
    assert viz.current_version_id == "vviz-hook-0001"
    assert cleanups == []

    events.clear()

    def version_hook(version):
        assert version.id == "vviz-hook-0002"
        assert version.version_number == 2
        events.append("hook_v2")
        return lambda: cleanups.append("v2")

    v2 = create_version(
        db,
        visualization_id=viz.id,
        spec={**hook_spec, "chart_type": "volcano"},
        operation="UPDATE",
        version_id="vviz-hook-0002",
        pre_commit=version_hook,
    )
    assert events == ["hook_v2", "commit"]
    assert v2.id == "vviz-hook-0002"
    assert v2.version_number == 2
    assert get_visualization(db, viz.id).current_version_id == "vviz-hook-0002"
    assert cleanups == []

    # A raising hook rolls back the new version and leaves current unchanged.
    rows_before = _version_rows(db)

    def raising_hook(version):
        raise RuntimeError("pre-commit hook failure")

    with pytest.raises(RuntimeError, match="pre-commit hook failure"):
        create_version(
            db,
            visualization_id=viz.id,
            spec=hook_spec,
            operation="UPDATE",
            version_id="vviz-hook-bad1",
            pre_commit=raising_hook,
        )
    assert _version_rows(db) == rows_before
    assert get_visualization(db, viz.id).current_version_id == "vviz-hook-0002"
    assert db.get(VisualizationVersion, "vviz-hook-bad1") is None

    # Commit failure rolls back and calls the cleanup returned by the hook.
    def cleanup_hook(version):
        return lambda: cleanups.append(version.id)

    events.clear()
    with monkeypatch.context() as patch:
        patch.setattr(
            db,
            "commit",
            lambda: (_ for _ in ()).throw(RuntimeError("simulated commit failure")),
        )
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            create_version(
                db,
                visualization_id=viz.id,
                spec=hook_spec,
                operation="UPDATE",
                version_id="vviz-hook-fail",
                pre_commit=cleanup_hook,
            )

    assert cleanups == ["vviz-hook-fail"]
    assert _version_rows(db) == rows_before
    assert get_visualization(db, viz.id).current_version_id == "vviz-hook-0002"
    assert db.get(VisualizationVersion, "vviz-hook-fail") is None


# ---------------------------------------------------------------------------
# render_to_staging
# ---------------------------------------------------------------------------


def test_render_to_staging_validates_svg_metadata_and_cleans_on_failure(db, tmp_path, monkeypatch):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(
        env,
        visualization_id="viz-stage-001",
        filters={"display_only": {"max_padj": 0.05}},
        annotations={
            "reference_lines": {"padj_threshold": 0.01, "logfc_threshold": 1.5},
            "highlight_genes": ["TP53"],
            "top_n_up": 1,
            "top_n_down": 1,
        },
        style={"theme": "lancet"},
    )
    staged = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-stage-0001",
        extra_metadata={
            "visualization_id": "viz-hacked",
            "analyses_rerun": True,
            "analysis_rerun": True,
            "n_up": 999,
            "custom_note": "kept",
        },
    )
    try:
        assert isinstance(staged, StagedRender)
        assert staged.visualization_id == "viz-stage-001"
        assert staged.version_id == "vviz-stage-0001"
        assert staged.version_number == 1
        assert staged.parent_version_id is None
        assert staged.renderer == "volcano"
        assert staged.final_path == canonical_artifact_path(
            output_root, "viz-stage-001", 1, "volcano"
        )
        assert staged.final_path == (
            output_root
            / VISUALIZATIONS_DIRNAME
            / "viz-stage-001"
            / "v1"
            / "volcano.svg"
        )
        assert not staged.final_path.exists()
        assert staged.staging_dir.parent == (
            output_root / VISUALIZATIONS_DIRNAME / STAGING_DIRNAME
        )
        assert staged.staging_path == staged.staging_dir / "render.svg"
        assert staged.staging_path.is_file()
        assert staged.staging_path.read_text(encoding="utf-8") == staged.svg
        assert staged.sha256 == _sha256_bytes(staged.svg.encode("utf-8"))
        assert staged.sha256.startswith("sha256:")

        meta = staged.metadata
        assert meta["visualization_id"] == "viz-stage-001"
        assert meta["visualization_version_id"] == "vviz-stage-0001"
        assert meta["visualization_version_number"] == 1
        assert meta["spec_schema_version"] == spec.schema_version
        assert meta["analysis_result_id"] == env.result.result_id
        assert meta["source_result_id"] == env.result.result_id
        assert meta["data_ref"] == {
            "artifact_id": env.artifact.artifact_id,
            "content_hash": env.sha256,
        }
        assert meta["adapter_version"] == ADAPTER_VERSION
        assert meta["renderer"] == "volcano"
        assert meta["analysis_rerun"] is False
        assert meta["display_filters"] == {"max_padj": 0.05}
        assert meta["reference_lines"] == {
            "padj_threshold": 0.01,
            "logfc_threshold": 1.5,
            "source": "spec",
        }
        assert meta["n_total"] == 4
        assert meta["n_visible"] == 3
        assert meta["n_filtered_out"] == 1
        assert meta["n_up"] == 1
        assert meta["n_down"] == 1
        assert meta["n_not_significant"] == 1
        assert meta["labeled_genes"] == ["EGFR", "TP53"]
        assert meta["top_n_up"] == 1
        assert meta["top_n_down"] == 1
        # extra metadata cannot override core IDs/booleans/counts, adds new keys
        assert meta["custom_note"] == "kept"
        for key in (
            "visualization_id",
            "visualization_version_id",
            "visualization_version_number",
            "spec_schema_version",
            "analysis_result_id",
            "source_result_id",
            "data_ref",
            "adapter_version",
            "renderer",
            "analysis_rerun",
            "display_filters",
            "reference_lines",
            "n_total",
            "n_visible",
            "n_filtered_out",
            "n_up",
            "n_down",
            "n_not_significant",
            "labeled_genes",
            "top_n_up",
            "top_n_down",
        ):
            assert key in meta

        # SVG metadata comment embeds the ID/version metadata.
        comment = staged.svg.split("<!-- bioa-metadata: ", 1)[1].split(" -->", 1)[0]
        embedded = json.loads(comment)
        assert embedded["visualization_id"] == "viz-stage-001"
        assert embedded["visualization_version_id"] == "vviz-stage-0001"
        assert embedded["visualization_version_number"] == 1
        assert embedded["analysis_rerun"] is False

        ref = staged.output_ref()
        assert ref["path"] == str(staged.final_path)
        assert ref["sha256"] == staged.sha256
        assert ref["format"] == "svg"
        assert ref["renderer"] == "volcano"
    finally:
        staged.cleanup_staging()
    assert not staged.staging_dir.exists()
    assert not staged.final_path.exists()

    # Renderer raising -> PublicationError, staging cleaned, no final file.
    def exploding_render(self, result, *, style=None, params=None):
        raise ValueError("renderer exploded")

    with monkeypatch.context() as patch:
        patch.setattr(VolcanoRenderer, "render", exploding_render)
        with pytest.raises(VisualizationPublicationError):
            _render_staged(
                db,
                env,
                spec,
                output_root=output_root,
                version_id="vviz-stage-bad1",
            )
    assert _staging_entries(output_root) == []
    assert not canonical_artifact_path(output_root, spec.visualization_id, 1).exists()

    # Empty SVG -> PublicationError and staging cleanup.
    original_render = VolcanoRenderer.render

    def empty_svg_render(self, result, *, style=None, params=None):
        fig = original_render(self, result, style=style, params=params)
        return FigureArtifact(
            renderer=fig.renderer, svg="", metadata=fig.metadata, style=fig.style
        )

    with monkeypatch.context() as patch:
        patch.setattr(VolcanoRenderer, "render", empty_svg_render)
        with pytest.raises(VisualizationPublicationError):
            _render_staged(
                db,
                env,
                spec,
                output_root=output_root,
                version_id="vviz-stage-bad2",
            )
    assert _staging_entries(output_root) == []

    # Malformed SVG -> PublicationError.
    def broken_svg_render(self, result, *, style=None, params=None):
        fig = original_render(self, result, style=style, params=params)
        return FigureArtifact(
            renderer=fig.renderer,
            svg="<svg><broken",
            metadata=fig.metadata,
            style=fig.style,
        )

    with monkeypatch.context() as patch:
        patch.setattr(VolcanoRenderer, "render", broken_svg_render)
        with pytest.raises(VisualizationPublicationError):
            _render_staged(
                db,
                env,
                spec,
                output_root=output_root,
                version_id="vviz-stage-bad3",
            )
    assert _staging_entries(output_root) == []

    # Missing required renderer metadata -> PublicationError.
    def missing_metadata_render(self, result, *, style=None, params=None):
        fig = original_render(self, result, style=style, params=params)
        metadata = dict(fig.metadata)
        metadata.pop("n_up", None)
        return FigureArtifact(
            renderer=fig.renderer,
            svg=fig.svg,
            metadata=metadata,
            style=fig.style,
        )

    with monkeypatch.context() as patch:
        patch.setattr(VolcanoRenderer, "render", missing_metadata_render)
        with pytest.raises(VisualizationPublicationError):
            _render_staged(
                db,
                env,
                spec,
                output_root=output_root,
                version_id="vviz-stage-bad4",
            )
    assert _staging_entries(output_root) == []

    # Pre-existing final path -> PublicationError, not overwritten.
    final_path = canonical_artifact_path(output_root, spec.visualization_id, 1)
    final_path.parent.mkdir(parents=True, exist_ok=True)
    final_path.write_bytes(b"<svg>preexisting</svg>")
    with pytest.raises(VisualizationPublicationError):
        _render_staged(
            db,
            env,
            spec,
            output_root=output_root,
            version_id="vviz-stage-bad5",
        )
    assert final_path.read_bytes() == b"<svg>preexisting</svg>"
    assert _staging_entries(output_root) == []


# ---------------------------------------------------------------------------
# publish_staged_version
# ---------------------------------------------------------------------------


def test_publish_staged_version_initial_and_next_persist_metadata_and_file(db, tmp_path, monkeypatch):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(env, visualization_id="viz-pub-001")
    staged_v1 = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-pub-0001",
        version_number=1,
    )
    v1_bytes = staged_v1.svg.encode("utf-8")

    viz, v1 = publish_staged_version(
        db,
        staged=staged_v1,
        project_id="p1",
        operation="CREATE",
        user_request="show volcano",
    )
    assert isinstance(viz, Visualization)
    assert isinstance(v1, VisualizationVersion)
    assert viz.id == "viz-pub-001"
    assert v1.id == "vviz-pub-0001"
    assert v1.version_number == 1
    assert v1.parent_version_id is None
    assert v1.operation == "CREATE"
    assert v1.user_request == "show volcano"
    assert viz.current_version_id == v1.id
    assert viz.current_version_number == 1
    assert get_current_version(db, viz.id).id == v1.id
    assert v1.spec_json == spec.model_dump(mode="json")
    assert v1.renderer_metadata_json == staged_v1.metadata
    assert v1.output_artifact_refs_json == [staged_v1.output_ref()]
    ref_v1 = v1.output_artifact_refs_json[0]
    assert ref_v1["path"] == str(staged_v1.final_path)
    assert ref_v1["sha256"] == staged_v1.sha256
    assert ref_v1["format"] == "svg"
    assert ref_v1["renderer"] == "volcano"
    assert staged_v1.final_path.is_file()
    assert staged_v1.final_path.read_bytes() == v1_bytes
    assert _sha256_bytes(staged_v1.final_path.read_bytes()) == staged_v1.sha256
    assert not staged_v1.staging_dir.exists()

    v1_row_before = _version_row(db, v1.id)

    # v2 publication with expected parent/version.
    spec_v2 = _spec(
        env,
        visualization_id="viz-pub-001",
        annotations={"highlight_genes": ["TP53"], "top_n_up": 2},
    )
    staged_v2 = _render_staged(
        db,
        env,
        spec_v2,
        output_root=output_root,
        version_id="vviz-pub-0002",
        version_number=2,
        parent_version_id=v1.id,
    )
    viz2, v2 = publish_staged_version(
        db,
        staged=staged_v2,
        project_id="p1",
        operation="STYLE_UPDATE",
        user_request="highlight TP53",
        expected_parent_version_id=v1.id,
        expected_version_number=2,
    )
    assert viz2.id == viz.id
    assert v2.id == "vviz-pub-0002"
    assert v2.version_number == 2
    assert v2.parent_version_id == v1.id
    assert v2.operation == "STYLE_UPDATE"
    assert v2.user_request == "highlight TP53"
    assert v2.renderer_metadata_json == staged_v2.metadata
    assert v2.output_artifact_refs_json == [staged_v2.output_ref()]
    assert get_visualization(db, viz.id).current_version_id == v2.id
    assert get_visualization(db, viz.id).current_version_number == 2
    assert _version_row(db, v1.id) == v1_row_before
    assert [v.version_number for v in list_versions(db, viz.id)] == [1, 2]
    assert staged_v2.final_path.is_file()
    assert staged_v2.final_path.read_bytes() == staged_v2.svg.encode("utf-8")
    assert staged_v1.final_path.is_file()
    assert staged_v1.final_path.read_bytes() == v1_bytes
    assert not staged_v2.staging_dir.exists()

    # Commit failure: no new version, published final removed, staging cleaned.
    spec_v3 = _spec(env, visualization_id="viz-pub-001")
    staged_v3 = _render_staged(
        db,
        env,
        spec_v3,
        output_root=output_root,
        version_id="vviz-pub-0003",
        version_number=3,
        parent_version_id=v2.id,
    )
    rows_before = _version_rows(db)
    with monkeypatch.context() as patch:
        patch.setattr(
            db,
            "commit",
            lambda: (_ for _ in ()).throw(RuntimeError("commit failed")),
        )
        with pytest.raises(RuntimeError, match="commit failed"):
            publish_staged_version(
                db,
                staged=staged_v3,
                project_id="p1",
                operation="UPDATE",
                expected_parent_version_id=v2.id,
                expected_version_number=3,
            )
    assert _version_rows(db) == rows_before
    assert get_visualization(db, viz.id).current_version_id == v2.id
    assert get_visualization(db, viz.id).current_version_number == 2
    assert not staged_v3.final_path.exists()
    assert not staged_v3.staging_dir.exists()
    assert _staging_entries(output_root) == []


def test_publish_staged_version_conflict_discards_staging_without_orphan(db, tmp_path):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(env, visualization_id="viz-conflict-001")
    staged_v1 = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-conflict-0001",
        version_number=1,
    )
    viz, v1 = publish_staged_version(
        db,
        staged=staged_v1,
        project_id="p1",
        operation="CREATE",
    )
    rows_before = _version_rows(db)
    viz_before = get_visualization(db, viz.id)
    assert viz_before.current_version_id == v1.id

    # Wrong expected version number -> conflict, no file, staging cleaned.
    staged_bad_num = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-conflict-0002",
        version_number=2,
        parent_version_id=v1.id,
    )
    with pytest.raises(VisualizationVersionConflictError):
        publish_staged_version(
            db,
            staged=staged_bad_num,
            project_id="p1",
            operation="UPDATE",
            expected_parent_version_id=v1.id,
            expected_version_number=99,
        )
    assert _version_rows(db) == rows_before
    assert get_visualization(db, viz.id).current_version_id == v1.id
    assert not staged_bad_num.final_path.exists()
    assert not staged_bad_num.staging_dir.exists()

    # Wrong expected parent -> conflict, no file, staging cleaned.
    staged_bad_parent = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-conflict-0003",
        version_number=2,
        parent_version_id=v1.id,
    )
    with pytest.raises(VisualizationVersionConflictError):
        publish_staged_version(
            db,
            staged=staged_bad_parent,
            project_id="p1",
            operation="UPDATE",
            expected_parent_version_id="vviz-doesnotexist",
            expected_version_number=2,
        )
    assert _version_rows(db) == rows_before
    assert get_visualization(db, viz.id).current_version_id == v1.id
    assert not staged_bad_parent.final_path.exists()
    assert not staged_bad_parent.staging_dir.exists()
    assert _staging_entries(output_root) == []


# ---------------------------------------------------------------------------
# reconcile
# ---------------------------------------------------------------------------


def test_reconcile_removes_stale_staging_and_orphan_final_keeps_referenced_and_reports_missing(
    db, tmp_path
):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(env, visualization_id="viz-reconcile-001")
    staged_v1 = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-reconcile-0001",
        version_number=1,
    )
    viz, v1 = publish_staged_version(
        db, staged=staged_v1, project_id="p1", operation="CREATE"
    )
    spec_v2 = _spec(env, visualization_id="viz-reconcile-001")
    staged_v2 = _render_staged(
        db,
        env,
        spec_v2,
        output_root=output_root,
        version_id="vviz-reconcile-0002",
        version_number=2,
        parent_version_id=v1.id,
    )
    _, v2 = publish_staged_version(
        db,
        staged=staged_v2,
        project_id="p1",
        operation="UPDATE",
        expected_parent_version_id=v1.id,
        expected_version_number=2,
    )
    v1_bytes = staged_v1.final_path.read_bytes()
    v2_path = staged_v2.final_path
    v2_bytes = v2_path.read_bytes()

    # Stale staging dir (old mtime) and fresh staging dir.
    staging_root = output_root / VISUALIZATIONS_DIRNAME / STAGING_DIRNAME
    stale_dir = staging_root / "stale-candidate"
    stale_dir.mkdir(parents=True)
    stale_file = stale_dir / "render.svg"
    stale_file.write_text("<svg/>", encoding="utf-8")
    old_time = time.time() - 7200
    os.utime(stale_file, (old_time, old_time))
    os.utime(stale_dir, (old_time, old_time))
    fresh_dir = staging_root / "fresh-candidate"
    fresh_dir.mkdir(parents=True)
    (fresh_dir / "render.svg").write_text("<svg/>", encoding="utf-8")

    # Unreferenced orphan final file and unrelated file outside visualizations.
    orphan = (
        output_root
        / VISUALIZATIONS_DIRNAME
        / "viz-reconcile-001"
        / "v9"
        / "volcano.svg"
    )
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"<svg>orphan</svg>")
    outside = output_root / "unrelated.txt"
    outside.write_text("keep me", encoding="utf-8")

    rows_before = _version_rows(db)
    report = reconcile_visualization_artifacts(
        db, output_root=output_root, stale_staging_seconds=3600.0
    )
    assert isinstance(report, ReconcileReport)
    assert str(stale_dir) in report.removed_staging_paths
    assert str(fresh_dir) not in report.removed_staging_paths
    assert not stale_dir.exists()
    assert fresh_dir.is_dir()
    assert str(orphan) in report.removed_orphan_files
    assert not orphan.exists()
    assert staged_v1.final_path.is_file()
    assert staged_v1.final_path.read_bytes() == v1_bytes
    assert v2_path.is_file()
    assert v2_path.read_bytes() == v2_bytes
    assert outside.read_text(encoding="utf-8") == "keep me"
    assert report.missing_referenced_files == []
    assert _version_rows(db) == rows_before

    # Missing referenced file is reported and never deleted from records.
    v2_path.unlink()
    report2 = reconcile_visualization_artifacts(
        db, output_root=output_root, stale_staging_seconds=3600.0
    )
    assert report2.missing_referenced_files == [
        {
            "visualization_id": viz.id,
            "version_id": v2.id,
            "path": str(v2_path),
        }
    ]
    assert staged_v1.final_path.is_file()
    assert _version_rows(db) == rows_before

    # stale_staging_seconds=0 removes the remaining fresh staging dir.
    report3 = reconcile_visualization_artifacts(
        db, output_root=output_root, stale_staging_seconds=0
    )
    assert str(fresh_dir) in report3.removed_staging_paths
    assert not fresh_dir.exists()
    assert _version_rows(db) == rows_before


# ---------------------------------------------------------------------------
# regenerate_version_artifact
# ---------------------------------------------------------------------------


def test_regenerate_missing_artifact_restores_bytes_without_mutating_version_row(
    db, tmp_path, monkeypatch
):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(
        env,
        visualization_id="viz-regen-001",
        annotations={"highlight_genes": ["TP53"], "top_n_up": 1},
    )
    staged = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-regen-0001",
        version_number=1,
    )
    viz, v1 = publish_staged_version(
        db, staged=staged, project_id="p1", operation="CREATE"
    )
    canonical = staged.final_path
    original_bytes = canonical.read_bytes()
    original_sha = staged.sha256
    row_before = _version_row(db, v1.id)
    assert _sha256_bytes(original_bytes) == original_sha

    # Missing canonical file -> restored exact bytes, version row untouched.
    canonical.unlink()
    restored = regenerate_version_artifact(
        db,
        version_id=v1.id,
        store_root=env.store_root,
        output_root=output_root,
    )
    assert restored == canonical
    assert canonical.is_file()
    assert canonical.read_bytes() == original_bytes
    assert _sha256_bytes(canonical.read_bytes()) == original_sha
    assert _version_row(db, v1.id) == row_before
    assert _staging_entries(output_root) == []

    # Corrupt canonical file -> atomically replaced with recorded bytes.
    canonical.write_bytes(b"<svg>corrupt</svg>")
    restored = regenerate_version_artifact(
        db,
        version_id=v1.id,
        store_root=env.store_root,
        output_root=output_root,
    )
    assert restored == canonical
    assert canonical.read_bytes() == original_bytes
    assert _sha256_bytes(canonical.read_bytes()) == original_sha
    assert _version_row(db, v1.id) == row_before
    assert _staging_entries(output_root) == []

    # Source changed -> integrity/stale error, no version row or file change.
    env.file_path.write_bytes(env.source_bytes + b"\n")
    with pytest.raises((VisualizationDataIntegrityError, VisualizationStaleError)):
        regenerate_version_artifact(
            db,
            version_id=v1.id,
            store_root=env.store_root,
            output_root=output_root,
        )
    assert canonical.read_bytes() == original_bytes
    assert _version_row(db, v1.id) == row_before
    assert _staging_entries(output_root) == []

    # Restore source bytes so validation passes again.
    env.file_path.write_bytes(env.source_bytes)

    # Deterministic re-render hash mismatch -> integrity error, no overwrite.
    original_render = VolcanoRenderer.render

    def altered_render(self, result, *, style=None, params=None):
        fig = original_render(self, result, style=style, params=params)
        return FigureArtifact(
            renderer=fig.renderer,
            svg=fig.svg.replace("</svg>", "<!-- altered --></svg>"),
            metadata=fig.metadata,
            style=fig.style,
        )

    corrupt_bytes = b"<svg>corrupt-again</svg>"
    canonical.write_bytes(corrupt_bytes)
    with monkeypatch.context() as patch:
        patch.setattr(VolcanoRenderer, "render", altered_render)
        with pytest.raises(VisualizationArtifactIntegrityError):
            regenerate_version_artifact(
                db,
                version_id=v1.id,
                store_root=env.store_root,
                output_root=output_root,
            )
    assert canonical.read_bytes() == corrupt_bytes
    assert _version_row(db, v1.id) == row_before
    assert _staging_entries(output_root) == []
    assert len(list_versions(db, viz.id)) == 1
    assert get_visualization(db, viz.id).current_version_id == v1.id


# ---------------------------------------------------------------------------
# Review round 1 regression coverage
# ---------------------------------------------------------------------------


def test_render_to_staging_binds_source_result_id_to_analysis_result_id(db, tmp_path):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(env, visualization_id="viz-source-id-001")
    validated, registration, data = _load_volcano(db, env, spec)
    divergent_data = VisualizationData(
        chart_type=data.chart_type,
        adapter_version=data.adapter_version,
        header=data.header,
        rows=data.rows,
        metadata={**data.metadata, "source_result_id": "res-adapter-divergent"},
    )
    staged = render_to_staging(
        output_root=output_root,
        spec=spec,
        data=divergent_data,
        registration=registration,
        version_id="vviz-source-id-0001",
        version_number=1,
        extra_metadata={
            "source_result_id": "res-extra-divergent",
            "analysis_result_id": "res-extra-divergent",
        },
    )
    try:
        assert staged.metadata["analysis_result_id"] == env.result.result_id
        assert staged.metadata["source_result_id"] == env.result.result_id
        comment = staged.svg.split("<!-- bioa-metadata: ", 1)[1].split(" -->", 1)[0]
        embedded = json.loads(comment)
        assert embedded["analysis_result_id"] == env.result.result_id
        assert embedded["source_result_id"] == env.result.result_id
    finally:
        staged.cleanup_staging()


def test_publish_and_regenerate_with_bare_uppercase_content_hash(db, tmp_path):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    bare_upper = env.sha256.split(":", 1)[1].upper()
    base_spec = _spec(env, visualization_id="viz-barehash-001")
    spec = base_spec.model_copy(deep=True)
    spec.data_ref = spec.data_ref.model_copy(update={"content_hash": bare_upper})

    staged = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-barehash-0001",
        version_number=1,
    )
    assert staged.spec is not None
    assert staged.spec.data_ref.content_hash == env.sha256
    assert staged.metadata["data_ref"]["content_hash"] == env.sha256
    comment = staged.svg.split("<!-- bioa-metadata: ", 1)[1].split(" -->", 1)[0]
    assert json.loads(comment)["data_ref"]["content_hash"] == env.sha256

    viz, v1 = publish_staged_version(
        db, staged=staged, project_id="p1", operation="CREATE"
    )
    assert v1.spec_json["data_ref"]["content_hash"] == env.sha256
    assert v1.renderer_metadata_json["data_ref"]["content_hash"] == env.sha256
    canonical = staged.final_path
    original_bytes = canonical.read_bytes()
    row_before = _version_row(db, v1.id)

    canonical.unlink()
    restored = regenerate_version_artifact(
        db,
        version_id=v1.id,
        store_root=env.store_root,
        output_root=output_root,
    )
    assert restored == canonical
    assert canonical.read_bytes() == original_bytes
    assert _sha256_bytes(canonical.read_bytes()) == staged.sha256
    assert _version_row(db, v1.id) == row_before
    assert _staging_entries(output_root) == []


def test_regenerate_replays_non_core_extra_metadata(db, tmp_path):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(env, visualization_id="viz-extra-001")
    staged = _render_staged(
        db,
        env,
        spec,
        output_root=output_root,
        version_id="vviz-extra-0001",
        version_number=1,
        extra_metadata={
            "custom_note": "kept",
            "provenance_tag": {"b": 2, "a": 1},
            "source_result_id": "res-divergent",
        },
    )
    assert staged.metadata["custom_note"] == "kept"
    assert staged.metadata["provenance_tag"] == {"b": 2, "a": 1}
    assert staged.metadata["source_result_id"] == env.result.result_id

    viz, v1 = publish_staged_version(
        db, staged=staged, project_id="p1", operation="CREATE"
    )
    canonical = staged.final_path
    original_bytes = canonical.read_bytes()
    row_before = _version_row(db, v1.id)

    canonical.unlink()
    restored = regenerate_version_artifact(
        db,
        version_id=v1.id,
        store_root=env.store_root,
        output_root=output_root,
    )
    assert restored == canonical
    assert canonical.read_bytes() == original_bytes
    assert _sha256_bytes(canonical.read_bytes()) == staged.sha256
    assert _version_row(db, v1.id) == row_before
    assert _staging_entries(output_root) == []


def test_publish_rejects_mismatched_staged_final_path_spec_and_metadata(db, tmp_path):
    env = _make_env(tmp_path)
    output_root = tmp_path / "output"
    spec = _spec(env, visualization_id="viz-verify-001")

    def fresh_staged(version_id: str) -> StagedRender:
        return _render_staged(
            db,
            env,
            spec,
            output_root=output_root,
            version_id=version_id,
            version_number=1,
        )

    # Non-canonical final path is rejected before DB write/publication.
    staged = fresh_staged("vviz-verify-0001")
    bad_final = replace(
        staged, final_path=tmp_path / "elsewhere" / "v1" / "volcano.svg"
    )
    with pytest.raises(VisualizationPublicationError):
        publish_staged_version(
            db, staged=bad_final, project_id="p1", operation="CREATE"
        )
    assert db.query(Visualization).filter_by(id=spec.visualization_id).count() == 0
    assert not bad_final.final_path.exists()
    assert not staged.final_path.exists()
    assert not staged.staging_dir.exists()

    # Spec chart_type not matching staged renderer/chart identity.
    staged = fresh_staged("vviz-verify-0002")
    bad_chart = replace(
        staged, spec=spec.model_copy(update={"chart_type": "pca"})
    )
    with pytest.raises(VisualizationPublicationError):
        publish_staged_version(
            db, staged=bad_chart, project_id="p1", operation="CREATE"
        )
    assert db.query(Visualization).filter_by(id=spec.visualization_id).count() == 0
    assert not staged.final_path.exists()
    assert not staged.staging_dir.exists()

    # Spec schema_version not matching staged metadata.
    staged = fresh_staged("vviz-verify-0003")
    bad_schema = replace(
        staged,
        spec=spec.model_copy(
            update={"schema_version": "bioa.visualization_spec/v99"}
        ),
    )
    with pytest.raises(VisualizationPublicationError):
        publish_staged_version(
            db, staged=bad_schema, project_id="p1", operation="CREATE"
        )
    assert db.query(Visualization).filter_by(id=spec.visualization_id).count() == 0
    assert not staged.final_path.exists()
    assert not staged.staging_dir.exists()

    # Metadata source_result_id diverging from analysis_result_id.
    staged = fresh_staged("vviz-verify-0004")
    bad_source = replace(
        staged,
        metadata={**staged.metadata, "source_result_id": "res-divergent"},
    )
    with pytest.raises(VisualizationPublicationError):
        publish_staged_version(
            db, staged=bad_source, project_id="p1", operation="CREATE"
        )
    assert db.query(Visualization).filter_by(id=spec.visualization_id).count() == 0
    assert not staged.final_path.exists()
    assert not staged.staging_dir.exists()

    # Metadata visualization_id/version id mismatch.
    staged = fresh_staged("vviz-verify-0005")
    bad_meta = replace(
        staged,
        metadata={
            **staged.metadata,
            "visualization_id": "viz-other-999",
            "visualization_version_id": "vviz-other-999",
        },
    )
    with pytest.raises(VisualizationPublicationError):
        publish_staged_version(
            db, staged=bad_meta, project_id="p1", operation="CREATE"
        )
    assert db.query(Visualization).filter_by(id=spec.visualization_id).count() == 0
    assert not staged.final_path.exists()
    assert not staged.staging_dir.exists()
