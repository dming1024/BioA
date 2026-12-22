"""CLI integration tests for --benchmark and --inspect-data."""

from __future__ import annotations

import json
from pathlib import Path

from bioa.cli import main


def test_cli_benchmark_single_case_writes_report(tmp_path):
    out = tmp_path / "report.json"
    code = main(["--benchmark", "standard_counts", "--benchmark-out", str(out), "--json"])
    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["total"] == 1 and data["passed"] == 1
    assert data["metrics"]["skill_routing_accuracy"] == 1.0
    assert data["cases"][0]["name"] == "standard_counts"


def test_cli_benchmark_unknown_case_returns_error(tmp_path, capsys):
    code = main(["--benchmark", "does_not_exist", "--benchmark-out", str(tmp_path / "x.json")])
    assert code == 2
    assert "未知 benchmark" in capsys.readouterr().err


def test_cli_inspect_data(tmp_path, capsys):
    path = tmp_path / "counts.csv"
    path.write_text("gene,S1,S2\nTP53,100,120\nEGFR,50,60\n", encoding="utf-8")
    code = main(["--inspect-data", str(path), "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["orientation"] == "features_x_samples"
    assert data[0]["data_type"] == "counts_matrix"
    assert data[0]["expression_scale_hint"] == "counts_like"
