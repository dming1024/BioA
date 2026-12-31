"""Phase 5 Step 3 regression tests: unified SkillExecutor execution state.

Covers lifecycle provenance persistence, deterministic contract
preconditions/scientific-constraint blockers preventing R execution,
SkillResult status propagation to Task/AnalysisResult/handoff, canonical
artifact/result/manifest identity and checksums, replay lineage, workflow
execution through the shared executor, and rerender lineage preservation.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import bioa.db.models  # noqa: F401
from bioa.core.config import Settings
from bioa.db.base import Base
from bioa.db.models import Artifact as ArtifactRow, Project, ProvenanceRecord, Task
from bioa.execution.service import execute_and_record
from bioa.execution.workspace import TaskWorkspace
from bioa.results import ArtifactStore
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.base import (
    SkillResult,
    SkillStatus,
    check_scientific_constraints,
    evaluate_preconditions,
)
from bioa.skills.contract import load_contract, validate_params
from bioa.skills.executor import SkillExecutor
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _settings(tmp_path: Path, *, skills_dir: Path | None = None) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        skills_dir=str(skills_dir or SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
        output_mode="project",
    )


def _write_counts(path: Path, samples: list[str], n_genes: int = 12) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, n_genes + 1):
            w.writerow([f"g{i:02d}", *[str(120 + i * 5 + j * 3) for j in range(len(samples))]])


def _write_group(path: Path, rows: list[tuple[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for row in rows:
            w.writerow(list(row))


def _make_dummy_de_skill(
    root: Path,
    *,
    invalid_fdr: bool = False,
    with_handoff: bool = False,
    marker: Path | None = None,
) -> Path:
    d = root / "differential_expression"
    (d / "lib").mkdir(parents=True, exist_ok=True)
    handoff = ""
    if with_handoff:
        handoff = """handoff:
  - skill: dummy_downstream
    when_outputs: [de_result]
    inputs:
      de_result: de_result
"""
    marker_line = ""
    if marker is not None:
        marker_line = f'  file.create({json.dumps(str(marker))})\n'
    (d / "skill.md").write_text(
        f"""---
name: differential_expression
version: 0.2.0
language: r
description: Dummy DE for Step 3 execution tests
triggers: [差异, differential, 比较, 对比, 火山图]
entrypoint: {{file: lib/analysis.R, call: run_de}}
inputs:
  required: [counts, group]
  properties:
    counts: {{type: file, format: profile:counts_matrix}}
    group: {{type: file, format: profile:sample_group_table}}
params:
  required: [contrast]
  properties:
    contrast: {{type: string, pattern: '^.+_vs_.+$'}}
    method: {{type: string, enum: [auto, deseq2, edger, limma], default: limma}}
    expression_type: {{type: string, enum: [counts, tpm, fpkm, logcpm, other], default: counts}}
    inference_type: {{type: string, enum: [confirmatory, exploratory], default: confirmatory}}
    padj_cutoff: {{type: number, default: 0.05}}
    lfc_cutoff: {{type: number, default: 1.0}}
    style: {{type: object, default: {{}}, properties: {{theme: {{type: string, default: classic}}, font_size: {{type: integer, default: 15}}}}}}
    highlight_genes: {{type: string, default: ""}}
    contrasts: {{type: array, default: []}}
    duplicate_gene_policy: {{type: string, default: error}}
    batch_column: {{type: string, default: ""}}
    subject_column: {{type: string, default: ""}}
outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema: {{columns: [gene, logFC, pvalue, padj]}}
  - artifact: de_summary
    kind: report
    path: outputs/de_summary.json
    schema: {{required_keys: [method, contrast]}}
  - artifact: volcano
    kind: figure
    path: outputs/volcano.png
    schema: {{}}
{handoff}scientific_constraints:
  - "dummy declared constraint for provenance"
