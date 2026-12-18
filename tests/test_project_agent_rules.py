from pathlib import Path

import pytest

from bioa.agent.rules import (
    classify_intent,
    detect_skill,
    rule_extract_project,
    rule_project_extraction,
)
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


@pytest.fixture(scope="module")
def registry():
    return discover(SKILLS_DIR)


def test_detect_skill_routing(registry):
    assert detect_skill("先做数据质控探索", registry) == "explore_data"
    assert detect_skill("比较 treated 和 control 做差异分析", registry) == "differential_expression"
    assert detect_skill("对结果做富集分析", registry) == "enrichment_analysis"
    assert detect_skill("把 top 基因画个图", registry) == "visualize_de"
    assert detect_skill("今天天气怎么样", registry) is None
    # An explicit contrast specification implies differential expression.
    assert (
        detect_skill("继续这个分析项目，分组信息为：MSI vs MSS/EMT", registry)
        == "differential_expression"
    )


def test_detect_skill_ignores_keywords_inside_paths(registry):
    assert (
        detect_skill("对 /root/rda_ora_test/de_result_10sig.csv 做可视化", registry)
        == "visualize_de"
    )
    assert (
        detect_skill("对 /root/gsea_test/de_result.csv 做GSEA预排序分析", registry)
        == "gsea_prerank"
    )
    assert (
        detect_skill("对 /root/rda_ora_test/de_result.csv 做富集分析", registry)
        == "enrichment_analysis"
    )


def test_classify_question_vs_action(registry):
    assert classify_intent("结果有哪些显著基因？", registry=registry,
                           pending=None, last_skill=None)[0] == "question"
    assert classify_intent("解释一下富集结果", registry=registry,
                           pending=None, last_skill=None)[0] == "question"
    assert classify_intent("差异分析结果里有几个显著基因？", registry=registry,
                           pending=None, last_skill=None)[0] == "question"
    assert classify_intent("样本聚类结果里有哪些簇？", registry=registry,
                           pending=None, last_skill=None)[0] == "question"
    assert classify_intent("对结果做富集分析", registry=registry,
                           pending=None, last_skill="differential_expression")[0] == "run_analysis"
    pending = {"skill": "differential_expression", "state": "awaiting_execution_approval"}
    assert classify_intent("把方法改成 limma", registry=registry,
                           pending=pending, last_skill=None)[0] == "modify_analysis"
    assert classify_intent("用 limma 重新跑差异分析", registry=registry,
                           pending=None, last_skill="differential_expression")[0] == "modify_analysis"


def test_rule_extract_chinese_contrast_and_numeric(registry):
    contract = registry.get("differential_expression")
    inputs, params, notes = rule_extract_project(
        "比较 treated 和 control，用 limma，padj < 0.01，|logFC| > 1.5，min_count = 3",
        contract,
        [],
    )
    assert inputs == []
    p = {x.key: x for x in params}
    assert p["contrast"].value == "treated_vs_control"
    assert p["method"].value == "limma"
    assert p["padj_cutoff"].value == 0.01
    assert p["lfc_cutoff"].value == 1.5
    assert p["min_count"].value == 3
    assert notes == []


def test_rule_extract_mentioned_project_files(registry, tmp_path):
    contract = registry.get("differential_expression")
    counts = tmp_path / "counts.csv"
    counts.write_text("gene,S1\ng1,1\n", encoding="utf-8")
    group = tmp_path / "group.csv"
    group.write_text("sample,group\nS1,control\n", encoding="utf-8")
    files = [
        {"path": str(counts), "rel_path": "counts.csv", "name": "counts.csv",
         "suffix": ".csv", "role": "counts", "columns": ["gene", "S1"]},
        {"path": str(group), "rel_path": "group.csv", "name": "group.csv",
         "suffix": ".csv", "role": "group", "columns": ["sample", "group"]},
    ]
    inputs, _, _ = rule_extract_project(
        "用 counts.csv 和 group.csv 比较 a vs b", contract, files
    )
    by_key = {x.key: x.value for x in inputs}
    assert by_key["counts"] == str(counts.resolve())
    assert by_key["group"] == str(group.resolve())


def test_rule_extract_enrichment_direction_and_gmt(registry, tmp_path):
    contract = registry.get("enrichment_analysis")
    gmt = tmp_path / "sets.gmt"
    gmt.write_text("A\td\tg1\tg2\n", encoding="utf-8")
    files = [{"path": str(gmt), "rel_path": "sets.gmt", "name": "sets.gmt",
              "suffix": ".gmt", "role": "gene_sets", "columns": []}]
    inputs, params, _ = rule_extract_project(
        "对结果做富集，只取下调基因，用 sets.gmt", contract, files
    )
    assert {x.key: x.value for x in inputs}["gene_sets"] == str(gmt.resolve())
    assert {x.key: x.value for x in params}["direction"] == "down"


def test_rule_project_extraction_defaults_to_de_for_files(registry, tmp_path):
    counts = tmp_path / "counts.csv"
    counts.write_text("gene,S1\ng1,1\n", encoding="utf-8")
    files = [{"path": str(counts), "rel_path": "counts.csv", "name": "counts.csv",
              "suffix": ".csv", "role": "counts", "columns": ["gene", "S1"]}]
    ex = rule_project_extraction(
        "分析这个 counts.csv", registry=registry, pending=None,
        last_skill=None, files=files, explicit_skill=None,
    )
    assert ex.skill == "differential_expression"
    assert ex.inputs[0].key == "counts"


def test_rule_extract_ascii_tokens_adjacent_to_chinese(registry, tmp_path):
    contract = registry.get("differential_expression")
    counts = tmp_path / "counts.csv"
    counts.write_text("gene,S1\ng1,1\n", encoding="utf-8")
    group = tmp_path / "group.csv"
    group.write_text("sample,group\nS1,control\n", encoding="utf-8")
    files = [
        {"path": str(counts), "rel_path": "counts.csv", "name": "counts.csv",
         "suffix": ".csv", "role": "counts", "columns": ["gene", "S1"]},
        {"path": str(group), "rel_path": "group.csv", "name": "group.csv",
         "suffix": ".csv", "role": "group", "columns": ["sample", "group"]},
    ]

    inputs, params, _ = rule_extract_project(
        "帮我做MSI_vs_MSS差异分析", contract, []
    )
    assert {p.key: p.value for p in params}["contrast"] == "MSI_vs_MSS"
    assert (
        detect_skill("继续这个项目的MSI_vs_MSS分析", registry)
        == "differential_expression"
    )

    inputs, params, _ = rule_extract_project(
        "用counts.csv和group.csv比较a和b做差异分析", contract, files
    )
    assert {p.key: p.value for p in inputs} == {
        "counts": str(counts.resolve()),
        "group": str(group.resolve()),
    }
    assert {p.key: p.value for p in params}["contrast"] == "a_vs_b"

    _, params, _ = rule_extract_project("表达值用tpm", contract, [])
    assert {p.key: p.value for p in params}["expression_type"] == "tpm"
