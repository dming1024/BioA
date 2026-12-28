"""Incremental, user-friendly Markdown rendering for live streaming output.

LLM responses stream token-by-token as raw Markdown.  The final transcript is
rendered as Markdown, but while tokens arrive the user should never see raw
syntax such as ``**bold**``, ``# heading`` or backtick fences.  This module
renders Markdown (including incomplete constructs in the middle of a stream)
into a Rich :class:`~rich.text.Text` with styles, so both the Textual TUI and
the classic terminal can show formatted output in place without reflowing.

The renderer is intentionally deterministic and dependency-free (stdlib +
Rich).  It supports the Markdown constructs commonly produced by agents:
headings, paragraphs, emphasis (bold/italic/strikethrough), inline code,
fenced code blocks, lists (ordered/unordered/task), blockquotes, horizontal
rules, links/images and simple pipe tables.
"""

from __future__ import annotations

import re
from typing import Iterable

from rich.text import Text

TEXT = "#E8E6E3"
ACCENT = "#D97757"
ACCENT_SOFT = "#F0B49E"
MUTED = "#8F8D88"
SUBTLE = "#B5B2AC"
INFO = "#7AA2F7"
CODE = "#E5C07B"
CODE_BG = "#1F1E1D"
LINK = "#7AA2F7"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_LIST_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_LIST_OL_RE = re.compile(r"^(\s*)(\d{1,9})[.)]\s+(.*)$")
_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
_HR_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _combine(*styles: str) -> str:
    parts: list[str] = []
    for style in styles:
        if style and style not in parts:
            parts.append(style)
    return " ".join(parts)


def _split_table_row(line: str) -> list[str]:
    raw = line.strip()
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|"):
        raw = raw[:-1]
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", raw)]


def _find_closing(text: str, token: str, start: int) -> int:
    idx = text.find(token, start)
    while idx != -1:
        # Ignore a backslash-escaped delimiter.
        if idx == 0 or text[idx - 1] != "\\":
            return idx
        idx = text.find(token, idx + 1)
    return -1