environment: {{profile: bioa-base, auto_create: false}}
dependencies: {{r_packages: []}}
validation: {{}}
---
# dummy
""",
        encoding="utf-8",
    )
    padj = "1.5" if invalid_fdr else "0.01"
    rows = "\n".join(
        [
            f'    write.csv(data.frame(gene = c("g01", "g02", "g03"),',
            f'                         logFC = c(2, -2, 0.1),',
            f'                         pvalue = c(0.001, 0.002, 0.5),',
            f'                         padj = c({padj}, 0.02, 0.9)),',
            '              file.path(output_dir, "DE_result.csv"), row.names = FALSE)',
        ]
    )
    (d / "lib" / "analysis.R").write_text(
        f"""bioa_finalize_outputs <- function(output_dir, params, res) invisible(NULL)
run_de <- function(inputs, params, output_dir) {{
{marker_line}  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
{rows}
  expr <- params$expression_type; if (is.null(expr) || !nzchar(expr)) expr <- "counts"
  method <- params$method; if (is.null(method) || !nzchar(method) || method == "auto") method <- "limma"
  summary <- list(method = method, requested_method = method,
                  contrast = params$contrast, expression_type = expr,
                  inference_type = if (expr == "counts") "confirmatory" else "exploratory",
                  treatment = "treated", control = "control",
                  n_tested = 3L, n_significant = 2L, n_up = 1L, n_down = 1L,
                  warnings = list(), software = list(r_version = "4"))
  jsonlite::write_json(summary, file.path(output_dir, "de_summary.json"), auto_unbox = TRUE)
  writeLines("<svg xmlns='http://www.w3.org/2000/svg'></svg>", file.path(output_dir, "volcano.png"))
  list(ok = TRUE)
}}
""",
        encoding="utf-8",
    )
    if with_handoff:
        _make_dummy_downstream_skill(root)
    return d


def _make_dummy_downstream_skill(root: Path) -> Path:
    d = root / "dummy_downstream"
    (d / "lib").mkdir(parents=True, exist_ok=True)
    (d / "skill.md").write_text(
        """---
name: dummy_downstream
version: 0.1.0
language: r
description: Dummy downstream consumer
triggers: [下游]
entrypoint: {file: lib/analysis.R, call: run_down}
inputs:
  required: [de_result]
  properties:
    de_result: {type: file, format: profile:de_result_table}
params:
  required: []
  properties: {}
outputs:
  - artifact: downstream_table
    kind: table
    path: outputs/downstream.csv
