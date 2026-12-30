"""WP2-A Task 4: ownership/integrity validation and initial v1 publication gate."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, Visualization, VisualizationVersion
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization import (
    VisualizationChartTypeMismatchError,
    VisualizationDataIntegrityError,
    VisualizationDataRef,
    VisualizationOwnershipError,
    VisualizationSpec,
    VisualizationStaleError,
    VisualizationValidationError,
)
from bioa.visualization.service import (
    PublicationRequest,
    PublishedArtifacts,
    ValidatedResultArtifact,
    create_initial_visualization,
    load_and_validate_result_artifact,
    normalize_sha256,
)
from bioa.visualization.versioning import (
    get_current_version,
    get_visualization,
    version_spec,
)

_UNSET = object()


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'service.db'}")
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
class _Env:
    store_root: Path
    store: ArtifactStore
    result: AnalysisResult
    artifact: ArtifactRecord
    file_path: Path
    sha256: str


def _make_env(
    tmp_path: Path,
    *,
    root_name: str = "ws",
    result_id: str = "res-1",
    project_id: str = "p1",
    data: bytes = b"gene,logfc\nTP53,1.2\n",
    checksum: str | None | object = _UNSET,
    artifact_name: str = "de_result",
    file_name: str = "de_result.csv",
) -> _Env:
    store_root = tmp_path / root_name
    store = ArtifactStore(store_root)
    file_path = store_root / "source" / file_name
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(data)
    artifact = ArtifactRecord.from_file(artifact_name, file_path)
    if checksum is not _UNSET:
        artifact = artifact.model_copy(update={"checksum": checksum})
    result = AnalysisResult(
        result_id=result_id,
        project_id=project_id,
        skill_name="demo",
        artifacts=[artifact],
    )
    store.save_result(result)
    return _Env(
        store_root=store_root,
        store=store,
        result=result,
        artifact=artifact,
        file_path=file_path,
        sha256="sha256:" + hashlib.sha256(data).hexdigest(),
    )


def _data_ref(
    env: _Env,
    *,
    artifact_id: str | None = None,
    content_hash: str | None | object = _UNSET,
) -> VisualizationDataRef:
    return VisualizationDataRef(
        artifact_id=artifact_id or env.artifact.artifact_id,
        content_hash=env.sha256 if content_hash is _UNSET else content_hash,
    )


def _spec(
    env: _Env,
    *,
    visualization_id: str = "viz-service-spec1",
    chart_type: str = "volcano",
    analysis_result_id: str | None = None,
    artifact_id: str | None = None,
    content_hash: str | None | object = _UNSET,
) -> VisualizationSpec:
    return VisualizationSpec(
        visualization_id=visualization_id,
        analysis_result_id=analysis_result_id or env.result.result_id,
        chart_type=chart_type,
        data_ref=_data_ref(
            env,
            artifact_id=artifact_id,
            content_hash=content_hash,
        ),
    )


def test_load_and_validate_result_artifact_success(db, tmp_path):
    env = _make_env(tmp_path)
    data_ref = _data_ref(env)

    validated = load_and_validate_result_artifact(
        db,
        project_id="p1",
        analysis_result_id=env.result.result_id,
        data_ref=data_ref,
        store_root=env.store_root,
    )

    assert isinstance(validated, ValidatedResultArtifact)
    assert validated.result.result_id == env.result.result_id
    assert validated.result.project_id == "p1"
    assert validated.artifact.artifact_id == env.artifact.artifact_id
    assert validated.artifact_path == env.file_path
    assert validated.sha256 == env.sha256

    # Dict data_ref and bare 64-hex hashes are accepted.
    bare_hex = env.sha256.removeprefix("sha256:")
    validated_dict = load_and_validate_result_artifact(
        db,
        project_id="p1",
        analysis_result_id=env.result.result_id,
        data_ref={"artifact_id": env.artifact.artifact_id, "content_hash": bare_hex},
        store_root=env.store_root,
    )
    assert validated_dict.sha256 == env.sha256

    # A missing data_ref hash is allowed when the artifact checksum is recorded
    # and matches the file.
    validated_no_ref_hash = load_and_validate_result_artifact(
        db,
        project_id="p1",
        analysis_result_id=env.result.result_id,
        data_ref={"artifact_id": env.artifact.artifact_id},
        store_root=env.store_root,
    )
    assert validated_no_ref_hash.sha256 == env.sha256

    # Legacy results with an empty project_id are accepted; non-empty values
    # must match the requesting project.
    legacy_env = _make_env(
        tmp_path,
        root_name="ws-legacy",
        result_id="res-legacy",
        project_id="",
    )
    validated_legacy = load_and_validate_result_artifact(
        db,
        project_id="p1",
        analysis_result_id=legacy_env.result.result_id,
        data_ref=_data_ref(legacy_env),
        store_root=legacy_env.store_root,
    )
    assert validated_legacy.result.result_id == "res-legacy"


def test_validation_rejects_missing_project_or_result_or_artifact(db, tmp_path):
    env = _make_env(tmp_path)

    with pytest.raises(VisualizationOwnershipError):
        load_and_validate_result_artifact(
            db,
            project_id="p-missing",
            analysis_result_id=env.result.result_id,
            data_ref=_data_ref(env),
            store_root=env.store_root,
        )

    with pytest.raises(VisualizationOwnershipError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id="res-missing",
            data_ref=_data_ref(env),
            store_root=env.store_root,
        )

    with pytest.raises(VisualizationOwnershipError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=env.result.result_id,
            data_ref=_data_ref(env, artifact_id="art-not-in-result"),
            store_root=env.store_root,
        )

    other_project_env = _make_env(
        tmp_path,
        root_name="ws-other",
        result_id="res-p2",
        project_id="p2",
    )
    with pytest.raises(VisualizationOwnershipError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=other_project_env.result.result_id,
            data_ref=_data_ref(other_project_env),
            store_root=other_project_env.store_root,
        )


def test_validation_rejects_missing_artifact_file(db, tmp_path):
    env = _make_env(tmp_path)
    env.file_path.unlink()

    with pytest.raises(VisualizationDataIntegrityError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=env.result.result_id,
            data_ref=_data_ref(env),
            store_root=env.store_root,
        )

    dir_env = _make_env(tmp_path, root_name="ws-dir")
    dir_env.file_path.unlink()
    dir_env.file_path.mkdir()

    with pytest.raises(VisualizationDataIntegrityError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=dir_env.result.result_id,
            data_ref=_data_ref(dir_env),
            store_root=dir_env.store_root,
        )


def test_validation_rejects_recorded_hash_mismatch_and_missing_hashes(db, tmp_path):
    bad_recorded_env = _make_env(
        tmp_path,
        root_name="ws-recorded",
        checksum="sha256:" + "0" * 64,
    )
    with pytest.raises(VisualizationDataIntegrityError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=bad_recorded_env.result.result_id,
            data_ref=_data_ref(bad_recorded_env),
            store_root=bad_recorded_env.store_root,
        )

    missing_env = _make_env(
        tmp_path,
        root_name="ws-missing-hashes",
        checksum=None,
    )
    with pytest.raises(VisualizationDataIntegrityError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=missing_env.result.result_id,
            data_ref=_data_ref(missing_env, content_hash=None),
            store_root=missing_env.store_root,
        )

    stale_env = _make_env(tmp_path, root_name="ws-stale")
    with pytest.raises(VisualizationStaleError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=stale_env.result.result_id,
            data_ref=_data_ref(
                stale_env,
                content_hash="sha256:" + "f" * 64,
            ),
            store_root=stale_env.store_root,
        )

    # Replacing the artifact content behind a valid result record makes the
    # recorded checksum disagree with the actual bytes.
    tampered_env = _make_env(tmp_path, root_name="ws-tampered")
    tampered_env.file_path.write_bytes(b"gene,logfc\nTP53,99.0\n")
    with pytest.raises(VisualizationDataIntegrityError):
        load_and_validate_result_artifact(
            db,
            project_id="p1",
            analysis_result_id=tampered_env.result.result_id,
            data_ref=_data_ref(tampered_env),
            store_root=tampered_env.store_root,
        )


def test_normalize_sha256_accepts_bare_and_prefixed_and_rejects_bad():
    hex64 = "ab" * 32
    assert normalize_sha256(None) is None
    assert normalize_sha256("") is None
    assert normalize_sha256(hex64) == "sha256:" + hex64
    assert normalize_sha256(hex64.upper()) == "sha256:" + hex64
    assert normalize_sha256("sha256:" + hex64) == "sha256:" + hex64
    assert normalize_sha256("sha256:" + "AB" * 32) == "sha256:" + hex64

    for bad in (
        "abc",
        "sha256:abc",
        "sha256:" + "g" * 64,
        "md5:" + hex64,
        "0x" + hex64,
        " " + hex64,
        hex64 + "0",
        123,
    ):
        with pytest.raises(VisualizationDataIntegrityError):
            normalize_sha256(bad)  # type: ignore[arg-type]


def test_create_initial_visualization_persists_v1_after_publisher_success(db, tmp_path):
    env = _make_env(tmp_path)
    data_ref = _data_ref(env)
    requests: list[PublicationRequest] = []
    output_refs = [
        {
            "path": "/tmp/x.svg",
            "sha256": "sha256:" + "b" * 64,
            "format": "svg",
        }
    ]

    def publisher(request: PublicationRequest) -> PublishedArtifacts:
        requests.append(request)
        return PublishedArtifacts(
            renderer_metadata={"renderer": "volcano"},
            output_artifact_refs=output_refs,
        )

    viz, version = create_initial_visualization(
        db,
        project_id="p1",
        store_root=env.store_root,
        chart_type="volcano",
        data_ref=data_ref,
        publisher=publisher,
        user_request="draw volcano",
    )

    assert len(requests) == 1
    request = requests[0]
    assert isinstance(request, PublicationRequest)
    assert request.visualization_id == viz.id
    assert request.version_id == version.id
    assert request.version_number == 1
    assert request.parent_version_id is None
    assert request.operation == "CREATE"
    assert request.user_request == "draw volcano"
    assert request.spec.visualization_id == viz.id
    assert request.spec.analysis_result_id == env.result.result_id
    assert request.spec.chart_type == "volcano"
    assert request.spec.data_ref.artifact_id == env.artifact.artifact_id
    assert request.spec.data_ref.content_hash == env.sha256
    assert request.spec.data_ref.name == env.artifact.name

    assert isinstance(viz, Visualization)
    assert isinstance(version, VisualizationVersion)
    assert viz.project_id == "p1"
    assert viz.analysis_result_id == env.result.result_id
    assert viz.chart_type == "volcano"
    assert viz.current_version_id == version.id
    assert viz.current_version_number == 1
    assert version.visualization_id == viz.id
    assert version.version_number == 1
    assert version.parent_version_id is None
    assert version.operation == "CREATE"
    assert version.user_request == "draw volcano"
    assert version.renderer_metadata_json == {"renderer": "volcano"}
    assert version.output_artifact_refs_json == output_refs

    stored_spec = version_spec(version)
    assert stored_spec == request.spec
    assert stored_spec.data_ref.content_hash == env.sha256
    assert get_visualization(db, viz.id).current_version_id == version.id
    assert get_current_version(db, viz.id).id == version.id
    assert db.query(Visualization).count() == 1
    assert db.query(VisualizationVersion).count() == 1


def test_publisher_failure_leaves_no_db_rows_and_retry_succeeds(db, tmp_path):
    env = _make_env(tmp_path)
    data_ref = _data_ref(env)

    def failing_publisher(request: PublicationRequest) -> PublishedArtifacts:
        raise RuntimeError("render exploded")

    with pytest.raises(RuntimeError, match="render exploded"):
        create_initial_visualization(
            db,
            project_id="p1",
            store_root=env.store_root,
            chart_type="volcano",
            data_ref=data_ref,
            publisher=failing_publisher,
        )
    assert db.query(Visualization).count() == 0
    assert db.query(VisualizationVersion).count() == 0

    def working_publisher(request: PublicationRequest) -> PublishedArtifacts:
        return PublishedArtifacts(renderer_metadata={"renderer": "volcano"})

    viz, version = create_initial_visualization(
        db,
        project_id="p1",
        store_root=env.store_root,
        chart_type="volcano",
        data_ref=data_ref,
        publisher=working_publisher,
    )

    assert viz.current_version_id == version.id
    assert viz.current_version_number == 1
    assert version.version_number == 1
    assert db.query(Visualization).count() == 1
    assert db.query(VisualizationVersion).count() == 1


def test_invalid_publisher_return_leaves_no_db_rows(db, tmp_path):
    env = _make_env(tmp_path)
    data_ref = _data_ref(env)

    invalid_returns: list[Any] = [
        None,
        {"renderer_metadata": {}},
        PublishedArtifacts(renderer_metadata=["not", "a", "dict"]),  # type: ignore[arg-type]
        PublishedArtifacts(output_artifact_refs="not-a-list"),  # type: ignore[arg-type]
        PublishedArtifacts(output_artifact_refs=["not-a-dict"]),  # type: ignore[list-item]
    ]

    for invalid in invalid_returns:

        def publisher(request: PublicationRequest, result=invalid) -> Any:
            return result

        with pytest.raises(VisualizationValidationError):
            create_initial_visualization(
                db,
                project_id="p1",
                store_root=env.store_root,
                chart_type="volcano",
                data_ref=data_ref,
                publisher=publisher,
            )
        assert db.query(Visualization).count() == 0
        assert db.query(VisualizationVersion).count() == 0


def test_create_initial_visualization_validates_spec_identity_and_hash(db, tmp_path):
    env = _make_env(tmp_path)
    data_ref = _data_ref(env)
    calls: list[PublicationRequest] = []

    def publisher(request: PublicationRequest) -> PublishedArtifacts:
        calls.append(request)
        return PublishedArtifacts()

    with pytest.raises(VisualizationChartTypeMismatchError):
        create_initial_visualization(
            db,
            project_id="p1",
            store_root=env.store_root,
            chart_type="volcano",
            data_ref=data_ref,
            spec=_spec(env, chart_type="pca"),
            publisher=publisher,
        )

    with pytest.raises(VisualizationValidationError) as excinfo:
        create_initial_visualization(
            db,
            project_id="p1",
            store_root=env.store_root,
            chart_type="volcano",
            data_ref=data_ref,
            spec=_spec(env, analysis_result_id="res-other"),
            publisher=publisher,
        )
    assert type(excinfo.value) is VisualizationValidationError

    with pytest.raises(VisualizationValidationError) as excinfo:
        create_initial_visualization(
            db,
            project_id="p1",
            store_root=env.store_root,
            chart_type="volcano",
            data_ref=data_ref,
            spec=_spec(env, artifact_id="art-other"),
            publisher=publisher,
        )
    assert type(excinfo.value) is VisualizationValidationError

    with pytest.raises(VisualizationStaleError):
        create_initial_visualization(
            db,
            project_id="p1",
            store_root=env.store_root,
            chart_type="volcano",
            data_ref=data_ref,
            spec=_spec(env, content_hash="sha256:" + "c" * 64),
            publisher=publisher,
        )

    bad_dict_spec = {
        "analysis_result_id": env.result.result_id,
        "chart_type": "not_a_chart",
        "data_ref": {"artifact_id": env.artifact.artifact_id},
    }
    with pytest.raises(VisualizationValidationError):
        create_initial_visualization(
            db,
            project_id="p1",
            store_root=env.store_root,
            chart_type="volcano",
            data_ref=data_ref,
            spec=bad_dict_spec,
            publisher=publisher,
        )

    with pytest.raises(VisualizationValidationError):
        create_initial_visualization(
            db,
            project_id="p1",
            store_root=env.store_root,
            chart_type="not_a_chart",
            data_ref=data_ref,
            publisher=publisher,
        )

    assert calls == []
    assert db.query(Visualization).count() == 0
    assert db.query(VisualizationVersion).count() == 0


def test_create_initial_visualization_fills_missing_spec_content_hash(db, tmp_path):
    env = _make_env(tmp_path)
    spec = _spec(env, content_hash=None)
    requests: list[PublicationRequest] = []

    def publisher(request: PublicationRequest) -> PublishedArtifacts:
        requests.append(request)
        return PublishedArtifacts()

    viz, version = create_initial_visualization(
        db,
        project_id="p1",
        analysis_result_id=env.result.result_id,
        store_root=env.store_root,
        chart_type="volcano",
        data_ref={"artifact_id": env.artifact.artifact_id},
        spec=spec,
        publisher=publisher,
    )

    assert spec.data_ref.content_hash is None
    assert len(requests) == 1
    assert requests[0].spec.data_ref.content_hash == env.sha256
    stored_spec = version_spec(version)
    assert stored_spec.data_ref.content_hash == env.sha256
    assert stored_spec.visualization_id == spec.visualization_id
    assert viz.id == spec.visualization_id
    assert version.renderer_metadata_json == {}
    assert version.output_artifact_refs_json == []
