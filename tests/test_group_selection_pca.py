"""Regression tests: sample/group subset selection and exploratory PCA QC.

Reproduces the user-facing failure where a PCA request explicitly asking for
Cancer(10) + Benign(4) samples (excluding one Surveillance sample) was
repeatedly blocked by pre-analysis QC instead of proposing/executing a 14-sample
PCA.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bioa.core.config import Settings
from bioa.data.group_table import (
    detect_sample_group_columns,
    parse_group_selection_text,
)
from bioa.execution.discovery import describe_file, match_inputs_from_files
from bioa.execution.preflight import prepare_input_adaptation
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

SAMPLES = [f"ST-{i}" for i in range(1, 16)]
GROUPS = ["Cancer"] * 10 + ["Benign"] * 4 + ["Surveillance"] * 1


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


def _write_counts(path: Path, n_genes: int = 40) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *SAMPLES])
        for idx in range(1, n_genes + 1):
            writer.writerow(
                [f"g{idx:02d}", *[str(100 + idx * 3 + col) for col in range(len(SAMPLES))]]
            )


def _write_group_table(path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for sample, group in zip(SAMPLES, GROUPS):
            writer.writerow([sample, group])


def _write_rich_metadata(path: Path) -> None:
    """GSE319331-style metadata: constant tissue plus informative cancer_status."""
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "sample", "gsm", "title", "source_name", "tissue", "subject_id",
            "median_tin", "cancer_status", "age", "Sex", "smoking_status",
        ])
        for idx, (sample, group) in enumerate(zip(SAMPLES, GROUPS)):
            writer.writerow([
                sample, f"GSM{9515700 + idx}", sample, "Nasal brushing",
                "Nasal brushing", f"SHC_SU2C_{idx + 1:03d}", "62.0", group,
                "70", "Male", "Former",
            ])


def test_parse_group_selection_from_natural_language_phrases():
    available = ["Cancer", "Benign", "Surveillance"]
    phrases = [
        "使用cancer和Benign两类，剔除surveillance，然后再继续PCA质控绘图",
        "没错，PCA也只使用10（Cancer）+ 4（Benign）",
        "请使用如下14例样本的基因表达数据进行PCA分析，即Cancer(10) + Benign(4)，剔除 Surveillance(1)，即 14 个样本",
        "提取14个样本，10个cancer + 4个benign进行PCA分析",
    ]
    for text in phrases:
        selection = parse_group_selection_text(text, available)
        assert selection is not None, text
        assert selection["keep_groups"] == ["Cancer", "Benign"], text
        assert selection["excluded_groups"] == ["Surveillance"], text
    # Ordinary contrast / question wording must not trigger sample filtering.
    assert parse_group_selection_text("比较 Cancer 和 Benign 做差异分析", available) is None
    assert parse_group_selection_text("cancer组有几个样本", available) is None
    assert parse_group_selection_text("基于样本表达进行PCA质控图绘制吧，使用logTPM", available) is None


def test_group_column_detection_prefers_informative_cancer_status_over_constant_tissue():
    header = [
        "sample", "gsm", "title", "source_name", "tissue", "subject_id",
        "median_tin", "cancer_status", "age", "Sex", "smoking_status",
    ]
    rows = []
    for idx, (sample, group) in enumerate(zip(SAMPLES, GROUPS)):
        rows.append([
            sample, f"GSM{9515700 + idx}", sample, "Nasal brushing",
            "Nasal brushing", f"SHC_SU2C_{idx + 1:03d}", "62.0", group,
            "70", "Male", "Former",
        ])
    sample_col, group_col = detect_sample_group_columns(header, rows)
    assert sample_col == "sample"
    assert group_col == "cancer_status"


def test_exploratory_pca_with_single_sample_group_warns_instead_of_blocking(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    counts = tmp_path / "expression_matrix.csv"
    group = tmp_path / "group_table.csv"
    _write_counts(counts)
    _write_group_table(group)
    out = prepare_input_adaptation(
        contract,
        {"counts": counts, "group": group},
        tmp_path / "normalized",
        enforce_method_safety=False,
    )
    assert out["status"] == "ok", out.get("question")
    qc = out["pre_qc"]
    blockers = [i["code"] for i in qc["issues"] if i["severity"] == "BLOCKER"]
    warnings = [i["code"] for i in qc["issues"] if i["severity"] == "WARNING"]
    assert blockers == []
    assert "insufficient_replicates" in warnings


def test_prepare_adaptation_filters_counts_and_group_to_requested_groups(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    counts = tmp_path / "expression_matrix.csv"
    metadata = tmp_path / "sample_metadata.csv"
    _write_counts(counts)
    _write_rich_metadata(metadata)
    selection = {"keep_groups": ["Cancer", "Benign"], "excluded_groups": ["Surveillance"]}
    out = prepare_input_adaptation(
        contract,
        {"counts": counts, "group": metadata},
        tmp_path / "normalized",
        enforce_method_safety=False,
        group_selection=selection,
    )
    assert out["status"] == "adapted", out.get("question")
    assert out.get("selection", {}).get("keep_groups") == ["Cancer", "Benign"]
    records = {rec["input"]: rec for rec in out["records"]}
    assert {"group", "counts"} <= set(records)
    group_path = Path(records["group"]["output"])
    counts_path = Path(records["counts"]["output"])
    group_header = group_path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert "sample" in group_header and "group" in group_header
    with group_path.open(encoding="utf-8") as fh:
        group_rows = list(csv.DictReader(fh))
    assert len(group_rows) == 14
    assert {r["group"] for r in group_rows} == {"Cancer", "Benign"}
    counts_header = counts_path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert counts_header[0] == "gene"
    assert len(counts_header) - 1 == 14
    assert "ST-15" not in counts_header
    blockers = [
        i["code"] for i in (out.get("pre_qc") or {}).get("issues", [])
        if i["severity"] == "BLOCKER"
    ]
    assert blockers == []


def test_chat_pca_excludes_surveillance_and_executes_on_14_samples(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    _write_counts(data_dir / "expression_matrix.csv")
    # Deliberately provide only rich metadata (no canonical group_table.csv),
    # mirroring the case where the agent picks sample_metadata for grouping.
    _write_rich_metadata(data_dir / "sample_metadata.csv")
    project = create_project("pca14", str(data_dir))

    turn = send_message(
        project.id,
        content=(
            "请使用如下14例样本的基因表达数据进行PCA分析，即Cancer(10) + "
            "Benign(4)，剔除 Surveillance(1)，即 14 个样本"
        ),
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "explore_data"
    assert turn.proposal is not None
    assert turn.proposal["sample_selection"]["keep_groups"] == ["Cancer", "Benign"]
    # Adapted inputs are materialized with only the 14 selected samples.
    group_path = Path(turn.proposal["inputs"]["group"])
    counts_path = Path(turn.proposal["inputs"]["counts"])
    assert len(group_path.read_text(encoding="utf-8").splitlines()) == 15  # header + 14
    counts_header = counts_path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert len(counts_header) - 1 == 14
    assert "Surveillance" not in group_path.read_text(encoding="utf-8")

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    summary = turn.execution["summary"]
    assert summary["n_samples"] == 14
    assert summary["n_groups"] == 2
    assert summary["groups"] == {"Benign": 4, "Cancer": 10}
    assert "pca" in {a["artifact"] for a in turn.artifacts}


def test_discovery_prefers_raw_inputs_over_derived_result_tables(tmp_path):
    """Result-rich folders (DE tables, converted IDs, normalized counts) must
    still auto-match the raw expression matrix and sample group table."""
    _write_counts(tmp_path / "expression_matrix.csv")
    _write_group_table(tmp_path / "group_table.csv")
    # DE / converted tables that share the first "gene" column must not be
    # mistaken for raw counts inputs.
    (tmp_path / "converted_table.csv").write_text(
        "gene,logFC,pvalue,padj,converted_id,mapping_status\n"
        "g01,2.0,0.001,0.01,TP53,mapped\n"
        "g02,-1.5,0.002,0.02,EGFR,mapped\n",
        encoding="utf-8",
    )
    (tmp_path / "top_genes.csv").write_text(
        "gene,logFC,pvalue,padj,direction\ng01,2.0,0.001,0.01,up\n",
        encoding="utf-8",
    )
    (tmp_path / "normalized_counts_filtered.tsv").write_text(
        "ensembl\tST-1\tST-2\ng01\t1.2\t2.3\ng02\t3.4\t4.5\n",
        encoding="utf-8",
    )
    contract = discover(SKILLS_DIR).get("explore_data")
    files = []
    for p in sorted(tmp_path.iterdir()):
        described = describe_file(p, rel_path=p.name)
        if described is not None:
            files.append(described)
    matched = match_inputs_from_files(contract, files)
    assert matched["counts"].endswith("expression_matrix.csv")
    assert matched["group"].endswith("group_table.csv")
