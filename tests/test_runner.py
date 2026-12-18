import json
from pathlib import Path

import pytest

from bioa.execution.runner import ExecutionError, run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.contract import SkillContractError, load_contract

FAKE_YAML = """
name: fake_skill
version: 0.1.0
language: r
entrypoint: {file: lib/analysis.R, call: run_fake}
inputs:
  required: [data]
  properties:
    data: {type: file}
params:
  required: [label]
  properties:
    label: {type: string}
    scale: {type: number, default: 2.0}
outputs:
  - artifact: out
    kind: table
    path: outputs/out.csv
    schema:
      columns: [name, value]
      types: {name: string, value: number}
  - artifact: summary
    kind: report
    path: outputs/summary.json
    schema:
      required_keys: [label, n, scale]
"""

FAKE_R = r"""
run_fake <- function(inputs, params, output_dir) {
  ws <- Sys.getenv("BIOA_WORKSPACE")
  txt <- readLines(file.path(ws, inputs$data))
  writeLines("name,value\nx,1\ny,2\n", file.path(output_dir, "out.csv"))
  rec <- list(label = params$label, n = length(txt), scale = params$scale)
  writeLines(jsonlite::toJSON(rec, auto_unbox = TRUE), file.path(output_dir, "summary.json"))
  cat("[fake] ok\n")
  invisible(TRUE)
}
"""


def _fake_skill(tmp_path: Path):
    d = tmp_path / "fake_skill"
    (d / "lib").mkdir(parents=True)
    (d / "lib" / "analysis.R").write_text(FAKE_R)
    (d / "skill.yaml").write_text(FAKE_YAML)
    return load_contract(d / "skill.yaml")


def test_run_skill_success(tmp_path):
    contract = _fake_skill(tmp_path)
    data = tmp_path / "input.txt"
    data.write_text("a\nb\nc\n")
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")

    result = run_skill(
        contract,
        inputs={"data": data},
        params={"label": "demo"},
        workspace=ws,
    )

    assert result.ok and result.exit_code == 0
    assert result.params["scale"] == 2.0  # default applied
    assert result.inputs["data"] == "inputs/data.txt"
    assert result.input_hashes["data"]
    assert {a.artifact for a in result.artifacts} == {"out", "summary"}
    assert (ws.root / "scripts" / "run.R").is_file()
    assert (ws.root / "scripts" / "run_spec.json").is_file()
    assert (ws.root / "logs" / "run.log").is_file()
    summary = json.loads((ws.outputs / "summary.json").read_text())
    assert summary == {"label": "demo", "n": 3, "scale": 2.0}


def test_run_skill_with_relative_workspace_path(tmp_path, monkeypatch):
    contract = _fake_skill(tmp_path)
    data = tmp_path / "input.txt"
    data.write_text("a\nb\n")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    ws = TaskWorkspace.create(Path("data") / "workspaces", "p", "t")

    result = run_skill(
        contract,
        inputs={"data": data},
        params={"label": "rel"},
        workspace=ws,
    )

    assert result.ok and result.exit_code == 0
    assert result.artifacts
    assert (cwd / "data" / "workspaces" / "p" / "_runs" / "t" / "logs" / "run.log").is_file()


def test_run_skill_rejects_unknown_input(tmp_path):
    contract = _fake_skill(tmp_path)
    data = tmp_path / "input.txt"
    data.write_text("a\n")
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")
    with pytest.raises(SkillContractError, match="unknown input"):
        run_skill(contract, inputs={"data": data, "bogus": data},
                  params={"label": "x"}, workspace=ws)


def test_run_skill_rejects_missing_required_input(tmp_path):
    contract = _fake_skill(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")
    with pytest.raises(SkillContractError, match="data"):
        run_skill(contract, inputs={}, params={"label": "x"}, workspace=ws)


def test_run_skill_rejects_missing_input_file(tmp_path):
    contract = _fake_skill(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")
    with pytest.raises(SkillContractError, match="not found"):
        run_skill(contract, inputs={"data": tmp_path / "nope.txt"},
                  params={"label": "x"}, workspace=ws)


def test_run_skill_nonzero_exit_returns_failure(tmp_path):
    contract = _fake_skill(tmp_path)
    (contract.dir / "lib" / "analysis.R").write_text(
        'run_fake <- function(inputs, params, output_dir) stop("boom")\n'
    )
    contract = load_contract(contract.path)
    data = tmp_path / "input.txt"
    data.write_text("a\n")
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")

    result = run_skill(contract, inputs={"data": data},
                       params={"label": "x"}, workspace=ws)
    assert not result.ok
    assert result.exit_code != 0
    assert "boom" in result.stderr
    assert result.artifacts == []
    assert not (ws.outputs / "out.csv").exists()


def test_run_skill_output_contract_violation(tmp_path):
    contract = _fake_skill(tmp_path)
    (contract.dir / "lib" / "analysis.R").write_text(
        'run_fake <- function(inputs, params, output_dir) '
        'writeLines("name,value\\nx,notnum\\n", file.path(output_dir, "out.csv"))\n'
    )
    contract = load_contract(contract.path)
    data = tmp_path / "input.txt"
    data.write_text("a\n")
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")
    with pytest.raises(SkillContractError, match="out"):
        run_skill(contract, inputs={"data": data}, params={"label": "x"}, workspace=ws)


def test_run_skill_timeout(tmp_path):
    contract = _fake_skill(tmp_path)
    (contract.dir / "lib" / "analysis.R").write_text(
        'run_fake <- function(inputs, params, output_dir) Sys.sleep(5)\n'
    )
    contract = load_contract(contract.path)
    data = tmp_path / "input.txt"
    data.write_text("a\n")
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")
    with pytest.raises(ExecutionError, match="timed out"):
        run_skill(contract, inputs={"data": data}, params={"label": "x"},
                  workspace=ws, timeout=1)
