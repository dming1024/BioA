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


@pytest.fixture(scope="module")
def registry():
    return discover(SKILLS_DIR)


def test_explore_data_skill(tmp_path, registry):
    counts, group = _write_fixtures(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "explore")
    result = run_skill(
        registry.get("explore_data"),
        inputs={"counts": counts, "group": group},
        params={},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {"sample_qc", "qc_summary", "pca"}
    summary = json.loads((ws.outputs / "qc_summary.json").read_text())
    assert summary["n_genes"] == N_GENES
    assert summary["n_samples"] == len(SAMPLES)
    assert summary["n_groups"] == 2
    assert summary["groups"] == {"control": 3, "treated": 3}
    assert isinstance(summary["warnings"], list)
    with (ws.outputs / "sample_qc.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == len(SAMPLES)
    assert all(float(r["library_size"]) > 0 for r in rows)
    assert (ws.outputs / "pca.png").stat().st_size > 0


def test_visualize_de_skill(tmp_path, registry):
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        w.writerow(["g01", 3.0, 0.0001, 0.001])
        w.writerow(["g02", -2.5, 0.0005, 0.004])
        w.writerow(["g03", 0.2, 0.8, 0.9])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "viz")
    result = run_skill(
        registry.get("visualize_de"),
        inputs={"de_result": de},
        params={"top_n": 2, "lfc_cutoff": 1.0, "padj_cutoff": 0.05},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "top_genes", "viz_summary", "top_genes_bar"
    }
    summary = json.loads((ws.outputs / "viz_summary.json").read_text())
    assert summary["n_genes"] == 3
    assert summary["n_significant"] == 2
    assert summary["n_up"] == 1 and summary["n_down"] == 1
    assert summary["n_plotted"] == 2
    with (ws.outputs / "top_genes.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["gene"] for r in rows] == ["g01", "g02"]
    assert rows[0]["direction"] == "up"
    assert rows[1]["direction"] == "down"


def test_enrichment_analysis_skill_with_gmt(tmp_path, registry):
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        w.writerow(["g01", 3.0, 0.0001, 0.001])
        w.writerow(["g02", 2.0, 0.0002, 0.002])
        w.writerow(["g03", -2.5, 0.0003, 0.003])
        for i in range(4, 31):
            w.writerow([f"g{i:02d}", 0.1, 0.5, 0.9])
    gmt = tmp_path / "sets.gmt"
    gmt.write_text(
        "UP_SET\tdesc\t" + "\t".join(["g01", "g02", "g04", "g05", "g06"]) + "\n"
        "DOWN_SET\tdesc\t" + "\t".join(["g03", "g07", "g08", "g09"]) + "\n"
        "OTHER\tdesc\t" + "\t".join([f"g{i:02d}" for i in range(10, 20)]) + "\n",
        encoding="utf-8",
    )
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "enrich")
    result = run_skill(
        registry.get("enrichment_analysis"),
        inputs={"de_result": de, "gene_sets": gmt},
        params={"direction": "up", "padj_cutoff": 0.05, "lfc_cutoff": 1.0},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {
        "enrichment_result", "enrichment_summary", "enrichment_plot"
    }
    summary = json.loads((ws.outputs / "enrichment_summary.json").read_text())
    assert summary["direction"] == "up"
    assert summary["n_selected_genes"] == 2
    assert summary["n_background_genes"] == 30
    assert summary["n_pathways_tested"] == 3
    assert summary["gene_set_source"] == "gene_sets.gmt"
    assert summary["top_pathway"] == "UP_SET"
    with (ws.outputs / "enrichment_result.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    top = rows[0]
    assert top["pathway"] == "UP_SET"
    assert float(top["n_overlap"]) == 2
    assert float(top["fold_enrichment"]) > 1
    assert float(top["pvalue"]) < 1


def test_enrichment_analysis_bundled_demo_sets(tmp_path, registry):
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 61):
            g = f"g{i:02d}"
            if i in (1, 2):
                w.writerow([g, 3.0, 0.0001, 0.001])
            else:
                w.writerow([g, 0.1, 0.5, 0.9])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "enrich_demo")
    result = run_skill(
        registry.get("enrichment_analysis"),
        inputs={"de_result": de},
        params={"direction": "all"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "enrichment_summary.json").read_text())
    assert summary["gene_set_source"] == "bundled_demo_gene_sets"
    assert summary["top_pathway"] == "DEMO_cell_cycle"
    assert summary["n_pathways_tested"] == 6
