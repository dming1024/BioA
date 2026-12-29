"""Unified scientific decision verdict for proposals and execution gates.

Preflight checks, scientific constraints, QC reports and proposal warnings have
historically been represented as ad-hoc string lists.  This module gives them a
single serializable structure with an explicit decision
(``allow`` | ``warn`` | ``block``), itemized reasons and backward-compatible
``blockers`` / ``warnings`` keys.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

_CODE_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)$", re.DOTALL)


@dataclass(frozen=True)
class VerdictItem:
    code: str
    message: str
    severity: str  # BLOCKER | WARNING | INFO
    stage: str = "preflight"
    field: str | None = None
    suggestion: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "stage": self.stage,
            "field": self.field,
            "suggestion": self.suggestion,
        }


def _parse_legacy_message(message: str) -> tuple[str, str]:
    text = str(message or "").strip()
    match = _CODE_PREFIX_RE.match(text)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return "constraint", text


def _items_from_messages(
    messages: Iterable[str], *, severity: str, stage: str
) -> list[VerdictItem]:
    items: list[VerdictItem] = []
    for raw in messages:
        text = str(raw or "").strip()
        if not text:
            continue
        code, message = _parse_legacy_message(text)
        items.append(
            VerdictItem(
                code=code,
                message=message,
                severity=severity,
                stage=stage,
            )
        )
    return items


@dataclass(frozen=True)
class DecisionVerdict:
    decision: str  # allow | warn | block
    items: tuple[VerdictItem, ...] = ()
    declared_constraints: tuple[str, ...] = ()
    preconditions: dict[str, Any] = field(default_factory=dict)

    @property
    def blockers(self) -> list[str]:
        return [item.message for item in self.items if item.severity == "BLOCKER"]

    @property
    def warnings(self) -> list[str]:
        return [item.message for item in self.items if item.severity == "WARNING"]

    @property
    def infos(self) -> list[str]:
        return [item.message for item in self.items if item.severity == "INFO"]

    @property
    def ok(self) -> bool:
        return self.decision != "block"

    def codes(self, severity: str | None = None) -> set[str]:
        return {
            item.code
            for item in self.items
            if severity is None or item.severity == severity
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize with legacy keys preserved for existing consumers."""
        return {
            "decision": self.decision,
            "ok": self.ok,
            "blockers": self.blockers,
            "warnings": self.warnings,
            "infos": self.infos,
            "items": [item.to_dict() for item in self.items],
            "declared_constraints": list(self.declared_constraints),
            "preconditions": dict(self.preconditions),
        }


def build_verdict(
    *,
    blockers: Iterable[str] = (),
    warnings: Iterable[str] = (),
    infos: Iterable[str] = (),
    items: Iterable[VerdictItem] = (),
    declared_constraints: Iterable[str] = (),
    preconditions: dict[str, Any] | None = None,
    stage: str = "preflight",
) -> DecisionVerdict:
    all_items: list[VerdictItem] = list(items)
    all_items.extend(_items_from_messages(blockers, severity="BLOCKER", stage=stage))
    all_items.extend(_items_from_messages(warnings, severity="WARNING", stage=stage))
    all_items.extend(_items_from_messages(infos, severity="INFO", stage=stage))
    if any(item.severity == "BLOCKER" for item in all_items):
        decision = "block"
    elif any(item.severity == "WARNING" for item in all_items):
        decision = "warn"
    else:
        decision = "allow"
    return DecisionVerdict(
        decision=decision,
        items=tuple(all_items),
        declared_constraints=tuple(str(c) for c in declared_constraints),
        preconditions=dict(preconditions or {}),
    )


def merge_verdicts(
    verdicts: Iterable[DecisionVerdict | dict[str, Any]],
) -> DecisionVerdict:
    """Merge multiple verdicts (dicts from ``to_dict`` are accepted)."""
    active: DecisionVerdict = build_verdict()
    items: list[VerdictItem] = []
    constraints: list[str] = []
    preconditions: dict[str, Any] = {}
    for raw in verdicts:
        if isinstance(raw, DecisionVerdict):
            verdict = raw
        elif isinstance(raw, dict):
            parsed_items = []
            for item in raw.get("items") or []:
                if isinstance(item, dict):
                    parsed_items.append(
                        VerdictItem(
                            code=str(item.get("code") or "constraint"),
                            message=str(item.get("message") or ""),
                            severity=str(item.get("severity") or "INFO"),
                            stage=str(item.get("stage") or "merged"),
                            field=item.get("field"),
                            suggestion=item.get("suggestion"),
                        )
                    )
            if not parsed_items:
                parsed_items = (
                    _items_from_messages(raw.get("blockers") or [], severity="BLOCKER", stage="merged")
                    + _items_from_messages(raw.get("warnings") or [], severity="WARNING", stage="merged")
                    + _items_from_messages(raw.get("infos") or [], severity="INFO", stage="merged")
                )
            verdict = DecisionVerdict(
                decision=str(
                    raw.get("decision")
                    or (
                        "block"
                        if any(i.severity == "BLOCKER" for i in parsed_items)
                        else "warn" if any(i.severity == "WARNING" for i in parsed_items) else "allow"
                    )
                ),
                items=tuple(parsed_items),
                declared_constraints=tuple(str(c) for c in raw.get("declared_constraints") or []),
                preconditions=dict(raw.get("preconditions") or {}),
            )
        else:
            continue
        items.extend(verdict.items)
        for constraint in verdict.declared_constraints:
            if constraint not in constraints:
                constraints.append(constraint)
        preconditions.update(verdict.preconditions)
        if verdict.decision == "block":
            active = DecisionVerdict(decision="block")
        elif verdict.decision == "warn" and active.decision == "allow":
            active = DecisionVerdict(decision="warn")
    # Deduplicate identical items while preserving order.
    unique_items: list[VerdictItem] = []
    seen: set[tuple[str, str, str]] = set()
    for item in items:
        key = (item.severity, item.code, item.message)
        if key in seen:
            continue
        seen.add(key)
        unique_items.append(item)
    return DecisionVerdict(
        decision=active.decision,
        items=tuple(unique_items),
        declared_constraints=tuple(constraints),
        preconditions=preconditions,
    )
