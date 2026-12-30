"""WP2-C2 Task 2: PCA source resolution, group provenance gate and PcaAdapter."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, ProjectContext
from bioa.presentation.renderer_registry import resolve_style_for
from bioa.presentation.renderers.pca import PCARenderer
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization.data import (
    ADAPTER_VERSION,
    ChartAdapter,
    PcaAdapter,
    VisualizationData,
    VolcanoAdapter,
)
from bioa.visualization.errors import (
    VisualizationDataIntegrityError,
    VisualizationOwnershipError,
    VisualizationStaleError,
    VisualizationValidationError,
)
from bioa.visualization.models import VisualizationDataRef, VisualizationSpec
from bioa.visualization.registry import (
    get_chart_registration,
    supported_visualization_charts,
)
from bioa.visualization.service import (
    ValidatedResultArtifact,
    load_and_validate_pca_source,
    load_and_validate_visualization_source,
)

_UNSET = object()

_DEFAULT_MATRIX_HEADER = ("gene", "S1", "S2", "S3", "S4")
_DEFAULT_MATRIX_ROWS = (
    ("G1", "10", "20", "30", "40"),
    ("G2", "11", "21", "31", "41"),
    ("G3", "12", "22", "32", "42"),
)
_DEFAULT_GROUP_HEADER = ("sample", "group")
_DEFAULT_GROUP_ROWS = (
    ("S1", "Cancer"),
    ("S2", "Cancer"),
    ("S3", "Benign"),
    ("S4", "Benign"),
)

_REQUIRED_ADAPTER_METADATA = {
    "adapter_version",
    "source_sha256",
    "source_path",
    "display_filters",
    "n_total",
    "n_visible",
    "n_filtered_out",
    "n_features",
    "group",
}
_REQUIRED_GROUP_METADATA = {
    "status",
    "source_path",
    "source_sha256",
    "sample_column",
    "group_column",
    "dataset_id",
    "field_status",
    "assignments",
    "reason",
}


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pca.db'}")
    try:
        migrate_database(engine)
        SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
        session = SessionFactory()
        session.add(Project(id="p1", name="P1"))
        session.commit()
        try:
            yield session
        finally:
            session.close()
    finally:
        engine.dispose()


@dataclass
class _PcaEnv:
    store_root: Path
    store: ArtifactStore
    matrix_path: Path
    group_path: Path
    spec_path: Path
    result: AnalysisResult
    artifact: ArtifactRecord | None
    matrix_sha: str
    group_sha: str
    ref_artifact_id: str
    mode: str


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _write_csv(path: Path, header, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(list(header))
        for row in rows:
            writer.writerow(["" if value is None else value for value in row])


def _xlsx_column_letter(index: int) -> str:
    letters = ""
    number = index + 1
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _write_xlsx(path: Path, header, rows) -> None:
    all_rows = [list(header)] + [list(row) for row in rows]
    row_xml: list[str] = []
    for row_index, row in enumerate(all_rows, start=1):
        cells: list[str] = []
        for col_index, value in enumerate(row):
            ref = f"{_xlsx_column_letter(col_index)}{row_index}"
            text = str("" if value is None else value)
            escaped = (
                text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            if row_index == 1 or col_index == 0:
                cells.append(
                    f'<c r="{ref}" t="inlineStr"><is><t>{escaped}</t></is></c>'
                )
            else:
                cells.append(f'<c r="{ref}"><v>{escaped}</v></c>')
        row_xml.append(f'<row r="{row_index}">' + "".join(cells) + "</row>")
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>" + "".join(row_xml) + "</sheetData></worksheet>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/worksheets/sheet1.xml", sheet)


def _set_context(db, *, project_id="p1", skill_name, path: str) -> None:
    key = f"dataset_spec:{skill_name}"
    row = (
        db.query(ProjectContext)
        .filter_by(project_id=project_id, field_key=key)
        .one_or_none()
    )
    value_json = {"value": {"path": path}}
    if row is None:
        db.add(
            ProjectContext(
                project_id=project_id,
                field_key=key,
                value_json=value_json,
                status="file_verified",
                source="test",
                version=1,
            )
        )
    else:
        row.value_json = value_json
    db.commit()


def _make_env(
    db,
    base: Path,
    *,
    name: str = "ws",
    result_id: str | None = None,
    mode: str = "artifact",
    matrix_header=_DEFAULT_MATRIX_HEADER,
    matrix_rows=_DEFAULT_MATRIX_ROWS,
    group_header=_DEFAULT_GROUP_HEADER,
    group_rows=_DEFAULT_GROUP_ROWS,
    write_group_file: bool = True,
    group_provenance_key: str = "group",
    include_group_provenance: bool = True,
    group_provenance_path: str | None = None,
    group_input_hash: str | None = "match",
    counts_input_hash: str = "match",
    result_project_id: str = "p1",
    skill_name: str = "normalize_expression",
    write_context: bool = True,
    write_dataset_spec: bool = True,
    dataset_field: str = "experimental_design",
    dataset_status: str | None = "user_confirmed",
    dataset_group_column: str | None = "group",
    dataset_sample_column: str | None = "sample",
    dataset_source_file: Any = "match",
    dataset_id: str = "ds-pca-1",
    dataset_content: dict[str, Any] | None = None,
    dataset_spec_path: Path | None = None,
) -> _PcaEnv:
    base = Path(base)
    store_root = base / name
    store = ArtifactStore(store_root)
    source_dir = store_root / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    matrix_path = source_dir / "normalized_matrix.csv"
    group_path = source_dir / "groups.csv"
    _write_csv(matrix_path, matrix_header, matrix_rows)
    if write_group_file:
        _write_csv(group_path, group_header, group_rows)
    matrix_sha = _sha256(matrix_path)
    group_sha = _sha256(group_path) if group_path.is_file() else "sha256:" + "0" * 64

    if dataset_source_file == "match":
        source_file = str(group_path.resolve())
    elif dataset_source_file == "copy_sha":
        copy_path = source_dir / "groups_copy.csv"
        copy_path.write_bytes(group_path.read_bytes())
        source_file = str(copy_path.resolve())
    elif dataset_source_file == "mismatch":
        other = source_dir / "other_groups.csv"
        _write_csv(other, ("sample", "group"), (("S1", "Other"),))
        source_file = str(other.resolve())
    elif dataset_source_file is None:
        source_file = None
    else:
        source_file = str(dataset_source_file)

    spec_path = dataset_spec_path or (source_dir / "dataset_spec.json")
    if write_dataset_spec:
        if dataset_content is not None:
            payload = dataset_content
        else:
            design_value: dict[str, Any] = {}
            if dataset_sample_column is not None:
                design_value["sample_column"] = dataset_sample_column
            if dataset_group_column is not None:
                design_value["group_column"] = dataset_group_column
            if source_file is not None:
                design_value["source_file"] = source_file
            payload = {
                "schema_version": "bioa.dataset_spec/v1",
                "dataset_id": dataset_id,
                dataset_field: design_value,
                "fields": (
                    {
                        dataset_field: {
                            "value": design_value,
                            "status": dataset_status,
                            "source": "user",
                            "evidence": None,
                            "confidence": 1.0,
                        }
                    }
                    if dataset_status is not None
                    else {}
                ),
            }
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(json.dumps(payload), encoding="utf-8")
    if write_context:
        _set_context(db, project_id="p1", skill_name=skill_name, path=str(spec_path))

    result_id = result_id or f"res-{name}"
    artifact: ArtifactRecord | None = None
    input_paths: dict[str, str] = {}
    input_hashes: dict[str, str] = {}
    if mode == "artifact":
        artifact = ArtifactRecord.from_file("normalized_matrix", matrix_path)
        artifacts = [artifact]
        ref_artifact_id = artifact.artifact_id
        origin_name = "artifact"
    else:
        artifacts = []
        ref_artifact_id = "input:counts"
        origin_name = "input"
        input_paths["counts"] = str(matrix_path)
        if counts_input_hash == "match":
            input_hashes["counts"] = matrix_sha
        elif counts_input_hash == "mismatch":
            input_hashes["counts"] = "sha256:" + "f" * 64
        elif counts_input_hash == "malformed":
            input_hashes["counts"] = "not-a-hash"
        # "absent" omits the counts hash entirely.
    if include_group_provenance:
        if group_provenance_path is None:
            group_provenance_raw = str(group_path)
        else:
            group_provenance_raw = group_provenance_path
        input_paths[group_provenance_key] = group_provenance_raw
        if group_input_hash == "match":
            input_hashes[group_provenance_key] = group_sha
        elif group_input_hash == "mismatch":
            input_hashes[group_provenance_key] = "sha256:" + "e" * 64
        elif group_input_hash == "malformed":
            input_hashes[group_provenance_key] = "bad-digest"
        # None / "absent" omits the group input hash.
    provenance = {
        "provenance_version": "bioa.provenance/v1",
        "input_paths": input_paths,
        "input_hashes": input_hashes,
    }
    result = AnalysisResult(
        result_id=result_id,
        project_id=result_project_id,
        skill_name=skill_name,
        summary={},
        parameters={},
        artifacts=artifacts,
        provenance=provenance,
    )
    store.save_result(result)
    return _PcaEnv(
        store_root=store_root,
        store=store,
        matrix_path=matrix_path,
        group_path=group_path,
        spec_path=spec_path,
        result=result,
        artifact=artifact,
        matrix_sha=matrix_sha,
        group_sha=group_sha,
        ref_artifact_id=ref_artifact_id,
        mode=origin_name,
    )


def _data_ref(
    env: _PcaEnv,
    *,
    artifact_id: str | None = None,
    content_hash: Any = _UNSET,
    name: str | None = None,
) -> VisualizationDataRef:
    return VisualizationDataRef(
        artifact_id=artifact_id or env.ref_artifact_id,
        content_hash=env.matrix_sha if content_hash is _UNSET else content_hash,
        name=name,
    )


def _load_pca(
    db,
    env: _PcaEnv,
    *,
    data_ref: Any = None,
    allowed_roots=None,
    chart_type: str = "pca",
) -> ValidatedResultArtifact:
    return load_and_validate_visualization_source(
        db,
        project_id="p1",
        chart_type=chart_type,
        analysis_result_id=env.result.result_id,
        data_ref=data_ref or _data_ref(env),
        store_root=env.store_root,
        allowed_roots=allowed_roots,
    )


def _pca_spec(
    env: _PcaEnv,
    *,
    artifact_id: str | None = None,
    content_hash: Any = _UNSET,
    groups: Any = _UNSET,
) -> VisualizationSpec:
    display_only: dict[str, Any] = {}
    if groups is not _UNSET:
        display_only["groups"] = groups
    return VisualizationSpec(
        analysis_result_id=env.result.result_id,
        chart_type="pca",
        data_ref=_data_ref(
            env, artifact_id=artifact_id, content_hash=content_hash
        ),
        filters={"display_only": display_only} if display_only else {},
    )


def _direct_source(
    matrix_path: Path,
    *,
    result: AnalysisResult | None = None,
    metadata: dict[str, Any] | None = None,
) -> SimpleNamespace:
    sha = _sha256(matrix_path)
    artifact = ArtifactRecord(
        artifact_id="art-direct",
        name="normalized_matrix",
        file_path=str(matrix_path),
        checksum=sha,
    )
    if result is None:
        result = AnalysisResult(
            result_id="res-direct",
            project_id="p1",
            skill_name="normalize_expression",
            artifacts=[artifact],
        )
    return SimpleNamespace(
        result=result,
        artifact=artifact,
        artifact_path=matrix_path,
        sha256=sha,
        metadata=metadata or {},
    )


def _confirmed_group_metadata(
    env: _PcaEnv,
    *,
    status: str = "confirmed",
    assignments: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "source_path": str(env.group_path.resolve()),
        "source_sha256": env.group_sha,
        "sample_column": "sample",
        "group_column": "group",
        "dataset_id": "ds-pca-1",
        "field_status": "user_confirmed",
        "assignments": (
            dict(assignments)
            if assignments is not None
            else {"S1": "Cancer", "S2": "Cancer", "S3": "Benign", "S4": "Benign"}
        ),
        "reason": None,
    }


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_pca_registry_registers_pca_and_rejects_unknown():
    registration = get_chart_registration("pca")
    assert registration.chart_type == "pca"
    assert registration.renderer_name == "pca"
    assert registration.adapter_version == ADAPTER_VERSION
    assert isinstance(registration.adapter, PcaAdapter)
    assert isinstance(registration.adapter, ChartAdapter)
    assert registration.adapter.chart_type == "pca"
    assert registration.adapter.adapter_version == "bioa.viz_adapter/v1"
    assert supported_visualization_charts() == ("pca", "volcano")
    with pytest.raises(VisualizationValidationError):
        get_chart_registration("does_not_exist")


# ---------------------------------------------------------------------------
# Adapter structure / parsing
# ---------------------------------------------------------------------------


def test_pca_adapter_validates_matrix_structure_and_counts(tmp_path):
    adapter = PcaAdapter()
    assert isinstance(adapter, ChartAdapter)
    assert adapter.chart_type == "pca"
    assert adapter.adapter_version == ADAPTER_VERSION == "bioa.viz_adapter/v1"

    matrix = tmp_path / "matrix.csv"
    _write_csv(
        matrix,
        ("gene", "S1", "S2", "S3"),
        (
            ("G1", "1.5", "2.5", "3.5"),
            ("G2", "2", "3", "4"),
            ("BAD1", "abc", "1", "2"),
            ("BAD2", "1", "NaN", "2"),
            ("BAD3", "1", "2", "inf"),
            ("BAD4", "1", "", "2"),
        ),
    )
    source = _direct_source(matrix)
    spec = VisualizationSpec(
        analysis_result_id=source.result.result_id,
        chart_type="pca",
        data_ref=VisualizationDataRef(
            artifact_id=source.artifact.artifact_id,
            content_hash=source.sha256,
        ),
    )
    assert adapter.validate(source, spec) == []

    data = adapter.load(source, spec)
    assert isinstance(data, VisualizationData)
    assert data.chart_type == "pca"
    assert data.adapter_version == ADAPTER_VERSION
    header, rows = data.to_table()
    assert header == ["gene", "S1", "S2", "S3"]
    assert rows == [
        ["G1", "1.5", "2.5", "3.5"],
        ["G2", "2", "3", "4"],
    ]
    meta = data.metadata
    assert _REQUIRED_ADAPTER_METADATA <= set(meta)
    assert _REQUIRED_GROUP_METADATA <= set(meta["group"])
    assert meta["adapter_version"] == ADAPTER_VERSION
    assert meta["source_sha256"] == source.sha256
    assert meta["source_path"] == str(matrix)
    assert meta["display_filters"] == {}
    assert meta["n_total"] == 3
    assert meta["n_visible"] == 3
    assert meta["n_filtered_out"] == 0
    assert meta["n_features"] == 2
    assert meta["n_invalid_rows_skipped"] == 4
    assert meta["group"]["status"] == "absent"
    assert meta["group"]["assignments"] == {}

    # Less than 2 sample columns.
    one_sample = tmp_path / "one_sample.csv"
    _write_csv(one_sample, ("gene", "S1"), (("G1", "1"), ("G2", "2")))
    one_source = _direct_source(one_sample)
    one_spec = VisualizationSpec(
        analysis_result_id=one_source.result.result_id,
        chart_type="pca",
        data_ref=VisualizationDataRef(
            artifact_id=one_source.artifact.artifact_id,
            content_hash=one_source.sha256,
        ),
    )
    issues = adapter.validate(one_source, one_spec)
    assert issues and any("sample" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(one_source, one_spec)

    # Fewer than 2 numeric rows.
    non_numeric = tmp_path / "non_numeric.csv"
    _write_csv(
        non_numeric,
        ("gene", "S1", "S2"),
        (("G1", "NA", "NA"), ("G2", "inf", "NaN"), ("G3", "1", "2")),
    )
    bad_source = _direct_source(non_numeric)
    bad_spec = VisualizationSpec(
        analysis_result_id=bad_source.result.result_id,
        chart_type="pca",
        data_ref=VisualizationDataRef(
            artifact_id=bad_source.artifact.artifact_id,
            content_hash=bad_source.sha256,
        ),
    )
    issues = adapter.validate(bad_source, bad_spec)
    assert issues and any("numeric" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(bad_source, bad_spec)


# ---------------------------------------------------------------------------
# Service source resolution
# ---------------------------------------------------------------------------


def test_pca_source_resolution_artifact_and_confirmed_group(db, tmp_path):
    env = _make_env(db, tmp_path, name="ws-artifact")
    matrix_before = env.matrix_path.read_bytes()
    group_before = env.group_path.read_bytes()

    validated = _load_pca(db, env)
    assert isinstance(validated, ValidatedResultArtifact)
    assert validated.result.result_id == env.result.result_id
    assert validated.artifact.artifact_id == env.artifact.artifact_id
    assert validated.artifact_path == env.matrix_path
    assert validated.sha256 == env.matrix_sha
    pca_meta = validated.metadata["pca"]
    assert pca_meta["matrix_origin"] == "artifact"
    group = pca_meta["group"]
    assert set(group) >= _REQUIRED_GROUP_METADATA
    assert group["status"] == "confirmed"
    assert group["source_path"] == str(env.group_path.resolve())
    assert group["source_sha256"] == env.group_sha
    assert group["sample_column"] == "sample"
    assert group["group_column"] == "group"
    assert group["dataset_id"] == "ds-pca-1"
    assert group["field_status"] == "user_confirmed"
    assert group["assignments"] == {
        "S1": "Cancer",
        "S2": "Cancer",
        "S3": "Benign",
        "S4": "Benign",
    }
    assert group["reason"] is None

    # Public helper works directly too.
    direct = load_and_validate_pca_source(
        db,
        project_id="p1",
        analysis_result_id=env.result.result_id,
        data_ref=_data_ref(env),
        store_root=env.store_root,
    )
    assert direct.metadata["pca"]["matrix_origin"] == "artifact"

    # Non-PCA chart types delegate to the existing artifact loader.
    volcano_validated = _load_pca(db, env, chart_type="volcano")
    assert volcano_validated.metadata == {}
    assert volcano_validated.sha256 == env.matrix_sha

    assert env.matrix_path.read_bytes() == matrix_before
    assert env.group_path.read_bytes() == group_before


def test_pca_source_resolution_sample_metadata_alias_detection(db, tmp_path):
    env = _make_env(
        db,
        tmp_path,
        name="ws-alias",
        group_header=("样本", "condition"),
        group_rows=(
            ("S1", "Tumor"),
            ("S2", "Tumor"),
            ("S3", "Normal"),
            ("S4", "Normal"),
        ),
        dataset_field="sample_metadata",
        dataset_status="user_provided",
        dataset_sample_column=None,
        dataset_group_column=None,
        dataset_source_file=None,
        dataset_id="ds-alias-1",
    )
    validated = _load_pca(db, env)
    group = validated.metadata["pca"]["group"]
    assert group["status"] == "confirmed"
    assert group["sample_column"] == "样本"
    assert group["group_column"] == "condition"
    assert group["dataset_id"] == "ds-alias-1"
    assert group["field_status"] == "user_provided"
    assert group["assignments"]["S1"] == "Tumor"
    assert group["assignments"]["S3"] == "Normal"


def test_pca_source_resolution_input_counts_and_errors(db, tmp_path):
    env = _make_env(
        db,
        tmp_path,
        name="ws-input",
        mode="input",
        matrix_header=("gene", "S1", "S2", "S3"),
        matrix_rows=(
            ("G1", "5", "6", "7"),
            ("G2", "8", "9", "10"),
        ),
        group_header=("sample", "group"),
        group_rows=(("S1", "A"), ("S2", "A"), ("S3", "B")),
        dataset_group_column="group",
    )
    validated = _load_pca(db, env)
    assert validated.metadata["pca"]["matrix_origin"] == "input:counts"
    assert validated.artifact.artifact_id == "input:counts"
    assert validated.artifact.name == "counts"
    assert validated.artifact.file_path == str(env.matrix_path.resolve())
    assert validated.artifact.checksum == env.matrix_sha
    assert validated.artifact_path == env.matrix_path.resolve()
    assert validated.sha256 == env.matrix_sha
    assert validated.metadata["pca"]["group"]["status"] == "confirmed"
    assert validated.metadata["pca"]["group"]["assignments"] == {
        "S1": "A",
        "S2": "A",
        "S3": "B",
    }

    # Bare hex content hash is accepted and normalized.
    bare_validated = _load_pca(
        db,
        env,
        data_ref=_data_ref(
            env, content_hash=env.matrix_sha.removeprefix("sha256:")
        ),
    )
    assert bare_validated.sha256 == env.matrix_sha

    # data_ref.content_hash mismatch -> stale.
    with pytest.raises(VisualizationStaleError):
        _load_pca(
            db,
            env,
            data_ref=_data_ref(env, content_hash="sha256:" + "0" * 64),
        )

    # Modified input file -> input_hashes mismatch is stale.
    tampered_env = _make_env(
        db,
        tmp_path,
        name="ws-input-tamper",
        result_id="res-input-tamper",
        mode="input",
    )
    tampered_env.matrix_path.write_bytes(
        tampered_env.matrix_path.read_bytes() + b"G4,1,2,3,4\n"
    )
    with pytest.raises(VisualizationStaleError):
        _load_pca(db, tampered_env)

    # Missing recorded counts hash -> data integrity error.
    no_hash_env = _make_env(
        db,
        tmp_path,
        name="ws-input-nohash",
        mode="input",
        counts_input_hash="absent",
    )
    with pytest.raises(VisualizationDataIntegrityError):
        _load_pca(db, no_hash_env)

    # Malformed recorded counts hash -> data integrity error.
    bad_hash_env = _make_env(
        db,
        tmp_path,
        name="ws-input-badhash",
        mode="input",
        counts_input_hash="malformed",
    )
    with pytest.raises(VisualizationDataIntegrityError):
        _load_pca(db, bad_hash_env)

    # Recorded counts hash mismatch -> stale.
    mismatch_hash_env = _make_env(
        db,
        tmp_path,
        name="ws-input-mismatchhash",
        mode="input",
        counts_input_hash="mismatch",
    )
    with pytest.raises(VisualizationStaleError):
        _load_pca(db, mismatch_hash_env)

    # Missing provenance/key -> ownership error.
    missing_key_env = _make_env(
        db,
        tmp_path,
        name="ws-input-missingkey",
        mode="input",
        include_group_provenance=False,
    )
    # Remove the counts input path altogether.
    result_payload = json.loads(
        (missing_key_env.store.results_dir / f"{missing_key_env.result.result_id}.json")
        .read_text(encoding="utf-8")
    )
    result_payload["provenance"] = {"input_paths": {}, "input_hashes": {}}
    (missing_key_env.store.results_dir / f"{missing_key_env.result.result_id}.json").write_text(
        json.dumps(result_payload), encoding="utf-8"
    )
    with pytest.raises(VisualizationOwnershipError):
        _load_pca(db, missing_key_env)

    # Empty provenance path -> ownership error.
    empty_path_env = _make_env(
        db, tmp_path, name="ws-input-emptypath", mode="input"
    )
    payload = json.loads(
        (empty_path_env.store.results_dir / f"{empty_path_env.result.result_id}.json")
        .read_text(encoding="utf-8")
    )
    payload["provenance"]["input_paths"]["counts"] = ""
    (empty_path_env.store.results_dir / f"{empty_path_env.result.result_id}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    with pytest.raises(VisualizationOwnershipError):
        _load_pca(db, empty_path_env)

    # Missing file inside allowed roots -> data integrity error.
    missing_file_env = _make_env(
        db, tmp_path, name="ws-input-missingfile", mode="input"
    )
    missing_file = missing_file_env.store_root / "source" / "missing_counts.csv"
    payload = json.loads(
        (
            missing_file_env.store.results_dir
            / f"{missing_file_env.result.result_id}.json"
        ).read_text(encoding="utf-8")
    )
    payload["provenance"]["input_paths"]["counts"] = str(missing_file)
    (
        missing_file_env.store.results_dir
        / f"{missing_file_env.result.result_id}.json"
    ).write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(VisualizationDataIntegrityError):
        _load_pca(db, missing_file_env)

    # Path outside allowed roots -> ownership error; explicit allowed_roots allows it.
    outside_dir = tmp_path / "outside"
    outside_matrix = outside_dir / "counts.csv"
    _write_csv(outside_matrix, ("gene", "S1", "S2"), (("G1", "1", "2"), ("G2", "3", "4")))
    outside_sha = _sha256(outside_matrix)
    outside_env = _make_env(
        db, tmp_path, name="ws-input-outside", mode="input", matrix_rows=_DEFAULT_MATRIX_ROWS
    )
    payload = json.loads(
        (outside_env.store.results_dir / f"{outside_env.result.result_id}.json").read_text(
            encoding="utf-8"
        )
    )
    payload["provenance"]["input_paths"]["counts"] = str(outside_matrix)
    payload["provenance"]["input_hashes"]["counts"] = outside_sha
    (outside_env.store.results_dir / f"{outside_env.result.result_id}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    outside_ref = VisualizationDataRef(
        artifact_id="input:counts", content_hash=outside_sha
    )
    with pytest.raises(VisualizationOwnershipError):
        _load_pca(db, outside_env, data_ref=outside_ref)
    allowed = _load_pca(
        db, outside_env, data_ref=outside_ref, allowed_roots=[outside_dir]
    )
    assert allowed.sha256 == outside_sha
    assert allowed.artifact_path == outside_matrix.resolve()

    # Cross-project result -> ownership error.
    other_project_env = _make_env(
        db, tmp_path, name="ws-other-project", result_project_id="p2"
    )
    with pytest.raises(VisualizationOwnershipError):
        _load_pca(db, other_project_env)

    # Artifact data_ref hash mismatch -> stale via existing loader.
    artifact_env = _make_env(db, tmp_path, name="ws-artifact-stale")
    with pytest.raises(VisualizationStaleError):
        _load_pca(
            db,
            artifact_env,
            data_ref=_data_ref(
                artifact_env, content_hash="sha256:" + "1" * 64
            ),
        )


# ---------------------------------------------------------------------------
# Group provenance / confirmation gate
# ---------------------------------------------------------------------------


def test_pca_group_gate_unconfirmed_states(db, tmp_path):
    # system_inferred -> unconfirmed, no assignments.
    env = _make_env(
        db,
        tmp_path,
        name="ws-inferred",
        dataset_status="system_inferred",
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "unconfirmed"
    assert group["assignments"] == {}
    assert group["field_status"] == "system_inferred"
    assert group["source_path"] == str(env.group_path.resolve())
    assert group["source_sha256"] == env.group_sha
    assert group["reason"]

    # undetermined -> unconfirmed.
    env = _make_env(
        db,
        tmp_path,
        name="ws-undetermined",
        dataset_status="undetermined",
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "unconfirmed"
    assert group["assignments"] == {}
    assert group["field_status"] == "undetermined"

    # No ProjectContext row -> unconfirmed.
    env = _make_env(db, tmp_path, name="ws-nocontext", write_context=False)
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "unconfirmed"
    assert group["assignments"] == {}
    assert group["reason"]

    # ProjectContext points at missing DatasetSpec -> unconfirmed.
    env = _make_env(db, tmp_path, name="ws-nospecfile", write_dataset_spec=False)
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "unconfirmed"
    assert group["assignments"] == {}
    assert group["reason"]

    # Unreadable DatasetSpec JSON -> unconfirmed.
    env = _make_env(db, tmp_path, name="ws-badspec")
    env.spec_path.write_text("not json", encoding="utf-8")
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "unconfirmed"
    assert group["assignments"] == {}

    # DatasetSpec source_file mismatch -> unconfirmed, no assignments.
    env = _make_env(
        db,
        tmp_path,
        name="ws-sourcemismatch",
        dataset_source_file="mismatch",
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "unconfirmed"
    assert group["assignments"] == {}
    assert group["field_status"] == "user_confirmed"
    assert group["reason"]

    # source_file matches by SHA-256 even when path differs -> confirmed.
    env = _make_env(
        db,
        tmp_path,
        name="ws-sourcesha",
        dataset_source_file="copy_sha",
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "confirmed"
    assert group["assignments"]["S1"] == "Cancer"
    assert group["source_path"] == str(env.group_path.resolve())


def test_pca_group_gate_invalid_and_absent_states(db, tmp_path):
    # Group provenance key absent -> absent.
    env = _make_env(
        db,
        tmp_path,
        name="ws-absent",
        include_group_provenance=False,
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "absent"
    assert group["assignments"] == {}
    assert group["source_path"] is None
    assert group["source_sha256"] is None
    assert group["reason"]

    # Group input hash mismatch in provenance -> invalid.
    env = _make_env(
        db,
        tmp_path,
        name="ws-groupbadhash",
        group_input_hash="mismatch",
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "invalid"
    assert group["assignments"] == {}
    assert group["reason"]

    # Tampered group file bytes -> invalid, source unchanged afterwards.
    env = _make_env(db, tmp_path, name="ws-grouptamper", group_input_hash="match")
    env.group_path.write_bytes(env.group_path.read_bytes() + b"S5,Other\n")
    tampered_sha = _sha256(env.group_path)
    assert tampered_sha != env.group_sha
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "invalid"
    assert group["assignments"] == {}
    assert group["source_sha256"] == tampered_sha
    assert group["source_path"] == str(env.group_path.resolve())
    assert group["reason"]
    # Source file is never rewritten by validation.
    assert env.group_path.read_bytes().endswith(b"S5,Other\n")

    # Missing group file path -> invalid.
    env = _make_env(
        db,
        tmp_path,
        name="ws-groupmissingfile",
        group_provenance_path=str(tmp_path / "ws-groupmissingfile" / "source" / "missing.csv"),
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "invalid"
    assert group["assignments"] == {}
    assert group["reason"]

    # Group path outside allowed roots -> invalid.
    outside_dir = tmp_path / "outside-group"
    outside_group = outside_dir / "groups.csv"
    _write_csv(outside_group, _DEFAULT_GROUP_HEADER, _DEFAULT_GROUP_ROWS)
    env = _make_env(
        db,
        tmp_path,
        name="ws-groupoutside",
        group_provenance_path=str(outside_group),
        group_input_hash=None,
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "invalid"
    assert group["assignments"] == {}
    assert group["source_path"] is None
    assert group["reason"]

    # Missing group column in group table -> invalid.
    env = _make_env(
        db,
        tmp_path,
        name="ws-nogroupcol",
        group_header=("sample", "batch"),
        group_rows=(("S1", "b1"), ("S2", "b1"), ("S3", "b2"), ("S4", "b2")),
        dataset_group_column=None,
        dataset_source_file=None,
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "invalid"
    assert group["assignments"] == {}
    assert group["reason"]

    # Explicit DatasetSpec group_column not in file -> invalid.
    env = _make_env(
        db,
        tmp_path,
        name="ws-badgroupcol",
        dataset_group_column="not_a_column",
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "invalid"
    assert group["assignments"] == {}

    # Group table does not cover all matrix samples -> invalid, no assignments.
    env = _make_env(
        db,
        tmp_path,
        name="ws-notcovered",
        group_rows=(("S1", "Cancer"), ("S2", "Cancer"), ("S3", "Benign")),
        dataset_source_file=None,
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "invalid"
    assert group["assignments"] == {}
    assert "cover" in group["reason"].lower() or "S4" in group["reason"]


def test_pca_dataset_spec_path_outside_allowed_roots_is_unconfirmed(db, tmp_path):
    outside_dir = tmp_path / "outside-spec"
    env = _make_env(
        db,
        tmp_path,
        name="ws-spec-outside",
        dataset_spec_path=outside_dir / "dataset_spec.json",
    )
    group = _load_pca(db, env).metadata["pca"]["group"]
    assert group["status"] == "unconfirmed"
    assert group["assignments"] == {}
    assert "outside" in group["reason"].lower() or "allowed" in group["reason"].lower()

    # Explicitly allowing the DatasetSpec root permits confirmation.
    allowed_group = _load_pca(
        db, env, allowed_roots=[outside_dir]
    ).metadata["pca"]["group"]
    assert allowed_group["status"] == "confirmed"
    assert allowed_group["assignments"]["S1"] == "Cancer"

    # Relative DatasetSpec paths resolve against allowed project roots.
    relative_env = _make_env(db, tmp_path, name="ws-spec-relative")
    _set_context(
        db,
        project_id="p1",
        skill_name=relative_env.result.skill_name,
        path="source/dataset_spec.json",
    )
    relative_group = _load_pca(db, relative_env).metadata["pca"]["group"]
    assert relative_group["status"] == "confirmed"
    assert relative_group["assignments"]["S3"] == "Benign"


def test_local_table_reader_preserves_volcano_xlsx_support(tmp_path):
    volcano_xlsx = tmp_path / "DE_result.xlsx"
    _write_xlsx(
        volcano_xlsx,
        ("gene", "logFC", "pvalue", "padj"),
        (("TP53", "2.5", "0.001", "0.01"), ("EGFR", "-2.0", "0.01", "0.02")),
    )
    source = _direct_source(volcano_xlsx)
    spec = VisualizationSpec(
        analysis_result_id=source.result.result_id,
        chart_type="volcano",
        data_ref=VisualizationDataRef(
            artifact_id=source.artifact.artifact_id,
            content_hash=source.sha256,
        ),
    )
    volcano = VolcanoAdapter()
    assert volcano.validate(source, spec) == []
    data = volcano.load(source, spec)
    assert data.to_table() == (
        ["gene", "logFC", "pvalue", "padj"],
        [["TP53", "2.5", "0.001", "0.01"], ["EGFR", "-2.0", "0.01", "0.02"]],
    )

    pca_xlsx = tmp_path / "pca_matrix.xlsx"
    _write_xlsx(
        pca_xlsx,
        ("gene", "S1", "S2"),
        (("G1", "10", "20"), ("G2", "11", "21")),
    )
    pca_source = _direct_source(pca_xlsx)
    pca_spec = VisualizationSpec(
        analysis_result_id=pca_source.result.result_id,
        chart_type="pca",
        data_ref=VisualizationDataRef(
            artifact_id=pca_source.artifact.artifact_id,
            content_hash=pca_source.sha256,
        ),
    )
    pca_adapter = PcaAdapter()
    assert pca_adapter.validate(pca_source, pca_spec) == []
    pca_data = pca_adapter.load(pca_source, pca_spec)
    assert pca_data.to_table() == (
        ["gene", "S1", "S2"],
        [["G1", "10", "20"], ["G2", "11", "21"]],
    )
    assert pca_data.metadata["n_features"] == 2

    # A corrupt .xlsx yields a clear read issue, not column confusion.
    bad_xlsx = tmp_path / "bad.xlsx"
    bad_xlsx.write_bytes(b"not a zip archive")
    bad_source = _direct_source(bad_xlsx)
    bad_spec = VisualizationSpec(
        analysis_result_id=bad_source.result.result_id,
        chart_type="volcano",
        data_ref=VisualizationDataRef(
            artifact_id=bad_source.artifact.artifact_id,
            content_hash=bad_source.sha256,
        ),
    )
    issues = VolcanoAdapter().validate(bad_source, bad_spec)
    assert issues and any(
        "xlsx" in issue.lower() or "unable to read" in issue.lower()
        for issue in issues
    )


# ---------------------------------------------------------------------------
# Adapter group gate and groups display filter
# ---------------------------------------------------------------------------


def test_pca_adapter_confirmed_group_and_groups_filter(db, tmp_path):
    adapter = PcaAdapter()
    env = _make_env(db, tmp_path, name="ws-filter")
    matrix_before = env.matrix_path.read_bytes()
    matrix_sha_before = _sha256(env.matrix_path)
    group_before = env.group_path.read_bytes()
    group_sha_before = _sha256(env.group_path)

    validated = _load_pca(db, env)
    spec = _pca_spec(env)
    assert adapter.validate(validated, spec) == []
    data = adapter.load(validated, spec)
    meta = data.metadata
    assert _REQUIRED_ADAPTER_METADATA <= set(meta)
    assert _REQUIRED_GROUP_METADATA <= set(meta["group"])
    assert meta["group"]["status"] == "confirmed"
    assert meta["group"]["assignments"] == {
        "S1": "Cancer",
        "S2": "Cancer",
        "S3": "Benign",
        "S4": "Benign",
    }
    assert meta["n_total"] == 4
    assert meta["n_visible"] == 4
    assert meta["n_filtered_out"] == 0
    assert meta["n_features"] == 3
    assert meta["display_filters"] == {}
    assert data.to_table()[0] == ["gene", "S1", "S2", "S3", "S4"]

    # Confirmed groups filter hides sample columns in memory only.
    filtered_spec = _pca_spec(env, groups=["Cancer"])
    assert adapter.validate(validated, filtered_spec) == []
    filtered = adapter.load(validated, filtered_spec)
    fmeta = filtered.metadata
    assert _REQUIRED_ADAPTER_METADATA <= set(fmeta)
    assert fmeta["display_filters"] == {"groups": ["Cancer"]}
    assert fmeta["n_total"] == 4
    assert fmeta["n_visible"] == 2
    assert fmeta["n_filtered_out"] == 2
    assert fmeta["n_features"] == 3
    header, rows = filtered.to_table()
    assert header == ["gene", "S1", "S2"]
    assert rows == [
        ["G1", "10", "20"],
        ["G2", "11", "21"],
        ["G3", "12", "22"],
    ]
    assert fmeta["group"]["status"] == "confirmed"
    assert fmeta["group"]["assignments"] == meta["group"]["assignments"]

    # Multiple groups and duplicate normalization.
    multi_spec = _pca_spec(env, groups=["Benign", "Cancer", "Benign"])
    assert adapter.validate(validated, multi_spec) == []
    multi = adapter.load(validated, multi_spec)
    assert multi.metadata["display_filters"] == {"groups": ["Benign", "Cancer"]}
    assert multi.to_table()[0] == ["gene", "S1", "S2", "S3", "S4"]
    assert multi.metadata["n_visible"] == 4
    assert multi.metadata["n_filtered_out"] == 0

    # Unknown group label -> rejected.
    unknown_spec = _pca_spec(env, groups=["Missing"])
    issues = adapter.validate(validated, unknown_spec)
    assert issues and any("group" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(validated, unknown_spec)

    # Empty groups list -> rejected.
    empty_spec = _pca_spec(env, groups=[])
    issues = adapter.validate(validated, empty_spec)
    assert issues and any("group" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(validated, empty_spec)

    # Non-list groups value -> rejected.
    bad_type_spec = _pca_spec(env, groups="Cancer")
    issues = adapter.validate(validated, bad_type_spec)
    assert issues
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(validated, bad_type_spec)

    # Source bytes/hashes are untouched by validation and filtering.
    assert env.matrix_path.read_bytes() == matrix_before
    assert _sha256(env.matrix_path) == matrix_sha_before
    assert env.group_path.read_bytes() == group_before
    assert _sha256(env.group_path) == group_sha_before


def test_pca_adapter_group_filter_with_no_remaining_samples_rejected(db, tmp_path):
    env = _make_env(
        db,
        tmp_path,
        name="ws-emptyfilter",
        group_rows=(
            ("S1", "Cancer"),
            ("S2", "Cancer"),
            ("S3", "Benign"),
            ("S4", "Benign"),
            ("S5", "Extra"),
        ),
        dataset_source_file=None,
    )
    validated = _load_pca(db, env)
    adapter = PcaAdapter()
    spec = _pca_spec(env, groups=["Extra"])
    issues = adapter.validate(validated, spec)
    assert issues and any(
        "sample" in issue.lower() or "empty" in issue.lower()
        for issue in issues
    )
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(validated, spec)


def test_pca_adapter_unconfirmed_or_absent_group_never_filters(db, tmp_path):
    adapter = PcaAdapter()

    # Unconfirmed group: creation allowed uncolored, filter rejected.
    env = _make_env(
        db, tmp_path, name="ws-unconfirmed-filter", dataset_status="system_inferred"
    )
    validated = _load_pca(db, env)
    spec = _pca_spec(env)
    assert adapter.validate(validated, spec) == []
    data = adapter.load(validated, spec)
    assert data.metadata["group"]["status"] == "unconfirmed"
    assert data.metadata["group"]["assignments"] == {}
    assert data.metadata["display_filters"] == {}
    assert data.metadata["n_visible"] == 4

    filter_spec = _pca_spec(env, groups=["Cancer"])
    issues = adapter.validate(validated, filter_spec)
    assert issues and any("group" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationValidationError):
        adapter.load(validated, filter_spec)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(validated, filter_spec)

    # Service _load_chart_data surfaces the adapter issue as integrity error.
    from bioa.visualization.service import _load_chart_data

    with pytest.raises(VisualizationDataIntegrityError):
        _load_chart_data(validated, filter_spec)

    # Absent group metadata: filter rejected too.
    env_absent = _make_env(
        db,
        tmp_path,
        name="ws-absent-filter",
        include_group_provenance=False,
    )
    validated_absent = _load_pca(db, env_absent)
    absent_spec = _pca_spec(env_absent, groups=["Cancer"])
    assert adapter.validate(validated_absent, absent_spec)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(validated_absent, absent_spec)

    # Direct source (no pca metadata) defaults to absent group.
    source = _direct_source(env.matrix_path)
    direct_spec = VisualizationSpec(
        analysis_result_id=source.result.result_id,
        chart_type="pca",
        data_ref=VisualizationDataRef(
            artifact_id=source.artifact.artifact_id,
            content_hash=source.sha256,
        ),
    )
    assert adapter.validate(source, direct_spec) == []
    direct_data = adapter.load(source, direct_spec)
    assert direct_data.metadata["group"]["status"] == "absent"
    assert direct_data.metadata["group"]["assignments"] == {}


def test_pca_adapter_rejects_incomplete_confirmed_group_assignments(tmp_path):
    matrix = tmp_path / "matrix.csv"
    _write_csv(matrix, ("gene", "S1", "S2"), (("G1", "1", "2"), ("G2", "3", "4")))
    source = _direct_source(matrix)
    source.metadata = {
        "pca": {
            "matrix_origin": "artifact",
            "group": {
                "status": "confirmed",
                "source_path": str(tmp_path / "groups.csv"),
                "source_sha256": "sha256:" + "a" * 64,
                "sample_column": "sample",
                "group_column": "group",
                "dataset_id": "ds-1",
                "field_status": "user_confirmed",
                "assignments": {"S1": "A"},
                "reason": None,
            },
        }
    }
    spec = VisualizationSpec(
        analysis_result_id=source.result.result_id,
        chart_type="pca",
        data_ref=VisualizationDataRef(
            artifact_id=source.artifact.artifact_id,
            content_hash=source.sha256,
        ),
    )
    adapter = PcaAdapter()
    issues = adapter.validate(source, spec)
    assert issues and any("cover" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(source, spec)

    # Filter on incomplete confirmed assignments is also rejected.
    filter_spec = VisualizationSpec(
        analysis_result_id=source.result.result_id,
        chart_type="pca",
        data_ref=VisualizationDataRef(
            artifact_id=source.artifact.artifact_id,
            content_hash=source.sha256,
        ),
        filters={"display_only": {"groups": ["A"]}},
    )
    assert adapter.validate(source, filter_spec)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(source, filter_spec)


def test_pca_validated_source_helper_preserves_existing_source_loading(db, tmp_path):
    env = _make_env(db, tmp_path, name="ws-metadata-default")
    validated = _load_pca(db, env)
    assert isinstance(validated.metadata, dict)
    # Default metadata on the dataclass remains empty for legacy callers.
    legacy = ValidatedResultArtifact(
        result=validated.result,
        artifact=validated.artifact,
        artifact_path=validated.artifact_path,
        sha256=validated.sha256,
    )
    assert legacy.metadata == {}


# ---------------------------------------------------------------------------
# Task 3: PCARenderer group coloring, highlights and label controls
# ---------------------------------------------------------------------------

_PCA_RENDER_TABLE = (
    ["gene", "S1", "S2", "S3"],
    [
        ["G1", "1", "2", "3"],
        ["G2", "2", "5", "9"],
        ["G3", "3", "9", "27"],
        ["G4", "5", "11", "4"],
    ],
)

_PCA_PROTECTED_KEYS = {
    "renderer",
    "samples",
    "pc1_variance_explained",
    "pc2_variance_explained",
    "n_features",
    "coordinates",
    "group_assignments",
    "group_colors",
    "highlight_samples",
    "show_labels",
    "style",
}


def _svg_texts(svg: str) -> list[str]:
    return [unescape(match) for match in re.findall(r"<text\b[^>]*>([^<]*)</text>", svg)]


def _svg_circles(svg: str) -> list[dict[str, str]]:
    circles = []
    for tag in re.findall(r"<circle\b[^>]*/>", svg):
        circles.append(dict(re.findall(r'([\w-]+)="([^"]*)"', tag)))
    return circles


def _svg_metadata(svg: str) -> dict[str, Any]:
    match = re.search(r"<!-- bioa-metadata: (\{.*?\}) -->", svg, re.DOTALL)
    assert match is not None
    return json.loads(match.group(1))


def test_pca_renderer_preserves_variance_coordinates_and_backcompat():
    fig = PCARenderer().render(_PCA_RENDER_TABLE)
    metadata = fig.metadata
    assert _PCA_PROTECTED_KEYS <= set(metadata)
    assert metadata["renderer"] == "pca"
    assert metadata["samples"] == ["S1", "S2", "S3"]
    # Existing deterministic computation is unchanged.
    assert metadata["pc1_variance_explained"] == 0.0
    assert metadata["pc2_variance_explained"] == 0.0
    assert metadata["n_features"] == 4
    assert len(metadata["coordinates"]) == 3
    assert [coord["sample"] for coord in metadata["coordinates"]] == [
        "S1",
        "S2",
        "S3",
    ]
    assert all(
        coord["x"] == 0.0 and coord["y"] == 0.0
        for coord in metadata["coordinates"]
    )
    assert metadata["group_assignments"] == {}
    assert metadata["group_colors"] == {}
    assert metadata["highlight_samples"] == []
    assert metadata["show_labels"] is True
    assert metadata["style"]["theme"] == "classic"
    assert {"S1", "S2", "S3"} <= set(_svg_texts(fig.svg))


def test_pca_renderer_group_coloring_metadata_and_legend():
    renderer = PCARenderer()
    palette = resolve_style_for(None)["palette"]
    fig = renderer.render(
        _PCA_RENDER_TABLE,
        params={"group_assignments": {"S1": "A", "S2": "A", "S3": "B"}},
    )
    metadata = fig.metadata
    assert metadata["group_assignments"] == {"S1": "A", "S2": "A", "S3": "B"}
    assert metadata["group_colors"] == {"A": palette[0], "B": palette[1]}
    assert len(set(metadata["group_colors"].values())) == 2
    texts = _svg_texts(fig.svg)
    assert "A" in texts and "B" in texts
    circles = _svg_circles(fig.svg)
    point_fills = [c["fill"] for c in circles if c.get("r") == "5"]
    assert point_fills == [palette[0], palette[0], palette[1]]
    legend_fills = {c["fill"] for c in circles if c.get("r") == "4"}
    assert legend_fills == {palette[0], palette[1]}

    # Incomplete assignments fall back to palette-by-index without group coloring.
    fallback = renderer.render(
        _PCA_RENDER_TABLE, params={"group_assignments": {"S1": "A"}}
    )
    assert fallback.metadata["group_assignments"] == {}
    assert fallback.metadata["group_colors"] == {}
    assert "A" not in _svg_texts(fallback.svg)
    fallback_fills = [
        c["fill"] for c in _svg_circles(fallback.svg) if c.get("r") == "5"
    ]
    assert fallback_fills == [palette[0], palette[1], palette[2]]

    # Empty and non-dict assignments also fall back cleanly.
    for raw in ({}, ["A"], None):
        other = renderer.render(
            _PCA_RENDER_TABLE, params={"group_assignments": raw}
        )
        assert other.metadata["group_assignments"] == {}
        assert other.metadata["group_colors"] == {}


def test_pca_renderer_highlight_samples_and_show_labels():
    renderer = PCARenderer()
    fig = renderer.render(
        _PCA_RENDER_TABLE,
        params={"highlight_samples": ["S2"], "show_labels": False},
    )
    metadata = fig.metadata
    assert metadata["highlight_samples"] == ["S2"]
    assert metadata["show_labels"] is False
    texts = _svg_texts(fig.svg)
    assert "S2" in texts
    assert "S1" not in texts
    assert "S3" not in texts
    rings = [
        c
        for c in _svg_circles(fig.svg)
        if c.get("fill") == "none" and c.get("r") == "8"
    ]
    assert len(rings) == 1

    # Labels on by default; unknown highlights are recorded but not drawn.
    fig_true = renderer.render(
        _PCA_RENDER_TABLE,
        params={"highlight_samples": ["S2", "UNKNOWN", "S2"], "show_labels": True},
    )
    assert fig_true.metadata["highlight_samples"] == ["S2", "UNKNOWN"]
    assert fig_true.metadata["show_labels"] is True
    assert {"S1", "S2", "S3"} <= set(_svg_texts(fig_true.svg))
    rings_true = [
        c
        for c in _svg_circles(fig_true.svg)
        if c.get("fill") == "none" and c.get("r") == "8"
    ]
    assert len(rings_true) == 1

    default = renderer.render(_PCA_RENDER_TABLE)
    assert default.metadata["highlight_samples"] == []
    assert default.metadata["show_labels"] is True
    assert {"S1", "S2", "S3"} <= set(_svg_texts(default.svg))


def test_pca_renderer_extra_metadata_merge_and_core_protection():
    extra = {
        "visualization_id": "viz-x",
        "analysis_result_id": "ar-1",
        "visualization_version_id": "ver-2",
        "renderer": "evil",
        "samples": ["EVIL"],
        "pc1_variance_explained": 99.0,
        "pc2_variance_explained": 99.0,
        "n_features": 999,
        "coordinates": [],
        "group_assignments": {"S9": "Z"},
        "group_colors": {"Z": "#000000"},
        "highlight_samples": ["BAD"],
        "show_labels": False,
        "style": {},
        "group": {"status": "confirmed"},
    }
    baseline = PCARenderer().render(_PCA_RENDER_TABLE)
    fig = PCARenderer().render(
        _PCA_RENDER_TABLE, params={"extra_metadata": extra}
    )
    metadata = fig.metadata
    for key in (
        "visualization_id",
        "analysis_result_id",
        "visualization_version_id",
    ):
        assert metadata[key] == extra[key]
    assert metadata["group"] == {"status": "confirmed"}
    for key in _PCA_PROTECTED_KEYS:
        assert metadata[key] == baseline.metadata[key]
    assert metadata["renderer"] == "pca"
    assert metadata["n_features"] == 4
    embedded = _svg_metadata(fig.svg)
    for key in (
        "visualization_id",
        "analysis_result_id",
        "visualization_version_id",
    ):
        assert embedded[key] == extra[key]
    assert embedded["group"] == {"status": "confirmed"}
    for key in _PCA_PROTECTED_KEYS:
        assert embedded[key] == baseline.metadata[key]
