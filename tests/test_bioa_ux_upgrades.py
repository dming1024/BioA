"""Regression tests for TUI copy/report UX and analysis/presentation decoupling."""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path

import pytest

from bioa.core.config import Settings
from bioa.presentation.professional_report import detect_report_request
from bioa.services import create_project, init_runtime, project_view, send_message
from bioa.ui.clipboard import copy_with_fallback

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
SAMPLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
TREATED = {"S4", "S5", "S6"}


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


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_de_style_refinement_does_not_rerun_analysis(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts_group(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("de_style", str(data_dir))
    pid = project.id

    turn = send_message(
        pid, content="比较 treated 和 control 做差异分析，用 edger", settings=settings
    )
    assert turn.skill == "differential_expression"
    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    de_run_id = turn.execution["run_id"]
    de_result_path = next(
        Path(a["path"]) for a in turn.artifacts if a["artifact"] == "de_result"
    )
    before_hash = _sha(de_result_path)

    turn = send_message(
        pid, content="把火山图换成 Nature 风格，把 g01 标出来", settings=settings
    )
    assert turn.skill == "differential_expression"
    assert turn.state == "completed", turn.assistant
    assert turn.proposal is None
    assert turn.execution["rerendered"] is True
    assert turn.execution["analysis_rerun"] is False
    assert turn.execution["run_id"] == de_run_id
    assert _sha(de_result_path) == before_hash
    assert turn.execution["summary"]["style"]["theme"] == "nature"
    assert turn.execution["summary"]["highlight_genes"] == ["g01"]
    figs = [a for a in turn.artifacts if a["kind"] == "figure"]
    assert figs and Path(figs[0]["path"]).is_file()
    svg = Path(figs[0]["path"]).read_text(encoding="utf-8")
    assert "g01" in svg
    assert "未重新运行统计分析" in turn.assistant
    # No R analysis artifacts were rewritten or appended under a new run id.
    ctx = {row["key"]: row for row in project_view(pid, settings)["context"]}
    assert ctx["latest_run:differential_expression"]["value"]["run_id"] == de_run_id
    assert ctx["summary:differential_expression"]["value"]["style"]["theme"] == "nature"

    # Relative edit keeps previous style and still reuses the same analysis run.
    turn = send_message(pid, content="字体大一点", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution["analysis_rerun"] is False
    assert turn.execution["run_id"] == de_run_id
    assert turn.execution["summary"]["style"]["theme"] == "nature"
    assert turn.execution["summary"]["style"]["font_size"] == 18
    assert _sha(de_result_path) == before_hash

    # An explicit request to re-run analysis is NOT intercepted as presentation.
    turn = send_message(pid, content="用 limma 重新分析差异表达", settings=settings)
    assert turn.skill == "differential_expression"
    assert turn.proposal is not None
    assert turn.state == "awaiting_execution_approval"


def test_professional_html_report_nsfchelp_style_and_sections(tmp_path):
    data_dir = tmp_path / "project"
    _write_counts_group(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("nsfchelp_demo", str(data_dir))
    pid = project.id
    send_message(pid, content="比较 treated 和 control 做差异分析，用 edger", settings=settings)
    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    de_result_id = turn.execution.get("result_id")

    turn = send_message(pid, content="生成专业分析结果 HTML 报告", settings=settings)
    assert turn.skill == "report_generation"
    assert turn.state == "completed", turn.assistant
    assert turn.message_type == "result"
    html_artifact = next(a for a in turn.artifacts if a["artifact"] == "analysis_report")
    report_path = Path(html_artifact["path"])
    assert report_path.is_file()
    html_text = report_path.read_text(encoding="utf-8")

    for needle in (
        "NSFChelp",
        "logo-mark",
        "生物信息学分析结果报告",
        "nsfchelp_demo",
        "一般性描述",
        "结论性描述",
        "专家性解读",
        "局限性与后续建议",
        "后续建议",
        "可复现性信息",
        "报告摘要",
        "综合解读与建议",
        "火山图",
        "<svg",
    ):
        assert needle in html_text, needle
    assert report_path.with_name("analysis_report.html").is_file()
    if de_result_id:
        assert de_result_id in html_text
    # Summary reply in the TUI / CLI includes the report path.
    assert str(report_path) in turn.assistant
    # There must be no second analysis run for generating the report.
    assert "analysis_rerun" not in (turn.execution or {}) or not turn.execution


def test_report_request_detection_and_copy_fallback(tmp_path):
    assert detect_report_request("生成专业分析结果报告")
    assert detect_report_request("导出HTML报告")
    assert detect_report_request("帮我做一个NSFChelp风格的分析结果报告")
    assert detect_report_request("报告")
    assert not detect_report_request("这个报告在哪里")
    assert not detect_report_request("比较 treated 和 control 做差异分析")

    class DummyApp:
        clipboard = None

        def copy_to_clipboard(self, text: str) -> None:
            self.clipboard = text

    app = DummyApp()
    fallback = tmp_path / "clipboard" / "last_copy.txt"
    res = copy_with_fallback(app, "copy-me-123", fallback)
    assert app.clipboard == "copy-me-123"
    assert fallback.read_text(encoding="utf-8") == "copy-me-123"
    assert res["fallback"] == str(fallback)


@pytest.mark.asyncio
async def test_tui_report_command_and_numbered_copy(tmp_path):
    from bioa.services import resolve_project
    from bioa.ui.tui import BioAApp
    from bioa.ui.widgets import AssistantMessage, SystemMessage, UserMessage

    data_dir = tmp_path / "inputs"
    _write_counts_group(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = resolve_project("tui_ux")

    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        assert "/report" in app._slash_ids or any(
            spec[0] == "/report" for spec in __import__(
                "bioa.ui.tui", fromlist=["COMMAND_SPECS"]
            ).COMMAND_SPECS
        )
        await app.conversation.mount(UserMessage("第一条消息 alpha-copy"))
        await app.conversation.mount(
            AssistantMessage("第二条消息 beta-copy", kind="text")
        )
        await pilot.pause(0.1)

        app.composer.focus()
        app.composer.load_text("/copy 1")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert "alpha-copy" in (app.clipboard or "")
        assert any(
            isinstance(c, SystemMessage)
            and "已复制第 1 条消息到剪贴板" in str(c.content)
            for c in app.conversation.children
        )

        # With no analysis results, /report returns a helpful report message
        # and still writes an HTML template file.
        app.composer.load_text("/report")
        await pilot.pause(0.05)
        await pilot.press("enter")
        await pilot.pause(0.05)
        for _ in range(400):
            if not app.busy and app._thinking is None:
                break
            await pilot.pause(0.05)
        assistant_texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, AssistantMessage)
        ]
        assert any("分析报告" in t or "报告" in t for t in assistant_texts)
        assert Path(app.settings.data_dir).exists()
