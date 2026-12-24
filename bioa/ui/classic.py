"""Plain-text interactive mode and one-shot rendering (no Textual needed)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text

from bioa.services import (
    ProjectInfo,
    TurnResult,
    create_project,
    delete_project,
    list_projects,
    project_cleanup_preview,
    project_view,
    reset_project,
    resolve_project,
    send_message,
    set_data_root,
    set_output_dir,
    start_session,
)
from bioa.ui import render as R

CLASSIC_HELP = """可用命令：
  /help                         显示帮助
  /cd <目录>                    切换工作目录（无需命名项目）
  /output [<目录>|default]      设置/查看统一的分析结果输出目录
  /new <名称> [数据目录]        新建并切换项目
  /use <名称或ID>               切换项目
  /projects                     列出项目
  /delete <名称|ID> [--yes] [--purge-results]
                                删除项目及记录（需 --yes 确认）
  /reset [名称|ID] [--yes] [--purge-results]
                                清空项目历史/任务/产物记录（保留项目）
  /files                        列出项目数据文件
  /context                      显示项目上下文记忆
  /artifacts                    列出项目产物
  /tasks                        列出项目任务
  /attach <key>=<path>          为下一条消息附加输入文件
  /clear-attach                 清空待发送附件
  /confirm                      确认待确认方案
  /cancel                       取消待确认方案
  /status                       显示运行状态
  /clear                        清屏
  /exit, /quit, Ctrl-D          退出
  其他任意文本                  作为需求发送给 Agent
