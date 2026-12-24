"""Clipboard helpers for the TUI.

Textual's ``App.copy_to_clipboard`` emits an OSC 52 escape sequence, which
works in many modern terminals (including over SSH). Some terminals/desktop
sessions ignore OSC 52, so we additionally try native clipboard commands when
a display server is available.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
from typing import Any

_TIMEOUT_SEC = 1.5


def _system_clipboard_commands() -> list[list[str]]:
    commands: list[list[str]] = []
    if sys.platform == "darwin":
        if shutil.which("pbcopy"):
            commands.append(["pbcopy"])
        return commands
    if os.name == "nt":
        for name in ("clip.exe", "clip"):
            if shutil.which(name):
                commands.append([name])
                break
        return commands
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        commands.append(["wl-copy"])
    if os.environ.get("DISPLAY"):
        if shutil.which("xclip"):
            commands.append(["xclip", "-selection", "clipboard"])
        if shutil.which("xsel"):
            commands.append(["xsel", "--clipboard", "--input"])
    return commands


def copy_to_system_clipboard(text: str) -> bool:
    """Try native clipboard tools; returns True if one accepted the text."""
    if not text:
        return False
    for command in _system_clipboard_commands():
        try:
            proc = subprocess.run(
                command,
                input=text,
                text=True,
                capture_output=True,
                timeout=_TIMEOUT_SEC,
                check=False,
            )
            if proc.returncode == 0:
                return True
        except subprocess.TimeoutExpired:
            # Tools like xclip may stay alive as the selection owner after
            # reading stdin; treat a timeout as "handed over".
            return True
        except OSError:
            continue
    return False


def _write_driver(app: Any, sequence: str) -> bool:
    driver = getattr(app, "_driver", None)
    if driver is None:
        return False
    try:
        driver.write(sequence)
        return True
    except Exception:
        return False


def copy_to_terminal_osc52(app: Any, text: str) -> bool:
    """Send OSC 52 in forms accepted by direct terminals, tmux and screen."""
    if not text:
        return False
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    wrote = False
    # Direct terminal (BEL-terminated is the most widely accepted form).
    try:
        app.copy_to_clipboard(text)
        wrote = True
    except Exception:
        pass
    wrote = _write_driver(app, f"\x1b]52;c;{encoded}\a") or wrote
    # tmux requires DCS passthrough around the OSC sequence.
    if os.environ.get("TMUX"):
        tmux_seq = f"\x1bPtmux;\x1b\x1b]52;c;{encoded}\a\x1b\\"
        wrote = _write_driver(app, tmux_seq) or wrote
    # Some terminals only accept ST (ESC \) as OSC terminator.
    wrote = _write_driver(app, f"\x1b]52;c;{encoded}\x1b\\") or wrote
    return wrote


def copy_text(app: Any, text: str) -> bool:
    """Copy text via Textual/OSC 52 and best-effort system clipboard tools."""
    if not text:
        return False
    copied = False
    try:
        copied = copy_to_terminal_osc52(app, text) or copied
    except Exception:
        pass
    try:
        if copy_to_system_clipboard(text):
            copied = True
    except Exception:
        pass
    return copied


def copy_with_fallback(app: Any, text: str, fallback_path: Any | None = None) -> dict[str, Any]:
    """Copy to clipboard and always keep a file fallback for terminals without OSC 52."""
    result: dict[str, Any] = {"terminal": False, "system": False, "fallback": None}
    if not text:
        return result
    try:
        result["terminal"] = copy_to_terminal_osc52(app, text)
    except Exception:
        result["terminal"] = False
    try:
        result["system"] = copy_to_system_clipboard(text)
    except Exception:
        result["system"] = False
    # Some apps/tests only expose the in-memory clipboard attribute.
    if getattr(app, "clipboard", None):
        result["terminal"] = True
    if fallback_path is not None:
        try:
            from pathlib import Path

            path = Path(fallback_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            result["fallback"] = str(path)
        except Exception:
            result["fallback"] = None
    return result