environment: {profile: bioa-base, auto_create: false}
dependencies: {r_packages: []}
validation: {}
---
# dummy downstream
""",
        encoding="utf-8",
    )
    (d / "lib" / "analysis.R").write_text(
        """run_down <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(x = 1), file.path(output_dir, "downstream.csv"), row.names = FALSE)
  list(ok = TRUE)
}
""",
        encoding="utf-8",
    )
    return d


def _prepare_dummy_project(tmp_path: Path, *, invalid_fdr: bool = False,
                           with_handoff: bool = False, marker: Path | None = None):
    skills = tmp_path / "skills"
    _make_dummy_de_skill(
        skills, invalid_fdr=invalid_fdr, with_handoff=with_handoff, marker=marker
    )
    settings = _settings(tmp_path, skills_dir=skills)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_counts(data_dir / "counts.csv", ["S1", "S2", "S3", "S4"])
    _write_group(
        data_dir / "group.csv",
        [("S1", "control"), ("S2", "control"), ("S3", "treated"), ("S4", "treated")],
    )
    project = create_project("p", str(data_dir))
    return settings, data_dir, project


def _new_db_task(project_id: str = "proj-s3", task_id: str = "task-s3"):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add_all(
        [Project(id=project_id, name="p"), Task(id=task_id, project_id=project_id, title="t")]
    )
    db.commit()
    return db, db.get(Task, task_id)


# ---------------------------------------------------------------------------
# Built-in contracts declare real preconditions / scientific constraints
# ---------------------------------------------------------------------------

def test_builtin_contracts_declare_real_preconditions_and_constraints():
    reg = discover(SKILLS_DIR)
    expected_constrained = [
        "differential_expression",
        "batch_correction",
        "gsea_prerank",
        "survival_analysis",
        "enrichment_analysis",
        "explore_data",
        "normalize_expression",
        "visualize_de",
    ]
    for name in expected_constrained:
        contract = reg.get(name)
        assert contract.scientific_constraints, f"{name} must declare scientific_constraints"
    assert reg.get("differential_expression").preconditions.get("require_valid_contrast") is True
    batch = reg.get("batch_correction").preconditions
    assert batch.get("min_samples", 0) >= 2 and batch.get("min_rows", 0) >= 2

    de = reg.get("differential_expression")
    # Resolved (confirmatory default) non-count + count-based method is a blocker.
    blockers, warnings = check_scientific_constraints(
        de,
        params={
            "contrast": "treated_vs_control",
            "method": "deseq2",
            "expression_type": "tpm",
            "inference_type": "confirmatory",
        },
        inputs={},
    )
    assert any("exploratory" in b.lower() or "覆盖" in b for b in blockers)
    # Explicit exploratory override downgrades to a documented warning.
    blockers2, warnings2 = check_scientific_constraints(
        de,
        params={
            "contrast": "treated_vs_control",
            "method": "deseq2",
            "expression_type": "tpm",
            "inference_type": "exploratory",
        },
        inputs={},
    )
    assert blockers2 == []
    assert any("探索性" in w for w in warnings2)
    # Invalid contrast / contrast list entries block deterministically.
    b3, _ = check_scientific_constraints(
        de,
        params={"contrast": "bad", "method": "limma", "expression_type": "counts",
                "inference_type": "confirmatory"},
        inputs={},
    )
    assert any("A_vs_B" in b for b in b3)
    b4, _ = check_scientific_constraints(
        de,
        params={"contrast": "a_vs_b", "contrasts": ["a_vs_b", "broken"],
                "method": "limma", "expression_type": "counts",
                "inference_type": "confirmatory"},
        inputs={},
    )
    assert any("A_vs_B" in b for b in b4)

    # Preconditions are enforced (not documentation-only).
    b5, _ = evaluate_preconditions(de, declared_inputs={}, params={"contrast": "bad"})
    assert any("require_valid_contrast" in b for b in b5)
    b6, _ = evaluate_preconditions(de, declared_inputs={}, params={"contrast": "a_vs_b"})
    assert b6 == []


def test_precondition_min_rows_and_min_samples_enforced(tmp_path):
    d = tmp_path / "dummy_pre"
    (d / "lib").mkdir(parents=True)
    (d / "skill.md").write_text(
        """---
name: dummy_pre
version: 0.1.0
language: r
description: precondition test
triggers: [x]
entrypoint: {file: lib/analysis.R, call: run_x}
inputs:
  required: [group]
  properties:
    group: {type: file, format: profile:sample_group_table}
params:
  required: []
  properties: {}
outputs:
  - artifact: out
    kind: table
    path: outputs/out.csv
preconditions:
  min_samples: 4
  min_rows: 2
