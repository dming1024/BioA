"""WP0 compatibility tests: AnalysisResult immutability, VisualizationSpec, legacy formats."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from bioa.results import (
    AnalysisResult,
    ArtifactRecord,
    ArtifactStore,
    ResultImmutabilityError,
)
from bioa.visualization import (
    LEGACY_VISUAL_METADATA_FORMAT,
    LegacyVisualMetadata,
    SUPPORTED_CHART_TYPES,
    VISUALIZATION_SPEC_SCHEMA_VERSION,
    VisualizationDataRef,
    VisualizationSpec,
    VisualizationSpecError,
    legacy_metadata_to_spec,
    load_legacy_visual_metadata,
    validate_visualization_spec,
)


# ---------------------------------------------------------------- AnalysisResult


def test_analysis_result_first_time_persistence(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    table = tmp_path / "de.csv"
    table.write_text("gene,logFC,padj\nTP53,1.5,0.01\n", encoding="utf-8")
    result = AnalysisResult(
        project_id="p1",
        skill_name="differential_expression",
        skill_version="0.1.0",
        status="SUCCESS",
        dataset_id="ds-1",
        parameters={"contrast": "a_vs_b"},
        summary={"n_significant": 1},
        artifacts=[ArtifactRecord.from_file("de_result", table, kind="table")],
    )
    path = store.save_result(result)
    assert path.is_file()
    assert result.analysis_result_id == result.result_id
    loaded = store.load_result(result.result_id)
    assert loaded.result_id == result.result_id
    assert loaded.analysis_result_id == result.result_id
    assert loaded.schema_version == "bioa.analysis_result/v1"
    assert loaded.skill_name == "differential_expression"
    assert loaded.summary == {"n_significant": 1}
    assert loaded.artifact("de_result").file_path == str(table)
    assert store.list_results()[0]["result_id"] == result.result_id
    assert all(store.verify_artifacts(result.result_id).values())


def test_rejected_overwrite_of_existing_successful_analysis_result(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    result = AnalysisResult(
        project_id="p1",
        skill_name="explore_data",
        skill_version="0.1.0",
        status="SUCCESS",
        summary={"n_samples": 4},
    )
    path = store.save_result(result)
    result_bytes = path.read_bytes()
    index_bytes = store.index_path.read_bytes()

    mutated = store.load_result(result.result_id)
    mutated.summary = {"n_samples": 999}
    mutated.status = "FAILED"
    with pytest.raises(ResultImmutabilityError, match="immutable"):
        store.save_result(mutated)

    assert path.read_bytes() == result_bytes
    assert store.index_path.read_bytes() == index_bytes
    reloaded = store.load_result(result.result_id)
    assert reloaded.summary == {"n_samples": 4}
    assert reloaded.status == "SUCCESS"

    # Direct model save is also write-once.
    with pytest.raises(ResultImmutabilityError):
        mutated.save(path)


def test_legacy_analysis_result_payload_reading(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    results_dir = store.results_dir
    results_dir.mkdir(parents=True, exist_ok=True)
    table = tmp_path / "DE_result.csv"
    table.write_text("gene,logFC,padj\nTP53,1.5,0.01\n", encoding="utf-8")
    legacy_payload = {
        "analysis_result_id": "res-legacy00001",
        "project_id": "old-project",
        "skill": {"name": "differential_expression", "version": "0.1.0"},
        "status": "SUCCESS",
        "parameters": {"contrast": "treated_vs_control"},
        "summary": {"n_significant": 1},
        "artifacts": [
            {
                "artifact_id": "art-legacy0001",
                "artifact": "de_result",
                "path": str(table),
                "kind": "table",
                "sha256": "deadbeef",
            }
        ],
    }
    (results_dir / "res-legacy00001.json").write_text(
        json.dumps(legacy_payload, indent=2), encoding="utf-8"
    )

    loaded = store.load_result("res-legacy00001")
    assert loaded.result_id == "res-legacy00001"
    assert loaded.analysis_result_id == "res-legacy00001"
    assert loaded.skill_name == "differential_expression"
    assert loaded.skill_version == "0.1.0"
    assert loaded.schema_version == "bioa.analysis_result/v1"
    art = loaded.artifact("de_result")
    assert art is not None
    assert art.file_path == str(table)
    assert art.checksum == "deadbeef"
    assert art.artifact_type.value == "TABLE"
    # Reading never rewrites the legacy file.
    assert json.loads((results_dir / "res-legacy00001.json").read_text())["analysis_result_id"] == (
        "res-legacy00001"
    )


def test_unknown_analysis_result_schema_version_is_rejected(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    store.results_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "result_id": "res-future",
        "schema_version": "bioa.analysis_result/v99",
        "skill_name": "x",
    }
    (store.results_dir / "res-future.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported AnalysisResult schema_version"):
        store.load_result("res-future")


# ---------------------------------------------------------------- legacy visual metadata


def _legacy_metadata_dict() -> dict:
    return {
        "format": LEGACY_VISUAL_METADATA_FORMAT,
        "style": {
            "theme": "nature",
            "palette": "npg",
            "background": "white",
            "font_family": "sans",
            "font_size": 18,
            "label_size": 3,
            "label_rotation": False,
            "show_grid": True,
            "width": 8,
            "height": 6,
            "dpi": 300,
        },
        "figures": [
            {"file": "volcano.png", "format": "png", "bytes": 12345}
        ],
        "highlight_genes": ["TP53", "EGFR"],
        "analysis_summary": {"n_significant": 12},
    }


def test_legacy_visual_metadata_reading_and_spec_conversion(tmp_path):
    meta_path = tmp_path / "metadata.json"
    meta_path.write_text(json.dumps(_legacy_metadata_dict()), encoding="utf-8")

    loaded = load_legacy_visual_metadata(meta_path)
    assert isinstance(loaded, LegacyVisualMetadata)
    assert loaded.format == LEGACY_VISUAL_METADATA_FORMAT
    assert loaded.style["theme"] == "nature"
    assert loaded.figures[0]["file"] == "volcano.png"
    assert loaded.highlight_genes == ["TP53", "EGFR"]
    assert loaded.analysis_summary == {"n_significant": 12}

    spec = legacy_metadata_to_spec(
        loaded,
        analysis_result_id="res-abc",
        chart_type="volcano",
        data_ref=VisualizationDataRef(artifact_id="art-de", content_hash="sha256:abc"),
    )
    assert spec.schema_version == VISUALIZATION_SPEC_SCHEMA_VERSION
    assert spec.analysis_result_id == "res-abc"
    assert spec.chart_type == "volcano"
    assert spec.data_ref.artifact_id == "art-de"
    assert spec.style.theme == "nature"
    assert spec.style.figure_width == 8
    assert spec.style.figure_height == 6
    assert spec.style.font_size == 18
    assert spec.style.show_grid is True
    assert spec.style.highlight_genes == ["TP53", "EGFR"]
    validate_visualization_spec(spec.model_dump())

    with pytest.raises(ValueError, match="legacy visual metadata format"):
        load_legacy_visual_metadata({"format": "something/else"})


# ---------------------------------------------------------------- VisualizationSpec


def _valid_spec_dict() -> dict:
    return {
        "schema_version": VISUALIZATION_SPEC_SCHEMA_VERSION,
        "visualization_id": "viz-001",
        "analysis_result_id": "res-123",
        "chart_type": "volcano",
        "data_ref": {"artifact_id": "art-de", "content_hash": "sha256:deadbeef"},
        "encoding": {"x": "logFC", "y": "-log10(padj)", "label": "gene"},
        "filters": {"display_only": {"min_abs_logfc": 0.5, "max_padj": 0.05}},
        "transforms": [],
        "style": {"theme": "nature", "palette": "npg", "font_size": 14},
        "annotations": {"top_n_up": 10, "top_n_down": 10, "highlight_genes": ["TP53"]},
        "renderer": {"preferred": "ggplot2", "interactive": False},
    }


def test_visualization_spec_schema_validation_and_roundtrip():
    spec = validate_visualization_spec(_valid_spec_dict())
    assert isinstance(spec, VisualizationSpec)
    assert spec.schema_version == VISUALIZATION_SPEC_SCHEMA_VERSION
    assert spec.style.theme == "nature"
    assert spec.filters.display_only["max_padj"] == 0.05
    assert spec.renderer.preferred == "ggplot2"
    roundtrip = validate_visualization_spec(spec.model_dump())
    assert roundtrip.visualization_id == spec.visualization_id
    assert roundtrip.style.font_size == 14
    assert "volcano" in SUPPORTED_CHART_TYPES

    # Defaults
    minimal = VisualizationSpec(
        analysis_result_id="res-1",
        chart_type="pca",
        data_ref={"artifact_id": "art-pca"},
    )
    assert minimal.renderer.preferred == "ggplot2"
    assert minimal.renderer.interactive is False
    assert minimal.filters.display_only == {}
    assert minimal.style.theme == "classic"


@pytest.mark.parametrize(
    "patch, exc",
    [
        ({"analysis_result_id": ""}, ValueError),
        ({"schema_version": "bioa.visualization_spec/v2"}, ValueError),
        ({"chart_type": "pie_chart"}, ValueError),
        ({"data_ref": {"content_hash": "x"}}, ValueError),
        ({"renderer": {"preferred": "not-a-renderer"}}, ValueError),
        ({"style": {"theme": "neon"}}, ValueError),
        ({"filters": {"display_only": {"max_padj": 2.0}}}, VisualizationSpecError),
        ({"filters": {"display_only": {"min_abs_logfc": -1}}}, VisualizationSpecError),
        ({"unknown_top_level": 1}, ValueError),
    ],
)
def test_visualization_spec_rejects_invalid_payloads(patch, exc):
    payload = _valid_spec_dict()
    payload.update(patch)
    with pytest.raises(exc):
        validate_visualization_spec(payload)


def test_visualization_spec_rejects_non_object_payload():
    with pytest.raises(VisualizationSpecError):
        validate_visualization_spec(["not", "a", "spec"])  # type: ignore[arg-type]


# ---------------------------------------------------------------- skill hash helpers


def test_skill_entrypoint_and_package_hash_helpers(tmp_path):
    from bioa.skills.base import contract_hash, entrypoint_hash, package_hash
    from bioa.skills.contract import load_contract

    skill_dir = tmp_path / "demo_skill"
    (skill_dir / "lib").mkdir(parents=True)
    (skill_dir / "skill.md").write_text(
        """---
