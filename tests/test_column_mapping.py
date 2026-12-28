"""Tests for BioA-side user-declared column mapping.

Skill code is fixed and expects specific input column names.  When a user
explicitly maps their data columns to the skill-required names (e.g.
``a1就是sab, a2就是abc, a3就是scd``), BioA deterministically renames columns on
a read-only-preserving normalized copy before skill validation/execution.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from bioa.core.config import Settings
from bioa.data.column_mapping import (
    apply_column_mapping,
    parse_column_mapping_text,
)
from bioa.execution.preflight import prepare_input_adaptation
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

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


def _write_clinical(path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["a1", "a2", "a3"])
        for idx in range(10):
            writer.writerow(
                [str(10 + idx * 3), str(idx % 2), "A" if idx < 5 else "B"]
            )


def test_parse_column_mapping_chinese_english_and_directions():
    expected = {"a1": "sab", "a2": "abc", "a3": "scd"}
    for text in (
        "a1就是sab, a2就是abc, a3就是scd",
        "a1就是sab a2就是abc a3就是scd",
        "a1对应sab，a2对应abc，a3对应scd",
        "将a1重命名为sab，把a2映射为abc，a3改为scd",
        "a1 -> sab; a2 => abc; a3 → scd",
        "rename a1 to sab, map a2 to abc, change a3 to scd",
        "a1 is sab, a2 means abc, a3 stands for scd",
        "列映射：a1=sab，a2=abc，a3=scd",
        "a1=sab, a2=abc, a3=scd",
    ):
        assert parse_column_mapping_text(text) == expected, text

    # Symmetric phrasing resolves against real headers: "sab就是a1" -> a1 -> sab.
    assert parse_column_mapping_text(
        "sab就是a1, abc就是a2", available_columns=["a1", "a2", "a3"]
    ) == {"a1": "sab", "a2": "abc"}
    assert parse_column_mapping_text(
        "time列对应a1, status列对应a2", available_columns=["a1", "a2", "a3"]
    ) == {"a1": "time", "a2": "status"}
    # "X作为<analysis>的<target>列" resolves to the target column, not the
    # analysis keyword right after "作为".
    assert parse_column_mapping_text(
        "请使用这个文件进行go分析，其中converted_id作为go分析的gene列",
        available_columns=["gene", "logFC", "padj", "converted_id"],
    ) == {"converted_id": "gene"}
    assert parse_column_mapping_text(
        "使用converted_id作为gene列进行分析",
        available_columns=["gene", "converted_id"],
    ) == {"converted_id": "gene"}
    # Replacing an existing column: both renames are extracted together.
    assert parse_column_mapping_text(
        "converted_id就是gene，之前的gene列改为ensembl，然后进行go分析",
        available_columns=["gene", "logFC", "padj", "converted_id"],
    ) == {"converted_id": "gene", "gene": "ensembl"}

    # Ordinal column references resolve against ordered actual headers.
    assert parse_column_mapping_text(
        "第一列是time，第二列就是status，第3列改为group",
        available_columns=["a1", "a2", "a3"],
    ) == {"a1": "time", "a2": "status", "a3": "group"}
    assert parse_column_mapping_text(
        "column 1 is time, column 2 is status",
        available_columns=["a1", "a2", "a3"],
    ) == {"a1": "time", "a2": "status"}

    # Ordinary prose / parameter assignments are not column mappings.
    for text in (
        "比较 treated 和 control 做差异分析",
        "使用a1就是sab后做PCA质控",
        "method=limma contrast=A_vs_B",
        "padj=0.05, lfc=1",
        "using a1 to do PCA",
    ):
        parsed = parse_column_mapping_text(text)
        if text.startswith("使用a1"):
            assert parsed == {"a1": "sab"}
        else:
            assert parsed is None, (text, parsed)


def test_apply_column_mapping_renames_copy_and_preserves_original(tmp_path):
    src = tmp_path / "raw.csv"
    _write_clinical(src)
    original = src.read_text(encoding="utf-8")

    mapping = {"a1": "sab", "a2": "abc", "a3": "scd"}
    updated, records, info = apply_column_mapping(
        {"table": src}, tmp_path / "out", mapping
    )
    out_path = Path(updated["table"])
    assert out_path.read_text(encoding="utf-8").splitlines()[0] == "sab,abc,scd"
    assert src.read_text(encoding="utf-8") == original
    assert records[0]["ops"] == [
        {"op": "rename_columns", "params": {"mapping": mapping}}
    ]
    assert records[0]["preprocessing_stage"] == "column_mapping"
    assert info["schema"] == "bioa.column_mapping/v1"
    assert info["mapping"] == mapping


def test_apply_column_mapping_blocks_missing_source_or_resolves_target_conflict(tmp_path):
    src = tmp_path / "raw.csv"
    _write_clinical(src)
    with pytest.raises(ValueError, match="未找到待映射的源列"):
        apply_column_mapping({"table": src}, tmp_path / "out1", {"zz": "sab"})

    target_exists = tmp_path / "with_target.csv"
    with target_exists.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["a1", "sab"])
        writer.writerow(["1", "2"])
    # Existing target column is vacated to a deterministic `__original` name
    # so the user's explicit selection wins without touching the original file.
    updated, records, info = apply_column_mapping(
        {"table": target_exists}, tmp_path / "out2", {"a1": "sab"}
    )
    assert Path(updated["table"]).read_text(encoding="utf-8").splitlines()[0] == (
        "sab,sab__original"
    )
    assert target_exists.read_text(encoding="utf-8").splitlines()[0] == "a1,sab"
    assert info["conflicts"] == [
        {
            "input": "table",
            "existing_column": "sab",
            "renamed_to": "sab__original",
            "replaced_by": "sab",
        }
    ]

    # A chain resolves simultaneously without conflict records.
    chain = tmp_path / "chain.csv"
    with chain.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj", "converted_id"])
        writer.writerow(["ENSG1", "2", "1e-3", "1e-2", "CYP1A1"])
    updated, _records, info = apply_column_mapping(
        {"de_result": chain},
        tmp_path / "out3",
        {"converted_id": "gene", "gene": "ensembl"},
    )
    header = Path(updated["de_result"]).read_text(encoding="utf-8").splitlines()[0]
    assert header == "ensembl,logFC,pvalue,padj,gene"
    assert "conflicts" not in info


def test_preflight_applies_mapping_for_generic_and_profile_tables(tmp_path):
    registry = discover(SKILLS_DIR)
    survival = registry.get("survival_analysis")
    clinical = tmp_path / "clinical.csv"
    _write_clinical(clinical)

    out = prepare_input_adaptation(
        survival,
        {"clinical": clinical},
        tmp_path / "norm_survival",
        enforce_method_safety=False,
        column_mapping={"a1": "time", "a2": "status", "a3": "group"},
    )
    assert out["status"] == "adapted", out.get("question")
    assert out["column_mapping"]["mapping"] == {
        "a1": "time", "a2": "status", "a3": "group",
    }
    header = Path(out["paths"]["clinical"]).read_text(encoding="utf-8").splitlines()[0]
    assert header == "time,status,group"
    assert clinical.read_text(encoding="utf-8").splitlines()[0] == "a1,a2,a3"

    # Arbitrary skill-required names (e.g. sab/scd/abc) also work generically.
    arbitrary = prepare_input_adaptation(
        survival,
        {"clinical": clinical},
        tmp_path / "norm_arbitrary",
        enforce_method_safety=False,
        column_mapping={"a1": "sab", "a3": "scd", "a2": "abc"},
    )
    assert arbitrary["status"] == "adapted", arbitrary.get("question")
    header = Path(arbitrary["paths"]["clinical"]).read_text(encoding="utf-8").splitlines()[0]
    assert header == "sab,abc,scd"

    # Profile table input (sample_group_table requires sample/group).
    de = registry.get("differential_expression")
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    with counts.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "S1", "S2", "S3", "S4"])
        for i in range(1, 21):
            writer.writerow(
                [f"g{i:02d}", str(100 + i), str(110 + i), str(120 + i), str(130 + i)]
            )
    with group.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["a1", "a2"])
        writer.writerows([["S1", "A"], ["S2", "A"], ["S3", "B"], ["S4", "B"]])
    adapted = prepare_input_adaptation(
        de,
        {"counts": counts, "group": group},
        tmp_path / "norm_de",
        params={"contrast": "A_vs_B"},
        enforce_method_safety=False,
        column_mapping={"a1": "sample", "a2": "group"},
    )
    assert adapted["status"] in ("ok", "adapted"), adapted.get("question")
    group_out = Path(adapted["paths"].get("group") or adapted["recheck"]["inputs"]["group"]["path"])
    assert group_out.read_text(encoding="utf-8").splitlines()[0] == "sample,group"

    # Selecting an alternative gene column when a `gene` column already exists
    # (e.g. converted_id -> gene for GO enrichment) works and preserves the
    # original gene column as gene__original.
    enrichment = registry.get("enrichment_analysis")
    de_table = tmp_path / "converted_table.csv"
    with de_table.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["gene", "logFC", "pvalue", "padj", "converted_id", "mapping_status"]
        )
        for i in range(20):
            writer.writerow(
                [f"ENSG{i:05d}", "2.0", "1e-5", "1e-4", f"SYM{i}", "mapped"]
            )
    go = prepare_input_adaptation(
        enrichment,
        {"de_result": de_table},
        tmp_path / "norm_enrichment",
        enforce_method_safety=False,
        column_mapping={"converted_id": "gene"},
    )
    assert go["status"] in ("ok", "adapted"), go.get("question")
    gene_out = Path(
        go["paths"].get("de_result")
        or go["recheck"]["inputs"]["de_result"]["path"]
    )
    assert gene_out.read_text(encoding="utf-8").splitlines()[0].split(",") == [
        "gene", "logFC", "pvalue", "padj", "gene__original", "mapping_status",
    ]
    assert go["column_mapping"]["conflicts"][0]["renamed_to"] == "gene__original"


def test_chat_column_mapping_same_turn_and_proactive_confirmation(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    clinical = data_dir / "clinical.csv"
    _write_clinical(clinical)
    project = create_project("column_mapping_flow", str(data_dir))

    turn = send_message(
        project.id,
        content=(
            f"用 {clinical} 做生存分析，a1就是time，a2就是status，a3就是group"
        ),
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal is not None
    assert turn.proposal["column_mapping"]["mapping"] == {
        "a1": "time", "a2": "status", "a3": "group",
    }
    mapped_path = Path(turn.proposal["inputs"]["clinical"])
    assert mapped_path.read_text(encoding="utf-8").splitlines()[0] == (
        "time,status,group"
    )
    assert clinical.read_text(encoding="utf-8").splitlines()[0] == "a1,a2,a3"

    # Proactive confirmation: without a mapping, BioA checks the input headers
    # before proposing/running the analysis and asks the user to confirm the
    # suggested mapping using the real headers and value examples.
    second_root = tmp_path / "second"
    second_root.mkdir()
    settings2 = _settings(second_root)
    init_runtime(settings2)
    data2 = second_root / "data2"
    data2.mkdir(parents=True)
    clinical2 = data2 / "clinical.csv"
    _write_clinical(clinical2)
    project2 = create_project("column_mapping_proactive", str(data2))

    first = send_message(
        project2.id, content="用 clinical.csv 做生存分析", settings=settings2
    )
    assert first.state == "interview", first.assistant
    assert first.question and "实际列名：a1、a2、a3" in first.question
    assert "time" in first.question and "status" in first.question
    assert "a1 → time" in first.question and "a2 → status" in first.question
    assert "确认映射" in first.question

    confirmed = send_message(project2.id, content="确认映射", settings=settings2)
    assert confirmed.state == "awaiting_execution_approval", confirmed.assistant
    assert confirmed.skill == "survival_analysis"
    assert confirmed.proposal is not None
    assert confirmed.proposal["column_mapping"]["mapping"] == {
        "a1": "time", "a2": "status", "a3": "group",
    }
    assert Path(confirmed.proposal["inputs"]["clinical"]).read_text(
        encoding="utf-8"
    ).splitlines()[0] == "time,status,group"
    assert clinical2.read_text(encoding="utf-8").splitlines()[0] == "a1,a2,a3"


def test_chat_column_mapping_multi_turn_partial_and_positional_answers(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "multi_turn_data"
    data_dir.mkdir()
    clinical = data_dir / "clinical.csv"
    _write_clinical(clinical)
    project = create_project("column_mapping_multi_turn", str(data_dir))

    first = send_message(
        project.id, content="用 clinical.csv 做生存分析", settings=settings
    )
    assert first.state == "interview"
    assert first.question and "确认映射" in first.question

    # Partial mapping: only one column answered -> still asks for the rest.
    partial = send_message(project.id, content="a1就是time", settings=settings)
    assert partial.state == "interview", partial.assistant
    assert partial.question and "status" in partial.question
    assert "已接受列映射：a1 → time" in partial.question

    # Positional references resolve against the actual headers.
    final = send_message(
        project.id,
        content="第二列是status，第三列是group",
        settings=settings,
    )
    assert final.state == "awaiting_execution_approval", final.assistant
    assert final.proposal is not None
    assert final.proposal["column_mapping"]["mapping"] == {
        "a1": "time", "a2": "status", "a3": "group",
    }
    assert clinical.read_text(encoding="utf-8").splitlines()[0] == "a1,a2,a3"


def test_chat_column_mapping_prompts_for_profile_group_table(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "group_profile_data"
    data_dir.mkdir()
    counts = data_dir / "counts.csv"
    group = data_dir / "group.csv"
    with counts.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "S1", "S2", "S3", "S4"])
        for i in range(1, 16):
            writer.writerow(
                [f"g{i:02d}", str(100 + i), str(110 + i), str(120 + i), str(130 + i)]
            )
    with group.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["x1", "x2", "x3"])
        writer.writerows([
            ["S1", "A", "batch1"],
            ["S2", "A", "batch1"],
            ["S3", "B", "batch2"],
            ["S4", "B", "batch2"],
        ])
    project = create_project("column_mapping_group_profile", str(data_dir))

    first = send_message(
        project.id, content="用 counts.csv 和 group.csv 做 PCA 质控", settings=settings
    )
    assert first.state == "interview", first.assistant
    assert first.question and "x1 → sample" in first.question
    assert "x2 → group" in first.question
    assert "x3" in first.question

    confirmed = send_message(project.id, content="按建议映射", settings=settings)
    assert confirmed.state == "awaiting_execution_approval", confirmed.assistant
    assert confirmed.proposal is not None
    mapping = confirmed.proposal["column_mapping"]["mapping"]
    assert mapping == {"x1": "sample", "x2": "group"}
    group_path = Path(confirmed.proposal["inputs"]["group"])
    assert group_path.read_text(encoding="utf-8").splitlines()[0] == (
        "sample,group,x3"
    )
