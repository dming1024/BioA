"""Plain-text interactive mode and one-shot rendering (no Textual needed)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.text import Text

from bioa.services import (
    ProjectInfo,
    TurnResult,
    create_project,
    delete_project,
    input_history_file,
    list_projects,
    project_cleanup_preview,
    project_view,
    reset_project,
    resolve_project,
    send_message,
    set_data_root,
    set_output_dir,
    start_session,
    translate_visualization_slash_command,
)
from bioa.ui import render as R
from bioa.ui.markdown_stream import render_streaming_markdown

CLASSIC_HELP = """可用命令：
  /help                         显示帮助
  /cd <目录>                    切换工作目录（不存在时自动创建；无需命名项目）
  /output [<目录>|default]      设置/查看统一的分析结果输出目录
  /new <名称> [数据目录]        新建并切换项目
  /use <名称或ID>               切换项目
  /projects                     列出项目
  /delete <名称|ID> [--yes] [--purge-results]
                                删除项目及记录（需 --yes 确认）
  /reset [名称|ID] [--yes] [--purge-results]
                                清空项目历史/任务/产物记录（保留项目）
  /files                        列出项目数据文件
  /skills [名称]                查看技能库列表或某个技能的数据准备与使用指南
  /context                      显示项目上下文记忆
  /artifacts                    列出项目产物
  /tasks                        列出项目任务
  /attach <key>=<path>          为下一条消息附加输入文件
  /clear-attach                 清空待发送附件
  /view [路径|文件名|ascii]     查看图片（原图协议优先；ascii 字符预览）
  /viz [history|list|restore [版本|previous]|export [svg|png|pdf|tiff]]
                                查看/恢复/导出当前可视化图表
  /confirm                      确认待确认方案
  /cancel                       取消待确认方案
  /status                       显示运行状态
  /clear                        清屏
  !<shell 命令>                 直接在当前工作目录执行 shell 命令（如 !ls -la）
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
        "image": turn.image,
        "usage": turn.usage,
    }


def _console_image_renderable(
    image: dict[str, Any],
    console: Console,
    *,
    width: int | None = None,
    max_height: int | None = None,
    ascii_mode: bool = False,
):
    """Render an image according to the actual console color capability."""
    from bioa.ui.terminal_image import (
        detect_image_color_mode,
        render_terminal_image,
    )

    path = str(image.get("path") or "")
    img_width = int(width or image.get("width") or 60)
    img_height = int(max_height or image.get("max_height") or 24)
    mode: str | None = None
    if ascii_mode:
        mode = "ascii"
    elif getattr(console, "is_terminal", False):
        color_system = getattr(console, "color_system", None)
        mode = (
            detect_image_color_mode(console_color_system=color_system)
            if color_system
            else "ascii"
        )
    return render_terminal_image(
        path,
        width=img_width,
        max_height=img_height,
        color_mode=mode,
        console_color_system=getattr(console, "color_system", None)
        if getattr(console, "is_terminal", False)
        else None,
    )


