"""Shared Rich renderables for the TUI and the classic CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from bioa import __version__
from bioa.data.selection import selection_display_parts
from bioa.services import shorten_path
from bioa.ui.terminal_image import image_renderable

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

# stage -> (category label, symbol) used by live progress traces.
_STAGE_META: dict[str, tuple[str, str]] = {
    "session": ("载入", "◦"),
    "understand": ("思考", "✻"),
    "llm": ("思考", "◈"),
    "discover": ("调度", "▸"),
    "plan": ("调度", "◇"),
    "workflow": ("调度", "⇄"),
    "prepare": ("执行", "⚙"),
    "execute": ("执行", "▶"),
    "qc": ("质控", "◎"),
    "run": ("执行", "▶"),
    "r": ("执行", "R"),
    "validate": ("校验", "✓"),
    "result": ("整理", "✔"),
    "interpret": ("整理", "✦"),
    "rerender": ("整理", "◌"),
    "report": ("整理", "▤"),
}


def stage_meta(stage: str | None) -> tuple[str, str]:
    """Return the human category and symbol for a progress stage."""
    if stage and stage in _STAGE_META:
        return _STAGE_META[stage]
    return ("过程", "•")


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
    data_root = project.get("data_root")
    lines = Text()
    if project.get("blank"):
        lines.append("BioA", style=f"bold {ACCENT}")
        lines.append(f"  v{__version__}", style=MUTED)
        lines.append("   ·   terminal agent\n", style=MUTED)
        lines.append("描述你的分析需求开始分析；默认工作目录为启动时的当前目录。\n", style=SUBTLE)
        if data_root:
            lines.append("工作目录  ", style=MUTED)
            lines.append(shorten_path(data_root, 60), style=SUBTLE)
            lines.append("\n", style=SUBTLE)
        lines.append("/cd <目录>", style=ACCENT)
        lines.append(" 切换，或新建并进入某个目录", style=SUBTLE)
        lines.append("  ·  ", style=MUTED)
        lines.append("/help", style=ACCENT)
        lines.append(" 查看命令", style=SUBTLE)
        return Panel(
            lines,
            title=brand_text(),
            title_align="left",
            border_style=ACCENT,
            padding=(0, 1),
            expand=True,
        )
    lines.append("BioA", style=f"bold {ACCENT}")
    lines.append(f"  v{__version__}", style=MUTED)
    lines.append("   ·   项目 ", style=MUTED)
    lines.append(f"{project.get('name', '?')}", style=f"bold {ACCENT_SOFT}")
    if data_root:
        lines.append("   ·   ", style=MUTED)
        lines.append(shorten_path(data_root, 56), style=SUBTLE)
    lines.append("\n")
    lines.append("输入需求开始分析，或输入 ", style=SUBTLE)
    lines.append("/help", style=ACCENT)
    lines.append(" 查看命令；", style=SUBTLE)
    lines.append("/files", style=ACCENT)
    lines.append("、", style=SUBTLE)
    lines.append("/artifacts", style=ACCENT)
    lines.append("、", style=SUBTLE)
    lines.append("/context", style=ACCENT)
    lines.append(" 按需查看项目信息。", style=SUBTLE)
    return Panel(
        lines,
        title=brand_text(),
        title_align="left",
        border_style=ACCENT,
        padding=(0, 1),
        expand=True,
    )

def terminal_capabilities_panel(
    caps: Any,
    *,
    color_mode: str,
    clipboard_info: dict[str, Any],
    image_protocol_override: str = "",
) -> Panel:
    """User-readable terminal/image/clipboard diagnostics for /terminal."""
    lines = Text()
    lines.append("终端", style=f"bold {ACCENT_SOFT}")
    lines.append("  ")
    lines.append(str(getattr(caps, "terminal_program", None) or "未知"), style=TEXT)
    if getattr(caps, "is_ssh", False):
        lines.append("  ·  SSH", style=INFO)
    if getattr(caps, "is_tmux", False):
        lines.append("  ·  tmux/screen", style=WARNING)
    lines.append("\n\n")

    lines.append("图片协议", style=f"bold {ACCENT_SOFT}")
    lines.append("  ")
    protocol = getattr(caps, "selected_image_protocol", "halfblock")
    lines.append(protocol, style=f"bold {SUCCESS if protocol != 'halfblock' else SUBTLE}")
    lines.append(
        f"  ·  来源: {getattr(caps, 'detection_source', 'fallback')}",
        style=SUBTLE,
    )
    if image_protocol_override:
        lines.append(f"  ·  覆盖: {image_protocol_override}", style=SUBTLE)
    lines.append(
        f"\n  kitty={bool(getattr(caps, 'supports_kitty', False))} "
        f"sixel={bool(getattr(caps, 'supports_sixel', False))} "
        f"iterm2={bool(getattr(caps, 'supports_iterm2', False))}",
        style=MUTED,
    )
    note = getattr(caps, "note", None)
    if note:
        lines.append(f"\n  说明: {note}", style=WARNING)
    lines.append(f"\n  图片色彩模式: {color_mode}", style=MUTED)
    lines.append("\n  对话内图片: 半块预览（worker 线程渲染并缓存）", style=MUTED)
    lines.append("；/view 优先使用原生原图查看器", style=MUTED)
    lines.append("\n\n")

    lines.append("剪贴板", style=f"bold {ACCENT_SOFT}")
    lines.append("  ")
    if clipboard_info.get("osc52_disabled"):
        lines.append("OSC 52 已禁用（BIOA_OSC52=0）", style=WARNING)
    elif clipboard_info.get("osc52_likely"):
        lines.append("OSC 52 终端已知支持", style=SUCCESS)
    else:
        lines.append("OSC 52 支持未确认（仅发送序列，不保证写入）", style=WARNING)
    commands = clipboard_info.get("write_commands") or []
    if commands:
        lines.append("\n  本地 helper: " + ", ".join(commands), style=MUTED)
    else:
        lines.append("\n  本地 helper: 未检测到（使用 OSC 52 / 应用内剪贴板 / 终端原生选择）", style=MUTED)
    lines.append(
        "\n  复制: 拖选自动复制 · Ctrl+Shift+C / Ctrl+Insert · /copy · Shift+拖动为终端原生选择",
        style=MUTED,
    )
    return Panel(
        lines,
        title=Text("终端能力诊断", style=f"bold {ACCENT}"),
        border_style=BORDER,
        title_align="left",
        padding=(0, 1),
    )


def help_renderable() -> Group:
    commands = [
        ("/help", "显示帮助与快捷键"),
        ("/cd <目录>", "切换工作目录（目录不存在时自动创建；无需命名项目）"),
        ("/output [<目录>|default]", "设置/查看统一的分析结果输出目录（所有技能写入同一目录）"),
        ("/jobs [cancel <id>|all]", "查看后台子代理（Subagent）任务进度，或取消正在运行的任务"),
        ("/new <名称> [数据目录]", "新建并切换项目（数据目录不存在时自动创建）"),
        ("/use <名称|ID>", "切换或恢复已有项目"),
        ("/projects", "列出全部项目"),
        ("/delete <名称|ID> [--yes] [--purge-results]", "删除项目及 BioA 记录（需 --yes 确认）"),
        ("/reset [名称|ID] [--yes] [--purge-results]", "清空项目历史/上下文/任务/产物记录（保留项目）"),
        ("/files", "列出当前项目的数据文件"),
        ("/skills [名称]", "查看技能库列表，或某个技能的数据准备要求与启动/使用指南"),
        ("/context", "查看已确认的上下文记忆"),
        ("/artifacts", "列出分析产物"),
        ("/tasks", "列出任务记录"),
        ("/attach <key>=<path>", "为下一条消息附加输入文件（如 counts=/x.csv）"),
        ("/clear-attach", "清空待发送附件"),
        ("/view [路径|文件名|halfblock|ascii]", "全屏查看分析图片（Kitty/iTerm2/Sixel 原图优先，支持半块/ASCII 回退）"),
        ("/viz [history|list|restore [版本|previous]|export [svg|png|pdf|tiff]]", "查看/恢复/导出当前可视化图表"),
        ("/terminal", "显示终端能力诊断（图片协议/来源、色彩模式、剪贴板 helper、tmux/SSH）"),
        ("/confirm", "确认并执行待确认的方案"),
        ("/cancel", "取消待确认的方案"),
        ("/status", "显示项目、模型与运行状态"),
        ("/sidebar", "展开 / 收起项目侧栏"),
        ("/report", "生成 NSFChelp 风格的专业 HTML 分析报告（支持图表与专家解读）"),
        ("/copy [all|last|raw|序号]", "复制全部对话历史、最后一条回复（渲染后纯文本）、raw 原始 Markdown 或指定序号消息到剪贴板"),
        ("/select", "切换终端原生鼠标选择模式（拖选后用终端快捷键复制到其他窗口；兼容 F2）"),
        ("/shell", "切换到 shell 原生滚动模式（使用终端自带滚动条/回滚；别名 /classic、/native）"),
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
        ("右键 / Ctrl+V / Shift+Insert", "粘贴系统剪贴板内容到输入框（对话区右键复制选区）"),
        ("!<shell 命令>", "直接在当前工作目录执行 shell 命令并显示输出（如 !ls -la）"),
        ("↑ / ↓", "回溯上一条 / 下一条历史输入（类似 bash）"),
        ("鼠标滚轮 / 滚动条", "滚动对话时间线（右侧滚动条可点击或拖动；PgUp/PgDn 为隐藏备选）"),
        ("Tab", "补全当前斜杠命令"),
        ("确认 / y", "待确认方案时发送即执行（作为后台子代理运行，可继续交互）"),
        ("Ctrl+B", "展开 / 收起项目侧栏"),
        ("Ctrl+L", "清空对话显示"),
        ("Ctrl+C", "保留中断语义：清空输入 / 中断当前任务 / 输入为空时连续两次退出"),
        ("Ctrl+Shift+C / Ctrl+Insert / Cmd+C", "复制当前选中的对话或输入内容"),
        ("鼠标拖选", "松开鼠标即自动复制到剪贴板；右键可再次复制选区；按住 Shift 拖动使用终端原生选择"),
        ("F2 / Ctrl+Shift+S", "兼容键：切换终端原生选择模式（推荐使用 Shift+拖动 或 /select）"),
        ("/copy [all|last|raw|序号]", "复制全部对话历史、最后一条回复（渲染后纯文本）、raw 原始 Markdown 或指定序号消息到剪贴板"),
        ("/select", "终端原生选择模式（释放鼠标捕获后拖选，用终端快捷键复制；再次输入 /select 恢复）"),
        ("/view [路径|ascii]", "全屏查看图片：原图协议优先；无图形协议时在 TUI 内打开半块/ASCII 预览"),
        ("Ctrl+J / 多行输入", "输入框自动随多行内容增高（最高 10 行），不再挤压成单行"),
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
            "提示：分析进行中仍可输入需求或补充要求（自动排队，当前步骤完成后处理）；"
            "参数齐全后生成待确认方案，确认后以后台子代理（Subagent）运行 R 脚本，"
            "可在活动轨迹卡片中查看思考/调度/脚本执行进度（/jobs 查看全部任务）。",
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


def _append_multi_plan_header(rows: Text, meta: dict[str, Any]) -> None:
    order = meta.get("order") or []
    mode = meta.get("mode")
    if not order:
        return
    rows.append("计划模式  ", style=MUTED)
    rows.append(
        "Subagent 并行（无依赖，确认后同时启动）"
        if mode == "parallel"
        else "顺序执行（有依赖，每步启动前确认）",
        style=f"bold {WARNING if mode != 'parallel' else INFO}",
    )
    rows.append("\n")
    rows.append("步骤  ", style=MUTED)
    rows.append(" → ".join(str(s) for s in order) + "\n", style=SUBTLE)
    if mode == "sequential":
        idx = int(meta.get("current_index") or 0) + 1
        rows.append("当前进度  ", style=MUTED)
        rows.append(f"第 {idx}/{len(order)} 步：{order[idx - 1] if idx <= len(order) else '?'}\n", style=SUBTLE)


def proposal_renderable(proposal: dict[str, Any]) -> Group:
    rows = Text()
    meta = proposal.get("multi_analysis")
    meta = meta if isinstance(meta, dict) else {}
    nested_steps = proposal.get("steps") if isinstance(proposal.get("steps"), list) else []
    if meta.get("mode") == "parallel" and nested_steps and not proposal.get("inputs"):
        rows.append("技能  ", style=MUTED)
        rows.append("多技能并行分析（Subagent）", style=f"bold {ACCENT_SOFT}")
        rows.append("\n")
        _append_multi_plan_header(rows, meta)
        for idx, step in enumerate(nested_steps, start=1):
            step_prop = step.get("proposal") if isinstance(step, dict) else None
            if not isinstance(step_prop, dict):
                continue
            rows.append(f"子代理 {idx}: {step.get('skill', '?')}\n", style=f"bold {TEXT}")
            inputs = step_prop.get("inputs") or {}
            if inputs:
                for key, value in inputs.items():
                    rows.append(f"  {key}  ", style=f"bold {TEXT}")
                    rows.append(f"{value}\n", style=SUBTLE)
            params = step_prop.get("params") or {}
            if params:
                for key, value in params.items():
                    rows.append(f"  参数 {key}  ", style=f"bold {SUBTLE}")
                    rows.append(f"{value}\n", style=SUBTLE)
            for warning in step_prop.get("warnings") or []:
                rows.append(f"  ⚠ {warning}\n", style=WARNING)
        return Group(rows)

    skill = proposal.get("skill", "?")
    rows.append("技能  ", style=MUTED)
    rows.append(skill, style=f"bold {ACCENT_SOFT}")
    rows.append("\n")
    if meta:
        _append_multi_plan_header(rows, meta)

    rows.append("输入\n", style=f"bold {SUBTLE}")
    inputs = proposal.get("inputs") or {}
    if inputs:
        for key, value in inputs.items():
            rows.append(f"  {key}  ", style=f"bold {TEXT}")
            rows.append(f"{value}\n", style=SUBTLE)
    else:
        rows.append("  （无）\n", style=MUTED)

    sel = proposal.get("sample_selection")
    if isinstance(sel, dict):
        sel_parts = selection_display_parts(sel)
        if sel_parts:
            rows.append("样本筛选  ", style=f"bold {SUBTLE}")
            rows.append("；".join(sel_parts) + "\n", style=SUBTLE)
            rows.append(
                "  预处理：先由 BioA 生成筛选副本，再交给认证技能分析（原文件只读）\n",
                style=MUTED,
            )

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
    warnings = proposal.get("warnings") or []
    if warnings:
        rows.append("风险提示\n", style=f"bold {WARNING}")
        for warning in warnings:
            rows.append(f"  ⚠ {warning}\n", style=WARNING)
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


def jobs_renderable(jobs: list[Any]) -> RenderableType:
    if not jobs:
        return _empty("（当前没有后台任务）")
    table = Table(show_header=True, box=None, padding=(0, 2), expand=True)
    table.add_column("任务", style=MUTED, no_wrap=True)
    table.add_column("状态", style=TEXT, no_wrap=True)
    table.add_column("技能", style=f"bold {ACCENT_SOFT}", no_wrap=True)
    table.add_column("进度", style=SUBTLE, overflow="fold")
    table.add_column("耗时", style=MUTED, no_wrap=True)
    status_colors = {
        "running": ACCENT,
        "cancelling": WARNING,
        "completed": SUCCESS,
        "failed": ERROR,
        "cancelled": WARNING,
    }
    status_labels = {
        "running": "运行中",
        "cancelling": "取消中",
        "completed": "已完成",
        "failed": "失败",
        "cancelled": "已取消",
    }
    for job in jobs:
        status = str(getattr(job, "status", ""))
        color = status_colors.get(status, SUBTLE)
        progress = (
            getattr(job, "current_message", None)
            or getattr(job, "label", None)
            or "-"
        )
        detail = getattr(job, "detail", None)
        if detail:
            progress = f"{progress} · {detail}"
        elapsed = getattr(job, "elapsed_s", lambda: 0.0)()
        table.add_row(
            str(getattr(job, "job_id", ""))[:12],
            f"[{color}]{status_labels.get(status, status)}[/{color}]",
            str(getattr(job, "skill", None) or "-"),
            str(progress)[:80],
            f"{float(elapsed or 0):.1f}s",
        )
    return table


def status_summary(
    project: dict[str, Any],
    view: dict[str, Any],
    settings,
    *,
    jobs: list[Any] | None = None,
) -> Group:
    pending = view.get("pending")
    rows = Text()
    if project.get("blank"):
        rows.append("会话  ", style=MUTED)
        rows.append("空白会话（自动保存，无需绑定项目）\n", style=f"bold {ACCENT_SOFT}")
    else:
        rows.append("项目  ", style=MUTED)
        rows.append(f"{project.get('name')}  ({project.get('id')})\n", style=f"bold {ACCENT_SOFT}")
    rows.append("数据  ", style=MUTED)
    rows.append(f"{project.get('data_root') or '（未设置）'}\n", style=SUBTLE)
    rows.append("输出  ", style=MUTED)
    output_dir = (
        project.get("output_dir")
        or view.get("output_dir")
        or "（未设置）"
    )
    rows.append(f"{output_dir}\n", style=SUBTLE)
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
    usage = view.get("token_usage") if isinstance(view, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    usage_total = int(usage.get("total_tokens") or 0)
    rows.append("Token  ", style=MUTED)
    if usage_total or usage.get("prompt_tokens") or usage.get("completion_tokens"):
        rows.append(
            f"累计 {usage_total:,}（输入 {int(usage.get('prompt_tokens') or 0):,} · "
            f"输出 {int(usage.get('completion_tokens') or 0):,} · "
            f"调用 {int(usage.get('calls') or 0)} 次）\n",
            style=SUBTLE,
        )
    else:
        rows.append("暂无消耗\n", style=SUBTLE)
    rows.append("待确认 ", style=MUTED)
    if pending:
        rows.append(f"技能 {pending.get('skill')} (任务 {str(pending.get('task_id'))[:8]})\n", style=WARNING)
    else:
        rows.append("无\n", style=SUBTLE)
    active_jobs = [j for j in (jobs or []) if getattr(j, "active", False)]
    rows.append("后台任务 ", style=MUTED)
    if active_jobs:
        rows.append(f"{len(active_jobs)} 个运行中\n", style=f"bold {ACCENT_SOFT}")
        for job in active_jobs[:5]:
            stage = (
                getattr(job, "current_message", None)
                or getattr(job, "label", None)
                or "分析"
            )
            rows.append(
                f"  {getattr(job, 'job_id', '')}  "
                f"{getattr(job, 'skill', None) or '-'}  {stage}\n",
                style=SUBTLE,
            )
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

    panels = [
        section("项目", head),
        section("数据文件", files_body, len(files)),
        section("产物", art_body, len(artifacts)),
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
    usage = turn.get("usage")
    if isinstance(usage, dict):
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or 0) or prompt + completion
        if prompt or completion or total:
            if prompt or completion:
                bits.append(f"tokens ↑{prompt} ↓{completion}")
            else:
                bits.append(f"tokens {total}")
    t.append("  ·  ".join(bits), style=MUTED)
    return t


def cleanup_preview_renderable(
    preview,
    *,
    action: str = "delete",
    purge_results: bool = False,
) -> Text:
    """Preview what a project delete/reset operation will affect."""
    delete_mode = action == "delete"
    t = Text()
    headline = "删除项目" if delete_mode else "重置项目（保留项目与数据目录）"
    t.append(f"{headline}\n", style=f"bold {ACCENT_SOFT}")
    t.append("项目  ", style=MUTED)
    t.append(f"{preview.name}  ({preview.project_id})\n", style=f"bold {TEXT}")
    t.append("数据  ", style=MUTED)
    t.append(f"{preview.data_root or '（未设置）'}\n", style=SUBTLE)
    t.append("将清理的 BioA 记录\n", style=f"bold {SUBTLE}")
    t.append(
        f"  · 对话消息 {preview.messages} 条 · 任务 {preview.tasks} 个 · "
        f"产物记录 {preview.artifacts} 条 · 上下文 {preview.contexts} 条 · "
        f"文件索引 {preview.project_files} 条\n",
        style=SUBTLE,
    )
    if preview.pending:
        t.append("  · 待确认方案：有（一并清除）\n", style=WARNING)
    t.append("应用侧文件\n", style=f"bold {SUBTLE}")
    if preview.input_history_path:
        state = "存在" if preview.input_history_exists else "不存在"
        t.append(f"  · 输入历史：{preview.input_history_path}（{state}）\n", style=SUBTLE)
    if preview.workspace_path:
        state = "存在" if preview.workspace_exists else "不存在"
        t.append(f"  · 运行工作区：{preview.workspace_path}（{state}）\n", style=SUBTLE)
    if preview.results_path:
        if purge_results:
            t.append(
                f"  · 结果目录将被删除：{preview.results_path}\n",
                style=WARNING,
            )
        elif preview.results_exists:
            t.append(
                f"  · 结果目录默认保留：{preview.results_path}"
                "（加 --purge-results 可同时删除）\n",
                style=SUBTLE,
            )
    t.append(
        "原始数据目录不会被删除；仅 BioA 数据库记录与应用侧缓存/历史文件受影响。\n",
        style=MUTED,
    )
    return t


def cleanup_result_text(result) -> Text:
    """Human-readable summary after a project delete/reset."""
    t = Text()
    verb = "已删除项目" if result.action == "delete" else "已重置项目"
    t.append(
        f"{verb}：{result.project_name} ({result.project_id})\n",
        style=f"bold {SUCCESS}",
    )
    t.append(
        f"清理记录：消息 {result.removed_messages} 条 · 任务 {result.removed_tasks} 个 · "
        f"产物 {result.removed_artifacts} 条 · 上下文 {result.removed_contexts} 条 · "
        f"文件索引 {result.removed_files} 条\n",
        style=SUBTLE,
    )
    if result.removed_paths:
        t.append("已删除应用侧文件：\n", style=SUBTLE)
        for path in result.removed_paths:
            t.append(f"  · {path}\n", style=MUTED)
    if result.removed_results_dir:
        t.append(f"已删除结果目录：{result.removed_results_dir}\n", style=WARNING)
    elif result.preserved_results_dir:
        t.append(
            f"已保留结果目录：{result.preserved_results_dir}"
            "（加 --purge-results 可同时删除）\n",
            style=SUBTLE,
        )
    if result.data_root:
        t.append(f"数据目录保持不变：{result.data_root}\n", style=MUTED)
    for warning in result.warnings:
        t.append(f"⚠ {warning}\n", style=WARNING)
    return t
