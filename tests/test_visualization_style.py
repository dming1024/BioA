"""Visualization style presets, metadata feedback and multi-turn refinement."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from bioa.agent.llm import ToolCall, ToolResponse
from bioa.agent.planner import plan_with_llm
from bioa.agent.style import (
    merge_style,
    parse_style_text,
)
from bioa.agent.tooling import build_tool_definitions
from bioa.core.config import Settings
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.contract import (
    SkillContractError,
    check_param_value,
    validate_params,
)
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
SAMPLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
TREATED = {"S4", "S5", "S6"}


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = list(responses)

    def complete_with_tools(self, system, user, tools, tool_choice="auto"):
        if not self.responses:
            raise AssertionError("unexpected extra tool call")
        return self.responses.pop(0)

    def complete_json(self, system, user):
        raise AssertionError("complete_json should not be called")


def _write_counts_group(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    genes = [f"g{i:02d}" for i in range(1, 61)]
    base = {g: 40 + (i * 17) % 50 for i, g in enumerate(genes)}
    with (root / "counts.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *SAMPLES])
        for g in genes:
            row = []
            for s in SAMPLES:
                v = base[g]
                if s in TREATED and g == "g01":
                    v *= 8
                elif s in TREATED and g == "g02":
                    v = max(1, v // 8)
                row.append(int(v))
            w.writerow([g, *row])
    with (root / "group.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in SAMPLES:
            w.writerow([s, "treated" if s in TREATED else "control"])


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots="",
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _de_table(path: Path) -> Path:
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for i in range(1, 21):
            direction = 1 if i % 2 else -1
            w.writerow([f"g{i:02d}", direction * (0.2 * i), 0.001 * i, 0.01 * i])
    return path


# --- contract object params --------------------------------------------------


def test_style_param_object_defaults_and_validation():
    contract = discover(SKILLS_DIR).get("visualize_de")
    assert contract.params["style"].type == "object"
    resolved = validate_params(contract, {"style": {"theme": "nature", "font_size": 18}})
    assert resolved["style"]["theme"] == "nature"
    assert resolved["style"]["font_size"] == 18
    # palette has no nested default so the legacy top-level palette / npg can win
    assert "palette" not in resolved["style"]
    assert resolved["style"]["width"] == 6
    assert resolved["style"]["label_rotation"] is False
    # unknown nested key and invalid enum are rejected
    with pytest.raises(SkillContractError, match="unknown"):
        check_param_value(contract.params["style"], {"nope": 1})
    with pytest.raises(SkillContractError, match="not in allowed"):
        check_param_value(contract.params["style"], {"theme": "neon"})
    with pytest.raises(SkillContractError, match="expected integer"):
        check_param_value(contract.params["style"], {"font_size": "18"})


def test_tool_schema_exposes_nested_style_object():
    registry = discover(SKILLS_DIR)
    tools = {t["function"]["name"]: t for t in build_tool_definitions(registry)}
    props = tools["visualize_de"]["function"]["parameters"]["properties"]
    style = props["style"]
    assert style["type"] == "object"
    assert set(style["properties"]) >= {
        "theme", "palette", "font_size", "label_size", "label_rotation",
        "show_grid", "background", "font_family", "width", "height", "dpi",
    }
    assert style["additionalProperties"] is False
    assert "highlight_genes" in props


# --- natural language style parsing -----------------------------------------


def test_parse_style_text_chinese_and_english():
    patch, genes, clear = parse_style_text("换个 Nature 风格，把 TP53 标出来")
    assert patch["theme"] == "nature"
    assert genes == ["TP53"] and clear is False

    patch, _, _ = parse_style_text("字体太小了", current={"font_size": 12})
    assert patch == {"font_size": 15}

    patch, _, _ = parse_style_text("字体大一点", current={"font_size": 20})
    assert patch == {"font_size": 23}

    patch, _, _ = parse_style_text("换成 lancet 配色")
    assert patch == {"palette": "lancet"}

    patch, _, _ = parse_style_text("标签旋转，加网格，width 8 height 5 dpi 600")
    assert patch == {
        "label_rotation": True,
        "show_grid": True,
        "width": 8.0,
        "height": 5.0,
        "dpi": 600,
    }

    patch, genes, clear = parse_style_text("highlight TP53 and EGFR")
    assert patch == {} and genes == ["TP53", "EGFR"] and clear is False

    patch, genes, clear = parse_style_text("取消标注")
    assert clear is True and genes == []


def test_merge_style_keeps_previous_and_overrides_requested():
    prev = {"theme": "lancet", "palette": "lancet", "font_size": 14}
    assert merge_style(prev, {"font_size": 18}) == {
        "theme": "lancet", "palette": "lancet", "font_size": 18,
    }


def test_llm_style_object_grounded_as_user_confirmed():
    registry = discover(SKILLS_DIR)
    provider = ScriptedProvider([
        ToolResponse(tool_calls=[ToolCall(
            name="visualize_de",
            arguments={"style": {"theme": "nature", "font_size": 18}},
        )])
    ])
    extraction = plan_with_llm(
        "换个 Nature 风格，字体大一点",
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
    assert extraction.skill == "visualize_de"
    params = {p.key: p for p in extraction.params}
    assert params["style"].value == {"theme": "nature", "font_size": 18}
    assert params["style"].status == "user_confirmed"


# --- R visualization e2e -----------------------------------------------------


def test_visualize_de_style_highlight_and_metadata(tmp_path):
    contract = discover(SKILLS_DIR).get("visualize_de")
    de = _de_table(tmp_path / "DE_result.csv")

    ws_default = TaskWorkspace.create(tmp_path / "ws", "p", "default")
    r1 = run_skill(
        contract,
        inputs={"de_result": de},
        params={"top_n": 3},
        workspace=ws_default,
    )
    assert r1.ok, r1.stderr
    summary_default = json.loads(
        (ws_default.outputs / "viz_summary.json").read_text()
    )
    assert summary_default["style"]["theme"] == "classic"
    assert summary_default["style"]["palette"] == "npg"
    assert summary_default["figures"][0]["file"] == "top_genes.png"
    assert summary_default["n_plotted"] == 3

    ws_styled = TaskWorkspace.create(tmp_path / "ws", "p", "styled")
    r2 = run_skill(
        contract,
        inputs={"de_result": de},
        params={
            "top_n": 3,
            "highlight_genes": "g02,g18",
            "style": {
                "theme": "nature",
                "palette": "lancet",
                "font_size": 12,
                "label_rotation": True,
                "show_grid": True,
                "width": 8,
                "height": 5,
                "dpi": 200,
            },
        },
        workspace=ws_styled,
    )
    assert r2.ok, r2.stderr
    summary = json.loads((ws_styled.outputs / "viz_summary.json").read_text())
    assert summary["style"] == {
        "theme": "nature",
        "palette": "lancet",
        "background": "white",
        "font_family": "sans",
        "font_size": 12,
        "label_size": 3,
        "label_rotation": True,
        "show_grid": True,
        "width": 8,
        "height": 5,
        "dpi": 200,
    }
    # Highlighted genes are included even when outside the top N selection.
    assert set(summary["highlight_genes_matched"]) == {"g02", "g18"}
    assert "g18" in summary["top_genes"]
    assert summary["n_plotted"] == 4  # top 3 + highlighted g18 (g02 already top)
    rows = list(csv.DictReader((ws_styled.outputs / "top_genes.csv").open()))
    assert {row["gene"] for row in rows} >= {"g18", "g02"}
    # Style changes actually change the rendered PNG bytes.
    assert (
        (ws_default.outputs / "top_genes.png").read_bytes()
        != (ws_styled.outputs / "top_genes.png").read_bytes()
    )


def test_explore_data_accepts_style_and_records_metadata(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    data = tmp_path / "data"
    _write_counts_group(data)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "explore")
    result = run_skill(
        contract,
        inputs={"counts": data / "counts.csv", "group": data / "group.csv"},
        params={"style": {"theme": "minimal", "palette": "jama", "show_grid": True}},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "qc_summary.json").read_text())
    assert summary["style"]["theme"] == "minimal"
    assert summary["style"]["palette"] == "jama"
    assert summary["style"]["show_grid"] is True
    assert any(f["file"] == "pca.png" for f in summary["figures"])


# --- service-layer multi-turn refinement ------------------------------------


def test_multi_turn_visualization_style_refinement_flow(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts_group(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("style_flow", str(data_dir))
    pid = project.id

    turn = send_message(
        pid, content="比较 treated 和 control 做差异分析，用 edger", settings=settings
    )
    assert turn.skill == "differential_expression"
    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant

    turn = send_message(pid, content="可视化 top 3 差异基因", settings=settings)
    assert turn.skill == "visualize_de", turn.assistant
    assert turn.state == "awaiting_execution_approval"
    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    first_run_id = turn.execution["run_id"]
    first_summary = turn.execution["summary"]
    assert first_summary["style"]["theme"] == "classic"

    # Follow-up: change theme and highlight a gene. Presentation-only edits
    # must re-render from the saved result WITHOUT re-running the analysis.
    turn = send_message(
        pid, content="换成 Nature 风格，把 g03 标出来", settings=settings
    )
    assert turn.skill == "visualize_de"
    assert turn.state == "completed", turn.assistant
    assert turn.proposal is None
    assert turn.execution["rerendered"] is True
    assert turn.execution["analysis_rerun"] is False
    assert turn.execution["run_id"] == first_run_id  # same analysis run
    assert turn.execution["params"]["style"]["theme"] == "nature"
    assert turn.execution["params"]["style"]["palette"] == "npg"
    assert turn.execution["params"]["highlight_genes"] == "g03"
    assert turn.execution["params"]["top_n"] == 3
    second_summary = turn.execution["summary"]
    assert second_summary["style"]["theme"] == "nature"
    assert second_summary["highlight_genes"] == ["g03"]
    fig_paths = [a["path"] for a in turn.artifacts if a["kind"] == "figure"]
    assert fig_paths and Path(fig_paths[0]).is_file()
    assert Path(fig_paths[0]).suffix == ".svg"
    assert "g03" in Path(fig_paths[0]).read_text(encoding="utf-8")
    assert "未重新运行统计分析" in turn.assistant

    # Relative font-size change keeps previous style + highlight, still no rerun.
    turn = send_message(pid, content="字体大一点", settings=settings)
    assert turn.skill == "visualize_de"
    assert turn.state == "completed", turn.assistant
    assert turn.execution["analysis_rerun"] is False
    assert turn.execution["run_id"] == first_run_id
    assert turn.execution["params"]["style"]["theme"] == "nature"
    assert turn.execution["params"]["style"]["font_size"] == 18
    assert turn.execution["params"]["highlight_genes"] == "g03"
    assert turn.execution["params"]["top_n"] == 3
    final_summary = turn.execution["summary"]
    assert final_summary["style"]["theme"] == "nature"
    assert final_summary["style"]["font_size"] == 18

    # Project memory now exposes the run id and style metadata for the LLM.
    from bioa.services import project_view

    view = project_view(pid, settings)
    ctx = {row["key"]: row for row in view["context"]}
    assert ctx["last_run_id"]["value"] == turn.execution["run_id"]
    assert ctx["summary:visualize_de"]["value"]["style"]["theme"] == "nature"


def test_parse_doc_style_presets_and_background_font():
    patch, _, _ = parse_style_text("背景透明的热图")
    assert patch == {"background": "transparent"}
    patch, _, _ = parse_style_text("深色主题的火山图")
    assert patch["theme"] == "dark" and patch["background"] == "dark"
    patch, _, _ = parse_style_text("Cell 风格，viridis 配色，衬线字体")
    assert patch == {"theme": "cell", "palette": "viridis", "font_family": "serif"}
    patch, _, _ = parse_style_text("适合发表在 Nature 上的火山图")
    assert patch == {"theme": "nature", "palette": "npg"}
    patch, _, _ = parse_style_text("用 heat 配色")
    assert patch == {"palette": "heat"}
    patch, _, _ = parse_style_text("用 pastel 配色，衬线字体")
    assert patch == {"palette": "pastel", "font_family": "serif"}
    # "cell line" in a normal analysis request must not trigger the cell theme.
    patch, _, _ = parse_style_text("analyze cell line expression data")
    assert patch == {}


def test_extended_theme_palette_dark_and_metadata_json(tmp_path):
    contract = discover(SKILLS_DIR).get("visualize_de")
    de = _de_table(tmp_path / "DE_result.csv")
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "darkmeta")
    result = run_skill(
        contract,
        inputs={"de_result": de},
        params={
            "top_n": 3,
            "highlight_genes": "g01",
            "style": {
                "theme": "dark",
                "palette": "viridis",
                "font_family": "serif",
                "font_size": 16,
                "label_rotation": True,
                "show_grid": True,
                "width": 8,
                "height": 5,
                "dpi": 150,
            },
        },
        workspace=ws,
    )
    assert result.ok, result.stderr
    metadata = json.loads((ws.outputs / "metadata.json").read_text())
    assert metadata["format"] == "bioa.visual_metadata/v1"
    assert metadata["style"]["theme"] == "dark"
    assert metadata["style"]["palette"] == "viridis"
    assert metadata["style"]["background"] == "dark"
    assert metadata["style"]["font_family"] == "serif"
    assert metadata["style"]["font_size"] == 16
    assert metadata["style"]["label_rotation"] is True
    assert metadata["style"]["show_grid"] is True
    assert metadata["highlight_genes"] == ["g01"]
    assert metadata["analysis_summary"]["n_genes"] == 20
    assert metadata["figures"][0]["file"] == "top_genes.png"
    png = (ws.outputs / "top_genes.png").read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    width = int.from_bytes(png[16:20], "big")
    height = int.from_bytes(png[20:24], "big")
    assert (width, height) == (1200, 750)  # 8x5 in @ 150 dpi

    # transparent background + doc palettes are accepted end to end
    ws2 = TaskWorkspace.create(tmp_path / "ws2", "p", "transparent")
    result2 = run_skill(
        contract,
        inputs={"de_result": de},
        params={
            "top_n": 3,
            "style": {
                "theme": "cell",
                "palette": "custom_blue_red",
                "background": "transparent",
                "font_family": "serif",
            },
        },
        workspace=ws2,
    )
    assert result2.ok, result2.stderr
    meta2 = json.loads((ws2.outputs / "metadata.json").read_text())
    assert meta2["style"]["theme"] == "cell"
    assert meta2["style"]["background"] == "transparent"
    assert meta2["style"]["palette"] == "custom_blue_red"
    assert (
        (ws.outputs / "top_genes.png").read_bytes()
        != (ws2.outputs / "top_genes.png").read_bytes()
    )


def test_clutter_refinement_reduces_annotations_and_style():
    from bioa.agent import project_chat as pc
    from bioa.agent.rules import ProjectExtraction
    from bioa.agent.style import is_clutter_request, parse_style_text
    from bioa.db.base import Base
    from bioa.db.models import Task
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    assert is_clutter_request("刚才那个图太乱了，标签都重叠了")
    patch, _, _ = parse_style_text("用红蓝配色")
    assert patch == {"palette": "custom_blue_red"}
    patch, _, _ = parse_style_text("刚才那个图太乱了")
    assert patch["show_grid"] is False
    assert patch["label_rotation"] is True

    contract = discover(SKILLS_DIR).get("visualize_de")
    assert "style" in contract.params
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    task = Task(project_id="p", title="clutter")
    db.add(task)
    db.commit()

    # Previous run had top_n=20 and two highlighted genes.
    from bioa.db.models import ProjectContext

    def add_mem(key, value):
        db.add(ProjectContext(project_id="p", field_key=key, value_json={"value": value}))
    add_mem("param:top_n", 20)
    add_mem("param:highlight_genes", "g01,g02,g03")
    add_mem("params:visualize_de", {"top_n": 20, "highlight_genes": "g01,g02,g03"})
    add_mem("param:style", {"theme": "classic", "palette": "npg", "show_grid": True})
    db.commit()

    memory_ctx = {
        row.field_key: row
        for row in db.query(ProjectContext).filter(ProjectContext.project_id == "p")
    }
    extraction = ProjectExtraction()
    notes: list[str] = []
    pc._apply_style_refinement(
        db,
        task=task,
        contract=contract,
        extraction=extraction,
        content="刚才那个图太乱了，标签重叠",
        memory_ctx=memory_ctx,
        notes=notes,
    )
    params = {p.key: p.value for p in extraction.params}
    assert params["style"]["show_grid"] is False
    assert params["style"]["label_rotation"] is True
    assert params["top_n"] == 10
    assert params["highlight_genes"] == "g01"
    db.close()
