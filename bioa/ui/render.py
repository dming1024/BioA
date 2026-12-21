"""Shared Rich renderables for the TUI and the classic CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from bioa import __version__
from bioa.services import shorten_path

ACCENT = "#D97757"
ACCENT_SOFT = "#F0B49E"
MUTED = "#8F8D88"
SUBTLE = "#B5B2AC"
SUCCESS = "#7FB069"
ERROR = "#E06C75"
WARNING = "#E5B567"
INFO = "#7AA2F7"
TEXT = "#E8E6E3"
SURFACE = "#1F1E1D"
BORDER = "#3A3937"


def brand_text() -> Text:
    t = Text()
    t.append("✻ ", style=f"bold {ACCENT}")
    t.append("BioA", style=f"bold {ACCENT_SOFT}")
    return t


def format_size(size: int | None) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _empty(message: str) -> Text:
    return Text(message, style=f"italic {MUTED}")


def welcome_panel(project: dict[str, Any], view: dict[str, Any]) -> Panel:
    llm = view.get("llm", {})
    model = llm.get("model", "规则模式")
    enabled = bool(llm.get("enabled"))
    data_root = project.get("data_root") or "未设置（可在对话中告诉我数据目录）"
    files = view.get("files", [])
    artifacts = view.get("artifacts", [])

    lines = Text()
    lines.append("Bioinformatics Analysis Agent", style=f"bold {TEXT}")
    lines.append(f"  v{__version__}\n", style=MUTED)
    lines.append("\n")
    lines.append("  项目  ", style=MUTED)
    lines.append(f"{project.get('name', '?')}", style=f"bold {ACCENT_SOFT}")
    lines.append(f"  ({project.get('id', '')[:8]})", style=MUTED)
    if files or artifacts:
        lines.append(
            f"   ·   {len(files)} 个数据文件  ·   {len(artifacts)} 个产物",
            style=MUTED,
        )
    lines.append("\n")
    lines.append("  数据  ", style=MUTED)
    lines.append(shorten_path(data_root, 64), style=SUBTLE)
    lines.append("\n")
    lines.append("  模型  ", style=MUTED)
    lines.append(f"● {model}", style=f"bold {SUCCESS if enabled else WARNING}")
    if not enabled:
        lines.append("  （未配置 LLM，使用确定性规则）", style=MUTED)
    lines.append("\n\n")

    if view.get("files") or view.get("tasks") or view.get("context"):
        lines.append("  继续上次的分析，或直接输入新的需求。\n", style=SUBTLE)
    else:
        lines.append("  第一次使用？试试这样开始：\n", style=SUBTLE)
    lines.append("  ❯ ", style=ACCENT)
    lines.append("分析 /path/to/data 里的数据，比较 treated 和 control 做差异分析\n", style=TEXT)
    lines.append("  ❯ ", style=ACCENT)
    lines.append("查看数据文件并做质控探索\n", style=TEXT)
    lines.append("  ❯ ", style=ACCENT)
    lines.append("/help", style=TEXT)
    lines.append(" 查看全部命令与快捷键\n", style=MUTED)

    return Panel(
        lines,
        title=brand_text(),
        title_align="left",
        border_style=ACCENT,
        padding=(0, 1),
        expand=True,
    )


def help_renderable() -> Group:
    commands = [
        ("/help", "显示帮助与快捷键"),
        ("/new <名称> [数据目录]", "新建并切换项目"),
        ("/use <名称|ID>", "切换或恢复已有项目"),
        ("/projects", "列出全部项目"),
        ("/files", "列出当前项目的数据文件"),
        ("/context", "查看已确认的上下文记忆"),
        ("/artifacts", "列出分析产物"),
        ("/tasks", "列出任务记录"),
        ("/attach <key>=<path>", "为下一条消息附加输入文件（如 counts=/x.csv）"),
        ("/clear-attach", "清空待发送附件"),
        ("/confirm", "确认并执行待确认的方案"),
        ("/cancel", "取消待确认的方案"),
        ("/status", "显示项目、模型与运行状态"),
        ("/sidebar", "展开 / 收起项目侧栏"),
        ("/clear", "清空当前屏幕显示（不删除项目历史）"),
        ("/exit, /quit", "退出 BioA"),
    ]
    cmd_table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    cmd_table.add_column("命令", style=f"bold {ACCENT_SOFT}", no_wrap=True)
    cmd_table.add_column("说明", style=TEXT)
    for name, desc in commands:
        cmd_table.add_row(name, desc)

    keys = [
        ("Enter", "发送消息；斜杠菜单打开时补全命令"),
        ("Ctrl+J / Alt+Enter", "输入框内换行"),
        ("Tab", "补全当前斜杠命令"),
        ("确认 / y", "待确认方案时发送即执行（也可点击按钮或 /confirm）"),
        ("Ctrl+B", "展开 / 收起项目侧栏"),
        ("Ctrl+L", "清空对话显示"),
        ("Ctrl+C", "清空输入；连续两次退出"),
        ("Ctrl+D", "退出"),
    ]
    key_table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    key_table.add_column("快捷键", style=f"bold {INFO}", no_wrap=True)
    key_table.add_column("作用", style=TEXT)
    for name, desc in keys:
        key_table.add_row(name, desc)

    return Group(
        Panel(cmd_table, title="[bold]斜杠命令[/bold]", border_style=BORDER, title_align="left"),
        Panel(key_table, title="[bold]快捷键[/bold]", border_style=BORDER, title_align="left"),
        Text(
            "提示：直接回答追问即可；参数齐全后会生成待确认方案，确认后才真正运行 R 脚本。",
            style=MUTED,
        ),
    )


_ADAPT_LABELS = {
    "transpose_table": "转置矩阵",
    "rename_columns": "重命名列",
    "rename_first_column": "重命名首列",
    "select_columns": "选择列",
    "reorder_columns": "调整列顺序",
    "drop_blank_rows": "丢弃空行",
    "trim_values": "清理空白",
    "rename_column_values": "标准化列值",
    "filter_rows": "过滤行",
    "dedupe_first_column_sum": "合并重复基因",
    "melt_group_indicator": "宽表转长表",
    "transcode_text": "转码 UTF-8",
}


def proposal_renderable(proposal: dict[str, Any]) -> Group:
    skill = proposal.get("skill", "?")
    rows = Text()
    rows.append("技能  ", style=MUTED)
    rows.append(skill, style=f"bold {ACCENT_SOFT}")
    rows.append("\n")

    rows.append("输入\n", style=f"bold {SUBTLE}")
    inputs = proposal.get("inputs") or {}
    if inputs:
        for key, value in inputs.items():
            rows.append(f"  {key}  ", style=f"bold {TEXT}")
            rows.append(f"{value}\n", style=SUBTLE)
    else:
        rows.append("  （无）\n", style=MUTED)

    rows.append("参数\n", style=f"bold {SUBTLE}")
    params = proposal.get("params") or {}
    if params:
        for key, value in params.items():
            rows.append(f"  {key}  ", style=f"bold {TEXT}")
            rows.append(f"{value}\n", style=SUBTLE)
    else:
        rows.append("  （全部使用默认值）\n", style=MUTED)

    defaults = proposal.get("defaults_applied") or []
    if defaults:
        default_values = proposal.get("defaults") or {}
        rendered = [
            f"{name}={default_values[name]}" if name in default_values else str(name)
            for name in defaults
        ]
        rows.append("默认项  ", style=MUTED)
        rows.append("、".join(rendered) + "\n", style=SUBTLE)

    gc = proposal.get("group_candidates") or {}
    gc_fields = gc.get("fields") or []
    if gc_fields:
        rows.append("可选分组字段  ", style=f"bold {SUBTLE}")
        rows.append(f"（来自 {gc.get('source') or '样本注释表'}）\n", style=MUTED)
        for field in gc_fields:
            values = field.get("values") or {}
            shown = "、".join(
                f"{name} {count}" for name, count in list(values.items())[:10]
            )
            mark = "（当前使用）" if field.get("field") == gc.get("selected_field") else ""
            rows.append(f"  {field.get('field')}{mark}  ", style=f"bold {TEXT}")
            rows.append(f"{shown}\n", style=SUBTLE)
        rows.append(
            "  如需更换分组字段，直接说明字段名（例如“用 sex 分组”）。\n",
            style=MUTED,
        )

    adaptation = proposal.get("adaptation") or []
    if adaptation:
        rows.append("输入适配（原文件只读，将使用规范化副本）\n", style=f"bold {WARNING}")
        seen_details: set[str] = set()
        for rec in adaptation:
            ops = rec.get("ops") or []
            labels = "、".join(
                _ADAPT_LABELS.get(str(op.get("op", "")), str(op.get("op", "")))
                for op in ops
            )
            source = Path(str(rec.get("source", ""))).name
            output = Path(str(rec.get("output", ""))).name
            rows.append(
                f"  {rec.get('input', '?')}: {source} → {output}（{labels}）\n",
                style=SUBTLE,
            )
            for detail in rec.get("details") or []:
                if detail and detail not in seen_details:
                    rows.append(f"    · {detail}\n", style=SUBTLE)
                    seen_details.add(detail)
    return Group(rows)


def artifact_table(artifacts: Iterable[dict[str, Any]]) -> RenderableType:
    items = list(artifacts)
    if not items:
        return _empty("（尚无产物）")
    table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    table.add_column("类型", style=MUTED, no_wrap=True)
    table.add_column("产物", style=f"bold {ACCENT_SOFT}", no_wrap=True)
    table.add_column("路径", style=SUBTLE, overflow="fold")
    table.add_column("大小", style=MUTED, no_wrap=True, justify="right")
    for item in items:
        table.add_row(
            str(item.get("kind", "?")),
            str(item.get("artifact", "?")),
            str(item.get("path", "")),
            format_size(item.get("size_bytes")),
        )
    return table


def files_renderable(view: dict[str, Any]) -> RenderableType:
    files = view.get("files", [])
    if not view.get("project", {}).get("data_root"):
        return _empty("尚未设置数据目录。可直接发送目录路径，或使用 /new <名称> <目录>。")
    if not files:
        return _empty("目录中未发现支持的数据文件（.csv/.tsv/.txt/.gmt/.rds/.h5ad/.xlsx）。")
    table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    table.add_column("角色", style=f"bold {INFO}", no_wrap=True)
    table.add_column("文件", style=TEXT, overflow="fold")
    table.add_column("大小", style=MUTED, no_wrap=True, justify="right")
    for item in files:
        name = item.get("name") or Path(str(item.get("path", ""))).name
        cols = ",".join(str(c) for c in (item.get("columns") or [])[:5])
        label = f"{name}\n[dim]{cols}[/dim]" if cols else name
        table.add_row(str(item.get("role") or "?"), label, format_size(item.get("size_bytes")))
    return table


def context_renderable(view: dict[str, Any]) -> RenderableType:
    rows = view.get("context", [])
    if not rows:
        return _empty("（尚无上下文记忆；确认数据目录和参数后会自动记录）")
    table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    table.add_column("字段", style=f"bold {ACCENT_SOFT}", no_wrap=True)
    table.add_column("值", style=TEXT, overflow="fold")
    table.add_column("状态", style=MUTED, no_wrap=True)
    table.add_column("来源", style=MUTED, no_wrap=True)
    for row in rows:
        value = row.get("value")
        text = str(value)
        if len(text) > 120:
            text = text[:117] + "…"
        table.add_row(
            str(row.get("key")),
            text,
            str(row.get("status")),
            str(row.get("source") or ""),
        )
    return table


def tasks_renderable(view: dict[str, Any]) -> RenderableType:
    rows = view.get("tasks", [])
    if not rows:
        return _empty("（尚无任务）")
    table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    table.add_column("任务", style=MUTED, no_wrap=True)
    table.add_column("状态", style=TEXT, no_wrap=True)
    table.add_column("技能", style=f"bold {ACCENT_SOFT}", no_wrap=True)
    table.add_column("标题", style=SUBTLE, overflow="fold")
    for row in rows:
        state = str(row.get("state"))
        color = SUCCESS if state == "completed" else ERROR if state == "failed" else WARNING
        table.add_row(
            str(row.get("id", ""))[:8],
            f"[{color}]{state}[/{color}]",
            str(row.get("skill") or "-"),
            str(row.get("title") or ""),
        )
    return table


def projects_renderable(projects: list[Any], current_id: str | None) -> RenderableType:
    if not projects:
        return _empty("（尚无项目）")
    table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    table.add_column("", width=1)
    table.add_column("项目", style=f"bold {ACCENT_SOFT}", no_wrap=True)
    table.add_column("ID", style=MUTED, no_wrap=True)
    table.add_column("数据目录", style=SUBTLE, overflow="fold")
    for p in projects:
        mark = "●" if p.id == current_id else " "
        table.add_row(mark, p.name, p.id[:8], p.data_root or "（未设置）")
    return table


def status_summary(project: dict[str, Any], view: dict[str, Any], settings) -> Group:
    pending = view.get("pending")
    rows = Text()
    rows.append("项目  ", style=MUTED)
    rows.append(f"{project.get('name')}  ({project.get('id')})\n", style=f"bold {ACCENT_SOFT}")
    rows.append("数据  ", style=MUTED)
    rows.append(f"{project.get('data_root') or '（未设置）'}\n", style=SUBTLE)
    rows.append("模型  ", style=MUTED)
    rows.append(
        f"{settings.model_label} ({settings.llm_provider})\n",
        style=SUCCESS if settings.llm_enabled else WARNING,
    )
    rows.append("统计  ", style=MUTED)
    rows.append(
        f"{len(view.get('files', []))} 个文件 · {len(view.get('context', []))} 条上下文 · "
        f"{len(view.get('artifacts', []))} 个产物 · {len(view.get('tasks', []))} 个任务\n",
        style=SUBTLE,
    )
    rows.append("待确认 ", style=MUTED)
    if pending:
        rows.append(f"技能 {pending.get('skill')} (任务 {str(pending.get('task_id'))[:8]})\n", style=WARNING)
    else:
        rows.append("无\n", style=SUBTLE)
    rows.append("数据目录  ", style=MUTED)
    rows.append(f"{settings.data_dir}\n", style=SUBTLE)
    rows.append("技能目录  ", style=MUTED)
    rows.append(f"{settings.skills_dir}\n", style=SUBTLE)
    return Group(Panel(rows, title="[bold]运行状态[/bold]", border_style=BORDER, title_align="left"))


def sidebar_renderable(view: dict[str, Any]) -> Group:
    project = view.get("project", {})
    llm = view.get("llm", {})
    head = Text()
    head.append(f"{project.get('name', '?')}\n", style=f"bold {ACCENT_SOFT}")
    head.append(
        f"{shorten_path(project.get('data_root'), 30)}\n",
        style=MUTED,
    )
    head.append(
        f"● {llm.get('model', '规则模式')}\n",
        style=SUCCESS if llm.get("enabled") else WARNING,
    )
    pending = view.get("pending")
    if pending:
        head.append("◐ 有待确认方案\n", style=WARNING)

    def section(title: str, body: RenderableType, count: int | None = None) -> Panel:
        suffix = f" ({count})" if count is not None else ""
        return Panel(body, title=f"[bold]{title}{suffix}[/bold]", border_style=BORDER, title_align="left", padding=(0, 1))

    files_body: RenderableType
    files = view.get("files", [])
    if files:
        lines = Text()
        for item in files[:8]:
            role = item.get("role") or "?"
            name = item.get("name") or Path(str(item.get("path", ""))).name
            lines.append(f"[{role}] ", style=INFO)
            lines.append(f"{name}\n", style=TEXT)
        if len(files) > 8:
            lines.append(f"… 另有 {len(files) - 8} 个\n", style=MUTED)
        files_body = lines
    else:
        files_body = _empty("未发现数据文件" if project.get("data_root") else "未设置数据目录")

    artifacts = view.get("artifacts", [])
    if artifacts:
        art = Text()
        for item in artifacts[-8:]:
            art.append(f"{item.get('artifact', '?')} ", style=f"bold {ACCENT_SOFT}")
            art.append(f"{item.get('kind', '')}\n", style=MUTED)
        if len(artifacts) > 8:
            art.append(f"… 另有 {len(artifacts) - 8} 个\n", style=MUTED)
        art_body: RenderableType = art
    else:
        art_body = _empty("尚无产物")

    ctx = view.get("context", [])
    if ctx:
        c = Text()
        for row in ctx[:6]:
            c.append(f"{row.get('key')}", style=TEXT)
            c.append(" = ", style=MUTED)
            val = str(row.get("value"))
            c.append((val[:18] + "…" if len(val) > 18 else val) + "\n", style=SUBTLE)
        if len(ctx) > 6:
            c.append(f"… 另有 {len(ctx) - 6} 条\n", style=MUTED)
        ctx_body: RenderableType = c
    else:
        ctx_body = _empty("尚无上下文")

    panels = [
        section("项目", head),
        section("数据文件", files_body, len(files)),
        section("产物", art_body, len(artifacts)),
        section("上下文", ctx_body, len(ctx)),
    ]
    return Group(*panels)


def meta_line(turn: dict[str, Any]) -> Text:
    """Small muted footer describing skill/task/state for a turn."""
    t = Text()
    bits = []
    if turn.get("skill"):
        bits.append(f"技能 {turn['skill']}")
    if turn.get("task_id"):
        bits.append(f"任务 {str(turn['task_id'])[:8]}")
    if turn.get("state"):
        bits.append(str(turn["state"]))
    if turn.get("execution") is not None and turn.get("execution_ok") is not None:
        bits.append("执行成功" if turn["execution_ok"] else "执行失败")
    t.append("  ·  ".join(bits), style=MUTED)
    return t
