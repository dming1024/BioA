import csv
import json
from pathlib import Path

import pytest

from bioa.agent.interpret import deterministic_answer
from bioa.agent.llm import LLMError, ToolCall, ToolResponse
from bioa.agent.planner import plan_with_llm
from bioa.agent.rules import classify_intent, rule_extract_project
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


class ScriptedProvider:
    def __init__(self, tool_responses=None):
        self.tool_responses = list(tool_responses or [])
        self.tool_calls = []

    def complete_with_tools(self, system, user, tools, tool_choice="auto"):
        self.tool_calls.append(
            {"system": system, "user": user, "tools": tools, "tool_choice": tool_choice}
        )
        if not self.tool_responses:
            raise LLMError("no scripted tool response left")
        item = self.tool_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def complete_json(self, system, user):
        raise LLMError("json not scripted")


def _plan(provider, content, *, memory=None, files=None, artifacts=None):
    return plan_with_llm(
        content,
        action="message",
        attachments={},
        pending=None,
        registry=discover(SKILLS_DIR),
        memory=memory or {},
        files=files or [],
        artifacts=artifacts or {},
        recent_messages=[],
        provider=provider,
        last_skill=None,
    )


def test_rule_extracts_both_directions_for_shangxiatiao():
    contract = discover(SKILLS_DIR).get("enrichment_analysis")
    _, params, _ = rule_extract_project("把富集分析改成上下调基因一起分析", contract, [])
    assert {p.key: p.value for p in params}["direction"] == "all"


def test_informational_question_not_classified_as_run():
    reg = discover(SKILLS_DIR)
    intent, skill = classify_intent(
        "富集分析最显著的前5条通路是什么？",
        registry=reg,
        pending=None,
        last_skill="enrichment_analysis",
    )
    assert intent == "question" and skill is None
    intent, skill = classify_intent(
        "帮我做一下富集分析",
        registry=reg,
        pending=None,
        last_skill=None,
    )
    assert intent == "run_analysis" and skill == "enrichment_analysis"
    intent, skill = classify_intent(
        "把富集分析改成上下调基因一起分析",
        registry=reg,
        pending=None,
        last_skill="enrichment_analysis",
    )
    assert intent in ("modify_analysis", "run_analysis") and skill == "enrichment_analysis"


def test_llm_misrouted_informational_question_is_answered_directly():
    provider = ScriptedProvider(
        tool_responses=[
            ToolResponse(
                tool_calls=[ToolCall(name="enrichment_analysis", arguments={})]
            ),
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="answer_question",
                        arguments={
                            "answer": "最显著的是 GO:0002376 immune system process。"
                        },
                    )
                ]
            ),
        ]
    )
    ext = _plan(
        provider,
        "富集分析最显著的前5条通路是什么？",
        artifacts={
            "enrichment_result": {
                "artifact": "enrichment_result",
                "kind": "table",
                "path": "/tmp/enrichment_result.csv",
            }
        },
    )
    assert ext.intent == "question"
    assert ext.skill is None
    assert "immune system process" in ext.answer
    assert "overridden" in (ext.note or "") or "answered directly" in (ext.note or "")
    # Second call was restricted to the answer_question tool.
    assert len(provider.tool_calls) == 2
    second_tools = [t["function"]["name"] for t in provider.tool_calls[1]["tools"]]
    assert second_tools == ["answer_question"]


def test_llm_artifact_input_is_grounded_without_confirmation():
    artifact_path = "/tmp/project/outputs/differential_expression/DE_result.csv"
    provider = ScriptedProvider(
        tool_responses=[
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="enrichment_analysis",
                        arguments={"de_result": artifact_path, "direction": "up"},
                    )
                ]
            )
        ]
    )
    ext = _plan(
        provider,
        "对差异结果做富集分析",
        artifacts={
            "de_result": {
                "artifact": "de_result",
                "kind": "table",
                "path": artifact_path,
            }
        },
    )
    inputs = {i.key: i for i in ext.inputs}
    assert inputs["de_result"].status == "user_confirmed"
    assert "artifact" in inputs["de_result"].evidence


def test_llm_param_confirmed_by_rule_extraction():
    provider = ScriptedProvider(
        tool_responses=[
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="enrichment_analysis",
                        arguments={"direction": "all"},
                    )
                ]
            )
        ]
    )
    ext = _plan(provider, "把富集分析改成上下调基因一起分析")
    params = {p.key: p for p in ext.params}
    assert params["direction"].value == "all"
    assert params["direction"].status == "user_confirmed"
    assert "rule extraction" in (params["direction"].evidence or "")


