"""Full-screen terminal UI for BioA, built with Textual.

Interaction model follows Claude Code: a scrolling transcript, a persistent
composer at the bottom, slash-command autocomplete, a live activity spinner,
and explicit approval cards before any analysis script is executed.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import queue
import shlex
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from rich.cells import cell_len
from rich.console import RenderableType
from rich.markdown import Markdown as RichMarkdown
from rich.panel import Panel
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.message import Message
from textual.widget import Widget
from textual.widgets import OptionList, Static, TextArea
from textual.widgets.option_list import Option

from bioa import __version__
from bioa.agent.interview import is_affirmative
from bioa.core.config import Settings, get_settings
from bioa.services import (
    JobInfo,
    HistoryEntry,
    ProjectInfo,
    TurnResult,
    cancel_job,
    create_project,
    delete_project,
    get_job,
    history,
    input_history_file,
    list_jobs,
    list_projects,
    project_cleanup_preview,
    project_view,
    reset_project,
    resolve_project,
    send_message,
    set_data_root,
    set_output_dir,
    start_background_turn,
    start_session,
    translate_visualization_slash_command,
)
from bioa.ui import render as R
from bioa.ui.clipboard import (
    CopyOutcome,
    copy_text_detailed,
    terminal_likely_supports_osc52,
)
from bioa.ui.widgets import (
    AssistantMessage,
    Composer,
    Conversation,
    ImageViewerScreen,
    InputArea,
    ProposalCard,
    Sidebar,
    SlashMenu,
    StatusBar,
    StreamingMessage,
    SubagentCard,
    SystemMessage,
    TerminalImage,
    ThinkingIndicator,
    TopBar,
    UserMessage,
    WelcomeBanner,
)

logger = logging.getLogger("bioa.tui")

# (command, args_hint, description)
COMMAND_SPECS: list[tuple[str, str, str]] = [
    ("/help", "", "显示帮助与快捷键"),
    ("/cd", "<目录>", "切换工作目录（无需命名项目）"),
    ("/output", "[<目录>|default]", "设置/查看统一的分析结果输出目录"),
    ("/new", "<名称> [目录]", "新建并切换项目"),
    ("/use", "<名称|ID>", "切换或恢复已有项目"),
    ("/projects", "", "列出全部项目"),
    ("/delete", "<名称|ID> [--yes]", "删除项目及记录（需 --yes 确认）"),
    ("/reset", "[名称|ID] [--yes]", "清空项目历史/任务/产物记录（保留项目）"),
    ("/files", "", "列出当前项目的数据文件"),
    ("/skills", "[名称]", "查看技能库列表或某个技能的数据准备与使用指南"),
    ("/context", "", "查看已确认的上下文记忆"),
    ("/artifacts", "", "列出分析产物"),
    ("/tasks", "", "列出任务记录"),
    ("/jobs", "[cancel <id>|all]", "查看或取消后台分析任务"),
    ("/view", "[路径|文件名|halfblock|ascii]", "全屏查看分析图片（原图协议优先，支持半块/ASCII 回退）"),
    ("/viz", "[history|list|restore [版本|previous]|export [svg|png|pdf|tiff]]", "查看/恢复/导出当前可视化图表"),
    ("/terminal", "", "显示终端能力诊断（图片协议、色彩模式、剪贴板与 tmux/SSH 状态）"),
    ("/attach", "<key>=<path>", "为下一条消息附加输入文件"),
    ("/clear-attach", "", "清空待发送附件"),
    ("/confirm", "", "确认并执行待确认方案"),
    ("/cancel", "", "取消待确认方案"),
    ("/status", "", "显示项目、模型与运行状态"),
    ("/sidebar", "", "展开 / 收起项目侧栏"),
    ("/report", "", "生成 NSFChelp 风格的专业 HTML 分析报告"),
    ("/copy", "[all|last|raw|序号]", "复制对话历史、最后一条回复或指定序号消息到剪贴板"),
    ("/clear", "", "清空当前屏幕显示（保留历史）"),
    ("/exit", "", "退出 BioA"),
]
_COMMAND_NAMES = {spec[0] for spec in COMMAND_SPECS}
_ALIASES = {
    "/quit": "/exit",
    "/q": "/exit",
    "/info": "/status",
    "/cwd": "/cd",
    "/pwd": "/cd",
    "/out": "/output",
    "/skill": "/skills",
    "/results-dir": "/output",
    "/result-dir": "/output",
    "/select": "/select",
    "/mouse": "/select",
    "/select-mode": "/select",
    "/native-select": "/select",
    "/shell": "/shell",
    "/classic": "/shell",
    "/native": "/shell",
}
HISTORY_LIMIT = 60
INPUT_HISTORY_LIMIT = 500

# Commands that are safe to run while a foreground turn is still executing.
# Input messages are always accepted (queued as supplements); these read-only
# commands are answered immediately without disturbing the running turn.
_BUSY_SAFE_COMMANDS = frozenset(
    {
        "/help",
        "/status",
        "/jobs",
        "/copy",
        "/files",
        "/skills",
        "/context",
        "/artifacts",
        "/tasks",
        "/view",
        "/terminal",
        "/output",
        "/sidebar",
        "/select",
        "/attach",
        "/clear-attach",
    }
)


def _call_send_message(
    fn: Any, project_id: str, **kwargs: Any
) -> Any:
    """Call ``send_message`` with ``cancel_event`` only when supported.

    Test doubles and embedders may provide a narrower signature; filtering
    keeps cooperative cancellation optional without breaking them.
    """
    cancel_event = kwargs.get("cancel_event")
    if cancel_event is not None:
        try:
            params = inspect.signature(fn).parameters
            accepts = "cancel_event" in params or any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in params.values()
            )
        except (TypeError, ValueError):
            accepts = True
        if not accepts:
            kwargs.pop("cancel_event", None)
    return fn(project_id, **kwargs)


class BackgroundJobFinished(Message):
    """Thread-safe notification posted when a background job completes."""

    def __init__(self, job: JobInfo) -> None:
        super().__init__()
        self.job = job


class BackgroundJobUpdated(Message):
    """Thread-safe notification posted when a background job advances."""

    def __init__(self, job: JobInfo) -> None:
        super().__init__()
        self.job = job


def _usage(cmd: str) -> str:
    for name, args, desc in COMMAND_SPECS:
        if name == cmd:
            return f"{name} {args}".strip() + f" — {desc}"
    return cmd


_CLEANUP_FLAGS = {"--yes", "-y", "--purge-results"}


def _parse_cleanup_args(arg: str) -> tuple[list[str], bool, bool]:
    try:
        tokens = shlex.split(arg)
    except ValueError as exc:
        raise ValueError(f"参数解析失败：{exc}") from exc
    unknown = [
        token
        for token in tokens
        if token.startswith("-") and token not in _CLEANUP_FLAGS
    ]
    if unknown:
        raise ValueError(f"未知选项：{', '.join(unknown)}")
    yes = any(token in ("--yes", "-y") for token in tokens)
    purge = "--purge-results" in tokens
    targets = [token for token in tokens if token not in _CLEANUP_FLAGS]
    return targets, yes, purge


class BioAApp(App):
    """Interactive BioA terminal application."""

    CSS_PATH = "theme.tcss"
    TITLE = "BioA"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+b", "toggle_sidebar", "侧栏", show=False, priority=True),
        Binding("ctrl+l", "clear_screen", "清屏", show=False, priority=True),
        Binding("ctrl+c", "interrupt", "中断", show=False, priority=True),
        Binding("ctrl+shift+c", "copy_selection", "复制选中", show=False, priority=True),
        Binding("ctrl+insert", "copy_selection", "复制选中", show=False, priority=True),
        Binding("super+c", "copy_selection", "复制选中", show=False, priority=True),
        Binding("ctrl+d", "quit_app", "退出", show=False, priority=True),
        Binding("f1", "show_help", "帮助", show=False, priority=True),
        Binding("f2", "toggle_selection_mode", "终端原生选择", show=False, priority=True),
        Binding("ctrl+shift+s", "toggle_selection_mode", "终端原生选择", show=False, priority=True),
        Binding("pageup", "scroll_conversation_up", "上翻", show=False, priority=True),
        Binding("pagedown", "scroll_conversation_down", "下翻", show=False, priority=True),
        Binding("shift+pageup", "scroll_conversation_up", "上翻", show=False, priority=True),
        Binding("shift+pagedown", "scroll_conversation_down", "下翻", show=False, priority=True),
        Binding("alt+up", "scroll_conversation_line_up", "上滚", show=False, priority=True),
        Binding("alt+down", "scroll_conversation_line_down", "下滚", show=False, priority=True),
        Binding("ctrl+home", "scroll_conversation_top", "顶部", show=False, priority=True),
        Binding("ctrl+end", "scroll_conversation_bottom", "底部", show=False, priority=True),
    ]

    @staticmethod
    def _normalize_usage(raw: Any) -> dict[str, int]:
        data = raw if isinstance(raw, dict) else {}
        return {
            "prompt_tokens": max(0, int(data.get("prompt_tokens") or 0)),
            "completion_tokens": max(0, int(data.get("completion_tokens") or 0)),
            "total_tokens": max(0, int(data.get("total_tokens") or 0)),
            "calls": max(0, int(data.get("calls") or 0)),
        }

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        project: ProjectInfo | None = None,
        project_key: str | None = None,
        data_root: str | None = None,
        llm: Any | None = None,
        blank_session: bool | None = None,
    ) -> None:
        super().__init__()
        self.settings = settings or get_settings()
        if project is None and project_key is None and data_root is None:
            # Default working directory is the process current working
            # directory; it can be changed or created interactively later.
            info = start_session(os.getcwd())
            blank = True if blank_session is None else bool(blank_session)
        else:
            info = project or resolve_project(project_key, data_root=data_root)
            blank = bool(blank_session) if blank_session is not None else False
        self._blank_session = blank
        self.view: dict[str, Any] = project_view(info.id, self.settings)
        self.token_usage: dict[str, int] = self._normalize_usage(
            self.view.get("token_usage")
        )
        self.project: dict[str, Any] = {
            "id": info.id,
            "name": info.name,
            "data_root": info.data_root,
            "output_dir": self.view.get("output_dir"),
            "blank": blank,
        }
        self.llm = llm
        self.pending_proposal: dict[str, Any] | None = self.view.get("pending")
        self.active_card: ProposalCard | None = None
        self.attachments: dict[str, str] = {}
        self.busy = False
        self._thinking: ThinkingIndicator | None = None
        self._stream_widget: StreamingMessage | None = None
        self._stream_id: str | None = None
        self._stream_buffer: str = ""
        self._progress_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._progress_timer: Any | None = None
        self._pending_inputs: deque[dict[str, Any]] = deque()
        self._active_input_task: Any | None = None
        self._tracked_jobs: set[str] = set()
        self._handled_jobs: set[str] = set()
        self._subagent_cards: dict[str, SubagentCard] = {}
        self._jobs_timer: Any | None = None
        self._jobs_signature: tuple[Any, ...] = ()
        self._slash_choices: list[tuple[str, str, str]] = []
        self._slash_ids: list[str] = []
        self._slash_index = 0
        self._last_ctrl_c = 0.0
        self._sidebar_user_toggled = False
        self._terminal_selection_mode = False
        self._shell_mode_requested = False
        self._mounted = False
        # bash-like input history for the composer
        self._input_history: list[str] = []
        self._history_index: int | None = None
        self._history_draft = ""
        self._pending_programmatic_text: str | None = None
        self._suppress_slash_until_edit: str | None = None
        # Mouse drag-selection auto-copies on release (Claude/terminal-like).
        # Disable with BIOA_COPY_ON_SELECT=0 and copy explicitly with Ctrl+C.
        copy_on_select = os.environ.get("BIOA_COPY_ON_SELECT", "").strip().lower()
        self._selection_copy_enabled = copy_on_select not in (
            "0",
            "false",
            "no",
            "off",
        )
        # Terminals such as MobaXterm/PuTTY/Xshell silently ignore OSC 52.  When
        # no native clipboard helper is available either, the first selection
        # copy switches to terminal-native selection so drag-copy reaches other
        # applications.  ``BIOA_AUTO_NATIVE_SELECT=0`` disables the fallback.
        auto_native = os.environ.get("BIOA_AUTO_NATIVE_SELECT", "").strip().lower()
        self._auto_native_fallback = auto_native not in (
            "0",
            "false",
            "no",
            "off",
        )
        self._thinking_last_paint = 0.0
        self._stream_last_paint = 0.0
        self._stream_painted_text: str | None = None
        self._last_auto_selection_sig: Any | None = None
        self._pointer_shift = False
        self._active_cancel: threading.Event | None = None
        self._cancel_requested = False
        self._shell_proc: Any | None = None
        self._last_image: dict[str, Any] | None = None
        self._scrolled_up = False

    # ------------------------------------------------------------------ compose
    def compose(self) -> ComposeResult:
        yield TopBar(id="topbar")
        with Horizontal(id="body"):
            yield Sidebar(id="sidebar")
            yield Conversation(id="conversation")
        yield InputArea(id="input-area")
        yield StatusBar(id="statusbar")

    async def on_mount(self) -> None:
        self.topbar = self.query_one("#topbar", TopBar)
        self.sidebar = self.query_one("#sidebar", Sidebar)
        self.conversation = self.query_one("#conversation", Conversation)
        self.input_area = self.query_one("#input-area", InputArea)
        self.composer = self.query_one("#composer", Composer)
        self.slash_menu = self.query_one("#slash-menu", SlashMenu)
        self.status_bar = self.query_one("#statusbar", StatusBar)
        self._mounted = True
        self._scrolled_up = False
        # Keep startup clean (Claude-style): the project sidebar is opt-in via
        # Ctrl+B or /sidebar and hidden by default at every terminal width.
        self._set_sidebar_visible(False)
        self._load_input_history()
        try:
            existing_jobs = list_jobs()
            self._handled_jobs = {j.job_id for j in existing_jobs if j.finished}
            for job in existing_jobs:
                if job.active and job.project_id == str(self.project.get("id")):
                    self._tracked_jobs.add(job.job_id)
            if self._tracked_jobs or existing_jobs:
                self._ensure_jobs_timer()
        except Exception:
            logger.debug("failed to restore background job tracking", exc_info=True)
        await self._refresh_chrome(refresh_data=False)
        await self._load_transcript()
        try:
            from bioa.ui.terminal_image import take_probe_pending_input

            pending = take_probe_pending_input()
        except Exception:
            pending = ""
        if pending:
            cleaned = "".join(
                ch
                for ch in pending.replace("\r", "\n")
                if ch.isprintable() or ch in "\n\t "
            ).strip("\n")
            if cleaned:
                try:
                    self.composer.load_text(cleaned)
                    lines = cleaned.split("\n")
                    self.composer.move_cursor(
                        (len(lines) - 1, len(lines[-1])), select=False
                    )
                except Exception:
                    pass
        self.call_after_refresh(self.composer.focus)

    @property
    def active_jobs(self) -> list[JobInfo]:
        """Currently running background jobs for the active project."""
        try:
            return list_jobs(
                project_id=str(self.project.get("id")), active_only=True
            )
        except Exception:
            return []

    async def on_event(self, event: events.Event) -> None:
        # Track Shift modifier on mouse events so Shift+drag selections are
        # left to the terminal's native selection instead of triggering BioA's
        # internal auto-copy on release.
        if isinstance(event, events.MouseEvent):
            self._pointer_shift = bool(getattr(event, "shift", False))
        await super().on_event(event)

    def on_resize(self, event: events.Resize) -> None:
        if not self._mounted or self._sidebar_user_toggled:
            return
        if self.sidebar.display:
            self._set_sidebar_visible(False)

    def _set_sidebar_visible(self, visible: bool) -> None:
        try:
            self.sidebar.display = visible
        except Exception:
            pass

    # --------------------------------------------------------- input history
    def _input_history_path(self) -> Path | None:
        try:
            return input_history_file(self.settings, str(self.project["id"]))
        except Exception:
            return None

    def _load_input_history(self) -> None:
        entries: list[str] = []
        path = self._input_history_path()
        if path is not None and path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    entries = [
                        str(item).strip()
                        for item in raw
                        if isinstance(item, str) and item.strip()
                    ]
            except (OSError, ValueError):
                entries = []
        if not entries:
            try:
                for entry in history(str(self.project["id"]), limit=None):
                    text = (entry.content or "").strip()
                    if entry.role != "user" or not text:
                        continue
                    if text in ("(confirm)", "(cancel)"):
                        continue
                    if not entries or entries[-1] != text:
                        entries.append(text)
            except Exception:
                logger.exception("failed to seed input history from project messages")
        self._input_history = entries[-INPUT_HISTORY_LIMIT:]
        self._history_index = None
        self._history_draft = ""
        self._pending_programmatic_text = None
        self._suppress_slash_until_edit = None

    def _record_input_history(self, text: str) -> None:
        cleaned = (text or "").strip()
        if cleaned:
            if not self._input_history or self._input_history[-1] != cleaned:
                self._input_history.append(cleaned)
            if len(self._input_history) > INPUT_HISTORY_LIMIT:
                self._input_history = self._input_history[-INPUT_HISTORY_LIMIT:]
            path = self._input_history_path()
            if path is not None:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(
                        json.dumps(self._input_history, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    tmp.replace(path)
                except OSError:
                    logger.exception("failed to persist input history")
        self._history_index = None
        self._history_draft = ""
        self._suppress_slash_until_edit = None

    def _set_composer_from_history(self, value: str) -> None:
        self._pending_programmatic_text = value
        self._suppress_slash_until_edit = value
        self.composer.load_text(value)
        try:
            lines = value.split("\n")
            self.composer.move_cursor(
                (len(lines) - 1, len(lines[-1])), select=False
            )
        except Exception:
            pass
        self._update_slash_menu()

    def _navigate_history(self, direction: str) -> None:
        if direction == "up":
            if not self._input_history:
                return
            if self._history_index is None:
                self._history_draft = self.composer.text
                self._history_index = len(self._input_history) - 1
            else:
                self._history_index = max(0, self._history_index - 1)
            self._set_composer_from_history(
                self._input_history[self._history_index]
            )
            return
        if self._history_index is None:
            return
        self._history_index += 1
        if self._history_index >= len(self._input_history):
            self._history_index = None
            draft = self._history_draft
            self._history_draft = ""
            self._set_composer_from_history(draft)
        else:
            self._set_composer_from_history(
                self._input_history[self._history_index]
            )

    @on(Composer.HistoryRequested)
    def _on_history_requested(self, event: Composer.HistoryRequested) -> None:
        self._navigate_history(event.direction)

    # ---------------------------------------------------------------- rendering
    async def _load_transcript(self) -> None:
        """Render welcome banner + persisted project history."""
        await self.conversation.remove_children()
        self.active_card = None
        self._subagent_cards = {}
        self._stream_widget = None
        self._stream_id = None
        self._stream_buffer = ""
        self._stream_painted_text = None
        self.token_usage = self._normalize_usage(self.view.get("token_usage"))
        widgets: list[Widget] = [
            WelcomeBanner(self.project, self.view, classes="welcome-banner")
        ]
        entries = await asyncio.to_thread(
            history, str(self.project["id"]), limit=HISTORY_LIMIT
        )
        active_task = (self.pending_proposal or {}).get("task_id")
        active_idx: int | None = None
        for idx, entry in enumerate(entries):
            if (
                entry.message_type == "approval_request"
                and entry.task_id == active_task
            ):
                active_idx = idx
        for idx, entry in enumerate(entries):
            widget = self._history_widget(entry, active=(idx == active_idx))
            if widget is not None:
                widgets.append(widget)
                if isinstance(widget, ProposalCard) and widget.active:
                    self.active_card = widget
        if active_task and self.active_card is None and self.pending_proposal:
            card = ProposalCard(
                self.pending_proposal["proposal"],
                active=True,
                task_id=active_task,
            )
            widgets.append(card)
            self.active_card = card
        for entry in reversed(entries):
            payload = entry.payload or {}
            image = payload.get("image") if isinstance(payload, dict) else None
            if isinstance(image, dict) and image.get("path"):
                self._last_image = dict(image)
                break
        await self.conversation.mount(*widgets)
        for job in self.active_jobs:
            self._ensure_subagent_card(job)
        self.conversation.anchor()

    def _history_widget(
        self, entry: HistoryEntry, *, active: bool = False
    ) -> Widget | None:
        if entry.role == "user":
            label = {"(confirm)": "确认执行", "(cancel)": "取消方案"}.get(
                entry.content.strip(), entry.content
            )
            return UserMessage(label, classes="msg-user")
        payload = entry.payload or {}
        if entry.message_type == "approval_request":
            proposal = payload.get("proposal")
            if isinstance(proposal, dict):
                return ProposalCard(
                    proposal, active=active, task_id=entry.task_id
                )
            return AssistantMessage(entry.content, kind="text")
        if entry.message_type == "question":
            return AssistantMessage(entry.content, kind="question")
        if entry.message_type == "result":
            artifacts = payload.get("artifacts") if isinstance(payload, dict) else []
            image = payload.get("image") if isinstance(payload, dict) else None
            meta = {
                "skill": payload.get("skill"),
                "task_id": entry.task_id,
                "state": "completed",
            }
            return AssistantMessage(
                entry.content,
                kind="result",
                artifacts=artifacts if isinstance(artifacts, list) else [],
                meta=meta,
                image=image if isinstance(image, dict) else None,
            )
        if entry.message_type == "error":
            meta = {"skill": payload.get("skill"), "task_id": entry.task_id}
            return AssistantMessage(entry.content, kind="error", meta=meta)
        return AssistantMessage(entry.content, kind="text")

    def _apply_view_data(self, view: dict[str, Any]) -> None:
        self.view = view
        self.pending_proposal = self.view.get("pending")
        usage = self.view.get("token_usage")
        if isinstance(usage, dict):
            stored = self._normalize_usage(usage)
            if stored["total_tokens"] >= self.token_usage.get("total_tokens", 0):
                self.token_usage = stored
        proj = self.view.get("project") or {}
        if proj:
            self.project["output_dir"] = proj.get("output_dir") or self.view.get(
                "output_dir"
            )
        self.project["output_dir"] = self.project.get("output_dir") or self.view.get(
            "output_dir"
        )

    def _refresh_view_data(self) -> None:
        try:
            view = project_view(str(self.project["id"]), self.settings)
        except Exception:
            logger.exception("failed to refresh project view")
            return
        self._apply_view_data(view)

    async def _refresh_view_data_async(self) -> None:
        """Refresh project data off the UI thread (file discovery/hashing can
        be slow on large data directories and must never freeze the TUI)."""
        try:
            view = await asyncio.to_thread(
                project_view, str(self.project["id"]), self.settings
            )
        except Exception:
            logger.exception("failed to refresh project view")
            return
        self._apply_view_data(view)

    async def _refresh_chrome(self, *, refresh_data: bool = True) -> None:
        if refresh_data:
            await self._refresh_view_data_async()
        self.topbar.update_bar(
            self.project, self.settings, pending=bool(self.pending_proposal)
        )
        if self.sidebar.display:
            self.sidebar.set_view(self.view)
        self._update_status()
        if self.active_jobs:
            self._ensure_jobs_timer()

    def _update_status(self, state: str | None = None) -> None:
        jobs = self.active_jobs
        if state is None:
            state = (
                "busy"
                if self.busy
                else "background"
                if jobs
                else "pending"
                if self.pending_proposal
                else "idle"
            )
        self.status_bar.set_status(
            state,
            project=self.project,
            settings=self.settings,
            jobs=jobs,
            queued=len(self._pending_inputs),
            token_usage=self.token_usage,
            native_selection=self._terminal_selection_mode,
            scrolled_up=self._scrolled_up,
        )

    @on(Conversation.ScrollStateChanged)
    def _on_conversation_scroll_state(
        self, event: Conversation.ScrollStateChanged
    ) -> None:
        self._scrolled_up = not event.at_bottom
        if self._mounted:
            self._update_status()

    def _flash_status(self, message: str, style: str = R.WARNING) -> None:
        try:
            self.status_bar.reset_cache()
        except Exception:
            pass
        left = self.query_one("#status-left", Static)
        left.update(Text(f" ● {message}", style=f"bold {style}"), layout=False)

        def restore() -> None:
            try:
                self.status_bar.reset_cache()
            except Exception:
                pass
            if not self.busy:
                self._update_status()
            else:
                self._update_status("busy")

        self.set_timer(2.2, restore)

    def _show_system(
        self, renderable: RenderableType, *, classes: str = ""
    ) -> SystemMessage:
        widget = SystemMessage(renderable, classes=classes)
        self.conversation.add_widget(widget)
        return widget

    async def _run_shell_command(self, command: str) -> None:
        """Run a shell command with ``!<cmd>`` and stream its output live.

        Mirrors Claude Code's shell passthrough: output appears incrementally
        (with ANSI colours preserved via ``Text.from_ansi``) instead of waiting
        for the process to exit, and Ctrl+C can terminate a long command.
        """
        if not command:
            self._flash_status("用法：!<shell 命令>，例如 !ls -la", R.MUTED)
            self.composer.focus()
            return
        self.conversation.add_widget(UserMessage(f"!{command}", classes="msg-user"))
        root = self.project.get("data_root")
        cwd = Path(root).expanduser() if root else Path.cwd()
        if not cwd.is_dir():
            cwd = Path.cwd()
        widget = SystemMessage(Text(f"$ {command}", style=R.TEXT))
        self.conversation.add_widget(widget)
        self.conversation.anchor()

        def _compose(body: str, returncode: int | None = None) -> Text:
            header = f"$ {command}"
            if returncode not in (None, 0):
                header += f"   [退出码 {returncode}]"
            out = Text(header + "\n", style=R.TEXT)
            try:
                out.append_text(Text.from_ansi(body))
            except Exception:
                out.append(body, style=R.TEXT)
            return out

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=os.name == "posix",
            )
        except Exception as exc:
            widget.update(
                Text(f"$ {command}\n命令执行失败：{exc}", style=R.ERROR)
            )
            self.composer.focus()
            return
        self._shell_proc = proc
        chunks: list[str] = []
        total = 0
        truncated = False
        last_paint = 0.0
        limit = 20000

        async def _consume() -> None:
            nonlocal total, truncated, last_paint
            stream = proc.stdout
            if stream is None:
                return
            while True:
                data = await stream.read(4096)
                if not data:
                    break
                text = data.decode("utf-8", "replace")
                if total < limit:
                    keep = limit - total
                    chunks.append(text[:keep])
                    total += min(len(text), keep)
                    if len(text) > keep:
                        truncated = True
                now = time.monotonic()
                if now - last_paint >= 0.1:
                    last_paint = now
                    widget.update(_compose("".join(chunks)))

        timeout_note: str | None = None
        returncode: int | None = None
        try:
            try:
                await asyncio.wait_for(_consume(), timeout=60)
                returncode = await proc.wait()
            except asyncio.TimeoutError:
                timeout_note = "命令执行超时（60s），已终止。"
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    returncode = await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    returncode = proc.returncode
        except asyncio.CancelledError:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            raise
        finally:
            if self._shell_proc is proc:
                self._shell_proc = None
        body = "".join(chunks).rstrip("\n") or "(无输出)"
        output = _compose(
            body, None if timeout_note is not None else returncode
        )
        if truncated:
            output.append("\n…（输出过长，已截断）", style=R.MUTED)
        if timeout_note:
            output.append("\n" + timeout_note, style=R.ERROR)
        widget.update(output)
        self.composer.focus()

    def _panel(self, title: str, body: RenderableType) -> Panel:
        return Panel(
            body,
            title=f"[bold]{title}[/bold]",
            border_style=R.BORDER,
            title_align="left",
        )

    # -------------------------------------------------------------- slash menu
    def _hide_slash(self) -> None:
        if self.slash_menu.display:
            self.slash_menu.display = False

    def _option_prompt(self, spec: tuple[str, str, str]) -> Text:
        cmd, args, desc = spec
        label = f"{cmd} {args}".strip()
        pad = max(1, 27 - cell_len(label))
        t = Text()
        t.append(label, style=f"bold {R.ACCENT_SOFT}")
        t.append(" " * pad, style="")
        t.append(desc, style=R.TEXT)
        return t

    def _update_slash_menu(self) -> None:
        text = self.composer.text
        if (
            self._suppress_slash_until_edit is not None
            and text == self._suppress_slash_until_edit
        ):
            self._hide_slash()
            return
        if not (
            text.startswith("/") and " " not in text and "\n" not in text
        ):
            self._hide_slash()
            return
        lowered = text.lower()
        candidates = [spec for spec in COMMAND_SPECS if spec[0].startswith(lowered)]
        if not candidates:
            self._hide_slash()
            return
        ids = [spec[0] for spec in candidates]
        if ids != self._slash_ids:
            self._slash_choices = candidates
            self._slash_ids = ids
            self._slash_index = 0
            self.slash_menu.clear_options()
            self.slash_menu.add_options(
                [Option(self._option_prompt(spec), id=spec[0]) for spec in candidates]
            )
            self.slash_menu.highlighted = 0
        if not self.slash_menu.display:
            self.slash_menu.display = True
        try:
            if self.slash_menu.highlighted != self._slash_index:
                self.slash_menu.highlighted = self._slash_index
        except Exception:
            pass

    def _slash_move(self, direction: str) -> None:
        if not self.slash_menu.display or not self._slash_choices:
            return
        delta = -1 if direction == "up" else 1
        self._slash_index = (self._slash_index + delta) % len(self._slash_choices)
        self.slash_menu.highlighted = self._slash_index

    def _slash_complete(self, option_id: str | None = None) -> None:
        if not self._slash_choices:
            return
        spec: tuple[str, str, str] | None = None
        if option_id is not None:
            for item in self._slash_choices:
                if item[0] == option_id:
                    spec = item
                    break
        if spec is None:
            index = max(0, min(self._slash_index, len(self._slash_choices) - 1))
            spec = self._slash_choices[index]
        command = spec[0]
        self._hide_slash()
        self.composer.set_text(command + " ")

    @on(OptionList.OptionSelected, "#slash-menu")
    def _on_slash_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._slash_complete(event.option.id)

    @on(OptionList.OptionHighlighted, "#slash-menu")
    def _on_slash_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option is not None and event.option.id in self._slash_ids:
            self._slash_index = self._slash_ids.index(str(event.option.id))

    @on(Composer.CompleteRequested)
    def _on_complete_requested(self) -> None:
        if self.slash_menu.display:
            self._slash_complete()

    @on(Composer.NavRequested)
    def _on_nav_requested(self, event: Composer.NavRequested) -> None:
        if self.slash_menu.display:
            self._slash_move(event.direction)
        else:
            self._navigate_history(event.direction)

    @on(Composer.DismissRequested)
    def _on_dismiss_requested(self) -> None:
        self._hide_slash()

    @on(TextArea.Changed, "#composer")
    def _on_composer_changed(self, event: TextArea.Changed) -> None:
        if (
            self._pending_programmatic_text is not None
            and self.composer.text == self._pending_programmatic_text
        ):
            self._pending_programmatic_text = None
        else:
            self._pending_programmatic_text = None
            self._suppress_slash_until_edit = None
            if self._history_index is not None:
                self._history_index = None
                self._history_draft = ""
        self._update_slash_menu()
        self.call_after_refresh(self.composer.autosize)

    # ------------------------------------------------------------------ sending
    @on(Composer.SendRequested)
    async def _on_send(self, event: Composer.SendRequested) -> None:
        text = self.composer.text.strip()
        if not text:
            return
        if (
            self.slash_menu.display
            and text.startswith("/")
            and " " not in text
            and text not in _COMMAND_NAMES
            and text not in _ALIASES
        ):
            self._slash_complete()
            return
        self._hide_slash()
        self._record_input_history(text)
        self.composer.load_text("")
        self.call_after_refresh(self.composer.autosize)
        # Accept common bare command words (e.g. "jobs", "jobs cancel <id>",
        # "status") as their slash-command equivalents so users do not have to
        # remember the leading slash.
        bare_parts = text.split(maxsplit=1)
        bare_cmd = bare_parts[0].lower() if bare_parts else ""
        if bare_cmd in ("jobs", "job"):
            text = "/jobs" + (" " + bare_parts[1] if len(bare_parts) > 1 else "")
        elif bare_cmd == "status" and len(bare_parts) == 1:
            text = "/status"
        if text.startswith("!"):
            await self._run_shell_command(text[1:].strip())
            return
        if text.startswith("/"):
            await self._handle_input_command(text)
            return
        if is_affirmative(text) and self.pending_proposal is None and self.active_jobs:
            job = self.active_jobs[0]
            self._show_system(
                Text(
                    f"当前已有后台任务在运行：{job.skill or job.label}"
                    f"（{job.job_id}），无需重复确认；输入 /jobs 查看进度，"
                    "或 /jobs cancel <id> 取消。",
                    style=R.WARNING,
                )
            )
            self.composer.focus()
            return
        attachments = dict(self.attachments)
        self.attachments.clear()
        self.input_area.set_attachments(self.attachments)
        # Sending a message re-follows the newest output (Claude-style).
        self.conversation.anchor()
        self.conversation.add_widget(UserMessage(text, classes="msg-user"))
        item = {
            "content": text,
            "action": "message",
            "attachments": attachments,
            "label": "BioA 正在思考",
        }
        if self.busy:
            # The composer stays usable during analysis: queue the new request
            # or supplement and process it as soon as the current step ends.
            self._pending_inputs.append(item)
            self._show_system(
                Text(
                    f"已收到补充需求，已加入队列（共 {len(self._pending_inputs)} 条）；"
                    "当前步骤完成后会自动处理，期间可继续输入。",
                    style=R.INFO,
                )
            )
            self._update_status()
            self.composer.focus()
            return
        self._schedule_input(item)

    def _schedule_input(self, item: dict[str, Any]) -> None:
        """Run a conversational turn in a separate task.

        The message handler returns immediately so the app message pump keeps
        processing composer input and commands while the turn is in flight.
        """

        async def _runner() -> None:
            await self._dispatch_input(item)

        self._active_input_task = asyncio.create_task(_runner())

    async def _handle_input_command(self, line: str) -> None:
        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        cmd = _ALIASES.get(cmd, cmd)
        if self.busy and cmd not in _BUSY_SAFE_COMMANDS:
            self._flash_status(
                f"当前步骤运行中，完成后可执行 {parts[0]}；也可直接输入补充需求加入队列"
            )
            return
        await self._handle_command(line)

    async def _dispatch_input(self, item: dict[str, Any]) -> None:
        content = item.get("content") or ""
        attachments = dict(item.get("attachments") or {})
        if (
            self.pending_proposal is not None
            and not attachments
            and is_affirmative(content)
        ):
            await self._start_background_confirm(
                pending=self.pending_proposal,
                content=content,
                action="message",
            )
            return
        await self._run_turn(
            content=content,
            action=item.get("action", "message"),
            attachments=attachments,
            explicit_skill=item.get("explicit_skill"),
            label=item.get("label", "BioA 正在思考"),
        )

    async def _drain_pending_inputs(self) -> None:
        while not self.busy and self._pending_inputs:
            item = self._pending_inputs.popleft()
            self._update_status()
            await self._dispatch_input(item)

    async def _run_turn(
        self,
        *,
        content: str | None = None,
        action: str = "message",
        attachments: dict[str, str] | None = None,
        explicit_skill: str | None = None,
        label: str = "BioA 正在思考",
    ) -> None:
        self.busy = True
        # Preserve any text from a previous unfinished stream instead of
        # wiping it from the transcript when the next turn starts.
        self._seal_stream_widget()
        # Keep the dialog interactive: the composer is never locked while a
        # turn runs, so the user can type new requests/supplements (queued).
        self.composer.disabled = False
        self._update_status("busy")
        # Animated by the single progress/UI frame timer below, so the inline
        # renderer never gets two independent timers fighting over frames.
        thinking = ThinkingIndicator(label, animate=False)
        self._thinking = thinking
        self._progress_queue = queue.Queue()
        self._thinking_last_paint = 0.0
        self._stream_last_paint = 0.0
        self._stream_painted_text = None
        self._cancel_requested = False
        cancel_event = threading.Event()
        self._active_cancel = cancel_event
        self.conversation.add_widget(thinking)
        if self._progress_timer is not None:
            self._progress_timer.stop()
        self._progress_timer = self.set_interval(0.06, self._drain_progress)
        try:
            turn = await asyncio.to_thread(
                _call_send_message,
                send_message,
                str(self.project["id"]),
                content=content,
                action=action,
                attachments=attachments or {},
                explicit_skill=explicit_skill,
                settings=self.settings,
                llm=self.llm,
                progress=self._progress_queue.put,
                cancel_event=cancel_event,
            )
        except Exception as exc:  # keep the UI alive on any backend error
            logger.exception("turn failed")
            await self._finish_error(str(exc))
            if self._active_cancel is cancel_event:
                self._active_cancel = None
                self._cancel_requested = False
            await self._drain_pending_inputs()
            return
        self._drain_progress()
        await self._remove_thinking()
        await self._apply_turn(turn)
        if cancel_event.is_set():
            self._flash_status("当前任务已中断", R.WARNING)
        if self._active_cancel is cancel_event:
            self._active_cancel = None
            self._cancel_requested = False
        await self._drain_pending_inputs()

    # ------------------------------------------------------ background jobs
    async def _start_background_confirm(
        self,
        *,
        pending: dict[str, Any] | None = None,
        content: str | None = None,
        action: str = "confirm",
        label: str | None = None,
    ) -> None:
        """Launch a confirmed skill run in the background without blocking UI."""
        pending = pending if pending is not None else (self.pending_proposal or {})
        skill = pending.get("skill") if isinstance(pending, dict) else None
        if not label:
            label = f"后台执行：{skill}" if skill else "后台执行分析"
        if self.active_card is not None and self.active_card.active:
            await self.active_card.mark_resolved("confirmed")
            self.active_card = None
        self.pending_proposal = None
        if isinstance(self.view, dict):
            self.view["pending"] = None
        try:
            job = start_background_turn(
                str(self.project["id"]),
                content=content,
                action=action,
                attachments={},
                settings=self.settings,
                llm=self.llm,
                label=label,
                skill=skill,
                send_fn=send_message,
                on_update=self._on_job_update_thread,
                on_done=self._on_job_done_thread,
            )
        except Exception as exc:
            await self._finish_error(str(exc))
            return
        self._tracked_jobs.add(job.job_id)
        self._handled_jobs.discard(job.job_id)
        self._ensure_jobs_timer()
        self._ensure_subagent_card(job)
        await self._refresh_chrome(refresh_data=False)
        output_hint = f" 输出目录：{job.output_root}。" if job.output_root else ""
        if job.status == "queued":
            queue_hint = f"当前排队第 {job.queue_position or 1} 位，将按并发上限自动开始。"
        else:
            queue_hint = "界面保持可交互，可继续输入；/jobs 查看进度，/status 查看状态，"
        self._show_system(
            Text(
                f"已转入后台执行（子代理 Subagent）：{skill or job.label}"
                f"（{job.job_id}）。{output_hint}{queue_hint}"
                "/jobs cancel <id> 可取消。",
                style=f"bold {R.INFO}",
            )
        )
        self.composer.focus()

    def _ensure_subagent_card(self, job: JobInfo) -> SubagentCard:
        card = self._subagent_cards.get(job.job_id)
        if card is None:
            card = SubagentCard(job)
            self._subagent_cards[job.job_id] = card
            self.conversation.add_widget(card)
        else:
            card.update_job(job)
        return card

    def _ensure_jobs_timer(self) -> None:
        if self._jobs_timer is not None:
            return
        try:
            # Push updates (BackgroundJobUpdated) refresh cards immediately;
            # this slower poll is only a safety net for elapsed-time labels
            # and missed notifications.
            self._jobs_timer = self.set_interval(0.25, self._poll_jobs)
        except Exception:
            self._jobs_timer = None

    def _poll_jobs(self) -> None:
        """Poll the background job registry on the UI thread."""
        try:
            jobs = list_jobs()
        except Exception:
            return
        active_for_project = False
        signature: list[tuple[Any, ...]] = []
        current_project = str(self.project.get("id"))
        for job in jobs:
            belongs_here = job.project_id == current_project
            tracked = job.job_id in self._tracked_jobs
            if belongs_here and job.active:
                active_for_project = True
                signature.append(
                    (
                        job.job_id,
                        job.status,
                        job.current_stage,
                        job.current_message,
                        job.detail,
                        len(job.progress),
                    )
                )
            # Live subagent card updates (spinner, elapsed time, stage trace).
            if job.job_id in self._subagent_cards:
                self._subagent_cards[job.job_id].update_job(job)
            elif belongs_here and job.active:
                self._ensure_subagent_card(job)
            if tracked and job.finished:
                if job.job_id not in self._handled_jobs:
                    self._handled_jobs.add(job.job_id)
                    self._tracked_jobs.discard(job.job_id)
                    self._schedule_job_finished(job)
            elif (
                belongs_here
                and job.finished
                and job.job_id not in self._handled_jobs
            ):
                self._handled_jobs.add(job.job_id)
                self._schedule_job_finished(job)
        sig = tuple(signature)
        if sig != self._jobs_signature:
            self._jobs_signature = sig
            self._update_status()
        tracked_active = any(
            (job is not None and job.active)
            for job in (get_job(jid) for jid in list(self._tracked_jobs))
        )
        if not tracked_active and not active_for_project and self._jobs_timer is not None:
            try:
                self._jobs_timer.stop()
            except Exception:
                pass
            self._jobs_timer = None
        if tracked_active or active_for_project:
            self._ensure_jobs_timer()

    def _on_job_done_thread(self, job: JobInfo) -> None:
        """Worker-thread completion callback -> post a UI-thread message."""
        try:
            self.post_message(BackgroundJobFinished(job))
        except Exception:
            # Polling in _poll_jobs remains the fallback.
            pass

    def _on_job_update_thread(self, job: JobInfo) -> None:
        """Worker-thread progress callback -> post a UI-thread message."""
        try:
            self.post_message(BackgroundJobUpdated(job))
        except Exception:
            pass

    @on(BackgroundJobUpdated)
    def _on_background_job_updated_event(self, event: BackgroundJobUpdated) -> None:
        event.stop()
        job = event.job
        card = self._subagent_cards.get(job.job_id)
        if card is None:
            if job.project_id != str(self.project.get("id")):
                return
            self._ensure_subagent_card(job)
        else:
            card.update_job(job)
        self._update_status()

    @on(BackgroundJobFinished)
    async def _on_background_job_finished_event(
        self, event: BackgroundJobFinished
    ) -> None:
        event.stop()
        job = event.job
        if job.job_id in self._handled_jobs:
            return
        self._handled_jobs.add(job.job_id)
        self._tracked_jobs.discard(job.job_id)
        await self._on_job_finished(job)

    def _accept_finished_job(self, job: JobInfo) -> None:
        if job.job_id in self._handled_jobs:
            return
        self._handled_jobs.add(job.job_id)
        self._tracked_jobs.discard(job.job_id)
        self._schedule_job_finished(job)

    def _schedule_job_finished(self, job: JobInfo) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._on_job_finished(job))
        except RuntimeError:
            try:
                self.call_later(self._on_job_finished, job)
            except Exception:
                pass

    async def _on_job_finished(self, job: JobInfo) -> None:
        self._tracked_jobs.discard(job.job_id)
        duration = f"{job.duration_s:.1f}s" if job.duration_s else ""
        suffix = f" · {duration}" if duration else ""
        card = self._subagent_cards.get(job.job_id)
        if card is not None:
            card.update_job(job)
        if job.project_id != str(self.project.get("id")):
            self._show_system(
                Text(
                    f"子代理已结束：后台任务 {job.job_id}（状态：{job.status}{suffix}），"
                    f"所属项目 {job.project_id[:8]} 已更新。",
                    style=R.SUBTLE,
                )
            )
            self._update_status()
            return
        await self._refresh_view_data_async()
        turn = job.result
        if job.status == "cancelled":
            notice = (
                f"子代理已结束（后台任务已取消）：{job.skill or job.label}"
                f"（{job.job_id}{suffix}）"
            )
            style = R.WARNING
        elif job.status == "failed" or job.error or (
            turn is not None and getattr(turn, "message_type", None) == "error"
        ):
            notice = (
                f"子代理失败（后台任务失败）：{job.skill or job.label}"
                f"（{job.job_id}{suffix}）"
            )
            style = R.ERROR
        else:
            notice = (
                f"子代理完成（后台任务完成）：{job.skill or job.label}"
                f"（{job.job_id}{suffix}）"
            )
            style = R.SUCCESS
        self._show_system(Text(notice, style=f"bold {style}"))
        if turn is not None:
            await self._render_turn_message(turn, from_background=True)
        elif job.error:
            self.conversation.add_widget(
                AssistantMessage(f"请求失败：{job.error}", kind="error")
            )
        await self._refresh_chrome()

    def _ensure_stream_widget(self, stream_id: str) -> None:
        if (
            self._stream_widget is not None
            and stream_id
            and self._stream_id != stream_id
        ):
            # A new LLM generation started within the same turn: keep the
            # previously streamed text in the transcript (Claude-style) and
            # start a fresh bubble below it instead of erasing it.
            self._seal_stream_widget()
        if self._stream_widget is None:
            widget = StreamingMessage()
            self._stream_widget = widget
            self._stream_id = stream_id
            self._stream_buffer = ""
            self._stream_painted_text = None
            self.conversation.add_widget(widget)

    def _seal_stream_widget(self) -> StreamingMessage | None:
        """Freeze the active streaming bubble so its text stays visible.

        Empty placeholders are removed; non-empty text is finalized in place.
        Returns the sealed widget, if any.
        """
        widget = self._stream_widget
        stream_buffer = self._stream_buffer
        self._stream_widget = None
        self._stream_id = None
        self._stream_buffer = ""
        self._stream_painted_text = None
        if widget is None:
            return None
        if stream_buffer:
            # Flush buffered deltas that were drained after the last paint so
            # the sealed bubble keeps every token already produced.
            try:
                widget.set_text(stream_buffer)
            except Exception:
                pass
        if not (widget._stream_text or "").strip():
            try:
                widget.remove()
            except Exception:
                pass
            return widget
        try:
            widget.seal()
        except Exception:
            logger.debug("failed to seal streamed message", exc_info=True)
        return widget

    def _apply_usage_event(self, event: dict[str, Any]) -> None:
        prompt = max(0, int(event.get("prompt_tokens") or 0))
        completion = max(0, int(event.get("completion_tokens") or 0))
        total = max(0, int(event.get("total_tokens") or 0))
        if total == 0:
            total = prompt + completion
        if prompt == 0 and completion == 0 and total == 0:
            return
        self.token_usage["prompt_tokens"] += prompt
        self.token_usage["completion_tokens"] += completion
        self.token_usage["total_tokens"] += total
        self.token_usage["calls"] += 1
        if self._mounted:
            self._update_status()

    def _drain_progress(self) -> None:
        """Apply queued worker-thread progress events on the UI thread."""
        thinking = self._thinking
        stream_changed = False
        while True:
            try:
                event = self._progress_queue.get_nowait()
            except queue.Empty:
                break
            etype = event.get("type") if isinstance(event, dict) else None
            if etype == "stream_start":
                stream_id = str(event.get("stream_id") or "")
                if (
                    self._stream_widget is not None
                    and stream_id
                    and self._stream_id
                    and self._stream_id != stream_id
                ):
                    self._seal_stream_widget()
                if self._stream_widget is None and stream_id:
                    self._stream_id = stream_id
                continue
            if etype == "stream_delta":
                piece = str(event.get("text") or "")
                if not piece:
                    continue
                self._ensure_stream_widget(str(event.get("stream_id") or ""))
                self._stream_buffer += piece
                stream_changed = True
                continue
            if etype == "stream_end":
                continue
            if etype == "usage":
                self._apply_usage_event(event)
                continue
            if thinking is not None:
                try:
                    thinking.apply_event(event)
                except Exception:
                    logger.debug("failed to apply progress event", exc_info=True)
        now = time.monotonic()
        if stream_changed and self._stream_widget is not None:
            if self._stream_buffer != self._stream_painted_text:
                try:
                    self._stream_widget.set_text(self._stream_buffer)
                    self._stream_painted_text = self._stream_buffer
                    self._stream_last_paint = now
                except Exception:
                    logger.debug("failed to update streaming message", exc_info=True)
        if self._stream_widget is not None:
            try:
                self._stream_widget.flush_pending_layout()
            except Exception:
                pass
        if (
            thinking is not None
            and thinking is self._thinking
            and now - self._thinking_last_paint >= 0.12
        ):
            self._thinking_last_paint = now
            try:
                thinking.tick()
            except Exception:
                logger.debug("failed to animate thinking indicator", exc_info=True)

    async def _remove_thinking(self) -> None:
        timer = self._progress_timer
        self._progress_timer = None
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        self._drain_progress()
        thinking = self._thinking
        self._thinking = None
        if thinking is not None:
            try:
                await thinking.remove()
            except Exception:
                pass

    async def _finish_error(self, message: str) -> None:
        await self._remove_thinking()
        self._seal_stream_widget()
        self.busy = False
        self.composer.disabled = False
        self.conversation.add_widget(
            AssistantMessage(f"请求失败：{message}", kind="error")
        )
        await self._refresh_chrome()
        self._update_status("error")
        self.composer.focus()

    async def _render_turn_message(
        self,
        turn: TurnResult,
        *,
        from_background: bool = False,
        keep_pending: bool = False,
    ) -> None:
        stream_widget = None if from_background else self._stream_widget
        if turn.proposal and turn.awaiting_approval:
            # Keep any explanation streamed before the proposal visible above
            # the confirmation card instead of deleting it.
            if not from_background:
                self._seal_stream_widget()
            if (
                not from_background
                and self.active_card is not None
                and self.active_card.active
            ):
                await self.active_card.mark_resolved("superseded")
            card = ProposalCard(
                turn.proposal, active=True, task_id=turn.task_id, classes="msg-proposal"
            )
            self.active_card = card
            self.conversation.add_widget(card)
            return
        if (
            not from_background
            and not keep_pending
            and self.active_card is not None
            and self.active_card.active
        ):
            if turn.state == "cancelled":
                status = "cancelled"
            elif turn.action == "confirm" or turn.execution is not None:
                status = "confirmed"
            else:
                status = "superseded"
            await self.active_card.mark_resolved(status)
            self.active_card = None
        if turn.state == "cancelled" and turn.assistant.strip() in (
            "已取消待确认的分析方案。",
        ):
            if not from_background:
                self._seal_stream_widget()
            return
        kind = turn.message_type
        if kind not in ("text", "question", "result", "error"):
            kind = "text"
        meta = {
            "skill": turn.skill,
            "task_id": turn.task_id,
            "state": turn.state,
            "execution": turn.execution,
            "execution_ok": turn.execution_ok,
            "usage": turn.usage,
        }
        if turn.image:
            self._last_image = dict(turn.image)
        artifacts = turn.artifacts if kind == "result" else None
        if stream_widget is not None and not from_background:
            self._stream_widget = None
            self._stream_id = None
            self._stream_buffer = ""
            self._stream_painted_text = None
            streamed = (getattr(stream_widget, "_stream_text", "") or "").strip()
            final_text = (turn.assistant or "").strip()
            if (
                not streamed
                or not final_text
                or streamed in final_text
                or final_text in streamed
            ):
                # Finalize the live bubble IN PLACE so the streamed text keeps
                # its exact layout and does not collapse/reflow on completion.
                await stream_widget.finalize(
                    turn.assistant,
                    kind=kind,
                    artifacts=artifacts,
                    meta=meta,
                    image=turn.image,
                )
            else:
                # What the user watched being streamed is authoritative context:
                # keep it in the transcript and append the final reply below.
                stream_widget.seal()
                widget = AssistantMessage(
                    turn.assistant,
                    kind=kind,
                    artifacts=artifacts,
                    meta=meta,
                    image=turn.image,
                )
                self.conversation.add_widget(widget)
        else:
            # Background results must never disturb a foreground stream that
            # is still receiving tokens.
            widget = AssistantMessage(
                turn.assistant,
                kind=kind,
                artifacts=artifacts,
                meta=meta,
                image=turn.image,
            )
            self.conversation.add_widget(widget)
        if (
            turn.image
            and turn.intent == "display_image"
            and not from_background
            and self.settings.env != "test"
            and os.environ.get("BIOA_IMAGE_FULLSCREEN", "1")
            .strip()
            .lower()
            not in ("0", "false", "no", "off")
            and not getattr(
                getattr(self, "_driver", None), "is_headless", False
            )
        ):
            await self._open_fullscreen_image(turn.image)

    def _enable_halfblock_fallbacks(self, image: dict[str, Any]) -> None:
        path = str(image.get("path") or "")
        for widget in self.query(TerminalImage):
            if str(getattr(widget, "_image", {}).get("path") or "") == path:
                try:
                    widget.enable_halfblock_fallback()
                except Exception:
                    pass

    async def _push_image_viewer(
        self,
        image: dict[str, Any],
        *,
        ascii_mode: bool = False,
        note: str | None = None,
    ) -> None:
        try:
            await self.push_screen(
                ImageViewerScreen(
                    image, ascii_mode=ascii_mode, note=note
                )
            )
        except Exception:
            logger.debug("failed to open in-TUI image viewer", exc_info=True)

    async def _open_image_task(
        self,
        image: dict[str, Any],
        *,
        force_modal: bool = False,
        ascii_mode: bool = False,
    ) -> None:
        """Open an image with the best available viewer and safe fallbacks."""
        if not isinstance(image, dict) or not image.get("path"):
            self._show_system(Text("当前没有可查看的图片。", style=R.MUTED))
            return
        self._last_image = dict(image)
        if ascii_mode:
            await self._push_image_viewer(
                image, ascii_mode=True, note="ASCII 字符预览"
            )
            return
        try:
            from bioa.ui.terminal_image import (
                detect_image_protocol,
                show_image_viewer,
            )

            protocol = detect_image_protocol()
        except Exception:
            protocol = "halfblock"
            show_image_viewer = None  # type: ignore[assignment]
        if force_modal or protocol == "halfblock":
            await self._push_image_viewer(image)
            return
        result = None
        if show_image_viewer is not None:
            try:
                result = show_image_viewer(self, image)
            except Exception:
                logger.debug("fullscreen image viewer failed", exc_info=True)
                result = None
        if result is None:
            # Native protocol unavailable/failed: keep the image visible.
            self._enable_halfblock_fallbacks(image)
            await self._push_image_viewer(
                image, note=f"{protocol} 全屏原图不可用，已切换半块预览"
            )
        else:
            self._flash_status(f"已全屏显示原图（{result}）", R.SUCCESS)

    async def _open_fullscreen_image(self, image: dict[str, Any]) -> None:
        try:
            await self._open_image_task(image)
        except Exception:
            logger.debug("fullscreen image viewer failed", exc_info=True)

    def _open_terminal_image(self, image: dict[str, Any]) -> None:
        """Entry point for clicking an image preview in the transcript."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            loop.create_task(self._open_image_task(image))
        except Exception:
            pass

    async def _resolve_view_image(self, target: str) -> tuple[dict[str, Any] | None, str | None]:
        from bioa.execution.image_view import (
            image_descriptor,
            is_image_path,
            resolve_project_image,
        )

        raw = (target or "").strip().strip('"').strip("'")
        try:
            from bioa.db import base as db_base
            from bioa.db.models import Project

            root = self.project.get("data_root") or os.getcwd()
            output_dir = self.project.get("output_dir")
            extra = [output_dir] if output_dir else []

            def _resolve() -> tuple[Any, str | None]:
                try:
                    from bioa.agent.memory import list_project_artifacts
                    from bioa.execution.paths import path_is_allowed

                    with db_base.SessionLocal() as db:
                        project = db.get(Project, str(self.project["id"]))
                        if project is None:
                            return None, "未找到当前项目。"
                        if raw:
                            candidate = Path(raw).expanduser()
                            if candidate.is_file():
                                resolved = candidate.resolve()
                                if not is_image_path(resolved):
                                    return None, f"不是图片文件：{resolved}"
                                try:
                                    artifacts = list_project_artifacts(db, project.id)
                                except Exception:
                                    artifacts = []
                                artifact_paths = {
                                    Path(str(getattr(a, "path", "") or ""))
                                    .expanduser()
                                    .resolve()
                                    for a in artifacts
                                    if getattr(a, "path", None)
                                }
                                allowed_roots = [str(root), *[str(p) for p in extra if p]]
                                if (
                                    path_is_allowed(resolved, allowed_roots)
                                    or resolved in artifact_paths
                                ):
                                    return resolved, None
                                return None, f"图片路径不在已授权目录内：{resolved}"
                        return resolve_project_image(
                            raw or "查看最新图片",
                            db=db,
                            project=project,
                            roots=[str(root)],
                            extra_directories=extra,
                        )
                except Exception as exc:
                    return None, f"查找图片失败：{exc}"

            path, error = await asyncio.to_thread(_resolve)
        except Exception as exc:
            return None, f"查找图片失败：{exc}"
        if path is None:
            return None, error
        return image_descriptor(path), None

    async def _cmd_view(self, arg: str) -> None:
        tokens = arg.strip().split()
        ascii_mode = False
        force_modal = False
        target_parts: list[str] = []
        for token in tokens:
            lowered = token.lower()
            if lowered in ("ascii", "字符", "text"):
                ascii_mode = True
                force_modal = True
            elif lowered in ("halfblock", "block", "blocks", "半块", "modal"):
                force_modal = True
            else:
                target_parts.append(token)
        target = " ".join(target_parts).strip()
        image: dict[str, Any] | None = None
        if target:
            image, error = await self._resolve_view_image(target)
            if image is None:
                self._show_system(
                    Text(error or f"未找到图片：{target}", style=R.WARNING)
                )
                return
        else:
            if self._last_image and Path(str(self._last_image.get("path") or "")).is_file():
                image = self._last_image
            else:
                image, error = await self._resolve_view_image("")
                if image is None and error:
                    self._show_system(Text(error, style=R.WARNING))
                    return
        if image is None:
            self._show_system(
                Text(
                    "当前没有可查看的图片。先完成绘图分析，或输入 /view <图片路径>。",
                    style=R.MUTED,
                )
            )
            return
        await self._open_image_task(
            image, force_modal=force_modal, ascii_mode=ascii_mode
        )

    async def _cmd_terminal(self) -> None:
        try:
            from bioa.ui.clipboard import clipboard_diagnostics
            from bioa.ui.terminal_image import (
                detect_image_color_mode,
                detect_terminal_capabilities,
            )

            caps = detect_terminal_capabilities()
            panel = R.terminal_capabilities_panel(
                caps,
                color_mode=detect_image_color_mode(),
                clipboard_info=clipboard_diagnostics(),
                image_protocol_override=(
                    os.environ.get("BIOA_IMAGE_PROTOCOL")
                    or os.environ.get("BIOA_TERMINAL_IMAGE_PROTOCOL")
                    or ""
                ),
            )
            self._show_system(panel)
        except Exception as exc:
            self._show_system(Text(f"无法获取终端诊断：{exc}", style=R.WARNING))

    async def _apply_turn(self, turn: TurnResult) -> None:
        self.busy = False
        keep_pending = (
            turn.intent in ("set_output_dir", "display_image", "inspect_file", "directory_help")
            and self.pending_proposal is not None
        )
        await self._render_turn_message(turn, keep_pending=keep_pending)
        self.composer.disabled = False
        await self._refresh_chrome()
        if turn.message_type == "error":
            self._update_status("error")
        if not isinstance(self.screen, ImageViewerScreen):
            self.composer.focus()

    # ----------------------------------------------------------------- commands
    async def _handle_command(self, line: str) -> None:
        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        cmd = _ALIASES.get(cmd, cmd)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd == "/select":
            self.action_toggle_selection_mode()
            return
        if cmd == "/shell":
            if self.busy:
                self._flash_status("分析进行中，完成后再切换到 shell 模式")
                return
            self._shell_mode_requested = True
            self.exit()
            return
        if cmd not in _COMMAND_NAMES and cmd != "/exit":
            self._show_system(
                Text(f"未知命令：{parts[0]}。输入 /help 查看可用命令。", style=R.WARNING)
            )
            return
        if cmd == "/help":
            self._show_system(R.help_renderable())
        elif cmd == "/cd":
            await self._cmd_cd(arg)
        elif cmd == "/output":
            await self._cmd_output(arg)
        elif cmd == "/new":
            await self._cmd_new(arg)
        elif cmd == "/use":
            await self._cmd_use(arg)
        elif cmd == "/projects":
            projects = list_projects()
            self._show_system(
                self._panel("项目列表", R.projects_renderable(projects, str(self.project["id"])))
            )
        elif cmd == "/delete":
            await self._cmd_delete(arg)
        elif cmd == "/reset":
            await self._cmd_reset(arg)
        elif cmd == "/files":
            await self._refresh_view_data_async()
            self._show_system(self._panel("数据文件", R.files_renderable(self.view)))
        elif cmd == "/skills":
            self._cmd_skills(arg)
        elif cmd == "/context":
            await self._refresh_view_data_async()
            self._show_system(self._panel("上下文记忆", R.context_renderable(self.view)))
        elif cmd == "/artifacts":
            await self._refresh_view_data_async()
            self._show_system(
                self._panel("分析产物", R.artifact_table(self.view.get("artifacts", [])))
            )
        elif cmd == "/tasks":
            await self._refresh_view_data_async()
            self._show_system(self._panel("任务记录", R.tasks_renderable(self.view)))
        elif cmd == "/jobs":
            self._cmd_jobs(arg)
        elif cmd == "/view":
            await self._cmd_view(arg)
        elif cmd == "/terminal":
            await self._cmd_terminal()
        elif cmd == "/attach":
            self._cmd_attach(arg)
        elif cmd == "/clear-attach":
            if self.attachments:
                self.attachments.clear()
                self.input_area.set_attachments(self.attachments)
                self._show_system(Text("已清空待发送附件。", style=R.SUCCESS))
            else:
                self._show_system(Text("当前没有待发送附件。", style=R.MUTED))
        elif cmd == "/confirm":
            await self._confirm_proposal()
        elif cmd == "/cancel":
            await self._cancel_proposal()
        elif cmd == "/status":
            await self._refresh_view_data_async()
            self._show_system(
                R.status_summary(
                    self.project,
                    self.view,
                    self.settings,
                    jobs=self.active_jobs,
                )
            )
        elif cmd == "/sidebar":
            self.action_toggle_sidebar()
        elif cmd == "/copy":
            await self._cmd_copy(arg)
        elif cmd == "/report":
            if self.busy:
                self._flash_status("正在运行，请稍候…")
                return
            self.conversation.add_widget(UserMessage("/report", classes="msg-user"))
            self._schedule_input(
                {
                    "content": "生成专业分析结果 HTML 报告（NSFChelp 风格）",
                    "action": "message",
                    "attachments": {},
                    "label": "正在生成专业分析报告",
                }
            )
        elif cmd == "/viz":
            translated = translate_visualization_slash_command(line)
            if translated["action"] == "usage":
                self._show_system(Text(translated["text"], style=R.MUTED))
                return
            if self.busy:
                self._flash_status("当前步骤运行中，完成后可执行 /viz")
                return
            self.conversation.add_widget(
                UserMessage(line.strip(), classes="msg-user")
            )
            self._schedule_input(
                {
                    "content": translated["content"],
                    "action": "message",
                    "attachments": {},
                    "label": "正在处理图表请求",
                }
            )
        elif cmd == "/clear":
            await self._clear_screen()
        elif cmd == "/exit":
            if self.busy:
                self._flash_status("分析运行中，完成后再退出")
                return
            if self.active_jobs:
                self._flash_status("后台任务运行中，请等待完成或用 /jobs cancel all 取消")
                return
            self.exit()

    def _copy_payload(self, text: str, label: str) -> None:
        try:
            outcome = copy_text_detailed(self, text)
        except Exception:
            outcome = CopyOutcome()
        if outcome.system:
            self._show_system(
                Text(
                    f"已复制{label}到剪贴板（系统剪贴板，{len(text)} 字符）。",
                    style=R.SUCCESS,
                )
            )
        elif outcome.terminal and terminal_likely_supports_osc52():
            self._show_system(
                Text(
                    f"已复制{label}到剪贴板（{len(text)} 字符，终端 OSC 52）。",
                    style=R.SUCCESS,
                )
            )
        elif outcome.terminal:
            self._show_system(
                Text(
                    f"已发送{label}到终端 OSC 52（未能确认终端是否接受，{len(text)} 字符）。"
                    "如在其他窗口无法粘贴，请用 Ctrl+Shift+C / Ctrl+Insert，或输入 /select "
                    "切换终端原生选择后拖选复制。",
                    style=R.WARNING,
                )
            )
        elif outcome.internal:
            self._show_system(
                Text(
                    f"已写入 BioA 应用内剪贴板（{len(text)} 字符），未发送系统/终端剪贴板。"
                    "外部粘贴请用 Ctrl+Shift+C / Ctrl+Insert 或 Shift+拖动，/terminal 查看剪贴板能力。",
                    style=R.WARNING,
                )
            )
        else:
            self._show_system(
                Text(
                    "未能写入剪贴板；请用 Ctrl+Shift+C / Ctrl+Insert，或输入 /select "
                    "切换终端原生选择后拖选复制。",
                    style=R.WARNING,
                )
            )

    async def _cmd_copy(self, arg: str) -> None:
        target = arg.strip().lower()
        if target in ("last", "last-reply", "last_reply", "回复"):
            text = self.conversation.last_assistant_text()
            label = "最后一条回复"
        elif target in ("raw", "markdown", "md", "原始", "原文"):
            text = self.conversation.last_assistant_raw()
            label = "最后一条回复（原始 Markdown）"
        elif target in ("", "all", "全部"):
            text = self.conversation.transcript_text()
            label = "对话历史"
        elif target.isdigit():
            idx = int(target)
            messages = [
                child.plain_text()
                for child in self.conversation.children
                if callable(getattr(child, "plain_text", None))
                and child.plain_text().strip()
            ]
            if idx < 1 or idx > len(messages):
                self._show_system(
                    Text(f"序号超出范围（1–{len(messages)}）。用法: /copy [all|last|raw|序号]", style=R.WARNING)
                )
                return
            text = messages[idx - 1]
            label = f"第 {idx} 条消息"
        else:
            self._show_system(
                Text("用法: /copy [all|last|raw|序号]", style=R.WARNING)
            )
            return
        if not text:
            self._show_system(Text("当前没有可复制的内容。", style=R.MUTED))
            return
        self._copy_payload(text, label)

    async def _cmd_cd(self, arg: str) -> None:
        """Switch (and create if needed) the working directory."""
        if self.busy:
            self._flash_status("正在运行，请稍候…")
            return
        if self.active_jobs:
            self._flash_status("后台任务运行中，请等待完成后再切换工作目录")
            return
        raw = arg.strip()
        if raw.lower() in ("-", "~"):
            raw = raw if raw == "~" else ""
        if not raw:
            root = self.project.get("data_root")
            self._show_system(
                Text(
                    f"当前工作目录：{root}\n用法：/cd <目录>（目录不存在时会自动创建）"
                    if root
                    else "当前未选择工作目录。用法：/cd <目录>（目录不存在时会自动创建）",
                    style=R.SUBTLE if root else R.WARNING,
                )
            )
            return
        raw = raw.strip('"').strip("'")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            base = Path(self.project.get("data_root") or Path.cwd())
            candidate = base / candidate
        existed = candidate.exists()
        try:
            info = await asyncio.to_thread(
                set_data_root, str(self.project["id"]), str(candidate), create=True
            )
        except Exception as exc:
            self._show_system(Text(f"切换工作目录失败：{exc}", style=R.ERROR))
            return
        self.project["data_root"] = info.data_root
        await self._refresh_chrome()
        file_count = len(self.view.get("files", []))
        detail = (
            f"发现 {file_count} 个数据文件"
            if file_count
            else "暂未发现支持的数据文件"
        )
        prefix = "已创建并切换工作目录" if not existed else "已切换工作目录"
        self._show_system(
            Text(
                f"{prefix}：{info.data_root}（{detail}）",
                style=R.SUCCESS,
            )
        )
        self.composer.focus()

    async def _cmd_output(self, arg: str) -> None:
        """View or set the unified results directory for all skills."""
        raw = arg.strip().strip('"').strip("'")
        if not raw:
            await self._refresh_view_data_async()
            out = self.view.get("output_dir") or self.project.get("output_dir") or "（未设置）"
            mode = "自定义" if self.view.get("output_dir_custom") else "默认"
            self._show_system(
                Text(
                    f"当前分析结果输出目录：{out}（{mode}）\n"
                    "用法：/output <目录> 设置统一输出目录；/output default 恢复默认。\n"
                    "所有技能的结果都会直接写入该目录，不再按技能创建单独文件夹。",
                    style=R.SUBTLE,
                )
            )
            return
        try:
            await asyncio.to_thread(set_output_dir, str(self.project["id"]), raw)
        except Exception as exc:
            self._show_system(Text(f"设置输出目录失败：{exc}", style=R.ERROR))
            return
        await self._refresh_view_data_async()
        await self._refresh_chrome(refresh_data=False)
        out = self.view.get("output_dir") or self.project.get("output_dir") or "（未设置）"
        if raw.lower() in ("default", "reset", "auto"):
            message = f"已恢复默认输出目录：{out}（所有技能写入同一目录）"
        else:
            message = (
                f"已设置分析结果输出目录：{out}"
                "（所有技能产物直接写入该目录，不再按技能分文件夹）"
            )
        self._show_system(Text(message, style=R.SUCCESS))
        self.composer.focus()

    def _cmd_jobs(self, arg: str) -> None:
        try:
            tokens = shlex.split(arg.strip())
        except ValueError:
            tokens = arg.split()
        if tokens and tokens[0].lower() in ("cancel", "stop", "取消", "停止"):
            if len(tokens) < 2:
                self._show_system(
                    Text(
                        "用法：/jobs cancel <id> 或 /jobs cancel all",
                        style=R.WARNING,
                    )
                )
                return
            target = tokens[1].strip()
            current_id = str(self.project.get("id"))
            candidates = {
                j.job_id: j
                for j in list_jobs(active_only=True)
                if j.project_id == current_id or j.job_id in self._tracked_jobs
            }
            if target.lower() in ("all", "*", "全部"):
                selected = list(candidates.values())
            else:
                selected = [
                    j
                    for j in candidates.values()
                    if j.job_id == target or j.job_id.startswith(target)
                ]
            if not selected:
                self._show_system(
                    Text("没有匹配的运行中后台任务。输入 /jobs 查看列表。", style=R.MUTED)
                )
                return
            cancelled = [j.job_id for j in selected if cancel_job(j.job_id)]
            self._show_system(
                Text(
                    "已请求取消后台任务：" + "、".join(cancelled)
                    if cancelled
                    else "无法取消所选任务（可能已完成）。",
                    style=R.WARNING if cancelled else R.MUTED,
                )
            )
            self._update_status()
            return
        jobs = list_jobs(project_id=str(self.project.get("id")))
        seen = {j.job_id for j in jobs}
        for jid in list(self._tracked_jobs):
            job = get_job(jid)
            if job is not None and job.job_id not in seen:
                jobs.append(job)
                seen.add(job.job_id)
        self._show_system(
            self._panel(
                "后台任务",
                R.jobs_renderable(jobs),
            )
        )
        if jobs:
            self._show_system(
                Text(
                    "取消任务：/jobs cancel <id> 或 /jobs cancel all；"
                    "后台任务运行时仍可继续对话和其他命令。",
                    style=R.MUTED,
                )
            )

    def _cmd_skills(self, arg: str) -> None:
        """List skills or show the data-prep/usage guide for one skill."""
        from bioa.agent.skill_guide import format_skill_catalog, format_skill_guide
        from bioa.skills.registry import discover

        try:
            registry = discover(
                self.settings.skills_dir,
                extra_dirs=[getattr(self.settings, "community_skills_dir", "")],
            )
        except Exception as exc:
            self._show_system(Text(f"无法加载技能库：{exc}", style=R.ERROR))
            return
        name = arg.strip()
        if not name:
            reply = format_skill_catalog(registry)
        else:
            if name not in registry:
                lowered = name.lower()
                matches = [n for n in registry.names() if lowered in n.lower()]
                if len(matches) == 1:
                    name = matches[0]
                else:
                    hint = f"；名称相近的技能：{', '.join(matches)}" if matches else ""
                    self._show_system(
                        Text(
                            f"未知技能：{name!r}。输入 /skills 查看可用技能列表{hint}",
                            style=R.WARNING,
                        )
                    )
                    return
            reply = format_skill_guide(
                registry.get(name),
                data_root=self.project.get("data_root"),
            )
        self._show_system(RichMarkdown(reply))

    async def _cmd_new(self, arg: str) -> None:
        if self.active_jobs:
            self._flash_status("后台任务运行中，请等待完成或先用 /jobs cancel all 取消")
            return
        if not arg:
            self._show_system(Text("用法: /new <名称> [数据目录]", style=R.WARNING))
            return
        try:
            tokens = shlex.split(arg)
        except ValueError as exc:
            self._show_system(Text(f"参数解析失败：{exc}", style=R.ERROR))
            return
        if not tokens:
            self._show_system(Text("用法: /new <名称> [数据目录]", style=R.WARNING))
            return
        name = tokens[0]
        data_root = " ".join(tokens[1:]) if len(tokens) > 1 else None
        if data_root:
            candidate = Path(data_root).expanduser()
            if not candidate.is_absolute():
                base = Path(self.project.get("data_root") or Path.cwd())
                candidate = base / candidate
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                data_root = str(candidate.resolve())
            except OSError as exc:
                self._show_system(Text(f"创建数据目录失败：{exc}", style=R.ERROR))
                return
        try:
            info = await asyncio.to_thread(create_project, name, data_root)
        except Exception as exc:
            self._show_system(Text(f"创建项目失败：{exc}", style=R.ERROR))
            return
        await self._switch_project(info, notice=f"已创建并切换到项目：{info.name}")
        if data_root:
            await self._refresh_chrome()

    async def _cmd_use(self, arg: str) -> None:
        if self.active_jobs:
            self._flash_status("后台任务运行中，请等待完成或先用 /jobs cancel all 取消")
            return
        if not arg:
            self._show_system(Text("用法: /use <名称|ID>", style=R.WARNING))
            return
        try:
            info = await asyncio.to_thread(resolve_project, arg, create_missing=False)
        except Exception as exc:
            self._show_system(Text(str(exc), style=R.ERROR))
            return
        await self._switch_project(info, notice=f"已切换到项目：{info.name}")

    async def _cmd_delete(self, arg: str) -> None:
        if self.active_jobs:
            self._flash_status("后台任务运行中，请等待完成或先用 /jobs cancel all 取消")
            return
        try:
            targets, yes, purge = _parse_cleanup_args(arg)
        except ValueError as exc:
            self._show_system(Text(str(exc), style=R.ERROR))
            return
        if not targets:
            self._show_system(
                Text(
                    "用法: /delete <名称|ID> [--yes] [--purge-results]",
                    style=R.WARNING,
                )
            )
            return
        target = " ".join(targets).strip()
        try:
            preview = await asyncio.to_thread(
                project_cleanup_preview, target, self.settings
            )
        except Exception as exc:
            self._show_system(Text(f"无法读取项目：{exc}", style=R.ERROR))
            return
        if not yes:
            self._show_system(
                self._panel(
                    "删除项目确认",
                    R.cleanup_preview_renderable(
                        preview, action="delete", purge_results=purge
                    ),
                )
            )
            confirm = f"/delete {target} --yes" + (
                " --purge-results" if purge else ""
            )
            self._show_system(
                Text(f"确认无误请再次输入 {confirm}", style=R.WARNING)
            )
            return
        was_current = preview.project_id == str(self.project["id"])
        try:
            result = await asyncio.to_thread(
                delete_project,
                preview.project_id,
                settings=self.settings,
                purge_results=purge,
            )
        except Exception as exc:
            self._show_system(Text(f"删除失败：{exc}", style=R.ERROR))
            return
        if was_current:
            remaining = list_projects()
            if remaining:
                next_info = remaining[0]
            else:
                next_info = await asyncio.to_thread(resolve_project, None)
            await self._switch_project(next_info)
        self._show_system(R.cleanup_result_text(result))

    async def _cmd_reset(self, arg: str) -> None:
        if self.active_jobs:
            self._flash_status("后台任务运行中，请等待完成或先用 /jobs cancel all 取消")
            return
        try:
            targets, yes, purge = _parse_cleanup_args(arg)
        except ValueError as exc:
            self._show_system(Text(str(exc), style=R.ERROR))
            return
        target = " ".join(targets).strip() or str(self.project["id"])
        try:
            preview = await asyncio.to_thread(
                project_cleanup_preview, target, self.settings
            )
        except Exception as exc:
            self._show_system(Text(f"无法读取项目：{exc}", style=R.ERROR))
            return
        if not yes:
            self._show_system(
                self._panel(
                    "重置项目确认",
                    R.cleanup_preview_renderable(
                        preview, action="reset", purge_results=purge
                    ),
                )
            )
            confirm = f"/reset {target} --yes" + (
                " --purge-results" if purge else ""
            )
            self._show_system(
                Text(f"确认无误请再次输入 {confirm}", style=R.WARNING)
            )
            return
        is_current = preview.project_id == str(self.project["id"])
        try:
            result = await asyncio.to_thread(
                reset_project,
                preview.project_id,
                settings=self.settings,
                purge_results=purge,
            )
        except Exception as exc:
            self._show_system(Text(f"重置失败：{exc}", style=R.ERROR))
            return
        if is_current:
            self.pending_proposal = None
            self.active_card = None
            self.attachments.clear()
            self.input_area.set_attachments(self.attachments)
            self._load_input_history()
            await self._refresh_chrome()
            await self._load_transcript()
            self._update_status()
            self._show_system(R.cleanup_result_text(result))
            self.composer.focus()
        else:
            self._show_system(R.cleanup_result_text(result))

    def _cmd_attach(self, arg: str) -> None:
        if not arg or "=" not in arg:
            self._show_system(Text("用法: /attach <key>=<path>", style=R.WARNING))
            return
        key, raw_path = arg.split("=", 1)
        key = key.strip()
        raw_path = raw_path.strip().strip('"').strip("'")
        if not key or not raw_path:
            self._show_system(Text("用法: /attach <key>=<path>", style=R.WARNING))
            return
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file():
            self._show_system(Text(f"文件不存在：{path}", style=R.ERROR))
            return
        self.attachments[key] = str(path)
        self.input_area.set_attachments(self.attachments)
        self._show_system(
            Text(f"已附加：{key} = {path}（仅随下一条消息发送）", style=R.SUCCESS)
        )

    async def _confirm_proposal(self) -> None:
        if self.busy:
            return
        if not self.pending_proposal:
            self._show_system(Text("当前没有待确认的方案。", style=R.MUTED))
            return
        pending = self.pending_proposal
        await self._start_background_confirm(
            pending=pending,
            content=None,
            action="confirm",
        )

    async def _cancel_proposal(self) -> None:
        if self.busy:
            return
        if not self.pending_proposal:
            self._show_system(Text("当前没有待确认的方案。", style=R.MUTED))
            return
        if self.active_card is not None and self.active_card.active:
            await self.active_card.mark_resolved("cancelled")
            self.active_card = None
        self.pending_proposal = None
        await self._run_turn(action="cancel", label="正在取消方案")

    @on(ProposalCard.Confirmed)
    async def _on_card_confirmed(self, event: ProposalCard.Confirmed) -> None:
        event.stop()
        await self._confirm_proposal()

    @on(ProposalCard.Cancelled)
    async def _on_card_cancelled(self, event: ProposalCard.Cancelled) -> None:
        event.stop()
        await self._cancel_proposal()

    async def _switch_project(self, info: ProjectInfo, notice: str | None = None) -> None:
        self._blank_session = False
        self.project = {
            "id": info.id,
            "name": info.name,
            "data_root": info.data_root,
            "blank": False,
        }
        self.pending_proposal = None
        self.active_card = None
        self.attachments.clear()
        self.input_area.set_attachments(self.attachments)
        self._load_input_history()
        await self._refresh_view_data_async()
        self.topbar.update_bar(
            self.project, self.settings, pending=bool(self.pending_proposal)
        )
        if self.sidebar.display:
            self.sidebar.set_view(self.view, force=True)
        await self._load_transcript()
        self._update_status()
        if notice:
            self._show_system(Text(notice, style=R.SUCCESS))
        self.composer.focus()

    # ---------------------------------------------------------------- actions
    def _scroll_conversation(self, direction: str) -> None:
        conversation = getattr(self, "conversation", None)
        if conversation is None:
            return
        if direction == "page_up":
            conversation.scroll_page_up(animate=False)
        elif direction == "page_down":
            conversation.scroll_page_down(animate=False)
        elif direction == "line_up":
            conversation.scroll_relative(y=-3, animate=False)
        elif direction == "line_down":
            conversation.scroll_relative(y=3, animate=False)
        elif direction == "top":
            conversation.scroll_home(animate=False)
        elif direction == "bottom":
            conversation.scroll_end(animate=False)

    def action_scroll_conversation_up(self) -> None:
        self._scroll_conversation("page_up")

    def action_scroll_conversation_down(self) -> None:
        self._scroll_conversation("page_down")

    def action_scroll_conversation_line_up(self) -> None:
        self._scroll_conversation("line_up")

    def action_scroll_conversation_line_down(self) -> None:
        self._scroll_conversation("line_down")

    def action_scroll_conversation_top(self) -> None:
        self._scroll_conversation("top")

    def action_scroll_conversation_bottom(self) -> None:
        self._scroll_conversation("bottom")

    def _widget_contains_pointer(self, widget: Any, event: events.MouseEvent) -> bool:
        try:
            target, _ = self.get_widget_at(event.x, event.y)
        except Exception:
            return False
        node: Any = target
        while node is not None:
            if node is widget:
                return True
            node = getattr(node, "parent", None)
        return False

    def _handle_mouse_scroll(self, event: events.MouseEvent, delta: int) -> None:
        if not getattr(self, "_mounted", False):
            return
        conversation = getattr(self, "conversation", None)
        if conversation is None:
            return
        if (
            getattr(self, "sidebar", None) is not None
            and self.sidebar.display
            and self._widget_contains_pointer(self.sidebar, event)
        ):
            self.sidebar.scroll_relative(y=delta, animate=False)
        elif (
            getattr(self, "slash_menu", None) is not None
            and self.slash_menu.display
            and self._widget_contains_pointer(self.slash_menu, event)
        ):
            self.slash_menu.scroll_relative(y=delta, animate=False)
        else:
            conversation.scroll_relative(y=delta, animate=False)
        event.stop()

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._handle_mouse_scroll(event, max(1, event.delta_y * 3))

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._handle_mouse_scroll(event, -max(1, event.delta_y * 3))

    def action_toggle_sidebar(self) -> None:
        self._sidebar_user_toggled = True
        visible = not self.sidebar.display
        self._set_sidebar_visible(visible)
        if visible:
            self.sidebar.set_view(self.view, force=True)

    async def _clear_screen(self) -> None:
        await self.conversation.remove_children()
        self.active_card = None
        self._subagent_cards = {}
        self._stream_widget = None
        self._stream_id = None
        self._stream_buffer = ""
        self._stream_painted_text = None
        await self.conversation.mount(
            WelcomeBanner(self.project, self.view, classes="welcome-banner")
        )
        if self.pending_proposal:
            await self._refresh_view_data_async()
            if self.pending_proposal:
                card = ProposalCard(
                    self.pending_proposal["proposal"],
                    active=True,
                    task_id=self.pending_proposal.get("task_id"),
                )
                self.active_card = card
                await self.conversation.mount(card)
        for job in self.active_jobs:
            self._ensure_subagent_card(job)
        self.conversation.anchor()

    async def action_clear_screen(self) -> None:
        if self.busy:
            self._flash_status("正在运行，请稍候…")
            return
        await self._clear_screen()
        self.composer.focus()

    async def action_show_help(self) -> None:
        self._show_system(R.help_renderable())

    def _selected_screen_text(self) -> str:
        """Extract mouse-selected text from the conversation transcript."""
        try:
            text = self.screen.get_selected_text()
        except Exception:
            text = None
        if text:
            return text
        # Fallback: walk Textual's selection map directly in case a widget
        # container returns None while its child holds the actual selection.
        chunks: list[str] = []
        try:
            selections = dict(self.screen.selections)
        except Exception:
            selections = {}
        for widget, selection in selections.items():
            getter = getattr(widget, "get_selection", None)
            if not callable(getter):
                continue
            try:
                result = getter(selection)
            except Exception:
                continue
            if result is None:
                continue
            selected, ending = result
            if selected:
                chunks.append(selected + (ending or ""))
        return "".join(chunks).rstrip("\n")

    def _set_terminal_selection_mode(self, enabled: bool) -> None:
        """Toggle terminal-native mouse selection by releasing mouse capture."""
        self._terminal_selection_mode = enabled
        driver = getattr(self, "_driver", None)
        if driver is None:
            return
        if enabled:
            sequence = (
                "\x1b[?1000l\x1b[?1003l\x1b[?1015l\x1b[?1006l\x1b[?1016l"
            )
        else:
            sequence = "\x1b[?1000h\x1b[?1003h\x1b[?1015h\x1b[?1006h"
            if getattr(driver, "_mouse_pixels", False):
                sequence += "\x1b[?1016h"
        try:
            driver.write(sequence)
            flush = getattr(driver, "flush", None)
            if callable(flush):
                flush()
        except Exception:
            pass

    def _driver_is_headless(self) -> bool:
        driver = getattr(self, "_driver", None)
        try:
            return bool(getattr(driver, "is_headless", False))
        except Exception:
            return False

    def _maybe_auto_switch_native_selection(self) -> bool:
        """Switch to terminal-native selection once when OSC 52 is unverified.

        On remote SSH clients that drop OSC 52 (MobaXterm, PuTTY, Xshell, ...)
        Textual's mouse capture prevents the terminal from selecting text
        natively, so copied text would only land in BioA's internal clipboard.
        Releasing mouse capture lets the terminal copy into the OS clipboard.
        """
        if not self._auto_native_fallback:
            return False
        if self._terminal_selection_mode:
            return False
        if self._driver_is_headless():
            return False
        if terminal_likely_supports_osc52():
            return False
        self._auto_native_fallback = False
        self._set_terminal_selection_mode(True)
        try:
            self.screen.clear_selection()
        except Exception:
            pass
        self._last_auto_selection_sig = None
        try:
            self._update_status()
        except Exception:
            pass
        self._show_system(
            Text(
                "检测到当前终端可能不支持 OSC 52（如 MobaXterm / PuTTY / Xshell 等 SSH 客户端），"
                "刚复制的内容只在 BioA 内有效。已自动切换为终端原生选择模式："
                "请重新用鼠标拖选文本，再用终端复制快捷键（Ctrl+Shift+C / Ctrl+Insert / 右键“复制”）"
                "即可粘贴到其他窗口。输入 /select 可恢复 TUI 鼠标操作（兼容 F2；本会话不再自动切换）。",
                style=R.WARNING,
            )
        )
        return True

    def action_toggle_selection_mode(self) -> None:
        # An explicit toggle means the user picked a mode; stop auto-switching.
        self._auto_native_fallback = False
        enabled = not self._terminal_selection_mode
        self._set_terminal_selection_mode(enabled)
        if enabled:
            try:
                self.screen.clear_selection()
            except Exception:
                pass
            self._last_auto_selection_sig = None
            self._show_system(
                Text(
                    "已开启终端原生选择模式：用鼠标拖选文本后，"
                    "使用终端自带的复制方式（自动复制 / 右键“复制” / Ctrl+Shift+C / Ctrl+Insert / Cmd+C）"
                    "即可复制到任何其他窗口；再次输入 /select（或按 F2 兼容键）可恢复 TUI 鼠标操作。",
                    style=R.SUCCESS,
                )
            )
        else:
            self._show_system(
                Text(
                    "已恢复 TUI 鼠标操作（滚轮滚动、拖选松开自动复制，也可按 Ctrl+C / Ctrl+Shift+C 复制）。",
                    style=R.MUTED,
                )
            )
        try:
            self._update_status()
        except Exception:
            pass
        self.call_after_refresh(self.composer.focus)

    def _selection_signature(self) -> Any | None:
        try:
            selections = self.screen.selections
        except Exception:
            return None
        if not selections:
            return None
        try:
            return tuple(
                (id(widget), repr(selection))
                for widget, selection in selections.items()
            )
        except Exception:
            return None

    def on_text_selected(self, event: events.TextSelected) -> None:
        """Auto-copy transcript selections as soon as the mouse is released."""
        if not self._selection_copy_enabled or self._terminal_selection_mode:
            return
        if self._pointer_shift:
            # Shift+drag belongs to the terminal's native selection; never
            # overwrite the clipboard from BioA's internal selection.
            self._last_auto_selection_sig = None
            return
        signature = self._selection_signature()
        if signature is None:
            # Clicking elsewhere cleared the selection; allow re-copying the
            # same range with a fresh drag later.
            self._last_auto_selection_sig = None
            return
        if signature == self._last_auto_selection_sig:
            # Selection did not change (e.g. clicking the scrollbar keeps the
            # old selection); do not overwrite the user's clipboard again.
            return
        try:
            if self._copy_screen_selection(clear=False, notify=True):
                self._last_auto_selection_sig = signature
        except Exception:
            logger.debug("failed to auto-copy selection", exc_info=True)

    def _copy_screen_selection(self, *, clear: bool = False, notify: bool = True) -> bool:
        """Copy mouse-selected transcript text to the clipboard."""
        text = self._selected_screen_text()
        if not text or not text.strip():
            return False
        try:
            outcome = copy_text_detailed(self, text)
        except Exception:
            outcome = CopyOutcome()
        copied = outcome.system or outcome.terminal or outcome.internal
        if clear:
            try:
                self.screen.clear_selection()
            except Exception:
                pass
            self._last_auto_selection_sig = None
        if notify:
            switched = False
            if not outcome.system:
                switched = self._maybe_auto_switch_native_selection()
            if switched:
                self._flash_status(
                    "已切换终端原生选择模式 · 请重新拖选后按终端复制快捷键",
                    R.WARNING,
                )
            elif outcome.system:
                self._flash_status(
                    f"已复制选中内容（{len(text)} 字符）",
                    R.SUCCESS,
                )
            elif copied and outcome.terminal and terminal_likely_supports_osc52():
                self._flash_status(
                    f"已复制选中内容（{len(text)} 字符）",
                    R.SUCCESS,
                )
            elif outcome.terminal:
                self._flash_status(
                    f"已发送选中内容到终端 OSC 52（未确认支持，{len(text)} 字符）"
                    " · 外部粘贴失败则按 Ctrl+Shift+C 或 Shift+拖动",
                    R.WARNING,
                )
            elif outcome.internal:
                self._flash_status(
                    f"已写入 BioA 应用内剪贴板（{len(text)} 字符），未发送系统/终端剪贴板",
                    R.WARNING,
                )
            else:
                self._flash_status(
                    "未能写入系统剪贴板；用 /select 或 Shift+拖动使用终端原生选择",
                    R.WARNING,
                )
        return True

    def _copy_active_selection(self, *, clear: bool = True) -> bool:
        """Copy selected text from the composer or conversation transcript."""
        try:
            selected = self.composer.selected_text
        except Exception:
            selected = ""
        if selected:
            try:
                outcome = copy_text_detailed(self, selected)
            except Exception:
                outcome = CopyOutcome()
            try:
                self.composer.move_cursor(self.composer.cursor_location)
            except Exception:
                pass
            switched = False
            if not outcome.system:
                switched = self._maybe_auto_switch_native_selection()
            if switched:
                self._flash_status(
                    "已切换终端原生选择模式 · 请重新拖选后按终端复制快捷键",
                    R.WARNING,
                )
            elif outcome.system:
                self._flash_status(
                    f"已复制选中内容（{len(selected)} 字符）",
                    R.SUCCESS,
                )
            elif (
                outcome.terminal
                and terminal_likely_supports_osc52()
            ):
                self._flash_status(
                    f"已复制选中内容（{len(selected)} 字符）",
                    R.SUCCESS,
                )
            elif outcome.terminal:
                self._flash_status(
                    f"已发送选中内容到终端 OSC 52（未确认支持，{len(selected)} 字符）"
                    " · 外部粘贴失败则按 Ctrl+Shift+C 或 Shift+拖动",
                    R.WARNING,
                )
            elif outcome.internal:
                self._flash_status(
                    f"已写入 BioA 应用内剪贴板（{len(selected)} 字符），未发送系统/终端剪贴板",
                    R.WARNING,
                )
            else:
                self._flash_status(
                    "未能写入系统剪贴板；用 /select 或 Shift+拖动使用终端原生选择",
                    R.WARNING,
                )
            return True
        return self._copy_screen_selection(clear=clear, notify=True)

    def action_copy_selection(self) -> None:
        """Explicit copy shortcut (Ctrl+Shift+C / Cmd+C)."""
        if not self._copy_active_selection(clear=True):
            self._flash_status("当前没有选中的内容", R.MUTED)

    def action_interrupt(self) -> None:
        # Ctrl+C keeps interrupt semantics; copying is handled by Ctrl+Shift+C /
        # Ctrl+Insert so a running task can always be cancelled even when text
        # is selected in the transcript or composer.
        if self._shell_proc is not None and getattr(self._shell_proc, "returncode", None) is None:
            proc = self._shell_proc
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), 15)
                else:
                    proc.terminate()
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            self._flash_status("已中断当前 shell 命令", R.WARNING)
            return
        if self.composer.text:
            self.composer.load_text("")
            self._hide_slash()
            self._history_index = None
            self._history_draft = ""
            self.composer.focus()
            return
        if self.busy:
            event = self._active_cancel
            if event is not None:
                if not event.is_set():
                    event.set()
                    self._cancel_requested = True
                    self._show_system(
                        Text(
                            "已请求中断当前任务，等待当前步骤安全停止…",
                            style=R.WARNING,
                        )
                    )
                self._flash_status("正在中断当前任务…", R.WARNING)
            else:
                self._flash_status(
                    "当前步骤运行中；可继续输入补充需求（自动排队），后台任务用 /jobs cancel 取消"
                )
            return
        if self.active_jobs:
            self._flash_status(
                "后台任务运行中；/jobs 查看进度，/jobs cancel all 可取消"
            )
            return
        now = time.monotonic()
        if now - self._last_ctrl_c <= 1.5:
            self.exit()
        else:
            self._last_ctrl_c = now
            self._flash_status("再按一次 Ctrl+C 退出")

    def action_quit_app(self) -> None:
        if self.busy:
            self._flash_status("分析正在运行，请等待完成")
            return
        if self.active_jobs:
            self._flash_status("后台任务运行中，请等待完成或用 /jobs cancel all 取消")
            return
        self.exit()
