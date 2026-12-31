"""WP2-C1 Task 5: visualization export copy tests."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, VisualizationVersion
from bioa.presentation import renderer_registry
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization import (
    VISUALIZATION_SPEC_SCHEMA_VERSION,
    VisualizationValidationError,
    apply_visualization_intent,
    create_visualization_from_result,
    parse_visualization_intent,
)
from bioa.visualization.errors import VisualizationPublicationError
from bioa.visualization.exporters import (
    EXPORT_FORMATS,
    ExportResult,
    export_visualization,
)
from bioa.visualization.models import VisualizationDataRef
from bioa.visualization.publication import (
    STAGING_DIRNAME,
    VISUALIZATIONS_DIRNAME,
    canonical_artifact_path,
)
from bioa.visualization.versioning import (
    get_current_version,
    list_versions,
)

_FLOW_ROWS = [
    ("GUP1", 2.5, 1e-4, 0.001),
    ("GUP2", 2.2, 1e-4, 0.02),
    ("GDOWN1", -2.5, 1e-4, 0.001),
    ("GNUL1", 0.1, 0.5, 0.8),
    ("TP53", 2.8, 1e-6, 1e-5),
    ("EGFR", -2.4, 1e-4, 0.001),
    ("MYC", 2.3, 1e-5, 0.0005),
]


@pytest.fixture
def flow_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'export_flow.db'}")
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


def _env(base: Path, *, result_id: str = "res-export-1") -> SimpleNamespace:
    base = Path(base)
    store_root = base / "ws"
    store = ArtifactStore(store_root)
    file_path = store_root / "source" / "DE_result.csv"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj"])
        for row in _FLOW_ROWS:
            writer.writerow(row)
    source_bytes = file_path.read_bytes()
    artifact = ArtifactRecord.from_file("de_result", file_path)
    result = AnalysisResult(
        result_id=result_id,
        project_id="p1",
        skill_name="demo",
        summary={"padj_cutoff": 0.05, "lfc_cutoff": 1.0},
        parameters={},
        artifacts=[artifact],
    )
    store.save_result(result)
    return SimpleNamespace(
        store_root=store_root,
        store=store,
        file_path=file_path,
        artifact=artifact,
        result=result,
        source_bytes=source_bytes,
        source_sha256="sha256:" + hashlib.sha256(source_bytes).hexdigest(),
        output_root=base / "output",
    )


def _data_ref(env) -> VisualizationDataRef:
    return VisualizationDataRef(
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
        name=env.artifact.name,
    )


def _create_v1(db, env, *, user_request: str = "画火山图"):
    return create_visualization_from_result(
        db=db,
        project_id="p1",
        store_root=env.store_root,
        output_root=env.output_root,
        chart_type="volcano",
        data_ref=_data_ref(env),
        user_request=user_request,
    )


def _apply_phrase(db, env, visualization_id: str, phrase: str):
    intent = parse_visualization_intent(phrase, chart_type="volcano")
    return apply_visualization_intent(
        db=db,
        project_id="p1",
        visualization_id=visualization_id,
        intent=intent,
        store_root=env.store_root,
        output_root=env.output_root,
    )


def _version_row_snapshot(db, version_id: str) -> dict:
    db.expire_all()
    row = (
        db.execute(
            text("SELECT * FROM visualization_versions WHERE id = :id"),
            {"id": version_id},
        )
        .mappings()
        .one()
    )
    return dict(row)


def _version_snapshot(db, visualization_id: str) -> list[dict]:
    db.expire_all()
    rows = (
        db.execute(
            text(
                "SELECT * FROM visualization_versions "
                "WHERE visualization_id = :vid ORDER BY version_number"
            ),
            {"vid": visualization_id},
        )
        .mappings()
        .all()
    )
    return [dict(row) for row in rows]


def _version_count(db) -> int:
    db.expire_all()
    return db.query(VisualizationVersion).count()


def _embedded_metadata(svg_bytes: bytes) -> dict:
    text_value = svg_bytes.decode("utf-8")
    payload = (
        text_value.split("<!-- bioa-metadata: ", 1)[1]
        .split(" -->", 1)[0]
    )
    return json.loads(payload)


def _staging_entries(output_root: Path) -> list[Path]:
    staging = Path(output_root) / VISUALIZATIONS_DIRNAME / STAGING_DIRNAME
    if not staging.is_dir():
        return []
    return sorted(staging.iterdir())


def test_export_visualization_writes_independent_svg_copy_with_metadata_ids(
    flow_db, tmp_path
):
    env = _env(tmp_path)
    viz, v1 = _create_v1(flow_db, env)
    canonical = canonical_artifact_path(env.output_root, viz.id, 1, "volcano")
    canonical_bytes = canonical.read_bytes()
    canonical_hash = "sha256:" + hashlib.sha256(canonical_bytes).hexdigest()
    ref = v1.output_artifact_refs_json[0]
    assert ref["sha256"] == canonical_hash
    rows_before = _version_snapshot(flow_db, viz.id)
    row_before = _version_row_snapshot(flow_db, v1.id)
    count_before = _version_count(flow_db)

    out_dir = tmp_path / "exports" / "nested" / "v1"
    result = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_dir,
        store_root=env.store_root,
        output_root=env.output_root,
    )

    assert isinstance(result, ExportResult)
    assert result.visualization_id == viz.id
    assert result.version_id == v1.id
    assert result.version_number == 1
    assert result.analysis_result_id == env.result.result_id
    assert set(result.formats) == {"svg"}
    copy_path = Path(result.formats["svg"])
    assert copy_path.is_absolute()
    assert copy_path.is_file()
    assert copy_path.parent.resolve() == out_dir.resolve()
    assert copy_path.name == f"{viz.id}_v1.svg"
    assert copy_path.read_bytes() == canonical_bytes

    embedded = _embedded_metadata(copy_path.read_bytes())
    assert embedded["analysis_result_id"] == env.result.result_id
    assert embedded["visualization_id"] == viz.id
    assert embedded["visualization_version_id"] == v1.id
    assert embedded["visualization_version_number"] == 1
    assert embedded["spec_schema_version"] == VISUALIZATION_SPEC_SCHEMA_VERSION

    metadata = result.metadata
    assert metadata["analysis_result_id"] == env.result.result_id
    assert metadata["visualization_id"] == viz.id
    assert metadata["version_id"] == v1.id
    assert metadata["version_number"] == 1
    assert metadata["spec_schema_version"] == VISUALIZATION_SPEC_SCHEMA_VERSION
    assert metadata["adapter_version"] == "bioa.viz_adapter/v1"
    assert metadata["renderer"] == "volcano"
    assert metadata["analysis_rerun"] is False

    # Canonical artifact, version rows and version count are untouched.
    assert canonical.read_bytes() == canonical_bytes
    assert "sha256:" + hashlib.sha256(canonical.read_bytes()).hexdigest() == canonical_hash
    assert _version_snapshot(flow_db, viz.id) == rows_before
    assert _version_row_snapshot(flow_db, v1.id) == row_before
    assert _version_count(flow_db) == count_before
    assert get_current_version(flow_db, viz.id).id == v1.id
    assert _staging_entries(env.output_root) == []


def test_export_selected_version_by_number_and_id_and_invalid_versions(
    flow_db, tmp_path
):
    env = _env(tmp_path)
    viz, v1 = _create_v1(flow_db, env)
    v2 = _apply_phrase(flow_db, env, viz.id, "把上调基因改成红色")
    rows_before = _version_snapshot(flow_db, viz.id)
    count_before = _version_count(flow_db)

    v1_path = canonical_artifact_path(env.output_root, viz.id, 1, "volcano")
    v2_path = canonical_artifact_path(env.output_root, viz.id, 2, "volcano")
    v1_bytes = v1_path.read_bytes()
    v2_bytes = v2_path.read_bytes()
    assert v1_bytes != v2_bytes

    out_dir = tmp_path / "exports" / "selected"
    r1 = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_dir,
        store_root=env.store_root,
        output_root=env.output_root,
        version_id_or_number=1,
    )
    assert r1.version_id == v1.id
    assert r1.version_number == 1
    assert Path(r1.formats["svg"]).name == f"{viz.id}_v1.svg"
    assert Path(r1.formats["svg"]).read_bytes() == v1_bytes

    r2 = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_dir,
        store_root=env.store_root,
        output_root=env.output_root,
        version_id_or_number=v2.id,
    )
    assert r2.version_id == v2.id
    assert r2.version_number == 2
    assert Path(r2.formats["svg"]).name == f"{viz.id}_v2.svg"
    assert Path(r2.formats["svg"]).read_bytes() == v2_bytes

    # None resolves the current version (v2).
    r_current = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_dir,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert r_current.version_id == v2.id
    assert r_current.version_number == 2

    # Formats are normalized (lowercase, leading dot stripped).
    r_norm = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_dir,
        store_root=env.store_root,
        output_root=env.output_root,
        version_id_or_number=1,
        formats=[".SVG"],
    )
    assert list(r_norm.formats) == ["svg"]

    # Foreign and invalid selectors are rejected without writing rows.
    other_viz, other_v1 = _create_v1(flow_db, env, user_request="第二个火山图")
    assert other_viz.id != viz.id
    for selector in (
        99,
        0,
        -1,
        other_v1.id,
        "vviz-missing",
        "",
        True,
        1.5,
    ):
        with pytest.raises(VisualizationValidationError):
            export_visualization(
                flow_db,
                visualization_id=viz.id,
                out_dir=tmp_path / "exports" / "invalid",
                store_root=env.store_root,
                output_root=env.output_root,
                version_id_or_number=selector,
            )

    snapshots = _version_snapshot(flow_db, viz.id)
    assert snapshots[: len(rows_before)] == rows_before
    # The other visualization creation added one version row; exports added none.
    assert _version_count(flow_db) == count_before + 1
    assert get_current_version(flow_db, viz.id).id == v2.id
    assert [v.version_number for v in list_versions(flow_db, viz.id)] == [1, 2]


def test_export_regenerates_missing_canonical_without_mutating_version_row(
    flow_db, tmp_path
):
    env = _env(tmp_path)
    viz, v1 = _create_v1(flow_db, env)
    canonical = canonical_artifact_path(env.output_root, viz.id, 1, "volcano")
    original_bytes = canonical.read_bytes()
    original_hash = "sha256:" + hashlib.sha256(original_bytes).hexdigest()
    assert v1.output_artifact_refs_json[0]["sha256"] == original_hash
    row_before = _version_row_snapshot(flow_db, v1.id)
    rows_before = _version_snapshot(flow_db, viz.id)
    count_before = _version_count(flow_db)

    # Missing canonical: export regenerates exact recorded bytes and copies them.
    canonical.unlink()
    assert not canonical.exists()
    out_missing = tmp_path / "exports" / "missing"
    result = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_missing,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert canonical.is_file()
    assert canonical.read_bytes() == original_bytes
    assert (
        "sha256:" + hashlib.sha256(canonical.read_bytes()).hexdigest()
        == original_hash
    )
    copy_path = Path(result.formats["svg"])
    assert copy_path.is_file()
    assert copy_path.read_bytes() == original_bytes
    assert _version_row_snapshot(flow_db, v1.id) == row_before
    assert _version_snapshot(flow_db, viz.id) == rows_before
    assert _version_count(flow_db) == count_before

    # Corrupt canonical: export also regenerates exact recorded bytes.
    canonical.write_bytes(b"not an svg")
    out_corrupt = tmp_path / "exports" / "corrupt"
    result_corrupt = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_corrupt,
        store_root=env.store_root,
        output_root=env.output_root,
        version_id_or_number=1,
    )
    assert canonical.read_bytes() == original_bytes
    assert (
        "sha256:" + hashlib.sha256(canonical.read_bytes()).hexdigest()
        == original_hash
    )
    assert Path(result_corrupt.formats["svg"]).read_bytes() == original_bytes
    assert _version_row_snapshot(flow_db, v1.id) == row_before
    assert _version_snapshot(flow_db, viz.id) == rows_before
    assert _version_count(flow_db) == count_before
    assert _staging_entries(env.output_root) == []


def test_export_unsupported_format_or_converter_failure_is_explicit_and_cleans_partial(
    flow_db, tmp_path, monkeypatch
):
    env = _env(tmp_path)
    viz, v1 = _create_v1(flow_db, env)
    canonical = canonical_artifact_path(env.output_root, viz.id, 1, "volcano")
    canonical_bytes = canonical.read_bytes()
    canonical_hash = "sha256:" + hashlib.sha256(canonical_bytes).hexdigest()
    row_before = _version_row_snapshot(flow_db, v1.id)
    rows_before = _version_snapshot(flow_db, viz.id)
    count_before = _version_count(flow_db)
    stem = f"{viz.id}_v1"

    # Unsupported / empty / malformed format requests are validation errors.
    out_invalid = tmp_path / "exports" / "invalid-format"
    for bad_formats in (
        ["svg", "jpg"],
        ["bmp"],
        ["svg", ""],
        [],
        ["."],
    ):
        with pytest.raises(VisualizationValidationError):
            export_visualization(
                flow_db,
                visualization_id=viz.id,
                out_dir=out_invalid,
                store_root=env.store_root,
                output_root=env.output_root,
                formats=bad_formats,
            )
    assert not out_invalid.exists() or list(out_invalid.iterdir()) == []

    # Conversion failure: a broken converter leaves a partial file then fails.
    out_fail = tmp_path / "exports" / "converter-fail"

    def _failing_convert(svg_path, target, fmt):
        Path(target).write_bytes(b"partial-converted-bytes")
        return None

    monkeypatch.setattr(renderer_registry, "_convert", _failing_convert)
    with pytest.raises(VisualizationPublicationError) as excinfo:
        export_visualization(
            flow_db,
            visualization_id=viz.id,
            out_dir=out_fail,
            store_root=env.store_root,
            output_root=env.output_root,
            formats=("svg", "png"),
        )
    message = str(excinfo.value).lower()
    assert "png" in message or "convert" in message
    # No SVG copy, converted file, staging dir or temp file may remain.
    if out_fail.exists():
        leftovers = [
            path for path in out_fail.rglob("*") if path.is_file()
        ]
        assert leftovers == []
    assert list(out_fail.glob(f"{stem}.*")) == [] if out_fail.exists() else True

    # Also wrap a converter that raises an explicit RuntimeError.
    def _raising_export(self, *args, **kwargs):
        raise RuntimeError("no external SVG converter available")

    monkeypatch.setattr(
        renderer_registry.FigureArtifact, "export", _raising_export
    )
    with pytest.raises(VisualizationPublicationError) as excinfo2:
        export_visualization(
            flow_db,
            visualization_id=viz.id,
            out_dir=out_fail,
            store_root=env.store_root,
            output_root=env.output_root,
            formats=("svg", "pdf"),
        )
    assert "pdf" in str(excinfo2.value).lower() or "convert" in str(
        excinfo2.value
    ).lower()
    if out_fail.exists():
        assert [p for p in out_fail.iterdir()] == []

    # Canonical artifact, version rows and version count are unchanged.
    assert canonical.read_bytes() == canonical_bytes
    assert "sha256:" + hashlib.sha256(canonical.read_bytes()).hexdigest() == canonical_hash
    assert _version_row_snapshot(flow_db, v1.id) == row_before
    assert _version_snapshot(flow_db, viz.id) == rows_before
    assert _version_count(flow_db) == count_before
    assert _staging_entries(env.output_root) == []


def test_export_non_svg_formats_convert_canonical_svg_and_return_absolute_paths(
    flow_db, tmp_path, monkeypatch
):
    env = _env(tmp_path)
    viz, v1 = _create_v1(flow_db, env)
    canonical = canonical_artifact_path(env.output_root, viz.id, 1, "volcano")
    canonical_bytes = canonical.read_bytes()
    row_before = _version_row_snapshot(flow_db, v1.id)
    count_before = _version_count(flow_db)
    stem = f"{viz.id}_v1"
    seen_formats: list[str] = []

    def _fake_convert(svg_path, target, fmt):
        seen_formats.append(fmt)
        assert Path(svg_path).read_bytes() == canonical_bytes
        Path(target).write_bytes(f"{fmt}-bytes".encode("utf-8"))
        return target

    monkeypatch.setattr(renderer_registry, "_convert", _fake_convert)
    out_dir = tmp_path / "exports" / "multi"
    result = export_visualization(
        flow_db,
        visualization_id=viz.id,
        out_dir=out_dir,
        store_root=env.store_root,
        output_root=env.output_root,
        formats=("svg", "png", "pdf", "tiff"),
    )
    assert set(result.formats) == set(EXPORT_FORMATS)
    assert seen_formats == ["png", "pdf", "tiff"]
    for fmt in EXPORT_FORMATS:
        path = Path(result.formats[fmt])
        assert path.is_absolute()
        assert path.is_file()
        assert path.parent.resolve() == out_dir.resolve()
        assert path.name == f"{stem}.{fmt}"
    assert Path(result.formats["svg"]).read_bytes() == canonical_bytes
    for fmt in ("png", "pdf", "tiff"):
        assert Path(result.formats[fmt]).read_bytes() == f"{fmt}-bytes".encode("utf-8")
    assert canonical.read_bytes() == canonical_bytes
    assert _version_row_snapshot(flow_db, v1.id) == row_before
    assert _version_count(flow_db) == count_before
    # No hidden temporary export directories remain.
    assert [p for p in out_dir.iterdir() if p.name.startswith(".")] == []