name: demo_skill
version: 0.1.0
language: r
description: demo
entrypoint:
  file: lib/analysis.R
  call: run_demo
inputs:
  required: []
  properties: {}
params:
  required: []
  properties: {}
outputs:
  - artifact: out
    kind: table
    path: outputs/out.csv
---
# demo
""",
        encoding="utf-8",
    )
    r_path = skill_dir / "lib" / "analysis.R"
    r_path.write_text("run_demo <- function(inputs, params, output_dir) list(ok = TRUE)\n")
    contract = load_contract(skill_dir)
    legacy_hash = contract_hash(contract)
    ep_hash = entrypoint_hash(contract)
    pkg_hash = package_hash(contract)
    assert len(legacy_hash) == 64 and ":" not in legacy_hash
    assert ep_hash.startswith("sha256:") and len(ep_hash) == len("sha256:") + 64
    assert pkg_hash.startswith("sha256:") and len(pkg_hash) == len("sha256:") + 64
    # Deterministic.
    assert entrypoint_hash(contract) == ep_hash
    assert package_hash(contract) == pkg_hash
    # Entrypoint or contract changes alter the package hash.
    r_path.write_text("run_demo <- function(inputs, params, output_dir) list(ok = FALSE)\n")
    assert entrypoint_hash(contract) != ep_hash
    assert package_hash(contract) != pkg_hash
    assert contract_hash(contract) == legacy_hash  # legacy semantics unchanged


# ---------------------------------------------------------------- atomicity

_MP_SAVE_SCRIPT = """
import sys
from pathlib import Path
from bioa.results import AnalysisResult, ArtifactStore, ResultImmutabilityError

