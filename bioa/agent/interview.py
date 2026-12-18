"""Interview questions, affirmative detection and state-transition guards."""

from __future__ import annotations

import re
from typing import Any

from bioa.agent.context import Readiness
from bioa.skills.contract import ParamSpec, SkillContract

AFFIRMATIVE_WORDS = frozenset(
    {
        "yes", "y", "ok", "okay", "run", "confirm", "go",
        "好", "好的", "确认", "确认一下", "确认正确", "运行", "可以", "行",
        "是", "是的", "对", "对的", "正确", "没错", "没问题", "嗯", "嗯嗯",
        "执行", "开始", "确认运行", "继续", "continue", "proceed",
        "确定", "确定一下", "确认无误", "无误", "没有问题",
    }
)
NEGATIVE_WORDS = frozenset(
    {
        "no", "n", "wrong", "incorrect", "不", "不是", "不是的", "不对", "不正确",
        "错误", "错了", "错", "不行", "否", "有误", "搞错了", "说错了",
        "不是这个", "不是这样",
    }
)
CANCEL_WORDS = frozenset(
    {
        "cancel", "abort", "stop", "quit", "退出", "取消", "取消分析", "取消任务",
        "放弃", "放弃吧", "算了", "不用了", "不要了", "不要", "停止", "结束",
        "别做了",
    }
)
_PUNCT = " \t\r\n.!?。！？、，,;；:：\"'“”‘’"
_SPLIT_RE = re.compile(r"[\s,，。.!！?？;；:：、]+")
_PARTICLES = "吧呀啊呢哦嘛了的"

TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "blocked"})


class InvalidStateError(RuntimeError):
    """Raised when a chat action is not legal in the task's current state."""


def _tokens(text: str | None) -> list[str]:
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return []
    tokens: list[str] = []
    for part in _SPLIT_RE.split(cleaned):
        token = part.strip().strip(_PUNCT)
        if token:
            tokens.append(token)
    return tokens


def _matches_words(text: str | None, words: frozenset[str]) -> bool:
    tokens = _tokens(text)
    if not tokens:
        return False
    for token in tokens:
        if token in words:
            continue
        stripped = token.rstrip(_PARTICLES)
        if stripped and stripped in words:
            continue
        return False
    return True


def is_affirmative(text: str | None) -> bool:
    """True only for short standalone affirmative phrases (punctuation-safe)."""
    return _matches_words(text, AFFIRMATIVE_WORDS)


def is_negative(text: str | None) -> bool:
    """True only for short standalone rejection phrases (e.g. 不对/不正确)."""
    return _matches_words(text, NEGATIVE_WORDS)


def is_cancel(text: str | None) -> bool:
    """True only for short standalone cancellation phrases."""
    return _matches_words(text, CANCEL_WORDS)


def starts_with_affirmative(text: str | None) -> bool:
    """True when a multi-part message starts with an affirmative token.

    Example: "正确，用 limma" starts with "正确" so the pending inferred value
    should be confirmed while the rest of the sentence still carries edits.
    """
    tokens = _tokens(text)
    if len(tokens) < 2:
        return False
    first = tokens[0]
    if first in AFFIRMATIVE_WORDS:
        return True
    stripped = first.rstrip(_PARTICLES)
    return bool(stripped) and stripped in AFFIRMATIVE_WORDS


def guard_active(task: Any) -> None:
    if task.state in TERMINAL_STATES:
        raise InvalidStateError(f"task is in terminal state {task.state!r}")


def guard_confirm(task: Any) -> None:
    guard_active(task)
    if task.state != "awaiting_execution_approval":
        raise InvalidStateError(
            "task is not awaiting execution approval "
            f"(state={task.state!r})"
        )


def _param_hint(spec: ParamSpec) -> str:
    parts: list[str] = []
    if spec.description:
        parts.append(spec.description)
    if spec.enum is not None:
        parts.append("可选值: " + "/".join(str(v) for v in spec.enum))
    elif spec.pattern is not None:
        parts.append(f"格式: {spec.pattern}")
    if spec.default is not None:
        parts.append(f"默认: {spec.default}")
    return "，".join(parts) if parts else spec.type


def next_question(contract: SkillContract, readiness: Readiness) -> str:
    """Ask one thing at a time, in the spec's priority order."""
    if readiness.missing_inputs:
        key = readiness.missing_inputs[0]
        description = contract.inputs[key].description
        suffix = f"（{description}）" if description else ""
        return f"请提供输入文件 {key}{suffix} 的绝对路径。"
    if readiness.missing_params:
        key = readiness.missing_params[0]
        return f"请确认参数 {key}（{_param_hint(contract.params[key])}）。"
    if readiness.inferred_required:
        key = readiness.inferred_required[0]
        value = readiness.inferred_values.get(key)
        return f"请确认 {key} = {value!r} 是否正确？"
    if readiness.error:
        return f"参数复核未通过，请重新描述分析参数（{readiness.error}）。"
    return "请补充分析需求。"
