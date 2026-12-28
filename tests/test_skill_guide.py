"""Skill usage / data-preparation guidance tests.

When a user picks a skill from the library and asks how to prepare its data
or how to launch it, BioA must answer deterministically from the skill
contract (inputs, required columns, examples, params, launch instructions)
without creating a task, binding a data root or disturbing a pending plan.
"""

from __future__ import annotations

from pathlib import Path

from bioa.agent.rules import rule_project_extraction
from bioa.agent.skill_guide import format_skill_guide
from bioa.core.config import Settings
from bioa.services import create_project, init_runtime, project_view, send_message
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
        output_mode="project",
    )


def _write_data(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    samples = [f"S{i}" for i in range(1, 9)]
    with (data_dir / "counts.csv").open("w", encoding="utf-8") as fh:
        fh.write("gene," + ",".join(samples) + "\n")
        for i in range(1, 61):
            vals = [
                100 + i * 2 + (30 if i <= 10 and s in {"S5", "S6", "S7", "S8"} else 0)
                for s in samples
            ]
            fh.write(f"g{i:02d}," + ",".join(str(v) for v in vals) + "\n")
    with (data_dir / "group.csv").open("w", encoding="utf-8") as fh:
        fh.write("sample,group\n")
        for s in samples:
            fh.write(f"{s},{'treated' if s in {'S5', 'S6', 'S7', 'S8'} else 'control'}\n")


def test_skill_guide_answers_data_preparation_and_launch(tmp_path: Path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    project = create_project("guide_wgcna", str(data_dir))

    turn = send_message(
        project.id,
        content="WGCNA 怎么用，需要准备什么数据？",
        settings=settings,
    )

    assert turn.intent == "skill_help"
    assert turn.skill == "wgcna_coexpression"
    assert turn.state == "idle"
    text = turn.assistant or ""
    assert "wgcna_coexpression" in text
    assert "expression" in text and "traits" in text
    assert "必需输入" in text and "示例" in text
    assert "如何启动分析" in text
    assert "BioA -m" in text and "/cd" in text
    assert project_view(project.id, settings)["project"]["data_root"] == str(
        data_dir.resolve()
    )
    assert not (data_dir / "BioA_results").exists()
    assert [p.name for p in data_dir.iterdir()] == []


def test_skill_guide_lists_required_columns_and_preserves_pending(tmp_path: Path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    _write_data(data_dir)
    project = create_project("guide_de", str(data_dir))

    planned = send_message(
        project.id, content="比较 treated 和 control 做差异分析", settings=settings
    )
    assert planned.state == "awaiting_execution_approval", planned.assistant

    guide = send_message(
        project.id,
        content="differential_expression 需要准备什么数据，怎么启动？",
        settings=settings,
    )
    assert guide.intent == "skill_help"
    assert guide.skill == "differential_expression"
    assert guide.state == "awaiting_execution_approval"
    text = guide.assistant or ""
    assert "counts" in text and "group" in text
    assert "sample" in text and "group" in text
    assert "contrast" in text and "treated_vs_control" in text
    assert "DE_result.csv" in text
    assert "当前目录已发现文件" in text
    assert "counts.csv" in text

    view = project_view(project.id, settings)
    assert view["pending"] is not None


def test_skill_guide_catalog_and_referential_followup(tmp_path: Path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    project = create_project("guide_catalog", str(data_dir))

    catalog = send_message(
        project.id, content="skill库里有哪些分析？", settings=settings
    )
    assert catalog.intent == "skill_help"
    assert catalog.skill is None
    text = catalog.assistant or ""
    assert "可用分析技能" in text
    assert "differential_expression" in text
    assert "wgcna_coexpression" in text
    assert "survival_analysis" in text
    assert "/skills" in text

    guide = send_message(
        project.id, content="生存分析怎么用？", settings=settings
    )
    assert guide.intent == "skill_help"
    assert guide.skill == "survival_analysis"
    gtext = guide.assistant or ""
    assert "clinical" in gtext
    assert "time" in gtext and "status" in gtext and "group" in gtext

    # Referential follow-up reuses the previously guided skill.
    follow = send_message(
        project.id, content="那需要准备什么数据格式？", settings=settings
    )
    assert follow.intent == "skill_help"
    assert follow.skill == "survival_analysis"


def test_skill_guide_does_not_hijack_analysis_or_result_questions(tmp_path: Path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    _write_data(data_dir)
    project = create_project("guide_no_hijack", str(data_dir))

    planned = send_message(
        project.id, content="比较 treated 和 control 做差异分析", settings=settings
    )
    assert planned.intent == "run_analysis"
    assert planned.skill == "differential_expression"
    assert planned.intent != "skill_help"

    question = send_message(
        project.id, content="差异分析结果里的显著基因有哪些？", settings=settings
    )
    assert question.intent != "skill_help"


def test_explicit_skill_name_is_detected_by_rules():
    registry = discover(SKILLS_DIR)
    extraction = rule_project_extraction(
        "用 wgcna_coexpression 分析：expression=expression.csv",
        registry=registry,
        pending=None,
        last_skill=None,
        files=[],
    )
    assert extraction.skill == "wgcna_coexpression"
    assert extraction.intent == "run_analysis"


def test_format_skill_guide_contains_profile_examples():
    registry = discover(SKILLS_DIR)
    text = format_skill_guide(registry.get("differential_expression"))
    assert "样本分组表" in text
    assert "sample,group" in text
    assert "gene,S1,S2,S3" in text
    assert "treated_vs_control" in text
