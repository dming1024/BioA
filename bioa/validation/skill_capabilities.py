"""Deterministic audit of skill input-capability declarations.

Catches structural drift between what a ``skill.md`` contract declares and
what the runtime can actually resolve: unknown data profiles, unknown inline
input parsers, malformed or contradictory input alternatives, and capabilities
whose user-facing detection/clarification metadata is missing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bioa.skills.contract import SkillContract
from bioa.skills.inline_inputs import (
    alternative_groups,
    inline_inputs,
    parser_kinds,
)


@dataclass
class CapabilityIssue:
    severity: str  # "error" | "warning"
    skill: str
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "skill": self.skill,
            "code": self.code,
            "message": self.message,
        }


@dataclass
class SkillCapabilitySummary:
    skill: str
    required_inputs: list[str] = field(default_factory=list)
    input_alternatives: list[list[str]] = field(default_factory=list)
    inline_inputs: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill": self.skill,
            "required_inputs": list(self.required_inputs),
            "input_alternatives": [list(group) for group in self.input_alternatives],
            "inline_inputs": list(self.inline_inputs),
        }


def _alternative_groups(contract: SkillContract) -> list[list[str]]:
    return alternative_groups(contract)


def audit_contract(contract: SkillContract) -> list[CapabilityIssue]:
    issues: list[CapabilityIssue] = []
    skill = contract.name

    # 1) Every profile:<name> input must resolve to a registered DataProfile.
    for key, spec in contract.inputs.items():
        fmt = (spec.format or "").strip()
        if fmt.startswith("profile:"):
            profile_name = fmt.split(":", 1)[1].strip()
            try:
                from bioa.data.profiles import get_profile

                get_profile(profile_name)
            except Exception:
                issues.append(
                    CapabilityIssue(
                        "error",
                        skill,
                        "unknown_input_profile",
                        f"input {key!r} references unknown profile {profile_name!r}",
                    )
                )

    # 2) Declarative inline inputs must use a registered parser and carry
    #    enough metadata for generic request detection / clarification.
    known_parsers = set(parser_kinds())
    for key, spec, inline in inline_inputs(contract):
        kind = str(inline.get("kind") or "")
        if kind not in known_parsers:
            issues.append(
                CapabilityIssue(
                    "error",
                    skill,
                    "unknown_inline_kind",
                    f"input {key!r} inline kind {kind!r} is not registered "
                    f"(known: {sorted(known_parsers)})",
                )
            )
        if not inline.get("keywords") and not inline.get("request_patterns"):
            issues.append(
                CapabilityIssue(
                    "warning",
                    skill,
                    "inline_without_detection_cues",
                    f"input {key!r} declares inline support but no keywords/request_patterns",
                )
            )
        if not (inline.get("hint") or inline.get("direct_answer")):
            issues.append(
                CapabilityIssue(
                    "warning",
                    skill,
                    "inline_without_guidance",
                    f"input {key!r} declares inline support but no hint/direct_answer",
                )
            )
        if spec.kind != "file":
            issues.append(
                CapabilityIssue(
                    "warning",
                    skill,
                    "inline_non_file_input",
                    f"input {key!r} inline support currently materializes files, "
                    f"but input kind is {spec.kind!r}",
                )
            )

    # 3) require_any_input groups must reference real, non-individually-required
    #    inputs and should be documented in the skill instructions.
    groups = _alternative_groups(contract)
    instructions = (contract.instructions or "").lower()
    for group in groups:
        if len(group) < 2:
            issues.append(
                CapabilityIssue(
                    "warning",
                    skill,
                    "single_alternative_group",
                    f"require_any_input group {group} has fewer than two alternatives",
                )
            )
        for key in group:
            if key not in contract.inputs:
                issues.append(
                    CapabilityIssue(
                        "error",
                        skill,
                        "unknown_alternative_input",
                        f"require_any_input references unknown input {key!r}",
                    )
                )
                continue
            if contract.inputs[key].required:
                issues.append(
                    CapabilityIssue(
                        "warning",
                        skill,
                        "alternative_marked_required",
                        f"input {key!r} is both in require_any_input and required: true",
                    )
                )
            if key.lower() not in instructions:
                issues.append(
                    CapabilityIssue(
                        "warning",
                        skill,
                        "alternative_not_documented",
                        f"input {key!r} is an alternative but is not mentioned in "
                        "skill instructions",
                    )
                )

    # 4) A skill with inputs but no required input and no alternatives could
    #    become "ready" with zero inputs; that is almost always a contract bug.
    if (
        contract.inputs
        and not any(spec.required for spec in contract.inputs.values())
        and not groups
    ):
        issues.append(
            CapabilityIssue(
                "warning",
                skill,
                "all_inputs_optional_without_alternatives",
                "all inputs are optional and no require_any_input group is declared; "
                "empty input would be considered ready",
            )
        )
    return issues


def audit_skill_capabilities(registry: Any) -> list[CapabilityIssue]:
    issues: list[CapabilityIssue] = []
    for name in registry.names():
        issues.extend(audit_contract(registry.get(name)))
    return issues


def capability_summary(registry: Any) -> list[SkillCapabilitySummary]:
    summaries: list[SkillCapabilitySummary] = []
    for name in registry.names():
        contract = registry.get(name)
        summaries.append(
            SkillCapabilitySummary(
                skill=name,
                required_inputs=[
                    key for key, spec in contract.inputs.items() if spec.required
                ],
                input_alternatives=_alternative_groups(contract),
                inline_inputs=[
                    {
                        "input": key,
                        "kind": inline.get("kind"),
                        "keywords": list(inline.get("keywords") or []),
                    }
                    for key, _spec, inline in inline_inputs(contract)
                ],
            )
        )
    return summaries
