"""Regression tests from BioA QA blind benchmark iteration 1 (DS011/DS012)."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bioa.execution.preflight import profile_input
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover
from bioa.validation import run_input_qc

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _write_counts(path: Path, samples: list[str]) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene_id", *samples])
        for i in range(1, 11):
            writer.writerow([f"G{i:03d}", *[str(10 + i) for _ in samples]])


def _write_meta(path: Path, rows: list[tuple[str, str]]) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample_id", "condition"])
        writer.writerows(rows)


def _run_meta(tmp_path: Path, counts: Path, meta: Path, tag: str = "meta"):
    registry = discover(SKILLS_DIR)
    ws = TaskWorkspace.create(tmp_path / f"ws_{tag}", "p", tag)
    result = run_skill(
        registry.get("metadata_group_table"),
        inputs={"metadata": meta, "counts": counts},
        params={},
        workspace=ws,
    )
    return result, ws


def test_metadata_group_table_blocks_missing_and_unexpected_samples(tmp_path):
    counts = tmp_path / "counts.tsv"
    _write_counts(counts, ["BIO_01", "BIO_02", "BIO_03", "BIO_04"])
    meta = tmp_path / "sample_metadata_invalid.tsv"
    _write_meta(meta, [
        ("BIO_01", "Control"), ("BIO_02", "Control"),
        ("BIO_03", "Treatment"), ("EXTRA_99", "Treatment"),
    ])
    result, _ = _run_meta(tmp_path, counts, meta, "unexpected")
    assert not result.ok
    assert "not present in the expression matrix" in result.stderr


def test_metadata_group_table_blocks_counts_samples_missing_from_metadata(tmp_path):
    counts = tmp_path / "counts.tsv"
    _write_counts(counts, ["BIO_01", "BIO_02", "BIO_03", "BIO_04"])
    meta = tmp_path / "sample_metadata_invalid.tsv"
    _write_meta(meta, [
        ("BIO_01", "Control"), ("BIO_02", "Control"), ("BIO_03", "Treatment"),
    ])
    result, _ = _run_meta(tmp_path, counts, meta, "missing")
    assert not result.ok
    assert "missing from the metadata" in result.stderr


def test_metadata_group_table_blocks_blank_group_and_duplicate_metadata(tmp_path):
    counts = tmp_path / "counts.tsv"
    _write_counts(counts, ["S01", "S02", "S03", "S04"])
    meta_blank = tmp_path / "meta_blank.tsv"
    _write_meta(meta_blank, [
        ("S01", "Control"), ("S02", "Control"), ("S03", "Treatment"), ("S04", ""),
    ])
    result, _ = _run_meta(tmp_path, counts, meta_blank, "blank")
    assert not result.ok
    assert "empty sample id or empty group value" in result.stderr

    meta_dup = tmp_path / "meta_dup.tsv"
    _write_meta(meta_dup, [
        ("S01", "Control"), ("S01", "Control"),
        ("S02", "Control"), ("S03", "Treatment"), ("S04", "Treatment"),
    ])
    result2, _ = _run_meta(tmp_path, counts, meta_dup, "dup")
    assert not result2.ok
    assert "duplicate sample id" in result2.stderr


def test_metadata_group_table_valid_alignment_still_succeeds(tmp_path):
    counts = tmp_path / "counts.tsv"
    _write_counts(counts, ["S01", "S02", "S03", "S04"])
    meta = tmp_path / "meta.tsv"
    _write_meta(meta, [
        ("S01", "Control"), ("S02", "Control"),
        ("S03", "Treatment"), ("S04", "Treatment"),
    ])
    result, ws = _run_meta(tmp_path, counts, meta, "valid")
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "group_summary.json").read_text())
    assert summary["n_samples"] == 4
    assert summary["groups"] == {"Control": 2, "Treatment": 2}


def test_input_qc_partial_sample_mismatch_is_blocker_and_blank_group_blocked(tmp_path):
    counts = tmp_path / "counts.csv"
    _write_counts(counts, ["S1", "S2", "S3", "S4"])
    meta = tmp_path / "group.csv"
    _write_meta(meta, [
        ("S1", "a"), ("S2", "a"), ("S3", "b"), ("EXTRA", "b"),
    ])
    rep = run_input_qc(
        {"counts": counts, "group": meta},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params={"contrast": "b_vs_a"},
    )
    assert "sample_name_partial_mismatch" in rep.codes("BLOCKER")
    assert not rep.ok
    # exploratory mode downgrades the partial-mismatch blocker to warning
    rep2 = run_input_qc(
        {"counts": counts, "group": meta},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params={"contrast": "b_vs_a"},
        confirmatory=False,
    )
    assert "sample_name_partial_mismatch" in rep2.codes("WARNING")

    meta_blank = tmp_path / "group_blank.csv"
    _write_meta(meta_blank, [
        ("S1", "a"), ("S2", "a"), ("S3", "b"), ("S4", ""),
    ])
    rep3 = run_input_qc(
        {"counts": counts, "group": meta_blank},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params={"contrast": "b_vs_a"},
    )
    assert "empty_group_values" in rep3.codes("BLOCKER")


def test_preflight_blocks_blank_group_row_in_sample_group_table(tmp_path):
    registry = discover(SKILLS_DIR)
    spec = registry.get("differential_expression").inputs["group"]
    meta = tmp_path / "group.tsv"
    meta.write_text("sample\tgroup\nS1\ta\nS2\ta\nS3\tb\nS4\t\n", encoding="utf-8")
    prof = profile_input(meta, spec)
    assert prof["status"] == "blocked"
    assert any(i["code"] == "blank_group_rows" for i in prof["issues"])


def test_planner_prefers_explicitly_named_file(tmp_path):
    from bioa.agent.planner import _prefer_user_named_file

    registry = discover(SKILLS_DIR)
    contract = registry.get("metadata_group_table")
    good = tmp_path / "counts_with_missing.tsv"
    _write_counts(good, ["S01", "S02"])
    other = tmp_path / "counts_with_duplicate_gene_id.tsv"
    _write_counts(other, ["S01", "S02"])
    files = [
        {"name": good.name, "path": str(good), "rel_path": good.name},
        {"name": other.name, "path": str(other), "rel_path": other.name},
    ]
    preferred = _prefer_user_named_file(
        contract, "counts", str(other),
        "请检查 counts_with_missing.tsv 中的表达矩阵是否存在缺失值", files,
    )
    assert preferred is not None
    assert preferred["path"] == str(good)
    # If the chosen file is already mentioned, do not override.
    assert _prefer_user_named_file(
        contract, "counts", str(other),
        "请检查 counts_with_duplicate_gene_id.tsv", files,
    ) is None


def test_incompatible_input_reason_tolerates_data_quality_blockers(tmp_path):
    from bioa.agent.planner import _incompatible_input_reason

    registry = discover(SKILLS_DIR)
    contract = registry.get("metadata_group_table")
    counts = tmp_path / "counts_with_missing.tsv"
    with counts.open("w") as fh:
        fh.write("gene_id\tS1\tS2\nG1\t1\t2\nG2\t\t3\n")
    # Missing expression value is a data-quality issue, not a wrong file kind.
    assert _incompatible_input_reason(contract, "counts", str(counts)) is None
    meta = tmp_path / "meta.tsv"
    meta.write_text("sample_id\tcondition\nS1\tA\nS2\tB\n", encoding="utf-8")
    # A metadata table is structurally incompatible with the counts slot.
    assert _incompatible_input_reason(contract, "counts", str(meta)) is not None


def test_adaptation_does_not_llm_remediate_missing_values_or_duplicates(tmp_path):
    from bioa.execution.preflight import prepare_input_adaptation

    registry = discover(SKILLS_DIR)
    contract = registry.get("metadata_group_table")
    counts = tmp_path / "counts_with_missing.tsv"
    with counts.open("w") as fh:
        fh.write("gene_id\tS01\tS02\tS03\nG1\t22\t27\t21\nG2\t93\t194\tNA\n")
    meta = tmp_path / "sample_metadata_with_duplicate.tsv"
    _write_meta(meta, [("S01", "Control"), ("S02", "Control"), ("S01", "Control")])

    class FakeProvider:
        called = False

        def complete_json(self, *_args, **_kwargs):
            self.called = True
            return json.dumps({"plans": {
                "counts": [{"op": "select_columns", "params": {"columns": ["gene_id", "S01", "S02"]}}],
            }})

    provider = FakeProvider()
    result = prepare_input_adaptation(
        contract, {"metadata": meta, "counts": counts}, tmp_path / "out",
        provider=provider,
    )
    assert result["status"] == "blocked"
    assert result["records"] == []
    assert not provider.called
    assert "counts_with_missing.tsv" in result["question"]
    assert "missing" in result["question"].lower() or "空值" in result["question"]
