"""Tests for Phase 2: skill contract extensions & execution lifecycle."""

from __future__ import annotations

from pathlib import Path

import pytest

from bioa.execution.workspace import TaskWorkspace
from bioa.skills.base import (
    LifecycleStage,
    SkillContext,
    SkillStatus,
    check_scientific_constraints,
    validate_contract,
)
from bioa.skills.contract import load_contract
from bioa.skills.executor import SkillExecutor
from bioa.skills.registry import discover

SKILL_DIR = Path(__file__).resolve().parents[1] / "skills"


def _make_skill(tmp_path: Path, name: str, r_body: str, *, preconditions: str = "",
                constraints: str = "") -> Path:
    d = tmp_path / name
    (d / "lib").mkdir(parents=True)
    extra = ""
    if preconditions:
        extra += f"preconditions:\n{preconditions}\n"
    if constraints:
        extra += f"scientific_constraints:\n{constraints}\n"
    (d / "skill.md").write_text(
        f"""---
name: {name}
version: 1.0.0
language: r
description: test skill
triggers: [test]
entrypoint:
  file: lib/analysis.R
  call: run_dummy
inputs:
  required: [input]
  properties:
    input: {{type: file, format: profile:generic_table}}
params:
  required: []
  properties:
    x: {{type: number, default: 1}}
outputs:
  - artifact: table_out
    kind: table
    path: outputs/out.csv
    schema:
      columns: [a, b]
{extra}---
# dummy
""",
        encoding="utf-8",
    )
    (d / "lib" / "analysis.R").write_text(r_body, encoding="utf-8")
    return d


OK_R = """
run_dummy <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  write.csv(data.frame(a = 1:2, b = 3:4), file.path(output_dir, "out.csv"), row.names = FALSE)
  list(ok = TRUE)
}
"""

FAIL_R = """
run_dummy <- function(inputs, params, output_dir) {
  stop("boom")
}
"""

NO_OUTPUT_R = """
run_dummy <- function(inputs, params, output_dir) {
  list(ok = TRUE)
}
"""


def _workspace(tmp_path: Path) -> TaskWorkspace:
    return TaskWorkspace.create(tmp_path / "ws", "proj", "task", run_id="run1")


def _input(tmp_path: Path) -> Path:
    p = tmp_path / "in.csv"
    p.write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    return p


def test_contract_parses_new_fields_and_all_builtin_skills_validate():
    d = _make_skill(
        Path(__import__("tempfile").mkdtemp()),
        "dummy_skill",
        OK_R,
        preconditions="  min_samples: 2\n  require_valid_contrast: true",
        constraints="  - counts and non-counts use different methods\n  - check replicates",
    )
    contract = load_contract(d)
    assert contract.preconditions == {"min_samples": 2, "require_valid_contrast": True}
    assert len(contract.scientific_constraints) == 2

    registry = discover(SKILL_DIR)
    assert len(registry) == 27
    for name in registry.names():
        assert validate_contract(registry.get(name)) == [], name


def test_executor_success_lifecycle_and_provenance(tmp_path):
    d = _make_skill(
        tmp_path, "dummy_ok", OK_R,
        preconditions="  min_rows: 2",
        constraints="  - example scientific constraint",
    )
    contract = load_contract(d)
    ws = _workspace(tmp_path)
    result = SkillExecutor().run(
        contract,
        inputs={"input": _input(tmp_path)},
        params={"x": 2},
        workspace=ws,
        dataset_id="ds-1",
        upstream_result_ids=["r-up"],
        llm_provider="openai",
        llm_model="test-model",
    )
    assert result.status == SkillStatus.SUCCESS, result.errors
    stages = [t["stage"] for t in result.provenance["lifecycle"]]
    assert stages == [
        "DISCOVERED", "REGISTERED", "CONTRACT_VALIDATED", "INPUT_VALIDATED",
        "READY", "RUNNING", "OUTPUT_VALIDATION", "COMPLETED",
    ]
    assert result.artifacts[0]["artifact"] == "table_out"
    prov = result.provenance
    assert prov["skill_version"] == "1.0.0"
    assert prov["params"] == {"x": 2.0}
    assert prov["input_hashes"]["input"]
    assert prov["output_hashes"]["table_out"]
    assert prov["random_seed"] == 1
    assert prov["dataset_id"] == "ds-1"
    assert prov["upstream_result_ids"] == ["r-up"]
    assert prov["llm_model"] == "test-model"
    assert prov["scientific_constraints"] == ["example scientific constraint"]
    assert prov["contract_sha256"]


