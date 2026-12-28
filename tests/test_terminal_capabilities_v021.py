"""Phase 3 regression tests: terminal capabilities, probe safety, diagnostics."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from PIL import Image

from bioa.core.config import Settings
from bioa.services import create_project, init_runtime
from bioa.ui import terminal_image as ti
from bioa.ui.tui import BioAApp
from bioa.ui.widgets import SystemMessage, TerminalImage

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


def _make_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (200, 120), (60, 140, 220)).save(path)
    return path


def test_terminal_capabilities_precedence_and_conservative_fallback(caplog):
    caps = ti.detect_terminal_capabilities({"TERM": "xterm-256color"})
    assert caps.selected_image_protocol == "halfblock"
    assert caps.detection_source == "fallback"

    caps = ti.detect_terminal_capabilities({"TERM": "xterm-kitty"})
    assert caps.selected_image_protocol == "kitty"
    assert caps.detection_source == "heuristic"
    assert caps.supports_kitty is True

    # tmux is conservative even when TERM looks like Kitty.
    caps = ti.detect_terminal_capabilities(
        {"TERM": "xterm-kitty", "TMUX": "/tmp/tmux-1,1,0"}
    )
    assert caps.is_tmux is True
    assert caps.selected_image_protocol == "halfblock"
    assert caps.detection_source == "fallback"

    # A probe result overrides the local heuristic on non-tmux terminals.
    caps = ti.detect_terminal_capabilities(
        {"TERM": "xterm", "BIOA_DETECTED_IMAGE_PROTOCOL": "sixel"}
    )
    assert caps.selected_image_protocol == "sixel"
    assert caps.detection_source == "probe"

    # SSH never trusts server-side TERM/TERM_PROGRAM heuristics alone.
    caps = ti.detect_terminal_capabilities(
        {"TERM": "xterm-kitty", "SSH_TTY": "/dev/pts/1"}
    )
    assert caps.is_ssh is True
    assert caps.selected_image_protocol == "halfblock"
    assert caps.detection_source == "fallback"

    # But explicit configuration always wins (even over SSH/tmux).
    caps = ti.detect_terminal_capabilities(
        {
            "TERM": "xterm-kitty",
            "SSH_TTY": "/dev/pts/1",
            "TMUX": "/tmp/tmux-1,1,0",
            "BIOA_IMAGE_PROTOCOL": "kitty",
        }
    )
    assert caps.selected_image_protocol == "kitty"
    assert caps.detection_source == "override"

    # Explicit auto falls back to normal detection.
    caps = ti.detect_terminal_capabilities(
        {"TERM": "xterm-kitty", "BIOA_IMAGE_PROTOCOL": "auto"}
    )
    assert caps.selected_image_protocol == "kitty"
    assert caps.detection_source == "heuristic"

    # Invalid values warn and fall back to halfblock.
    ti._INVALID_OVERRIDE_WARNED.clear()
    with caplog.at_level(logging.WARNING, logger="bioa.terminal_image"):
        caps = ti.detect_terminal_capabilities(
            {"TERM": "xterm-kitty", "BIOA_IMAGE_PROTOCOL": "bogus-protocol"}
        )
    assert caps.selected_image_protocol == "halfblock"
    assert caps.detection_source == "fallback"
    assert "invalid" in str(caps.note).lower()
    assert any("bogus-protocol" in rec.message for rec in caplog.records)


def _fake_tty(monkeypatch, reads, *, precheck_ready=False):
    calls: dict[str, object] = {"writes": [], "restored": []}
    ready_queue = list(reads)
    select_calls = {"n": 0}

    def fake_select(r, w, x, timeout):
        select_calls["n"] += 1
        if select_calls["n"] == 1:
            return ([10], [], []) if precheck_ready else ([], [], [])
        if ready_queue:
            return ([10], [], [])
        return ([], [], [])

    def fake_read(fd, size):
        if not ready_queue:
            raise OSError
        return ready_queue.pop(0)

    def fake_write(fd, data):
        calls["writes"].append((fd, data))
        return len(data)

    monkeypatch.setattr(ti, "_termios_inputs", lambda: (10, 11, None, None))
    monkeypatch.setattr(ti.termios, "tcgetattr", lambda fd: ["orig-attr"])
    monkeypatch.setattr(
        ti.termios,
        "tcsetattr",
        lambda fd, when, attrs: calls["restored"].append((fd, when, attrs)),
    )
    monkeypatch.setattr(ti.tty, "setcbreak", lambda fd: None)
    monkeypatch.setattr(ti.select, "select", fake_select)
    monkeypatch.setattr(ti.os, "read", fake_read)
    monkeypatch.setattr(ti.os, "write", fake_write)
    return calls


def test_probe_detects_kitty_and_preserves_typed_input(monkeypatch):
    for name in ("BIOA_IMAGE_PROTOCOL", "BIOA_TERMINAL_IMAGE_PROTOCOL", "TMUX", "STY"):
        monkeypatch.delenv(name, raising=False)
    ti._PROBE_DONE = False
    ti._clear_probe_pending_input()
    calls = _fake_tty(
        monkeypatch,
        reads=[b"\x1b_Gi=31;OK\x1b\\\x1b[?62;4cabc"],
    )
    assert ti.probe_image_protocol(timeout=0.05) == "kitty"
    assert calls["writes"], "probe query should be written"
    assert calls["restored"] and calls["restored"][0][2] == ["orig-attr"]
    # User keystrokes received during the probe are not swallowed.
    assert ti.take_probe_pending_input() == "abc"
    assert ti.take_probe_pending_input() == ""


def test_probe_detects_sixel_from_da1(monkeypatch):
    for name in ("BIOA_IMAGE_PROTOCOL", "BIOA_TERMINAL_IMAGE_PROTOCOL", "TMUX", "STY"):
        monkeypatch.delenv(name, raising=False)
    ti._PROBE_DONE = False
    # Ready chunk once, then timeout (not ready).
    calls: dict[str, object] = {"writes": []}
    ready_queue = [b"\x1b[?62;4c"]
    select_calls = {"n": 0}

    def fake_select(r, w, x, timeout):
        select_calls["n"] += 1
        if select_calls["n"] == 1:
            return ([], [], [])
        return ([10], [], []) if ready_queue else ([], [], [])

    monkeypatch.setattr(ti, "_termios_inputs", lambda: (10, 11, None, None))
    monkeypatch.setattr(ti.termios, "tcgetattr", lambda fd: ["orig"])
    monkeypatch.setattr(ti.termios, "tcsetattr", lambda fd, when, attrs: None)
    monkeypatch.setattr(ti.tty, "setcbreak", lambda fd: None)
    monkeypatch.setattr(ti.select, "select", fake_select)
    monkeypatch.setattr(
        ti.os, "read", lambda fd, size: ready_queue.pop(0) if ready_queue else b""
    )
    monkeypatch.setattr(ti.os, "write", lambda fd, data: calls["writes"].append(data) or len(data))
    assert ti.probe_image_protocol(timeout=0.02) == "sixel"


def test_probe_skips_when_input_pending_or_inside_tmux(monkeypatch):
    for name in ("BIOA_IMAGE_PROTOCOL", "BIOA_TERMINAL_IMAGE_PROTOCOL", "TMUX", "STY"):
        monkeypatch.delenv(name, raising=False)
    ti._PROBE_DONE = False
    calls = _fake_tty(monkeypatch, reads=[b"typed"], precheck_ready=True)
    assert ti.probe_image_protocol(timeout=0.05) is None
    assert calls["writes"] == []

    monkeypatch.setenv("TMUX", "/tmp/tmux-1,1,0")
    ti._PROBE_DONE = False
    calls = _fake_tty(monkeypatch, reads=[b"\x1b_Gi=31;OK\x1b\\"])
    assert ti.probe_image_protocol(timeout=0.05) is None
    assert calls["writes"] == []


@pytest.mark.asyncio
async def test_view_rejects_image_outside_allowed_roots(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir(parents=True, exist_ok=True)
    project = create_project("view_allowlist_v021", str(allowed_dir))
    allowed_image = _make_png(allowed_dir / "ok.png")
    outside_dir = tmp_path / "outside"
    outside_image = _make_png(outside_dir / "secret.png")
    app = BioAApp(settings=settings, project=project)
    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.pause()
        image, error = await app._resolve_view_image(str(allowed_image))
        assert image is not None and Path(image["path"]) == allowed_image.resolve()
        assert error is None
        image2, error2 = await app._resolve_view_image(str(outside_image))
        assert image2 is None
        assert error2 and "不在已授权目录内" in error2
        non_image = tmp_path / "allowed" / "notes.txt"
        non_image.write_text("not an image")
        image3, error3 = await app._resolve_view_image(str(non_image))
        assert image3 is None and error3 and "不是图片文件" in error3


@pytest.mark.asyncio
async def test_probe_pending_input_is_restored_to_composer(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("probe_pending_v021")
    ti._clear_probe_pending_input()
    ti._PROBE_PENDING_INPUT = "typed-ahead 中文"
    app = BioAApp(settings=settings, project=project)
    try:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            assert app.composer.text == "typed-ahead 中文"
    finally:
        ti._clear_probe_pending_input()


@pytest.mark.asyncio
async def test_terminal_diagnostics_command_and_image_caption(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("terminal_diag_v021")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.setenv("TERM", "xterm-kitty")
    app = BioAApp(settings=settings, project=project)
    image = _make_png(tmp_path / "figure.png")
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await app._handle_command("/terminal")
        await pilot.pause(0.05)
        texts = [
            c.plain_text()
            for c in app.conversation.children
            if isinstance(c, SystemMessage)
        ]
        assert any(
            "图片协议" in t and "kitty" in t and "剪贴板" in t and "OSC 52" in t
            for t in texts
        )

        widget = TerminalImage(
            {"path": str(image), "name": "figure.png", "width": 40, "max_height": 12}
        )
        await app.conversation.mount(widget)
        deadline = 0
        while "▀" not in widget.content.plain and deadline < 60:
            await pilot.pause(0.05)
            deadline += 1
        plain = widget.content.plain
        assert "▀" in plain
        assert "PNG 200×120" in plain
        assert "KB" in plain or "B" in plain
        widget.enable_halfblock_fallback(note="测试降级原因")
        for _ in range(40):
            if "测试降级原因" in widget.content.plain:
                break
            await pilot.pause(0.05)
        assert "测试降级原因" in widget.content.plain
