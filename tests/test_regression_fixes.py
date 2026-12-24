"""Regression tests for issues found in the second beginner usability round."""

from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path

import pytest

from bioa.agent.context import Readiness
from bioa.agent.interview import next_question
from bioa.agent.llm import ToolCall, ToolResponse
from bioa.agent.planner import _apply_ordered_contrast, plan_with_llm
from bioa.core.config import Settings
from bioa.execution.discovery import describe_file, match_inputs_from_files
from bioa.execution.preflight import profile_counts_matrix
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


class ScriptedProvider:
    def __init__(self, tool_responses=None):
        self.tool_responses = list(tool_responses or [])

    def complete_with_tools(self, system, user, tools, tool_choice="auto"):
        if not self.tool_responses:
            raise AssertionError("unexpected extra tool call")
        item = self.tool_responses.pop(0)
        return item

    def complete_json(self, system, user):
        raise AssertionError("complete_json should not be called")


def _settings(tmp_path: Path, *, llm_disabled: bool = True) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots="",
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled" if llm_disabled else "openai",
        llm_base_url="" if llm_disabled else "http://llm.local/v1",
        llm_model="" if llm_disabled else "fake",
        llm_api_key="",
    )


def _write_counts_group(
    root: Path,
    *,
    n_samples: int = 8,
    groups: list[str] | None = None,
) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    samples = [f"S{i + 1}" for i in range(n_samples)]
    groups = groups or (["control"] * (n_samples // 2) + ["treated"] * (n_samples - n_samples // 2))
    counts = root / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 61):
            vals = []
            for j, _ in enumerate(samples):
                base = 40 + (i * 17) % 50
                if groups[j] == "treated" and i == 1:
                    base *= 8
                elif groups[j] == "treated" and i == 2:
                    base = max(1, base // 8)
                vals.append(base)
            w.writerow([f"g{i:02d}", *vals])
    group = root / "group.csv"
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s, g in zip(samples, groups):
            w.writerow([s, g])
    return counts, group


def _series_matrix_gz(path: Path) -> None:
    content = (
        "!Series_title\t\"demo\"\n"
        "!Sample_title\tS1\tS2\tS3\tS4\n"
        "!Sample_geo_accession\tGSM1\tGSM2\tGSM3\tGSM4\n"
        "!Sample_characteristics_ch1\t\"tissue: tumor\"\t\"tissue: tumor\"\t"
        "\"tissue: normal\"\t\"tissue: normal\"\n"
        "!series_matrix_table_begin\n"
        "\n"
        "!series_matrix_table_end\n"
    )
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(content)


# --- P0: contrast order ------------------------------------------------------


def test_ordered_contrast_overrides_reversed_llm_tool_argument():
    registry = discover(SKILLS_DIR)
    contract = registry.get("differential_expression")
    provider = ScriptedProvider(
        [
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="differential_expression",
                        arguments={"contrast": "treated_vs_control"},
                    )
                ]
            )
        ]
    )
    extraction = plan_with_llm(
        "compare control vs treated and run differential expression",
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory={},
        files=[],
        artifacts={},
        recent_messages=[],
        provider=provider,
        last_skill=None,
    )
    params = {patch.key: patch for patch in extraction.params}
    assert params["contrast"].value == "control_vs_treated"
    assert params["contrast"].status == "user_confirmed"

    notes: list[str] = []
    value, evidence = _apply_ordered_contrast(
        "treated_vs_control", contract, "比较 control 和 treated 做差异分析", notes
    )
    assert value == "control_vs_treated"
    assert evidence and "ordered contrast" in evidence
    assert notes and "corrected contrast order" in notes[0]


def test_ordered_contrast_keeps_matching_order():
    contract = discover(SKILLS_DIR).get("differential_expression")
    notes: list[str] = []
    value, evidence = _apply_ordered_contrast(
        "treated_vs_control", contract, "比较 treated 和 control 做差异分析", notes
    )
    assert value == "treated_vs_control"
    assert evidence is None


# --- P0: inferred-field confirmation must still show a proposal -------------


