import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SK = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")
_APIKEY = re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)\S+")
_AUTH = re.compile(r"(?i)(authorization\s*[=:]\s*)\S+")


def redact(text: str) -> str:
    text = _SK.sub("[REDACTED]", text)
    text = _APIKEY.sub(r"\1[REDACTED]", text)
    text = _AUTH.sub(r"\1[REDACTED]", text)
    return text


def setup_logging(level: str = "INFO", log_dir: str = "data/logs") -> None:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    root = logging.getLogger("bioa")
    root.setLevel(level.upper())
    if root.handlers:
        return
    fh = RotatingFileHandler(
        Path(log_dir) / "bioa.log", maxBytes=10 * 1024 * 1024, backupCount=5
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)
    # File-only: a StreamHandler would corrupt the full-screen TUI.
