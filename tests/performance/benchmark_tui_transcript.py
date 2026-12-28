"""TUI transcript performance benchmark (BioA v0.2.1).

Measures headless Textual ``run_test`` timings for 60 / 200 / 500 message
transcripts, and optionally real-PTY wheel-scroll latency (``--pty``).

The headless numbers are useful for regression tracking, but they do *not*
replace real terminal measurements: Textual's headless driver never writes to
a terminal.  Run ``--pty`` on a real PTY (or inside the target terminal on
Linux/WSL/SSH) to record user-visible scroll latency.

Usage::

    .venv/bin/python tests/performance/benchmark_tui_transcript.py
    .venv/bin/python tests/performance/benchmark_tui_transcript.py --json out.json
    .venv/bin/python tests/performance/benchmark_tui_transcript.py --pty --messages 200
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from bioa.core.config import Settings  # noqa: E402
from bioa.services import create_project, init_runtime  # noqa: E402
from bioa.ui.tui import BioAApp  # noqa: E402
from bioa.ui.widgets import (  # noqa: E402
    AssistantMessage,
    StreamingMessage,
    TerminalImage,
    UserMessage,
)

LONG_MARKDOWN = (
    "# 差异表达分析结果\n\n"
    "本次分析比较了 treated 与 control 两组样本，采用 **edgeR** 进行差异分析，"
    "显著基因列表见下表。这里包含较长的中文描述，用于测试自动换行、"
    "宽字符与 emoji 🧬 的渲染性能。\n\n"
    "```python\n"
    "def summarize(row):\n"
    "    if row['pvalue'] < 0.05:\n"
    "        return row['gene']\n"
    "    return None\n"
    "```\n\n"
    "| 基因 | logFC | pvalue |\n"
    "|---|---|---|\n"
    "| TP53 | 2.31 | 0.001 |\n"
    "| BRCA1 | -1.8 | 0.020 |\n"
    "| EGFR | 1.42 | 0.004 |\n\n"
    "- 第一点：富集通路\n"
    "- 第二点：GO 注释\n"
    "- 第三点：下一步建议\n"
)

SHORT_TEXT = "短消息 {idx}：已收到需求，正在整理分析思路与需要确认的参数。"


def _settings(tmp: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=str(tmp / "bioa_data"),
        database_url=f"sqlite:///{tmp}/bioa.db",
        skills_dir=str(ROOT / "skills"),
        allowed_data_roots=str(tmp),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _make_image(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (160, 120), (60, 140, 220)).save(path)
    return path


def _build_widgets(count: int, image_path: Path) -> list[Any]:
    widgets: list[Any] = []
    for idx in range(count):
        if idx % 7 == 0:
            widgets.append(
                UserMessage(
                    f"用户消息 {idx}：" + "中文需求描述 " * 6,
                    classes="msg-user",
                )
            )
        elif idx % 25 == 0:
            widgets.append(
                AssistantMessage(
                    "已生成分析图表。",
                    kind="result",
                    image={
                        "path": str(image_path),
                        "name": image_path.name,
                        "width": 40,
                        "max_height": 12,
                    },
                )
            )
        elif idx % 3 == 0:
            widgets.append(AssistantMessage(LONG_MARKDOWN, kind="text"))
        else:
            widgets.append(
                AssistantMessage(SHORT_TEXT.format(idx=idx) * 2, kind="text")
            )
    return widgets


async def _process_and_render(app: BioAApp, cycles: int = 12) -> None:
    """Drain queued messages and run Textual's frame timer without Pilot.pause.

    ``Pilot.pause`` schedules a callback on every widget in the screen, which
    makes its wall time scale with transcript size and pollutes the measurement.
    """
    for _ in range(cycles):
        await asyncio.sleep(0)
        app.screen._on_timer_update()


def _pct(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
    return round(ordered[idx], 3)


def _rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


async def measure_headless(count: int) -> dict[str, Any]:
    from textual import events

    tmp = Path(tempfile.mkdtemp(prefix="bioa_bench_"))
    settings = _settings(tmp)
    init_runtime(settings)
    project = create_project(f"bench_{count}")
    image_path = _make_image(tmp / "figure.png")
    widgets = _build_widgets(count, image_path)

    app = BioAApp(settings=settings, project=project)
    result: dict[str, Any] = {"messages": count}
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.05)

        # --- initial mount -------------------------------------------------
        t0 = time.perf_counter()
        await app.conversation.mount(*widgets)
        await _process_and_render(app, cycles=20)
        t_mount = time.perf_counter()
        result["mount_ms"] = round((t_mount - t0) * 1000, 2)
        # Let delayed call_after_refresh callbacks (e.g. image fits) settle
        # before measuring steady-state message append / scroll / streaming.
        await pilot.pause(0.1)

        total_widgets = sum(1 for _ in app.screen.walk_children())
        message_count = len(app.conversation.children)
        result["widget_count"] = total_widgets
        result["conversation_children"] = message_count
        result["widgets_per_message"] = round(total_widgets / max(1, message_count), 2)

        # --- append one message -------------------------------------------
        append_times: list[float] = []
        for idx in range(5):
            t0 = time.perf_counter()
            app.conversation.add_widget(
                AssistantMessage(SHORT_TEXT.format(idx=1000 + idx))
            )
            await _process_and_render(app)
            append_times.append((time.perf_counter() - t0) * 1000)
        result["append_ms"] = round(sum(append_times) / len(append_times), 2)

        # --- scroll event (synthetic wheel) -------------------------------
        app.conversation.scroll_end(animate=False)
        await _process_and_render(app)
        conv = app.conversation
        x = conv.region.x + max(2, conv.region.width // 2)
        y = conv.region.y + max(2, conv.region.height // 2)
        target_widget, _ = app.get_widget_at(x, y)
        scroll_times: list[float] = []
        for idx in range(20):
            direction_up = idx % 2 == 0
            event_cls = events.MouseScrollUp if direction_up else events.MouseScrollDown
            event = event_cls(
                target_widget, x, y, 0, 1, 0, False, False, False
            )
            before = conv.scroll_y
            t0 = time.perf_counter()
            if direction_up:
                app.on_mouse_scroll_up(event)
            else:
                app.on_mouse_scroll_down(event)
            await _process_and_render(app)
            scroll_times.append((time.perf_counter() - t0) * 1000)
            if conv.scroll_y == before and conv.max_scroll_y > 0:
                # Ensure the event actually moved the viewport; otherwise the
                # measurement would silently time a no-op.
                pass
        result["scroll_event_ms"] = {
            "median": _pct(scroll_times, 0.5),
            "p95": _pct(scroll_times, 0.95),
            "max": round(max(scroll_times), 3),
        }

        # --- streaming update ---------------------------------------------
        stream = StreamingMessage()
        await app.conversation.mount(stream)
        await _process_and_render(app)
        await pilot.pause(0.05)
        stream_times: list[float] = []
        chunk = (
            "流式输出段落 {idx}：包含 **粗体**、`inline code`、中文文本和 emoji 🧬，"
            "以及较长的描述用于触发换行。\n\n"
        )
        text = ""
        for idx in range(15):
            text += chunk.format(idx=idx)
            t0 = time.perf_counter()
            stream.set_text(text)
            await _process_and_render(app)
            stream_times.append((time.perf_counter() - t0) * 1000)
        result["stream_update_ms"] = {
            "median": _pct(stream_times, 0.5),
            "p95": _pct(stream_times, 0.95),
            "max": round(max(stream_times), 3),
        }

        # --- idle CPU ------------------------------------------------------
        await asyncio.sleep(0.35)
        c0 = time.process_time()
        w0 = time.perf_counter()
        await asyncio.sleep(1.0)
        cpu = time.process_time() - c0
        wall = time.perf_counter() - w0
        result["idle_cpu_percent"] = round(100.0 * cpu / max(wall, 1e-6), 2)
        result["rss_mb"] = _rss_mb()
    return result


# ---------------------------------------------------------------------------
# Real PTY measurement
# ---------------------------------------------------------------------------

_CHILD_CODE = r"""
import asyncio, os, sys, tempfile
from pathlib import Path
ROOT = Path(os.environ["BIOA_BENCH_ROOT"])
sys.path.insert(0, str(ROOT))
from bioa.core.config import Settings
from bioa.services import create_project, init_runtime
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import AssistantMessage, TerminalImage, UserMessage
from PIL import Image