def test_confirming_inferred_contrast_shows_proposal_instead_of_executing(tmp_path):
    data_dir = tmp_path / "data"
    _write_counts_group(data_dir)
    settings = _settings(tmp_path, llm_disabled=False)
    init_runtime(settings)
    project = create_project("infer_confirm", str(data_dir))
    provider = ScriptedProvider(
        [
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="differential_expression",
                        arguments={
                            "counts": "counts.csv",
                            "group": "group.csv",
                            "contrast": "treated_vs_control",
                        },
                    )
                ]
            )
        ]
    )
    turn = send_message(
        project.id,
        content="比较处理组和对照组做差异分析",
        settings=settings,
        llm=provider,
    )
    assert turn.state == "interview"
    assert turn.question and "treated_vs_control" in turn.question

    turn = send_message(project.id, content="是的", settings=settings, llm=provider)
    assert turn.state == "awaiting_execution_approval"
    assert turn.execution is None
    assert turn.proposal is not None
    assert turn.proposal["params"]["contrast"] == "treated_vs_control"
    assert "确认" in turn.assistant


# --- P1: local series_matrix discovery --------------------------------------


def test_series_matrix_not_matched_as_counts(tmp_path):
    sm = tmp_path / "GSE99999_series_matrix.txt.gz"
    _series_matrix_gz(sm)
    described = describe_file(sm)
    assert described is not None and described["role"] == "series_matrix"
    contract = discover(SKILLS_DIR).get("geo_series_matrix_extract")
    assert match_inputs_from_files(contract, [described], key="series_matrix") == {
        "series_matrix": str(sm.resolve())
    }
    assert match_inputs_from_files(contract, [described], key="counts") == {}


def test_local_series_matrix_produces_proposal_not_counts_error(tmp_path):
    data_dir = tmp_path / "sm_data"
    data_dir.mkdir()
    _series_matrix_gz(data_dir / "GSE99999_series_matrix.txt.gz")
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("sm_project", str(data_dir))
    turn = send_message(
        project.id, content="请解析这个 GEO series matrix 文件", settings=settings
    )
    assert turn.state == "awaiting_execution_approval"
    assert turn.skill == "geo_series_matrix_extract"
    assert turn.proposal is not None
    assert "series_matrix" in turn.proposal["inputs"]
    assert "counts" not in turn.proposal["inputs"]


# --- P1: replicate / missing-value preflight --------------------------------


def test_single_replicate_per_group_is_blocked_at_proposal(tmp_path):
    data_dir = tmp_path / "n1"
    _write_counts_group(data_dir, n_samples=2, groups=["control", "treated"])
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("n1_project", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.state == "interview"
    assert turn.proposal is None
    assert "至少需要 2 个" in (turn.question or "")


def test_missing_values_in_counts_are_blocked_with_examples(tmp_path):
    data_dir = tmp_path / "missing"
    counts, _ = _write_counts_group(data_dir)
    lines = counts.read_text().splitlines()
    # blank one cell and replace another with NA
    first = lines[1].split(",")
    first[1] = ""
    lines[1] = ",".join(first)
    second = lines[2].split(",")
    second[2] = "NA"
    lines[2] = ",".join(second)
    counts.write_text("\n".join(lines) + "\n")

    contract = discover(SKILLS_DIR).get("differential_expression")
    profile = profile_counts_matrix(counts, contract.inputs["counts"])
    codes = {issue["code"] for issue in profile["issues"]}
    assert "missing_expression_values" in codes
    block = next(i for i in profile["issues"] if i["code"] == "missing_expression_values")
    assert "g01@S1" in block["message"] or "g01@S1" in str(block.get("examples"))
    assert block["severity"] == "block"

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("missing_project", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.state == "interview"
    assert turn.proposal is None
    assert "空值/NA" in (turn.question or "")


# --- P1: out-of-scope question not hijacked by keyword fallback -------------


def test_answer_question_tool_is_not_overridden_by_rule_keywords(tmp_path):
    data_dir = tmp_path / "data"
    _write_counts_group(data_dir)
    settings = _settings(tmp_path, llm_disabled=False)
    init_runtime(settings)
    project = create_project("oos_project", str(data_dir))
    provider = ScriptedProvider(
        [
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="answer_question",
                        arguments={
                            "answer": "BioA 没有导出 Excel 的技能，结果表是 CSV，可用 Excel 打开。"
                        },
                    )
                ]
            )
        ]
    )
    turn = send_message(
        project.id,
        content="把差异分析结果导出成 Excel 文件",
        settings=settings,
        llm=provider,
    )
    assert turn.intent == "question"
    assert turn.proposal is None
    assert turn.skill is None
    assert "CSV" in turn.assistant


