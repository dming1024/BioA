"""Clipboard helpers for the TUI.

Textual's ``App.copy_to_clipboard`` emits an OSC 52 escape sequence, which
works in many modern terminals (including over SSH). Some terminals/desktop
sessions ignore OSC 52, so we additionally try native clipboard commands when
a display server is available.
"""

from __future__ import annotations

import base64
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("bioa.clipboard")

_TIMEOUT_SEC = 1.5
_WRITE_TIMEOUT_SEC = 0.5
# Clipboard owners that legitimately stay alive after consuming stdin while
# they serve the X11/Wayland selection.  Other helpers (pbcopy, clip.exe,
# tmux, custom commands) must exit; a timeout there is treated as failure.
_STAY_ALIVE_COMMANDS = {"wl-copy", "xclip", "xsel"}


def _system_clipboard_commands() -> list[list[str]]:
    commands: list[list[str]] = []
    override = os.environ.get("BIOA_CLIPBOARD_COMMAND", "").strip()
    if override:
        try:
            import shlex

            parts = shlex.split(override)
        except ValueError:
            parts = []
        if parts:
            commands.append(parts)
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
    # Inside tmux, store the text in tmux's own paste buffer as well. With
    # ``set-clipboard on`` tmux forwards this to the outer terminal, and even
    # without it ``<prefix> ]`` can paste anywhere inside tmux.
    if os.environ.get("TMUX") and shutil.which("tmux"):
        commands.append(["tmux", "load-buffer", "-w", "-"])
        commands.append(["tmux", "load-buffer", "-"])
    # Termux (Android terminal)
    if shutil.which("termux-clipboard-set"):
        commands.append(["termux-clipboard-set"])
    # WSL: clip.exe writes to the Windows clipboard.
    if shutil.which("clip.exe"):
        try:
            with open("/proc/version", "r", encoding="utf-8", errors="ignore") as fh:
                if "microsoft" in fh.read().lower():
                    commands.append(["clip.exe"])
        except OSError:
            pass
    return commands


_DETACHED_COPY_PROCS: list[subprocess.Popen[Any]] = []


