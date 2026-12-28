"""Textual widgets for the BioA TUI."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from typing import Any

from rich.console import Console, RenderableType
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from bioa.services import shorten_path
from bioa.ui import clipboard as clipboard_io
from bioa.ui import render as R
from bioa.ui.markdown_stream import markdown_to_plain, render_streaming_markdown
from bioa.ui.terminal_image import (
    detect_image_protocol,
    render_cached_preview,
    _format_bytes,
)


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
    rendering the original renderable at the widget's actual content width so
    every visible message, proposal card and system panel is selectable and
    copyable. The rendered plain text is cached per width/content object so
    selection extraction stays cheap even on large transcripts.
    """

    def _selection_plain_text(self) -> str:
        content = self.content
        width = 0
        try:
            width = int(self.content_size.width or 0)
        except Exception:
            width = 0
        if width <= 0:
            try:
                width = max(1, int(self.size.width or 0) - 2)
            except Exception:
                width = 120
        cache = getattr(self, "_selection_text_cache", None)
        if cache is not None and cache[0] == width and cache[1] is content:
            return cache[2]
        text = renderable_to_text(content, width=width)
        try:
            self._selection_text_cache = (width, content, text)
        except Exception:
            pass
        return text

    def get_selection(self, selection):
        try:
            result = super().get_selection(selection)
        except Exception:
            result = None
        if result is not None:
            return result
        text = self._selection_plain_text()
        if not text:
            return None
        extracted = selection.extract(text)
        if not extracted:
            return None
        return extracted, "\n"


class TopBar(Horizontal):
    def compose(self) -> ComposeResult:
        yield Static(id="top-brand")
        yield Static(id="top-project")
        yield Static(id="top-model")

    def on_mount(self) -> None:
        self._last_signature: tuple[Any, ...] | None = None
        self.update_bar(None, None, False)

    def update_bar(
        self, project: dict[str, Any] | None, settings: Any, pending: bool = False
    ) -> None:
        signature = (
            project.get("name") if project else None,
            project.get("data_root") if project else None,
            bool(project.get("blank")) if project else False,
            pending,
            getattr(settings, "model_label", None),
            getattr(settings, "llm_enabled", None),
        )
        if signature == getattr(self, "_last_signature", None):
            return
        self._last_signature = signature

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


