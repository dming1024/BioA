"""Tests for Phase 3: Scientific QC and benchmark system."""

from __future__ import annotations

import json
from pathlib import Path

from bioa.benchmark import CASES, CASES_BY_NAME, run_all, run_case
from bioa.validation import QCReport, run_input_qc, run_output_qc


def _write(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    path.write_text("\n".join([",".join(header)] + [",".join(r) for r in rows]) + "\n", encoding="utf-8")
    return path


def test_input_qc_detects_missing_file_duplicate_samples_and_contrast(tmp_path):
    meta = _write(tmp_path / "group.csv", ["sample", "group"],
                  [["S1", "a"], ["S1", "a"], ["S2", "b"], ["S3", "b"]])
    report = run_input_qc(
        {"group": meta}, target_profiles={"group": "sample_metadata"},
        params={"contrast": "a_vs_c"},
    )
    codes = report.codes()
    assert not report.ok
    assert {"duplicate_samples", "invalid_contrast"} <= report.codes("BLOCKER")
    assert "contrast_valid" not in codes


def test_input_qc_blocks_count_method_on_non_counts_and_detects_batch_confounding(tmp_path):
    counts = _write(tmp_path / "counts.csv", ["gene", "S1", "S2", "S3", "S4"],
                    [["TP53", "1.5", "2.1", "3.4", "4.2"], ["EGFR", "2.0", "1.1", "5.4", "6.2"]])
    meta = _write(tmp_path / "group.csv", ["sample", "group", "batch"],
                  [["S1", "c", "b1"], ["S2", "c", "b1"], ["S3", "t", "b2"], ["S4", "t", "b2"]])
    rep = run_input_qc(
        {"counts": counts, "group": meta},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params={"method": "deseq2", "expression_type": "tpm", "contrast": "t_vs_c"},
    )
    blockers = rep.codes("BLOCKER")
    assert "non_count_for_count_method" in blockers
    assert "scale_method_mismatch" in blockers
    assert "batch_confounded" in blockers
    assert "batch_present" in rep.codes("WARNING")
    assert "non_count_for_count_method" in rep.codes("BLOCKER")
    # Same data with limma is not blocked
    rep2 = run_input_qc(
        {"counts": counts, "group": meta},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params={"method": "limma", "expression_type": "tpm", "contrast": "t_vs_c"},
    )
    assert "non_count_for_count_method" not in rep2.codes("BLOCKER")
    assert "batch_confounded" in rep2.codes("BLOCKER")


def test_input_qc_insufficient_replicates_and_sample_mismatch(tmp_path):
    counts = _write(tmp_path / "counts.csv", ["gene", "S1", "S2"], [["G1", "1", "2"]])
    meta = _write(tmp_path / "group.csv", ["sample", "group"], [["X1", "a"], ["X2", "b"]])
    rep = run_input_qc(
        {"counts": counts, "group": meta},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params={"contrast": "a_vs_b"},
    )
    assert "insufficient_replicates" in rep.codes("BLOCKER")
    assert "sample_name_mismatch" in rep.codes("BLOCKER")
    # exploratory mode downgrades replicate blocker to warning
    rep2 = run_input_qc(
        {"counts": counts, "group": meta},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        confirmatory=False,
    )
    assert "insufficient_replicates" not in rep2.codes("BLOCKER")
    assert "insufficient_replicates" in rep2.codes("WARNING")


def test_output_qc_validates_de_schema_statistics_and_summary_consistency(tmp_path):
    de = _write(tmp_path / "DE_result.csv", ["gene", "logFC", "pvalue", "padj"],
                [["TP53", "2.0", "0.001", "0.01"], ["EGFR", "-1.5", "1.2", "0.02"],
                 ["MYC", "0.1", "0.4", "0.8"]])
    summary = {"method": "limma-voom", "contrast": "treated_vs_control", "expression_type": "counts",
               "inference_type": "confirmatory", "n_tested": 3, "n_significant": 1, "n_up": 1, "n_down": 0}
    rep = run_output_qc({"de_result": de}, skill="differential_expression",
                        params={"padj_cutoff": 0.05, "lfc_cutoff": 1.0, "contrast": "treated_vs_control"},
                        summary=summary, expected_artifacts={"de_result": "outputs/DE_result.csv"})
    assert not rep.ok
    assert "invalid_pvalue" in rep.codes("BLOCKER")
    # legal values but summary inconsistent
    de2 = _write(tmp_path / "DE_result2.csv", ["gene", "logFC", "pvalue", "padj"],
                 [["TP53", "2.0", "0.001", "0.01"], ["EGFR", "-1.5", "0.02", "0.03"]])
    rep2 = run_output_qc({"de_result": de2}, skill="differential_expression",
                         params={"padj_cutoff": 0.05, "lfc_cutoff": 1.0, "contrast": "treated_vs_control"},
                         summary=summary)
    assert rep2.ok
    assert "summary_table_mismatch" in rep2.codes("WARNING")
    assert "de_summary_missing" not in rep2.codes()
    # missing artifact and bad json
    bad_json = tmp_path / "s.json"
    bad_json.write_text("{not json", encoding="utf-8")
    rep3 = run_output_qc({"de_summary": bad_json}, skill="differential_expression",
                         expected_artifacts={"de_result": "outputs/DE_result.csv"},
                         params={"method": "limma", "expression_type": "tpm", "contrast": "treated_vs_control"},
                         summary={"method": "deseq2", "contrast": "other_vs_ctrl", "inference_type": "confirmatory",
                                  "n_significant": 2, "n_up": 1, "n_down": 0})
    assert {"missing_output_artifact", "invalid_json_output"} <= rep3.codes("BLOCKER")
    assert {"parameter_method_mismatch", "parameter_contrast_mismatch",
            "inference_type_mismatch", "summary_counts_inconsistent"} <= rep3.codes("WARNING")


def test_benchmark_cases_materialized_and_all_pass(tmp_path):
    skill_root = Path(__file__).resolve().parents[1] / "benchmarks" / "differential_expression"
    expected_cases = {
        "standard_counts", "low_sample_size", "missing_values", "duplicate_genes",
        "non_counts", "batch_confounded", "paired_design", "invalid_metadata",
    }
    assert expected_cases <= {p.name for p in skill_root.iterdir() if p.is_dir()}
    for name in expected_cases:
        case_json = skill_root / name / "case.json"
        assert case_json.is_file()
        assert (skill_root / name / "input").is_dir()
    report = run_all(tmp_path)
    assert report.total == len(CASES) == 8
    assert report.passed == report.total, report.summary_text()
    assert report.metrics["skill_routing_accuracy"] == 1.0
    assert report.metrics["reproducibility"] == 1.0
    assert report.metrics["input_recognition_accuracy"] == 1.0
    data = report.to_dict()
    json.dumps(data)
    assert len(data["cases"]) == 8


def test_benchmark_single_case_non_counts_blocks_counts_method(tmp_path):
    res = run_case(CASES_BY_NAME["non_counts"], tmp_path)
    assert res.passed
    assert res.checks["design_qc"] is True
    assert "scale_method_mismatch" in res.details["qc"]["blockers"]
