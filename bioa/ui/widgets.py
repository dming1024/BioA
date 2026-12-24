"""Textual widgets for the BioA TUI."""

from __future__ import annotations

import io
import time
from typing import Any

from rich.console import Console, RenderableType
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from bioa.services import shorten_path
from bioa.ui import render as R


def renderable_to_text(renderable: RenderableType, *, width: int = 120) -> str:
    """Render a Rich renderable to plain text (used for copying transcripts)."""
    stream = io.StringIO()
    console = Console(
        file=stream,
        width=width,
        force_terminal=False,
        color_system=None,
        highlight=False,
    )
    try:
        console.print(renderable)
    except Exception:
        return str(renderable)
    return stream.getvalue().rstrip()


class CopyableStatic(Static):
    """Static widget whose text can be extracted for mouse-selection copy.

    Textual 8 wraps Rich renderables (Panel/Table/Group) in a ``RichVisual``
    for which the default ``get_selection`` returns ``None``. We fall back to
    rendering the original renderable at the widget width so every visible
    message, proposal card and system panel is selectable and copyable.
    """

    def get_selection(self, selection):
        try:
            result = super().get_selection(selection)
        except Exception:
            result = None
        if result is not None:
            return result
        width = self.size.width if self.size.width > 0 else 120
        text = renderable_to_text(self.content, width=width)
        if not text:
            return None
        return selection.extract(text), "\n"


class TopBar(Horizontal):
    def compose(self) -> ComposeResult:
        yield Static(id="top-brand")
        yield Static(id="top-project")
        yield Static(id="top-model")

    def on_mount(self) -> None:
        self.update_bar(None, None, False)

    def update_bar(
        self, project: dict[str, Any] | None, settings: Any, pending: bool = False
    ) -> None:
        brand = R.brand_text()
        brand.append("  terminal agent", style=R.MUTED)
        self.query_one("#top-brand", Static).update(brand)

        proj = Text()
        if project:
            if project.get("blank"):
                proj.append("工作目录 ", style=R.MUTED)
                proj.append(
                    str(
                        project.get("data_root")
                        or "未选择 · 直接在对话中给出数据路径，或用 /cd 切换"
                    ),
                    style=R.SUBTLE,
                )
            else:
                proj.append("项目 ", style=R.MUTED)
                proj.append(str(project.get("name")), style=f"bold {R.TEXT}")
                proj.append("  ·  ", style=R.MUTED)
                proj.append(
                    str(project.get("data_root") or "未设置数据目录"), style=R.SUBTLE
                )
        if pending:
            proj.append("  ·  ", style=R.MUTED)
            proj.append("待确认", style=f"bold {R.WARNING}")
        self.query_one("#top-project", Static).update(proj)

        model = Text()
        if settings is not None:
            color = R.SUCCESS if settings.llm_enabled else R.WARNING
            model.append("● ", style=color)
            model.append(settings.model_label, style=color)
        self.query_one("#top-model", Static).update(model)