"""


def turn_json_payload(turn: TurnResult) -> dict[str, Any]:
    execution = None
    if isinstance(turn.execution, dict):
        execution = {
            k: v
            for k, v in turn.execution.items()
            if k not in ("stdout", "stderr")
        }
    return {
        "project_id": turn.project_id,
        "state": turn.state,
        "intent": turn.intent,
        "action": turn.action,
        "skill": turn.skill,
        "task_id": turn.task_id,
        "message_type": turn.message_type,
        "assistant": turn.assistant,
        "question": turn.question,
        "missing_fields": turn.missing_fields,
        "proposal": turn.proposal,
        "artifacts": turn.artifacts,
        "execution": execution,
        "degraded": turn.degraded,
        "note": turn.note,
    }


def print_turn(
    turn: TurnResult,
    console: Console,
    *,
    json_mode: bool = False,
    show_meta: bool = True,
) -> None:
    if json_mode:
        console.print_json(json.dumps(turn_json_payload(turn), ensure_ascii=False, default=str))
        return
    if turn.message_type == "approval_request" and turn.proposal:
        console.print(
            Panel(
                R.proposal_renderable(turn.proposal),
                title="[bold #F0B49E]待确认分析方案[/bold #F0B49E]",
                border_style=R.ACCENT,
                title_align="left",
            )
        )
        console.print(
            Text(
                "输入 确认 / y 或 /confirm 执行；输入 取消 / /cancel 放弃；"
                "也可以继续回复修改要求。",
                style=R.MUTED,
            )
        )
    else:
        labels = {
            "text": ("✻ BioA", R.ACCENT),
            "question": ("? BioA · 需要补充信息", R.WARNING),
            "result": ("✔ BioA · 分析结果", R.SUCCESS),
            "error": ("✖ BioA · 出错了", R.ERROR),
        }
        label, color = labels.get(turn.message_type, labels["text"])
        console.print(Text(f"⏺ {label}", style=f"bold {color}"))
        if turn.assistant.strip():
            if turn.message_type == "error":
                console.print(Text(turn.assistant, style=R.ERROR))
            else:
                console.print(Markdown(turn.assistant))
        if turn.message_type == "result" and turn.artifacts:
            console.print(R.artifact_table(turn.artifacts))
    if show_meta:
        bits = []
        if turn.skill:
            bits.append(f"技能 {turn.skill}")
        if turn.task_id:
            bits.append(f"任务 {turn.task_id[:8]}")
        if turn.state:
            bits.append(turn.state)
        if turn.execution_ok is not None:
            bits.append("执行成功" if turn.execution_ok else "执行失败")
        if bits:
            console.print(Text("  ·  ".join(bits), style=R.MUTED))
    if turn.note:
        console.print(Text(f"说明：{turn.note}", style=R.MUTED))


class ClassicCLI:
    """Line-based REPL sharing the exact service layer used by the TUI."""

    def __init__(
        self,
        *,
        settings,
        project: ProjectInfo,
        llm: Any | None = None,
        console: Console | None = None,
        blank_session: bool = False,
    ) -> None:
        self.settings = settings
        self.project = project
        self.llm = llm
        self.console = console or Console()
        self.attachments: dict[str, str] = {}
        self._blank_session = bool(blank_session)
        self.view = project_view(project.id, settings)

    def _project_dict(self) -> dict[str, Any]:
        return {
            "id": self.project.id,
            "name": self.project.name,
            "data_root": self.project.data_root,
            "blank": self._blank_session,
        }

    def _on_progress(self, event: dict[str, Any]) -> None:
        message = str(event.get("message") or "").strip()
        if not message:
            return
        detail = event.get("detail")
        line = f"  ↳ {message}" + (f" · {detail}" if detail else "")
        try:
            self.console.print(Text(line, style=R.MUTED))
        except Exception:
            pass

    def _refresh(self) -> None:
        self.view = project_view(self.project.id, self.settings)

    def _cmd_cd(self, arg: str) -> None:
        raw = arg.strip()
        if not raw:
            root = self.project.data_root
            self.console.print(
                Text(
                    f"当前工作目录：{root}" if root else "当前未选择工作目录。用法：/cd <目录>",
                    style=R.SUBTLE if root else R.WARNING,
                )
            )
            return
        raw = raw.strip('"').strip("'")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            base = Path(self.project.data_root or Path.cwd())
            candidate = base / candidate
        try:
            self.project = set_data_root(self.project.id, str(candidate))
        except Exception as exc:
            self.console.print(Text(f"切换工作目录失败：{exc}", style=R.ERROR))
            return
        self.attachments.clear()
        self._refresh()
        count = len(self.view.get("files", []))
        detail = f"发现 {count} 个数据文件" if count else "暂未发现支持的数据文件"
        self.console.print(
            Text(
                f"已切换工作目录：{self.project.data_root}（{detail}）",
                style=R.SUCCESS,
            )
        )

    def _cmd_output(self, arg: str) -> None:
        raw = arg.strip().strip('"').strip("'")
        if not raw:
            self._refresh()
            out = self.view.get("output_dir") or "（未设置）"
            mode = "自定义" if self.view.get("output_dir_custom") else "默认"
            self.console.print(
                Text(
                    f"当前分析结果输出目录：{out}（{mode}）。"
                    "用法：/output <目录> 或 /output default",
                    style=R.SUBTLE,
                )
            )
            return
        try:
            set_output_dir(self.project.id, raw)
        except Exception as exc:
            self.console.print(Text(f"设置输出目录失败：{exc}", style=R.ERROR))
            return
        self._refresh()
        out = self.view.get("output_dir") or "（未设置）"
        if raw.lower() in ("default", "reset", "auto"):
            self.console.print(
                Text(f"已恢复默认输出目录：{out}（所有技能写入同一目录）", style=R.SUCCESS)
            )
        else:
            self.console.print(
                Text(
                    f"已设置分析结果输出目录：{out}"
                    "（所有技能产物直接写入该目录，不再按技能分文件夹）",
                    style=R.SUCCESS,
                )
            )

    def _prompt(self) -> str:
        p = self.console.input("[bold #D97757]❯[/] ")
        return p.strip()

    def _banner(self) -> None:
        self._refresh()
        self.console.print(
            R.welcome_panel(self._project_dict(), self.view)
        )
        self.console.print(
            Text("提示：输入 /help 查看命令；Ctrl+D 退出。", style=R.MUTED)
        )

    def run_repl(self, initial_content: str | None = None) -> int:
        self.console.print(
            Text("BioA · 经典命令行模式（输入 /help 查看命令，/exit 退出）", style=f"bold {R.ACCENT}")
        )
        self._banner()
        first = initial_content is not None
        while True:
            try:
                if first:
                    line = initial_content or ""
                    first = False
                    self.console.print(Text(f"❯ {line}", style=f"bold {R.ACCENT}"))
                else:
                    line = self._prompt()
            except (EOFError, KeyboardInterrupt):
                self.console.print()
                return 0
            if not line:
                continue
            if line in ("/exit", "/quit", "exit", "quit"):
                return 0
            if line == "/help":
                self.console.print(CLASSIC_HELP)
                continue
            if line == "/cd" or line.startswith("/cd "):
                self._cmd_cd(line[3:].strip())
                continue
            if line.startswith("/"):
                try:
                    self._handle_command(line)
                except SystemExit:
                    return 0
                continue
            attachments = dict(self.attachments)
            self.attachments.clear()
            try:
                turn = send_message(
                    self.project.id,
                    content=line,
                    action="message",
                    attachments=attachments,
                    settings=self.settings,
                    llm=self.llm,
                    progress=self._on_progress,
                )
            except Exception as exc:
                self.console.print(Text(f"请求失败：{exc}", style=R.ERROR))
                continue
            print_turn(turn, self.console)
            self._refresh()

    def _handle_command(self, line: str) -> None:
        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        cmd = {
            "/q": "/exit",
            "/info": "/status",
            "/cwd": "/cd",
            "/pwd": "/cd",
        }.get(cmd, cmd)
        arg = parts[1].strip() if len(parts) > 1 else ""
        try:
            if cmd == "/cd":
                self._cmd_cd(arg)
            elif cmd == "/output" or cmd == "/out" or cmd == "/results-dir":
                self._cmd_output(arg)
            elif cmd == "/new":
                if not arg:
                    self.console.print("用法: /new <名称> [数据目录]")
                    return
                tokens = shlex.split(arg)
                name = tokens[0]
                data_root = " ".join(tokens[1:]) if len(tokens) > 1 else None
                self.project = create_project(name, data_root)
                self._blank_session = False
                self.attachments.clear()
                self.console.print(
                    Text(f"已创建并切换到项目: {self.project.name} ({self.project.id})", style=R.SUCCESS)
                )
                self._banner()
            elif cmd == "/use":
                if not arg:
                    self.console.print("用法: /use <名称或ID>")
                    return
                self.project = resolve_project(arg, create_missing=False)
                self._blank_session = False
                self.attachments.clear()
                self.console.print(
                    Text(f"已切换到项目: {self.project.name} ({self.project.id})", style=R.SUCCESS)
                )
                self._refresh()
            elif cmd == "/projects":
                self.console.print(R.projects_renderable(list_projects(), self.project.id))
            elif cmd in ("/delete", "/reset"):
                self._cmd_cleanup(cmd, arg)
            elif cmd == "/files":
                self._refresh()
                self.console.print(R.files_renderable(self.view))
            elif cmd == "/context":
                self._refresh()
                self.console.print(R.context_renderable(self.view))
            elif cmd == "/artifacts":
                self._refresh()
                self.console.print(R.artifact_table(self.view.get("artifacts", [])))
            elif cmd == "/tasks":
                self._refresh()
                self.console.print(R.tasks_renderable(self.view))
            elif cmd == "/attach":
                if "=" not in arg:
                    self.console.print("用法: /attach <key>=<path>")
                    return
                key, raw = arg.split("=", 1)
                path = Path(raw.strip().strip('"').strip("'")).expanduser().resolve()
                if not path.is_file():
                    self.console.print(Text(f"文件不存在: {path}", style=R.ERROR))
                    return
                self.attachments[key.strip()] = str(path)
                self.console.print(f"已附加: {key.strip()} = {path}")
            elif cmd == "/clear-attach":
                self.attachments.clear()
                self.console.print("已清空待发送附件")
            elif cmd == "/confirm":
                self._act("confirm")
            elif cmd == "/cancel":
                self._act("cancel")
            elif cmd == "/status":
                self._refresh()
                self.console.print(R.status_summary(self._project_dict(), self.view, self.settings))
            elif cmd == "/clear":
                self.console.clear()
                self._banner()
            elif cmd in ("/exit", "/quit"):
                raise SystemExit(0)
            else:
                self.console.print(Text(f"未知命令: {parts[0]}（/help 查看帮助）", style=R.WARNING))
        except SystemExit:
            raise
        except Exception as exc:
            self.console.print(Text(f"命令失败：{exc}", style=R.ERROR))

    def _cmd_cleanup(self, cmd: str, arg: str) -> None:
        flags = {"--yes", "-y", "--purge-results"}
        try:
            tokens = shlex.split(arg)
        except ValueError as exc:
            self.console.print(Text(f"参数解析失败：{exc}", style=R.ERROR))
            return
        unknown = [t for t in tokens if t.startswith("-") and t not in flags]
        if unknown:
            self.console.print(Text(f"未知选项：{', '.join(unknown)}", style=R.ERROR))
            return
        yes = any(t in ("--yes", "-y") for t in tokens)
        purge = "--purge-results" in tokens
        targets = [t for t in tokens if t not in flags]
        if cmd == "/delete" and not targets:
            self.console.print("用法: /delete <名称|ID> [--yes] [--purge-results]")
            return
        target = " ".join(targets).strip() or self.project.id
        try:
            preview = project_cleanup_preview(target, self.settings)
        except Exception as exc:
            self.console.print(Text(f"无法读取项目：{exc}", style=R.ERROR))
            return
        if not yes:
            self.console.print(
                R.cleanup_preview_renderable(
                    preview, action="delete" if cmd == "/delete" else "reset",
                    purge_results=purge,
                )
            )
            confirm = (
                f"{cmd} {target} --yes"
                + (" --purge-results" if purge else "")
            )
            self.console.print(Text(f"确认无误请再次输入 {confirm}", style=R.WARNING))
            return
        is_current = preview.project_id == self.project.id
        try:
            if cmd == "/delete":
                result = delete_project(
                    preview.project_id, settings=self.settings,
                    purge_results=purge,
                )
            else:
                result = reset_project(
                    preview.project_id, settings=self.settings,
                    purge_results=purge,
                )
        except Exception as exc:
            self.console.print(Text(f"操作失败：{exc}", style=R.ERROR))
            return
        self.console.print(R.cleanup_result_text(result))
        if cmd == "/delete" and is_current:
            remaining = list_projects()
            self.project = remaining[0] if remaining else resolve_project(None)
            self.attachments.clear()
            self._refresh()
            self._banner()
            self.console.print(
                Text(
                    f"已切换到项目: {self.project.name} ({self.project.id})",
                    style=R.SUCCESS,
                )
            )
        elif cmd == "/reset" and is_current:
            self.attachments.clear()
            self._refresh()
            self._banner()
        elif cmd == "/reset":
            self._refresh()

    def _act(self, action: str) -> None:
        if action in ("confirm", "cancel"):
            self._refresh()
            pending = self.view.get("pending")
            if action == "cancel" and not pending:
                # Allow cancelling an interview-stage pending task too.
                ctx_keys = {row["key"] for row in self.view.get("context", [])}
                if "pending_task_id" not in ctx_keys:
                    self.console.print(Text("当前没有待确认的方案。", style=R.MUTED))
                    return
            elif action == "confirm" and not pending:
                self.console.print(Text("当前没有待确认的方案。", style=R.MUTED))
                return
        turn = send_message(
            self.project.id,
            content=None,
            action=action,
            attachments={},
            settings=self.settings,
            llm=self.llm,
        )
        print_turn(turn, self.console)
        self._refresh()