N = int(os.environ.get("BIOA_BENCH_N", "200"))
MD = "# 标题\n\n" + "这是一个长段落，包含**粗体**、`code`、中文文本和一些 emoji 🧬。\n\n" * 4

class BenchApp(BioAApp):
    CSS_PATH = str(ROOT / "bioa" / "ui" / "theme.tcss")
    async def _load_transcript(self):
        await super()._load_transcript()
        widgets = []
        for i in range(N):
            if i % 7 == 0:
                widgets.append(UserMessage(f"用户消息 {i} " + "中文需求描述 " * 6, classes="msg-user"))
            elif i % 5 == 0:
                widgets.append(AssistantMessage("已生成图表。", kind="result"))
            elif i % 3 == 0:
                widgets.append(AssistantMessage(MD, kind="text"))
            else:
                widgets.append(AssistantMessage(f"短消息 {i} " + "中文测试 " * 8))
        await self.conversation.mount(*widgets)
        self.conversation.scroll_end(animate=False)
        def _ready():
            with open(os.environ["BIOA_BENCH_READY"], "w") as f:
                f.write(f"{len(self.conversation.children)} {self.conversation.max_scroll_y}\n")
        self.set_timer(0.5, _ready)

def main():
    tmp = Path(tempfile.mkdtemp())
    s = Settings(env="test", data_dir=str(tmp/"d"), database_url=f"sqlite:///{tmp}/b.sqlite",
        skills_dir=str(ROOT/"skills"), allowed_data_roots=str(tmp), llm_provider="disabled",
        llm_base_url="", llm_model="", llm_api_key="")
    init_runtime(s)
    p = create_project("ptybench")
    app = BenchApp(settings=s, project=p)
    app.run(mouse=True)

