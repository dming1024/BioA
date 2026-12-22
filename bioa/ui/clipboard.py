"""Clipboard helpers for the TUI.

Textual's ``App.copy_to_clipboard`` emits an OSC 52 escape sequence, which
works in many modern terminals (including over SSH). Some terminals/desktop
sessions ignore OSC 52, so we additionally try native clipboard commands when
a display server is available.
"""

from __future__ import annotations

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


def copy_text(app: Any, text: str) -> bool:
    """Copy text via Textual/OSC 52 and best-effort system clipboard tools."""
    if not text:
        return False
    copied = False
    try:
        app.copy_to_clipboard(text)
        copied = True
    except Exception:
        pass
    try:
        if copy_to_system_clipboard(text):
            copied = True
    except Exception:
        pass
    return copied
