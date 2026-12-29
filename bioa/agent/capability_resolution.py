"""Capability resolution helpers for the conversational agent.

Pure, testable decisions extracted from the monolithic chat flow:

* which skill/input an inline pasted payload belongs to;
* whether a message changes the preferred alternative input;
* whether automatic context inheritance must skip an alternative input (so a
  previous DE result is never silently reused when the user supplies a gene
  list, etc.).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bioa.skills.contract import InputSpec, SkillContract
from bioa.skills.inline_inputs import (
    alternative_groups,
    find_inline_payloads,
    inline_inputs,
    inline_mentions,
    inline_request_matches,
    tokens_look_structured,
)

INPUT_PREFERENCE_CONTEXT_KEY = "__input_preference__"
PENDING_PREFIX = "pending:"
_READY_STATUSES = ("user_confirmed", "file_verified", "agent_inferred")
_USER_READY_STATUSES = ("user_confirmed", "file_verified")


@dataclass(frozen=True)
class InlinePayloadMatch:
    skill: str
    input_key: str
    spec: InputSpec
    inline: dict[str, Any]
    values: list[str]


def _row_value(row: Any) -> Any:
    if row is None:
        return None
    payload = getattr(row, "value_json", None)
    if isinstance(payload, dict):
        return payload.get("value")
    return None


def _row_status(row: Any) -> str:
    return str(getattr(row, "status", "") or "")


def is_row_ready(row: Any) -> bool:
    return _row_status(row) in _READY_STATUSES and bool(_row_value(row))


def resolve_inline_payload(
    content: str | None,
    registry: Any,
    *,
    priority_skills: list[str | None] | tuple[str | None, ...] = (),
) -> InlinePayloadMatch | None:
    """Pick the best inline input payload parsed from a user message.

    Priority order: current extraction skill, pending skill, last skill, then
    any registered skill declaring an inline input.  A non-priority skill is
    only selected when the message mentions its inline keywords or the pasted
    tokens look strongly like structured identifiers.
    """
    if content is None or registry is None:
        return None
    priority_names = [name for name in priority_skills if isinstance(name, str)]
    candidate_contracts: list[tuple[str, SkillContract]] = []
    seen: set[str] = set()
    for name in priority_names:
        if name in seen or name not in registry:
            continue
        contract = registry.get(name)
        if inline_inputs(contract):
            candidate_contracts.append((name, contract))
            seen.add(name)
    for name in registry.names():
        if name in seen:
            continue
        contract = registry.get(name)
        if inline_inputs(contract):
            candidate_contracts.append((name, contract))
            seen.add(name)
    for name, contract in candidate_contracts:
        payloads = find_inline_payloads(content, contract)
        if not payloads:
            continue
        input_key, spec, inline_spec, values = payloads[0]
        in_priority = name in priority_names
        kind = str(inline_spec.get("kind") or "")
        strong = (
            tokens_look_structured(values)
            if kind in ("identifier_list", "gene_list")
            else True
        )
        if in_priority or inline_mentions(content, inline_spec) or strong:
            return InlinePayloadMatch(
                skill=name,
                input_key=input_key,
                spec=spec,
                inline=inline_spec,
                values=list(values),
            )
    return None


def preference_update(
    contract: SkillContract,
    *,
    explicit_input_keys: set[str] | list[str] | tuple[str, ...],
    content: str | None,
) -> tuple[str, str] | None:
    """Return ``(preferred_key, context_value)`` when the user selects an
    inline-capable alternative input (pasted payload or capability question)."""
    caps = inline_inputs(contract)
    if not caps:
        return None
    inline_keys = {key for key, _spec, _inline in caps}
    explicit = [key for key in explicit_input_keys if key in inline_keys]
    if explicit:
        key = sorted(explicit)[0]
        return key, key
    matched = [
        key
        for key, _spec, inline_spec in caps
        if inline_request_matches(content, inline_spec)
    ]
    if matched:
        key = matched[0]
        return key, f"{PENDING_PREFIX}{key}"
    return None


def alternatives_to_clear(
    contract: SkillContract,
    *,
    preferred_key: str,
    explicit_input_keys: set[str] | list[str] | tuple[str, ...],
) -> list[str]:
    """Other inputs in the same require_any_input group to drop from context."""
    explicit = set(explicit_input_keys)
    for group in alternative_groups(contract):
        if preferred_key in group:
            return [
                key
                for key in group
                if key != preferred_key and key not in explicit
            ]
    return []


def split_preference(pref_value: Any) -> tuple[str | None, str | None]:
    """Return ``(preferred_key, pending_key)`` from a stored preference value."""
    if not isinstance(pref_value, str) or not pref_value:
        return None, None
    if pref_value.startswith(PENDING_PREFIX):
        return None, pref_value[len(PENDING_PREFIX):]
    return pref_value, None


def present_alternatives(
    contract: SkillContract, ctx_map: dict[str, Any]
) -> set[str]:
    present: set[str] = set()
    for group in alternative_groups(contract):
        for key in group:
            if is_row_ready(ctx_map.get(key)):
                present.add(key)
    return present


def should_skip_auto_inheritance(
    *,
    key: str,
    contract: SkillContract,
    ctx_map: dict[str, Any],
    pref_value: Any,
    present: set[str] | None = None,
) -> bool:
    """Decide whether automatic context inheritance must skip ``key``.

    Rules:
    1. If the user prefers/supplies an alternative input, never auto-bind the
       other alternatives in the same group (e.g. old de_result).
    2. If the user only asked a capability question and has not supplied the
       preferred inline input yet, skip all auto-inheritance in that group
       unless the value was explicitly confirmed in this task.
    3. Once one alternative is present, do not auto-bind a second one.
    """
    groups = alternative_groups(contract)
    alt_group = next((group for group in groups if key in group), None)
    if alt_group is None:
        return False
    preferred_key, pending_key = split_preference(pref_value)
    if preferred_key and key != preferred_key:
        return True
    if pending_key and key in alt_group:
        row = ctx_map.get(key)
        if row is None or _row_status(row) not in _USER_READY_STATUSES:
            return True
    if present is None:
        present = present_alternatives(contract, ctx_map)
    if any(other != key and other in present for other in alt_group):
        return True
    return False
