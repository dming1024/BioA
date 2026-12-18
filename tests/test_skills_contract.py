import json
from pathlib import Path

import pytest

from bioa.skills.contract import (
    SkillContractError,
    load_contract,
    validate_outputs,
    validate_params,
)

SKILL_YAML = """
name: demo_skill
version: 0.1.0
language: r
description: demo
entrypoint:
  file: lib/analysis.R
  call: run_demo
inputs:
  required: [counts]
  properties:
    counts: {type: file}
    group: {type: file}
params:
  required: [contrast]
  properties:
    contrast: {type: string, pattern: '^[A-Za-z0-9_.-]+_vs_[A-Za-z0-9_.-]+$'}
    method: {type: string, enum: [auto, edger, limma], default: auto}
    padj_cutoff: {type: number, default: 0.05}
    min_count: {type: integer, default: 10}
outputs:
  - artifact: de_result
    kind: table
    path: outputs/DE_result.csv
    schema:
      columns: [gene, logFC, pvalue, padj]
      types: {gene: string, logFC: number, pvalue: number, padj: number}
  - artifact: de_summary
    kind: report
    path: outputs/de_summary.json
    schema:
      required_keys: [method, contrast, n_tested]
  - artifact: volcano
    kind: figure
    path: outputs/volcano.png
dependencies:
  r_packages: [edgeR]
validation:
  min_rows: 1
"""


def _make_skill(tmp_path: Path) -> Path:
    skill_dir = tmp_path / "demo_skill"
    (skill_dir / "lib").mkdir(parents=True)
    (skill_dir / "lib" / "analysis.R").write_text("run_demo <- function(...) NULL\n")
    (skill_dir / "skill.yaml").write_text(SKILL_YAML)
    return skill_dir


def test_load_contract_parses_fields(tmp_path):
    skill_dir = _make_skill(tmp_path)
    c = load_contract(skill_dir / "skill.yaml")
    assert c.name == "demo_skill"
    assert c.language == "r"
    assert c.entrypoint.file == "lib/analysis.R"
    assert c.entrypoint.call == "run_demo"
    assert set(c.params) == {"contrast", "method", "padj_cutoff", "min_count"}
    assert c.params["method"].default == "auto"
    assert c.params["contrast"].required is True
    assert c.inputs["counts"].required is True
    assert [o.artifact for o in c.outputs] == ["de_result", "de_summary", "volcano"]


def test_load_contract_rejects_missing_entrypoint_file(tmp_path):
    skill_dir = _make_skill(tmp_path)
    (skill_dir / "lib" / "analysis.R").unlink()
    with pytest.raises(SkillContractError, match="entrypoint file"):
        load_contract(skill_dir / "skill.yaml")


def test_load_contract_rejects_bad_language(tmp_path):
    skill_dir = _make_skill(tmp_path)
    (skill_dir / "skill.yaml").write_text(SKILL_YAML.replace("language: r", "language: julia"))
    with pytest.raises(SkillContractError, match="language"):
        load_contract(skill_dir / "skill.yaml")


def test_load_contract_rejects_output_path_escape(tmp_path):
    skill_dir = _make_skill(tmp_path)
    (skill_dir / "skill.yaml").write_text(
        SKILL_YAML.replace("path: outputs/volcano.png", "path: ../escape.png")
    )
    with pytest.raises(SkillContractError, match="escape|absolute"):
        load_contract(skill_dir / "skill.yaml")


def test_validate_params_applies_defaults(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    resolved = validate_params(c, {"contrast": "treated_vs_control"})
    assert resolved["method"] == "auto"
    assert resolved["padj_cutoff"] == 0.05
    assert resolved["min_count"] == 10
    assert resolved["contrast"] == "treated_vs_control"


def test_validate_params_rejects_missing_required(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    with pytest.raises(SkillContractError, match="contrast"):
        validate_params(c, {})


def test_validate_params_rejects_unknown_key(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    with pytest.raises(SkillContractError, match="unknown"):
        validate_params(c, {"contrast": "a_vs_b", "contast": "a_vs_b"})


def test_validate_params_rejects_bad_enum(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    with pytest.raises(SkillContractError, match="method"):
        validate_params(c, {"contrast": "a_vs_b", "method": "nope"})


def test_validate_params_rejects_pattern_mismatch(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    with pytest.raises(SkillContractError, match="contrast"):
        validate_params(c, {"contrast": "garbage"})


def test_validate_params_rejects_wrong_type(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    with pytest.raises(SkillContractError, match="padj_cutoff"):
        validate_params(c, {"contrast": "a_vs_b", "padj_cutoff": "0.05"})


def _valid_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "outputs").mkdir(parents=True)
    (ws / "outputs" / "DE_result.csv").write_text(
        "gene,logFC,pvalue,padj\ng1,2.5,0.001,0.01\ng2,-3.0,0.002,0.02\n"
    )
    (ws / "outputs" / "de_summary.json").write_text(
        json.dumps({"method": "edger", "contrast": "a_vs_b", "n_tested": 2})
    )
    (ws / "outputs" / "volcano.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    return ws


def test_validate_outputs_returns_artifacts(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    ws = _valid_workspace(tmp_path)
    arts = validate_outputs(c, ws)
    assert {a.artifact for a in arts} == {"de_result", "de_summary", "volcano"}
    assert all(a.size_bytes > 0 and a.sha256 for a in arts)


def test_validate_outputs_reports_missing_file(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    ws = _valid_workspace(tmp_path)
    (ws / "outputs" / "volcano.png").unlink()
    with pytest.raises(SkillContractError, match="volcano"):
        validate_outputs(c, ws)


def test_validate_outputs_reports_missing_column(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    ws = _valid_workspace(tmp_path)
    (ws / "outputs" / "DE_result.csv").write_text("gene,logFC\n g1,2.5\n")
    with pytest.raises(SkillContractError, match="padj"):
        validate_outputs(c, ws)


def test_validate_outputs_reports_non_numeric_column(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    ws = _valid_workspace(tmp_path)
    (ws / "outputs" / "DE_result.csv").write_text(
        "gene,logFC,pvalue,padj\ng1,not-a-number,0.001,0.01\n"
    )
    with pytest.raises(SkillContractError, match="logFC"):
        validate_outputs(c, ws)


def test_validate_outputs_reports_missing_json_key(tmp_path):
    c = load_contract(_make_skill(tmp_path) / "skill.yaml")
    ws = _valid_workspace(tmp_path)
    (ws / "outputs" / "de_summary.json").write_text(json.dumps({"method": "edger"}))
    with pytest.raises(SkillContractError, match="contrast"):
        validate_outputs(c, ws)
