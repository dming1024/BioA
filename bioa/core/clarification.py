"""Clarification Manager (Roadmap Phase 6.3 / 4.5).

Rules enforced:
1. Ask only necessary questions.
2. Never re-ask already confirmed information.
3. One key question at a time.
4. Offer suggestions without deciding critical design for the user.
5. Support revising previous answers.
6. Record confirmed information.
7. Mark uncertain information explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bioa.data.interview import ClarificationQuestion


@dataclass
class ClarificationEntry:
    question: ClarificationQuestion | None
    field: str
    status: str = "pending"  # pending | answered | revised | skipped
    answer: Any = None
    uncertain: bool = False


class ClarificationManager:
    def __init__(self):
        self.entries: list[ClarificationEntry] = []
        self.confirmed: dict[str, Any] = {}
        self.uncertain: set[str] = set()
        self.history: list[dict[str, Any]] = []

    def add_question(self, question: ClarificationQuestion | dict[str, Any], *, uncertain: bool = False) -> bool:
        if isinstance(question, dict):
            question = ClarificationQuestion.model_validate(question)
        field_name = question.field or question.id
        if field_name in self.confirmed:
            return False  # never re-ask confirmed info
        if any(e.field == field_name and e.status == "pending" for e in self.entries):
            return False
        self.entries.append(ClarificationEntry(question=question, field=field_name, uncertain=uncertain))
        if uncertain:
            self.uncertain.add(field_name)
        return True

    def mark_uncertain(self, field_name: str, value: Any = None) -> None:
        self.uncertain.add(field_name)
        self.history.append({"action": "mark_uncertain", "field": field_name, "value": value})

    def next_question(self) -> ClarificationQuestion | None:
        for entry in self.entries:
            if entry.status == "pending" and entry.question is not None:
                return entry.question
        return None

    def pending_fields(self) -> list[str]:
        return [e.field for e in self.entries if e.status == "pending"]

    def answer(self, question_id: str, value: Any) -> None:
        target = None
        for entry in self.entries:
            q = entry.question
            if entry.status == "pending" and q is not None and (q.id == question_id or entry.field == question_id):
                target = entry
                break
        if target is None:
            # allow answering by field name even without a queued question
            self.confirm(question_id, value)
            return
        target.status = "answered"
        target.answer = value
        self.confirmed[target.field] = value
        self.uncertain.discard(target.field)
        self.history.append({"action": "answer", "field": target.field, "value": value})

    def confirm(self, field_name: str, value: Any) -> None:
        self.confirmed[field_name] = value
        self.uncertain.discard(field_name)
        for entry in self.entries:
            if entry.field == field_name and entry.status == "pending":
                entry.status = "skipped"
                entry.answer = value
        self.history.append({"action": "confirm", "field": field_name, "value": value})

    def revise(self, field_name: str, new_value: Any) -> None:
        old = self.confirmed.get(field_name)
        self.confirmed[field_name] = new_value
        self.history.append({"action": "revise", "field": field_name, "old": old, "new": new_value})
        # drop stale pending question for the field
        for entry in self.entries:
            if entry.field == field_name and entry.status == "pending":
                entry.status = "skipped"

    def is_confirmed(self, field_name: str) -> bool:
        return field_name in self.confirmed

    def apply_to_dataset_spec(self, spec: Any) -> None:
        """Write confirmed answers into a DatasetSpec as USER_CONFIRMED."""
        for field_name, value in self.confirmed.items():
            if field_name in getattr(spec, "fields", {}) or field_name in (
                "assay_type", "data_type", "feature_id", "sample_metadata",
                "expression_scale", "experimental_design",
            ):
                if field_name == "method_compatibility":
                    continue
                spec.confirm(field_name, value, evidence="clarification manager")

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmed": dict(self.confirmed),
            "uncertain": sorted(self.uncertain),
            "pending": self.pending_fields(),
            "history": list(self.history),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClarificationManager":
        mgr = cls()
        mgr.confirmed = dict(data.get("confirmed") or {})
        mgr.uncertain = set(data.get("uncertain") or [])
        mgr.history = list(data.get("history") or [])
        return mgr
