"""Tests for capability resolution extraction and unified decision verdicts."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from bioa.agent.capability_resolution import (
    alternatives_to_clear,
    preference_update,
    present_alternatives,
    resolve_inline_payload,
    should_skip_auto_inheritance,
)
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.executor import SkillExecutor
from bioa.skills.registry import discover
from bioa.skills.base import SkillStatus
from bioa.validation.verdict import DecisionVerdict, VerdictItem, build_verdict, merge_verdicts

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _row(value=None, status="user_confirmed"):
    return SimpleNamespace(value_json={"value": value} if value is not None else {}, status=status)


def test_resolve_inline_payload_generic_and_context_sensitive():
    registry = discover(SKILLS_DIR)
    match = resolve_inline_payload(
        "TP53, BRCA1, EGFR",
        registry,
        priority_skills=[None, None, "enrichment_analysis"],
    )
    assert match is not None
    assert match.skill == "enrichment_analysis"
    assert match.input_key == "gene_list"
    assert match.values == ["TP53", "BRCA1", "EGFR"]

    # Structured identifiers can route without explicit skill context.
    auto = resolve_inline_payload("TP53, BRCA1, EGFR", registry)
    assert auto is not None and auto.input_key == "gene_list"
    # Parameter-only message must not be parsed as a gene list.
    assert resolve_inline_payload("用GO BP", registry) is None


def test_preference_update_and_alternative_cleanup():
    registry = discover(SKILLS_DIR)
    contract = registry.get("enrichment_analysis")

    explicit = preference_update(
        contract, explicit_input_keys={"gene_list"}, content="TP53, BRCA1"
    )
    assert explicit == ("gene_list", "gene_list")
    pending = preference_update(
        contract, explicit_input_keys=set(), content="我只有基因名称，可以做吗？"
    )
    assert pending == ("gene_list", "pending:gene_list")
    assert preference_update(contract, explicit_input_keys=set(), content="你好") is None

    assert alternatives_to_clear(
        contract, preferred_key="gene_list", explicit_input_keys={"gene_list"}
    ) == ["de_result"]
    assert alternatives_to_clear(
        contract,
        preferred_key="gene_list",
        explicit_input_keys={"gene_list", "de_result"},
    ) == []


def test_should_skip_auto_inheritance_prevents_stale_alt_inputs():
    registry = discover(SKILLS_DIR)
    contract = registry.get("enrichment_analysis")

    # Preferred gene_list must never auto-bind a previous DE result.
    assert should_skip_auto_inheritance(
        key="de_result",
        contract=contract,
        ctx_map={},
        pref_value="gene_list",
        present=set(),
    )
    assert not should_skip_auto_inheritance(
        key="gene_list",
        contract=contract,
        ctx_map={},
        pref_value="gene_list",
        present=set(),
    )

    # Capability question before genes provided: skip auto-inheritance for
    # every alternative unless explicitly confirmed in this task.
    assert should_skip_auto_inheritance(
        key="de_result",
        contract=contract,
        ctx_map={},
        pref_value="pending:gene_list",
        present=set(),
    )
    assert should_skip_auto_inheritance(
        key="gene_list",
        contract=contract,
        ctx_map={},
        pref_value="pending:gene_list",
        present=set(),
    )
    assert not should_skip_auto_inheritance(
        key="gene_list",
        contract=contract,
        ctx_map={"gene_list": _row("/tmp/genes.csv")},
        pref_value="pending:gene_list",
        present=set(),
    )

    # Once one alternative is present, do not auto-bind another.
    ctx = {"de_result": _row("/tmp/de.csv")}
    assert present_alternatives(contract, ctx) == {"de_result"}
    assert should_skip_auto_inheritance(
        key="gene_list",
        contract=contract,
        ctx_map=ctx,
        pref_value=None,
        present={"de_result"},
    )


def test_decision_verdict_structure_and_merge():
    verdict = build_verdict(
        blockers=["[zero_overlap_gene_sets] no overlap"],
        warnings=["[low_residual_df] low df"],
        declared_constraints=["no silent repair"],
        preconditions={"min_rows": 2},
    )
    assert verdict.decision == "block"
    assert verdict.ok is False
    assert verdict.codes("BLOCKER") == {"zero_overlap_gene_sets"}
    data = verdict.to_dict()
    # Legacy keys stay available for existing consumers/tests.
    assert data["blockers"] == ["no overlap"]
    assert data["warnings"] == ["low df"]
    assert data["declared_constraints"] == ["no silent repair"]
    assert data["decision"] == "block"
    assert {item["code"] for item in data["items"]} == {
        "zero_overlap_gene_sets",
        "low_residual_df",
    }

    allowed = build_verdict()
    assert allowed.decision == "allow" and allowed.ok is True
    warned = build_verdict(warnings=["w"])
    assert warned.decision == "warn"
    merged = merge_verdicts(
        [allowed, warned.to_dict(), data, build_verdict(warnings=["w"])]
    )
    assert merged.decision == "block"
    assert len([i for i in merged.items if i.message == "w"]) == 1


def test_executor_verdict_exposes_decision_and_items(tmp_path):
    from bioa.skills.contract import load_contract

    skill_dir = tmp_path / "empty_input_skill"
    (skill_dir / "lib").mkdir(parents=True)
    (skill_dir / "skill.md").write_text(
        """---
name: empty_input_skill
version: 1.0.0
language: r
description: test
triggers: [test]
entrypoint: {file: lib/analysis.R, call: run_x}
inputs:
  required: []
  properties:
    a: {type: file, format: profile:generic_table}
    b: {type: file, format: profile:generic_table}
params:
  required: []
  properties: {}
outputs:
  - {artifact: out, kind: report, path: outputs/out.json}
preconditions:
  require_any_input: [a, b]
---
# test
""",
        encoding="utf-8",
    )
    (skill_dir / "lib" / "analysis.R").write_text("run_x <- function(...) NULL\n")
    contract = load_contract(skill_dir)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "t")
    result = SkillExecutor().run(contract, inputs={}, params={}, workspace=ws)
    assert result.status == SkillStatus.FAILED
    verdict = result.constraint_verdict
    assert verdict["decision"] == "block"
    assert verdict["ok"] is False
    assert verdict["blockers"]
    assert verdict["items"]
