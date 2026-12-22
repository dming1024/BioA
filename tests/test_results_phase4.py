"""Tests for Phase 4: AnalysisResult, Artifact Store, provenance & service integration."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import bioa.db.models  # noqa: F401
from bioa.db.base import Base
from bioa.db.models import Project, ProvenanceRecord, Task
from bioa.execution.service import execute_and_record
from bioa.results import AnalysisResult, ArtifactRecord, ArtifactStore, ArtifactType
from bioa.skills.contract import load_contract

OK_R = """
run_dummy <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(gene = c("A", "B"), logFC = c(1.5, -1.2),
                       pvalue = c(0.001, 0.02), padj = c(0.01, 0.04)),
            file.path(output_dir, "DE_result.csv"), row.names = FALSE)
  jsonlite::write_json(list(method = "limma", contrast = "treated_vs_control",
                            expression_type = "counts", inference_type = "confirmatory",
                            n_tested = 2, n_significant = 2, n_up = 1, n_down = 1),
                       file.path(output_dir, "de_summary.json"), auto_unbox = TRUE)
  list(ok = TRUE)
}
"""


def _make_skill(tmp_path: Path):
    d = tmp_path / "dummy_skill"
    (d / "lib").mkdir(parents=True)
    (d / "skill.md").write_text(
        """---
name: dummy_skill
version: 1.2.0
language: r
description: test skill for results phase
triggers: [dummy]
entrypoint:
  file: lib/analysis.R
  call: run_dummy
inputs:
  required: [counts, group]
  properties:
    counts: {type: file, format: profile:counts_matrix}
    group: {type: file, format: profile:sample_metadata}
params:
  required: [contrast]
  properties:
    contrast: {type: string}
    method: {type: string, default: limma}
    expression_type: {type: string, default: counts}
    padj_cutoff: {type: number, default: 0.05}
    lfc_cutoff: {type: number, default: 1.0}
outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {columns: [gene, logFC, pvalue, padj]}
  - artifact: de_summary
    kind: report
    path: outputs/de_summary.json
    schema: {required_keys: [method, contrast]}
---
# dummy
""",
        encoding="utf-8",
    )
    (d / "lib" / "analysis.R").write_text(OK_R, encoding="utf-8")
    return load_contract(d)


def _new_session_and_task():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add_all([Project(id="proj-1", name="p"), Task(id="task-1", project_id="proj-1", title="de")])
    db.commit()
    return db, db.get(Task, "task-1")


def _inputs(tmp_path: Path) -> tuple[Path, Path]:
    counts = tmp_path / "counts.csv"
    counts.write_text("gene,T1,T2,T3,C1,C2,C3\nA,100,120,110,20,25,22\nB,10,12,9,80,90,85\n",
                      encoding="utf-8")
    group = tmp_path / "group.csv"
    group.write_text("sample,group\nT1,treated\nT2,treated\nT3,treated\nC1,control\nC2,control\nC3,control\n",
                     encoding="utf-8")
    return counts, group


def test_artifact_store_roundtrip_lineage_and_checksum(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    f1 = tmp_path / "a.csv"
    f1.write_text("x,y\n1,2\n", encoding="utf-8")
    res1 = AnalysisResult(project_id="p", skill_name="s1", skill_version="1.0", status="SUCCESS",
                          dataset_id="ds-1")
    art1 = ArtifactRecord.from_file("table", f1)
    res1.artifacts = [art1]
    store.save_result(res1)
    res2 = AnalysisResult(project_id="p", skill_name="s2", skill_version="1.0", status="SUCCESS",
                          upstream_result_ids=[res1.result_id], dataset_id="ds-1")
    store.save_result(res2)
    loaded = store.load_result(res1.result_id)
    assert loaded.skill_name == "s1"
    assert loaded.artifact("table").artifact_type == ArtifactType.TABLE
    assert store.get_artifact(art1.artifact_id).file_path == str(f1)
    assert store.lineage(res2.result_id) == [res2.result_id, res1.result_id]
    assert store.list_results(skill_name="s1")[0]["result_id"] == res1.result_id
    assert store.verify_artifacts(res1.result_id)[art1.artifact_id] is True
    f1.write_text("changed", encoding="utf-8")
    assert store.verify_artifacts(res1.result_id)[art1.artifact_id] is False


def test_execute_and_record_produces_analysis_result_qc_and_dataset_spec(tmp_path):
    db, task = _new_session_and_task()
    try:
        contract = _make_skill(tmp_path)
        counts, group = _inputs(tmp_path)
        outcome = execute_and_record(
            db, task, contract, {"counts": counts, "group": group},
            {"contrast": "treated_vs_control", "method": "limma", "expression_type": "counts"},
            tmp_path / "data",
            upstream_result_ids=["res-upstream"],
            llm_provider="test-provider", llm_model="test-model",
        )
        assert outcome.result.ok is True, outcome.result.stderr
        assert outcome.result_id
        result = outcome.analysis_result
        assert isinstance(result, AnalysisResult)
        assert result.skill_name == "dummy_skill"
        assert result.skill_version == "1.2.0"
        assert result.status == "SUCCESS"
        assert result.dataset_id == outcome.dataset_id and result.dataset_id.startswith("ds-")
        assert result.upstream_result_ids == ["res-upstream"]
        assert result.summary["n_significant"] == 2
        assert len(result.artifacts) == 2
        types = {a.name: a.artifact_type for a in result.artifacts}
        assert types["de_result"] == ArtifactType.TABLE
        assert types["de_summary"] == ArtifactType.REPORT
        for art in result.artifacts:
            assert Path(art.file_path).is_file()
            assert art.checksum
            assert art.parent_result_id == result.result_id
            assert art.created_at
        assert result.outputs["de_result"] == "outputs/DE_result.csv"
        prov = result.provenance
        for key in ("input_hashes", "skill_version", "parameters", "software",
                    "llm", "upstream_result_ids", "output_hashes", "random_seed",
                    "contract_sha256", "dataset_id"):
            assert key in prov
        assert prov["llm"]["provider"] == "test-provider"
        assert prov["llm"]["model"] == "test-model"
        assert prov["software"]["python"]
        assert prov["input_hashes"]["counts"]
        assert prov["output_hashes"]["de_result"]
        assert "input_qc" in result.validation
        assert "output_qc" in result.validation
        assert result.validation["output_qc"]["ok"] is True
        assert result.validation["input_qc"]["ok"] is True
        # dataset spec written in run workspace
        assert (Path(outcome.run_workspace) / "dataset_spec.json").is_file()
        # store persisted and loadable
        store = ArtifactStore(tmp_path / "data" / "workspaces" / "proj-1")
        stored = store.load_result(result.result_id)
        assert stored.skill_name == "dummy_skill"
        assert all(store.verify_artifacts(result.result_id).values())
        # provenance record carries result id and dataset id
        record = db.query(ProvenanceRecord).one()
        assert record.payload_json["result_id"] == result.result_id
        assert record.payload_json["dataset_id"] == result.dataset_id
    finally:
        db.close()