main()
"""


def measure_pty(count: int, events_count: int = 12) -> dict[str, Any]:
    import fcntl
    import pty
    import select
    import signal
    import struct
    import termios

    tmp = Path(tempfile.mkdtemp(prefix="bioa_pty_"))
    child = tmp / "child.py"
    child.write_text(_CHILD_CODE, encoding="utf-8")
    ready = tmp / "ready.txt"
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - child process
        env = dict(os.environ)
        env.update(
            {
                "TERM": "xterm-256color",
                "COLORTERM": "truecolor",
                "BIOA_BENCH_ROOT": str(ROOT),
                "BIOA_BENCH_N": str(count),
                "BIOA_BENCH_READY": str(ready),
            }
        )
        os.execve(sys.executable, [sys.executable, str(child)], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))

    def read_quiet(quiet: float, timeout: float) -> bytes:
        buf = bytearray()
        start = time.monotonic()
        last: float | None = None
        while time.monotonic() - start < timeout:
            r, _, _ = select.select([fd], [], [], 0.01)
            if r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                last = time.monotonic()
            elif last is not None and time.monotonic() - last >= quiet:
                break
        return bytes(buf)

    result: dict[str, Any] = {"messages": count, "mode": "pty"}
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            read_quiet(0.05, 0.25)
        if not ready.exists():
            raise RuntimeError("PTY child did not become ready")
        read_quiet(0.4, 5.0)
        time.sleep(1.0)
        read_quiet(0.2, 1.0)
        latencies: list[float] = []
        sizes: list[int] = []
        for _ in range(events_count):
            os.write(fd, b"\x1b[<64;20;15M")
            t0 = time.monotonic()
            buf = bytearray()
            last = None
            end = t0 + 3.0
            while time.monotonic() < end:
                r, _, _ = select.select([fd], [], [], 0.005)
                if r:
                    try:
                        data = os.read(fd, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    last = time.monotonic()
                    buf += data
                elif last is not None and time.monotonic() - last >= 0.06:
                    break
                elif last is None and time.monotonic() - t0 > 2.0:
                    break
            latencies.append((last - t0) * 1000 if last else 2000.0)
            sizes.append(len(buf))
            time.sleep(0.08)
        result["wheel_latency_ms"] = {
            "median": _pct(latencies, 0.5),
            "p95": _pct(latencies, 0.95),
            "max": round(max(latencies), 3),
        }
        result["wheel_output_bytes_median"] = _pct([float(s) for s in sizes], 0.5)
    finally:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--messages", type=int, nargs="+", default=[60, 200, 500]
    )
    parser.add_argument("--json", metavar="PATH", default=None)
    parser.add_argument("--pty", action="store_true", help="also measure real PTY scroll")
    parser.add_argument("--pty-events", type=int, default=12)
    args = parser.parse_args(argv)

    results: list[dict[str, Any]] = []
    if not args.pty:
        for count in args.messages:
            row = asyncio.run(measure_headless(count))
            results.append(row)
            print(json.dumps(row, ensure_ascii=False))
    else:
        for count in args.messages:
            row = measure_pty(count, events_count=args.pty_events)
            results.append(row)
            print(json.dumps(row, ensure_ascii=False))

    if args.json:
        Path(args.json).write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
