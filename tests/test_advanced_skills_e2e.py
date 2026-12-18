import csv
import json
from pathlib import Path

from bioa.agent.rules import detect_skill
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


def _write_de_result(tmp_path: Path) -> Path:
    path = tmp_path / "DE_result.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 61):
            gene = f"g{i:02d}"
            if i <= 10:
                logfc, p = 3.0 + i * 0.05, 1e-6
            elif 41 <= i <= 50:
                logfc, p = -3.0 - (i - 40) * 0.05, 1e-6
            else:
                logfc, p = (0.2 if i % 2 else -0.2), 0.5 + (i % 10) * 0.03
            w.writerow([gene, f"{logfc:.4f}", f"{p:.6g}", f"{min(0.99, p * 1.2):.6g}"])
    return path


def _write_counts_group(tmp_path: Path) -> tuple[Path, Path]:
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 31):
            if i <= 15:
                vals = [120 + (i * 7) % 30, 130 + (i * 5) % 25, 125 + (i * 3) % 20, 45 + i, 50 + (i % 7), 42 + (i % 5)]
            else:
                vals = [40 + (i % 9), 35 + (i % 6), 48 + (i % 7), 135 + (i * 5) % 25, 128 + (i * 3) % 20, 140 + (i * 7) % 22]
            w.writerow([f"g{i:02d}", *vals])
    group = tmp_path / "group.csv"
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples:
            w.writerow([s, "treated" if s in {"S4", "S5", "S6"} else "control"])
    return counts, group


def test_gsea_prerank_skill_end_to_end(tmp_path):
    contract = discover(SKILLS_DIR).get("gsea_prerank")
    de_path = _write_de_result(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "gsea")

    result = run_skill(
        contract,
        inputs={"de_result": de_path},
        params={"ranking_metric": "signed_logp", "padj_cutoff": 0.05},
        workspace=ws,
    )

    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "gsea_result",
        "gsea_summary",
        "gsea_plot",
    }
    summary = json.loads((ws.outputs / "gsea_summary.json").read_text())
    assert summary["ranking_metric"] == "signed_logp"
    assert summary["n_genes"] == 60
    assert summary["n_pathways_tested"] > 0
    assert summary["gene_set_source"] == "bundled_demo_gene_sets"

    with (ws.outputs / "gsea_result.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows
    assert {
        "pathway", "size", "ES", "NES", "pvalue", "padj", "leading_edge"
    } <= set(rows[0])
    by_pathway = {row["pathway"]: row for row in rows}
    assert "DEMO_cell_cycle" in by_pathway
    assert float(by_pathway["DEMO_cell_cycle"]["NES"]) > 0
    if "DEMO_stress" in by_pathway:
        assert float(by_pathway["DEMO_stress"]["NES"]) < 0

    png = (ws.outputs / "gsea_plot.png").read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1000


def test_gsea_prerank_custom_gmt(tmp_path):
    contract = discover(SKILLS_DIR).get("gsea_prerank")
    de_path = _write_de_result(tmp_path)
    gmt = tmp_path / "custom.gmt"
    gmt.write_text(
        "UP_SET\tdesc\t" + "\t".join(f"g{i:02d}" for i in range(1, 11)) + "\n"
        "DOWN_SET\tdesc\t" + "\t".join(f"g{i:02d}" for i in range(41, 51)) + "\n"
    )
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "gsea_custom")
    result = run_skill(
        contract,
        inputs={"de_result": de_path, "gene_sets": gmt},
        params={"ranking_metric": "logfc"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "gsea_summary.json").read_text())
    assert summary["gene_set_source"] == "gene_sets.gmt"
    with (ws.outputs / "gsea_result.csv").open(newline="") as fh:
        rows = {row["pathway"]: row for row in csv.DictReader(fh)}
    assert float(rows["UP_SET"]["NES"]) > 0
    assert float(rows["DOWN_SET"]["NES"]) < 0


def test_sample_clustering_skill_end_to_end(tmp_path):
    contract = discover(SKILLS_DIR).get("sample_clustering")
    counts, group = _write_counts_group(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", "cluster")

    result = run_skill(
        contract,
        inputs={"counts": counts, "group": group},
        params={"top_variable_genes": 30, "n_clusters": 2, "linkage": "average"},
        workspace=ws,
    )

    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "sample_correlation",
        "sample_clusters",
        "clustering_summary",
        "correlation_heatmap",
    }
    summary = json.loads((ws.outputs / "clustering_summary.json").read_text())
    assert summary["n_samples"] == 6
    assert summary["n_genes_used"] == 30
    assert summary["n_clusters"] == 2
    assert summary["linkage"] == "average"
    assert -1.0 <= summary["mean_offdiag_correlation"] <= 1.0

    with (ws.outputs / "sample_clusters.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 6
    groups_to_clusters = {}
    for row in rows:
        groups_to_clusters.setdefault(row["group"], set()).add(row["cluster"])
    assert len(groups_to_clusters["control"]) == 1
    assert len(groups_to_clusters["treated"]) == 1
    assert groups_to_clusters["control"] != groups_to_clusters["treated"]

    with (ws.outputs / "sample_correlation.csv").open(newline="") as fh:
        cor_rows = list(csv.DictReader(fh))
    assert len(cor_rows) == 6
    for row in cor_rows:
        assert abs(float(row[row["sample"]]) - 1.0) < 1e-6

    png = (ws.outputs / "correlation_heatmap.png").read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1000


def test_new_skill_routing_and_registry():
    reg = discover(SKILLS_DIR)
    assert {"gsea_prerank", "sample_clustering"} <= set(reg.names())
    assert detect_skill("用 GSEA 做基因集富集分析", reg) == "gsea_prerank"
    assert detect_skill("做样本聚类并画热图", reg) == "sample_clustering"
    assert detect_skill("比较 treated 和 control 做差异分析", reg) == "differential_expression"
    assert detect_skill("对显著基因做富集分析", reg) == "enrichment_analysis"
