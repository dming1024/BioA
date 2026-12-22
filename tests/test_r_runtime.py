"""Tests for R runtime detection, installation guidance and missing-R behavior."""

from __future__ import annotations

import csv
from pathlib import Path
from types import SimpleNamespace

import pytest

from bioa.core.config import Settings
from bioa.execution import r_runtime as rr
from bioa.execution.runner import ExecutionError, run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _write_data(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with (root / "counts.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", "S1", "S2", "S3", "S4"])
        for i in range(1, 21):
            w.writerow([f"g{i:02d}", 10 + i, 12 + i, 30 + i, 32 + i])
    with (root / "group.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in ("S1", "S2"):
            w.writerow([s, "control"])
        for s in ("S3", "S4"):
            w.writerow([s, "treated"])


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots="",
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def test_install_commands_cover_platforms(monkeypatch):
    def fake_which(name):
        return f"/usr/bin/{name}" if name in {"apt-get", "dnf", "brew", "apk"} else None

    monkeypatch.setattr(rr.shutil, "which", fake_which)
    debian = rr.install_commands("debian")
    assert any("apt-get" in cmd and "r-base-dev" in cmd for cmd in debian)
    rhel = rr.install_commands("rhel")
    assert any("dnf" in cmd and "R-devel" in cmd for cmd in rhel)
    mac = rr.install_commands("macos")
    assert any("brew install r" in cmd for cmd in mac)


def test_missing_r_message_contains_actionable_steps():
    msg = rr.reason_r_missing_message("debian")
    assert "Rscript" in msg
    assert "BioA --install-r" in msg
    assert "apt-get" in msg or "r-base" in msg
    assert "BioA --install-r-packages" in msg
    assert "BioA --doctor" in msg


def test_detect_r_runtime_request_distinguishes_packages():
    assert rr.detect_r_runtime_request("帮我安装 R")
    assert rr.detect_r_runtime_request("电脑没有 R 怎么办")
    assert rr.detect_r_runtime_request("install R runtime")
    assert not rr.detect_r_runtime_request("帮我安装 R 包 pROC")
    assert not rr.detect_r_runtime_request("安装 R 包 ggplot2 和 limma")
    assert not rr.detect_r_runtime_request("比较 treated 和 control 做差异分析")


def test_install_r_runtime_dry_run(monkeypatch):
    monkeypatch.setattr(
        rr.shutil,
        "which",
        lambda name: "/usr/bin/apt-get" if name == "apt-get" else None,
    )
    report = rr.install_r_runtime(
        dry_run=True,
        find_rscript=lambda: None,
        version_detector=lambda path: "R version 4.5.0",
        family="debian",
    )
    assert report.ok and report.dry_run and not report.already_present
    assert report.manager == "apt-get"
    assert any("apt-get" in cmd and "r-base" in cmd for cmd in report.commands)
    assert report.executed == []
    assert "dry-run" in report.detail


def test_install_r_runtime_already_present():
    report = rr.install_r_runtime(
        find_rscript=lambda: "/usr/bin/Rscript",
        version_detector=lambda path: "R version 4.5.3",
        family="debian",
    )
    assert report.ok and report.already_present
    assert "Rscript" in report.detail


def test_install_r_runtime_executes_and_verifies(monkeypatch):
    monkeypatch.setattr(
        rr.shutil,
        "which",
        lambda name: "/usr/bin/apt-get" if name == "apt-get" else None,
    )
    state = {"installed": False}

    def fake_runner(argv, **kwargs):
        state["installed"] = True
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    report = rr.install_r_runtime(
        runner=fake_runner,
        find_rscript=lambda: "/usr/bin/Rscript" if state["installed"] else None,
        version_detector=lambda path: "R version 4.5.3",
        family="debian",
    )
    assert report.ok
    assert report.executed
    assert any("apt-get" in cmd for cmd in report.executed)
    assert "Rscript" in report.detail


def test_install_r_runtime_reports_command_failure(monkeypatch):
    monkeypatch.setattr(
        rr.shutil,
        "which",
        lambda name: "/usr/bin/apt-get" if name == "apt-get" else None,
    )

    def fake_runner(argv, **kwargs):
        return SimpleNamespace(returncode=100, stdout="", stderr="E: Unable to locate package r-base")

    report = rr.install_r_runtime(
        runner=fake_runner,
        find_rscript=lambda: None,
        family="debian",
    )
    assert not report.ok
    assert "Unable to locate package" in (report.error or "")
    assert "--install-r" in rr.format_r_install_report(report)


def test_runner_missing_rscript_raises_actionable_error(tmp_path):
    _write_data(tmp_path / "data")
    contract = discover(SKILLS_DIR).get("explore_data")
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "t")
    with pytest.raises(ExecutionError) as exc:
        run_skill(
            contract,
            inputs={
                "counts": tmp_path / "data" / "counts.csv",
                "group": tmp_path / "data" / "group.csv",
            },
            params={},
            workspace=ws,
            rscript="/nonexistent/Rscript-bioa-test",
        )
    text = str(exc.value)
    assert "R interpreter not found" in text
    assert "--install-r" in text


def test_chat_missing_r_guidance_and_proposal_warning(tmp_path, monkeypatch):
    monkeypatch.setattr("bioa.agent.project_chat.rscript_path", lambda: None)
    data_dir = tmp_path / "data"
    _write_data(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("no_r", str(data_dir))
    pid = project.id

    help_turn = send_message(pid, content="帮我安装 R", settings=settings)
    assert help_turn.intent == "r_runtime_help"
    assert help_turn.assistant and "--install-r" in help_turn.assistant
    assert "Rscript" in help_turn.assistant

    turn = send_message(
        pid,
        content="比较 treated 和 control 做差异分析，用 edger",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval"
    assert any("R 运行时" in w for w in (turn.proposal or {}).get("warnings", []))

    turn = send_message(pid, content="确认", settings=settings)
    assert turn.state == "failed"
    assert turn.message_type == "error"
    assert "--install-r" in turn.assistant
    assert "未检测到 R 运行时" in turn.assistant