root, result_id, marker, flag = sys.argv[1:5]
flag_path = Path(flag)
deadline = __import__("time").monotonic() + 20
while not flag_path.exists():
    if __import__("time").monotonic() > deadline:
        print("error:flag-timeout")
        sys.exit(2)
    __import__("time").sleep(0.005)
store = ArtifactStore(root)
result = AnalysisResult(
    project_id="p1",
    skill_name="demo",
    result_id=result_id,
    summary={"marker": marker},
)
try:
    store.save_result(result)
except ResultImmutabilityError:
    print("immutable")
except Exception as exc:
    print(f"error:{type(exc).__name__}:{exc}")
else:
    print(f"ok:{marker}")
"""


def _make_save_result(result_id: str, marker: str, table: Path) -> AnalysisResult:
    return AnalysisResult(
        project_id="p1",
        skill_name="demo",
        result_id=result_id,
        summary={"marker": marker},
        artifacts=[ArtifactRecord.from_file("table", table, kind="table")],
    )


def test_concurrent_same_result_id_only_one_succeeds(tmp_path):
    store_root = tmp_path / "store"
    table = tmp_path / "data.csv"
    table.write_text("gene,logFC\nTP53,1.0\n", encoding="utf-8")
    rounds = 8
    threads_per_round = 6
    for round_idx in range(rounds):
        result_id = f"res-race-{round_idx:02d}"
        barrier = threading.Barrier(threads_per_round)
        outcomes: list[tuple[str, str]] = []
        lock = threading.Lock()

        def worker(marker: str) -> None:
            res = _make_save_result(result_id, marker, table)
            store = ArtifactStore(store_root)  # separate instance per thread
            barrier.wait(timeout=10)
            try:
                store.save_result(res)
                outcome = ("ok", marker)
            except ResultImmutabilityError:
                outcome = ("immutable", marker)
            except Exception as exc:  # pragma: no cover - diagnostic
                outcome = (f"error:{type(exc).__name__}:{exc}", marker)
            with lock:
                outcomes.append(outcome)

        threads = [
            threading.Thread(target=worker, args=(f"m{round_idx}-{i}",))
            for i in range(threads_per_round)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        assert all(not t.is_alive() for t in threads)

        winners = [m for status, m in outcomes if status == "ok"]
        immutable = [m for status, m in outcomes if status == "immutable"]
        assert len(winners) == 1, outcomes
        assert len(immutable) == threads_per_round - 1, outcomes

        store = ArtifactStore(store_root)
        loaded = store.load_result(result_id)
        assert loaded.summary == {"marker": winners[0]}
        assert loaded.result_id == result_id
        index = json.loads(store.index_path.read_text(encoding="utf-8"))
        matching = [r for r in index["results"] if r["result_id"] == result_id]
        assert len(matching) == 1
        art_ids = matching[0]["artifact_ids"]
        assert len(art_ids) == 1
        assert set(index["artifacts"]) == {
            art_id for entry in index["results"] for art_id in entry["artifact_ids"]
        }
    store = ArtifactStore(store_root)
    index = json.loads(store.index_path.read_text(encoding="utf-8"))
    assert len(index["results"]) == rounds
    assert len(index["artifacts"]) == rounds
    assert not list((store_root / "results").glob("*.tmp"))
    assert not list(store_root.glob("*.tmp"))


def test_concurrent_different_result_ids_preserve_all_index_entries(tmp_path):
    store_root = tmp_path / "store"
    table = tmp_path / "data.csv"
    table.write_text("gene,logFC\nTP53,1.0\n", encoding="utf-8")
    total = 0
    for round_idx in range(4):
        n = 8
        barrier = threading.Barrier(n)
        outcomes: list[tuple[str, str]] = []
        lock = threading.Lock()
        result_ids = [f"res-diff-{round_idx:02d}-{i}" for i in range(n)]

        def worker(result_id: str) -> None:
            store = ArtifactStore(store_root)
            res = _make_save_result(result_id, result_id, table)
            barrier.wait(timeout=10)
            try:
                store.save_result(res)
                outcome = ("ok", result_id)
            except Exception as exc:  # pragma: no cover - diagnostic
                outcome = (f"error:{type(exc).__name__}:{exc}", result_id)
            with lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=worker, args=(rid,)) for rid in result_ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        assert all(not t.is_alive() for t in threads)
        assert all(status == "ok" for status, _ in outcomes), outcomes
        total += n
    store = ArtifactStore(store_root)
    index = json.loads(store.index_path.read_text(encoding="utf-8"))
    indexed = {r["result_id"] for r in index["results"]}
    assert len(indexed) == total
    for rid in indexed:
        loaded = store.load_result(rid)
        assert loaded.result_id == rid
        assert loaded.summary == {"marker": rid}
    assert not list((store_root / "results").glob("*.tmp"))
    assert not list(store_root.glob("*.tmp"))


def test_analysis_result_save_publishes_exclusively_under_race(tmp_path, monkeypatch):
    from bioa.results.models import ResultImmutabilityError

    original_to_json = AnalysisResult.to_json
    for round_idx in range(3):
        path = tmp_path / f"res-direct-{round_idx}.json"
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, str]] = []
        lock = threading.Lock()

        def slow_to_json(self, _orig=original_to_json, _barrier=barrier, **kwargs):
            value = _orig(self, **kwargs)
            _barrier.wait(timeout=10)
            return value

        monkeypatch.setattr(AnalysisResult, "to_json", slow_to_json)

        def worker(marker: str) -> None:
            res = AnalysisResult(
                project_id="p1", skill_name="demo", result_id=f"res-direct-{round_idx}",
                summary={"marker": marker},
            )
            try:
                res.save(path)
                outcome = ("ok", marker)
            except ResultImmutabilityError:
                outcome = ("immutable", marker)
            except Exception as exc:  # pragma: no cover - diagnostic
                outcome = (f"error:{type(exc).__name__}:{exc}", marker)
            with lock:
                outcomes.append(outcome)

        threads = [
            threading.Thread(target=worker, args=(f"m{i}",)) for i in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        monkeypatch.setattr(AnalysisResult, "to_json", original_to_json)
        winners = [m for status, m in outcomes if status == "ok"]
        assert len(winners) == 1, outcomes
        assert any(status == "immutable" for status, _ in outcomes), outcomes
        loaded = AnalysisResult.load(path)
        assert loaded.summary == {"marker": winners[0]}
        assert not list(tmp_path.glob("*.tmp"))


def test_multiprocess_same_result_id_exclusive_publication(tmp_path):
    store_root = tmp_path / "store"
    flag = tmp_path / "go"
    result_id = "res-mp-same"
    n = 4
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _MP_SAVE_SCRIPT, str(store_root), result_id, f"m{i}", str(flag)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(n)
    ]
    time.sleep(0.05)
    flag.write_text("go", encoding="utf-8")
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        outputs.append(out.strip())
    assert sum(o.startswith("ok:") for o in outputs) == 1, outputs
    assert sum(o == "immutable" for o in outputs) == n - 1, outputs
    store = ArtifactStore(store_root)
    loaded = store.load_result(result_id)
    winner_marker = next(o.split(":", 1)[1] for o in outputs if o.startswith("ok:"))
    assert loaded.summary == {"marker": winner_marker}
    index = json.loads(store.index_path.read_text(encoding="utf-8"))
    assert len([r for r in index["results"] if r["result_id"] == result_id]) == 1
    assert not list((store_root / "results").glob("*.tmp"))


def test_multiprocess_different_result_ids_index_is_safe(tmp_path):
    store_root = tmp_path / "store"
    flag = tmp_path / "go"
    n = 6
    result_ids = [f"res-mp-diff-{i}" for i in range(n)]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _MP_SAVE_SCRIPT, str(store_root), rid, rid, str(flag)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for rid in result_ids
    ]
    time.sleep(0.05)
    flag.write_text("go", encoding="utf-8")
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        outputs.append(out.strip())
    assert sorted(outputs) == sorted(f"ok:{rid}" for rid in result_ids), outputs
    store = ArtifactStore(store_root)
    index = json.loads(store.index_path.read_text(encoding="utf-8"))
    indexed = {r["result_id"] for r in index["results"]}
    assert indexed == set(result_ids)
    for rid in result_ids:
        assert store.load_result(rid).result_id == rid


def test_save_result_rolls_back_on_index_write_failure(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "store")
    table = tmp_path / "data.csv"
    table.write_text("gene,logFC\nTP53,1.0\n", encoding="utf-8")
    res = _make_save_result("res-rollback", "rollback", table)
    artifact_id = res.artifacts[0].artifact_id
    calls = {"n": 0}
    original_write_index = store._write_index

    def failing_write_index(data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated index write failure")
        return original_write_index(data)

    monkeypatch.setattr(store, "_write_index", failing_write_index)
    with pytest.raises(OSError, match="simulated index write failure"):
        store.save_result(res)

    assert not (store.results_dir / "res-rollback.json").exists()
    assert not (store.artifacts_dir / f"{artifact_id}.json").exists()
    assert not list((store.results_dir).glob("*.tmp")) if store.results_dir.exists() else True
    assert not list(store.root.glob("*.tmp"))

    # Retrying after the transient failure succeeds and leaves a consistent state.
    path = store.save_result(res)
    assert path.is_file()
    assert (store.artifacts_dir / f"{artifact_id}.json").is_file()
    index = json.loads(store.index_path.read_text(encoding="utf-8"))
    assert [r["result_id"] for r in index["results"]] == ["res-rollback"]
    assert set(index["artifacts"]) == {artifact_id}


def test_analysis_result_save_falls_back_when_hardlinks_unsupported(tmp_path, monkeypatch):
    import errno

    from bioa.results.models import ResultImmutabilityError as DirectImmutabilityError

    def _unsupported(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "hard links not supported")

    monkeypatch.setattr(os, "link", _unsupported)
    res = AnalysisResult(project_id="p1", skill_name="demo", result_id="res-fallback", summary={"ok": 1})
    path = res.save(tmp_path / "res-fallback.json")
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8"))["result_id"] == "res-fallback"
    with pytest.raises(DirectImmutabilityError):
        res.save(path)
    assert not list(tmp_path.glob("*.tmp"))


def test_package_hash_includes_resources_and_excludes_generated_files(tmp_path):
    from bioa.skills.base import contract_hash, entrypoint_hash, package_hash
    from bioa.skills.contract import load_contract

    skill_dir = tmp_path / "resource_skill"
    (skill_dir / "lib").mkdir(parents=True)
    (skill_dir / "resources").mkdir(parents=True)
    (skill_dir / "skill.md").write_text(
        """---