def _render_inline(
    text: str,
    *,
    base_style: str = TEXT,
    streaming: bool = False,
) -> Text:
    """Render inline Markdown into styled Rich Text (syntax markers removed)."""
    out = Text(style=base_style)
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # Backslash escape of a Markdown punctuation character.
        if ch == "\\" and i + 1 < n and text[i + 1] in r"\`*_{}[]()#+-.!>~|":
            out.append(text[i + 1], style=base_style)
            i += 2
            continue

        # Inline code spans: `code`, ``code`` ...
        if ch == "`":
            ticks = 1
            while i + ticks < n and text[i + ticks] == "`":
                ticks += 1
            marker = "`" * ticks
            close = _find_closing(text, marker, i + ticks)
            if close != -1:
                content = text[i + ticks : close]
                if content:
                    out.append(content, style=_combine(base_style, CODE, f"on {CODE_BG}"))
                i = close + ticks
                continue
            if streaming:
                # Unclosed code span: show the buffered content sans marker.
                content = text[i + ticks :]
                if content:
                    out.append(content, style=_combine(base_style, CODE, f"on {CODE_BG}"))
                i = n
                continue
            out.append(ch, style=base_style)
            i += 1
            continue

        # Images: ![alt](url) -> alt (or a link marker while alt is pending).
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            close_alt = text.find("]", i + 2)
            if close_alt != -1 and close_alt + 1 < n and text[close_alt + 1] == "(":
                close_url = text.find(")", close_alt + 2)
                if close_url != -1:
                    alt = text[i + 2 : close_alt]
                    if alt:
                        out.append(alt, style=_combine(base_style, "italic", LINK))
                    i = close_url + 1
                    continue
            if streaming:
                # Incomplete image syntax: hide the marker, show buffered alt.
                out.append(text[i + 2 :], style=_combine(base_style, "italic", LINK))
                i = n
                continue

        # Links: [label](url) -> label (url) with link styling.
        if ch == "[":
            close_label = text.find("]", i + 1)
            if close_label != -1 and close_label + 1 < n and text[close_label + 1] == "(":
                close_url = text.find(")", close_label + 2)
                if close_url != -1:
                    label = text[i + 1 : close_label]
                    url = text[close_label + 2 : close_url].strip()
                    nested = _render_inline(
                        label,
                        base_style=_combine(base_style, "underline", LINK),
                        streaming=streaming,
                    )
                    out.append_text(nested)
                    if url and url != label:
                        out.append(f" ({url})", style=_combine(base_style, MUTED))
                    i = close_url + 1
                    continue
            if streaming:
                # Incomplete link label: hide the bracket, show buffered label.
                out.append_text(
                    _render_inline(
                        text[i + 1 :],
                        base_style=_combine(base_style, "underline", LINK),
                        streaming=True,
                    )
                )
                i = n
                continue

        # Strong / emphasis / strikethrough markers.
        token: str | None = None
        style_extra: str = ""
        if text.startswith("**", i):
            token, style_extra = "**", "bold"
        elif text.startswith("__", i):
            token, style_extra = "__", "bold"
        elif text.startswith("~~", i):
            token, style_extra = "~~", "strike"
        elif ch in ("*", "_"):
            # Treat a lone marker as emphasis only when it looks like one
            # (not part of an identifier such as snake_case or 2*3).
            prev = text[i - 1] if i > 0 else " "
            nxt = text[i + 1] if i + 1 < n else ""
            looks_like_marker = bool(nxt) and not nxt.isspace()
            if ch == "_" and prev.isalnum():
                looks_like_marker = False
            if ch == "*" and prev.isalnum() and nxt.isalnum():
                looks_like_marker = False
            if looks_like_marker:
                token, style_extra = ch, "italic"
        if token is not None:
            close = _find_closing(text, token, i + len(token))
            if close != -1:
                inner = text[i + len(token) : close]
                if inner:
                    out.append_text(
                        _render_inline(
                            inner,
                            base_style=_combine(base_style, style_extra),
                            streaming=streaming,
                        )
                    )
                i = close + len(token)
                continue
            if streaming:
                # Unclosed emphasis while streaming: style the buffered text
                # and drop the raw marker so users never see trailing `**`.
                inner = text[i + len(token) :]
                if inner:
                    out.append_text(
                        _render_inline(
                            inner,
                            base_style=_combine(base_style, style_extra),
                            streaming=True,
                        )
                    )
                i = n
                continue
            # A literal unmatched marker is shown as typed.
            out.append(token, style=base_style)
            i += len(token)
            continue

        out.append(ch, style=base_style)
        i += 1
    return out


def _render_table_row(cells: list[str], widths: list[int], *, header: bool) -> Text:
    row = Text(style=TEXT)
    for idx, cell in enumerate(cells):
        if idx:
            row.append(" │ ", style=MUTED)
        pad = max(0, widths[idx] - len(cell)) if idx < len(widths) else 0
        style = _combine(TEXT, "bold", ACCENT_SOFT) if header else TEXT
        rendered = _render_inline(cell, base_style=style, streaming=False)
        row.append_text(rendered)
        if pad:
            row.append(" " * pad, style=style)
    return row