def copy_to_system_clipboard(text: str) -> bool:
    """Try native clipboard tools; returns True if one accepted the text.

    All helpers are launched with an argv list (never a shell), a bounded
    timeout, and captured stderr/return code.  Tools such as ``xclip``/``xsel``
    stay alive as the X selection owner after reading stdin; those are
    detached after a short wait instead of blocking the UI thread (and never
    killed, which would drop the clipboard).  Other helpers that hang are
    killed and reported as failures.  The copied text is never logged.
    """
    if not text:
        return False
    for command in _system_clipboard_commands():
        if not command:
            continue
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            logger.debug("clipboard helper failed to start: %s", exc)
            continue
        try:
            _stdout, stderr = proc.communicate(
                input=text, timeout=_WRITE_TIMEOUT_SEC
            )
        except subprocess.TimeoutExpired:
            name = os.path.basename(str(command[0]))
            if name in _STAY_ALIVE_COMMANDS:
                # Still running as the clipboard owner: hand-off succeeded.
                for stream in (proc.stdin, proc.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:
                        pass
                _DETACHED_COPY_PROCS[:] = [
                    p for p in _DETACHED_COPY_PROCS if p.poll() is None
                ]
                _DETACHED_COPY_PROCS.append(proc)
                return True
            logger.debug(
                "clipboard helper timed out (%s), killing", name or command[0]
            )
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.communicate(timeout=0.2)
            except Exception:
                pass
            continue
        except (OSError, ValueError) as exc:
            logger.debug("clipboard helper communicate failed: %s", exc)
            try:
                proc.kill()
            except Exception:
                pass
            continue
        if proc.returncode == 0:
            return True
        logger.debug(
            "clipboard helper %s exited with %s: %s",
            os.path.basename(str(command[0])),
            proc.returncode,
            (stderr or "").strip()[:200],
        )
    return False


def clipboard_diagnostics() -> dict[str, Any]:
    """Return user-facing clipboard capability details (for /terminal)."""
    try:
        commands = [" ".join(cmd) for cmd in _system_clipboard_commands() if cmd]
    except Exception:
        commands = []
    return {
        "osc52_likely": terminal_likely_supports_osc52(),
        "osc52_disabled": osc52_disabled(),
        "write_commands": commands,
    }


def _system_clipboard_read_commands() -> list[list[str]]:
    """Native commands to read the OS clipboard, in preference order."""
    commands: list[list[str]] = []
    override = os.environ.get("BIOA_CLIPBOARD_READ_COMMAND", "").strip()
    if override:
        try:
            import shlex

            parts = shlex.split(override)
        except ValueError:
            parts = []
        if parts:
            commands.append(parts)
    if sys.platform == "darwin":
        if shutil.which("pbpaste"):
            commands.append(["pbpaste"])
        return commands
    if os.name == "nt":
        for name in ("powershell.exe", "powershell"):
            if shutil.which(name):
                commands.append(
                    [
                        name,
                        "-NoProfile",
                        "-Command",
                        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw",
                    ]
                )
                break
        return commands
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        commands.append(["wl-paste", "--no-newline"])
    if os.environ.get("DISPLAY"):
        if shutil.which("xclip"):
            commands.append(["xclip", "-selection", "clipboard", "-o"])
        if shutil.which("xsel"):
            commands.append(["xsel", "--clipboard", "--output"])
    if os.environ.get("TMUX") and shutil.which("tmux"):
        commands.append(["tmux", "show-buffer"])
    if shutil.which("termux-clipboard-get"):
        commands.append(["termux-clipboard-get"])
    # WSL: powershell.exe can read the Windows clipboard.
    if shutil.which("powershell.exe"):
        try:
            with open("/proc/version", "r", encoding="utf-8", errors="ignore") as fh:
                if "microsoft" in fh.read().lower():
                    commands.append(
                        [
                            "powershell.exe",
                            "-NoProfile",
                            "-Command",
                            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw",
                        ]
                    )
        except OSError:
            pass
    return commands


def read_system_clipboard() -> str | None:
    """Read clipboard text through native tools; returns None when unavailable."""
    for command in _system_clipboard_read_commands():
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_SEC,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    return None


def read_text(app: Any = None) -> str | None:
    """Read pasteable text from the OS clipboard, falling back to app clipboard."""
    try:
        text = read_system_clipboard()
    except Exception:
        text = None
    if text:
        return text
    if app is not None:
        try:
            internal = getattr(app, "clipboard", None)
            if internal:
                return str(internal)
        except Exception:
            pass
    return None


@dataclass(frozen=True)
class CopyOutcome:
    """Where a copy request was delivered.

    ``terminal`` means an OSC 52 escape sequence was handed to the terminal
    driver (or internally synced); it is *not* proof that the terminal accepted
    OSC 52.  ``system`` means a native clipboard helper (xclip/wl-copy/pbcopy/
    ...) reported success.  ``internal`` means BioA's own in-app clipboard was
    updated.  ``backend`` is the selected transport for diagnostics.
    """

    terminal: bool = False
    system: bool = False
    internal: bool = False
    backend: str | None = None


def osc52_disabled() -> bool:
    """Whether OSC 52 clipboard writes are disabled by configuration."""
    value = os.environ.get("BIOA_OSC52", "").strip().lower()
    return value in ("0", "false", "no", "off", "disable", "disabled")


# Environment markers of terminals known to implement OSC 52 themselves.  When
# one of these is present we trust the terminal sequence; elsewhere (notably
# SSH clients such as MobaXterm, PuTTY or Xshell which silently drop OSC 52)
# the TUI switches to terminal-native selection so copy/paste keeps working.
_OSC52_TERM_PROGRAMS = {
    "iterm.app",
    "wezterm",
    "ghostty",
    "kitty",
    "vscode",
    "windows_terminal",
    "windows terminal",
}
_OSC52_TERM_SUBSTRINGS = (
    "kitty",
    "wezterm",
    "ghostty",
    "alacritty",
    "foot",
    "contour",
)


def terminal_likely_supports_osc52() -> bool:
    """Best-effort check whether the terminal itself handles OSC 52."""
    env = os.environ
    if (
        env.get("KITTY_WINDOW_ID")
        or env.get("WEZTERM_EXECUTABLE")
        or env.get("GHOSTTY_RESOURCES_DIR")
        or env.get("ITERM_SESSION_ID")
        or env.get("WT_SESSION")
    ):
        return True
    if env.get("TERM_PROGRAM", "").strip().lower() in _OSC52_TERM_PROGRAMS:
        return True
    if env.get("LC_TERMINAL", "").strip().lower() in ("iterm2", "wezterm"):
        return True
    term = env.get("TERM", "").strip().lower()
    if any(hint in term for hint in _OSC52_TERM_SUBSTRINGS):
        return True
    # Inside tmux/screen OSC 52 depends on passthrough/outer-terminal support;
    # do not assume it works.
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


def _flush_driver(app: Any) -> None:
    driver = getattr(app, "_driver", None)
    flush = getattr(driver, "flush", None)
    if callable(flush):
        try:
            flush()
        except Exception:
            pass


def _osc52_sequence(encoded: str) -> str:
    """Build exactly one well-formed OSC 52 clipboard sequence.

    Mixing BEL- and ST-terminated copies in one stream breaks terminals that
    only finish an OSC string on ST: they swallow both copies into a single
    malformed sequence and the clipboard is never set.  So pick one form.
    ``BIOA_OSC52_TERMINATOR=bel|st`` can force a terminator; the standard
    ECMA-48 ST is the default and BEL remains available for older clients.
    """
    prefer = os.environ.get("BIOA_OSC52_TERMINATOR", "").strip().lower()
    use_bel = prefer in ("bel", "bell", "a", "\\a", "\\x07")
    if prefer in ("st", "esc", "\\x1b\\\\"):
        use_bel = False
    osc = f"\x1b]52;c;{encoded}" + ("\x07" if use_bel else "\x1b\\")
    if os.environ.get("TMUX"):
        # tmux requires DCS passthrough around the OSC sequence.
        return f"\x1bPtmux;\x1b\x1b]52;c;{encoded}\x07\x1b\\"
    term = os.environ.get("TERM", "").lower()
    if os.environ.get("STY") or term.startswith("screen"):
        return f"\x1bP\x1b]52;c;{encoded}\x07\x1b\\"
    return osc


def _sync_app_clipboard(app: Any, text: str) -> bool:
    """Keep BioA's in-app clipboard in sync without emitting a second OSC 52."""
    if hasattr(app, "_clipboard"):
        try:
            app._clipboard = text
            return True
        except Exception:
            pass
    copier = getattr(app, "copy_to_clipboard", None)
    if callable(copier):
        try:
            copier(text)
            return True
        except Exception:
            pass
    return False


def copy_to_terminal_osc52(app: Any, text: str) -> bool:
    """Send one OSC 52 sequence (wrapped for tmux/screen) to the terminal."""
    if not text:
        return False
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    synced = _sync_app_clipboard(app, text)
    wrote = _write_driver(app, _osc52_sequence(encoded))
    if wrote:
        # Flush so the escape sequence leaves the writer thread immediately.
        _flush_driver(app)
    return wrote or synced


def copy_text_detailed(app: Any, text: str) -> CopyOutcome:
    """Copy text using the best available backend.

    Priority: native system clipboard helper (xclip/wl-copy/pbcopy/clip.exe/
    tmux/...) first, then OSC 52 when not disabled (``BIOA_OSC52=0``).  The
    in-app clipboard is always synchronized so in-app paste keeps working.
    """
    if not text:
        return CopyOutcome()
    system = False
    try:
        system = copy_to_system_clipboard(text)
    except Exception:
        logger.debug("system clipboard copy failed", exc_info=True)
        system = False
    if system:
        internal = False
        try:
            internal = _sync_app_clipboard(app, text) or bool(
                getattr(app, "_clipboard", None)
            ) or bool(getattr(app, "clipboard", None))
        except Exception:
            pass
        return CopyOutcome(
            terminal=False, system=True, internal=internal, backend="system"
        )
    terminal = False
    internal = False
    if not osc52_disabled():
        try:
            terminal = copy_to_terminal_osc52(app, text)
        except Exception:
            logger.debug("OSC 52 copy failed", exc_info=True)
            terminal = False
    else:
        try:
            internal = _sync_app_clipboard(app, text)
        except Exception:
            internal = False
    try:
        internal = internal or bool(getattr(app, "_clipboard", None)) or bool(
            getattr(app, "clipboard", None)
        )
    except Exception:
        pass
    backend = (
        "osc52"
        if terminal and not osc52_disabled()
        else "internal"
        if internal or terminal
        else None
    )
    return CopyOutcome(
        terminal=terminal, system=False, internal=internal, backend=backend
    )


def copy_text(app: Any, text: str) -> bool:
    """Copy text via native helper, OSC 52 (if enabled) and in-app clipboard."""
    outcome = copy_text_detailed(app, text)
    return outcome.system or outcome.terminal or outcome.internal
