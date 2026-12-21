"""Generalization tests for heterogeneous expression input formats.

Covers TCGA-style matrices (annotation columns, Xena-like headers, barcode
sample groups and abbreviated clinical IDs), per-sample expression file
directories (mixed CSV/TSV/GZ, headerless HTSeq counts and GDC STAR counts),
and the declarative skill handoff through the service layer.
"""

from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path

from bioa.core.config import Settings
from bioa.execution.preflight import (
    prepare_input_adaptation,
    profile_contract_inputs,
)
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"
GENES = [f"g{i:02d}" for i in range(1, 61)]
BASE = {g: 40 + (i * 17) % 50 for i, g in enumerate(GENES)}


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _tcga_samples() -> tuple[list[str], list[str]]:
    samples = [f"TCGA-AB-{1000 + i}-01A" for i in range(3)] + [
        f"TCGA-AB-{1000 + i}-11A" for i in range(3)
    ]
    groups = ["Tumor"] * 3 + ["Normal"] * 3
    return samples, groups


def _write_tcga_matrix(path: Path) -> None:
    samples, _ = _tcga_samples()
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        # Xena-style header: first column is literally named "sample" even
        # though its rows are gene IDs.  Extra annotation columns are present.
        writer.writerow(
            ["sample", "gene_name", "gene_type", "Entrez_Gene_Id", *samples]
        )
        for idx, gene in enumerate(GENES, start=1):
            values = []
            for col, sample in enumerate(samples):
                base = 10.0 + (idx % 5) + col * 0.25
                if sample.endswith("01A") and gene == "g01":
                    base *= 8
                if sample.endswith("01A") and gene == "g02":
                    base = max(1.0, base / 4)
                values.append(f"{base:.2f}")
            writer.writerow(
                [f"ENSG{idx:05d}", f"GENE{idx}", "protein_coding", str(1000 + idx), *values]
            )


def test_preflight_adapts_tcga_matrix_annotation_columns_and_barcode_aliases(tmp_path):
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    samples, groups = _tcga_samples()
    matrix = tmp_path / "TCGA-LUAD_expression.tsv"
    _write_tcga_matrix(matrix)
    group = tmp_path / "group.csv"
    with group.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        # 15-character sample prefixes (without vial letter) must align to
        # 16-character TCGA sample barcodes in the matrix header.
        for sample, grp in zip(samples, groups):
            writer.writerow([sample[:15], grp])

    report = profile_contract_inputs(contract, {"counts": matrix, "group": group})
    assert report["status"] == "adaptable"
    counts_res = report["inputs"]["counts"]
    assert counts_res["observed"]["orientation"] == "standard"
    assert counts_res["observed"]["sample_names"] == samples
    assert set(counts_res["observed"]["annotation_columns"]) == {
        "gene_name", "gene_type", "Entrez_Gene_Id",
    }
    counts_ops = [op["op"] for op in counts_res["plan"]]
    assert counts_ops[0] == "select_columns"
    assert any(issue["code"] == "annotation_columns" for issue in counts_res["issues"])
    group_res = report["inputs"]["group"]
    group_ops = [op["op"] for op in group_res["plan"]]
    assert "rename_column_values" in group_ops

    adapted = prepare_input_adaptation(
        contract, {"counts": matrix, "group": group}, tmp_path / "normalized"
    )
    assert adapted["status"] == "adapted", adapted.get("question")
    assert adapted["recheck"]["status"] == "ok"
    assert adapted["recheck"]["inputs"]["counts"]["observed"]["sample_names"] == samples
    assert adapted["recheck"]["inputs"]["group"]["observed"]["sample_names"] == samples


