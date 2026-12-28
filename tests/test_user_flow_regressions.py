"""Regression tests from the GSE319331 user-level end-to-end test.

Covers deterministic semantic parsing, cancel-state cleanup, path-role
isolation, tool shortlist handoff recall, report inference labels and the
GSEA gene-ID normalization fix.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from sqlalchemy import select

from bioa.agent.context import delete_field, get_context_map, upsert_field
from bioa.agent.dataset_flow import parse_group_table
from bioa.agent.llm import ToolCall, ToolResponse
from bioa.agent.memory import get_project_value, upsert_project_field
from bioa.agent.planner import _incompatible_input_reason, _plan_with_tools
from bioa.agent.project_chat import (
    _cancel_pending,
    _column_clarification_key,
    _find_output_dir_candidate,
    _SAMPLE_SELECTION_CONTEXT_KEY,
    _COLUMN_MAPPING_CONTEXT_KEY,
)
from bioa.core.config import Settings
from bioa.data.column_mapping import parse_column_mapping_text
from bioa.data.group_table import parse_group_selection_text
from bioa.db import base as db_base
from bioa.db.models import Project, Task
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.presentation import ResultInterpreter
from bioa.skills.registry import discover
from bioa.services import create_project, init_runtime, project_view, send_message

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
        output_mode="project",
    )


def test_group_parser_ignores_column_names_and_contrast_specs():
    groups = ["Cancer", "Benign", "Surveillance"]
    assert parse_group_selection_text("继续分析，用 cancer_status 分组", groups) is None
    assert parse_group_selection_text(
        "请做差异表达分析，contrast=Cancer_vs_Benign"
        "（Cancer 相对 Benign，logFC>0 为 Cancer 上调）",
        groups,
    ) is None
    # Real subset requests still work.
    parsed = parse_group_selection_text("只分析 Cancer 组的数据做PCA", groups)
    assert parsed is not None and parsed["keep_groups"] == ["Cancer"]


def test_unique_subject_id_is_not_inferred_as_paired_design(tmp_path):
    meta = tmp_path / "sample_metadata.csv"
    meta.write_text(
        "sample,subject_id,cancer_status\n"
        "S1,P1,Cancer\nS2,P2,Benign\nS3,P3,Surveillance\n",
        encoding="utf-8",
    )
    parsed = parse_group_table(meta)
    assert parsed is not None
    assert parsed["pairing_column"] is None

    paired = tmp_path / "paired_metadata.csv"
    paired.write_text(
        "sample,subject_id,group\n"
        "S1_T,P1,trt\nS1_C,P1,ctrl\nS2_T,P2,trt\nS2_C,P2,ctrl\n",
        encoding="utf-8",
    )
    parsed_paired = parse_group_table(paired)
    assert parsed_paired is not None
    assert parsed_paired["pairing_column"] == "subject_id"


def test_column_mapping_ignores_column_as_field_prose():
    cols = ["sample", "cancer_status", "Sex", "group", "converted_id", "gene"]
    assert parse_column_mapping_text(
        "用 sample_metadata.csv 里的 cancer_status 列作为分组字段生成分组表，使用全部样本",
        available_columns=cols,
    ) is None
    # Explicit target-column phrase still maps.
    assert parse_column_mapping_text(
        "使用converted_id作为gene列进行分析",
        available_columns=cols,
    ) == {"converted_id": "gene"}


def test_cancel_pending_rolls_back_selection_mapping_and_clarification(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("cancel_rollback", str(tmp_path))
    with db_base.SessionLocal() as db:
        proj = db.get(Project, project.id)
        task = Task(
            project_id=project.id,
            title="test",
            analysis_type="metadata_group_table",
            state="awaiting_execution_approval",
        )
        db.add(task)
        db.flush()
        upsert_field(
            db,
            task_id=task.id,
            key=_SAMPLE_SELECTION_CONTEXT_KEY,
            value={"keep_groups": ["Cancer"]},
            status="user_confirmed",
            source="user_text",
            evidence="test",
            is_required=False,
        )
        upsert_field(
            db,
            task_id=task.id,
            key=_COLUMN_MAPPING_CONTEXT_KEY,
            value={"mapping": {"cancer_status": "分组字段生成分组表"}},
            status="user_confirmed",
            source="user_text",
            evidence="test",
            is_required=False,
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=_column_clarification_key(task.id),
            value={"skill": "metadata_group_table"},
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value="metadata_group_table",
        )
        db.commit()
        task_id = task.id
        _cancel_pending(db, project.id, {"task_id": task_id, "skill": "metadata_group_table"})
        db.commit()
        ctx = get_context_map(db, task_id)
        assert _SAMPLE_SELECTION_CONTEXT_KEY not in ctx
        assert _COLUMN_MAPPING_CONTEXT_KEY not in ctx
        assert get_project_value(db, project.id, _column_clarification_key(task_id)) is None
        assert get_project_value(db, project.id, "pending_task_id") is None
        assert db.get(Task, task_id).state == "cancelled"


def test_input_path_mention_does_not_rebind_data_root(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    results = data_dir / "BioA_results"
    results.mkdir(parents=True)
    (data_dir / "counts.csv").write_text("gene,S1,S2\nTP53,10,20\n", encoding="utf-8")
    (data_dir / "group.csv").write_text("sample,group\nS1,A\nS2,B\n", encoding="utf-8")
    (results / "DE_result.csv").write_text(
        "gene,logFC,pvalue,padj\nTP53,1.0,0.01,0.05\n", encoding="utf-8"
    )
    (results / "group_table.csv").write_text("sample,group\nS1,A\nS2,B\n", encoding="utf-8")
    project = create_project("path_roles", str(data_dir))

    send_message(
        project.id,
        content=(
            "请做 deg_heatmap：counts 输入用 counts.csv，group 输入用 "
            f"{results / 'group_table.csv'}，de_result 输入用 {results / 'DE_result.csv'}"
        ),
        settings=settings,
    )
    with db_base.SessionLocal() as db:
        assert db.get(Project, project.id).data_root == str(data_dir.resolve())


def test_de_result_assignment_is_not_an_output_directory(tmp_path):
    assert _find_output_dir_candidate(
        f"调用 deg_heatmap。输入文件：counts=/tmp/counts.csv；de_result={tmp_path}/DE_result.csv"
    ) is None
    # Explicit output-directory requests still work.
    cand = _find_output_dir_candidate(f"分析结果保存到 {tmp_path / 'out'}")
    assert cand is not None and cand.resolved.endswith("out")


def test_de_result_is_rejected_for_counts_input(tmp_path):
    registry = discover(SKILLS_DIR)
    de = tmp_path / "DE_result.csv"
    de.write_text(
        "gene,genesymbol,entrezid,logFC,pvalue,padj\nENSG1,TP53,7157,1.0,0.01,0.05\n",
        encoding="utf-8",
    )
    reason = _incompatible_input_reason(registry.get("deg_heatmap"), "counts", de)
    assert reason and "differential-expression" in reason


def test_native_tools_include_handoff_successor_on_continue():
    registry = discover(SKILLS_DIR)

    class CaptureProvider:
        def __init__(self):
            self.offered = set()

        def complete_with_tools(self, system, user, tools, tool_choice="auto"):
            self.offered = {t["function"]["name"] for t in tools}
            return ToolResponse(
                tool_calls=[ToolCall(name="geo_series_matrix_extract", arguments={})]
            )

    provider = CaptureProvider()
    extraction = _plan_with_tools(
        "请继续完成分析",
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory={"last_skill": "geo_download"},
        files=[],
        artifacts={},
        recent_messages=[],
        provider=provider,
        explicit_skill=None,
    )
    assert "geo_series_matrix_extract" in provider.offered
    assert extraction.skill == "geo_series_matrix_extract"


def test_report_does_not_label_deg_heatmap_as_confirmatory_de():
    interp = ResultInterpreter().interpret(
        {
            "skill_name": "deg_heatmap",
            "result_id": "res-heat",
            "parameters": {"top_n": 30},
            "summary": {
                "n_genes_input": 100,
                "n_de_genes_matched": 90,
                "n_significant": 2,
                "n_up": 0,
                "n_down": 2,
                "n_plotted": 30,
            },
            "validation": {},
            "artifacts": [{"name": "deg_heatmap"}],
        }
    )
    combined = " ".join(
        [interp.title, interp.summary, *interp.key_findings, *interp.limitations]
    )
    assert "confirmatory" not in combined
    assert "unknown 差异分析" not in combined


def test_gsea_prefers_genesymbol_and_strips_ensembl_versions(tmp_path):
    contract = discover(SKILLS_DIR).get("gsea_prerank")
    de = tmp_path / "DE_result.csv"
    symbols = [f"SYM{i:02d}" for i in range(1, 21)]
    with de.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "genesymbol", "entrezid", "logFC", "pvalue", "padj"])
        for i, sym in enumerate(symbols, start=1):
            lfc = 2.0 if i <= 10 else -2.0
            writer.writerow([f"ENSG{i:011d}.7", sym, str(1000 + i), lfc, 1e-5, 1e-4])
    gmt = tmp_path / "sets.gmt"
    gmt.write_text(
        "UP_SET\tdesc\t" + "\t".join(symbols[:10]) + "\n"
        "DOWN_SET\tdesc\t" + "\t".join(symbols[10:]) + "\n",
        encoding="utf-8",
    )
    ws = TaskWorkspace.create(tmp_path / "ws_gsea", "p", "gsea_symbols")
    result = run_skill(
        contract,
        inputs={"de_result": de, "gene_sets": gmt},
        params={"ranking_metric": "logfc"},
        workspace=ws,
        timeout=120,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "gsea_summary.json").read_text())
    assert summary["n_genes"] == 20
    assert summary["n_zero_overlap_gene_sets"] == 0
    rows = {
        r["pathway"]: r
        for r in csv.DictReader((ws.outputs / "gsea_result.csv").open(encoding="utf-8"))
    }
    assert float(rows["UP_SET"]["NES"]) > 0
    assert float(rows["DOWN_SET"]["NES"]) < 0


def test_directory_capability_question_never_creates_prose_directory(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    (data_dir / "counts.csv").write_text("gene,S1,S2\nTP53,10,20\n", encoding="utf-8")
    project = create_project("dir_capability_question", str(data_dir))

    turn = send_message(
        project.id,
        content="你可以帮我切换目录或者新建目录吗",
        settings=settings,
    )

    assert turn.intent == "directory_help"
    assert "/cd" in (turn.assistant or "")
    assert "没有" not in (turn.assistant or "")
    assert project_view(project.id, settings)["project"]["data_root"] == str(
        data_dir.resolve()
    )
    assert not (data_dir / "或者新建目录吗").exists()
    assert sorted(p.name for p in data_dir.iterdir()) == ["counts.csv"]

    # English capability questions follow the same guard.
    turn_en = send_message(
        project.id,
        content="can you switch directory or create directory?",
        settings=settings,
    )
    assert turn_en.intent == "directory_help"
    assert sorted(p.name for p in data_dir.iterdir()) == ["counts.csv"]


def test_directory_question_preserves_pending_analysis_and_data_root(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    samples = [f"S{i}" for i in range(1, 9)]
    with (data_dir / "counts.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *samples])
        for i in range(1, 61):
            writer.writerow(
                [
                    f"g{i:02d}",
                    *[
                        100 + i * 2 + (30 if i <= 10 and s in {"S5", "S6", "S7", "S8"} else 0)
                        for s in samples
                    ],
                ]
            )
    with (data_dir / "group.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for s in samples:
            writer.writerow([s, "treated" if s in {"S5", "S6", "S7", "S8"} else "control"])
    project = create_project("dir_question_pending", str(data_dir))

    planned = send_message(
        project.id, content="比较 treated 和 control 做差异分析", settings=settings
    )
    assert planned.state == "awaiting_execution_approval", planned.assistant
    assert project_view(project.id, settings)["pending"] is not None

    side = send_message(
        project.id,
        content="你可以帮我切换目录或者新建目录吗",
        settings=settings,
    )
    assert side.intent == "directory_help"
    assert side.state == "awaiting_execution_approval"
    view = project_view(project.id, settings)
    assert view["pending"] is not None
    assert view["project"]["data_root"] == str(data_dir.resolve())
    assert sorted(p.name for p in data_dir.iterdir()) == ["counts.csv", "group.csv"]

    confirmed = send_message(project.id, content="确认", settings=settings)
    assert confirmed.state == "completed", confirmed.assistant
