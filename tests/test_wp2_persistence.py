"""WP2-A Task 2: immutable visualization version repository tests."""

from __future__ import annotations

import re

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, Visualization, VisualizationVersion
from bioa.presentation.style import StyleSpec
from bioa.visualization import (
    VisualizationChartTypeMismatchError,
    VisualizationDataIntegrityError,
    VisualizationDataRef,
    VisualizationError,
    VisualizationNotFoundError,
    VisualizationOwnershipError,
    VisualizationSpec,
    VisualizationStaleError,
    VisualizationValidationError,
    VisualizationVersionConflictError,
    new_version_id,
)
from bioa.visualization import versioning
from bioa.visualization.versioning import (
    create_version,
    create_visualization,
    get_current_version,
    get_version,
    get_visualization,
    list_versions,
    list_visualizations,
    restore_version,
    version_spec,
)

_VERSION_COLUMNS = (
    "id, visualization_id, version_number, parent_version_id, operation, "
    "user_request, spec_json, renderer_metadata_json, output_artifact_refs_json, "
    "created_at"
)
_VISUALIZATION_COLUMNS = (
    "id, project_id, analysis_result_id, chart_type, current_version_id, "
    "current_version_number, created_at, updated_at"
)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'viz.db'}")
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


def _spec(viz_id=None, chart_type="volcano", result_id="res-1", artifact_id="art-1"):
    payload = {
        "analysis_result_id": result_id,
        "chart_type": chart_type,
        "data_ref": VisualizationDataRef(
            artifact_id=artifact_id,
            content_hash="sha256:" + "a" * 64,
        ),
    }
    if viz_id is not None:
        payload["visualization_id"] = viz_id
    return VisualizationSpec(**payload)


def _version_row(db, version_id):
    db.expire_all()
    row = (
        db.execute(
            text(f"SELECT {_VERSION_COLUMNS} FROM visualization_versions WHERE id = :id"),
            {"id": version_id},
        )
        .mappings()
        .one()
    )
    return dict(row)


def _version_rows(db):
    db.expire_all()
    rows = db.execute(
        text(
            f"SELECT {_VERSION_COLUMNS} FROM visualization_versions "
            "ORDER BY visualization_id, version_number"
        )
    ).mappings()
    return [dict(row) for row in rows]


def _viz_row(db, visualization_id):
    db.expire_all()
    row = (
        db.execute(
            text(f"SELECT {_VISUALIZATION_COLUMNS} FROM visualizations WHERE id = :id"),
            {"id": visualization_id},
        )
        .mappings()
        .one()
    )
    return dict(row)


def test_create_visualization_writes_v1_and_current_pointer(db):
    spec = _spec(viz_id="viz-create-0001")
    viz, version = create_visualization(
        db,
        project_id="p1",
        spec=spec,
        operation="CREATE",
        user_request="show volcano",
        renderer_metadata={"renderer": "volcano"},
        output_artifact_refs=[{"path": "/tmp/out.svg", "format": "svg"}],
    )

    assert isinstance(viz, Visualization)
    assert isinstance(version, VisualizationVersion)
    assert viz.id == spec.visualization_id == "viz-create-0001"
    assert viz.project_id == "p1"
    assert viz.analysis_result_id == "res-1"
    assert viz.chart_type == "volcano"
    assert viz.current_version_id == version.id
    assert viz.current_version_number == 1

    assert version.visualization_id == viz.id
    assert version.version_number == 1
    assert version.parent_version_id is None
    assert version.operation == "CREATE"
    assert version.user_request == "show volcano"
    assert version.spec_json == spec.model_dump(mode="json")
    assert version.renderer_metadata_json == {"renderer": "volcano"}
    assert version.output_artifact_refs_json == [{"path": "/tmp/out.svg", "format": "svg"}]
    assert version.created_at is not None
    assert re.fullmatch(r"vviz-[0-9a-f]{12}", version.id)
    assert len(version.id) == len("vviz-") + 12

    assert db.query(Visualization).count() == 1
    assert db.query(VisualizationVersion).count() == 1
    assert get_visualization(db, viz.id).id == viz.id
    assert get_version(db, version.id).id == version.id
    assert get_current_version(db, viz.id).id == version.id


