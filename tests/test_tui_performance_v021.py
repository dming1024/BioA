"""Phase 1 regression tests: lightweight transcript, follow state, image workers."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from bioa.core.config import Settings
from bioa.services import create_project, init_runtime
from bioa.ui import terminal_image as ti
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import AssistantMessage, StreamingMessage, TerminalImage

ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=str(tmp_path / "bioa_data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(ROOT / "skills"),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _make_png(path: Path, size=(200, 120), color=(60, 140, 220)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def test_assistant_message_is_single_markdown_body_widget(tmp_path):
    content = (
        "# 标题\n\n段落 **粗体** 和 `code`\n\n"
        "| 基因 | logFC |\n|---|---|\n| TP53 | 2.31 |\n\n"
        "- 列表一\n- 列表二\n"
    )
    widget = AssistantMessage(content, kind="result")
    children = list(widget.compose())
    # One lightweight Rich Text body instead of a Textual Markdown widget with
    # dozens of paragraph/table/fence child widgets.
    assert len(children) == 1
    body = children[0]
    assert body.classes == {"msg-markdown"}
    plain = body.content.plain
    assert "标题" in plain and "TP53" in plain and "粗体" in plain
    assert "#" not in plain and "**" not in plain and "```" not in plain


@pytest.mark.asyncio
async def test_streaming_growth_does_not_yank_scrolled_up_viewport(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=create_project("follow_stream_v021"))
    async with app.run_test(size=(100, 26)) as pilot:
        await pilot.pause()
        for idx in range(30):
            app.conversation.add_widget(
                AssistantMessage(f"初始消息 {idx} " * 8, kind="text")
            )
        await pilot.pause(0.3)
        conv = app.conversation
        assert conv.max_scroll_y > 30
        conv.scroll_relative(y=-12, animate=False)
        await pilot.pause(0.15)
        pinned_y = conv.scroll_y
        assert pinned_y < conv.max_scroll_y
        stream = StreamingMessage()
        await conv.mount(stream)
        for idx in range(8):
            stream.set_text(
                "流式输出第 {0} 段内容，包含较长的中文文本用于触发换行与高度增长。\n".format(idx)
            )
            await asyncio.sleep(0.06)
            stream.flush_pending_layout()
            await pilot.pause(0.02)
        stream.seal()
        await pilot.pause(0.15)
        # Viewing history is not yanked back to the bottom by streamed growth.
        assert abs(conv.scroll_y - pinned_y) < 4
        # Returning to the bottom re-engages follow for new content.
        conv.scroll_end(animate=False)
        await pilot.pause(0.15)
        stream2 = StreamingMessage()
        await conv.mount(stream2)
        for idx in range(6):
            stream2.set_text("第二段流式输出 " * 6 + f"{idx}\n")
            await asyncio.sleep(0.13)
            stream2.flush_pending_layout()
            await pilot.pause(0.02)
        stream2.seal()
        await pilot.pause(0.15)
        assert conv.scroll_y == pytest.approx(conv.max_scroll_y, abs=2)


@pytest.mark.asyncio
async def test_status_updates_do_not_trigger_transcript_relayout(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    app = BioAApp(settings=settings, project=create_project("status_layout_v021"))
    async with app.run_test(size=(100, 26)) as pilot:
        await pilot.pause()
        app._update_status("busy")
        app._update_status("idle")
        app._flash_status("临时提示")
        await pilot.pause(0.05)
        # Status updates only repaint their own fixed-width slots; no screen
        # layout pass should be queued for the transcript.
        assert app.screen._layout_required is False


@pytest.mark.asyncio
async def test_terminal_image_decodes_in_worker_thread_and_caches(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("image_worker_v021")
    image = _make_png(tmp_path / "fig.png")
    app = BioAApp(settings=settings, project=project)

    seen_threads: list[int] = []
    real_render = ti.render_terminal_image

    def slow_render(*args, **kwargs):
        seen_threads.append(threading.get_ident())
        time.sleep(0.15)
        return real_render(*args, **kwargs)

    monkeypatch.setattr("bioa.ui.widgets.render_cached_preview", ti.render_cached_preview)
    monkeypatch.setattr(ti, "render_terminal_image", slow_render)
    ti.clear_preview_cache()

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        started = time.perf_counter()
        widget = TerminalImage(
            {"path": str(image), "name": "fig.png", "width": 40, "max_height": 12}
        )
        construct_ms = (time.perf_counter() - started) * 1000
        # Construction only builds a cheap placeholder; it never waits for
        # Pillow rendering.
        assert construct_ms < 100
        assert "正在渲染" in widget.content.plain
        await app.conversation.mount(widget)
        deadline = time.time() + 3
        while time.time() < deadline and "▀" not in widget.content.plain:
            await pilot.pause(0.05)
        assert "▀" in widget.content.plain
        assert seen_threads, "preview render must run in the worker thread"
        assert seen_threads[0] != threading.get_ident()

        # Second render of the same file/box uses the preview cache (no extra
        # decode call).
        before = len(seen_threads)
        ti.render_cached_preview(
            {"path": str(image)}, width=40, max_height=12, protocol="halfblock"
        )
        assert len(seen_threads) == before

        # Changing the file mtime/size invalidates the cache entry.
        image.write_bytes(image.read_bytes() + b"\x00")
        ti.render_cached_preview(
            {"path": str(image)}, width=40, max_height=12, protocol="halfblock"
        )
        assert len(seen_threads) > before


def test_image_input_limits_and_cache_metadata(tmp_path, monkeypatch):
    image = _make_png(tmp_path / "small.png", size=(80, 60))
    monkeypatch.setenv("BIOA_IMAGE_MAX_PIXELS", "100")
    text = ti.render_terminal_image(image, width=20, max_height=8)
    assert "无法读取图片" in text.plain or "过大" in text.plain
    monkeypatch.delenv("BIOA_IMAGE_MAX_PIXELS")
    rendered, meta = ti.render_cached_preview(
        {"path": str(image)}, width=20, max_height=8, protocol="halfblock"
    )
    assert "▀" in rendered.plain
    assert meta["pixel_width"] == 80 and meta["pixel_height"] == 60
    assert meta["format"] == "PNG"
    assert meta["size_bytes"] == image.stat().st_size
