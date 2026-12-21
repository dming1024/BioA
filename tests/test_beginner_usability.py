"""Regression tests for common beginner natural-language phrasings."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from pathlib import Path

from bioa.agent.interpret import deterministic_answer
from bioa.agent.rules import detect_skill, rule_extract_project
from bioa.core.config import Settings
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def test_visualization_natural_phrase_routes_to_visualize_de():
    registry = discover(SKILLS_DIR)
    assert detect_skill("把差异结果画成图", registry) == "visualize_de"
    assert detect_skill("把差异结果画出来", registry) == "visualize_de"
    assert detect_skill("展示差异结果", registry) == "visualize_de"


def test_chinese_contrast_stops_before_trailing_method_phrase():
    contract = discover(SKILLS_DIR).get("differential_expression")
    _, params, _ = rule_extract_project(
        "比较 treated 和 control 用 limma 重新跑差异分析，padj 改成 0.1",
        contract,
        [],
    )
    values = {p.key: p.value for p in params}
    assert values["contrast"] == "treated_vs_control"
    assert values["method"] == "limma"
    assert values["padj_cutoff"] == 0.1


def test_deterministic_method_answer_reports_actual_summary():
    memory = {
        "last_skill": "differential_expression",
        "params:differential_expression": {
            "contrast": "treated_vs_control",
            "method": "auto",
        },
        "summary:differential_expression": {
            "method": "edger",
            "contrast": "treated_vs_control",
            "expression_type": "counts",
            "inference_type": "confirmatory",
        },
    }
    answer = deterministic_answer("这个分析用的什么方法？", memory, project_name="demo")
    assert "实际方法=edger" in answer


def test_invalid_contrast_is_not_executed_on_confirm(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    samples = ["S1", "S2", "S3", "S4"]
    with (data_dir / "counts.csv").open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *samples])
        for i in range(1, 61):
            writer.writerow([f"g{i:02d}", *([10 + i] * 4)])
    with (data_dir / "group.csv").open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for sample in samples:
            writer.writerow([sample, "treated" if sample in ("S3", "S4") else "control"])
    settings = Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )
    init_runtime(settings)
    project = create_project("contrast_guard", str(data_dir))
    turn = send_message(
        project.id,
        content="比较 A 和 B 做差异分析",
        settings=settings,
    )
    assert turn.state == "interview"
    assert "A_vs_B" in (turn.question or "")
    # Even an explicit confirm must not attempt execution with an invalid contrast.
    turn = send_message(project.id, action="confirm", settings=settings)
    assert turn.state == "interview"
    assert "A_vs_B" in (turn.question or "")
    assert turn.execution is None


def test_cli_new_creates_project_and_exits(tmp_path):
    env = os.environ.copy()
    env.update(
        {
            "BIOA_ENV": "test",
            "BIOA_DATA_DIR": str(tmp_path / "bioa_data"),
            "BIOA_DATABASE_URL": f"sqlite:///{tmp_path}/bioa.db",
            "BIOA_ALLOWED_DATA_ROOTS": str(tmp_path),
            "BIOA_SKILLS_DIR": str(SKILLS_DIR),
            "BIOA_LLM_PROVIDER": "disabled",
            "BIOA_LLM_BASE_URL": "",
            "BIOA_LLM_MODEL": "",
            "BIOA_LLM_API_KEY": "",
        }
    )
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", "--new", "created", "--data-root", str(data_dir)],
        cwd=Path("/tmp"),
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "已创建项目：created" in proc.stdout
    assert "输入 /help" not in proc.stdout