def test_new_version_id_format_and_explicit_version_id(db):
    first = new_version_id()
    second = new_version_id()
    assert re.fullmatch(r"vviz-[0-9a-f]{12}", first)
    assert re.fullmatch(r"vviz-[0-9a-f]{12}", second)
    assert first != second

    spec = _spec(viz_id="viz-explicit-001")
    viz, version = create_visualization(
        db,
        project_id="p1",
        spec=spec,
        version_id="vviz-explicit0001",
    )
    assert version.id == "vviz-explicit0001"
    assert viz.current_version_id == "vviz-explicit0001"
    assert viz.current_version_number == 1


def test_create_visualization_rejects_missing_project_and_duplicate_id(db):
    with pytest.raises(VisualizationOwnershipError):
        create_visualization(
            db,
            project_id="p-missing",
            spec=_spec(viz_id="viz-missing-proj"),
        )
    assert db.query(Visualization).count() == 0
    assert db.query(VisualizationVersion).count() == 0

    spec = _spec(viz_id="viz-duplicate-001")
    create_visualization(db, project_id="p1", spec=spec)
    rows_before = _version_rows(db)
    with pytest.raises(VisualizationValidationError):
        create_visualization(db, project_id="p1", spec=_spec(viz_id="viz-duplicate-001"))
    assert db.query(Visualization).count() == 1
    assert db.query(VisualizationVersion).count() == 1
    assert _version_rows(db) == rows_before


def test_create_functions_reject_invalid_spec_without_writing(db):
    bad_spec = _spec(viz_id="viz-invalid-001").model_dump(mode="json")
    bad_spec["chart_type"] = "pie_chart"
    with pytest.raises(VisualizationValidationError):
        create_visualization(db, project_id="p1", spec=bad_spec)
    assert db.query(Visualization).count() == 0
    assert db.query(VisualizationVersion).count() == 0

    viz, _ = create_visualization(db, project_id="p1", spec=_spec(viz_id="viz-valid-0001"))
    bad_version_spec = _spec(viz_id=viz.id).model_dump(mode="json")
    bad_version_spec["schema_version"] = "bioa.visualization_spec/v99"
    with pytest.raises(VisualizationValidationError):
        create_version(db, visualization_id=viz.id, spec=bad_version_spec, operation="UPDATE")
    assert db.query(VisualizationVersion).count() == 1


def test_create_visualization_rolls_back_on_commit_failure(db, monkeypatch):
    def _boom():
        raise RuntimeError("simulated commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(db, "commit", _boom)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            create_visualization(
                db,
                project_id="p1",
                spec=_spec(viz_id="viz-rollback-01"),
            )

    assert db.query(Visualization).filter_by(id="viz-rollback-01").count() == 0
    assert db.query(VisualizationVersion).count() == 0


def test_create_version_increments_and_preserves_previous_version_row(db):
    viz, v1 = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-increment-01"),
    )
    v1_before = _version_row(db, v1.id)

    spec2 = _spec(viz_id=viz.id).model_copy(update={"annotations": {"top_n_up": 5}})
    v2 = create_version(
        db,
        visualization_id=viz.id,
        spec=spec2,
        operation="STYLE_UPDATE",
        user_request="highlight top genes",
        renderer_metadata={"renderer": "volcano", "theme": "nature"},
        output_artifact_refs=[{"path": "/tmp/v2.svg"}],
    )
    assert v2.version_number == 2
    assert v2.parent_version_id == v1.id
    assert v2.visualization_id == viz.id
    assert v2.operation == "STYLE_UPDATE"
    assert v2.user_request == "highlight top genes"
    assert v2.spec_json == spec2.model_dump(mode="json")
    assert v2.renderer_metadata_json == {"renderer": "volcano", "theme": "nature"}
    assert v2.output_artifact_refs_json == [{"path": "/tmp/v2.svg"}]

    assert _version_row(db, v1.id) == v1_before
    db.expire_all()
    current_viz = get_visualization(db, viz.id)
    assert current_viz.current_version_id == v2.id
    assert current_viz.current_version_number == 2
    assert get_current_version(db, viz.id).id == v2.id
    assert [v.version_number for v in list_versions(db, viz.id)] == [1, 2]

    v2_before = _version_row(db, v2.id)
    v3 = create_version(
        db,
        visualization_id=viz.id,
        spec=_spec(viz_id=viz.id),
        operation="UPDATE",
    )
    assert v3.version_number == 3
    assert v3.parent_version_id == v2.id
    assert _version_row(db, v2.id) == v2_before
    assert get_visualization(db, viz.id).current_version_number == 3