---
# x
""",
        encoding="utf-8",
    )
    (d / "lib" / "analysis.R").write_text(
        """run_x <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(a = 1), file.path(output_dir, "out.csv"), row.names = FALSE)
  list(ok = TRUE)
}
""",
        encoding="utf-8",
    )
    contract = load_contract(d)
    group = tmp_path / "group.csv"
    _write_group(group, [("S1", "a"), ("S2", "b")])
    b, _ = evaluate_preconditions(contract, declared_inputs={"group": group}, params={})
    assert any("min_samples" in x for x in b)
    b2, _ = evaluate_preconditions(contract, declared_inputs={}, params={})
    assert b2 == []


# ---------------------------------------------------------------------------
# SkillExecutor preflight blockers prevent R execution
# ---------------------------------------------------------------------------

def test_executor_constraint_blocker_prevents_r_execution(tmp_path, monkeypatch):
    skills = tmp_path / "skills"
    marker = tmp_path / "R_WAS_RUN"
    _make_dummy_de_skill(skills, marker=marker)
    contract = discover(skills).get("differential_expression")
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    _write_counts(counts, ["S1", "S2", "S3", "S4"])
    _write_group(group, [("S1", "control"), ("S2", "control"), ("S3", "treated"), ("S4", "treated")])
    ws = TaskWorkspace.create(tmp_path / "ws_block", "p", "block")

    calls = []
    import bioa.execution.runner as runner_mod

    real_run_skill = runner_mod.run_skill

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real_run_skill(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "run_skill", spy)

    result = SkillExecutor().run(
        contract,
        inputs={"counts": counts, "group": group},
        params={
            "contrast": "treated_vs_control",
            "method": "deseq2",
            "expression_type": "tpm",
            "inference_type": "confirmatory",
        },
        workspace=ws,
    )
    assert result.status == SkillStatus.FAILED
    stages = [t["stage"] for t in result.lifecycle]
    assert "RUNNING" not in stages and stages[-1] == "FAILED"
    assert result.constraint_verdict["blockers"]
    assert not calls, "R runner must not be invoked when a constraint blocks"
    assert not marker.exists(), "R entrypoint must not execute for blocked inputs"

    # Explicit exploratory override is allowed to run and records warnings.
    result2 = SkillExecutor().run(
        contract,
        inputs={"counts": counts, "group": group},
        params={
            "contrast": "treated_vs_control",
            "method": "deseq2",
            "expression_type": "tpm",
            "inference_type": "exploratory",
        },
        workspace=TaskWorkspace.create(tmp_path / "ws_expl", "p", "expl"),
    )
    assert result2.status == SkillStatus.SUCCESS, result2.errors
    assert marker.exists()
    assert any("探索性" in w for w in result2.warnings)
    assert result2.constraint_verdict["blockers"] == []


def test_executor_precondition_blocker_prevents_r_execution(tmp_path, monkeypatch):
    d = tmp_path / "skills" / "dummy_pre"
    (d / "lib").mkdir(parents=True)
    marker = tmp_path / "R_WAS_RUN"
    (d / "skill.md").write_text(
        f"""---
name: dummy_pre
version: 0.1.0
language: r
description: precondition block
triggers: [x]
entrypoint: {{file: lib/analysis.R, call: run_x}}
inputs:
  required: [group]
  properties:
    group: {{type: file, format: profile:sample_group_table}}
params:
  required: []
  properties: {{}}
outputs:
  - artifact: out
    kind: table
    path: outputs/out.csv
preconditions:
  min_rows: 10
