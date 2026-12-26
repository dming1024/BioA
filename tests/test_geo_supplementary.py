"""Regression tests for supplementary-only GEO datasets (e.g. GSE228582).

Covers metadata-only series matrices, NA/duplicate gene IDs, non-count
expression values, contrast labels containing spaces, and deriving a sample
group table from series matrix metadata aligned to supplementary counts.
"""

import csv
import gzip
import json
from pathlib import Path

from bioa.agent.planner import match_inputs_with_llm
from bioa.core.config import Settings
from bioa.execution.discovery import describe_file
from bioa.execution.geo_metadata import derive_group_table
from bioa.execution.preflight import profile_contract_inputs
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

GSMS = [f"GSM{100 + i}" for i in range(6)]
TITLES = [
    "S1- DCIS fibroblast",
    "S2- DCIS fibroblast",
    "S3- DCIS fibroblast",
    "S4- IDC fibroblast",
    "S5- IDC fibroblast",
    "S6- IDC fibroblast",
]
GROUPS = ["DCIS fibroblast"] * 3 + ["IDC fibroblast"] * 3


def _series_matrix_text() -> str:
    def row(prefix: str, values: list[str]) -> str:
        return prefix + "\t" + "\t".join(f'"{v}"' for v in values)
    lines = [
        "!Series_title\t\"Supplementary-only test series\"",
        row("!Sample_geo_accession", GSMS),
        row("!Sample_title", TITLES),
        row("!Sample_source_name_ch1", ["breast"] * 6),
        row("!Sample_characteristics_ch1", [f"cell subtype: {g}" for g in GROUPS]),
        "!series_matrix_table_begin",
        row("ID_REF", GSMS),
        "!series_matrix_table_end",
    ]
    return "\n".join(lines) + "\n"


def _write_series_matrix(path: Path) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(_series_matrix_text())