def test_create_version_rolls_back_on_commit_failure(db, monkeypatch):
    viz, v1 = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-rollback-ver"),
    )

    def _boom():
        raise RuntimeError("simulated commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(db, "commit", _boom)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            create_version(
                db,
                visualization_id=viz.id,
                spec=_spec(viz_id=viz.id),
                operation="UPDATE",
            )

    assert db.query(VisualizationVersion).filter_by(visualization_id=viz.id).count() == 1
    db.expire_all()
    refreshed = get_visualization(db, viz.id)
    assert refreshed.current_version_id == v1.id
    assert refreshed.current_version_number == 1


def test_create_version_rejects_chart_type_mismatch_without_writing(db):
    viz, _ = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-chart-001"),
    )
    rows_before = _version_rows(db)
    viz_before = _viz_row(db, viz.id)

    with pytest.raises(VisualizationChartTypeMismatchError):
        create_version(
            db,
            visualization_id=viz.id,
            spec=_spec(viz_id=viz.id, chart_type="pca"),
            operation="CHANGE_CHART",
        )

    assert _version_rows(db) == rows_before
    assert _viz_row(db, viz.id) == viz_before
    assert db.query(VisualizationVersion).filter_by(visualization_id=viz.id).count() == 1


def test_create_version_rejects_visualization_or_result_identity_mismatch(db):
    viz, _ = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-identity-001"),
    )
    rows_before = _version_rows(db)
    viz_before = _viz_row(db, viz.id)

    with pytest.raises(VisualizationValidationError):
        create_version(
            db,
            visualization_id=viz.id,
            spec=_spec(viz_id="viz-other-0001"),
            operation="UPDATE",
        )
    with pytest.raises(VisualizationValidationError):
        create_version(
            db,
            visualization_id=viz.id,
            spec=_spec(viz_id=viz.id, result_id="res-other"),
            operation="UPDATE",
        )

    assert _version_rows(db) == rows_before
    assert _viz_row(db, viz.id) == viz_before
    assert db.query(VisualizationVersion).filter_by(visualization_id=viz.id).count() == 1


def test_create_version_rejects_parent_from_other_visualization(db):
    viz_a, _ = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-parent-a0001"),
    )
    viz_b, v1_b = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-parent-b0001", result_id="res-2"),
    )
    rows_before = _version_rows(db)
    viz_a_before = _viz_row(db, viz_a.id)

    with pytest.raises(VisualizationValidationError):
        create_version(
            db,
            visualization_id=viz_a.id,
            spec=_spec(viz_id=viz_a.id),
            operation="UPDATE",
            parent_version_id=v1_b.id,
        )
    with pytest.raises(VisualizationValidationError):
        create_version(
            db,
            visualization_id=viz_a.id,
            spec=_spec(viz_id=viz_a.id),
            operation="UPDATE",
            parent_version_id="vviz-doesnotexist",
        )

    assert _version_rows(db) == rows_before
    assert _viz_row(db, viz_a.id) == viz_a_before
    assert db.query(VisualizationVersion).filter_by(visualization_id=viz_a.id).count() == 1


def test_create_version_requires_non_empty_operation_and_existing_visualization(db):
    with pytest.raises(VisualizationNotFoundError):
        create_version(
            db,
            visualization_id="viz-no-such-0001",
            spec=_spec(viz_id="viz-no-such-0001"),
            operation="UPDATE",
        )

    viz, _ = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-operation-01"),
    )
    rows_before = _version_rows(db)
    with pytest.raises(VisualizationValidationError):
        create_version(
            db,
            visualization_id=viz.id,
            spec=_spec(viz_id=viz.id),
            operation="   ",
        )
    assert _version_rows(db) == rows_before