def print_turn(
    turn: TurnResult,
    console: Console,
    *,
    json_mode: bool = False,
    show_meta: bool = True,
    skip_answer: bool = False,
    render_image: bool = True,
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
        if not skip_answer:
            console.print(Text(f"⏺ {label}", style=f"bold {color}"))
            if turn.assistant.strip():
                if turn.message_type == "error":
                    console.print(Text(turn.assistant, style=R.ERROR))
                else:
                    console.print(Markdown(turn.assistant))
        if turn.image:
            image = turn.image
            name = image.get("name") or Path(str(image.get("path") or "")).name
            path = image.get("path") or ""
            native_protocol = None
            if render_image:
                try:
                    from bioa.ui.terminal_image import detect_image_protocol

                    detected = detect_image_protocol()
                    if detected in ("kitty", "iterm2", "sixel"):
                        native_protocol = detected
                except Exception:
                    native_protocol = None
            if render_image:
                # Always leave a visible inline preview in the scrollback;
                # native-protocol terminals additionally open the original
                # image full-screen.
                if native_protocol:
                    console.print(
                        Text(
                            f"🖼 {name}  ·  {native_protocol} 原生协议可用；"
                            "以下为半块预览（交互模式可全屏查看原图）"
                            + (f"\n{path}" if path else ""),
                            style=R.MUTED,
                        )
                    )
                console.print(_console_image_renderable(turn.image, console))
            else:
                mode = (
                    f"{native_protocol} 原图模式（未做字符转换）"
                    if native_protocol
                    else "原图将在终端全屏显示（未做字符转换）"
                )
                console.print(
                    Text(
                        f"🖼 {name}  ·  {mode}"
                        + (f"\n{path}" if path else ""),
                        style=R.MUTED,
                    )
                )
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
        if isinstance(turn.usage, dict):
            prompt_tokens = int(turn.usage.get("prompt_tokens") or 0)
            completion_tokens = int(turn.usage.get("completion_tokens") or 0)
            total_tokens = int(turn.usage.get("total_tokens") or 0) or (
                prompt_tokens + completion_tokens
            )
            if prompt_tokens or completion_tokens or total_tokens:
                bits.append(
                    f"tokens ↑{prompt_tokens} ↓{completion_tokens}"
                    if prompt_tokens or completion_tokens
                    else f"tokens {total_tokens}"
                )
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
        self._stream_live = False
        self._streamed_text: list[str] = []
        self._stream_live_obj: Live | None = None
        self._stream_committed = False
        self._history_entries: list[str] = []
        self._readline: Any | None = None
        self.view = project_view(project.id, settings)

    def _project_dict(self) -> dict[str, Any]:
        return {
            "id": self.project.id,
            "name": self.project.name,
            "data_root": self.project.data_root,
            "blank": self._blank_session,
        }

    _SLASH_COMMANDS = (
        "/help", "/cd", "/pwd", "/output", "/new", "/use", "/projects",
        "/delete", "/reset", "/files", "/context", "/artifacts", "/tasks",
        "/attach", "/clear-attach", "/confirm", "/cancel", "/status",
        "/view", "/viz", "/clear", "/exit", "/quit",
    )

    def _history_path(self) -> Path | None:
        try:
            return input_history_file(self.settings, self.project.id)
        except Exception:
            return None

    def _load_history(self) -> list[str]:
        path = self._history_path()
        if path is None or not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw if str(item).strip()][-500:]

    def _setup_readline(self) -> None:
        """Enable shell-like line editing, ↑/↓ history and slash completion."""
        try:
            import readline
        except Exception:
            self._readline = None
            return
        if not sys.stdin.isatty():
            self._readline = None
            return
        self._readline = readline
        readline.set_completer_delims(" \t\n")
        readline.parse_and_bind("tab: complete")

        def _complete(text: str, state: int):
            options: list[str] = []
            if text.startswith("/"):
                options = [c for c in self._SLASH_COMMANDS if c.startswith(text)]
            try:
                return options[state]
            except IndexError:
                return None

        readline.set_completer(_complete)
        self._sync_readline_history()

    def _sync_readline_history(self) -> None:
        readline = self._readline
        if readline is None:
            return
        try:
            readline.clear_history()
            for item in self._load_history():
                readline.add_history(item)
        except Exception:
            pass

    def _record_history(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        entries = self._load_history()
        if not entries or entries[-1] != line:
            entries.append(line)
        entries = entries[-500:]
        path = self._history_path()
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(entries, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
        readline = self._readline
        if readline is not None:
            try:
                if readline.get_current_history_length() == 0 or (
                    readline.get_history_item(readline.get_current_history_length())
                    != line
                ):
                    readline.add_history(line)
            except Exception:
                pass

    def _run_shell_command(self, command: str) -> None:
        """Execute ``!cmd`` directly in the project working directory."""
        command = command.strip()
        if not command:
            self.console.print(Text("用法：!<shell 命令>，例如 !ls -la", style=R.MUTED))
            return
        lowered = command.lower()
        if lowered == "cd" or lowered.startswith("cd "):
            self._cmd_cd(command[2:].strip())
            return
        root = self.project.data_root
        cwd = Path(root).expanduser() if root else Path.cwd()
        if not cwd.is_dir():
            cwd = Path.cwd()
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.console.print(Text(f"$ {command}\n命令执行超时（60s）。", style=R.ERROR))
            return
        except Exception as exc:
            self.console.print(Text(f"$ {command}\n命令执行失败：{exc}", style=R.ERROR))
            return
        header = f"$ {command}"
        if proc.returncode not in (0, None):
            header += f"   [退出码 {proc.returncode}]"
        body = "\n".join(
            part for part in (proc.stdout.rstrip("\n"), proc.stderr.rstrip("\n")) if part
        ) or "(无输出)"
        if len(body) > 20000:
            body = body[:20000] + "\n…（输出过长，已截断）"
        self.console.print(Text(f"{header}\n{body}", style=R.TEXT))

    def _stop_stream_live(self) -> None:
        live = self._stream_live_obj
        self._stream_live_obj = None
        if live is not None:
            try:
                live.stop()
            except Exception:
                pass

    def _update_stream_live(self) -> None:
        if not self.console.is_terminal:
            return
        buffer = "".join(self._streamed_text)
        renderable = render_streaming_markdown(
            buffer, streaming=True, cursor="▍"
        )
        if self._stream_live_obj is None:
            self._stream_live_obj = Live(
                renderable,
                console=self.console,
                refresh_per_second=12,
                transient=True,
                vertical_overflow="visible",
            )
            self._stream_live_obj.start()
        else:
            self._stream_live_obj.update(renderable, refresh=True)

    def _on_progress(self, event: dict[str, Any]) -> None:
        etype = event.get("type")
        if etype == "stream_start":
            self._stop_stream_live()
            self._stream_live = True
            self._stream_committed = False
            self._streamed_text = []
            self.console.print(Text("⏺ ✻ BioA", style=f"bold {R.ACCENT}"))
            return
        if etype == "stream_delta":
            text = str(event.get("text") or "")
            if text:
                self._streamed_text.append(text)
                self._update_stream_live()
            return
        if etype == "stream_end":
            self._stop_stream_live()
            streamed = "".join(self._streamed_text)
            if self.console.is_terminal and streamed.strip():
                self.console.print(Markdown(streamed))
                self._stream_committed = True
            return
        if etype == "usage":
            return
        message = str(event.get("message") or "").strip()
        if not message:
            return
        key = event.get("key")
        if key:
            seen = getattr(self, "_seen_progress_keys", None)
            if seen is None:
                seen = set()
                self._seen_progress_keys = seen
            if key in seen:
                return
            seen.add(key)
        category, _symbol = R.stage_meta(event.get("stage"))
        detail = event.get("detail")
        line = f"  ↳ [{category}] {message}" + (f" · {detail}" if detail else "")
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
            base = Path(self.project.data_root or Path.cwd())
            candidate = base / candidate
        existed = candidate.exists()
        try:
            self.project = set_data_root(
                self.project.id, str(candidate), create=True
            )
        except Exception as exc:
            self.console.print(Text(f"切换工作目录失败：{exc}", style=R.ERROR))
            return
        self.attachments.clear()
        self._refresh()
        count = len(self.view.get("files", []))
        detail = f"发现 {count} 个数据文件" if count else "暂未发现支持的数据文件"
        prefix = "已创建并切换工作目录" if not existed else "已切换工作目录"
        self.console.print(
            Text(
                f"{prefix}：{self.project.data_root}（{detail}）",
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

    def _cmd_view(self, arg: str) -> None:
        from bioa.execution.image_view import image_descriptor, resolve_project_image
        from bioa.ui.terminal_image import (
            show_image_viewer_terminal,
        )

        tokens = arg.split()
        ascii_mode = False
        target_parts: list[str] = []
        for token in tokens:
            lowered = token.lower()
            if lowered in ("ascii", "字符", "text"):
                ascii_mode = True
            elif lowered in ("halfblock", "block", "blocks", "半块"):
                continue
            else:
                target_parts.append(token)
        target = " ".join(target_parts).strip().strip('"').strip("'")
        path: Path | None = None
        if target:
            candidate = Path(target).expanduser()
            if candidate.is_file():
                path = candidate.resolve()
        if path is None:
            try:
                from bioa.db import base as db_base
                from bioa.db.models import Project

                root = self.project.data_root or os.getcwd()
                with db_base.SessionLocal() as db:
                    project = db.get(Project, self.project.id)
                    if project is not None:
                        resolved, error = resolve_project_image(
                            target or "查看最新图片",
                            db=db,
                            project=project,
                            roots=[str(root)],
                        )
                        if resolved is None and error:
                            self.console.print(error)
                            return
                        path = resolved
            except Exception as exc:
                self.console.print(f"查找图片失败：{exc}")
                return
        if path is None:
            self.console.print("当前没有可查看的图片。用法: /view [路径|ascii]")
            return
        image = image_descriptor(path)
        width = max(20, min(100, int(self.console.width or 80) - 2))
        self.console.print(
            _console_image_renderable(
                image,
                self.console,
                width=width,
                max_height=40,
                ascii_mode=ascii_mode,
            )
        )
        if ascii_mode:
            return
        try:
            show_image_viewer_terminal(image)
        except Exception:
            pass

    def _prompt(self) -> str:
        root = self.project.data_root or str(Path.cwd())
        label = Path(root).name or root
        p = self.console.input(f"[#8F8D88]{escape(label)}[/] [bold #D97757]❯[/] ")
        return p.strip()

    def _banner(self) -> None:
        self._refresh()
        self.console.print(
            R.welcome_panel(self._project_dict(), self.view)
        )
        self.console.print(
            Text(
                "提示：消息直接输出到终端回滚缓冲区，可用终端自带滚动条回看历史；"
                "输入 /help 查看命令，!<cmd> 执行 shell 命令，Ctrl+D 退出。",
                style=R.MUTED,
            )
        )

    def run_repl(self, initial_content: str | None = None) -> int:
        self.console.print(
            Text(
                "BioA · Shell 模式（原生终端滚动；输入 /help 查看命令，/exit 退出）",
                style=f"bold {R.ACCENT}",
            )
        )
        self._setup_readline()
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
            self._record_history(line)
            if line in ("/exit", "/quit", "exit", "quit"):
                return 0
            if line == "/help":
                self.console.print(CLASSIC_HELP)
                continue
            if line == "/cd" or line.startswith("/cd "):
                self._cmd_cd(line[3:].strip())
                continue
            if line == "/view" or line.startswith("/view "):
                self._cmd_view(line[5:].strip())
                continue
            if line.startswith("!"):
                self._run_shell_command(line[1:].strip())
                continue
            if line.startswith("/"):
                try:
                    self._handle_command(line)
                except SystemExit:
                    return 0
                continue
            self._run_message(line)

    def _run_message(
        self, line: str, attachments: dict[str, str] | None = None
    ) -> None:
        """Run one normal message turn with streaming/result rendering."""
        if attachments is None:
            attachments = dict(self.attachments)
            self.attachments.clear()
        self._stream_live = False
        self._streamed_text = []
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
            self._stop_stream_live()
            if self._stream_live:
                self.console.print()
                self._stream_live = False
            self.console.print(Text(f"请求失败：{exc}", style=R.ERROR))
            return
        streamed = "".join(self._streamed_text)
        live = self._stream_live
        committed = self._stream_committed
        self._stream_live = False
        self._stream_committed = False
        self._streamed_text = []
        fullscreen_image = bool(
            turn.image
            and turn.intent == "display_image"
            and self.settings.env != "test"
            and os.environ.get("BIOA_IMAGE_FULLSCREEN", "1").strip().lower()
            not in ("0", "false", "no", "off")
        )
        if (
            live
            and committed
            and streamed.strip()
            and streamed.strip() == (turn.assistant or "").strip()
        ):
            print_turn(
                turn,
                self.console,
                skip_answer=True,
                render_image=True,
            )
        else:
            if live and not committed:
                self.console.print()
            print_turn(turn, self.console, render_image=True)
        if fullscreen_image:
            try:
                from bioa.ui.terminal_image import show_image_viewer_terminal

                show_image_viewer_terminal(turn.image)
            except Exception:
                pass
        self._refresh()

    def _cmd_viz(self, arg: str) -> None:
        translated = translate_visualization_slash_command(f"/viz {arg}".strip())
        if translated["action"] == "usage":
            self.console.print(Text(translated["text"], style=R.MUTED))
            return
        # /viz is self-contained: do not consume attachments pending for the
        # next normal user message.
        self._run_message(translated["content"], attachments={})

    def _handle_command(self, line: str) -> None:
        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        cmd = {
            "/q": "/exit",
            "/info": "/status",
            "/cwd": "/cd",
            "/pwd": "/cd",
            "/skill": "/skills",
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
                if data_root:
                    candidate = Path(data_root).expanduser()
                    if not candidate.is_absolute():
                        base = Path(self.project.data_root or Path.cwd())
                        candidate = base / candidate
                    candidate.mkdir(parents=True, exist_ok=True)
                    data_root = str(candidate.resolve())
                self.project = create_project(name, data_root)
                self._blank_session = False
                self.attachments.clear()
                self._sync_readline_history()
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
                self._sync_readline_history()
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
            elif cmd == "/skills":
                self._cmd_skills(arg)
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
            elif cmd == "/viz":
                self._cmd_viz(arg)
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
            self.console.print(Text(f"无法加载技能库：{exc}", style=R.ERROR))
            return
        name = arg.strip()
        if not name:
            self.console.print(Markdown(format_skill_catalog(registry)))
            return
        if name not in registry:
            lowered = name.lower()
            matches = [n for n in registry.names() if lowered in n.lower()]
            if len(matches) == 1:
                name = matches[0]
            else:
                hint = f"；名称相近的技能：{', '.join(matches)}" if matches else ""
                self.console.print(
                    Text(
                        f"未知技能：{name!r}。输入 /skills 查看可用技能列表{hint}",
                        style=R.WARNING,
                    )
                )
                return
        self.console.print(
            Markdown(
                format_skill_guide(
                    registry.get(name),
                    data_root=self.project.data_root,
                )
            )
        )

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