def _write_counts_gz(path: Path) -> None:
    genes = [f"g{i:02d}" for i in range(1, 61)]
    header = ["gene_name", *TITLES]
    rows: list[list[str]] = []
    # Two rows with literal NA gene symbols.
    rows.append(["NA", *["50.5"] * 6])
    rows.append(["NA", *["20.25"] * 6])
    for idx, gene in enumerate(genes):
        values = []
        for col, group in enumerate(GROUPS):
            base = 10.0 + idx * 0.5 + col * 0.25
            if gene == "g01" and group == "DCIS fibroblast":
                base *= 4
            if gene == "g02" and group == "IDC fibroblast":
                base *= 4
            values.append(f"{base:.4f}")
        rows.append([gene, *values])
    # Duplicate gene symbol later in the file, split counts across two rows.
    rows.append(["g01", *["5.25"] * 6])
    # UTF-8 BOM in the counts file, like the real GSE228582 supplementary file.
    with gzip.open(path, "wt", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


def test_extract_auto_heals_transposed_supplementary_counts(tmp_path):
    """A transposed counts file (samples as rows) is self-corrected by the skill."""
    registry = discover(SKILLS_DIR)
    sm = tmp_path / "GSE_test_series_matrix.txt.gz"
    _write_series_matrix(sm)
    counts = tmp_path / "transposed_counts.tsv.gz"
    genes = [f"ENSG{i:011d}.1" for i in range(1, 61)]
    with gzip.open(counts, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        writer.writerow(["gene", *genes])
        for col, title in enumerate(TITLES):
            writer.writerow([title, *[str(10 + col + i) for i in range(60)]])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "extract_transposed")
    result = run_skill(
        registry.get("geo_series_matrix_extract"),
        inputs={"series_matrix": sm, "counts": counts},
        params={"group_field": "cell subtype"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "extract_summary.json").read_text())
    assert summary["n_features"] == 60
    assert summary["n_samples"] == 6
    assert summary["sample_alignment"]["n_matched"] == 6
    assert any("auto-transposed" in str(w) for w in summary["warnings"])


def test_extract_accepts_supplementary_counts_and_aligns_titles(tmp_path):
    registry = discover(SKILLS_DIR)
    sm = tmp_path / "GSE_test_series_matrix.txt.gz"
    _write_series_matrix(sm)
    counts = tmp_path / "suppl_counts.csv.gz"
    _write_counts_gz(counts)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "extract_counts")
    result = run_skill(
        registry.get("geo_series_matrix_extract"),
        inputs={"series_matrix": sm, "counts": counts},
        params={"group_field": "cell subtype", "expression_source": "auto"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    names = {a.artifact for a in result.artifacts}
    assert {"counts", "group", "sample_metadata", "characteristics_fields"} <= names
    summary = json.loads((ws.outputs / "extract_summary.json").read_text())
    assert summary["expression_source"] == "supplementary_counts"
    assert summary["expression"]["present"] is True
    assert summary["expression"]["all_integer"] is False
    assert summary["n_features"] == 60
    assert summary["sample_alignment"]["source"] == "title"
    assert summary["sample_alignment"]["n_matched"] == 6
    assert summary["gene_cleaning"]["dropped_missing_ids"] == 2
    assert summary["gene_cleaning"]["deduped_ids"] == 1
    assert summary["group"]["sample_id_source"] == "title"
    assert summary["group"]["groups"] == {
        "DCIS fibroblast": 3,
        "IDC fibroblast": 3,
    }
    with (ws.outputs / "expression_matrix.csv").open() as fh:
        rows = list(csv.reader(fh))
    assert rows[0][0] == "ID_REF"
    assert rows[0][1:] == TITLES
    assert len(rows) - 1 == 60
    with (ws.outputs / "group_table.csv").open() as fh:
        group_rows = list(csv.DictReader(fh))
    assert [r["sample"] for r in group_rows] == TITLES

    # duplicate_gene_policy=first keeps the first occurrence instead of summing.
    ws2 = TaskWorkspace.create(tmp_path / "ws2", "p", "extract_first")
    result2 = run_skill(
        registry.get("geo_series_matrix_extract"),
        inputs={"series_matrix": sm, "counts": counts},
        params={
            "group_field": "cell subtype",
            "duplicate_gene_policy": "first",
        },
        workspace=ws2,
    )
    assert result2.ok, result2.stderr
    summary2 = json.loads((ws2.outputs / "extract_summary.json").read_text())
    assert summary2["gene_cleaning"]["duplicate_gene_policy"] == "first"
    # With expression present, requested GSM alignment also works.
    ws3 = TaskWorkspace.create(tmp_path / "ws3", "p", "extract_gsm")
    result3 = run_skill(
        registry.get("geo_series_matrix_extract"),
        inputs={"series_matrix": sm, "counts": counts},
        params={"group_field": "cell subtype", "sample_id_source": "gsm"},
        workspace=ws3,
    )
    assert not result3.ok  # counts columns are titles, not GSM -> clean error
    assert "cannot align" in result3.stderr


def test_extract_metadata_only_series_matrix_and_group_field(tmp_path):
    registry = discover(SKILLS_DIR)
    sm = tmp_path / "GSE_test_series_matrix.txt.gz"
    _write_series_matrix(sm)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "extract")
    result = run_skill(
        registry.get("geo_series_matrix_extract"),
        inputs={"series_matrix": sm},
        params={"group_field": "cell subtype"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    names = {a.artifact for a in result.artifacts}
    assert "sample_metadata" in names
    assert "characteristics_fields" in names
    assert "group" in names
    assert "counts" not in names  # no expression rows -> optional counts omitted
    summary = json.loads((ws.outputs / "extract_summary.json").read_text())
    assert summary["expression_present"] is False
    assert summary["expression"]["present"] is False
    assert summary["n_samples"] == 6
    assert summary["n_features"] == 0
    assert summary["group"]["present"] is True
    assert summary["group"]["field"] == "cell subtype"
    assert summary["group"]["sample_id_source"] == "title"
    assert summary["group"]["groups"] == {
        "DCIS fibroblast": 3,
        "IDC fibroblast": 3,
    }
    with (ws.outputs / "group_table.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["sample"] for r in rows] == TITLES
    assert any("no expression table" in w for w in summary["warnings"])


def test_de_tolerates_na_and_duplicate_genes_and_space_labels(tmp_path):
    registry = discover(SKILLS_DIR)
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    _write_counts_gz(tmp_path / "tmp_counts.csv.gz")
    with gzip.open(tmp_path / "tmp_counts.csv.gz", "rt", encoding="utf-8-sig") as src:
        counts.write_text(src.read(), encoding="utf-8")
    with group.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for title, grp in zip(TITLES, GROUPS):
            writer.writerow([title, grp])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "de")
    # Default strict policy: duplicate gene IDs block unless reliable gene
    # annotation + explicit duplicate_gene_policy are supplied.
    result_blocked = run_skill(
        registry.get("differential_expression"),
        inputs={"counts": counts, "group": group},
        params={
            "contrast": "DCIS_fibroblast_vs_IDC_fibroblast",
            "method": "edger",
            "expression_type": "other",
        },
        workspace=TaskWorkspace.create(tmp_path / "ws_blocked", "p", "de_blocked"),
    )
    assert not result_blocked.ok
    assert "duplicate gene IDs detected" in result_blocked.stderr
    assert not (tmp_path / "ws_blocked" / "outputs" / "de_summary.json").exists()

    annotation = tmp_path / "gene_annotation.csv"
    with annotation.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene_id", "feature_id", "start", "end", "gene_symbol"])
        w.writerow(["g01", "g01_feature_a", "1", "100", "GENE01"])
        w.writerow(["g01", "g01_feature_b", "200", "300", "GENE01"])
    result = run_skill(
        registry.get("differential_expression"),
        inputs={"counts": counts, "group": group, "gene_annotation": annotation},
        params={
            "contrast": "DCIS_fibroblast_vs_IDC_fibroblast",
            "method": "edger",
            "expression_type": "other",
            "duplicate_gene_policy": "sum",
        },
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert "dropped 2 row(s) with missing/NA gene IDs" in result.stderr
    assert "aggregated 1 duplicated gene ID row(s)" in result.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    # Explicit method=edger is respected even though the matrix is non-counts,
    # with a risk warning instead of silently switching to limma.
    assert summary["method"] == "edger"
    assert summary["requested_method"] == "edger"
    assert summary["inference_type"] == "exploratory"
    assert any("非 counts" in w and "edger" in w for w in summary["warnings"])
    assert summary["treatment"] == "DCIS fibroblast"
    assert summary["control"] == "IDC fibroblast"
    assert summary["n_tested"] == 60
    with (ws.outputs / "DE_result.csv").open() as fh:
        genes = [r["gene"] for r in csv.DictReader(fh)]
    assert len(genes) == len(set(genes))
    assert all(g and g != "NA" for g in genes)


def test_preflight_and_adaptation_for_gse_like_counts(tmp_path):
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    counts = tmp_path / "raw_counts.csv.gz"
    _write_counts_gz(counts)
    group = tmp_path / "group.csv"
    with group.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for title, grp in zip(TITLES, GROUPS):
            writer.writerow([title, grp])
    report = profile_contract_inputs(contract, {"counts": counts, "group": group})
    # Duplicate gene IDs block by default; no unconditional sum aggregation.
    assert report["status"] == "blocked"
    c_res = report["inputs"]["counts"]
    ops = [op["op"] for op in c_res["plan"]]
    assert "drop_blank_rows" in ops
    assert "dedupe_first_column_sum" not in ops
    assert c_res["observed"]["n_rows"] == 63
    codes = {issue["code"] for issue in c_res["issues"]}
    assert {"missing_gene_ids", "duplicate_gene_ids"} <= codes
    assert any(i["code"] == "duplicate_gene_ids" and i["severity"] == "block" for i in c_res["issues"])


def test_llm_input_matcher_rejects_series_matrix_for_group(tmp_path):
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    sm = tmp_path / "GSE_test_series_matrix.txt"
    sm.write_text(_series_matrix_text(), encoding="utf-8")
    counts = tmp_path / "counts.csv.gz"
    _write_counts_gz(counts)
    files = [
        describe_file(sm),
        describe_file(counts),
    ]
    files = [f for f in files if f is not None]

    class Provider:
        def complete_json(self, system, user):
            return json.dumps(
                {
                    "mapping": {
                        "counts": counts.name,
                        "group": sm.name,
                    }
                }
            )

    matched, note = match_inputs_with_llm(
        contract, files, Provider(), only_keys=["counts", "group"]
    )
    assert matched.get("counts") == str(counts.resolve())
    assert "group" not in matched
    assert note and "incompatible" in note and sm.name in note


def test_derive_group_and_end_to_end_rules_flow(tmp_path):
    # Direct helper check: align titles to counts columns even with a small
    # whitespace difference.
    sm = tmp_path / "GSE_test_series_matrix.txt.gz"
    _write_series_matrix(sm)
    counts = tmp_path / "counts.csv.gz"
    _write_counts_gz(counts)
    info, error = derive_group_table(
        sm,
        counts,
        tmp_path / "derived_group.csv",
        contrast="DCIS_fibroblast_vs_IDC_fibroblast",
    )
    assert error is None and info is not None
    assert info["group_field"] == "cell subtype"
    assert info["sample_id_source"] == "!Sample_title"
    assert info["groups"] == {"DCIS fibroblast": 3, "IDC fibroblast": 3}

    # End-to-end service flow: data directory with series matrix + counts but
    # no explicit group table; the agent derives group from metadata.
    data_dir = tmp_path / "data_root"
    data_dir.mkdir()
    _write_series_matrix(data_dir / "GSE_test_series_matrix.txt.gz")
    _write_counts_gz(data_dir / "raw_counts.csv.gz")
    settings = Settings(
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
    init_runtime(settings)
    project = create_project("geo_supp", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 DCIS fibroblast 和 IDC fibroblast 做差异分析，分组用 cell subtype",
        settings=settings,
    )
    # Raw supplementary counts contain duplicate g01 -> strict BLOCKER before
    # execution; no silent dedupe.
    assert turn.state == "interview", turn.assistant
    assert "重复基因" in turn.assistant or "duplicate_gene" in turn.assistant

    # With duplicate-free counts the same end-to-end group-derivation flow
    # still completes (regression coverage retained).
    clean_dir = tmp_path / "data_clean"
    clean_dir.mkdir()
    _write_series_matrix(clean_dir / "GSE_test_series_matrix.txt.gz")
    with gzip.open(data_dir / "raw_counts.csv.gz", "rt", encoding="utf-8-sig") as src:
        reader = list(csv.reader(src))
    header, body = reader[0], reader[1:]
    dedup_body = []
    seen = set()
    for row in body:
        gid = row[0].strip()
        if not gid or gid.upper() == "NA" or gid in seen:
            continue
        seen.add(gid)
        dedup_body.append(row)
    with gzip.open(clean_dir / "raw_counts.csv.gz", "wt", encoding="utf-8", newline="") as dst:
        writer = csv.writer(dst)
        writer.writerow(header)
        writer.writerows(dedup_body)
    init_runtime(settings)
    project2 = create_project("geo_supp_clean", str(clean_dir))
    turn = send_message(
        project2.id,
        content="比较 DCIS fibroblast 和 IDC fibroblast 做差异分析，分组用 cell subtype",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "differential_expression"
    assert turn.proposal["params"]["contrast"] == "DCIS fibroblast_vs_IDC fibroblast"
    assert turn.proposal["params"]["expression_type"] == "other"
    group_path = turn.proposal["inputs"]["group"]
    assert Path(group_path).name == "group_from_series_matrix.csv"
    ops = {
        op["op"]
        for rec in turn.proposal.get("adaptation", [])
        for op in rec.get("ops", [])
    }
    assert "drop_blank_rows" in ops or not ops
    assert "derived group table" in (turn.note or "")

    turn = send_message(project2.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    summary = turn.execution["summary"]
    assert summary["method"] == "limma"
    assert summary["inference_type"] == "exploratory"
    assert summary["n_tested"] == 60
    assert {"de_result", "de_summary", "volcano"} <= {
        a["artifact"] for a in turn.artifacts
    }


def test_extract_skill_with_counts_and_generic_handoff(tmp_path):
    data_dir = tmp_path / "data_root"
    data_dir.mkdir()
    _write_series_matrix(data_dir / "GSE_test_series_matrix.txt.gz")
    _write_counts_gz(data_dir / "raw_counts.csv.gz")
    settings = Settings(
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
    init_runtime(settings)
    registry = discover(SKILLS_DIR)
    handoff = registry.get("geo_series_matrix_extract").handoff
    assert handoff and handoff[0].skill == "differential_expression"
    assert handoff[0].inputs["counts"] == "counts"
    assert handoff[0].inputs["group"] == "group"

    project = create_project("geo_handoff", str(data_dir))
    turn = send_message(
        project.id,
        content="把 series matrix 拆分成表达矩阵和样本元数据，并按 cell subtype 字段生成分组表",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "geo_series_matrix_extract"
    assert turn.proposal["params"]["group_field"] == "cell subtype"
    assert Path(turn.proposal["inputs"]["counts"]).name == "counts.csv"  # adapted copy
    ops = {
        op["op"]
        for rec in turn.proposal.get("adaptation", [])
        for op in rec.get("ops", [])
    }
    # GEO extract aggregates duplicate IDs internally under its explicit,
    # auditable duplicate_gene_policy config; no global adapter dedupe op.
    assert "drop_blank_rows" in ops
    assert "dedupe_first_column_sum" not in ops
    assert turn.proposal["params"].get("duplicate_gene_policy", "sum") in {"sum", "first", "mean"}

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    artifacts = {a["artifact"]: a["path"] for a in turn.artifacts}
    assert {"counts", "group", "sample_metadata"} <= set(artifacts)
    summary = turn.execution["summary"]
    assert summary["expression_source"] == "supplementary_counts"
    assert summary["sample_alignment"]["source"] == "title"
    assert summary["group"]["groups"] == {
        "DCIS fibroblast": 3,
        "IDC fibroblast": 3,
    }
    # Generic handoff prepared the downstream DE task and asked for contrast.
    assert "下一步可以直接续接 differential_expression" in turn.assistant
    assert "contrast" in turn.assistant

    turn = send_message(
        project.id,
        content="比较 DCIS fibroblast 和 IDC fibroblast 做差异分析，用 edger",
        settings=settings,
    )
    # Step 1 policy: count-based edger/DEseq2 on non-count input is blocked
    # pre-execution unless the user explicitly confirms an exploratory override.
    assert turn.skill == "differential_expression"
    assert turn.state == "interview", turn.assistant
    assert turn.proposal is None
    assert "limma" in turn.assistant and "edger" in turn.assistant.lower()

    turn = send_message(project.id, content="改用 limma", settings=settings)
    assert turn.skill == "differential_expression"
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal["inputs"]["counts"] == artifacts["counts"]
    assert turn.proposal["inputs"]["group"] == artifacts["group"]
    assert turn.proposal["params"]["contrast"] == "DCIS fibroblast_vs_IDC fibroblast"
    assert turn.proposal["params"]["expression_type"] == "other"
    assert turn.proposal["params"]["method"] == "limma"
    assert turn.proposal["params"]["inference_type"] == "exploratory"
    assert any(
        "非 counts" in warning
        for warning in turn.proposal.get("warnings", [])
    )

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    assert turn.execution["summary"]["method"] == "limma"
    assert turn.execution["summary"]["n_tested"] == 60
    assert turn.execution["summary"]["inference_type"] == "exploratory"