def test_create_version_expected_checks_raise_conflict_with_attributes(db):
    viz, v1 = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-expected-001"),
    )
    rows_before = _version_rows(db)

    with pytest.raises(VisualizationVersionConflictError) as excinfo:
        create_version(
            db,
            visualization_id=viz.id,
            spec=_spec(viz_id=viz.id),
            operation="UPDATE",
            expected_parent_version_id="vviz-wrong-parent",
        )
    exc = excinfo.value
    assert exc.visualization_id == viz.id
    assert exc.expected_parent_version_id == "vviz-wrong-parent"
    assert exc.actual_parent_version_id == v1.id
    assert exc.message in str(exc)
    assert viz.id in str(exc)
    assert _version_rows(db) == rows_before

    with pytest.raises(VisualizationVersionConflictError) as excinfo:
        create_version(
            db,
            visualization_id=viz.id,
            spec=_spec(viz_id=viz.id),
            operation="UPDATE",
            expected_version_number=7,
        )
    exc = excinfo.value
    assert exc.visualization_id == viz.id
    assert exc.expected_version_number == 7
    assert exc.actual_version_number == 2
    assert exc.message in str(exc)
    assert viz.id in str(exc)
    assert _version_rows(db) == rows_before

    v2 = create_version(
        db,
        visualization_id=viz.id,
        spec=_spec(viz_id=viz.id),
        operation="UPDATE",
        expected_parent_version_id=v1.id,
        expected_version_number=2,
    )
    assert v2.version_number == 2
    assert v2.parent_version_id == v1.id


def test_restore_version_switches_current_pointer_without_changing_history(db):
    viz, v1 = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-restore-0001"),
    )
    v2 = create_version(
        db,
        visualization_id=viz.id,
        spec=_spec(viz_id=viz.id),
        operation="UPDATE",
    )
    history_before = _version_rows(db)
    viz_before = _viz_row(db, viz.id)

    restored = restore_version(
        db,
        visualization_id=viz.id,
        version_id_or_number=v1.id,
    )
    assert restored.id == v1.id
    assert restored.version_number == 1

    after_restore = _viz_row(db, viz.id)
    assert after_restore["current_version_id"] == v1.id
    assert after_restore["current_version_number"] == 1
    for column in ("id", "project_id", "analysis_result_id", "chart_type", "created_at"):
        assert after_restore[column] == viz_before[column]
    assert after_restore["updated_at"] >= viz_before["updated_at"]
    assert _version_rows(db) == history_before
    db.expire_all()
    assert get_current_version(db, viz.id).id == v1.id
    assert get_visualization(db, viz.id).current_version_number == 1

    restored_two = restore_version(
        db,
        visualization_id=viz.id,
        version_id_or_number=2,
    )
    assert restored_two.id == v2.id
    after_restore_two = _viz_row(db, viz.id)
    assert after_restore_two["current_version_id"] == v2.id
    assert after_restore_two["current_version_number"] == 2
    assert _version_rows(db) == history_before


def test_restore_version_rejects_version_from_other_visualization_and_missing(db):
    viz_a, v1_a = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-restore-a001"),
    )
    viz_b, v1_b = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-restore-b001", result_id="res-2"),
    )
    rows_before = _version_rows(db)
    viz_a_before = _viz_row(db, viz_a.id)
    viz_b_before = _viz_row(db, viz_b.id)

    with pytest.raises(VisualizationValidationError):
        restore_version(
            db,
            visualization_id=viz_a.id,
            version_id_or_number=v1_b.id,
        )
    with pytest.raises(VisualizationValidationError):
        restore_version(
            db,
            visualization_id=viz_a.id,
            version_id_or_number="vviz-missing0001",
        )
    with pytest.raises(VisualizationValidationError):
        restore_version(
            db,
            visualization_id=viz_a.id,
            version_id_or_number=99,
        )
    with pytest.raises(VisualizationNotFoundError):
        restore_version(
            db,
            visualization_id="viz-no-such-0001",
            version_id_or_number=v1_a.id,
        )

    assert _version_rows(db) == rows_before
    assert _viz_row(db, viz_a.id) == viz_a_before
    assert _viz_row(db, viz_b.id) == viz_b_before