# --- P1: adaptation details shown in proposal -------------------------------


def test_sample_mismatch_blocks_with_details_instead_of_silent_drop(tmp_path):
    data_dir = tmp_path / "mismatch"
    _write_counts_group(data_dir)
    group = data_dir / "group.csv"
    rows = group.read_text().splitlines()
    rows[-1] = "S9,treated"  # S8 missing from group and S9 unknown
    group.write_text("\n".join(rows) + "\n")
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("mismatch_project", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析",
        settings=settings,
    )
    # Partial sample mismatch is a scientific design change: block pre-execution
    # (never silently intersect/drop samples) and show the exact sample details.
    assert turn.state == "interview"
    assert turn.proposal is None
    assert "S8" in turn.assistant and "S9" in turn.assistant
    assert "分组表" in turn.assistant or "样本" in turn.assistant


# --- P2: defaults, contrast prompt, attach, skill validation ----------------


def test_proposal_exposes_default_values(tmp_path):
    data_dir = tmp_path / "data"
    _write_counts_group(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("defaults_project", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析",
        settings=settings,
    )
    assert turn.proposal is not None
    assert turn.proposal["defaults"]["method"] == "auto"
    assert turn.proposal["defaults"]["padj_cutoff"] == 0.05
    assert "method=auto" in turn.assistant
    assert "padj_cutoff=0.05" in turn.assistant


def test_contrast_question_lists_detected_groups(tmp_path):
    contract = discover(SKILLS_DIR).get("differential_expression")
    _, group = _write_counts_group(tmp_path)
    readiness = Readiness(missing_params=["contrast"], inputs={"group": str(group)})
    question = next_question(contract, readiness)
    assert "contrast" in question
    assert "control(4)" in question and "treated(4)" in question


def test_single_group_message_explains_missing_second_group(tmp_path):
    contract = discover(SKILLS_DIR).get("differential_expression")
    _, group = _write_counts_group(
        tmp_path, n_samples=4, groups=["control", "control", "control", "control"]
    )
    readiness = Readiness(missing_params=["contrast"], inputs={"group": str(group)})
    question = next_question(contract, readiness)
    assert "只有一个分组" in question


def test_attach_works_without_confirmed_data_root(tmp_path):
    data_dir = tmp_path / "external"
    counts, group = _write_counts_group(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("attach_project", None)
    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析",
        attachments={"counts": str(counts), "group": str(group)},
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval"
    assert turn.proposal is not None
    assert turn.proposal["inputs"]["counts"] == str(counts.resolve())


def test_unknown_explicit_skill_is_rejected(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("skill_project", None)
    with pytest.raises(ValueError, match="未知技能"):
        send_message(
            project.id,
            content="分析一下",
            explicit_skill="not_a_skill",
            settings=settings,
        )


def test_cancel_without_pending_reports_nothing_to_cancel(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("cancel_project", None)
    turn = send_message(project.id, action="cancel", settings=settings)
    assert turn.state == "idle"
    assert "没有待确认" in turn.assistant


def test_gbk_encoded_csv_is_transcoded_and_analyzed(tmp_path):
    data_dir = tmp_path / "gbk"
    data_dir.mkdir()
    samples = ["S1", "S2", "S3", "S4"]
    counts = data_dir / "表达矩阵.csv"
    with counts.open("w", newline="", encoding="gbk") as fh:
        w = csv.writer(fh)
        w.writerow(["基因", *samples])
        for i in range(1, 41):
            w.writerow([f"g{i:02d}", 40 + i, 41 + i, 140 + i, 141 + i])
    group = data_dir / "分组表.csv"
    with group.open("w", newline="", encoding="gbk") as fh:
        w = csv.writer(fh)
        w.writerow(["样本", "分组"])
        for s in samples:
            w.writerow([s, "处理组" if s.startswith("S3") or s.startswith("S4") else "对照组"])

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("gbk_project", str(data_dir))
    turn = send_message(
        project.id, content="比较处理组和对照组做差异分析", settings=settings
    )
    assert turn.state == "awaiting_execution_approval"
    assert turn.proposal is not None
    assert turn.proposal["params"]["contrast"] == "处理组_vs_对照组"
    ops = [
        op.get("op")
        for rec in (turn.proposal.get("adaptation") or [])
        for op in rec.get("ops") or []
    ]
    assert "transcode_text" in ops
    normalized_group = Path(turn.proposal["inputs"]["group"])
    text = normalized_group.read_text(encoding="utf-8")
    assert text.startswith("sample,group")
    assert "处理组" in text and "对照组" in text


# --- colData-like metadata: list available grouping fields ------------------


def _write_metadata_col_data(path: Path) -> Path:
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample_id", "patient", "age", "sex", "condition", "stage"])
        rows = [
            ("S1", "P1", 40, "M", "control", "I"),
            ("S2", "P2", 41, "F", "control", "I"),
            ("S3", "P3", 42, "M", "control", "II"),
            ("S4", "P4", 43, "F", "control", "II"),
            ("S5", "P5", 44, "M", "treated", "I"),
            ("S6", "P6", 45, "F", "treated", "II"),
            ("S7", "P7", 46, "M", "treated", "II"),
            ("S8", "P8", 47, "F", "treated", "I"),
        ]
        w.writerows(rows)
    return path


def test_describe_group_candidates_lists_coldata_fields(tmp_path):
    from bioa.execution.preflight import describe_group_candidates

    metadata = _write_metadata_col_data(tmp_path / "metadata.csv")
    fields = describe_group_candidates(metadata)
    names = [f["field"] for f in fields]
    assert names[0] == "condition"  # group-like aliases first
    assert {"condition", "sex", "stage"} <= set(names)
    assert "sample_id" not in names and "patient" not in names and "age" not in names
    condition = next(f for f in fields if f["field"] == "condition")
    assert condition["values"] == {"control": 4, "treated": 4}
    sex = next(f for f in fields if f["field"] == "sex")
    assert sex["values"] == {"M": 4, "F": 4}


def test_metadata_proposal_lists_group_candidates_and_selected_field(tmp_path):
    data_dir = tmp_path / "data"
    _write_counts_group(data_dir)
    metadata = _write_metadata_col_data(data_dir / "metadata.csv")
    settings = _settings(tmp_path, llm_disabled=False)
    init_runtime(settings)
    project = create_project("coldata_project", str(data_dir))
    provider = ScriptedProvider(
        [
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="metadata_group_table",
                        arguments={"metadata": metadata.name, "counts": "counts.csv"},
                    )
                ]
            )
        ]
    )
    turn = send_message(
        project.id,
        content="根据 metadata 的 condition 分组并做差异分析",
        settings=settings,
        llm=provider,
    )
    assert turn.state == "awaiting_execution_approval"
    gc = turn.proposal["group_candidates"]
    fields = {f["field"]: f for f in gc["fields"]}
    assert {"condition", "sex", "stage"} <= set(fields)
    assert gc["selected_field"] == "condition"
    assert "可选分组字段" in turn.assistant
    assert "condition（当前使用）" in turn.assistant
    assert "sex" in turn.assistant

    # Asking to switch the grouping field updates the proposal selection.
    provider2 = ScriptedProvider(
        [
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="metadata_group_table",
                        arguments={"metadata": metadata.name, "group_field": "sex"},
                    )
                ]
            )
        ]
    )
    turn = send_message(
        project.id,
        content="用 sex 分组做差异分析",
        settings=settings,
        llm=provider2,
    )
    assert turn.state == "awaiting_execution_approval"
    assert turn.proposal["params"]["group_field"] == "sex"
    assert turn.proposal["group_candidates"]["selected_field"] == "sex"
    assert "sex（当前使用）" in turn.assistant


def test_contrast_question_lists_multiple_grouping_fields(tmp_path):
    contract = discover(SKILLS_DIR).get("differential_expression")
    metadata = _write_metadata_col_data(tmp_path / "metadata.csv")
    readiness = Readiness(
        missing_params=["contrast"], inputs={"group": str(metadata)}
    )
    question = next_question(contract, readiness)
    assert "多个可选分组字段" in question
    assert "condition：control(4)、treated(4)" in question
    assert "sex：F(4)、M(4)" in question
    assert "stage：I(4)、II(4)" in question
    assert "默认将使用 condition" in question
