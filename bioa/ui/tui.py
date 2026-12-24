"""Full-screen terminal UI for BioA, built with Textual.

Interaction model follows Claude Code: a scrolling transcript, a persistent
composer at the bottom, slash-command autocomplete, a live activity spinner,
and explicit approval cards before any analysis script is executed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import shlex
import time
from pathlib import Path
from typing import Any

from rich.cells import cell_len
from rich.console import RenderableType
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
)
from bioa.ui import render as R
from bioa.ui.clipboard import copy_text, copy_with_fallback, copy_to_system_clipboard
from bioa.ui.widgets import (
    AssistantMessage,
    Composer,
    Conversation,
    InputArea,
    ProposalCard,
    Sidebar,
    SlashMenu,
    StatusBar,
    SystemMessage,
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
    ("/context", "", "查看已确认的上下文记忆"),
    ("/artifacts", "", "列出分析产物"),
    ("/tasks", "", "列出任务记录"),
    ("/jobs", "[cancel <id>|all]", "查看或取消后台分析任务"),
    ("/attach", "<key>=<path>", "为下一条消息附加输入文件"),
    ("/clear-attach", "", "清空待发送附件"),
    ("/confirm", "", "确认并执行待确认方案"),
    ("/cancel", "", "取消待确认方案"),
    ("/status", "", "显示项目、模型与运行状态"),
    ("/sidebar", "", "展开 / 收起项目侧栏"),
    ("/report", "", "生成 NSFChelp 风格的专业 HTML 分析报告"),
    ("/copy", "[all|last|序号]", "复制对话历史、最后一条回复或指定序号消息到剪贴板"),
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
    "/results-dir": "/output",
    "/result-dir": "/output",
}
HISTORY_LIMIT = 60
INPUT_HISTORY_LIMIT = 500


class BackgroundJobFinished(Message):
    """Thread-safe notification posted when a background job completes."""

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
        Binding("super+c", "copy_selection", "复制选中", show=False, priority=True),
        Binding("ctrl+d", "quit_app", "退出", show=False, priority=True),
        Binding("f1", "show_help", "帮助", show=False, priority=True),
        Binding("f2", "toggle_selection_mode", "终端选择模式", show=False, priority=True),
    ]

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
            info = start_session()
            blank = True if blank_session is None else bool(blank_session)
        else:
            info = project or resolve_project(project_key, data_root=data_root)
            blank = bool(blank_session) if blank_session is not None else False
        self._blank_session = blank
        self.view: dict[str, Any] = project_view(info.id, self.settings)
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
        self._progress_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._progress_timer: Any | None = None
        self._tracked_jobs: set[str] = set()
        self._handled_jobs: set[str] = set()
        self._jobs_timer: Any | None = None
        self._jobs_signature: tuple[Any, ...] = ()
        self._slash_choices: list[tuple[str, str, str]] = []
        self._slash_ids: list[str] = []
        self._slash_index = 0
        self._last_ctrl_c = 0.0
        self._sidebar_user_toggled = False
        self._mounted = False
        # bash-like input history for the composer
        self._input_history: list[str] = []
        self._history_index: int | None = None
        self._history_draft = ""
        self._pending_programmatic_text: str | None = None
        self._suppress_slash_until_edit: str | None = None
        self._terminal_selection_mode = False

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
            if self._tracked_jobs:
                self._ensure_jobs_timer()
        except Exception:
            logger.debug("failed to restore background job tracking", exc_info=True)
        self._refresh_chrome()
        await self._load_transcript()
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

    def on_resize(self, event: events.Resize) -> None:
        if not self._mounted or self._sidebar_user_toggled:
            return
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
        widgets: list[Widget] = [
            WelcomeBanner(self.project, self.view, classes="welcome-banner")
        ]
        entries = history(str(self.project["id"]), limit=HISTORY_LIMIT)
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
        await self.conversation.mount(*widgets)
        self.call_after_refresh(self.conversation.scroll_end, animate=False)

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
            )
        if entry.message_type == "error":
            meta = {"skill": payload.get("skill"), "task_id": entry.task_id}
            return AssistantMessage(entry.content, kind="error", meta=meta)
        return AssistantMessage(entry.content, kind="text")

    def _refresh_view_data(self) -> None:
        try:
            self.view = project_view(str(self.project["id"]), self.settings)
        except Exception:
            logger.exception("failed to refresh project view")
            return
        self.pending_proposal = self.view.get("pending")
        proj = self.view.get("project") or {}
        if proj:
            self.project["output_dir"] = proj.get("output_dir") or self.view.get("output_dir")
        self.project["output_dir"] = self.project.get("output_dir") or self.view.get("output_dir")

    def _refresh_chrome(self, *, refresh_data: bool = True) -> None:
        if refresh_data:
            self._refresh_view_data()
        self.topbar.update_bar(
            self.project, self.settings, pending=bool(self.pending_proposal)
        )
        self.sidebar.set_view(self.view)
        self._update_status()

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
        )

    def _flash_status(self, message: str, style: str = R.WARNING) -> None:
        left = self.query_one("#status-left", Static)
        left.update(Text(f" ● {message}", style=f"bold {style}"))

        def restore() -> None:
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

    def _panel(self, title: str, body: RenderableType) -> Panel:
        return Panel(
            body,
            title=f"[bold]{title}[/bold]",
            border_style=R.BORDER,
            title_align="left",
        )

    # -------------------------------------------------------------- slash menu
    def _hide_slash(self) -> None:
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
        self.slash_menu.display = True
        try:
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

    # ------------------------------------------------------------------ sending
    @on(Composer.SendRequested)
    async def _on_send(self, event: Composer.SendRequested) -> None:
        if self.busy:
            self._flash_status("正在运行，请稍候…")
            return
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
        if text.startswith("/"):
            await self._handle_command(text)
            return
        attachments = dict(self.attachments)
        self.attachments.clear()
        self.input_area.set_attachments(self.attachments)
        self.conversation.add_widget(UserMessage(text, classes="msg-user"))
        if (
            self.pending_proposal is not None
            and not attachments
            and is_affirmative(text)
        ):
            await self._start_background_confirm(
                pending=self.pending_proposal,
                content=text,
                action="message",
            )
            return
        await self._run_turn(
            content=text,
            action="message",
            attachments=attachments,
            label="BioA 正在思考",
        )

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
        self.composer.disabled = True
        self._update_status("busy")
        thinking = ThinkingIndicator(label)
        self._thinking = thinking
        self._progress_queue = queue.Queue()
        self.conversation.add_widget(thinking)
        if self._progress_timer is not None:
            self._progress_timer.stop()
        self._progress_timer = self.set_interval(0.08, self._drain_progress)
        try:
            turn = await asyncio.to_thread(
                send_message,
                str(self.project["id"]),
                content=content,
                action=action,
                attachments=attachments or {},
                explicit_skill=explicit_skill,
                settings=self.settings,
                llm=self.llm,
                progress=self._progress_queue.put,
            )
        except Exception as exc:  # keep the UI alive on any backend error
            logger.exception("turn failed")
            await self._finish_error(str(exc))
            return
        self._drain_progress()
        await self._remove_thinking()
        await self._apply_turn(turn)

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
                on_done=self._on_job_done_thread,
            )
        except Exception as exc:
            await self._finish_error(str(exc))
            return
        self._tracked_jobs.add(job.job_id)
        self._handled_jobs.discard(job.job_id)
        self._ensure_jobs_timer()
        self._refresh_chrome(refresh_data=False)
        output_hint = f" 输出目录：{job.output_root}。" if job.output_root else ""
        self._show_system(
            Text(
                f"已转入后台执行：{skill or job.label}（{job.job_id}）。{output_hint}"
                "界面保持可交互，可继续输入；/jobs 查看进度，/status 查看状态，"
                "/jobs cancel <id> 可取消。",
                style=f"bold {R.INFO}",
            )
        )
        self.call_after_refresh(self.conversation.scroll_end, animate=False)
        self.composer.focus()

    def _ensure_jobs_timer(self) -> None:
        if self._jobs_timer is not None:
            return
        try:
            self._jobs_timer = self.set_interval(0.1, self._poll_jobs)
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
        for job in jobs:
            if job.project_id == str(self.project.get("id")) and job.active:
                active_for_project = True
                signature.append(
                    (
                        job.job_id,
                        job.status,
                        job.current_stage,
                        job.current_message,
                        job.detail,
                    )
                )
            if job.job_id in self._tracked_jobs and job.finished:
                if job.job_id not in self._handled_jobs:
                    self._handled_jobs.add(job.job_id)
                    self._tracked_jobs.discard(job.job_id)
                    self._schedule_job_finished(job)
            elif (
                job.project_id == str(self.project.get("id"))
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

    def _on_job_done_thread(self, job: JobInfo) -> None:
        """Worker-thread completion callback -> post a UI-thread message."""
        try:
            self.post_message(BackgroundJobFinished(job))
        except Exception:
            # Polling in _poll_jobs remains the fallback.
            pass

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
        if job.project_id != str(self.project.get("id")):
            self._show_system(
                Text(
                    f"后台任务 {job.job_id} 已结束（状态：{job.status}{suffix}），"
                    f"所属项目 {job.project_id[:8]} 已更新。",
                    style=R.SUBTLE,
                )
            )
            self._update_status()
            return
        self._refresh_view_data()
        turn = job.result
        if job.status == "cancelled":
            notice = f"后台任务已取消：{job.skill or job.label}（{job.job_id}{suffix}）"
            style = R.WARNING
        elif job.status == "failed" or job.error or (
            turn is not None and getattr(turn, "message_type", None) == "error"
        ):
            notice = f"后台任务失败：{job.skill or job.label}（{job.job_id}{suffix}）"
            style = R.ERROR
        else:
            notice = f"后台任务完成：{job.skill or job.label}（{job.job_id}{suffix}）"
            style = R.SUCCESS
        self._show_system(Text(notice, style=f"bold {style}"))
        if turn is not None:
            await self._render_turn_message(turn, from_background=True)
        elif job.error:
            self.conversation.add_widget(
                AssistantMessage(f"请求失败：{job.error}", kind="error")
            )
        self._refresh_chrome()
        self.call_after_refresh(self.conversation.scroll_end, animate=False)

    def _drain_progress(self) -> None:
        """Apply queued worker-thread progress events on the UI thread."""
        thinking = self._thinking
        while True:
            try:
                event = self._progress_queue.get_nowait()
            except queue.Empty:
                break
            if thinking is not None:
                try:
                    thinking.apply_event(event)
                except Exception:
                    logger.debug("failed to apply progress event", exc_info=True)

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
        self.busy = False
        self.composer.disabled = False
        self.conversation.add_widget(
            AssistantMessage(f"请求失败：{message}", kind="error")
        )
        self._refresh_chrome()
        self._update_status("error")
        self.composer.focus()

    async def _render_turn_message(
        self,
        turn: TurnResult,
        *,
        from_background: bool = False,
        keep_pending: bool = False,
    ) -> None:
        if turn.proposal and turn.awaiting_approval:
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
        if not (turn.state == "cancelled" and turn.assistant.strip() in (
            "已取消待确认的分析方案。",
        )):
            kind = turn.message_type
            if kind not in ("text", "question", "result", "error"):
                kind = "text"
            meta = {
                "skill": turn.skill,
                "task_id": turn.task_id,
                "state": turn.state,
                "execution": turn.execution,
                "execution_ok": turn.execution_ok,
            }
            widget = AssistantMessage(
                turn.assistant,
                kind=kind,
                artifacts=turn.artifacts if kind == "result" else None,
                meta=meta,
            )
            self.conversation.add_widget(widget)

    async def _apply_turn(self, turn: TurnResult) -> None:
        self.busy = False
        keep_pending = (
            turn.intent == "set_output_dir" and self.pending_proposal is not None
        )
        await self._render_turn_message(turn, keep_pending=keep_pending)
        self.composer.disabled = False
        self._refresh_chrome()
        if turn.message_type == "error":
            self._update_status("error")
        self.call_after_refresh(self.conversation.scroll_end, animate=False)
        self.composer.focus()

    # ----------------------------------------------------------------- commands
    async def _handle_command(self, line: str) -> None:
        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        cmd = _ALIASES.get(cmd, cmd)
        arg = parts[1].strip() if len(parts) > 1 else ""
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
            self._refresh_view_data()
            self._show_system(self._panel("数据文件", R.files_renderable(self.view)))
        elif cmd == "/context":
            self._refresh_view_data()
            self._show_system(self._panel("上下文记忆", R.context_renderable(self.view)))
        elif cmd == "/artifacts":
            self._refresh_view_data()
            self._show_system(
                self._panel("分析产物", R.artifact_table(self.view.get("artifacts", [])))
            )
        elif cmd == "/tasks":
            self._refresh_view_data()
            self._show_system(self._panel("任务记录", R.tasks_renderable(self.view)))
        elif cmd == "/jobs":
            self._cmd_jobs(arg)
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
            self._refresh_view_data()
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
            await self._run_turn(
                content="生成专业分析结果 HTML 报告（NSFChelp 风格）",
                action="message",
                label="正在生成专业分析报告",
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

    def _copy_fallback_path(self) -> Path | None:
        try:
            return Path(self.settings.data_dir) / "clipboard" / "last_copy.txt"
        except Exception:
            return None

    def _copy_payload(self, text: str, label: str) -> None:
        result = copy_with_fallback(self, text, self._copy_fallback_path())
        fallback = result.get("fallback")
        suffix = ""
        if fallback:
            suffix = f"；备用副本：{fallback}"
        if result.get("system"):
            self._show_system(
                Text(f"已复制{label}到剪贴板（系统剪贴板，{len(text)} 字符{suffix}）。", style=R.SUCCESS)
            )
        elif result.get("terminal"):
            self._show_system(
                Text(
                    f"已复制{label}到剪贴板（终端 OSC 52，{len(text)} 字符{suffix}）。"
                    "若终端未接收，可按 F2 切换到终端选择模式后用鼠标复制。",
                    style=R.SUCCESS,
                )
            )
        else:
            self._show_system(
                Text(
                    f"未能写入系统剪贴板，内容已保存到备用文件：{fallback or '（不可用）'}",
                    style=R.WARNING,
                )
            )

    async def _cmd_copy(self, arg: str) -> None:
        target = arg.strip().lower()
        if target in ("last", "last-reply", "last_reply", "回复"):
            text = self.conversation.last_assistant_text()
            label = "最后一条回复"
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
                    Text(f"序号超出范围（1–{len(messages)}）。用法: /copy [all|last|序号]", style=R.WARNING)
                )
                return
            text = messages[idx - 1]
            label = f"第 {idx} 条消息"
        else:
            self._show_system(Text("用法: /copy [all|last|序号]", style=R.WARNING))
            return
        if not text:
            self._show_system(Text("当前没有可复制的内容。", style=R.MUTED))
            return
        self._copy_payload(text, label)

    async def _cmd_cd(self, arg: str) -> None:
        """Switch the working directory without naming/binding a project."""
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
                    f"当前工作目录：{root}" if root else "当前未选择工作目录。用法：/cd <目录>",
                    style=R.SUBTLE if root else R.WARNING,
                )
            )
            return
        raw = raw.strip('"').strip("'")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            base = Path(self.project.get("data_root") or Path.cwd())
            candidate = base / candidate
        try:
            info = await asyncio.to_thread(
                set_data_root, str(self.project["id"]), str(candidate)
            )
        except Exception as exc:
            self._show_system(Text(f"切换工作目录失败：{exc}", style=R.ERROR))
            return
        self.project["data_root"] = info.data_root
        self._refresh_chrome()
        file_count = len(self.view.get("files", []))
        detail = (
            f"发现 {file_count} 个数据文件"
            if file_count
            else "暂未发现支持的数据文件"
        )
        self._show_system(
            Text(
                f"已切换工作目录：{info.data_root}（{detail}）",
                style=R.SUCCESS,
            )
        )
        self.call_after_refresh(self.conversation.scroll_end, animate=False)
        self.composer.focus()

    async def _cmd_output(self, arg: str) -> None:
        """View or set the unified results directory for all skills."""
        raw = arg.strip().strip('"').strip("'")
        if not raw:
            self._refresh_view_data()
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
        self._refresh_view_data()
        self._refresh_chrome(refresh_data=False)
        out = self.view.get("output_dir") or self.project.get("output_dir") or "（未设置）"
        if raw.lower() in ("default", "reset", "auto"):
            message = f"已恢复默认输出目录：{out}（所有技能写入同一目录）"
        else:
            message = (
                f"已设置分析结果输出目录：{out}"
                "（所有技能产物直接写入该目录，不再按技能分文件夹）"
            )
        self._show_system(Text(message, style=R.SUCCESS))
        self.call_after_refresh(self.conversation.scroll_end, animate=False)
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
        try:
            info = await asyncio.to_thread(create_project, name, data_root)
        except Exception as exc:
            self._show_system(Text(f"创建项目失败：{exc}", style=R.ERROR))
            return
        await self._switch_project(info, notice=f"已创建并切换到项目：{info.name}")
        if data_root:
            self._refresh_chrome()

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
        self.call_after_refresh(self.conversation.scroll_end, animate=False)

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
            self._refresh_chrome()
            await self._load_transcript()
            self._update_status()
            self._show_system(R.cleanup_result_text(result))
            self.call_after_refresh(self.conversation.scroll_end, animate=False)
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
        self._refresh_view_data()
        self.topbar.update_bar(
            self.project, self.settings, pending=bool(self.pending_proposal)
        )
        self.sidebar.set_view(self.view)
        await self._load_transcript()
        self._update_status()
        if notice:
            self._show_system(Text(notice, style=R.SUCCESS))
        self.composer.focus()

    # ---------------------------------------------------------------- actions
    def action_toggle_sidebar(self) -> None:
        self._sidebar_user_toggled = True
        self._set_sidebar_visible(not self.sidebar.display)

    async def _clear_screen(self) -> None:
        await self.conversation.remove_children()
        self.active_card = None
        await self.conversation.mount(
            WelcomeBanner(self.project, self.view, classes="welcome-banner")
        )
        if self.pending_proposal:
            self._refresh_view_data()
            if self.pending_proposal:
                card = ProposalCard(
                    self.pending_proposal["proposal"],
                    active=True,
                    task_id=self.pending_proposal.get("task_id"),
                )
                self.active_card = card
                await self.conversation.mount(card)

    async def action_clear_screen(self) -> None:
        if self.busy:
            self._flash_status("正在运行，请稍候…")
            return
        await self._clear_screen()
        self.composer.focus()

    async def action_show_help(self) -> None:
        self._show_system(R.help_renderable())

    def _copy_active_selection(self) -> bool:
        """Copy selected text from the composer or conversation transcript."""
        try:
            selected = self.composer.selected_text
        except Exception:
            selected = ""
        if selected:
            try:
                copy_with_fallback(self, selected, self._copy_fallback_path())
            except Exception:
                pass
            try:
                self.composer.move_cursor(self.composer.cursor_location)
            except Exception:
                pass
            self._flash_status(f"已复制选中内容（{len(selected)} 字符）", R.SUCCESS)
            return True
        try:
            screen_selected = self.screen.get_selected_text()
        except Exception:
            screen_selected = None
        if screen_selected:
            try:
                copy_with_fallback(self, screen_selected, self._copy_fallback_path())
            except Exception:
                pass
            try:
                self.screen.clear_selection()
            except Exception:
                pass
            self._flash_status(
                f"已复制选中内容（{len(screen_selected)} 字符）", R.SUCCESS
            )
            return True
        return False

    def action_copy_selection(self) -> None:
        if not self._copy_active_selection():
            self._flash_status(
                "没有选中的文本；拖动可选中，或用 /copy 复制全部对话；F2 可切换终端选择模式", R.MUTED
            )

    def action_toggle_selection_mode(self) -> None:
        """Toggle terminal-native mouse selection (bypass Textual mouse capture)."""
        self._terminal_selection_mode = not self._terminal_selection_mode
        driver = getattr(self, "_driver", None)
        if driver is not None:
            try:
                if self._terminal_selection_mode:
                    driver.write("\x1b[?1000l\x1b[?1003l\x1b[?1015l\x1b[?1006l")
                else:
                    driver.write("\x1b[?1000h\x1b[?1003h\x1b[?1015h\x1b[?1006h")
            except Exception:
                pass
        if self._terminal_selection_mode:
            self._flash_status(
                "终端选择模式：可用鼠标拖选并复制；按 F2 恢复 TUI 鼠标操作", R.SUCCESS
            )
        else:
            self._flash_status("已恢复 TUI 鼠标操作", R.MUTED)

    def action_interrupt(self) -> None:
        if self._copy_active_selection():
            return
        if self.busy:
            self._flash_status("分析正在运行，请等待完成")
            return
        if self.composer.text:
            self.composer.load_text("")
            self._hide_slash()
            self._history_index = None
            self._history_draft = ""
            self.composer.focus()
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