def test_list_versions_ascending_and_list_visualizations_filters(db):
    db.add(Project(id="p2", name="P2"))
    db.commit()

    viz_a, v1 = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-list-a0001"),
    )
    v2 = create_version(
        db,
        visualization_id=viz_a.id,
        spec=_spec(viz_id=viz_a.id),
        operation="UPDATE",
    )
    v3 = create_version(
        db,
        visualization_id=viz_a.id,
        spec=_spec(viz_id=viz_a.id),
        operation="UPDATE",
    )
    viz_b, _ = create_visualization(
        db,
        project_id="p1",
        spec=_spec(viz_id="viz-list-b0001", chart_type="pca", result_id="res-2"),
    )
    viz_c, _ = create_visualization(
        db,
        project_id="p2",
        spec=_spec(viz_id="viz-list-c0001", chart_type="volcano", result_id="res-3"),
    )

    versions = list_versions(db, viz_a.id)
    assert [v.version_number for v in versions] == [1, 2, 3]
    assert [v.id for v in versions] == [v1.id, v2.id, v3.id]

    all_visualizations = list_visualizations(db)
    assert len(all_visualizations) == 3
    assert {v.id for v in all_visualizations} == {viz_a.id, viz_b.id, viz_c.id}
    assert {v.id for v in list_visualizations(db, project_id="p1")} == {
        viz_a.id,
        viz_b.id,
    }
    assert {v.id for v in list_visualizations(db, analysis_result_id="res-1")} == {
        viz_a.id
    }
    assert {v.id for v in list_visualizations(db, chart_type="volcano")} == {
        viz_a.id,
        viz_c.id,
    }
    assert {
        v.id for v in list_visualizations(db, project_id="p1", chart_type="volcano")
    } == {viz_a.id}
    assert (
        list_visualizations(
            db,
            project_id="p2",
            analysis_result_id="res-1",
            chart_type="volcano",
        )
        == []
    )


def test_version_spec_roundtrips_and_repository_has_no_version_mutation_api(db):
    spec = VisualizationSpec(
        visualization_id="viz-spec-round-01",
        analysis_result_id="res-1",
        chart_type="volcano",
        data_ref=VisualizationDataRef(
            artifact_id="art-1",
            content_hash="sha256:" + "a" * 64,
        ),
        encoding={"x": "logFC", "y": "-log10(padj)", "label": "gene"},
        filters={"display_only": {"max_padj": 0.05}},
        style=StyleSpec(theme="nature", palette="npg", font_size=14),
        annotations={"highlight_genes": ["TP53"]},
    )
    viz, v1 = create_visualization(db, project_id="p1", spec=spec)
    assert version_spec(v1) == spec
    assert isinstance(version_spec(v1), VisualizationSpec)

    v2 = create_version(
        db,
        visualization_id=viz.id,
        spec=spec,
        operation="RESTYLE",
    )
    assert version_spec(v2) == spec

    public_names = [name for name in dir(versioning) if not name.startswith("_")]
    for name in public_names:
        lowered = name.lower()
        assert "update" not in lowered, name
        assert "delete" not in lowered, name
    assert not hasattr(versioning, "update_version")
    assert not hasattr(versioning, "delete_version")


def test_error_hierarchy_and_conflict_exception_attributes():
    assert issubclass(VisualizationError, RuntimeError)
    assert issubclass(VisualizationNotFoundError, VisualizationError)
    assert issubclass(VisualizationValidationError, VisualizationError)
    assert issubclass(VisualizationOwnershipError, VisualizationValidationError)
    assert issubclass(VisualizationDataIntegrityError, VisualizationValidationError)
    assert issubclass(VisualizationStaleError, VisualizationDataIntegrityError)
    assert issubclass(VisualizationChartTypeMismatchError, VisualizationValidationError)
    assert issubclass(VisualizationVersionConflictError, VisualizationError)

    exc = VisualizationVersionConflictError(
        "viz-123",
        "expected version mismatch",
        expected_version_number=2,
        actual_version_number=3,
        expected_parent_version_id="vviz-a",
        actual_parent_version_id="vviz-b",
    )
    assert exc.visualization_id == "viz-123"
    assert exc.message == "expected version mismatch"
    assert exc.expected_version_number == 2
    assert exc.actual_version_number == 3
    assert exc.expected_parent_version_id == "vviz-a"
    assert exc.actual_parent_version_id == "vviz-b"
    assert "expected version mismatch" in str(exc)
    assert "viz-123" in str(exc)


