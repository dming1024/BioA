"""Gene-list-only ORA enrichment regressions.

Users may provide only gene names (no DE table, logFC or padj).  Enrichment
must accept a `gene_list` input, materialize pasted gene names, and must never
silently substitute a previous differential-expression result in that case.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bioa.core.config import Settings
from bioa.db import base as db_base
from bioa.db.models import Artifact, Task
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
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
        output_mode="project",
    )


def test_enrichment_gene_list_only_conversation_ignores_previous_de(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    de_path = data_dir / "DE_result.csv"
    with de_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        w.writerow(["g01", 3.0, 1e-5, 1e-4])
        w.writerow(["g02", -2.5, 2e-5, 2e-4])
    project = create_project("gene_list_only", str(data_dir))

    # Seed a previous completed DE artifact (the exact situation from the bug).
    with db_base.SessionLocal() as db:
        prev = Task(
            project_id=project.id,
            title="previous DE",
            analysis_type="differential_expression",
            state="completed",
        )
        db.add(prev)
        db.flush()
        db.add(
            Artifact(
                task_id=prev.id,
                kind="table",
                path=str(de_path),
                sha256="deadbeef",
                size_bytes=de_path.stat().st_size,
                meta_json={"artifact": "de_result", "skill": "differential_expression"},
            )
        )
        db.commit()

    turn = send_message(
        project.id,
        content="我只有基因名称，其他的没有，可以做吗？",
        settings=settings,
    )
    assert turn.skill == "enrichment_analysis"
    assert turn.state == "interview"
    assert "可以" in turn.assistant and "基因" in turn.assistant
    assert "de_result" not in (turn.proposal or {}).get("inputs", {})

    genes = [f"g{i:02d}" for i in range(1, 11)]
    turn = send_message(project.id, content=", ".join(genes), settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    proposals = turn.proposal or {}
    assert "gene_list" in proposals["inputs"]
    assert "de_result" not in proposals["inputs"]
    gene_list = Path(proposals["inputs"]["gene_list"])
    assert gene_list.is_file()
    with gene_list.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [row["gene"] for row in rows] == genes

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    summary = (turn.execution or {}).get("summary") or {}
    assert summary.get("input_kind") == "gene_list"
    assert summary.get("n_selected_genes") == 10
    assert {"enrichment_result", "enrichment_summary", "enrichment_plot"} <= {
        a["artifact"] for a in turn.artifacts
    }


def test_enrichment_gene_list_skill_uses_gmt_background(tmp_path):
    contract = discover(SKILLS_DIR).get("enrichment_analysis")
    gene_list = tmp_path / "genes.txt"
    gene_list.write_text(
        "gene\n" + "\n".join(f"g{i:02d}" for i in range(1, 11)) + "\n",
        encoding="utf-8",
    )
    gmt = tmp_path / "sets.gmt"
    gmt.write_text(
        "SET_A\tdesc\t" + "\t".join(f"g{i:02d}" for i in range(1, 21)) + "\n"
        "SET_B\tdesc\t" + "\t".join(f"g{i:02d}" for i in range(21, 41)) + "\n",
        encoding="utf-8",
    )
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "gene_list_ora")
    result = run_skill(
        contract,
        inputs={"gene_list": gene_list, "gene_sets": gmt},
        params={"direction": "up"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "enrichment_summary.json").read_text())
    assert summary["input_kind"] == "gene_list"
    assert summary["gene_id_source"] == "gene_list"
    assert summary["n_selected_genes"] == 10
    assert summary["n_background_genes"] == 40
    assert summary["background_source"] == "gene_set_universe"
    assert summary["top_pathway"] == "SET_A"
    assert summary["direction"] == "all"
    assert any("direction=up" in w for w in summary["warnings"])
    rows = list(csv.DictReader((ws.outputs / "enrichment_result.csv").open()))
    top = {row["pathway"]: row for row in rows}["SET_A"]
    assert int(float(top["n_overlap"])) == 10


def test_rule_extracts_gene_list_file_and_inline_genes(tmp_path):
    from bioa.agent.rules import extract_inline_gene_list, rule_extract_project

    contract = discover(SKILLS_DIR).get("enrichment_analysis")
    genes = extract_inline_gene_list("TP53, BRCA1, EGFR, CDKN1A")
    assert genes == ["TP53", "BRCA1", "EGFR", "CDKN1A"]
    assert extract_inline_gene_list("用GO BP") is None
    assert extract_inline_gene_list("做富集分析，用GO BP") is None

    gene_file = tmp_path / "genes.txt"
    gene_file.write_text("gene\nTP53\nBRCA1\n", encoding="utf-8")
    inputs, _params, _notes = rule_extract_project(
        f"用 {gene_file} 做富集分析", contract, []
    )
    assert {p.key for p in inputs} == {"gene_list"}
    assert Path(inputs[0].value) == gene_file.resolve()
