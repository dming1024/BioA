"""Tests for standardized DE gene columns and symbol-based enrichment."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"

# Ensembl gene id -> (standard symbol, Entrez id)
GENES = {
    "ENSG00000141510": ("TP53", "7157"),
    "ENSG00000146648": ("EGFR", "1956"),
    "ENSG00000075624": ("ACTB", "60"),
    "ENSG00000111640": ("GAPDH", "2597"),
    "ENSG00000081237": ("PTPRC", "5788"),
    "ENSG00000167286": ("CD3D", "915"),
    "ENSG00000198851": ("CD3E", "916"),
    "ENSG00000010610": ("CD4", "920"),
    "ENSG00000153563": ("CD8A", "925"),
    "ENSG00000109471": ("IL2", "3558"),
    "ENSG00000111537": ("IFNG", "3458"),
    "ENSG00000182866": ("LCK", "3932"),
}


def _write_counts_group(tmp_path: Path) -> tuple[Path, Path]:
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for idx, ensembl in enumerate(GENES):
            # Versioned Ensembl IDs verify version stripping during mapping.
            gid = f"{ensembl}.12"
            if idx < 4:
                vals = [50 + idx, 55 + idx, 60 + idx, 400 + idx * 2, 420 + idx * 2, 440 + idx * 2]
            else:
                vals = [100 + idx, 105 + idx, 110 + idx, 102 + idx, 107 + idx, 112 + idx]
            w.writerow([gid, *vals])
    group = tmp_path / "group.csv"
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for sample in samples:
            w.writerow([sample, "treat" if sample in {"S4", "S5", "S6"} else "ctrl"])
    return counts, group


def test_de_result_adds_standard_genesymbol_and_entrezid(tmp_path):
    registry = discover(SKILLS_DIR)
    counts, group = _write_counts_group(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "de_map")
    result = run_skill(
        registry.get("differential_expression"),
        inputs={"counts": counts, "group": group},
        params={
            "contrast": "treat_vs_ctrl",
            "method": "limma",
            "expression_type": "tpm",
            "inference_type": "exploratory",
            "min_count": 1,
        },
        workspace=ws,
        timeout=180,
    )
    assert result.ok, result.stderr
    with (ws.outputs / "DE_result.csv").open(newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames[:6] == [
            "gene", "genesymbol", "entrezid", "logFC", "pvalue", "padj"
        ]
        rows = list(reader)
    by_gene = {row["gene"]: row for row in rows}
    tp53 = by_gene["ENSG00000141510.12"]
    assert tp53["genesymbol"] == "TP53"
    assert tp53["entrezid"] == "7157"
    assert all(row["genesymbol"] and row["entrezid"] for row in rows)
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    mapping = summary["gene_id_mapping"]
    assert mapping["n_symbol_mapped"] == len(GENES)
    assert mapping["n_entrez_mapped"] == len(GENES)


def test_enrichment_uses_genesymbol_column(tmp_path):
    registry = discover(SKILLS_DIR)
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "genesymbol", "entrezid", "logFC", "pvalue", "padj"])
        for idx, (ensembl, (symbol, entrez)) in enumerate(GENES.items()):
            if symbol in {"PTPRC", "CD3D", "CD3E", "CD4"}:
                w.writerow([ensembl, symbol, entrez, 3.0, 1e-5, 1e-4])
            else:
                w.writerow([ensembl, symbol, entrez, 0.1, 0.5, 0.9])
    gmt = tmp_path / "sets.gmt"
    gmt.write_text(
        "IMMUNE\tdesc\t" + "\t".join(["PTPRC", "CD3D", "CD3E", "CD4"]) + "\n"
        "OTHER\tdesc\t" + "\t".join(["ACTB", "GAPDH"]) + "\n",
        encoding="utf-8",
    )
    ws = TaskWorkspace.create(tmp_path / "ws_enrich", "p", "enrich_symbols")
    result = run_skill(
        registry.get("enrichment_analysis"),
        inputs={"de_result": de, "gene_sets": gmt},
        params={"direction": "up"},
        workspace=ws,
        timeout=120,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "enrichment_summary.json").read_text())
    assert summary["gene_id_source"] == "genesymbol"
    assert summary["n_selected_genes"] == 4
    assert summary["n_background_genes"] == len(GENES)
    assert summary["top_pathway"] == "IMMUNE"
    rows = list(csv.DictReader((ws.outputs / "enrichment_result.csv").open()))
    top = {row["pathway"]: row for row in rows}["IMMUNE"]
    assert float(top["n_overlap"]) == 4
