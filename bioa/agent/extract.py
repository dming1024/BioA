"""Turn a user message into a validated field patch set.

The LLM is asked for strict JSON and its output is validated against the skill
contract: unknown keys and invalid param values are dropped (and noted). Any
provider/JSON failure falls back to a deterministic rule extractor and reports
``degraded=True``. The LLM never produces analysis code.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.agent.llm import LLMError, LLMProvider
from bioa.skills.contract import (
    ParamSpec,
    SkillContract,
    SkillContractError,
    check_param_value,
)

_PARAM_STATUSES = ("user_confirmed", "agent_inferred")

_CONTRAST_RE = re.compile(
    r"(?<![A-Za-z0-9_.+/-])([A-Za-z][A-Za-z0-9_.+/-]*)"
    r"\s*(?:_vs_|vs\.?|versus)\s*([A-Za-z][A-Za-z0-9_.+/-]*)",
    re.IGNORECASE,
)
_CN_CONTRAST_RE = re.compile(
    r"(?:比较|对比)\s*([A-Za-z][A-Za-z0-9_.+/-]*)\s*(?:和|与|跟)\s*([A-Za-z][A-Za-z0-9_.+/-]*)"
)
_METHODS = ("edger", "deseq2", "limma")
_EXPRESSION_TYPES = ("counts", "tpm", "fpkm", "logcpm")
_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.])/[^\s,;'\"()，。、；：！？\u4e00-\u9fff]+")
_DATA_SUFFIXES = (".csv", ".tsv", ".txt")
_COUNTS_HINTS = ("count", "expr", "matrix")
_GROUP_HINTS = ("group", "sample", "design", "meta")

SYSTEM_PROMPT = (
    "You extract structured analysis parameters from a scientist's message. "
    "Reply with STRICT JSON only (no prose, no fences) matching: "
    '{"skill": <string|null>, '
    '"fields": [{"key": <string>, "value": <any>, '
    '"status": "user_confirmed"|"agent_inferred", "evidence": <string>}]}. '
    "Use only keys present in the provided contract. Use status "
    "'user_confirmed' only when the user explicitly stated the value; otherwise "
    "use 'agent_inferred'."
)


@dataclass(frozen=True)
class FieldPatch:
    key: str
    value: Any
    status: str
    source: str
    evidence: str | None = None


@dataclass(frozen=True)
class ExtractionResult:
    skill: str | None
    fields: list[FieldPatch] = field(default_factory=list)
    degraded: bool = False
    note: str | None = None


def _param_ok(spec: ParamSpec, value: Any) -> bool:
    try:
        check_param_value(spec, value)
    except SkillContractError:
        return False
    return True


def rule_extract(
    content: str | None, contract: SkillContract
) -> tuple[list[FieldPatch], list[str]]:
    """Deterministic extraction: contrast, method, expression type, file paths."""
    text = content or ""
    patches: list[FieldPatch] = []
    notes: list[str] = []

    match = _CONTRAST_RE.search(text) or _CN_CONTRAST_RE.search(text)
    if match and "contrast" in contract.params:
        value = f"{match.group(1)}_vs_{match.group(2).rstrip('.')}"
        if _param_ok(contract.params["contrast"], value):
            patches.append(
                FieldPatch("contrast", value, "user_confirmed", "rule", match.group(0))
            )
        else:
            notes.append(f"ignored contrast candidate {value!r}")

    lowered = text.lower()
    if "method" in contract.params:
        for method in _METHODS:
            if re.search(rf"(?<![A-Za-z0-9_]){method}(?![A-Za-z0-9_])", lowered):
                if _param_ok(contract.params["method"], method):
                    patches.append(
                        FieldPatch("method", method, "user_confirmed", "rule", method)
                    )
                break

    if "expression_type" in contract.params:
        expr_spec = contract.params["expression_type"]
        for etype in _EXPRESSION_TYPES:
            if etype == expr_spec.default:
                # The default is already applied downstream, and tags like
                # "counts" collide with the counts-input label/path, so only
                # overrides away from the default are worth extracting.
                continue
            if re.search(rf"(?<![A-Za-z0-9_]){etype}(?![A-Za-z0-9_])", lowered):
                if _param_ok(expr_spec, etype):
                    patches.append(
                        FieldPatch(
                            "expression_type", etype, "user_confirmed", "rule", etype
                        )
                    )
                break

    seen: set[str] = {p.key for p in patches}
    for raw in _PATH_RE.findall(text):
        path = Path(raw)
        if path.suffix.lower() not in _DATA_SUFFIXES or not path.is_file():
            continue
        name = path.name.lower()
        key = None
        if any(hint in name for hint in _COUNTS_HINTS) and "counts" in contract.inputs:
            key = "counts"
        elif any(hint in name for hint in _GROUP_HINTS) and "group" in contract.inputs:
            key = "group"
        if key is not None and key not in seen:
            patches.append(
                FieldPatch(key, str(path.resolve()), "user_confirmed", "rule", str(path))
            )
            seen.add(key)

    return patches, notes


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        newline = stripped.find("\n")
        if newline != -1:
            stripped = stripped[newline + 1:]
        if stripped.rstrip().endswith("```"):
            stripped = stripped.rstrip()[:-3]
    return stripped.strip()


def _contract_prompt(
    contract: SkillContract, allowed_skills: list[str], content: str | None
) -> str:
    return json.dumps(
        {
            "allowed_skills": allowed_skills,
            "skill": contract.name,
            "inputs": {
                key: {"required": spec.required, "description": spec.description}
                for key, spec in contract.inputs.items()
            },
            "params": {
                key: {
                    "type": spec.type,
                    "required": spec.required,
                    "default": spec.default,
                    "enum": list(spec.enum) if spec.enum else None,
                    "description": spec.description,
                }
                for key, spec in contract.params.items()
            },
            "message": content or "",
        },
        ensure_ascii=False,
    )


def _llm_extract(
    content: str | None,
    contract: SkillContract,
    provider: LLMProvider,
    allowed_skills: list[str],
) -> tuple[str | None, list[FieldPatch], list[str]]:
    raw = provider.complete_json(
        SYSTEM_PROMPT, _contract_prompt(contract, allowed_skills, content)
    )
    data = json.loads(_strip_fence(raw))
    if not isinstance(data, dict):
        raise ValueError("extraction JSON must be an object")
    skill = data.get("skill")
    if skill not in allowed_skills:
        skill = None
    raw_fields = data.get("fields")
    if not isinstance(raw_fields, list):
        raise ValueError("extraction JSON missing a 'fields' list")

    patches: list[FieldPatch] = []
    notes: list[str] = []
    for item in raw_fields:
        if not isinstance(item, dict):
            notes.append("dropped non-object field entry")
            continue
        key = item.get("key")
        if not isinstance(key, str):
            notes.append(f"dropped field with non-string key {key!r}")
            continue
        value = item.get("value")
        if key in contract.inputs:
            if not isinstance(value, str) or not value.strip():
                notes.append(f"dropped input {key!r}: value must be a path string")
                continue
            value = value.strip()
        elif key in contract.params:
            if not _param_ok(contract.params[key], value):
                notes.append(f"dropped param {key!r}: invalid value {value!r}")
                continue
        else:
            notes.append(f"dropped unknown field {key!r}")
            continue
        status = item.get("status")
        if status not in _PARAM_STATUSES:
            status = "agent_inferred"
        evidence = item.get("evidence")
        evidence = evidence if isinstance(evidence, str) else None
        patches.append(FieldPatch(str(key), value, status, "llm", evidence))
    return skill, patches, notes


def extract_turn(
    content: str | None,
    *,
    contract: SkillContract,
    provider: LLMProvider | None,
    allowed_skills: list[str],
) -> ExtractionResult:
    if provider is None:
        patches, notes = rule_extract(content, contract)
        note = "LLM disabled; used rule-based extraction"
        if notes:
            note += "; " + "; ".join(notes)
        return ExtractionResult(None, patches, True, note)

    try:
        skill, patches, notes = _llm_extract(content, contract, provider, allowed_skills)
    except (LLMError, ValueError, TypeError, AttributeError) as exc:
        patches, rule_notes = rule_extract(content, contract)
        note = f"LLM extraction failed ({exc}); used rule-based extraction"
        if rule_notes:
            note += "; " + "; ".join(rule_notes)
        return ExtractionResult(None, patches, True, note)

    note = "; ".join(notes) if notes else None
    return ExtractionResult(skill, patches, False, note)


def select_skill(
    names: list[str], content: str | None, provider: LLMProvider | None
) -> str | None:
    """Pick a skill when several exist. Deterministic when only one exists."""
    if len(names) == 1:
        return names[0]
    if provider is None:
        return None
    system = (
        'Choose the single best analysis skill for the request. Reply strict JSON '
        '{"skill": <name or null>}.'
    )
    user = json.dumps({"skills": names, "message": content or ""}, ensure_ascii=False)
    try:
        data = json.loads(_strip_fence(provider.complete_json(system, user)))
    except (LLMError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("skill")
    return name if name in names else None
