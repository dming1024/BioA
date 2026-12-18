"""End-to-end service-layer flow: continuous analysis + context inheritance."""

import csv
from pathlib import Path

from bioa.core.config import Settings
from bioa.services import (
    create_project,
    history,
    init_runtime,
    project_view,
    send_message,
)

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
TREATED = {"S4", "S5", "S6"}


def _write_fixtures(root: Path) -> None:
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


def test_continuous_analysis_flow_rule_mode(tmp_path):
    data_dir = tmp_path / "project_data"
    _write_fixtures(data_dir)
    settings = Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        skills_dir=str(ROOT / "skills"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )
    init_runtime(settings)
    project = create_project("flow", str(data_dir))
    pid = project.id

    view = project_view(pid, settings)
    assert {f["name"]: f["role"] for f in view["files"]} == {
        "counts.csv": "counts",
        "group.csv": "group",
    }

    # 1) exploration, auto-discovered from project data_root
    turn = send_message(pid, content="先做数据质控探索", settings=settings)
    assert turn.state == "awaiting_execution_approval"
    assert turn.skill == "explore_data"
    assert turn.proposal["inputs"]["counts"] == str((data_dir / "counts.csv").resolve())
    assert "auto-discovered" in (turn.note or "")
    explore_task = turn.task_id

    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert {a["artifact"] for a in turn.artifacts} == {"sample_qc", "qc_summary", "pca"}
    assert "数据探索与质控完成" in turn.assistant
    assert turn.task_id == explore_task

    # 2) DE inherits inputs from durable project context
    turn = send_message(
        pid, content="比较 treated 和 control 做差异分析，用 edger", settings=settings
    )
    assert turn.skill == "differential_expression"
    assert turn.proposal["params"]["contrast"] == "treated_vs_control"
    assert turn.proposal["params"]["method"] == "edger"
    assert "inherited input counts" in (turn.note or "")

    turn = send_message(pid, action="confirm", settings=settings)
    assert turn.state == "completed", turn.assistant
    names = {a["artifact"] for a in turn.artifacts}
    assert {"de_result", "de_summary", "volcano"} <= names
    assert turn.execution_ok is True
    de_task = turn.task_id
    de_path = next(a["path"] for a in turn.artifacts if a["artifact"] == "de_result")

    # Artifacts persisted and visible in project view
    view = project_view(pid, settings)
    assert any(a["artifact"] == "de_result" for a in view["artifacts"])

    # 3) enrichment consumes the latest de_result automatically
    turn = send_message(pid, content="对结果做富集分析，全部基因", settings=settings)
    assert turn.skill == "enrichment_analysis"
    assert turn.proposal["inputs"]["de_result"] == de_path
    assert turn.proposal["params"]["direction"] == "all"
    assert "using latest artifact de_result" in (turn.note or "")

    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert {"enrichment_result", "enrichment_summary", "enrichment_plot"} <= {
        a["artifact"] for a in turn.artifacts
    }

    # 4) grounded question answering from durable memory (no rerun)
    turn = send_message(pid, content="结果有哪些显著基因？", settings=settings)
    assert turn.intent == "question"
    assert turn.state == "idle"
    assert "显著" in turn.assistant
    assert "无产物" not in turn.assistant

    # 5) follow-up modification: rerun DE with limma + padj 0.1
    turn = send_message(pid, content="用 limma 重新跑差异分析，padj 0.1", settings=settings)
    assert turn.skill == "differential_expression"
    assert turn.proposal["params"]["method"] == "limma"
    assert turn.proposal["params"]["padj_cutoff"] == 0.1
    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution["summary"]["method"] == "limma"
    assert turn.execution["summary"]["padj_cutoff"] == 0.1
    assert turn.task_id != de_task

    view = project_view(pid, settings)
    keys = {row["key"] for row in view["context"]}
    assert "latest_artifact:de_result" in keys
    assert "summary:differential_expression" in keys
    assert "param:contrast" in keys
    assert len(view["tasks"]) == 4
    assert any(e.role == "agent" and e.message_type == "result" for e in history(pid))
