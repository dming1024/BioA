import csv
import json
from pathlib import Path

import pytest

from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"
N_GENES = 60
SAMPLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
TREATED = {"S4", "S5", "S6"}


def _write_fixtures(tmp_path: Path) -> tuple[Path, Path]:
    genes = [f"g{i:02d}" for i in range(1, N_GENES + 1)]
    base = {g: 40 + (i * 17) % 50 for i, g in enumerate(genes)}
    counts_path = tmp_path / "counts.csv"
    with counts_path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *SAMPLES])
        for g in genes:
            row = []
            for s in SAMPLES:
                v = base[g]
                if s in TREATED and g == "g01":
                    v *= 8
                elif s in TREATED and g == "g02":
                    v = max(1, v // 8)
                row.append(int(v))
            w.writerow([g, *row])
    group_path = tmp_path / "group.csv"
    with group_path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in SAMPLES:
            w.writerow([s, "treated" if s in TREATED else "control"])
    return counts_path, group_path


def _read_results(path: Path) -> dict[str, dict]:
    with path.open(newline="") as fh:
        return {row["gene"]: row for row in csv.DictReader(fh)}


@pytest.fixture(scope="module")
def contract():
    return discover(SKILLS_DIR).get("differential_expression")


def test_de_skill_end_to_end(tmp_path, contract):
    counts_path, group_path = _write_fixtures(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "t")

    result = run_skill(
        contract,
        inputs={"counts": counts_path, "group": group_path},
        params={
            "contrast": "treated_vs_control",
            "method": "edger",
            "expression_type": "counts",
            "min_count": 1,
            "padj_cutoff": 0.05,
            "lfc_cutoff": 1.0,
        },
        workspace=ws,
    )

    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {"de_result", "de_summary", "volcano"}
    assert result.inputs == {"counts": "inputs/counts.csv", "group": "inputs/group.csv"}

    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert summary["method"] == "edger"
    assert summary["contrast"] == "treated_vs_control"
    assert summary["treatment"] == "treated" and summary["control"] == "control"
    assert summary["expression_type"] == "counts"
    assert summary["inference_type"] == "confirmatory"
    assert summary["n_up"] >= 1 and summary["n_down"] >= 1
    assert summary["n_tested"] == len(_read_results(ws.outputs / "DE_result.csv"))

    results = _read_results(ws.outputs / "DE_result.csv")
    # Planted genes recovered with correct direction and significance.
    g1, g2 = results["g01"], results["g02"]
    assert float(g1["logFC"]) > 0 and float(g2["logFC"]) < 0
    sig = {
        gene: r for gene, r in results.items()
        if r["padj"] and float(r["padj"]) < 0.05 and abs(float(r["logFC"])) > 1.0
    }
    assert "g01" in sig and float(sig["g01"]["logFC"]) > 0
    assert "g02" in sig and float(sig["g02"]["logFC"]) < 0

    png = (ws.outputs / "volcano.png").read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1000


def test_de_skill_is_deterministic(tmp_path, contract):
    counts_path, group_path = _write_fixtures(tmp_path)
    params = {"contrast": "treated_vs_control", "method": "edger", "min_count": 1}
    outputs = []
    for run in ("a", "b"):
        ws = TaskWorkspace.create(tmp_path / "workspaces", "p", run)
        result = run_skill(contract, inputs={"counts": counts_path, "group": group_path},
                           params=params, workspace=ws)
        assert result.ok, result.stderr
        outputs.append((
            (ws.outputs / "DE_result.csv").read_bytes(),
            (ws.outputs / "de_summary.json").read_bytes(),
        ))
    assert outputs[0] == outputs[1]


def test_de_skill_noncounts_is_exploratory(tmp_path, contract):
    counts_path, group_path = _write_fixtures(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "tpm")
    result = run_skill(
        contract,
        inputs={"counts": counts_path, "group": group_path},
        params={
            "contrast": "treated_vs_control",
            "method": "auto",
            "expression_type": "tpm",
            "inference_type": "confirmatory",  # must be overridden
            "min_count": 1,
        },
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert summary["method"] == "limma"
    assert summary["inference_type"] == "exploratory"
    assert summary["requested_inference_type"] == "confirmatory"
