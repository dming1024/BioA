"""M1 input profiler upgrades: aggregation policies, missing fill, TPM/length, ID detection."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _write_csv(path: Path, header: list[str], rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def test_import_tpm_matrix_with_gene_length_and_ensembl_ids(tmp_path):
    contract = discover(SKILLS_DIR).get("expression_import")
    src = tmp_path / "tpm_matrix.csv"
    _write_csv(
        src,
        ["gene_id", "gene_name", "gene_length", "S1", "S2"],
        [
            ["ENSG00000141510", "TP53", 1200, 10.5, 12.0],
            ["ENSG00000141510", "TP53", 1200, 20.5, 22.0],
            ["ENSG00000012048", "BRCA1", 2500, 50.0, 48.0],
            ["ENSG00000146648", "EGFR", 3300, 5.0, 4.5],
        ],
    )
    ws_join = TaskWorkspace.create(tmp_path / "ws", "p", "tpm_max")
    result = run_skill(
        contract,
        inputs={"source": src},
        params={
            "source_type": "matrix",
            "gene_column": "gene_id",
            "duplicate_gene_policy": "max",
            "group_from": "none",
        },
        workspace=ws_join,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws_join.outputs / "import_summary.json").read_text())
    assert summary["n_features"] == 3
    assert summary["n_samples"] == 2
    assert summary["gene_cleaning"]["gene_id_type"] == "ensembl"
    assert summary["gene_cleaning"]["duplicate_gene_policy"] == "max"
    assert any("ensemble" in w.lower() or "ensembl" in w.lower() for w in summary["warnings"])
    # gene_length / gene_name annotation columns dropped, TPM values kept
    assert "gene_length" in summary["dropped_annotation_columns"]
    assert "gene_name" in summary["dropped_annotation_columns"]
    rows = {
        r["gene"]: r
        for r in csv.DictReader((ws_join.outputs / "expression_matrix.csv").open())
    }
    assert float(rows["ENSG00000141510"]["S1"]) == 20.5
    assert float(rows["ENSG00000141510"]["S2"]) == 22.0

    ws_mean = TaskWorkspace.create(tmp_path / "ws", "p", "tpm_mean")
    result = run_skill(
        contract,
        inputs={"source": src},
        params={
            "source_type": "matrix",
            "gene_column": "gene_id",
            "duplicate_gene_policy": "mean",
            "group_from": "none",
        },
        workspace=ws_mean,
    )
    assert result.ok, result.stderr
    rows_mean = {
        r["gene"]: r
        for r in csv.DictReader((ws_mean.outputs / "expression_matrix.csv").open())
    }
    assert float(rows_mean["ENSG00000141510"]["S1"]) == 15.5
    assert float(rows_mean["ENSG00000141510"]["S2"]) == 17.0


def test_import_directory_fill_missing_mean_and_median(tmp_path):
    contract = discover(SKILLS_DIR).get("expression_import")
    src = tmp_path / "samples"
    _write_csv(src / "ctrl1.csv", ["gene", "count"], [["g1", 10], ["g2", 100], ["g3", 30]])
    _write_csv(src / "ctrl2.csv", ["gene", "count"], [["g1", 10], ["g2", 200], ["g3", 30]])
    _write_csv(src / "trt1.csv", ["gene", "count"], [["g1", 14], ["g2", 400]])  # g3 missing
    _write_csv(src / "trt2.csv", ["gene", "count"], [["g1", 18], ["g2", 600], ["g3", 70]])

    # g3 observed in ctrl1=30, ctrl2=30, trt2=70 -> mean=43.333..., median=30
    expected = {"mean": 130.0 / 3.0, "median": 30.0}
    for mode, fill in expected.items():
        ws = TaskWorkspace.create(tmp_path / "ws", "p", f"fill_{mode}")
        result = run_skill(
            contract,
            inputs={"source": src},
            params={"source_type": "directory", "fill_missing": mode, "group_from": "none"},
            workspace=ws,
        )
        assert result.ok, result.stderr
        summary = json.loads((ws.outputs / "import_summary.json").read_text())
        assert summary["fill_missing"]["fill_missing"] == mode
        assert summary["fill_missing"]["n_missing_filled"] == 1
        rows = {
            r["gene"]: r
            for r in csv.DictReader((ws.outputs / "expression_matrix.csv").open())
        }
        assert abs(float(rows["g3"]["trt1"]) - fill) < 1e-6
        assert any(mode in w for w in summary["warnings"])
