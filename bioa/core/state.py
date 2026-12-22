"""Task state machine (Roadmap Phase 6.5).

States: IDLE → INSPECTING → CLARIFYING → PLANNING → WAITING_APPROVAL →
RUNNING → VALIDATING → PRESENTING → COMPLETED | FAILED.

Progress events must come from real execution; the state machine records
transitions and allows recovery from FAILED/CLARIFYING.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any


class TaskState(str, Enum):
    IDLE = "IDLE"
    INSPECTING = "INSPECTING"
    CLARIFYING = "CLARIFYING"
    PLANNING = "PLANNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    RUNNING = "RUNNING"
    VALIDATING = "VALIDATING"
    PRESENTING = "PRESENTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


_TRANSITIONS: dict[TaskState, set[TaskState]] = {
    TaskState.IDLE: {TaskState.INSPECTING, TaskState.CLARIFYING, TaskState.PLANNING},
    TaskState.INSPECTING: {TaskState.CLARIFYING, TaskState.PLANNING, TaskState.FAILED, TaskState.IDLE},
    TaskState.CLARIFYING: {TaskState.INSPECTING, TaskState.PLANNING, TaskState.IDLE, TaskState.FAILED},
    TaskState.PLANNING: {TaskState.WAITING_APPROVAL, TaskState.CLARIFYING, TaskState.FAILED, TaskState.IDLE},
    TaskState.WAITING_APPROVAL: {TaskState.RUNNING, TaskState.PLANNING, TaskState.CLARIFYING, TaskState.IDLE, TaskState.FAILED},
    TaskState.RUNNING: {TaskState.VALIDATING, TaskState.FAILED},
    TaskState.VALIDATING: {TaskState.PRESENTING, TaskState.FAILED},
    TaskState.PRESENTING: {TaskState.COMPLETED, TaskState.FAILED},
    TaskState.COMPLETED: {TaskState.IDLE, TaskState.INSPECTING, TaskState.PLANNING},
    TaskState.FAILED: {TaskState.IDLE, TaskState.INSPECTING, TaskState.CLARIFYING, TaskState.PLANNING, TaskState.WAITING_APPROVAL},
}


class InvalidTransition(ValueError):
    pass


class TaskStateMachine:
    def __init__(self, initial: TaskState = TaskState.IDLE):
        self.state = TaskState(initial)
        self.history: list[dict[str, Any]] = [self._entry(self.state, "init", {})]

    @staticmethod
    def _entry(state: TaskState, reason: str, extra: dict[str, Any]) -> dict[str, Any]:
        return {
            "state": state.value,
            "at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            **extra,
        }

    def can_transition(self, target: TaskState | str) -> bool:
        return TaskState(target) in _TRANSITIONS[self.state]

    def transition(self, target: TaskState | str, *, reason: str = "", **extra: Any) -> TaskState:
        target = TaskState(target)
        if target not in _TRANSITIONS[self.state]:
            raise InvalidTransition(f"illegal transition {self.state.value} -> {target.value}")
        self.state = target
        self.history.append(self._entry(target, reason, extra))
        return self.state

    def fail(self, reason: str, **extra: Any) -> TaskState:
        if TaskState.FAILED not in _TRANSITIONS[self.state]:
            raise InvalidTransition(f"cannot fail from {self.state.value}")
        return self.transition(TaskState.FAILED, reason=reason, **extra)

    def progress(self) -> dict[str, Any]:
        states = [h["state"] for h in self.history]
        return {"state": self.state.value, "steps": states, "history": list(self.history)}
