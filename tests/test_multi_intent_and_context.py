"""Tests for multi-intent orchestration, LLM context compression and GO cache."""

from __future__ import annotations

import csv
import json
import os
import subprocess
from pathlib import Path

from bioa.agent.context_compression import (
    compact_memory,
    compact_summary,
    compress_recent_messages,
)
from bioa.agent.llm import ToolCall, ToolResponse
from bioa.agent.planner import build_llm_payload, plan_with_llm
from bioa.core.config import Settings
from bioa.skills.registry import discover
from bioa.services import create_project, init_runtime, send_message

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


def _write_fixtures(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    with (data_dir / "counts.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *samples])
        for i in range(1, 61):
            writer.writerow(
                [
                    f"g{i:02d}",
                    *[
                        100 + i * 2 + (30 if i <= 10 and s in {"S4", "S5", "S6"} else 0)
                        for s in samples
                    ],
                ]
            )
    with (data_dir / "group.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for s in samples:
            writer.writerow([s, "treated" if s in {"S4", "S5", "S6"} else "control"])


def test_independent_multi_intent_runs_parallel_subagents(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    project = create_project("multi_parallel", str(data_dir))

    turn = send_message(
        project.id,
        content="使用全部样本做 PCA 和样本聚类分析",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.intent == "run_multi_analysis"
    assert turn.proposal["mode"] == "parallel"
    assert turn.proposal["steps"][0]["skill"] == "explore_data"
    assert turn.proposal["steps"][1]["skill"] == "sample_clustering"
    assert "Subagent 并行模式" in turn.assistant

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution and turn.execution["mode"] == "parallel"
    assert turn.execution["summary"]["n_succeeded"] == 2
    artifacts = {a["artifact"] for a in turn.artifacts}
    assert {"pca", "sample_qc"} <= artifacts
    assert {"correlation_heatmap", "sample_clusters"} <= artifacts


def test_dependent_multi_intent_asks_confirmation_for_each_step(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    project = create_project("multi_sequential", str(data_dir))

    turn = send_message(
        project.id,
        content="比较 treated 和 control 做差异分析，然后做可视化",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.intent == "run_multi_analysis"
    assert turn.skill == "differential_expression"
    assert turn.proposal["multi_analysis"]["mode"] == "sequential"
    assert turn.proposal["multi_analysis"]["order"] == [
        "differential_expression",
        "visualize_de",
    ]

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.intent == "run_multi_analysis"
    assert turn.skill == "visualize_de"
    assert turn.proposal and "de_result" in (turn.proposal.get("inputs") or {})
    assert "下一步" in turn.assistant
    assert turn.execution and turn.execution.get("ok") is True

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.intent == "run_multi_analysis"
    assert turn.execution and turn.execution.get("ok") is True
    assert {"top_genes_bar", "top_genes"} <= {a["artifact"] for a in turn.artifacts}
    assert "顺序多技能分析已全部完成" in turn.assistant


def test_llm_context_compression_bounds_huge_memory_and_history(tmp_path):
    huge_summary = {
        "direction": "all",
        "n_selected_genes": 2,
        "n_significant_pathways": 0,
        "top_pathway": "GO:0032328 alanine transport",
        "zero_selected_overlap_sets": [f"GO:{i:07d} set {i}" for i in range(9000)],
        "warnings": [],
        "style": {"theme": "classic", "palette": "npg", "font_size": 15},
    }
    memory = {
        "summary:enrichment_analysis": huge_summary,
        "summary:differential_expression": {
            "n_tested": 25669,
            "n_significant": 2,
            "n_up": 0,
            "n_down": 2,
            "inference_type": "exploratory",
        },
        "latest_artifact:de_result": {
            "artifact": "de_result",
            "kind": "table",
            "path": "/tmp/DE_result.csv",
            "meta": {"huge": "x" * 5000},
        },
        "conversation_state": {"blob": "y" * 10000},
        "analysis_request:abc": {"blob": "z" * 10000},
    }
    messages = [
        {"role": "user", "content": f"message {i} " + ("x" * 900)}
        for i in range(30)
    ]

    compressed_memory = compact_memory(memory)
    assert "conversation_state" not in compressed_memory
    assert "analysis_request:abc" not in compressed_memory
    summary = compressed_memory["summary:enrichment_analysis"]
    assert "zero_selected_overlap_sets" not in summary
    assert summary["n_selected_genes"] == 2
    assert summary["top_pathway"] == "GO:0032328 alanine transport"
    assert compressed_memory["summary:differential_expression"]["n_significant"] == 2
    assert "meta" not in compressed_memory["latest_artifact:de_result"]

    recent, digest = compress_recent_messages(messages)
    assert len(recent) == 8
    assert digest and "message" in digest
    assert len(digest) <= 1200

    registry = discover(SKILLS_DIR)
    payload_raw = build_llm_payload(
        content="继续",
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory=memory,
        files=[],
        recent_messages=messages,
        include_instructions=False,
    )
    payload = json.loads(payload_raw)
    assert len(payload["recent_messages"]) == 8
    assert payload.get("conversation_digest")
    assert "zero_selected_overlap_sets" not in payload_raw
    raw_size = len(json.dumps(memory, ensure_ascii=False)) + sum(
        len(m["content"]) for m in messages
    )
    assert len(payload_raw) < raw_size
    # Still compact enough for a single planning call.
    assert len(payload_raw) < 180_000


def test_native_multiple_tool_calls_are_preserved_as_additional_intents():
    registry = discover(SKILLS_DIR)

    class MultiProvider:
        def complete_with_tools(self, system, user, tools, tool_choice="auto"):
            return ToolResponse(
                tool_calls=[
                    ToolCall(name="explore_data", arguments={}),
                    ToolCall(name="sample_clustering", arguments={}),
                ]
            )

    extraction = plan_with_llm(
        "使用全部样本做 PCA 和样本聚类分析",
        action="message",
        attachments={},
        pending=None,
        registry=registry,
        memory={},
        files=[],
        artifacts={},
        recent_messages=[],
        provider=MultiProvider(),
        last_skill=None,
    )
    assert extraction.skill in {"explore_data", "sample_clustering"}
    assert extraction.additional
    assert extraction.additional[0].skill in {"explore_data", "sample_clustering"}


def test_go_gene_set_cache_is_read_from_disk_without_rebuild(tmp_path):
    cache_dir = tmp_path / "cache"
    script = f"""
Sys.setenv(BIOA_CACHE_DIR = {json.dumps(str(cache_dir))})
source({json.dumps(str(SKILLS_DIR / 'enrichment_analysis' / 'lib' / 'analysis.R'))})
path <- .rda_go_sets_cache_path("BP")
dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
fake <- list(
  "GO:0000001 fake process" = c("TP53", "EGFR", "MYC", "NOT_IN_BG"),
  "GO:0000002 tiny" = c("TP53")
)
saveRDS(fake, path)
sets <- .rda_go_gene_sets(c("TP53", "EGFR", "MYC"), "BP", 2, 500)
stopifnot(length(sets) == 1L)
stopifnot(identical(names(sets), "GO:0000001 fake process"))
cat("OK")
"""
    proc = subprocess.run(
        ["Rscript", "-e", script],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ},
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout
