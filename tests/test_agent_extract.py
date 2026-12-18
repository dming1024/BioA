import json
from pathlib import Path

import pytest

from bioa.agent.extract import extract_turn, rule_extract, select_skill
from bioa.agent.llm import LLMError
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


@pytest.fixture(scope="module")
def contract():
    return discover(SKILLS_DIR).get("differential_expression")


class FakeProvider:
    def __init__(self, payload):
        self.payload = payload

    def complete_json(self, system, user):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def _write_data(tmp_path: Path) -> tuple[Path, Path]:
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    counts.write_text("gene,S1\ng01,5\n", encoding="utf-8")
    group.write_text("sample,group\nS1,control\n", encoding="utf-8")
    return counts, group


def test_rule_extracts_contrast_method_and_paths(contract, tmp_path):
    counts, group = _write_data(tmp_path)
    text = f"用 edger 比较 treated vs control，counts 在 {counts}，group 在 {group}"
    patches, notes = rule_extract(text, contract)
    by_key = {p.key: p for p in patches}

    assert by_key["contrast"].value == "treated_vs_control"
    assert by_key["contrast"].status == "user_confirmed"
    assert by_key["contrast"].source == "rule"
    assert by_key["method"].value == "edger"
    assert by_key["counts"].value == str(counts.resolve())
    assert by_key["group"].value == str(group.resolve())
    assert notes == []


def test_rule_ignores_nonexistent_paths(contract, tmp_path):
    text = "counts at /nonexistent/counts.csv"
    patches, _ = rule_extract(text, contract)
    assert all(p.key != "counts" for p in patches)


def test_rule_picks_expression_type(contract):
    patches, _ = rule_extract("use tpm values with limma", contract)
    by_key = {p.key: p for p in patches}
    assert by_key["expression_type"].value == "tpm"
    assert by_key["method"].value == "limma"


def test_rule_underscore_contrast(contract):
    patches, _ = rule_extract("contrast treated_vs_dmso", contract)
    assert {p.key: p.value for p in patches}["contrast"] == "treated_vs_dmso"


def test_llm_accepts_fenced_json(contract):
    payload = (
        "```json\n"
        '{"skill": "differential_expression", "fields": '
        '[{"key": "contrast", "value": "a_vs_b", "status": "user_confirmed", '
        '"evidence": "stated"}]}\n'
        "```"
    )
    result = extract_turn(
        "compare a and b",
        contract=contract,
        provider=FakeProvider(payload),
        allowed_skills=["differential_expression"],
    )
    assert result.degraded is False
    assert result.skill == "differential_expression"
    assert result.fields[0].key == "contrast"
    assert result.fields[0].value == "a_vs_b"
    assert result.fields[0].source == "llm"


def test_llm_drops_unknown_and_invalid_fields(contract):
    payload = json.dumps(
        {
            "skill": None,
            "fields": [
                {"key": "not_a_field", "value": "x", "status": "user_confirmed"},
                {"key": "method", "value": "magic", "status": "user_confirmed"},
                {"key": "contrast", "value": "a_vs_b", "status": "bogus"},
            ],
        }
    )
    result = extract_turn(
        "go",
        contract=contract,
        provider=FakeProvider(payload),
        allowed_skills=["differential_expression"],
    )
    assert [f.key for f in result.fields] == ["contrast"]
    assert result.fields[0].status == "agent_inferred"  # bogus status downgraded
    assert "not_a_field" in result.note
    assert "method" in result.note


def test_llm_drops_non_string_key_but_keeps_siblings(contract):
    payload = json.dumps({
        "skill": None,
        "fields": [
            {"key": ["bad"], "value": "x", "status": "user_confirmed"},
            {"key": "contrast", "value": "a_vs_b", "status": "user_confirmed"},
        ],
    })
    result = extract_turn("go", contract=contract,
                          provider=FakeProvider(payload),
                          allowed_skills=["differential_expression"])
    assert result.degraded is False
    assert [f.key for f in result.fields] == ["contrast"]
    assert result.note and "non-string key" in result.note


def test_non_str_provider_output_degrades(contract):
    result = extract_turn("treated vs control", contract=contract,
                          provider=FakeProvider(None),
                          allowed_skills=["differential_expression"])
    assert result.degraded is True
    assert result.note.startswith("LLM extraction failed")
    assert any(p.key == "contrast" for p in result.fields)


def test_invalid_json_degrades_to_rule(contract, tmp_path):
    counts, group = _write_data(tmp_path)
    text = f"treated vs control, counts {counts}, group {group}"
    result = extract_turn(
        text,
        contract=contract,
        provider=FakeProvider("this is not json"),
        allowed_skills=["differential_expression"],
    )
    assert result.degraded is True
    assert result.note.startswith("LLM extraction failed")
    assert {p.key for p in result.fields} == {"contrast", "counts", "group"}


def test_llm_error_degrades_to_rule(contract):
    result = extract_turn(
        "treated vs control",
        contract=contract,
        provider=FakeProvider(LLMError("down")),
        allowed_skills=["differential_expression"],
    )
    assert result.degraded is True
    assert any(p.key == "contrast" for p in result.fields)


def test_no_provider_uses_rules_and_marks_degraded(contract):
    result = extract_turn(
        "treated vs control",
        contract=contract,
        provider=None,
        allowed_skills=["differential_expression"],
    )
    assert result.degraded is True
    assert result.note.startswith("LLM disabled")


def test_select_skill_single_name(contract):
    assert select_skill(["only"], "anything", None) == "only"


def test_select_skill_uses_provider():
    provider = FakeProvider('{"skill": "b"}')
    assert select_skill(["a", "b"], "do b", provider) == "b"
    bad = FakeProvider('{"skill": "zzz"}')
    assert select_skill(["a", "b"], "do b", bad) is None


def test_rule_extract_legacy_chinese_contrast_and_adjacent_paths(contract, tmp_path):
    counts, group = _write_data(tmp_path)
    text = f"用edger做差异分析，比较treated和control，counts在{counts}，group在{group}"
    patches, notes = rule_extract(text, contract)
    by_key = {p.key: p for p in patches}
    assert by_key["contrast"].value == "treated_vs_control"
    assert by_key["method"].value == "edger"
    assert by_key["counts"].value == str(counts.resolve())
    assert by_key["group"].value == str(group.resolve())
    assert notes == []