---
# x
""",
        encoding="utf-8",
    )
    (d / "lib" / "analysis.R").write_text(
        f"""run_x <- function(inputs, params, output_dir) {{
  file.create({json.dumps(str(marker))})
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(a = 1), file.path(output_dir, "out.csv"), row.names = FALSE)
  list(ok = TRUE)
}}
""",
        encoding="utf-8",
    )
    contract = load_contract(d)
    group = tmp_path / "group.csv"
    _write_group(group, [("S1", "a"), ("S2", "b")])
    calls = []
    import bioa.execution.runner as runner_mod

    monkeypatch.setattr(runner_mod, "run_skill", lambda *a, **k: calls.append(1))
    result = SkillExecutor().run(
        contract,
        inputs={"group": group},
        params={},
        workspace=TaskWorkspace.create(tmp_path / "ws", "p", "t"),
    )
    assert result.status == SkillStatus.FAILED
    assert any("min_rows" in e for e in result.errors)
    assert "RUNNING" not in [t["stage"] for t in result.lifecycle]
    assert not calls and not marker.exists()


# ---------------------------------------------------------------------------
# Chat path lifecycle provenance + canonical IDs
# ---------------------------------------------------------------------------

def test_chat_execution_lifecycle_provenance_and_canonical_lineage(tmp_path):
    settings, _data_dir, project = _prepare_dummy_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    result_id = turn.execution["result_id"]
    assert turn.execution["lifecycle"]
    stages = [t["stage"] for t in turn.execution["lifecycle"]]
    assert stages == [
        "DISCOVERED", "REGISTERED", "CONTRACT_VALIDATED", "INPUT_VALIDATED",
        "READY", "RUNNING", "OUTPUT_VALIDATION", "COMPLETED",
    ]
    assert turn.execution["skill_status"] == "SUCCESS"
    assert turn.execution["constraint_verdict"]["declared_constraints"]

    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    stored = store.load_result(result_id)
    assert stored.status == "SUCCESS"
    prov = stored.provenance
    assert prov["lifecycle"] == turn.execution["lifecycle"]
    assert prov["result_id"] == stored.result_id
    assert prov["constraint_verdict"]["declared_constraints"]
    assert prov["qc_decision"]["status"] == "SUCCESS"
    assert prov["status"] == "SUCCESS"
    assert stored.validation["lifecycle"] == turn.execution["lifecycle"]
    assert stored.validation["constraints"]["declared_constraints"]

    # One canonical artifact identity across DB row, AnalysisResult and manifest.
    manifest = json.loads(Path(prov["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["result_id"] == stored.result_id
    assert manifest["result_ids"] == [stored.result_id]
    assert manifest["lifecycle"] == turn.execution["lifecycle"]
    assert manifest["dataset_id"] == stored.dataset_id
    assert manifest["qc_decision"]["status"] == "SUCCESS"
    result_ids = [a.artifact_id for a in stored.artifacts]
    assert manifest["artifact_ids"] == result_ids
    assert prov["artifact_ids"] == result_ids
    assert len(set(result_ids)) == len(result_ids)

    with __import__("bioa.db.base", fromlist=["SessionLocal"]).SessionLocal() as db:
        rows = {
            row.id: row
            for row in db.execute(select(ArtifactRow).where(ArtifactRow.task_id == stored.task_id)).scalars()
        }
        assert set(rows) == set(result_ids)
        for rec in stored.artifacts:
            db_row = rows[rec.artifact_id]
            assert db_row.sha256 == rec.checksum
            assert db_row.path == rec.file_path
            assert db_row.meta_json["result_id"] == stored.result_id
            assert db_row.meta_json["lifecycle_stages"] == stages
            manifest_art = next(
                a for a in manifest["artifacts"]
                if a["artifact_id"] == rec.artifact_id
            )
            assert manifest_art["sha256"] == rec.checksum
            assert manifest_art["promoted_path"] == rec.file_path
        records = list(
            db.execute(
                select(ProvenanceRecord).where(
                    ProvenanceRecord.task_id == stored.task_id,
                    ProvenanceRecord.record_type == "skill_run",
                )
            ).scalars()
        )
        assert records
        payload = records[-1].payload_json
        assert [t["stage"] for t in payload["lifecycle"]] == stages
        assert payload["constraint_verdict"]["declared_constraints"]
        assert payload["artifact_ids"] == result_ids
        assert payload["result_id"] == stored.result_id
        assert payload["manifest_path"] == prov["manifest_path"]


# ---------------------------------------------------------------------------
# SkillResult status drives Task / AnalysisResult / handoff
# ---------------------------------------------------------------------------

def test_skill_result_invalid_status_drives_task_and_blocks_handoff(tmp_path, monkeypatch):
    settings, _data_dir, project = _prepare_dummy_project(tmp_path, with_handoff=True)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant

    import bioa.execution.service as service_mod
    import bioa.agent.project_chat as pc_mod

    handoff_calls = []
    monkeypatch.setattr(
        pc_mod,
        "_prepare_skill_handoffs",
        lambda *a, **k: handoff_calls.append(1) or None,
    )
    contract = discover(settings.skills_dir).get("differential_expression")
    real_executor = SkillExecutor()

    class InvalidResultExecutor:
        def run(self, *_args, **kwargs):
            contract_local = _args[0] if _args else kwargs.get("contract")
            ws = kwargs["workspace"]
            ws_root = Path(getattr(ws, "root", ws))
            out_dir = Path(getattr(ws, "outputs", ws_root / "outputs"))
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "DE_result.csv").write_text(
                "gene,logFC,pvalue,padj\ng01,2,0.001,0.01\ng02,-2,0.002,0.02\n",
                encoding="utf-8",
            )
            (out_dir / "volcano.png").write_text(
                "<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8"
            )
            (out_dir / "de_summary.json").write_text(
                json.dumps({
                    "method": "limma", "contrast": "treated_vs_control",
                    "expression_type": "counts", "inference_type": "confirmatory",
                    "treatment": "treated", "control": "control",
                    "n_tested": 3, "n_significant": 2, "n_up": 1, "n_down": 1,
                }),
                encoding="utf-8",
            )
            input_hashes = {
                key: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                for key, path in kwargs["inputs"].items()
            }
            inputs_rel = {
                key: f"inputs/{key}{Path(path).suffix}"
                for key, path in kwargs["inputs"].items()
            }
            lifecycle = [
                {"stage": s, "at": "2026-01-01T00:00:00+00:00"}
                for s in (
                    "DISCOVERED", "REGISTERED", "CONTRACT_VALIDATED",
                    "INPUT_VALIDATED", "READY", "RUNNING",
                    "OUTPUT_VALIDATION", "FAILED",
                )
            ]
            artifacts = []
            for name, kind, rel in (
                ("de_result", "table", "outputs/DE_result.csv"),
                ("de_summary", "report", "outputs/de_summary.json"),
                ("volcano", "figure", "outputs/volcano.png"),
            ):
                p = ws_root / rel
                artifacts.append({
                    "artifact": name, "kind": kind, "path": rel,
                    "size_bytes": p.stat().st_size,
                    "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                })
            return SkillResult(
                status=SkillStatus.INVALID_RESULT,
                skill_name=getattr(contract_local, "name", "differential_expression"),
                skill_version=getattr(contract_local, "version", "0.2.0"),
                errors=["simulated post-run contract validation failure"],
                params=validate_params(contract, kwargs.get("params") or {}),
                resolved_inputs=inputs_rel,
                input_hashes=input_hashes,
                exit_code=0,
                run_workspace=str(ws_root),
                artifacts=artifacts,
                lifecycle=lifecycle,
                provenance={"lifecycle": lifecycle, "constraint_verdict": {}},
                constraint_verdict={"blockers": [], "warnings": [], "declared_constraints": []},
            )

    monkeypatch.setattr(service_mod, "SkillExecutor", lambda: InvalidResultExecutor())
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "failed", turn.assistant
    assert "INVALID_RESULT" in turn.assistant
    assert not handoff_calls, "INVALID_RESULT must not trigger downstream handoff"
    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    results = store.list_results(skill_name="differential_expression")
    assert results
    loaded = store.load_result(results[-1]["result_id"])
    assert loaded.status == "INVALID_RESULT"
    assert loaded.validation["skill_status"] == "INVALID_RESULT"


def test_output_qc_failure_propagates_and_blocks_handoff(tmp_path, monkeypatch):
    settings, _data_dir, project = _prepare_dummy_project(tmp_path, invalid_fdr=True, with_handoff=True)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    import bioa.agent.project_chat as pc_mod

    handoff_calls = []
    monkeypatch.setattr(
        pc_mod, "_prepare_skill_handoffs", lambda *a, **k: handoff_calls.append(1) or None
    )
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "failed", turn.assistant
    assert "科学 QC" in turn.assistant or "INVALID" in turn.assistant
    assert not handoff_calls
    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    results = store.list_results(skill_name="differential_expression")
    assert results
    loaded = store.load_result(results[-1]["result_id"])
    assert loaded.status == "INVALID_RESULT"
    assert loaded.validation["qc_decision"]["output_qc_ok"] is False


# ---------------------------------------------------------------------------
# Workflow execution goes through the shared executor
# ---------------------------------------------------------------------------

def test_workflow_steps_execute_through_shared_executor_with_lineage(tmp_path, monkeypatch):
    settings, _data_dir, project = _prepare_dummy_project(tmp_path)
    settings_dir = Path(settings.skills_dir)
    _make_dummy_downstream_skill(settings_dir)
    registry = discover(settings_dir)

    import bioa.execution.service as service_mod
    import bioa.agent.project_chat as pc_mod
    from bioa.core.workflow import build_workflow_plan
    from bioa.db import base as db_base

    calls = []
    real_executor_cls = service_mod.SkillExecutor

    class CountingExecutor(real_executor_cls):
        def run(self, contract, **kwargs):
            calls.append(contract.name)
            return super().run(contract, **kwargs)

    monkeypatch.setattr(service_mod, "SkillExecutor", CountingExecutor)
    data_dir = tmp_path / "project_data"
    plan = build_workflow_plan(
        "dummy workflow",
        [
            {
                "step_id": "de",
                "skill": "differential_expression",
                "inputs": {
                    "counts": str(data_dir / "counts.csv"),
                    "group": str(data_dir / "group.csv"),
                },
                "parameters": {"contrast": "treated_vs_control", "method": "limma"},
            },
            {
                "step_id": "down",
                "skill": "dummy_downstream",
                "depends_on": ["de"],
                "inputs": {"de_result": "@de:de_result"},
                "parameters": {},
            },
        ],
    )
    with db_base.SessionLocal() as db:
        db_project = db.get(Project, project.id)
        task = Task(
            project_id=project.id,
            title="workflow",
            analysis_type="workflow",
            state="executing",
        )
        db.add(task)
        db.commit()
        outcome = pc_mod._execute_workflow_plan(
            db,
            project=db_project,
            task=task,
            plan=plan,
            registry=registry,
            settings=settings,
            user_msg=None,
            output_root=tmp_path / "project_data" / "BioA_results",
            resume=False,
        )
        assert outcome.state == "completed", outcome.assistant
        assert calls == ["differential_expression", "dummy_downstream"]
        wf_rows = [
            r for r in db.execute(
                select(ProvenanceRecord).where(
                    ProvenanceRecord.task_id == task.id,
                    ProvenanceRecord.record_type == "workflow_run",
                )
            ).scalars()
        ]
        assert wf_rows
        wf_payload = wf_rows[-1].payload_json
        assert wf_payload["status"] == "succeeded"
        assert len(wf_payload["result_ids"]) == 2
        step_rows = [
            r for r in db.execute(
                select(ProvenanceRecord).where(
                    ProvenanceRecord.task_id == task.id,
                    ProvenanceRecord.record_type == "skill_run",
                )
            ).scalars()
        ]
        assert len(step_rows) >= 2
        for row in step_rows:
            stages = [t["stage"] for t in row.payload_json["lifecycle"]]
            assert "RUNNING" in stages
            assert row.payload_json["result_id"]
            assert row.payload_json["manifest_path"]
        store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
        for rid in wf_payload["result_ids"]:
            loaded = store.load_result(rid)
            assert loaded.provenance["lifecycle"]
            if loaded.upstream_result_ids:
                assert loaded.upstream_result_ids[0] != rid
                assert loaded.provenance["upstream_result_ids"] == loaded.upstream_result_ids


# ---------------------------------------------------------------------------
# Replay + rerender lineage
# ---------------------------------------------------------------------------

def test_replay_preserves_lifecycle_lineage_and_hashes(tmp_path):
    settings, _data_dir, project = _prepare_dummy_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    source_run_id = turn.execution["run_id"]
    from bioa.execution.replay import replay_run

    report = replay_run(source_run_id, settings)
    assert report["ok"] is True
    assert report["artifact_hashes_match"] is True, report["mismatched_artifacts"]
    replay_result_id = report.get("replay_result_id")
    if replay_result_id is None:
        store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
        replay_result_id = store.load_result_by_run(report["replay_run_id"]).result_id
    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    replayed = store.load_result(replay_result_id)
    assert replayed.status == "SUCCESS"
    assert replayed.provenance["lifecycle"]
    assert replayed.provenance["artifact_ids"] == [
        a.artifact_id for a in replayed.artifacts
    ]
    assert replayed.run_id == report["replay_run_id"]


def test_rerender_preserves_result_run_and_artifact_lineage(tmp_path):
    settings, _data_dir, project = _prepare_dummy_project(tmp_path)
    turn = send_message(project.id, content="比较 treated 和 control 做差异分析", settings=settings)
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    result_id = turn.execution["result_id"]
    run_id = turn.execution["run_id"]
    store = ArtifactStore(tmp_path / "data" / "workspaces" / project.id)
    result_path = store.results_dir / f"{result_id}.json"
    before_bytes = result_path.read_bytes()
    before = store.load_result(result_id)
    old_volcano = next(a for a in before.artifacts if a.name == "volcano")

    from bioa.db import base as db_base
    from bioa.presentation.rerender import apply_presentation_update

    with db_base.SessionLocal() as db:
        db_project = db.get(Project, project.id)
        task = Task(project_id=project.id, title="style", analysis_type="differential_expression")
        db.add(task)
        db.commit()
        task_id = task.id
        update = apply_presentation_update(
            db,
            project=db_project,
            task=task,
            skill="differential_expression",
            param_overrides={"style": {"theme": "nature"}},
            settings=settings,
        )
        db.commit()
        assert update.ok, update.reason
        assert update.result_id == result_id
        assert update.run_id == run_id
        assert update.analysis_rerun is False

    # AnalysisResult is immutable: stored bytes and scientific fields unchanged.
    assert result_path.read_bytes() == before_bytes
    after = store.load_result(result_id)
    assert after.result_id == result_id and after.run_id == run_id
    assert after.model_dump() == before.model_dump()
    stored_volcano = next(a for a in after.artifacts if a.name == "volcano")
    assert stored_volcano.artifact_id == old_volcano.artifact_id
    assert stored_volcano.checksum == old_volcano.checksum
    assert "presentation_updates" not in (after.provenance or {})

    # The rerendered figure is returned and recorded separately with lineage.
    new_volcano = next(
        item for item in update.artifacts
        if item.get("artifact") == "volcano" and item.get("artifact_id") != old_volcano.artifact_id
    )
    assert new_volcano["artifact_id"] != old_volcano.artifact_id
    assert new_volcano["source_result_id"] == result_id
    assert new_volcano["source_run_id"] == run_id
    assert new_volcano["previous_artifact_id"] == old_volcano.artifact_id
    assert new_volcano["analysis_rerun"] is False
    assert new_volcano["rerender_version"] == 1
    assert new_volcano["lineage"]["previous_artifact_id"] == old_volcano.artifact_id

    with db_base.SessionLocal() as db:
        art_row = db.get(ArtifactRow, new_volcano["artifact_id"])
        assert art_row is not None
        assert art_row.meta_json["source_result_id"] == result_id
        assert art_row.meta_json["source_run_id"] == run_id
        assert art_row.meta_json["previous_artifact_id"] == old_volcano.artifact_id
        assert art_row.meta_json["analysis_rerun"] is False
        assert art_row.meta_json["rerender_version"] == 1
        updates = db.query(ProvenanceRecord).filter_by(
            task_id=task_id, record_type="presentation_update"
        ).all()
        assert updates
        last = updates[-1].payload_json
        assert last["source_result_id"] == result_id
        assert last["source_run_id"] == run_id
        assert last["analysis_rerun"] is False
        assert last["lineage"] and last["lineage"][0]["previous_artifact_id"] == old_volcano.artifact_id