name: resource_skill
version: 0.1.0
language: r
description: resource hash test
entrypoint:
  file: lib/analysis.R
  call: run_demo
inputs:
  required: []
  properties: {}
params:
  required: []
  properties: {}
outputs:
  - artifact: out
    kind: table
    path: outputs/out.csv
---
# demo
""",
        encoding="utf-8",
    )
    (skill_dir / "lib" / "analysis.R").write_text(
        "run_demo <- function(inputs, params, output_dir) list(ok = TRUE)\n",
        encoding="utf-8",
    )
    resource = skill_dir / "resources" / "pathways.gmt"
    resource.write_text("pathA\tG1\tG2\n", encoding="utf-8")
    contract = load_contract(skill_dir)
    base_contract = contract_hash(contract)
    base_entry = entrypoint_hash(contract)
    h0 = package_hash(contract)

    resource.write_text("pathA\tG1\tG2\tG3\n", encoding="utf-8")
    h1 = package_hash(contract)
    assert h1 != h0
    assert contract_hash(contract) == base_contract
    assert entrypoint_hash(contract) == base_entry

    # Excluded paths never affect package_hash.
    (skill_dir / "resources" / "__pycache__").mkdir()
    (skill_dir / "resources" / "__pycache__" / "cache.pyc").write_text("x", encoding="utf-8")
    (skill_dir / "resources" / "scratch.tmp").write_text("tmp", encoding="utf-8")
    (skill_dir / "validation").mkdir()
    (skill_dir / "validation" / "validation_report.yaml").write_text("report", encoding="utf-8")
    (skill_dir / "fixtures" / "input").mkdir(parents=True)
    (skill_dir / "fixtures" / "input" / "counts.csv").write_text("a,b\n", encoding="utf-8")
    (skill_dir / "outputs").mkdir()
    (skill_dir / "outputs" / "out.csv").write_text("x\n", encoding="utf-8")
    assert package_hash(contract) == h1