def test_deterministic_answer_lists_genes_and_pathways(tmp_path):
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        w.writerow(["TLR4", 3.0, 1e-6, 1e-4])
        w.writerow(["IL6", 2.5, 2e-6, 2e-4])
        w.writerow(["CDK1", -2.8, 3e-6, 3e-4])
        w.writerow(["ACTB", 0.1, 0.5, 0.9])
    enrich = tmp_path / "enrichment_result.csv"
    with enrich.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["pathway", "n_genes", "n_background", "n_overlap", "expected", "fold_enrichment", "pvalue", "padj"])
        w.writerow(["GO:0002376 immune system process", 46, 500, 10, 1.0, 10.0, 1e-8, 1e-6])
        w.writerow(["GO:0002250 adaptive immune response", 28, 500, 8, 1.0, 8.0, 1e-6, 1e-4])
    memory = {
        "latest_artifact:de_result": {"artifact": "de_result", "path": str(de)},
        "summary:differential_expression": {
            "padj_cutoff": 0.05, "lfc_cutoff": 1.0,
        },
        "latest_artifact:enrichment_result": {
            "artifact": "enrichment_result", "path": str(enrich),
        },
        "summary:enrichment_analysis": {"direction": "all"},
    }
    ans = deterministic_answer("哪些基因显著上调或下调？", memory, project_name="lab")
    assert "TLR4" in ans and "IL6" in ans and "CDK1" in ans
    assert "上调 2" in ans or ("上调" in ans and "2" in ans)
    ans2 = deterministic_answer(
        "富集分析最显著的前2条通路是什么？", memory, project_name="lab"
    )
    assert "GO:0002376" in ans2 and "GO:0002250" in ans2


def test_enrichment_auto_uses_offline_go_sets_for_human_symbols(tmp_path):
    immune = ["PTPRC", "CD3D", "CD3E", "CD4", "CD8A", "IL2", "IFNG", "LCK", "ZAP70", "ITGAL"]
    others = [
        "ACTB", "GAPDH", "TP53", "EGFR", "MYC", "VEGFA", "TGFB1", "TNF", "IL1B", "JUN",
        "FOS", "STAT3", "AKT1", "MAPK1", "MAPK3", "MTOR", "PTEN", "RB1", "CDKN1A", "CDKN2A",
        "BCL2", "BAX", "CASP3", "CASP8", "CASP9", "VIM", "CDH1", "SNAI1", "TWIST1", "ZEB1",
        "COL1A1", "FN1", "MMP2", "MMP9", "SPP1", "KRT18", "KRT19", "EPCAM", "MKI67", "TOP2A",
    ]
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for g in immune:
            w.writerow([g, 3.0, 1e-5, 1e-4])
        for g in others:
            w.writerow([g, 0.1, 0.5, 0.9])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "go")
    result = run_skill(
        discover(SKILLS_DIR).get("enrichment_analysis"),
        inputs={"de_result": de},
        params={"direction": "up"},
        workspace=ws,
        timeout=120,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "enrichment_summary.json").read_text())
    assert summary["gene_set_source"] == "bundled_go_bp_gene_sets"
    assert summary["n_pathways_tested"] > 0
    rows = list(csv.DictReader((ws.outputs / "enrichment_result.csv").open()))
    assert rows
    assert any("immune" in row["pathway"].lower() for row in rows[:10])


def test_rule_extracts_chinese_contrast_labels():
    contract = discover(SKILLS_DIR).get("differential_expression")
    for text in ("比较对照组和处理组做差异分析", "比较 对照组 和处理组 做差异分析"):
        _, params, _ = rule_extract_project(text, contract, [])
        assert {p.key: p.value for p in params}["contrast"] == "对照组_vs_处理组"


def test_de_skill_executes_with_chinese_group_labels(tmp_path):
    samples = ["A1", "A2", "A3", "B1", "B2", "B3"]
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 61):
            base = [100 + i * 2 + j for j in range(3)]
            treat = [(100 + i * 2) * 4 + j for j in range(3)] if i <= 10 else list(base)
            w.writerow([f"g{i:02d}", *base, *treat])
    group = tmp_path / "group.csv"
    with group.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples:
            w.writerow([s, "对照组" if s.startswith("A") else "处理组"])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "de_cn")
    result = run_skill(
        discover(SKILLS_DIR).get("differential_expression"),
        inputs={"counts": counts, "group": group},
        params={"contrast": "处理组_vs_对照组"},
        workspace=ws,
        timeout=120,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert summary["contrast"] == "处理组_vs_对照组"
    assert summary["n_significant"] >= 1


def test_enrichment_offline_go_supports_ensembl_ids(tmp_path):
    immune = [
        "ENSG00000081237", "ENSG00000167286", "ENSG00000198851", "ENSG00000010610",
        "ENSG00000153563", "ENSG00000109471", "ENSG00000111537", "ENSG00000182866",
        "ENSG00000115085", "ENSG00000005844",
    ]
    others = [
        "ENSG00000075624", "ENSG00000111640", "ENSG00000141510", "ENSG00000146648",
        "ENSG00000136997", "ENSG00000157764", "ENSG00000142208", "ENSG00000171862",
        "ENSG00000198793", "ENSG00000139618",
    ]
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "logFC", "pvalue", "padj"])
        for g in immune:
            w.writerow([g, 3.0, 1e-5, 1e-4])
        for g in others:
            w.writerow([g, 0.1, 0.5, 0.9])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "go_ens")
    result = run_skill(
        discover(SKILLS_DIR).get("enrichment_analysis"),
        inputs={"de_result": de},
        params={"direction": "up"},
        workspace=ws,
        timeout=120,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "enrichment_summary.json").read_text())
    assert summary["gene_set_source"] == "bundled_go_bp_gene_sets"
    assert summary["n_pathways_tested"] > 0
    rows = list(csv.DictReader((ws.outputs / "enrichment_result.csv").open()))
    assert rows