def render_streaming_markdown(
    text: str,
    *,
    streaming: bool = False,
    cursor: str = "",
    cursor_style: str = ACCENT,
) -> Text:
    """Render Markdown text for live streaming (or final) display.

    The returned :class:`rich.text.Text` contains no raw Markdown syntax for
    well-formed (and, while ``streaming=True``, incomplete trailing) constructs.
    Single newlines are preserved (matching the TUI's Markdown ``breaks=True``
    behaviour).
    """
    source = text or ""
    out = Text(style=TEXT)
    if not source:
        if streaming and cursor:
            out.append(cursor, style=cursor_style)
        return out

    lines = source.split("\n")
    rendered_lines: list[Text] = []
    in_fence = False
    fence_char = ""
    fence_len = 3
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if in_fence:
            close_match = re.match(
                r"^\s{0,3}(" + re.escape(fence_char) + r"{" + str(fence_len) + r",})\s*$",
                line,
            )
            if close_match:
                in_fence = False
                idx += 1
                continue
            code_line = Text(style=_combine(TEXT, CODE, f"on {CODE_BG}"))
            code_line.append(line if line else " ", style=_combine(TEXT, CODE, f"on {CODE_BG}"))
            rendered_lines.append(code_line)
            idx += 1
            continue

        fence = _FENCE_RE.match(line)
        if fence:
            in_fence = True
            fence_char = fence.group(1)[0]
            fence_len = max(3, len(fence.group(1)))
            idx += 1
            continue

        # While a table is still streaming, the separator row may not have
        # arrived yet; render a leading piped line as cells instead of showing
        # raw `|` syntax.
        if (
            streaming
            and idx == len(lines) - 1
            and line.strip().startswith("|")
            and line.count("|") >= 2
            and "|" in line
            and not _TABLE_SEP_RE.match(line)
        ):
            cells = _split_table_row(line)
            rendered_lines.append(
                Text(" │ ".join(cells), style=_combine(TEXT, "bold", ACCENT_SOFT))
            )
            idx += 1
            continue

        # Pipe table: header + separator + body rows.
        if (
            "|" in line
            and idx + 1 < len(lines)
            and _TABLE_SEP_RE.match(lines[idx + 1])
        ):
            headers = _split_table_row(line)
            idx += 2  # skip header and separator
            rows: list[list[str]] = []
            while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
                if _TABLE_SEP_RE.match(lines[idx]):
                    idx += 1
                    continue
                rows.append(_split_table_row(lines[idx]))
                idx += 1
            col_count = max([len(headers)] + [len(r) for r in rows])
            widths = [0] * col_count
            for row_cells in [headers] + rows:
                for c_idx, cell in enumerate(row_cells):
                    widths[c_idx] = max(widths[c_idx], len(cell))
            rendered_lines.append(_render_table_row(headers, widths, header=True))
            divider_parts = ["─" * max(1, w) for w in widths]
            rendered_lines.append(Text("─┼─".join(divider_parts), style=MUTED))
            for row_cells in rows:
                rendered_lines.append(_render_table_row(row_cells, widths, header=False))
            continue

        if line.strip() == "":
            rendered_lines.append(Text(""))
            idx += 1
            continue

        if _HR_RE.match(line):
            rendered_lines.append(Text("─" * 32, style=MUTED))
            idx += 1
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            color = ACCENT if level <= 2 else ACCENT_SOFT
            styled = _render_inline(
                heading.group(2),
                base_style=_combine(TEXT, "bold", color),
                streaming=streaming,
            )
            rendered_lines.append(styled)
            idx += 1
            continue

        quote = _QUOTE_RE.match(line)
        if quote:
            quoted = Text(style=MUTED)
            quoted.append("▎ ", style=_combine(MUTED, "bold"))
            quoted.append_text(
                _render_inline(
                    quote.group(1),
                    base_style=_combine(TEXT, "italic", MUTED),
                    streaming=streaming,
                )
            )
            rendered_lines.append(quoted)
            idx += 1
            continue

        ol = _LIST_OL_RE.match(line)
        ul = _LIST_UL_RE.match(line)
        if ol or ul:
            if ol:
                indent, number, body = ol.group(1), ol.group(2), ol.group(3)
                bullet = f"{number}. "
            else:
                indent, body = ul.group(1), ul.group(2)
                bullet = "• "
            task = _TASK_RE.match(body)
            if task:
                checked = task.group(1).lower() == "x"
                bullet = "☑ " if checked else "☐ "
                body = task.group(2)
            list_line = Text(style=TEXT)
            list_line.append(indent, style=TEXT)
            list_line.append(bullet, style=_combine(ACCENT, "bold"))
            list_line.append_text(
                _render_inline(
                    body,
                    base_style=TEXT,
                    streaming=streaming,
                )
            )
            rendered_lines.append(list_line)
            idx += 1
            continue

        rendered_lines.append(
            _render_inline(
                line,
                base_style=TEXT,
                streaming=streaming,
            )
        )
        idx += 1

    for line_idx, rendered in enumerate(rendered_lines):
        if line_idx:
            out.append("\n", style=TEXT)
        out.append_text(rendered)
    if streaming and cursor:
        out.append(cursor, style=cursor_style)
    return out


def markdown_to_plain(text: str) -> str:
    """Return the user-visible plain text for a Markdown message (for copying)."""
    if not text:
        return ""
    return render_streaming_markdown(text, streaming=False, cursor="").plain
