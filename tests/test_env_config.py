"""Tests for deployment environment configuration helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path

from bioa.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_settings_environment_fields():
    s = Settings(env="test", llm_provider="disabled")
    assert s.pkg_backend == "auto"
    assert s.auto_install_r_packages is True
    s2 = Settings(
        env="test",
        llm_provider="disabled",
        pkg_backend="conda",
        auto_install_r_packages=False,
    )
    assert s2.pkg_backend == "conda"
    assert s2.auto_install_r_packages is False


def test_install_script_supports_conda_backend_and_has_valid_syntax():
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "--conda" in text
    assert "BIOA_CONDA_ENV" in text
    assert "python -m bioa --install-r-packages" in text
    proc = subprocess.run(
        ["bash", "-n", str(ROOT / "install.sh")],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    help_proc = subprocess.run(
        ["bash", str(ROOT / "install.sh"), "--help"],
        capture_output=True,
        text=True,
    )
    assert help_proc.returncode == 0
    assert "--conda" in help_proc.stdout


def test_dockerfile_and_dockerignore_present():
    dockerfile = ROOT / "Dockerfile"
    ignore = ROOT / ".dockerignore"
    assert dockerfile.is_file()
    assert ignore.is_file()
    text = dockerfile.read_text(encoding="utf-8")
    assert "conda" in text.lower()
    assert "BIOA_DATA_DIR" in text
    assert "skills" in text
    ignored = ignore.read_text(encoding="utf-8")
    assert ".env" in ignored
    assert ".venv" in ignored