class WelcomeBanner(CopyableStatic):
    def __init__(self, project: dict[str, Any], view: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(R.welcome_panel(project, view), **kwargs)


class UserMessage(CopyableStatic):
    def __init__(self, content: str, **kwargs: Any) -> None:
        self.content_text = content
        text = Text()
        text.append("❯ ", style=f"bold {R.ACCENT}")
        text.append(content, style=R.TEXT)
        super().__init__(text, **kwargs)

    def plain_text(self) -> str:
        return f"❯ {self.content_text}"


class AssistantMessage(Vertical):
    _LABELS = {
        "text": ("✻ BioA", R.ACCENT),
        "question": ("? BioA · 需要补充信息", R.WARNING),
        "result": ("✔ BioA · 分析结果", R.SUCCESS),
        "error": ("✖ BioA · 出错了", R.ERROR),
    }

    def __init__(
        self,
        content: str,
        *,
        kind: str = "text",
        meta: dict[str, Any] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._content = content or ""
        self._kind = kind
        self._meta = meta
        self._artifacts = artifacts or []

    def compose(self) -> ComposeResult:
        label, color = self._LABELS.get(self._kind, self._LABELS["text"])
        header = Text(f"⏺ {label}", style=f"bold {color}")
        yield CopyableStatic(header, classes="msg-label")
        if self._content.strip():
            if self._kind == "error":
                yield CopyableStatic(Text(self._content, style=R.ERROR), classes="msg-error")
            else:
                yield Markdown(self._content, classes="msg-markdown")
        if self._artifacts:
            yield CopyableStatic(R.artifact_table(self._artifacts), classes="artifact-table")
        if self._meta:
            yield CopyableStatic(R.meta_line(self._meta), classes="meta-line")

    def plain_text(self) -> str:
        label, _color = self._LABELS.get(self._kind, self._LABELS["text"])
        parts = [f"⏺ {label}"]
        if self._content.strip():
            parts.append(self._content.strip())
        if self._artifacts:
            parts.append(renderable_to_text(R.artifact_table(self._artifacts)))
        if self._meta:
            parts.append(renderable_to_text(R.meta_line(self._meta)))
        return "\n".join(part for part in parts if part.strip())


class SystemMessage(CopyableStatic):
    def __init__(self, renderable: RenderableType, **kwargs: Any) -> None:
        self._renderable = renderable
        super().__init__(renderable, **kwargs)
        self.add_class("sys-message")

    def plain_text(self) -> str:
        return renderable_to_text(self._renderable)


class ThinkingIndicator(Static):
    """Claude-style live activity trace.

    Shows a spinner + elapsed time for the active step and keeps a compact
    checklist of completed steps so long analyses visibly progress instead of
    appearing frozen.
    """

    _FRAMES = ("✢", "✳", "✶", "✻", "✽", "✻", "✶", "✳")

    def __init__(self, label: str = "BioA 正在思考", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._label = label
        self._current = label
        self._detail: str | None = None
        self._events: list[dict[str, Any]] = []
        self._started = time.monotonic()
        self._frame = 0
        self._timer = None

    def on_mount(self) -> None:
        self._tick()
        self._timer = self.set_interval(0.12, self._tick)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()

    def set_stage(
        self,
        message: str,
        *,
        detail: str | None = None,
        stage: str | None = None,
    ) -> None:
        now = time.monotonic()
        if self._events:
            self._events[-1].setdefault("done_at", now)
        self._events.append(
            {
                "stage": stage,
                "message": message,
                "detail": detail,
                "at": now,
            }
        )
        self._current = message
        self._detail = detail
        if getattr(self, "is_mounted", False):
            self._tick()

    # Compatibility name used by callers that pass a structured event dict.
    def apply_event(self, event: dict[str, Any]) -> None:
        self.set_stage(
            str(event.get("message") or self._label),
            detail=(
                str(event["detail"])
                if event.get("detail") is not None
                else None
            ),
            stage=(
                str(event["stage"])
                if event.get("stage") is not None
                else None
            ),
        )

    def _tick(self) -> None:
        now = time.monotonic()
        elapsed = now - self._started
        frame = self._FRAMES[self._frame % len(self._FRAMES)]
        self._frame += 1
        t = Text()
        t.append(f"{frame} ", style=f"bold {R.ACCENT}")
        t.append(f"{self._current}… ", style=R.ACCENT_SOFT)
        if self._detail:
            t.append(f"{self._detail}  ", style=R.SUBTLE)
        t.append(f"{elapsed:.1f}s", style=R.MUTED)
        completed = self._events[:-1] if self._events else []
        if completed:
            for item in completed[-8:]:
                at = item.get("at", now)
                done_at = item.get("done_at", at)
                t.append("\n")
                t.append("  ✓ ", style=f"bold {R.SUCCESS}")
                t.append(str(item.get("message") or ""), style=R.SUBTLE)
                detail = item.get("detail")
                if detail:
                    t.append(f" · {detail}", style=R.MUTED)
                if done_at > at:
                    t.append(f"  ({(done_at - at):.1f}s)", style=R.MUTED)
        self.update(t)


class ProposalCard(Vertical):
    class Confirmed(Message):
        pass

    class Cancelled(Message):
        pass

    def __init__(
        self,
        proposal: dict[str, Any],
        *,
        active: bool = True,
        task_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.proposal = proposal
        self.active = active
        self.task_id = task_id
        self._resolved_status: str | None = None
        self.add_class("proposal-card")
        if active:
            self.add_class("proposal-active")

    def compose(self) -> ComposeResult:
        title = Text()
        title.append("待确认分析方案", style=f"bold {R.ACCENT_SOFT}")
        if self.task_id:
            title.append(f"  ·  任务 {str(self.task_id)[:8]}", style=R.MUTED)
        yield CopyableStatic(title, classes="proposal-title")
        yield CopyableStatic(R.proposal_renderable(self.proposal), classes="proposal-body")
        if self.active:
            yield Horizontal(
                Button("确认执行", id="proposal-confirm", variant="primary"),
                Button("取消", id="proposal-cancel"),
                classes="proposal-actions",
            )
            hint = Text(
                "确认后才会运行预置 R 脚本。回复“确认”/“取消”，或用 /confirm、/cancel；"
                "输入补充要求会继续修改方案。",
                style=R.MUTED,
            )
            yield CopyableStatic(hint, classes="proposal-hint")
        else:
            yield CopyableStatic(
                Text("（此方案已处理）", style=f"italic {R.MUTED}"),
                classes="proposal-resolved",
            )

    @on(Button.Pressed, "#proposal-confirm")
    def _confirm(self, event: Button.Pressed) -> None:
        event.stop()
        if self.active:
            self.post_message(self.Confirmed())

    @on(Button.Pressed, "#proposal-cancel")
    def _cancel(self, event: Button.Pressed) -> None:
        event.stop()
        if self.active:
            self.post_message(self.Cancelled())

    async def mark_resolved(self, status: str) -> None:
        """Replace the action row with a permanent status note."""
        if not self.active:
            return
        self.active = False
        self._resolved_status = status
        self.remove_class("proposal-active")
        try:
            await self.remove_children(".proposal-actions")
            await self.remove_children(".proposal-hint")
        except Exception:
            pass
        labels = {
            "confirmed": ("✓ 已确认执行", R.SUCCESS),
            "cancelled": ("✕ 已取消", R.WARNING),
            "superseded": ("↻ 已被新方案替换", R.MUTED),
        }
        text, color = labels.get(status, labels["cancelled"])
        await self.mount(
            CopyableStatic(Text(text, style=f"bold {color}"), classes="proposal-resolved")
        )

    def plain_text(self) -> str:
        title = "待确认分析方案"
        if self.task_id:
            title += f" · 任务 {str(self.task_id)[:8]}"
        parts = [title, renderable_to_text(R.proposal_renderable(self.proposal))]
        if self._resolved_status:
            resolved_labels = {
                "confirmed": "✓ 已确认执行",
                "cancelled": "✕ 已取消",
                "superseded": "↻ 已被新方案替换",
            }
            parts.append(resolved_labels.get(self._resolved_status, self._resolved_status))
        return "\n".join(part for part in parts if part.strip())


class SlashMenu(OptionList):
    pass


class Composer(TextArea):
    class SendRequested(Message):
        pass

    class CompleteRequested(Message):
        pass

    class HistoryRequested(Message):
        def __init__(self, direction: str) -> None:
            self.direction = direction
            super().__init__()

    class NavRequested(Message):
        def __init__(self, direction: str, *, select: bool = False) -> None:
            self.direction = direction
            self.select = select
            super().__init__()

    class DismissRequested(Message):
        pass

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("placeholder", "描述你的分析需求，或输入 / 查看命令…")
        super().__init__(soft_wrap=True, show_line_numbers=False, tab_behavior="focus", **kwargs)

    def _slash_like(self) -> bool:
        value = self.text
        return value.startswith("/") and " " not in value and "\n" not in value

    def _history_allowed(self, key: str) -> bool:
        """Up/Down navigate input history only at the first/last line."""
        start, end = self.selection
        if start != end:
            return False
        row = self.cursor_location[0]
        if key == "up":
            return row == 0
        lines = self.document.lines
        return row >= max(0, len(lines) - 1)

    async def _on_key(self, event: events.Key) -> None:
        key = event.key
        if key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.SendRequested())
            return
        if key in ("ctrl+j", "alt+enter", "shift+enter"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        if key in ("up", "down") and self._slash_like():
            event.stop()
            event.prevent_default()
            self.post_message(self.NavRequested(key))
            return
        if key in ("up", "down") and self._history_allowed(key):
            event.stop()
            event.prevent_default()
            self.post_message(self.HistoryRequested(key))
            return
        if key == "tab":
            event.stop()
            event.prevent_default()
            self.post_message(self.CompleteRequested())
            return
        if key == "escape" and self._slash_like():
            event.stop()
            event.prevent_default()
            self.post_message(self.DismissRequested())
            return
        await super()._on_key(event)

    def set_text(self, value: str) -> None:
        self.load_text(value)
        try:
            lines = value.split("\n")
            self.move_cursor((len(lines) - 1, len(lines[-1])), select=False)
        except Exception:
            pass
        self.focus()


class InputArea(Vertical):
    def compose(self) -> ComposeResult:
        yield SlashMenu(id="slash-menu")
        yield Composer(id="composer")
        yield Static(id="attachment-line")
        yield Static(id="input-hint")

    def on_mount(self) -> None:
        self.query_one("#slash-menu", SlashMenu).display = False
        self.query_one("#attachment-line", Static).display = False
        self.update_hint()

    def update_hint(self) -> None:
        hint = Text()
        hint.append(" Enter", style=f"bold {R.TEXT}")
        hint.append(" 发送  ·  ", style=R.MUTED)
        hint.append("Ctrl+J", style=f"bold {R.TEXT}")
        hint.append(" 换行  ·  ", style=R.MUTED)
        hint.append("↑↓", style=f"bold {R.TEXT}")
        hint.append(" 历史  ·  ", style=R.MUTED)
        hint.append("/", style=f"bold {R.TEXT}")
        hint.append(" 命令  ·  ", style=R.MUTED)
        hint.append("Ctrl+C", style=f"bold {R.TEXT}")
        hint.append(" 复制/清空/退出  ·  ", style=R.MUTED)
        hint.append("Ctrl+B", style=f"bold {R.TEXT}")
        hint.append(" 侧栏", style=R.MUTED)
        self.query_one("#input-hint", Static).update(hint)

    def set_attachments(self, attachments: dict[str, str]) -> None:
        line = self.query_one("#attachment-line", Static)
        if not attachments:
            line.display = False
            return
        t = Text()
        t.append(" 📎 附件  ", style=f"bold {R.ACCENT_SOFT}")
        for idx, (key, path) in enumerate(attachments.items()):
            if idx:
                t.append("   ", style=R.MUTED)
            t.append(f"{key}", style=f"bold {R.TEXT}")
            t.append("=", style=R.MUTED)
            t.append(shorten_path(path, 36), style=R.SUBTLE)
        t.append("   /clear-attach 清除", style=R.MUTED)
        line.update(t)
        line.display = True


class Sidebar(VerticalScroll):
    def compose(self) -> ComposeResult:
        yield Static(id="sidebar-content")

    def set_view(self, view: dict[str, Any]) -> None:
        self.query_one("#sidebar-content", Static).update(R.sidebar_renderable(view))


class Conversation(VerticalScroll):
    """Scrolling transcript; helper methods mount and auto-scroll."""

    def add_widget(self, widget: Widget) -> Widget:
        self.mount(widget)
        self.call_after_refresh(self.scroll_end, animate=False)
        return widget

    def clear_all(self) -> None:
        for child in list(self.children):
            child.remove()

    def transcript_text(self, *, include_welcome: bool = False) -> str:
        """Plain-text copy of the visible conversation timeline."""
        chunks: list[str] = []
        for child in self.children:
            if not include_welcome and isinstance(child, WelcomeBanner):
                continue
            plain = getattr(child, "plain_text", None)
            if not callable(plain):
                continue
            try:
                text = plain()
            except Exception:
                continue
            if text and text.strip():
                chunks.append(text.rstrip())
        return "\n\n".join(chunks).strip()

    def last_assistant_text(self) -> str | None:
        for child in reversed(self.children):
            if isinstance(child, AssistantMessage):
                try:
                    text = child.plain_text()
                except Exception:
                    continue
                if text.strip():
                    return text
        return None


class StatusBar(Horizontal):
    def compose(self) -> ComposeResult:
        yield Static(id="status-left")
        yield Static(id="status-project")
        yield Static(id="status-right")

    def set_status(
        self,
        state: str,
        *,
        project: dict[str, Any] | None = None,
        settings: Any = None,
        jobs: list[Any] | None = None,
    ) -> None:
        left = Text()
        colors = {
            "idle": R.SUCCESS,
            "busy": R.ACCENT,
            "background": R.ACCENT,
            "pending": R.WARNING,
            "error": R.ERROR,
            "warn": R.WARNING,
        }
        color = colors.get(state, R.SUCCESS)
        labels = {
            "idle": "就绪",
            "busy": "运行中",
            "background": "后台运行中",
            "pending": "待确认",
            "error": "出错",
            "warn": "提示",
        }
        dot = "◐" if state in ("busy", "background") else "●"
        left.append(f" {dot} ", style=f"bold {color}")
        left.append(labels.get(state, state), style=color)
        active = [j for j in (jobs or []) if getattr(j, "active", False)]
        if active:
            job = active[0]
            stage = (
                getattr(job, "current_message", None)
                or getattr(job, "label", None)
                or "分析"
            )
            left.append(" ", style="")
            left.append(f"({len(active)}) ", style=f"bold {R.INFO}")
            left.append(str(stage)[:36], style=R.SUBTLE)
        self.query_one("#status-left", Static).update(left)

        mid = Text()
        if project:
            if project.get("blank"):
                data_root = project.get("data_root")
                mid.append(
                    shorten_path(data_root, 48) if data_root else "空白会话 · 未选择工作目录",
                    style=R.SUBTLE,
                )
            else:
                mid.append(str(project.get("name", "")), style=f"bold {R.TEXT}")
        self.query_one("#status-project", Static).update(mid)

        right = Text()
        if settings is not None:
            right.append(settings.model_label, style=R.SUBTLE)
            right.append(" ")
        self.query_one("#status-right", Static).update(right)
