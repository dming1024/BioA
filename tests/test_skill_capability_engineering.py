"""Engineering capability tests: declarative input alternatives & inline inputs."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from bioa.agent.context import Readiness, upsert_field
from bioa.agent.interview import next_question
from bioa.agent.rules import classify_intent, detect_skill
from bioa.core.config import Settings
from bioa.skills.contract import SkillContractError, load_contract
from bioa.skills.inline_inputs import (
    find_inline_capability_request,
    find_inline_payloads,
    materialize_inline_input,
)
from bioa.skills.registry import discover
from bioa.validation.skill_capabilities import (
    audit_contract,
    audit_skill_capabilities,
    capability_summary,
)

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _write_skill(
    root: Path,
    *,
    name: str = "inline_demo",
    inputs_yaml: str,
    preconditions_yaml: str = "",
) -> Path:
    d = root / name
    (d / "lib").mkdir(parents=True)
    (d / "lib" / "analysis.R").write_text("run_demo <- function(...) NULL\n")
    (d / "skill.md").write_text(
        f"""---
name: {name}
version: 1.0.0
language: r
description: demo inline skill
triggers: [demo]
entrypoint: {{file: lib/analysis.R, call: run_demo}}
inputs:
{inputs_yaml}
params:
  required: []
  properties: {{}}
outputs:
  - artifact: out
    kind: report
    path: outputs/out.json
{preconditions_yaml}---
# {name}

说明：支持 items 或 items_file 输入，也可在对话中直接粘贴条目。
""",
        encoding="utf-8",
    )
    return d


def _inline_inputs_yaml(extra: str = "") -> str:
    return (
        "  required: []\n"
        "  properties:\n"
        "    items:\n"
        "      type: file\n"
        "      format: profile:generic_table\n"
        "      description: pasted identifiers\n"
        "      inline:\n"
        "        kind: identifier_list\n"
        "        column: item\n"
        "        keywords: [条目列表, item list]\n"
        "        request_patterns: ['(?:我)?(?:只有|仅有)条目']\n"
        "        direct_answer: \"可以。只需要条目列表。\"\n"
        "        hint: \"请直接粘贴条目（逗号或换行分隔）。\"\n"
        "    items_file:\n"
        "      type: file\n"
        "      format: profile:generic_table\n"
        "      description: items table (alternative to inline items)\n"
        + extra
    )


def test_builtin_capability_audit_clean_and_enrichment_declared():
    registry = discover(SKILLS_DIR)
    issues = audit_skill_capabilities(registry)
    assert [i.to_dict() for i in issues] == []

    summary = {item.skill: item for item in capability_summary(registry)}
    enrichment = summary["enrichment_analysis"]
    assert enrichment.input_alternatives == [["de_result", "gene_list"]]
    assert enrichment.inline_inputs
    assert enrichment.inline_inputs[0]["input"] == "gene_list"
    assert enrichment.inline_inputs[0]["kind"] == "identifier_list"


def test_generic_inline_capability_is_contract_driven(tmp_path):
    _write_skill(
        tmp_path,
        inputs_yaml=_inline_inputs_yaml(),
        preconditions_yaml="preconditions:\n  require_any_input: [items, items_file]\n",
    )
    registry = discover(tmp_path)
    contract = registry.get("inline_demo")
    assert audit_contract(contract) == []

    # Capability question routing comes from inline.request_patterns, not code.
    matches = find_inline_capability_request("我只有条目，可以做吗？", registry)
    assert matches and matches[0][0] == "inline_demo"
    assert detect_skill("我只有条目，可以做吗？", registry) == "inline_demo"
    intent, skill = classify_intent(
        "我只有条目，可以做吗？",
        registry=registry,
        pending=None,
        last_skill=None,
    )
    assert (intent, skill) == ("run_analysis", "inline_demo")

    # Clarification text comes from direct_answer + hint in the contract.
    readiness = Readiness(missing_any_inputs=[["items", "items_file"]])
    question = next_question(contract, readiness)
    assert question.startswith("可以。只需要条目列表。")
    assert "请直接粘贴条目" in question

    # Generic parsing + materialization uses inline.column.
    payloads = find_inline_payloads("AAA1, BBB2, CCC3", contract)
    assert len(payloads) == 1
    key, spec, inline, values = payloads[0]
    assert (key, values) == ("items", ["AAA1", "BBB2", "CCC3"])
    path = materialize_inline_input(
        data_dir=tmp_path / "bioa_data",
        project_id="proj-1",
        input_key=key,
        spec=spec,
        inline=inline,
        values=values,
    )
    assert path.is_file()
    assert path.read_text(encoding="utf-8").splitlines()[0] == "item"


def test_capability_audit_catches_contract_defects(tmp_path):
    d = _write_skill(
        tmp_path,
        name="bad_capability",
        inputs_yaml=(
            "  required: []\n"
            "  properties:\n"
            "    items:\n"
            "      type: file\n"
            "      format: profile:not_a_real_profile\n"
            "      inline:\n"
            "        kind: no_such_parser\n"
            "      description: x\n"
        ),
        preconditions_yaml="preconditions:\n  require_any_input: [items, missing_input]\n",
    )
    contract = load_contract(d)
    codes = {issue.code for issue in audit_contract(contract)}
    assert "unknown_input_profile" in codes
    assert "unknown_inline_kind" in codes
    assert "unknown_alternative_input" in codes
    assert "inline_without_detection_cues" in codes


def test_inline_contract_rejects_missing_kind(tmp_path):
    d = _write_skill(
        tmp_path,
        name="bad_inline",
        inputs_yaml=(
            "  required: [items]\n"
            "  properties:\n"
            "    items:\n"
            "      type: file\n"
            "      inline: {column: item}\n"
        ),
    )
    with pytest.raises(SkillContractError, match="inline requires"):
        load_contract(d)


def test_cli_audit_skills_reports_capability_matrix(tmp_path, capsys):
    from bioa.cli import _run_audit_skills

    settings = Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )
    buf = io.StringIO()
    rc = _run_audit_skills(settings, Console(file=buf, force_terminal=False, width=200), json_output=True)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    enrichment = next(
        item for item in payload["capabilities"] if item["skill"] == "enrichment_analysis"
    )
    assert ["de_result", "gene_list"] in enrichment["input_alternatives"]