def test_expression_import_tcga_service_flow_and_handoff(tmp_path):
    data_dir = tmp_path / "tcga_root"
    data_dir.mkdir()
    _write_tcga_matrix(data_dir / "TCGA-LUAD_expression.tsv")
    # A clinical sheet in the same directory (with numeric columns) must not
    # confuse matrix detection or be imported as a sample.
    with (data_dir / "TCGA-LUAD_clinical.tsv").open("w", newline="") as fh:
        writer = csv.writer(fh, delimiter="	")
        writer.writerow(["bcr_patient_barcode", "sample_type", "age"])
        for i in range(3):
            writer.writerow([f"TCGA-AB-{1000 + i}", "Primary Tumor", 60 + i])
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("tcga_flow", str(data_dir))

    turn = send_message(
        project.id, content="导入 TCGA 表达矩阵并做差异分析", settings=settings
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "expression_import"
    assert Path(turn.proposal["inputs"]["source"]) == data_dir.resolve()

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    artifacts = {a["artifact"]: a["path"] for a in turn.artifacts}
    assert {"counts", "group", "sample_metadata", "import_summary"} <= set(artifacts)
    summary = turn.execution["summary"]
    assert summary["source_type"] == "matrix"
    assert summary["source_file"] == "TCGA-LUAD_expression.tsv"
    assert summary["n_features"] == 60
    assert summary["n_samples"] == 6
    assert summary["group"]["source"] == "tcga_barcode"
    assert summary["group"]["groups"] == {"Normal": 3, "Tumor": 3}
    assert summary["expression"]["all_integer"] is False
    assert any("annotation column" in w for w in summary["warnings"])
    assert any("wide expression matrix" in w for w in summary["warnings"])
    assert "下一步可以直接续接 differential_expression" in turn.assistant

    turn = send_message(
        project.id, content="比较 Tumor 和 Normal 做差异分析", settings=settings
    )
    assert turn.skill == "differential_expression"
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal["inputs"]["counts"] == artifacts["counts"]
    assert turn.proposal["inputs"]["group"] == artifacts["group"]
    assert turn.proposal["params"]["contrast"] == "Tumor_vs_Normal"
    assert turn.proposal["params"]["expression_type"] == "other"

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    de_summary = turn.execution["summary"]
    assert de_summary["method"] == "limma"
    assert de_summary["inference_type"] == "exploratory"
    assert de_summary["n_tested"] == 60
    assert de_summary["n_significant"] >= 2


def _write_per_sample_directory(root: Path) -> None:
    (root / "tumor").mkdir(parents=True)
    (root / "normal").mkdir()

    def write_rows(path: Path, values: dict[str, int], delimiter: str = "\t", gz: bool = False):
        opener = (lambda: gzip.open(path, "wt", encoding="utf-8", newline="")) if gz else (
            lambda: path.open("w", newline="")
        )
        with opener() as fh:
            writer = csv.writer(fh, delimiter=delimiter)
            for gene in GENES:
                if gene in values:
                    writer.writerow([gene, values[gene]])

    # 1) ordinary TSV with header
    tumor_vals = {}
    for gene in GENES:
        value = BASE[gene]
        if gene == "g01":
            value *= 8
        if gene == "g02":
            value = max(1, value // 8)
        tumor_vals[gene] = value
    with (root / "tumor" / "T1.tsv").open("w", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(["gene", "count"])
        for gene in GENES:
            writer.writerow([gene, tumor_vals[gene]])

    # 2) GDC STAR-counts style 4-column file with N_* summary rows and gz
    gdc_path = root / "tumor" / "T2.star_counts.tsv.gz"
    with gzip.open(gdc_path, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(["gene_id", "gene_name", "gene_type", "unstranded"])
        writer.writerow(["N_unmapped", "", "", 123])
        writer.writerow(["N_multimapping", "", "", 45])
        for gene in GENES[:-1]:  # deliberately omit g60 to test fill_missing
            writer.writerow([gene, f"SYM_{gene}", "protein_coding", tumor_vals[gene] + 1])

    normal_vals = {gene: BASE[gene] for gene in GENES}
    # 3) headerless HTSeq-counts file with __* summary rows
    with (root / "normal" / "N1.htseq.counts").open("w", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        for gene in GENES:
            writer.writerow([gene, normal_vals[gene]])
        writer.writerow(["__no_feature", 99999])

    # 4) gzipped CSV with a different header vocabulary
    csv_path = root / "normal" / "N2.csv.gz"
    with gzip.open(csv_path, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Gene", "Expression"])
        for gene in GENES:
            writer.writerow([gene, normal_vals[gene] + 1])

    # A sample sheet in the same directory must be skipped, not imported as a sample.
    with (root / "metadata.csv").open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for sample in ("T1", "T2", "N1", "N2"):
            writer.writerow([sample, "x"])


def test_expression_import_per_sample_directory_mixed_formats(tmp_path):
    registry = discover(SKILLS_DIR)
    root = tmp_path / "samples"
    _write_per_sample_directory(root)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "import")
    result = run_skill(
        registry.get("expression_import"),
        inputs={"source": root},
        params={},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "import_summary.json").read_text())
    assert summary["source_type"] == "directory"
    assert summary["n_features"] == 60
    assert set(summary["samples"]) == {"T1", "T2", "N1", "N2"}
    assert summary["group"]["present"] is True
    assert summary["group"]["source"] == "directory"
    assert summary["group"]["groups"] == {"normal": 2, "tumor": 2}
    assert summary["fill_missing"]["fill_missing"] == "zero"
    assert summary["fill_missing"]["n_missing_filled"] == 1
    assert any("metadata.csv" in w for w in summary["warnings"])
    assert any("skipped 1" in w for w in summary["warnings"])

    with (ws.outputs / "expression_matrix.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 60
    by_gene = {row["gene"]: row for row in rows}
    assert float(by_gene["g01"]["T2"]) == float(BASE["g01"] * 8 + 1)
    assert float(by_gene["g60"]["T2"]) == 0.0  # filled from g60 omission
    assert float(by_gene["g01"]["T1"]) == float(BASE["g01"] * 8)

    # Conservative intersection mode drops genes absent from any sample.
    ws2 = TaskWorkspace.create(tmp_path / "ws2", "p", "import_intersection")
    result2 = run_skill(
        registry.get("expression_import"),
        inputs={"source": root},
        params={"fill_missing": "intersection"},
        workspace=ws2,
    )
    assert result2.ok, result2.stderr
    summary2 = json.loads((ws2.outputs / "import_summary.json").read_text())
    assert summary2["n_features"] == 59
    assert summary2["fill_missing"]["n_genes_dropped_intersection"] == 1


def test_expression_import_per_sample_service_flow_rule_mode(tmp_path):
    data_dir = tmp_path / "samples"
    (data_dir / "tumor").mkdir(parents=True)
    (data_dir / "normal").mkdir()
    for group, prefix in (("tumor", "T"), ("normal", "N")):
        for idx in range(1, 4):
            with (data_dir / group / f"{prefix}{idx}.tsv").open("w", newline="") as fh:
                writer = csv.writer(fh, delimiter="\t")
                writer.writerow(["gene", "count"])
                for gi, gene in enumerate(GENES):
                    value = BASE[gene] + idx
                    if group == "tumor" and gene == "g01":
                        value *= 8
                    if group == "tumor" and gene == "g02":
                        value = max(1, value // 8)
                    writer.writerow([gene, value])
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("per_sample_flow", str(data_dir))

    turn = send_message(
        project.id, content="合并样本表达文件并做差异分析", settings=settings
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "expression_import"
    assert Path(turn.proposal["inputs"]["source"]) == data_dir.resolve()

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    artifacts = {a["artifact"]: a["path"] for a in turn.artifacts}
    assert {"counts", "group"} <= set(artifacts)
    assert turn.execution["summary"]["group"]["groups"] == {"normal": 3, "tumor": 3}
    assert "下一步可以直接续接 differential_expression" in turn.assistant

    turn = send_message(
        project.id, content="比较 tumor 和 normal 做差异分析", settings=settings
    )
    assert turn.skill == "differential_expression"
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal["params"]["contrast"] == "tumor_vs_normal"

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    assert turn.execution["summary"]["n_tested"] == 60
    assert turn.execution["summary"]["n_significant"] >= 2


def test_metadata_group_table_aligns_tcga_abbreviated_barcodes(tmp_path):
    registry = discover(SKILLS_DIR)
    samples, groups = _tcga_samples()
    # Only tumor samples in counts -> patient-level 12-char IDs are unambiguous.
    tumor_samples = samples[:3]
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *tumor_samples])
        for gene in GENES:
            writer.writerow([gene, *([BASE[gene]] * len(tumor_samples))])
    metadata = tmp_path / "clinical.tsv"
    with metadata.open("w", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(["bcr_patient_barcode", "sample_type"])
        for i, grp in enumerate(groups[:3]):
            writer.writerow([f"TCGA-AB-{1000 + i}", grp])

    ws = TaskWorkspace.create(tmp_path / "ws", "p", "meta")
    result = run_skill(
        registry.get("metadata_group_table"),
        inputs={"metadata": metadata, "counts": counts},
        params={"group_field": "sample_type"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "group_summary.json").read_text())
    assert summary["sample_column"] == "bcr_patient_barcode"
    assert summary["group_field"] == "sample_type"
    assert summary["alignment"]["n_matched"] == 3
    with (ws.outputs / "group_table.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["sample"] for r in rows] == tumor_samples
    assert [r["group"] for r in rows] == ["Tumor"] * 3
