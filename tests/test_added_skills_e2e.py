"""End-to-end tests for skills added after the second testing round."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from bioa.agent.rules import detect_skill
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


@pytest.fixture(scope="module")
def registry():
    return discover(SKILLS_DIR)


def _write_counts_group(tmp_path: Path) -> tuple[Path, Path, Path]:
    samples = [f"S{i}" for i in range(1, 9)]
    groups = ["control"] * 4 + ["treated"] * 4
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 61):
            row = []
            for j, sample in enumerate(samples):
                base = 60 + (i * 13) % 70
                if groups[j] == "treated" and i <= 10:
                    base = base * 6
                elif groups[j] == "treated" and 11 <= i <= 20:
                    base = max(1, base // 6)
                row.append(int(base + (j * 3) % 5))
            w.writerow([f"g{i:02d}", *row])
    group = tmp_path / "group.csv"
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for sample, grp in zip(samples, groups):
            w.writerow([sample, grp])
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 61):
            if i <= 10:
                w.writerow([f"g{i:02d}", 2.5, 1e-6, 1e-5])
            elif i <= 20:
                w.writerow([f"g{i:02d}", -2.4, 1e-6, 1e-5])
            else:
                w.writerow([f"g{i:02d}", 0.1, 0.5, 0.8])
    return counts, group, de


def test_deg_heatmap_skill_end_to_end(tmp_path, registry):
    counts, group, de = _write_counts_group(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "deg_heatmap")
    result = run_skill(
        registry.get("deg_heatmap"),
        inputs={"counts": counts, "group": group, "de_result": de},
        params={"top_n": 12, "lfc_cutoff": 1.0, "padj_cutoff": 0.05, "scale": "zscore"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "deg_genes", "deg_heatmap_summary", "deg_heatmap"
    }
    summary = json.loads((ws.outputs / "deg_heatmap_summary.json").read_text())
    assert summary["n_significant"] == 20
    assert summary["n_up"] == 10 and summary["n_down"] == 10
    assert summary["n_plotted"] == 12
    assert summary["scale"] == "zscore"
    with (ws.outputs / "deg_genes.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 12
    assert {"gene", "logFC", "pvalue", "padj", "direction"} <= set(rows[0])
    png = (ws.outputs / "deg_heatmap.png").read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1000


def test_normalize_expression_skill_end_to_end(tmp_path, registry):
    counts, group, _ = _write_counts_group(tmp_path)
    # add two low-count genes to verify filtering
    with counts.open("a", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["low1", *([2] * 8)])
        w.writerow(["low2", *([5] * 8)])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "normalize")
    result = run_skill(
        registry.get("normalize_expression"),
        inputs={"counts": counts, "group": group},
        params={"method": "tmm_log2cpm", "min_count": 10, "min_samples": 1},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "normalized_matrix", "normalize_summary", "normalized_pca"
    }
    summary = json.loads((ws.outputs / "normalize_summary.json").read_text())
    assert summary["method"] == "tmm_log2cpm"
    assert summary["n_input_genes"] == 62
    assert summary["n_genes_kept"] == 60
    assert summary["n_samples"] == 8
    assert len(summary["norm_factors"]) == 8
    assert 0 <= summary["pc1_variance_pct"] <= 100
    with (ws.outputs / "normalized_expression.csv").open(newline="") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
        assert reader.fieldnames[0] == "gene"
        assert len(reader.fieldnames) == 9
    assert len(rows) == 60
    assert float(rows[0]["S1"]) >= 0
    png = (ws.outputs / "normalized_pca.png").read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1000


def test_batch_correction_skill_end_to_end(tmp_path, registry):
    samples = [f"S{i}" for i in range(1, 9)]
    # batches interleaved with groups (not confounded)
    batch = ["B1", "B1", "B2", "B2", "B1", "B1", "B2", "B2"]
    groups = ["control"] * 4 + ["treated"] * 4
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 51):
            row = []
            for j in range(len(samples)):
                base = 80 + (i * 11) % 50
                if batch[j] == "B2" and i <= 15:
                    base = base * 3
                if groups[j] == "treated" and 16 <= i <= 25:
                    base = base * 4
                row.append(int(base))
            w.writerow([f"g{i:02d}", *row])
    meta = tmp_path / "colData.csv"
    with meta.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample_id", "batch", "condition"])
        for sample, b, g in zip(samples, batch, groups):
            w.writerow([sample, b, g])

    ws = TaskWorkspace.create(tmp_path / "ws", "p", "batch")
    result = run_skill(
        registry.get("batch_correction"),
        inputs={"counts": counts, "metadata": meta},
        params={"min_count": 10, "min_samples": 1},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "corrected_matrix", "batch_summary", "pca_before_after"
    }
    summary = json.loads((ws.outputs / "batch_summary.json").read_text())
    assert summary["batch_field"] == "batch"
    assert summary["group_field"] == "condition"
    assert summary["n_samples"] == 8
    assert summary["n_batches"] == 2
    assert summary["batches"] == {"B1": 4, "B2": 4}
    assert summary["n_genes_kept"] == 50
    assert summary["group_preserved"] is True
    assert summary["warnings"] == []
    with (ws.outputs / "corrected_expression.csv").open(newline="") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
        assert reader.fieldnames[0] == "gene"
        assert len(rows) == 50
        assert float(rows[0]["S1"]) == pytest.approx(float(rows[0]["S1"]))
    png = (ws.outputs / "pca_before_after.png").read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1000


def test_gene_id_convert_skill_end_to_end(tmp_path, registry):
    table = tmp_path / "genes.csv"
    with table.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "padj"])
        w.writerow(["ENSG00000141510", 2.0, 0.001])   # TP53
        w.writerow(["ENSG00000012048.14", -1.5, 0.01])  # BRCA1 versioned
        w.writerow(["ENSG00000146648", 1.2, 0.02])    # EGFR
        w.writerow(["ENSG99999999999", 0.5, 0.5])     # unmapped
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "idconvert")
    result = run_skill(
        registry.get("gene_id_convert"),
        inputs={"gene_table": table},
        params={"from_type": "auto", "to_type": "symbol"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "converted_table", "conversion_summary"
    }
    summary = json.loads((ws.outputs / "conversion_summary.json").read_text())
    assert summary["from_type"] == "ensembl"
    assert summary["to_type"] == "symbol"
    assert summary["gene_column"] == "gene"
    assert summary["n_rows"] == 4
    assert summary["n_mapped"] == 3
    assert summary["n_unmapped"] == 1
    assert "ENSG99999999999" in summary["unmapped_examples"]
    with (ws.outputs / "converted_table.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["converted_id"] for r in rows[:3]] == ["TP53", "BRCA1", "EGFR"]
    assert rows[3]["converted_id"] == ""
    assert rows[3]["mapping_status"] == "unmapped"
    # Original columns are preserved (numeric formatting normalized by R).
    assert float(rows[0]["logFC"]) == pytest.approx(2.0)
    assert float(rows[0]["padj"]) == pytest.approx(0.001)


def test_new_skill_triggers_route_correctly(registry):
    assert detect_skill("画差异基因热图", registry) == "deg_heatmap"
    assert detect_skill("把 counts 做 log2CPM 标准化", registry) == "normalize_expression"
    assert detect_skill("帮我去除批次效应", registry) == "batch_correction"
    assert detect_skill("帮我做基因ID转换", registry) == "gene_id_convert"
    assert detect_skill("对结果做富集分析", registry) == "enrichment_analysis"

    from bioa.agent.rules import rule_project_extraction

    contract = registry.get("gene_id_convert")
    extraction = rule_project_extraction(
        "帮我做基因ID转换", registry=registry, pending=None,
        last_skill=None, files=[], explicit_skill=None,
    )
    assert extraction.skill == "gene_id_convert"
    assert contract is not None


def test_normalize_expression_tpm_with_gene_lengths(tmp_path, registry):
    counts, group, _ = _write_counts_group(tmp_path)
    lengths = tmp_path / "gene_lengths.csv"
    with lengths.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "length"])
        for i in range(1, 61):
            w.writerow([f"g{i:02d}", 800 + i * 50])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "tpm")
    result = run_skill(
        registry.get("normalize_expression"),
        inputs={"counts": counts, "gene_lengths": lengths},
        params={"method": "tpm", "min_count": 10, "min_samples": 1},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "normalize_summary.json").read_text())
    assert summary["method"] == "tpm"
    assert summary["output_scale"] == "TPM"
    assert summary["gene_lengths"]["n_lengths_matched"] == 60
    with (ws.outputs / "normalized_expression.csv").open(newline="") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
    assert len(rows) == 60
    # Each sample column should sum to approximately 1e6 TPM.
    total = sum(float(r["S1"]) for r in rows)
    assert total == pytest.approx(1e6, rel=1e-3)
    # TPM method without gene lengths should fail with a clear message.
    ws_fail = TaskWorkspace.create(tmp_path / "ws_fail", "p", "tpm_fail")
    failed = run_skill(
        registry.get("normalize_expression"),
        inputs={"counts": counts},
        params={"method": "tpm"},
        workspace=ws_fail,
    )
    assert not failed.ok
    assert "gene_lengths" in (failed.stderr + failed.stdout)


def test_batch_correction_warns_when_group_confounded_with_batch(tmp_path, registry):
    samples = [f"S{i}" for i in range(1, 5)]
    # batch and group are completely confounded: B1=control, B2=treated
    batch = ["B1", "B1", "B2", "B2"]
    groups = ["control", "control", "treated", "treated"]
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 21):
            w.writerow([f"g{i:02d}", *[100 + i + j for j in range(4)]])
    meta = tmp_path / "colData.csv"
    with meta.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "batch", "condition"])
        for s, b, g in zip(samples, batch, groups):
            w.writerow([s, b, g])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "batch_conf")
    result = run_skill(
        registry.get("batch_correction"),
        inputs={"counts": counts, "metadata": meta},
        params={"min_count": 1},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "batch_summary.json").read_text())
    assert summary["group_preserved"] is False
    assert any("confounded" in w for w in summary["warnings"])


def test_de_skill_accepts_already_logcpm_matrix(tmp_path, registry):
    samples = [f"S{i}" for i in range(1, 9)]
    counts = tmp_path / "logcpm.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 61):
            base = 4.0 + (i % 7) * 0.4
            row = []
            for j in range(8):
                if j >= 4 and i <= 10:
                    value = base + 2.0
                elif j >= 4 and 11 <= i <= 20:
                    value = base - 2.0
                else:
                    value = base
                row.append(f"{value + (j % 2) * 0.02:.3f}")
            w.writerow([f"g{i:02d}", *row])
    group = tmp_path / "group.csv"
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for j, s in enumerate(samples):
            w.writerow([s, "treated" if j >= 4 else "control"])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "de_logcpm")
    result = run_skill(
        registry.get("differential_expression"),
        inputs={"counts": counts, "group": group},
        params={"contrast": "treated_vs_control", "expression_type": "logcpm"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert summary["method"] == "limma"
    assert summary["expression_type"] == "logcpm"
    assert summary["inference_type"] == "exploratory"
    assert summary["n_significant"] >= 20
    with (ws.outputs / "DE_result.csv").open(newline="") as fh:
        rows = {r["gene"]: r for r in csv.DictReader(fh)}
    # Already log2-scale: logFC should stay ~2 rather than being compressed to ~0.3.
    assert float(rows["g01"]["logFC"]) == pytest.approx(2.0, abs=0.25)
    assert float(rows["g11"]["logFC"]) == pytest.approx(-2.0, abs=0.25)


def test_expression_type_inference_detects_logcpm(tmp_path):
    from bioa.agent.project_chat import _infer_expression_type_from_matrix

    ints = tmp_path / "ints.csv"
    ints.write_text("gene,S1,S2\ng1,10,20\ng2,5,7\n")
    assert _infer_expression_type_from_matrix(ints) == "counts"

    logm = tmp_path / "logm.csv"
    logm.write_text("gene,S1,S2\ng1,-1.2,3.4\ng2,2.2,5.1\n")
    assert _infer_expression_type_from_matrix(logm) == "logcpm"

    other = tmp_path / "other.csv"
    other.write_text("gene,S1,S2\ng1,120.5,340.2\ng2,80.1,22.9\n")
    assert _infer_expression_type_from_matrix(other) == "other"