def test_repository_canonicalizes_content_hash(db):
    hex64 = "a" * 64
    upper = hex64.upper()
    base_spec = _spec(viz_id="viz-canonical-repo")
    spec = base_spec.model_copy(
        update={
            "data_ref": base_spec.data_ref.model_copy(
                update={"content_hash": upper}
            )
        }
    )
    viz, v1 = create_visualization(db, project_id="p1", spec=spec)
    assert spec.data_ref.content_hash == upper
    assert version_spec(v1).data_ref.content_hash == "sha256:" + hex64
    assert v1.spec_json["data_ref"]["content_hash"] == "sha256:" + hex64

    next_base = _spec(viz_id=viz.id)
    v2_spec = next_base.model_copy(
        update={
            "data_ref": next_base.data_ref.model_copy(
                update={"content_hash": hex64}
            )
        }
    )
    v2 = create_version(
        db,
        visualization_id=viz.id,
        spec=v2_spec,
        operation="UPDATE",
    )
    assert v2_spec.data_ref.content_hash == hex64
    assert version_spec(v2).data_ref.content_hash == "sha256:" + hex64
    assert v2.spec_json["data_ref"]["content_hash"] == "sha256:" + hex64


def test_create_version_explicit_version_id_and_pre_commit_compatibility(db, monkeypatch):
    spec = _spec(viz_id="viz-hook-compat")
    events = []
    cleanups = []
    original_commit = db.commit

    def recording_commit():
        events.append("commit")
        original_commit()

    monkeypatch.setattr(db, "commit", recording_commit)

    def init_hook(viz, version):
        assert viz.id == "viz-hook-compat"
        assert version.id == "vviz-compat-v1"
        assert version.version_number == 1
        events.append("init_hook")
        return lambda: cleanups.append("init")

    viz, v1 = create_visualization(
        db,
        project_id="p1",
        spec=spec,
        version_id="vviz-compat-v1",
        pre_commit=init_hook,
    )
    assert events == ["init_hook", "commit"]
    assert v1.id == "vviz-compat-v1"
    assert viz.current_version_id == "vviz-compat-v1"
    assert cleanups == []

    events.clear()

    def next_hook(version):
        assert version.id == "vviz-compat-v2"
        assert version.version_number == 2
        assert isinstance(version, VisualizationVersion)
        events.append("next_hook")
        return lambda: cleanups.append("next")

    v2 = create_version(
        db,
        visualization_id=viz.id,
        spec=spec,
        operation="UPDATE",
        version_id="vviz-compat-v2",
        pre_commit=next_hook,
    )
    assert events == ["next_hook", "commit"]
    assert v2.id == "vviz-compat-v2"
    assert get_visualization(db, viz.id).current_version_id == "vviz-compat-v2"
    assert cleanups == []

    # Raising hook rolls back without moving the current pointer.
    rows_before = _version_rows(db)

    def raising_hook(version):
        raise ValueError("hook rejected")

    with pytest.raises(ValueError, match="hook rejected"):
        create_version(
            db,
            visualization_id=viz.id,
            spec=spec,
            operation="UPDATE",
            version_id="vviz-compat-v3",
            pre_commit=raising_hook,
        )
    assert _version_rows(db) == rows_before
    assert get_visualization(db, viz.id).current_version_id == "vviz-compat-v2"

    # Commit failure invokes the hook cleanup and rolls back.
    def cleanup_hook(version):
        return lambda: cleanups.append(version.id)

    with monkeypatch.context() as patch:
        patch.setattr(
            db,
            "commit",
            lambda: (_ for _ in ()).throw(RuntimeError("commit failure")),
        )
        with pytest.raises(RuntimeError, match="commit failure"):
            create_version(
                db,
                visualization_id=viz.id,
                spec=spec,
                operation="UPDATE",
                version_id="vviz-compat-v4",
                pre_commit=cleanup_hook,
            )
    assert cleanups == ["vviz-compat-v4"]
    assert _version_rows(db) == rows_before
    assert get_visualization(db, viz.id).current_version_id == "vviz-compat-v2"
    assert db.get(VisualizationVersion, "vviz-compat-v4") is None


def test_publication_error_hierarchy():
    from bioa.visualization.errors import (
        VisualizationArtifactIntegrityError,
        VisualizationPublicationError,
    )

    assert issubclass(VisualizationPublicationError, VisualizationError)
    assert issubclass(
        VisualizationArtifactIntegrityError, VisualizationDataIntegrityError
    )
