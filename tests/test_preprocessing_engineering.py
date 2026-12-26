"""Regression tests for the deterministic preprocessing engineering layer.

Covers:
- corrective format handling for non-conforming inputs (XLSX conversion,
  legacy .xls advice, wide group tables normalized before subsetting);
- generalized subset selection across generic metadata/traits tables and
  generic expression matrices (not only counts_matrix + sample_group_table);
- actionable remediation advice for blocked data-quality defects;
- single-group / ambiguous group-subset language parsing + clarification;
- proactive skill proposal after preprocessing with recorded selection.
"""

from __future__ import annotations

import csv
import sys
import zipfile
from pathlib import Path

import pytest

from bioa.core.config import Settings
from bioa.data.group_table import (
    group_subset_clarification,
    parse_group_selection_text,
    wants_group_subset,
)
from bioa.data.preprocessing import (
    apply_sample_selection,
    build_selection_scope,
    inspect_input_roles,
)
from bioa.data.selection import build_sample_selection
from bioa.execution.preflight import prepare_input_adaptation
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover
from bioa.ui import render as R
from bioa.ui.widgets import renderable_to_text

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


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


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


def _write_xlsx(path: Path, header: list[str], rows: list[list[str]]) -> None:
    def col_name(index: int) -> str:
        name = ""
        index += 1
        while index:
            index, rem = divmod(index - 1, 26)
            name = chr(65 + rem) + name
        return name

    import xml.sax.saxutils as sx

    sheet_rows = []
    for r_idx, row in enumerate([header, *rows], start=1):
        cells = "".join(
            f'<c r="{col_name(c_idx)}{r_idx}" t="inlineStr">'
            f"<is><t>{sx.escape(str(value))}</t></is></c>"
            for c_idx, value in enumerate(row)
        )
        sheet_rows.append(f'<row r="{r_idx}">{cells}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>" + "".join(sheet_rows) + "</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="Sheet1" sheetId="1"/></sheets></workbook>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
        zf.writestr("xl/workbook.xml", workbook)


def _counts_rows(header: list[str], n_genes: int = 12) -> list[list[str]]:
    n_samples = len(header) - 1
    return [
        [f"g{i:02d}", *[str(20 + i + j) for j in range(n_samples)]]
        for i in range(1, n_genes + 1)
    ]


def test_single_group_and_group_count_phrases_parse_as_subsets():
    groups = ["Cancer", "Benign", "Surveillance"]
    for text in (
        "只分析 Cancer 组的数据做PCA",
        "使用 Cancer 组的数据做PCA",
        "指定 Cancer 组",
        "筛选 Cancer 组做质控",
    ):
        selection = parse_group_selection_text(text, groups)
        assert selection is not None, text
        assert selection["keep_groups"] == ["Cancer"], text

    two_groups = parse_group_selection_text("分析 Cancer 和 Benign 两组数据", groups)
    assert two_groups is not None
    assert two_groups["keep_groups"] == ["Cancer", "Benign"]

    # Ordinary contrast wording must still not trigger a sample subset.
    assert parse_group_selection_text("比较 Cancer 和 Benign 做差异分析", groups) is None

    combined = build_sample_selection(
        "只保留 Cancer 组的数据并排除 ST-3",
        available_groups=groups,
        available_samples=["ST-1", "ST-2", "ST-3", "ST-4"],
        groups={"Cancer": ["ST-1", "ST-2", "ST-3"], "Benign": ["ST-4"]},
    )
    assert combined is not None
    assert combined["keep_groups"] == ["Cancer"]
    assert combined["keep_samples"] == ["ST-1", "ST-2"]


def test_ambiguous_group_subset_asks_which_groups_to_keep():
    groups = ["Cancer", "Benign", "Surveillance"]
    assert wants_group_subset("只分析其中两个分组") is True
    question = group_subset_clarification("只分析其中两个分组", groups)
    assert question is not None
    assert "Cancer" in question and "Benign" in question and "Surveillance" in question
    # Naming the groups resolves the request (or is a no-op), no clarification.
    assert group_subset_clarification("只分析 Cancer 和 Benign 两组", groups) is None
    assert group_subset_clarification("使用全部样本", groups) is None


def test_xlsx_counts_are_converted_and_subset_before_skill_adaptation(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    counts_xlsx = tmp_path / "counts.xlsx"
    _write_xlsx(
        counts_xlsx,
        ["gene", *samples],
        _counts_rows(["gene", *samples]),
    )
    group_csv = tmp_path / "group.csv"
    _write_csv(
        group_csv,
        ["sample", "group"],
        [
            [s, "Cancer" if idx < 4 else "Benign"]
            for idx, s in enumerate(samples)
        ],
    )
    selection = {
        "schema": "bioa.sample_selection/v1",
        "keep_groups": ["Cancer"],
        "excluded_groups": ["Benign"],
    }
    out = prepare_input_adaptation(
        contract,
        {"counts": counts_xlsx, "group": group_csv},
        tmp_path / "normalized",
        enforce_method_safety=False,
        sample_selection=selection,
    )
    assert out["status"] == "adapted", out.get("question")
    records = out.get("records") or []
    ops = [op.get("op") for rec in records for op in rec.get("ops") or []]
    assert any(rec.get("selection") for rec in records)
    counts_path = Path(out["paths"]["counts"])
    group_path = Path(out["paths"]["group"])
    assert counts_path.suffix == ".csv"
    assert counts_path.read_text(encoding="utf-8").splitlines()[0] == "gene,S1,S2,S3,S4"
    group_lines = group_path.read_text(encoding="utf-8").splitlines()
    assert len(group_lines) == 5 and "Benign" not in "\n".join(group_lines)
    assert "transcode_text" in ops or counts_path.suffix == ".csv"


def test_legacy_xls_is_blocked_with_actionable_advice(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    bad_xls = tmp_path / "counts.xls"
    bad_xls.write_bytes(b"legacy binary")
    group = tmp_path / "group.csv"
    _write_csv(group, ["sample", "group"], [["S1", "A"], ["S2", "B"]])
    out = prepare_input_adaptation(
        contract,
        {"counts": bad_xls, "group": group},
        tmp_path / "normalized",
        enforce_method_safety=False,
    )
    assert out["status"] == "blocked"
    question = out.get("question") or ""
    assert "旧版 .xls" in question
    assert "处理建议" in question
    assert "另存为 .xlsx" in question


def test_wide_group_table_is_normalized_before_subset_selection(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    counts = tmp_path / "counts.csv"
    _write_csv(counts, ["gene", *samples], _counts_rows(["gene", *samples]))
    wide = tmp_path / "group_wide.csv"
    _write_csv(
        wide,
        ["group", *samples],
        [
            ["Cancer", "1", "1", "1", "0", "0", "0"],
            ["Benign", "0", "0", "0", "1", "1", "1"],
        ],
    )
    out = prepare_input_adaptation(
        contract,
        {"counts": counts, "group": wide},
        tmp_path / "normalized",
        enforce_method_safety=False,
        sample_selection={"keep_groups": ["Cancer"]},
    )
    assert out["status"] == "adapted", out.get("question")
    group_path = Path(out["paths"]["group"])
    counts_path = Path(out["paths"]["counts"])
    assert group_path.read_text(encoding="utf-8").splitlines() == [
        "sample,group",
        "S1,Cancer",
        "S2,Cancer",
        "S3,Cancer",
    ]
    assert counts_path.read_text(encoding="utf-8").splitlines()[0] == (
        "gene,S1,S2,S3"
    )
    ops = [op.get("op") for rec in out["records"] for op in rec.get("ops") or []]
    assert "melt_group_indicator" in ops
    assert "filter_rows" in ops


def test_generic_metadata_and_counts_subset_for_batch_correction(tmp_path):
    contract = discover(SKILLS_DIR).get("batch_correction")
    samples = [f"S{i}" for i in range(1, 9)]
    counts = tmp_path / "counts.csv"
    metadata = tmp_path / "metadata.csv"
    _write_csv(counts, ["gene", *samples], _counts_rows(["gene", *samples]))
    _write_csv(
        metadata,
        ["sample", "batch", "group"],
        [
            [s, "batch1" if i < 4 else "batch2", "A" if i < 3 else ("B" if i < 6 else "C")]
            for i, s in enumerate(samples)
        ],
    )
    inputs = {"counts": counts, "metadata": metadata}
    roles = {r.key: r for r in inspect_input_roles(contract, inputs)}
    assert roles["counts"].kind == "matrix"
    assert roles["metadata"].kind == "group_table"
    scope = build_selection_scope(contract, inputs)
    assert scope["available_groups"] == ["A", "B", "C"]

    mapping, records, info = apply_sample_selection(
        contract,
        inputs,
        tmp_path / "normalized",
        {"keep_groups": ["A", "B"]},
    )
    assert info is not None and info["keep_groups"] == ["A", "B"]
    assert info["excluded_groups"] == ["C"]
    assert info["n_samples_selected"] == 6
    meta_out = Path(mapping["metadata"])
    counts_out = Path(mapping["counts"])
    meta_lines = meta_out.read_text(encoding="utf-8").splitlines()
    assert meta_lines[0] == "sample,batch,group"  # extra metadata preserved
    assert len(meta_lines) == 7  # header + 6 samples
    assert "C" not in {line.split(",")[2] for line in meta_lines[1:]}
    assert counts_out.read_text(encoding="utf-8").splitlines()[0] == (
        "gene,S1,S2,S3,S4,S5,S6"
    )
    by_input = {rec["input"]: rec for rec in records}
    assert by_input["metadata"]["ops"][0]["op"] == "filter_rows"
    assert by_input["counts"]["ops"][0]["op"] == "select_columns"


def test_generic_expression_matrix_and_traits_subset_for_wgcna(tmp_path):
    contract = discover(SKILLS_DIR).get("wgcna_coexpression")
    samples = [f"S{i}" for i in range(1, 7)]
    expression = tmp_path / "expression.csv"
    traits = tmp_path / "traits.csv"
    _write_csv(expression, ["gene", *samples], _counts_rows(["gene", *samples]))
    _write_csv(
        traits,
        ["sample", "Group"],
        [[s, "Cancer" if i < 3 else "Benign"] for i, s in enumerate(samples)],
    )
    inputs = {"expression": expression, "traits": traits}
    roles = {r.key: r for r in inspect_input_roles(contract, inputs)}
    assert roles["expression"].kind == "matrix"
    assert roles["traits"].kind == "group_table"

    mapping, records, info = apply_sample_selection(
        contract,
        inputs,
        tmp_path / "normalized",
        {"keep_groups": ["Cancer"]},
    )
    assert info is not None and info["keep_groups"] == ["Cancer"]
    assert Path(mapping["expression"]).read_text(encoding="utf-8").splitlines()[0] == (
        "gene,S1,S2,S3"
    )
    trait_lines = Path(mapping["traits"]).read_text(encoding="utf-8").splitlines()
    assert trait_lines == ["sample,Group", "S1,Cancer", "S2,Cancer", "S3,Cancer"]
    assert {rec["input"] for rec in records} == {"expression", "traits"}


def test_group_selection_without_metadata_blocks_with_advice(tmp_path):
    contract = discover(SKILLS_DIR).get("normalize_expression")
    counts = tmp_path / "counts.csv"
    _write_csv(counts, ["gene", "S1", "S2", "S3"], _counts_rows(["gene", "S1", "S2", "S3"]))
    out = prepare_input_adaptation(
        contract,
        {"counts": counts},
        tmp_path / "normalized",
        enforce_method_safety=False,
        sample_selection={"keep_groups": ["Cancer"]},
    )
    assert out["status"] == "blocked"
    question = out.get("question") or ""
    assert "未找到可识别的分组表" in question
    assert "处理建议" in question
    assert "样本 ID" in question


def test_blocked_data_quality_issues_include_specific_advice(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    counts = tmp_path / "counts_missing.csv"
    rows = _counts_rows(["gene", "S1", "S2", "S3", "S4"])
    rows[1][2] = "NA"
    _write_csv(counts, ["gene", "S1", "S2", "S3", "S4"], rows)
    group = tmp_path / "group.csv"
    _write_csv(
        group,
        ["sample", "group"],
        [["S1", "A"], ["S2", "A"], ["S3", "B"], ["S4", "B"]],
    )
    out = prepare_input_adaptation(
        contract,
        {"counts": counts, "group": group},
        tmp_path / "normalized",
        enforce_method_safety=False,
    )
    assert out["status"] == "blocked"
    question = out.get("question") or ""
    assert "缺失" in question or "NA" in question
    assert "处理建议" in question
    assert "不会静默填补" in question or "不会自动" in question

    # Duplicate gene IDs: explicit policy + annotation advice.
    counts_dup = tmp_path / "counts_dup.csv"
    rows_dup = _counts_rows(["gene", "S1", "S2", "S3", "S4"], n_genes=4)
    rows_dup[1][0] = rows_dup[0][0]
    _write_csv(counts_dup, ["gene", "S1", "S2", "S3", "S4"], rows_dup)
    out_dup = prepare_input_adaptation(
        contract,
        {"counts": counts_dup, "group": group},
        tmp_path / "normalized_dup",
        enforce_method_safety=False,
    )
    assert out_dup["status"] == "blocked"
    q = out_dup.get("question") or ""
    assert "重复基因" in q
    assert "duplicate_gene_policy" in q
    assert "gene_annotation" in q


def test_chat_group_subset_proactively_builds_preprocessed_skill_proposal(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    samples = [f"S{i}" for i in range(1, 7)]
    _write_csv(
        data_dir / "counts.csv",
        ["gene", *samples],
        _counts_rows(["gene", *samples]),
    )
    _write_csv(
        data_dir / "metadata.csv",
        ["sample", "batch", "group"],
        [
            [s, "b1" if i < 3 else "b2", "Cancer" if i < 3 else "Benign"]
            for i, s in enumerate(samples)
        ],
    )
    project = create_project("batch_subset", str(data_dir))
    turn = send_message(
        project.id,
        content="只保留 Cancer 组，对 counts 做批次校正",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "batch_correction"
    assert turn.proposal is not None
    selection = turn.proposal["sample_selection"]
    assert selection["keep_groups"] == ["Cancer"]
    assert selection["preprocessing_stage"] == "subset_selection"
    counts_path = Path(turn.proposal["inputs"]["counts"])
    metadata_path = Path(turn.proposal["inputs"]["metadata"])
    assert counts_path.read_text(encoding="utf-8").splitlines()[0] == "gene,S1,S2,S3"
    meta_lines = metadata_path.read_text(encoding="utf-8").splitlines()
    assert len(meta_lines) == 4
    assert all("Benign" not in line for line in meta_lines)
    adaptation = turn.proposal.get("adaptation") or []
    assert any(rec.get("selection") for rec in adaptation)


def test_chat_ambiguous_group_subset_asks_for_group_names(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    samples = [f"S{i}" for i in range(1, 7)]
    _write_csv(data_dir / "counts.csv", ["gene", *samples], _counts_rows(["gene", *samples]))
    _write_csv(
        data_dir / "metadata.csv",
        ["sample", "batch", "group"],
        [
            [s, "b1" if i < 3 else "b2", "Cancer" if i < 3 else "Benign"]
            for i, s in enumerate(samples)
        ],
    )
    project = create_project("ambiguous_subset", str(data_dir))
    turn = send_message(
        project.id,
        content="只分析其中两个分组做批次校正",
        settings=settings,
    )
    assert turn.proposal is None
    assert "当前数据包含分组" in turn.assistant
    assert "Cancer" in turn.assistant and "Benign" in turn.assistant


def test_proposal_renderer_shows_subset_preprocessing(tmp_path):
    proposal = {
        "skill": "explore_data",
        "inputs": {"counts": "/tmp/counts.csv", "group": "/tmp/group.csv"},
        "params": {},
        "defaults_applied": [],
        "sample_selection": {
            "schema": "bioa.sample_selection/v1",
            "keep_groups": ["Cancer", "Benign"],
            "excluded_groups": ["Surveillance"],
        },
    }
    text = renderable_to_text(R.proposal_renderable(proposal), width=120)
    assert "样本筛选" in text
    assert "保留分组 Cancer、Benign" in text
    assert "预处理" in text
    assert "认证技能" in text


def test_chat_differential_expression_two_group_subset_uses_filtered_inputs(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "de_data"
    data_dir.mkdir()
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    groups = ["A", "A", "B", "B", "C", "C"]
    _write_csv(
        data_dir / "counts.csv",
        ["gene", *samples],
        [
            [f"g{i:02d}", *[str(80 + i * 3 + j) for j in range(len(samples))]]
            for i in range(1, 21)
        ],
    )
    _write_csv(
        data_dir / "group.csv",
        ["sample", "group"],
        [[s, g] for s, g in zip(samples, groups)],
    )
    project = create_project("de_subset", str(data_dir))
    turn = send_message(
        project.id,
        content="只保留 A 和 B 组做差异分析，比较 A 和 B",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "differential_expression"
    assert turn.proposal is not None
    assert turn.proposal["sample_selection"]["keep_groups"] == ["A", "B"]
    assert turn.proposal["params"]["contrast"] == "A_vs_B"
    counts_path = Path(turn.proposal["inputs"]["counts"])
    group_path = Path(turn.proposal["inputs"]["group"])
    assert counts_path.read_text(encoding="utf-8").splitlines()[0] == "gene,S1,S2,S3,S4"
    group_lines = group_path.read_text(encoding="utf-8").splitlines()
    assert len(group_lines) == 5
    assert "C" not in {line.split(",")[1] for line in group_lines[1:]}
