"""Contract-driven capability matrix tests for every built-in skill.

These tests are generated from skill contracts rather than hardcoded per skill,
so future skills with alternative inputs or inline inputs inherit coverage.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from bioa.agent.context import compute_readiness
from bioa.skills.inline_inputs import (
    alternative_groups,
    find_inline_payloads,
    inline_inputs,
    materialize_inline_input,
)
from bioa.skills.registry import discover
from bioa.validation.skill_capabilities import audit_contract

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
REGISTRY = discover(SKILLS_DIR)

_SYNTHETIC_INLINE_PAYLOADS = {
    "identifier_list": "AAA1, BBB2, CCC3",
    "gene_list": "TP53, BRCA1, EGFR",
}


def _row(value: str):
    return SimpleNamespace(value_json={"value": value}, status="user_confirmed")


@pytest.mark.parametrize("skill_name", REGISTRY.names())
def test_builtin_contract_has_no_capability_audit_errors(skill_name):
    contract = REGISTRY.get(skill_name)
    errors = [issue for issue in audit_contract(contract) if issue.severity == "error"]
    assert errors == [], [issue.to_dict() for issue in errors]


@pytest.mark.parametrize(
    "skill_name,group",
    [
        (name, group)
        for name in REGISTRY.names()
        for group in alternative_groups(REGISTRY.get(name))
    ],
)
def test_each_alternative_input_satisfies_readiness(skill_name, group, tmp_path):
    contract = REGISTRY.get(skill_name)
    roots = [str(tmp_path)]

    # With no alternative input provided, readiness reports the missing group.
    readiness = compute_readiness(contract, {}, roots)
    assert not readiness.ready
    assert group in readiness.missing_any_inputs

    # Each individual alternative is sufficient for the alternative group.
    for key in group:
        ctx = {}
        for idx, (input_key, spec) in enumerate(contract.inputs.items()):
            if input_key == key or (spec.required and input_key not in group):
                path = tmp_path / f"{skill_name}_{input_key}_{idx}.txt"
                path.write_text("x\n", encoding="utf-8")
                ctx[input_key] = _row(str(path))
        readiness = compute_readiness(contract, ctx, roots)
        assert key in readiness.inputs
        assert readiness.missing_any_inputs == []


@pytest.mark.parametrize(
    "skill_name,input_key,kind",
    [
        (name, key, inline["kind"])
        for name in REGISTRY.names()
        for key, _spec, inline in inline_inputs(REGISTRY.get(name))
    ],
)
def test_inline_input_parses_and_materializes_generically(
    skill_name, input_key, kind, tmp_path
):
    contract = REGISTRY.get(skill_name)
    payload = _SYNTHETIC_INLINE_PAYLOADS.get(kind)
    assert payload, f"add a synthetic inline payload for parser kind {kind!r}"
    parsed = find_inline_payloads(payload, contract)
    assert len(parsed) == 1
    parsed_key, spec, inline, values = parsed[0]
    assert parsed_key == input_key
    assert len(values) >= 2

    path = materialize_inline_input(
        data_dir=tmp_path / "data",
        project_id="cap-matrix",
        input_key=input_key,
        spec=spec,
        inline=inline,
        values=values,
    )
    assert path.is_file()
    lines = path.read_text(encoding="utf-8").splitlines()
    expected_column = inline.get("column")
    if expected_column:
        assert lines[0] == expected_column
    assert lines[1:] == values