class TerminalImage(Static):
    """Represent an analysis image in the TUI transcript.

    The inline half-block preview is always rendered so figures stay visible in
    every terminal (including terminals that advertise a graphics protocol but
    ignore it over SSH/tmux).  Decoding/resizing runs in a Textual worker
    thread with a bounded cache, so mounting a transcript never blocks the UI
    thread on Pillow.  Native protocols (Kitty / iTerm2 / Sixel) are available
    full-screen via click or ``/view``.
    """

    def __init__(self, image: dict[str, Any], **kwargs: Any) -> None:
        self._image = image
        self._rendered_box: tuple[int, int] | None = None
        self._pending_box: tuple[int, int] | None = None
        self._render_token = 0
        self._meta: dict[str, Any] = {}
        self._fallback_reason: str | None = None
        kwargs.setdefault("classes", "terminal-image")
        self._native_protocol = detect_image_protocol()
        self._fallback_blocks = False
        # Cheap placeholder only: never decode the image on the UI thread.
        super().__init__(self._placeholder_text(), **kwargs)

    # --------------------------------------------------------------- content
    def _display_name(self) -> str:
        return str(
            self._image.get("name")
            or Path(str(self._image.get("path") or "")).name
            or "image"
        )

    def _placeholder_text(self) -> Text:
        placeholder = Text(no_wrap=True, overflow="ellipsis")
        placeholder.append("🖼 ", style=R.ACCENT)
        placeholder.append(self._display_name(), style=f"bold {R.TEXT}")
        placeholder.append("  ·  正在渲染半块预览…", style=R.MUTED)
        return placeholder

    def _caption_text(
        self, meta: dict[str, Any] | None = None, *, width: int = 60
    ) -> Text:
        info = meta if isinstance(meta, dict) else {}
        line1 = Text(no_wrap=True, overflow="ellipsis")
        line1.append("🖼 ", style=R.ACCENT)
        line1.append(self._display_name(), style=f"bold {R.TEXT}")
        native = self._native_protocol in ("kitty", "iterm2", "sixel")
        if native:
            line1.append(
                f"  ·  半块缩略预览（{self._native_protocol} 原图全屏）",
                style=R.MUTED,
            )
        else:
            line1.append("  ·  半块预览 · 点击或 /view 全屏", style=R.MUTED)

        line2 = Text(no_wrap=True, overflow="ellipsis")
        if info.get("pixel_width") and info.get("pixel_height"):
            fmt = str(info.get("format") or "IMG").upper()
            size_bytes = info.get("size_bytes")
            size_text = (
                f" · {_format_bytes(size_bytes)}" if size_bytes is not None else ""
            )
            line2.append(
                f"{fmt} {info['pixel_width']}×{info['pixel_height']}{size_text}",
                style=R.SUBTLE,
            )
        if self._fallback_reason:
            line2.append(f" · {self._fallback_reason}", style=R.WARNING)
        elif info.get("error"):
            line2.append(f" · {info['error']}", style=R.WARNING)
        line2.append(" · 点击或 /view 全屏", style=R.MUTED)
        max_width = max(8, int(width))
        for line in (line1, line2):
            try:
                line.truncate(max_width, overflow="ellipsis")
            except Exception:
                pass
        line1.append("\n")
        line1.append_text(line2)
        return line1

    def _compose_preview(
        self,
        renderable: Text,
        meta: dict[str, Any] | None,
        width: int,
    ) -> Text:
        try:
            content = renderable.copy()
        except Exception:
            content = Text(renderable.plain, style=R.TEXT)
        content.append("\n")
        content.append_text(self._caption_text(meta, width=width))
        return content

    def _preview_text(self, width: int, max_height: int) -> Text:
        """Synchronous preview helper (used by fallback/tests)."""
        renderable, meta = render_cached_preview(
            self._image,
            width=max(8, width),
            max_height=max(4, max_height),
            protocol=self._native_protocol,
        )
        return self._compose_preview(renderable, meta, max(8, width))

    def enable_halfblock_fallback(self, *, note: str | None = None) -> None:
        """Show an inline half-block preview after native display failed."""
        self._fallback_blocks = True
        self._fallback_reason = note or "原生显示不可用，已切换半块预览"
        self._rendered_box = None
        self._pending_box = None
        self.call_after_refresh(self._fit_render)

    def on_mount(self) -> None:
        self.call_after_refresh(self._fit_render)

    def on_resize(self, event: events.Resize) -> None:
        # Layout changes (terminal resize, sidebar toggle) change the usable
        # image box; defer so the parent sizes are final before re-rendering.
        self.call_after_refresh(self._fit_render)

    def on_click(self, event: events.Click) -> None:
        opener = getattr(self.app, "_open_terminal_image", None)
        if callable(opener):
            try:
                opener(self._image)
                event.stop()
            except Exception:
                pass

    # ---------------------------------------------------------------- layout
    def _conversation_size(self) -> tuple[int, int]:
        node: Any = self.parent
        while node is not None:
            if (
                getattr(node, "id", None) == "conversation"
                or isinstance(node, VerticalScroll)
            ):
                return int(node.size.width or 0), int(node.size.height or 0)
            node = getattr(node, "parent", None)
        return 0, 0

    def _native_card_mode(self) -> bool:
        # Inline preview is always rendered; native protocols are an optional
        # full-screen enhancement triggered by click / /view.
        return False

    def _available_box(self) -> tuple[int, int]:
        base_width = max(1, int(self._image.get("width") or 60))
        base_height = max(1, int(self._image.get("max_height") or 24))
        own_width = int(self.size.width or 0)
        if own_width > 0:
            width = min(base_width, max(8, own_width))
        else:
            conv_width, _ = self._conversation_size()
            width = min(base_width, max(8, conv_width - 6)) if conv_width else base_width
        conv_width, conv_height = self._conversation_size()
        if conv_width > 0:
            # Keep the caption line on a single row inside the transcript.
            width = min(width, max(8, conv_width - 8))
        if conv_height > 0:
            # Reserve room for conversation padding, message header, two-line
            # caption and the meta line so the preview never clips off-screen.
            height = min(base_height, max(4, conv_height - 6))
        else:
            height = base_height
        return width, height

    def _fit_render(self) -> None:
        if not getattr(self, "is_mounted", False):
            return
        if self._native_card_mode():
            return
        width, max_height = self._available_box()
        box = (width, max_height)
        if box == self._pending_box or box == self._rendered_box:
            return
        self._pending_box = box
        self._render_token += 1
        token = self._render_token
        protocol = self._native_protocol
        image = self._image

        def _worker() -> None:
            renderable, meta = render_cached_preview(
                image,
                width=box[0],
                max_height=box[1],
                protocol=protocol,
            )
            try:
                self.app.call_from_thread(
                    self._apply_preview, box, token, renderable, meta
                )
            except Exception:
                pass

        try:
            self.run_worker(
                _worker,
                thread=True,
                exclusive=True,
                group="image-preview",
                exit_on_error=False,
            )
        except Exception:
            self.call_after_refresh(self._fit_render)

    def _apply_preview(
        self,
        box: tuple[int, int],
        token: int,
        renderable: Text,
        meta: dict[str, Any],
    ) -> None:
        if not getattr(self, "is_mounted", False):
            return
        if token != self._render_token:
            return
        self._rendered_box = box
        self._pending_box = None
        self._meta = meta if isinstance(meta, dict) else {}
        try:
            content = self._compose_preview(
                renderable, self._meta, box[0]
            )
            self.update(content, layout=True)
        except Exception:
            pass