def test_executor_failed_execution(tmp_path):
    d = _make_skill(tmp_path, "dummy_fail", FAIL_R)
    contract = load_contract(d)
    result = SkillExecutor().run(
        contract, inputs={"input": _input(tmp_path)}, params={}, workspace=_workspace(tmp_path)
    )
    assert result.status == SkillStatus.FAILED
    assert result.exit_code != 0
    assert any("boom" in e for e in result.errors)
    assert result.provenance["lifecycle"][-1]["stage"] == "FAILED"


def test_executor_invalid_result_when_declared_output_missing(tmp_path):
    d = _make_skill(tmp_path, "dummy_missing", NO_OUTPUT_R)
    contract = load_contract(d)
    result = SkillExecutor().run(
        contract, inputs={"input": _input(tmp_path)}, params={}, workspace=_workspace(tmp_path)
    )
    assert result.status == SkillStatus.INVALID_RESULT
    assert any("missing" in e for e in result.errors)
    assert result.provenance["lifecycle"][-1]["stage"] == "FAILED"


def test_executor_blocks_before_running_on_missing_input_or_precondition(tmp_path):
    d = _make_skill(tmp_path, "dummy_pre", OK_R, preconditions="  min_rows: 10")
    contract = load_contract(d)
    ex = SkillExecutor()
    r1 = ex.run(contract, inputs={"input": tmp_path / "nope.csv"}, params={}, workspace=_workspace(tmp_path))
    assert r1.status == SkillStatus.FAILED
    stages = [t["stage"] for t in r1.provenance["lifecycle"]]
    assert "RUNNING" not in stages and stages[-1] == "FAILED"
    r2 = ex.run(contract, inputs={"input": _input(tmp_path)}, params={}, workspace=_workspace(tmp_path))
    assert r2.status == SkillStatus.FAILED
    assert any("min_rows" in e for e in r2.errors)
    assert "RUNNING" not in [t["stage"] for t in r2.provenance["lifecycle"]]


def test_executor_rejects_invalid_parameters_before_running(tmp_path):
    d = _make_skill(tmp_path, "dummy_param", OK_R)
    contract = load_contract(d)
    result = SkillExecutor().run(
        contract, inputs={"input": _input(tmp_path)}, params={"x": "not-a-number"},
        workspace=_workspace(tmp_path),
    )
    assert result.status == SkillStatus.FAILED
    assert "RUNNING" not in [t["stage"] for t in result.provenance["lifecycle"]]


def test_scientific_constraints_for_differential_expression():
    contract = discover(SKILL_DIR).get("differential_expression")
    blockers, warnings = check_scientific_constraints(
        contract, params={"contrast": "treated_vs_control", "method": "deseq2", "expression_type": "tpm"}, inputs={}
    )
    assert blockers == []
    assert any("探索性" in w for w in warnings)
    blockers2, _ = check_scientific_constraints(
        contract, params={"contrast": "bad", "method": "limma", "expression_type": "counts"}, inputs={}
    )
    assert any("contrast" in b for b in blockers2)
    _, warnings3 = check_scientific_constraints(
        contract, params={"contrast": "a_vs_b", "method": "auto", "expression_type": "counts"}, inputs={}
    )
    assert warnings3 == []
