"""Property-style boundary tests for deterministic input profiling/adaptation.

Randomised with a fixed seed so failures are reproducible.  Invariants:
* source files are never modified;
* valid gene x sample matrices profile as ok and keep every sample;
* transposed matrices are flagged and can be adapted without changing values;
* headerless single-column gene lists are accepted;
* duplicates / missing values / non-numeric cells block with an explicit code.
"""

from __future__ import annotations

import csv
import hashlib
import random
from pathlib import Path

import pytest

from bioa.execution.adapters import execute_adaptation, read_table
from bioa.execution.preflight import profile_counts_matrix, profile_gene_list, profile_input
from bioa.skills.contract import InputSpec


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path: Path, header: list[str], rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def _spec(profile: str) -> InputSpec:
    return InputSpec(key="x", required=True, kind="file", format=f"profile:{profile}")


def _random_matrix(rng: random.Random, *, n_genes: int, n_samples: int):
    genes = [f"ENSG{i:011d}" for i in range(1, n_genes + 1)]
    samples = [f"sample_{j}" for j in range(1, n_samples + 1)]
    rows = [
        [g, *[f"{rng.randint(0, 5000)}" for _ in samples]]
        for g in genes
    ]
    return genes, samples, rows


def _codes(report: dict) -> set[str]:
    return {str(i.get("code")) for i in report.get("issues") or []}


def test_random_valid_counts_matrices_profile_ok_and_never_mutate_source(tmp_path):
    rng = random.Random(20261229)
    for idx in range(15):
        n_genes = rng.randint(2, 12)
        n_samples = rng.randint(2, 6)
        genes, samples, rows = _random_matrix(
            rng, n_genes=n_genes, n_samples=n_samples
        )
        # Occasionally inject 1 annotation column (must be adapted away, not kept).
        header = ["gene_id", *samples]
        if idx % 3 == 0:
            header = ["gene_id", "gene_name", *samples]
            rows = [
                [r[0], f"SYM{r[0][-3:]}", *r[1:]] for r in rows
            ]
        path = tmp_path / f"valid_{idx}.csv"
        _write(path, header, rows)
        before = _sha(path)

        report = profile_counts_matrix(path, _spec("counts_matrix"))
        assert _sha(path) == before
        assert report["status"] in ("ok", "adaptable")
        assert "missing_expression_values" not in _codes(report)
        assert "non_numeric_values" not in _codes(report)
        assert report["observed"]["orientation"] == "standard"
        assert report["observed"]["sample_names"] == samples
        assert report["observed"]["n_rows"] == n_genes
        assert report["sample_names"] == samples


def test_random_transposed_matrices_adapt_to_standard_without_losing_values(tmp_path):
    rng = random.Random(42)
    for idx in range(8):
        genes, samples, rows = _random_matrix(
            rng, n_genes=rng.randint(2, 6), n_samples=rng.randint(2, 5)
        )
        # Transpose: rows = samples, columns = genes.
        header = ["sample", *genes]
        t_rows = [
            [samples[i], *[rows[g][i + 1] for g in range(len(genes))]]
            for i in range(len(samples))
        ]
        path = tmp_path / f"transposed_{idx}.csv"
        _write(path, header, t_rows)
        before = _sha(path)

        report = profile_counts_matrix(path, _spec("counts_matrix"))
        assert report["status"] == "adaptable", report
        assert "transposed_matrix" in _codes(report)
        assert any(op["op"] == "transpose_table" for op in report["plan"])

        out_dir = tmp_path / f"adapted_{idx}"
        records = execute_adaptation(
            {"counts": report["plan"]}, {"counts": path}, out_dir
        )
        assert len(records) == 1
        assert _sha(path) == before  # source untouched
        adapted = out_dir / "counts.csv"
        adapted_header, adapted_rows = read_table(adapted)
        assert adapted_header[0] == "gene"
        assert adapted_header[1:] == samples
        assert [r[0] for r in adapted_rows] == genes
        # Every cell value is preserved (no scaling / sample dropping).
        expected = {r[0]: r[1:] for r in rows}
        got = {r[0]: r[1:] for r in adapted_rows}
        assert got == expected

        recheck = profile_counts_matrix(adapted, _spec("counts_matrix"))
        assert recheck["status"] == "ok", recheck
        assert recheck["sample_names"] == samples


def test_headerless_single_column_gene_list_is_accepted(tmp_path):
    rng = random.Random(7)
    genes = [f"GENE{i}" for i in range(1, rng.randint(5, 30))]
    path = tmp_path / "my_genes.txt"
    path.write_text("\n".join(genes) + "\n", encoding="utf-8")
    report = profile_gene_list(path, _spec("gene_list"))
    assert report["status"] == "ok", report
    assert report["observed"]["gene_column"] == "gene"
    assert report["observed"]["n_genes"] == len(genes)
    assert report["observed"]["n_unique_genes"] == len(genes)


def test_duplicate_genes_and_missing_values_are_explicit_blocks(tmp_path):
    dup = tmp_path / "dup.csv"
    _write(
        dup,
        ["gene", "S1", "S2"],
        [["ENSG00000000001", 1, 2], ["ENSG00000000001", 3, 4]],
    )
    report = profile_counts_matrix(dup, _spec("counts_matrix"))
    assert report["status"] == "blocked"
    assert "duplicate_gene_ids" in _codes(report)

    missing = tmp_path / "missing.csv"
    _write(
        missing,
        ["gene", "S1", "S2"],
        [["ENSG00000000001", 1, ""], ["ENSG00000000002", "NA", 4]],
    )
    report2 = profile_counts_matrix(missing, _spec("counts_matrix"))
    assert report2["status"] == "blocked"
    assert "missing_expression_values" in _codes(report2)
    assert report2["observed"]["missing_cells"] == 2

    bad = tmp_path / "bad.csv"
    _write(
        bad,
        ["gene", "S1", "S2"],
        [["ENSG00000000001", 1, "oops"]],
    )
    report3 = profile_counts_matrix(bad, _spec("counts_matrix"))
    assert report3["status"] == "blocked"
    assert "non_numeric_values" in _codes(report3)


def test_negative_and_fractional_values_do_not_silently_convert_scale(tmp_path):
    path = tmp_path / "log_values.csv"
    _write(
        path,
        ["gene_id", "S1", "S2"],
        [["ENSG00000000001", -1.25, 0.0], ["ENSG00000000002", 3.5, -0.1]],
    )
    report = profile_counts_matrix(path, _spec("counts_matrix"))
    assert report["status"] == "ok", report
    # Profiling never applies a log/scale transform on its own.
    assert not any(op["op"] in ("log2", "scale", "normalize") for op in report["plan"])


def test_profile_input_rejects_legacy_xls_with_actionable_block(tmp_path):
    path = tmp_path / "legacy.xls"
    path.write_bytes(b"not a real xls")
    report = profile_input(path, _spec("counts_matrix"))
    assert report["status"] == "blocked"
    assert "legacy_xls_format" in _codes(report)
    assert report["issues"][0]["remedy"] == "convert_xls"