class ImageViewerScreen(ModalScreen[None]):
    """Full-screen in-TUI image viewer using half-block or ASCII rendering.

    Unlike the external native-protocol viewer (which temporarily takes over
    the terminal), this modal lives inside Textual: it never suspends the
    driver, works in both alternate-screen and inline mode, survives resizes,
    and guarantees the image is visible in any terminal that can run the TUI.
    """

    BINDINGS = [
        Binding("escape", "close", "关闭", show=False),
        Binding("q", "close", "关闭", show=False),
        Binding("enter", "close", "关闭", show=False),
        Binding("space", "close", "关闭", show=False),
        Binding("a", "toggle_ascii", "ASCII 预览", show=False),
    ]

    def __init__(
        self,
        image: dict[str, Any],
        *,
        ascii_mode: bool = False,
        note: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._image = image if isinstance(image, dict) else {}
        self._ascii = bool(ascii_mode)
        self._note = note
        self._rendered_for: tuple[int, int, bool] | None = None

    def _path(self) -> str:
        return str(self._image.get("path") or "")

    def _display_name(self) -> str:
        return str(
            self._image.get("name")
            or Path(self._path()).name
            or "image"
        )

    def _header(self) -> str:
        mode = "ASCII 字符预览" if self._ascii else "真彩色半块预览"
        extra = f" · {self._note}" if self._note else ""
        return f"🖼 {self._display_name()}  ·  {mode}{extra}"

    def _footer(self) -> str:
        return (
            "a 切换 ASCII / 半块  ·  点击画面或 Esc / q / Enter 关闭"
        )

    def compose(self) -> ComposeResult:
        yield Static(id="image-viewer-caption")
        yield Static(id="image-viewer-body")
        yield Static(id="image-viewer-hint")
        self._refresh_texts()

    def on_mount(self) -> None:
        self._refresh_texts()
        self.call_after_refresh(self._render_image)

    def on_resize(self, event: events.Resize) -> None:
        self.call_after_refresh(self._render_image)

    def _refresh_texts(self) -> None:
        try:
            self.query_one("#image-viewer-caption", Static).update(
                Text(self._header(), style=f"bold {R.ACCENT_SOFT}")
            )
            self.query_one("#image-viewer-hint", Static).update(
                Text(self._footer(), style=R.MUTED)
            )
        except Exception:
            pass

    def _render_image(self) -> None:
        if not getattr(self, "is_mounted", False):
            return
        path = self._path()
        if not path or not Path(path).expanduser().is_file():
            try:
                self.query_one("#image-viewer-body", Static).update(
                    Text(f"图片文件不存在：{path}", style=R.ERROR)
                )
            except Exception:
                pass
            return
        width = max(16, int(self.size.width or 80) - 4)
        height = max(6, int(self.size.height or 24) - 4)
        key = (width, height, self._ascii)
        if key == self._rendered_for:
            return
        self._rendered_for = key
        self._render_token = getattr(self, "_render_token", 0) + 1
        token = self._render_token
        ascii_mode = self._ascii
        try:
            self.query_one("#image-viewer-body", Static).update(
                Text("正在渲染图片…", style=R.MUTED)
            )
        except Exception:
            pass

        def _worker() -> None:
            try:
                renderable, _meta = render_cached_preview(
                    path,
                    width=width,
                    max_height=height,
                    protocol="halfblock",
                    ascii_mode=ascii_mode,
                )
            except Exception as exc:
                renderable = Text(f"无法渲染图片：{exc}", style=R.ERROR)
            try:
                self.app.call_from_thread(
                    self._apply_image_render, token, renderable
                )
            except Exception:
                pass

        try:
            self.run_worker(
                _worker,
                thread=True,
                exclusive=True,
                group="image-viewer",
                exit_on_error=False,
            )
        except Exception:
            pass

    def _apply_image_render(self, token: int, renderable: RenderableType) -> None:
        if not getattr(self, "is_mounted", False):
            return
        if token != getattr(self, "_render_token", 0):
            return
        try:
            self.query_one("#image-viewer-body", Static).update(renderable)
        except Exception:
            pass

    def action_toggle_ascii(self) -> None:
        self._ascii = not self._ascii
        self._rendered_for = None
        self._refresh_texts()
        self._render_image()

    def _restore_focus(self) -> None:
        try:
            self.app.call_after_refresh(self.app.composer.focus)
        except Exception:
            pass

    def action_close(self) -> None:
        self.dismiss(None)
        self._restore_focus()

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.dismiss(None)
        self._restore_focus()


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
        image: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._content = content or ""
        self._kind = kind
        self._meta = meta
        self._artifacts = artifacts or []
        self._image = image if isinstance(image, dict) and image.get("path") else None

    @classmethod
    def _header_text(cls, kind: str) -> Text:
        label, color = cls._LABELS.get(kind, cls._LABELS["text"])
        return Text(f"⏺ {label}", style=f"bold {color}")

    @classmethod
    def _combined_text(
        cls,
        content: str,
        *,
        kind: str,
        streaming: bool,
        cursor: str = "",
    ) -> Text:
        out = Text(style=R.TEXT)
        label, color = cls._LABELS.get(kind, cls._LABELS["text"])
        out.append(f"⏺ {label}", style=f"bold {color}")
        out.append("\n")
        if kind == "error" and content:
            out.append(content, style=R.ERROR)
        elif content or streaming:
            rendered = render_streaming_markdown(
                content, streaming=streaming, cursor=cursor
            )
            out.append_text(rendered)
        return out

    def compose(self) -> ComposeResult:
        if self._content.strip():
            classes = "msg-error" if self._kind == "error" else "msg-markdown"
            yield CopyableStatic(
                self._combined_text(
                    self._content, kind=self._kind, streaming=False
                ),
                classes=classes,
            )
        else:
            # Keep the label visible for content-less messages (e.g. image-only
            # results) without adding another widget to normal text messages.
            yield CopyableStatic(self._header_text(self._kind), classes="msg-label")
        if self._image is not None:
            yield TerminalImage(self._image)
        if self._artifacts:
            yield CopyableStatic(R.artifact_table(self._artifacts), classes="artifact-table")
        if self._meta:
            yield CopyableStatic(R.meta_line(self._meta), classes="meta-line")

    def plain_text(self) -> str:
        label, _color = self._LABELS.get(self._kind, self._LABELS["text"])
        parts = [f"⏺ {label}"]
        if self._content.strip():
            content = (
                self._content.strip()
                if self._kind == "error"
                else markdown_to_plain(self._content).strip()
            )
            parts.append(content)
        if self._image is not None:
            parts.append(f"[终端图片] {self._image.get('name') or self._image.get('path')}")
        if self._artifacts:
            parts.append(renderable_to_text(R.artifact_table(self._artifacts)))
        if self._meta:
            parts.append(renderable_to_text(R.meta_line(self._meta)))
        return "\n".join(part for part in parts if part.strip())


class StreamingMessage(AssistantMessage):
    """Live token-streamed reply that finalizes in place without reflowing.

    Replacing the streamed bubble with a freshly-parsed Markdown widget made
    the output visibly collapse/re-wrap once a turn finished.  This widget
    keeps the EXACT streamed plain-text layout and simply drops the cursor,
    updates the label and appends artifacts/metadata when the turn ends.
    """

    # Re-layout cadence during streaming.  Updating text at ~16 FPS is cheap,
    # but a height-changing layout pass reflows the whole transcript; throttle
    # those reflows so large transcripts stay responsive while tokens arrive.
    LAYOUT_INTERVAL_S = 0.12
    LAYOUT_INTERVAL_LARGE_S = 0.25
    LARGE_TRANSCRIPT_CHILDREN = 120

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("classes", "assistant-stream")
        super().__init__("", kind="text", **kwargs)
        self._stream_text = ""
        self._finalized = False
        self._last_rendered: str | None = None
        self._last_rendered_streaming: bool | None = None
        self._last_line_count = 0
        self._last_layout_at = 0.0
        self._pending_layout: tuple[Text, str, str] | None = None

    def compose(self) -> ComposeResult:
        yield CopyableStatic(
            self._combined_text(
                self._stream_text,
                kind=self._kind,
                streaming=not self._finalized,
                cursor="" if self._finalized else "▍",
            ),
            classes="msg-markdown streaming-body",
        )

    def on_mount(self) -> None:
        self.set_text(self._stream_text)

    def _layout_interval(self) -> float:
        try:
            parent = self.parent
            count = len(parent.children) if parent is not None else 0
        except Exception:
            count = 0
        if count >= self.LARGE_TRANSCRIPT_CHILDREN:
            return self.LAYOUT_INTERVAL_LARGE_S
        return self.LAYOUT_INTERVAL_S

    def _paint(
        self,
        text: str,
        *,
        streaming: bool,
        cursor: str,
    ) -> None:
        if (
            text == self._last_rendered
            and streaming == self._last_rendered_streaming
            and getattr(self, "is_mounted", False)
        ):
            return
        self._last_rendered = text
        self._last_rendered_streaming = streaming
        if not getattr(self, "is_mounted", False):
            return
        try:
            body = self.query_one(".streaming-body", CopyableStatic)
            renderable = self._combined_text(
                text, kind=self._kind, streaming=streaming, cursor=cursor
            )
            lines = renderable.plain.count("\n") + 1 if renderable.plain else 0
            lines_changed = lines != self._last_line_count
            self._last_line_count = lines
            now = time.monotonic()
            if not streaming:
                layout = True
            elif lines_changed:
                interval = self._layout_interval()
                layout = (
                    self._last_layout_at <= 0.0
                    or now - self._last_layout_at >= interval
                )
            else:
                layout = False
            if layout:
                self._last_layout_at = now
                self._pending_layout = None
                body.update(renderable, layout=True)
            else:
                # Text updates immediately without a screen-wide reflow; a
                # pending layout pass expands the bubble when lines grow.
                self._pending_layout = (
                    (renderable, text, cursor) if lines_changed else None
                )
                body.update(renderable, layout=False)
        except Exception:
            pass

    def flush_pending_layout(self) -> None:
        """Apply a deferred height/layout pass once the throttle window passes."""
        if self._pending_layout is None or not getattr(self, "is_mounted", False):
            return
        now = time.monotonic()
        if now - self._last_layout_at < self._layout_interval():
            return
        renderable, text, cursor = self._pending_layout
        self._pending_layout = None
        self._last_layout_at = now
        try:
            body = self.query_one(".streaming-body", CopyableStatic)
            body.update(renderable, layout=True)
        except Exception:
            pass

    def set_text(self, text: str) -> None:
        if self._finalized:
            return
        self._stream_text = text
        self._paint(text, streaming=True, cursor="▍")

    def plain_text(self) -> str:
        if self._finalized:
            return super().plain_text()
        if not self._stream_text:
            return ""
        return f"⏺ ✻ BioA\n{markdown_to_plain(self._stream_text)}"

    def seal(self, *, kind: str = "text") -> None:
        """Freeze streamed text in place, dropping the cursor.

        Used when a turn spawns another LLM stream, or when a proposal/error
        interrupts streaming: the text that was already shown must stay in the
        conversation instead of disappearing.
        """
        if self._finalized:
            return
        self._finalized = True
        self._content = self._stream_text
        self._kind = kind
        try:
            body = self.query_one(".streaming-body", CopyableStatic)
            self._last_rendered = None
            self._last_rendered_streaming = None
            self._pending_layout = None
            self._last_layout_at = 0.0
            self._paint(self._stream_text, streaming=True, cursor="")
            body.remove_class("streaming-body")
            body.add_class("stream-body")
        except Exception:
            pass

    async def finalize(
        self,
        content: str,
        *,
        kind: str = "text",
        artifacts: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
        image: dict[str, Any] | None = None,
    ) -> None:
        self._finalized = True
        final_text = content if content is not None and content.strip() else self._stream_text
        self._content = final_text
        self._kind = kind
        self._artifacts = artifacts or []
        self._meta = meta
        self._image = image if isinstance(image, dict) and image.get("path") else None
        if not final_text.strip():
            try:
                body = self.query_one(".streaming-body", CopyableStatic)
                self._pending_layout = None
                body.update(self._header_text(self._kind), layout=True)
                body.remove_class("streaming-body")
                body.add_class("stream-body")
            except Exception:
                pass
        else:
            # Keep plain-text line breaks and wrapping identical to streaming.
            try:
                body = self.query_one(".streaming-body", CopyableStatic)
                self._last_rendered = None
                self._last_rendered_streaming = None
                self._pending_layout = None
                self._paint(final_text, streaming=False, cursor="")
                body.remove_class("streaming-body")
                body.add_class("stream-body")
            except Exception:
                pass
        if self._image is not None:
            await self.mount(TerminalImage(self._image))
        if self._artifacts:
            await self.mount(
                CopyableStatic(R.artifact_table(self._artifacts), classes="artifact-table")
            )
        if self._meta:
            await self.mount(CopyableStatic(R.meta_line(self._meta), classes="meta-line"))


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
    checklist of completed steps (with stage category and per-step timing) so
    long analyses visibly progress instead of appearing frozen.

    The TUI app drives animation through its single UI frame clock
    (``animate=False`` + ``tick()``), which avoids a second timer repainting
    the inline screen independently. Standalone uses keep their own timer.
    """

    _FRAMES = ("✢", "✳", "✶", "✻", "✽", "✻", "✶", "✳")

    def __init__(
        self,
        label: str = "BioA 正在思考",
        *,
        animate: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._label = label
        self._current = label
        self._detail: str | None = None
        self._stage: str | None = None
        self._events: list[dict[str, Any]] = []
        self._started = time.monotonic()
        self._frame = 0
        self._timer = None
        self._animate = animate
        self._last_layout_key: tuple[Any, ...] | None = None

    def on_mount(self) -> None:
        self._tick()
        if self._animate:
            self._timer = self.set_interval(0.12, self._tick)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def tick(self) -> None:
        """Advance the spinner/elapsed display one frame."""
        if getattr(self, "is_mounted", False):
            self._tick()

    def set_stage(
        self,
        message: str,
        *,
        detail: str | None = None,
        stage: str | None = None,
        key: str | None = None,
    ) -> None:
        now = time.monotonic()
        if (
            key
            and self._events
            and self._events[-1].get("key") == key
        ):
            # Live in-place update (e.g. R script heartbeat) — keep the
            # original start timestamp so the per-step timer stays accurate.
            item = self._events[-1]
            item["message"] = message
            item["detail"] = detail
            if stage is not None:
                item["stage"] = stage
            item["updated_at"] = now
        else:
            if self._events:
                self._events[-1].setdefault("done_at", now)
            self._events.append(
                {
                    "stage": stage,
                    "message": message,
                    "detail": detail,
                    "key": key,
                    "at": now,
                }
            )
        self._current = message
        self._detail = detail
        self._stage = stage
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
            key=(
                str(event["key"])
                if event.get("key") is not None
                else None
            ),
        )

    def _tick(self) -> None:
        now = time.monotonic()
        elapsed = now - self._started
        frame = self._FRAMES[self._frame % len(self._FRAMES)]
        self._frame += 1
        category, _symbol = R.stage_meta(self._stage)
        t = Text()
        t.append(f"{frame} ", style=f"bold {R.ACCENT}")
        t.append(f"[{category}] ", style=f"bold {R.ACCENT_SOFT}")
        t.append(f"{self._current}… ", style=R.ACCENT_SOFT)
        if self._detail:
            t.append(f"{self._detail}  ", style=R.SUBTLE)
        t.append(f"{elapsed:.1f}s", style=R.MUTED)
        completed = self._events[:-1] if self._events else []
        if completed:
            for item in completed[-8:]:
                at = item.get("at", now)
                done_at = item.get("done_at", at)
                item_category, item_symbol = R.stage_meta(item.get("stage"))
                t.append("\n")
                t.append("  ✓ ", style=f"bold {R.SUCCESS}")
                t.append(f"[{item_category}] ", style=R.MUTED)
                t.append(str(item.get("message") or ""), style=R.SUBTLE)
                detail = item.get("detail")
                if detail:
                    t.append(f" · {detail}", style=R.MUTED)
                if done_at > at:
                    t.append(f"  ({(done_at - at):.1f}s)", style=R.MUTED)
        layout_key = (
            len(self._events),
            bool(self._detail),
            self._current,
            self._stage,
        )
        layout = layout_key != self._last_layout_key
        self._last_layout_key = layout_key
        # Spinner/elapsed ticks keep the same text shape; skip reflow so the
        # parent conversation does not have to re-arrange on every frame.
        self.update(t, layout=layout)


class SubagentCard(CopyableStatic):
    """Live card presenting a background job as a subagent.

    The card mirrors the Claude Code subagent model: when a confirmed analysis
    is moved to the background, it appears in the transcript as an independent
    agent with its own live activity trace. Completion is also announced in the
    main conversation (notice + result message) by the app.
    """

    _FRAMES = ("✢", "✳", "✶", "✻", "✽", "✻", "✶", "✳")
    _STATUS = {
        "running": ("运行中", R.ACCENT, "◐"),
        "cancelling": ("取消中", R.WARNING, "◑"),
        "completed": ("已完成", R.SUCCESS, "✓"),
        "failed": ("失败", R.ERROR, "✖"),
        "cancelled": ("已取消", R.WARNING, "✕"),
    }

    def __init__(self, job: Any, **kwargs: Any) -> None:
        self.job = job
        kwargs.setdefault("classes", "subagent-card")
        text = self._build(job, time.monotonic())
        super().__init__(text, **kwargs)
        self._plain = text.plain
        self._lines = self._plain.count("\n")

    def update_job(self, job: Any) -> None:
        self.job = job
        text = self._build(job, time.monotonic())
        plain = text.plain
        if getattr(self, "is_mounted", False) and plain == self._plain:
            # Nothing visible changed (same stage/detail/elapsed/spinner
            # frame): avoid an unnecessary repaint.
            return
        lines = plain.count("\n")
        layout = lines != self._lines
        self._plain = plain
        self._lines = lines
        if getattr(self, "is_mounted", False):
            self.update(text, layout=layout)

    def plain_text(self) -> str:
        return self._plain

    def _build(self, job: Any, now: float) -> Text:
        status = str(getattr(job, "status", "running") or "running")
        active = status in ("running", "cancelling")
        label, color, icon = self._STATUS.get(
            status, (status, R.SUBTLE, "•")
        )
        if active:
            frame_index = int(now * 8) % len(self._FRAMES)
            icon = self._FRAMES[frame_index]
        elapsed = getattr(job, "elapsed_s", lambda: 0.0)()
        t = Text()
        t.append("⏺ Subagent ", style=f"bold {R.ACCENT}")
        t.append("子代理", style=f"bold {R.ACCENT_SOFT}")
        title = getattr(job, "skill", None) or getattr(job, "label", None) or "分析"
        t.append(f" · {title}", style=f"bold {R.TEXT}")
        job_id = str(getattr(job, "job_id", "") or "")
        if job_id:
            t.append(f"  {job_id[:8]}", style=R.MUTED)
        t.append(f"  {icon} {label}", style=f"bold {color}")
        if elapsed:
            t.append(f"  {elapsed:.1f}s", style=R.MUTED)
        stage = getattr(job, "current_stage", None)
        message = getattr(job, "current_message", None)
        detail = getattr(job, "detail", None)
        progress = list(getattr(job, "progress", []) or [])

        if active and message:
            category, _symbol = R.stage_meta(stage)
            t.append("\n  ")
            t.append(f"[{category}] ", style=f"bold {R.ACCENT_SOFT}")
            t.append(f"{message}…", style=R.ACCENT_SOFT)
            if detail:
                t.append(f" · {detail}", style=R.SUBTLE)
        elif not active:
            final = {
                "completed": "结果已更新到主对话",
                "failed": "任务失败，详情见主对话",
                "cancelled": "任务已取消",
            }.get(status, "")
            if final:
                t.append(f"\n  {final}", style=R.SUBTLE)

        completed = progress[:-1] if active and progress else progress
        for item in completed[-8:]:
            at = item.get("at", now)
            done_at = item.get("done_at", at)
            category, _symbol = R.stage_meta(item.get("stage"))
            t.append("\n  ✓ ", style=f"bold {R.SUCCESS}")
            t.append(f"[{category}] ", style=R.MUTED)
            t.append(str(item.get("message") or ""), style=R.SUBTLE)
            item_detail = item.get("detail")
            if item_detail:
                t.append(f" · {item_detail}", style=R.MUTED)
            if done_at > at:
                t.append(f"  ({(done_at - at):.1f}s)", style=R.MUTED)
        if active:
            t.append("\n  ", style="")
            t.append("可继续输入需求；/jobs 查看全部任务，/jobs cancel <id> 可取消", style=R.MUTED)
        return t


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
    BINDINGS = [
        Binding("shift+insert", "paste", "粘贴", show=False, priority=False),
        Binding("ctrl+shift+v", "paste", "粘贴", show=False, priority=False),
    ]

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
        super().__init__(
            soft_wrap=True,
            show_line_numbers=False,
            tab_behavior="focus",
            **kwargs,
        )
        # Textual's TextArea blinks the cursor on a 0.5s timer. In inline mode
        # every tick repaints the whole terminal region, so an idle BioA would
        # keep streaming ~20KB/s and feel laggy. A steady cursor (like a
        # terminal's own) keeps the idle UI completely quiet.
        blink = os.environ.get("BIOA_TUI_CURSOR_BLINK", "").strip().lower()
        self.cursor_blink = blink in ("1", "true", "yes", "on")
        self._auto_height = 3

    def on_mount(self) -> None:
        try:
            super().on_mount()
        except Exception:
            pass
        self.call_after_refresh(self.autosize)

    def on_resize(self, event: events.Resize) -> None:
        self.call_after_refresh(self.autosize)

    def autosize(self) -> None:
        """Grow the composer with multi-line input (Claude-style), up to 10 rows."""
        try:
            wrapped_lines = int(getattr(self.wrapped_document, "height", 0) or 0)
        except Exception:
            wrapped_lines = 0
        logical_lines = max(1, len(self.text.splitlines()) or 1)
        lines = max(1, wrapped_lines or logical_lines)
        height = max(3, min(10, lines + 2))
        if height == self._auto_height:
            return
        self._auto_height = height
        try:
            self.styles.height = height
        except Exception:
            pass

    def _paste_from_clipboard(self) -> bool:
        """Paste OS clipboard text (or the app clipboard) at the cursor/selection."""
        if self.read_only:
            return False
        try:
            text = clipboard_io.read_text(self.app)
        except Exception:
            text = None
        if not text:
            return False
        result = self._replace_via_keyboard(text, *self.selection)
        if result is None:
            return False
        self.move_cursor(result.end_location)
        self.focus()
        return True

    def action_paste(self) -> None:
        """Prefer the real OS clipboard; Textual only keeps in-app clipboard."""
        if self._paste_from_clipboard():
            return
        super().action_paste()

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        # With mouse capture enabled the terminal sends right/middle clicks to
        # the app instead of pasting itself, so handle paste here.
        if event.button in (2, 3):
            event.stop()
            event.prevent_default()
            self.focus()
            self._paste_from_clipboard()
            return
        await super()._on_mouse_down(event)

    async def _on_mouse_up(self, event: events.MouseUp) -> None:
        if event.button in (2, 3):
            event.stop()
            event.prevent_default()
            return
        await super()._on_mouse_up(event)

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
        self.call_after_refresh(self.autosize)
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
        hint.append(" 发送（分析中也可输入，自动排队）  ·  ", style=R.MUTED)
        hint.append("Ctrl+J", style=f"bold {R.TEXT}")
        hint.append(" 换行  ·  ", style=R.MUTED)
        hint.append("右键 / Ctrl+V", style=f"bold {R.TEXT}")
        hint.append(" 粘贴  ·  ", style=R.MUTED)
        hint.append("↑↓", style=f"bold {R.TEXT}")
        hint.append(" 历史  ·  ", style=R.MUTED)
        hint.append("滚轮/滚动条", style=f"bold {R.TEXT}")
        hint.append(" 滚动  ·  ", style=R.MUTED)
        hint.append("/", style=f"bold {R.TEXT}")
        hint.append(" 命令  ·  ", style=R.MUTED)
        hint.append("拖选", style=f"bold {R.TEXT}")
        hint.append(" 自动复制 · ", style=R.MUTED)
        hint.append("Shift+拖动", style=f"bold {R.TEXT}")
        hint.append(" 原生选择  ·  ", style=R.MUTED)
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
        yield CopyableStatic(id="sidebar-content")

    def set_view(self, view: dict[str, Any], *, force: bool = False) -> None:
        # Hidden sidebars need no work at all; when opened, refresh the content
        # only if the underlying project summary changed.
        if not self.display and not force:
            return
        try:
            renderable = R.sidebar_renderable(view)
            plain = renderable_to_text(renderable, width=36)
        except Exception:
            return
        if not force and plain == getattr(self, "_last_plain", None):
            return
        self._last_plain = plain
        self.query_one("#sidebar-content", Static).update(renderable)


class Conversation(VerticalScroll):
    """Scrolling transcript with Claude-style pinned-to-bottom follow.

    Textual's scroll anchor keeps the view glued to the newest content while
    new widgets/text grow the transcript, and automatically releases when the
    user scrolls up (then re-engages once they scroll back to the bottom).
    This removes the per-message ``scroll_end`` repaint storm while streaming.
    """

    class ScrollStateChanged(Message):
        def __init__(self, at_bottom: bool) -> None:
            super().__init__()
            self.at_bottom = bool(at_bottom)

    async def on_mount(self) -> None:
        self._last_bottom_state = True
        self.anchor()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        try:
            at_bottom = bool(self.is_vertical_scroll_end)
        except Exception:
            return
        if at_bottom != getattr(self, "_last_bottom_state", True):
            self._last_bottom_state = at_bottom
            self.post_message(self.ScrollStateChanged(at_bottom))

    def add_widget(self, widget: Widget) -> Widget:
        self.mount(widget)
        return widget

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        # Right-click over the transcript copies an active selection; other
        # buttons keep Textual's normal selection/scroll behavior.
        if event.button == 3 and not getattr(event, "shift", False):
            copier = getattr(self.app, "_copy_screen_selection", None)
            if callable(copier):
                try:
                    copied = copier(clear=False, notify=True)
                except Exception:
                    copied = False
                if copied:
                    event.stop()
                    event.prevent_default()
                    return
        await super()._on_mouse_down(event)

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

    def last_assistant_raw(self) -> str | None:
        """Raw Markdown content of the latest assistant reply (for /copy raw)."""
        for child in reversed(self.children):
            if isinstance(child, AssistantMessage):
                content = getattr(child, "_content", None) or getattr(
                    child, "_stream_text", ""
                )
                if isinstance(content, str) and content.strip():
                    return content
        return None


def format_token_count(value: int) -> str:
    try:
        number = max(0, int(value))
    except (TypeError, ValueError):
        return "0"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}k"
    return str(number)


class StatusBar(Horizontal):
    def compose(self) -> ComposeResult:
        yield Static(id="status-left")
        yield Static(id="status-project")
        yield Static(id="status-right")

    def reset_cache(self) -> None:
        """Force the next ``set_status`` to repaint (used after status flashes)."""
        self._last_signature = None

    def set_status(
        self,
        state: str,
        *,
        project: dict[str, Any] | None = None,
        settings: Any = None,
        jobs: list[Any] | None = None,
        queued: int = 0,
        token_usage: dict[str, int] | None = None,
        native_selection: bool = False,
        scrolled_up: bool = False,
    ) -> None:
        active = [j for j in (jobs or []) if getattr(j, "active", False)]
        signature = (
            state,
            queued,
            bool(native_selection),
            bool(scrolled_up),
            project.get("name") if project else None,
            project.get("data_root") if project else None,
            bool(project.get("blank")) if project else False,
            getattr(settings, "model_label", None) if settings is not None else None,
            tuple(
                (
                    getattr(job, "job_id", ""),
                    getattr(job, "status", ""),
                    getattr(job, "current_stage", None),
                    getattr(job, "current_message", None),
                    getattr(job, "detail", None),
                )
                for job in active
            ),
            tuple(sorted((token_usage or {}).items()))
            if isinstance(token_usage, dict)
            else (),
        )
        if signature == getattr(self, "_last_signature", None):
            return
        self._last_signature = signature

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
        if queued:
            left.append(f" +{queued} 待处理", style=f"bold {R.INFO}")
        if native_selection:
            left.append(" · 原生选择模式(/select 恢复)", style=f"bold {R.WARNING}")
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
        self.query_one("#status-left", Static).update(left, layout=False)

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
        self.query_one("#status-project", Static).update(mid, layout=False)

        right = Text()
        if scrolled_up:
            right.append("↑ 已上滚 · Ctrl+End 回到底部  ", style=f"bold {R.INFO}")
        if settings is not None:
            right.append(settings.model_label, style=R.SUBTLE)
        usage = token_usage if isinstance(token_usage, dict) else {}
        total = int(usage.get("total_tokens") or 0)
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        if total or prompt_tokens or completion_tokens:
            if prompt_tokens or completion_tokens:
                right.append("  ", style=R.MUTED)
                right.append(
                    f"tok ↑{format_token_count(prompt_tokens)} "
                    f"↓{format_token_count(completion_tokens)}",
                    style=R.MUTED,
                )
            else:
                right.append("  ", style=R.MUTED)
                right.append(f"tok {format_token_count(total)}", style=R.MUTED)
        right.append(" ")
        self.query_one("#status-right", Static).update(right, layout=False)
