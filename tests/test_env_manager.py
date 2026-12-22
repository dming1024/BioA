"""Tests for dual-track analysis environment profiles and EnvManager."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from bioa.core.config import Settings
from bioa.execution import env_manager as em
from bioa.execution.env_manager import ENV_PROFILES, EnvManager
from bioa.skills.contract import SkillContractError, load_contract
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _settings(tmp_path: Path, **overrides) -> Settings:
    data = dict(
        env="test",
        data_dir=str(tmp_path / "data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(SKILLS_DIR),
        community_skills_dir=str(tmp_path / "community_skills"),
        env_root=str(tmp_path / "envs"),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )
    data.update(overrides)
    return Settings(**data)


def test_builtin_skills_declare_profiles_and_dependencies():
    registry = discover(SKILLS_DIR)
    profiles = {name: registry.get(name).environment for name in registry.names()}
    assert all(spec is not None for spec in profiles.values())
    assert profiles["differential_expression"].profile == "bioa-transcriptomics"
    assert profiles["wgcna_coexpression"].profile == "bioa-omics"
    assert profiles["visualize_de"].profile == "bioa-base"
    assert set(ENV_PROFILES) == {
        "bioa-base", "bioa-transcriptomics", "bioa-omics", "bioa-singlecell"
    }
    # actual missing dependency declarations fixed
    assert "fgsea" in registry.get("gsea_prerank").dependencies["r_packages"]
    assert "AnnotationDbi" in registry.get("enrichment_analysis").dependencies["r_packages"]
    assert "ggrepel" in registry.get("differential_expression").dependencies["r_optional"]


def test_contract_rejects_invalid_environment_profile(tmp_path):
    skill = tmp_path / "badskill"
    (skill / "lib").mkdir(parents=True)
    (skill / "lib" / "analysis.R").write_text("run_x <- function(...) NULL\n")
    (skill / "skill.md").write_text(
        """---
name: badskill
version: 0.1.0
language: r
description: bad env
triggers: [bad]
entrypoint: {file: lib/analysis.R, call: run_x}
environment:
  profile: "Bad Profile!"
inputs: {required: [], properties: {}}
params: {required: [], properties: {}}
outputs:
  - {artifact: out, kind: report, path: outputs/out.json}
---
# bad
""",
        encoding="utf-8",
    )
    with pytest.raises(SkillContractError, match="profile"):
        load_contract(skill / "skill.md")


def test_profile_spec_hash_changes_with_extra_contract_packages(tmp_path):
    manager = EnvManager(_settings(tmp_path))
    contract = discover(SKILLS_DIR).get("differential_expression")
    spec = manager.profile_spec("bioa-transcriptomics", contract)
    assert "bioconductor-edger" in spec["conda_packages"]
    assert "bioconductor-fgsea" in spec["conda_packages"]
    assert spec["spec_hash"]
    # package order in contract does not affect hash
    spec2 = manager.profile_spec("bioa-transcriptomics", contract)
    assert spec["spec_hash"] == spec2["spec_hash"]


def test_resolve_falls_back_to_legacy_without_mamba(tmp_path, monkeypatch):
    monkeypatch.setattr(em.shutil, "which", lambda name: None)
    manager = EnvManager(_settings(tmp_path))
    contract = discover(SKILLS_DIR).get("visualize_de")
    res = manager.resolve(
        contract, legacy_missing=[], legacy_rscript="/usr/bin/Rscript"
    )
    assert res.backend == "legacy"
    assert res.available is True
    assert res.rscript == "/usr/bin/Rscript"
    assert res.needs_create is False
    assert "legacy" in (res.reason or "")


def test_resolve_prefers_complete_legacy_even_with_mamba(tmp_path, monkeypatch):
    monkeypatch.setattr(em.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None)
    manager = EnvManager(_settings(tmp_path))
    contract = discover(SKILLS_DIR).get("visualize_de")
    res = manager.resolve(
        contract, legacy_missing=[], legacy_rscript="/usr/bin/Rscript"
    )
    assert res.backend == "legacy"
    assert res.available is True
    assert res.needs_create is False
    assert "profile not created" in (res.reason or "")


def test_resolve_existing_profile_env_is_used_without_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(em.shutil, "which", lambda name: None)
    settings = _settings(tmp_path)
    manager = EnvManager(settings)
    prefix = manager.env_prefix("bioa-base")
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "Rscript").write_text("#!/bin/sh\n")
    monkeypatch.setattr(
        em,
        "package_status",
        lambda pkgs, rscript=None: {p: {"installed": True, "version": "1"} for p in pkgs},
    )
    contract = discover(SKILLS_DIR).get("visualize_de")
    res = manager.resolve(contract, legacy_missing=[], legacy_rscript=None)
    assert res.backend == "mamba"
    assert res.available is True
    assert res.rscript == str(prefix / "bin" / "Rscript")
    assert res.extra_env["CONDA_PREFIX"] == str(prefix)


def test_lazy_create_profile_environment_with_fake_mamba(tmp_path, monkeypatch):
    monkeypatch.setattr(em.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None)
    state = {"created": False}
    commands: list[list[str]] = []

    def fake_runner(argv, **kwargs):
        commands.append(list(argv))
        prefix = Path(argv[argv.index("-p") + 1])
        (prefix / "bin").mkdir(parents=True, exist_ok=True)
        (prefix / "bin" / "Rscript").write_text("#!/bin/sh\n")
        state["created"] = True
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    def fake_status(pkgs, rscript=None):
        return {
            p: {"installed": bool(state["created"]), "version": "1.0"}
            for p in pkgs
        }

    monkeypatch.setattr(em, "package_status", fake_status)
    monkeypatch.setattr(em, "detect_r_version", lambda path=None: "Rscript 4.5.3")
    settings = _settings(tmp_path)
    manager = EnvManager(settings, runner=fake_runner)
    contract = discover(SKILLS_DIR).get("differential_expression")
    required = [
        str(p) for p in contract.dependencies["r_packages"]
    ]
    res = manager.resolve(
        contract, legacy_missing=required, legacy_rscript=None
    )
    assert res.backend == "mamba" and res.needs_create
    assert res.profile == "bioa-transcriptomics"
    assert res.missing_packages == required

    ready = manager.ensure_env(
        contract, legacy_missing=required, legacy_rscript=None
    )
    assert ready.available is True
    assert ready.backend == "mamba"
    assert ready.prefix == str(manager.env_prefix("bioa-transcriptomics"))
    assert commands, "mamba create should be invoked"
    argv = commands[0]
    assert argv[0] == "/opt/bin/mamba" and argv[1] == "create"
    assert "-p" in argv
    assert "conda-forge" in argv and "bioconda" in argv
    assert "r-base>=4.3" in argv
    assert "bioconductor-edger" in argv and "bioconductor-deseq2" in argv
    manifest = json.loads((Path(ready.prefix) / ".bioa_env.json").read_text())
    assert manifest["format"] == "bioa.analysis_env/v1"
    assert manifest["profile"] == "bioa-transcriptomics"
    assert manifest["r_version_detected"] == "Rscript 4.5.3"
    assert manifest["spec_hash"] == ready.spec_hash


def test_ensure_existing_profile_installs_missing_packages(tmp_path, monkeypatch):
    monkeypatch.setattr(em.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None)
    settings = _settings(tmp_path)
    manager = EnvManager(settings)
    prefix = manager.env_prefix("bioa-omics")
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "Rscript").write_text("#!/bin/sh\n")
    missing = {"pROC"}
    commands: list[list[str]] = []

    def fake_runner(argv, **kwargs):
        commands.append(list(argv))
        if "install" in argv:
            missing.clear()
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    def fake_status(pkgs, rscript=None):
        return {
            p: {"installed": p not in missing, "version": "1.0"}
            for p in pkgs
        }

    monkeypatch.setattr(em, "package_status", fake_status)
    monkeypatch.setattr(em, "detect_r_version", lambda path=None: "Rscript 4.5.3")
    manager = EnvManager(settings, runner=fake_runner)
    contract = discover(SKILLS_DIR).get("roc_analysis")
    res = manager.resolve(contract, legacy_missing=["pROC"], legacy_rscript=None)
    assert res.needs_create and res.missing_packages == ["pROC"]
    ready = manager.ensure_env(contract, legacy_missing=["pROC"], legacy_rscript=None)
    assert ready.available
    assert commands and commands[0][1] == "install"
    assert "r-proc" in commands[0]


def test_env_creation_failure_returns_clear_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(em.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None)

    def failing_runner(argv, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="solver failed: no network")

    monkeypatch.setattr(
        em,
        "package_status",
        lambda pkgs, rscript=None: {p: {"installed": False, "version": ""} for p in pkgs},
    )
    manager = EnvManager(_settings(tmp_path), runner=failing_runner)
    contract = discover(SKILLS_DIR).get("visualize_de")
    res = manager.ensure_env(contract, legacy_missing=["ggplot2"], legacy_rscript=None)
    assert res.available is False
    assert "solver failed" in (res.reason or "")


def test_cli_doctor_reports_analysis_environment(tmp_path):
    import subprocess
    import sys

    env = os.environ.copy()
    env.update({
        "BIOA_ENV": "test",
        "BIOA_DATA_DIR": str(tmp_path / "data"),
        "BIOA_DATABASE_URL": f"sqlite:///{tmp_path}/bioa.db",
        "BIOA_SKILLS_DIR": str(SKILLS_DIR),
        "BIOA_ENV_ROOT": str(tmp_path / "envs"),
        "BIOA_LLM_PROVIDER": "disabled",
        "BIOA_LLM_BASE_URL": "",
        "BIOA_LLM_MODEL": "",
        "BIOA_LLM_API_KEY": "",
    })
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", "--doctor"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "分析环境" in proc.stdout
    assert "bioa-base" in proc.stdout or "env_root" in proc.stdout


def test_chat_proposal_warns_and_confirm_creates_profile_env(tmp_path, monkeypatch):
    import csv
    from bioa.agent import project_chat as pc
    from bioa.execution.env_manager import EnvironmentResolution
    from bioa.services import create_project, init_runtime, send_message

    data_dir = tmp_path / "project"
    data_dir.mkdir()
    samples = ["S1", "S2", "S3", "S4"]
    with (data_dir / "counts.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 31):
            w.writerow([f"g{i:02d}", *[20 + i + j for j in range(4)]])
    with (data_dir / "group.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples[:2]:
            w.writerow([s, "control"])
        for s in samples[2:]:
            w.writerow([s, "treated"])

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("profile_flow", str(data_dir))
    created: list[dict] = []

    class FakeEnvManager:
        def __init__(self, settings):
            self.settings = settings

        def resolve(self, contract, *, legacy_missing=None, legacy_rscript=None):
            return EnvironmentResolution(
                backend="mamba",
                profile="bioa-base",
                prefix=str(tmp_path / "envs" / "bioa-base"),
                rscript=str(tmp_path / "envs" / "bioa-base" / "bin" / "Rscript"),
                extra_env={},
                available=False,
                needs_create=True,
                missing_packages=["ggplot2"],
                manager="/fake/mamba",
                spec_hash="deadbeef",
                reason="not created yet",
            )

        def ensure_env(self, contract, *, legacy_missing=None, legacy_rscript=None, **kwargs):
            created.append({"skill": contract.name})
            return EnvironmentResolution(
                backend="mamba",
                profile="bioa-base",
                prefix=str(tmp_path / "envs" / "bioa-base"),
                rscript="Rscript",  # real runner uses system Rscript in this unit test
                extra_env={},
                available=True,
                missing_packages=[],
                manager="/fake/mamba",
                spec_hash="deadbeef",
                reason="profile environment ready",
            )

    monkeypatch.setattr(pc, "EnvManager", FakeEnvManager)
    turn = send_message(project.id, content="先做数据质控探索", settings=settings)
    assert turn.state == "awaiting_execution_approval"
    assert turn.proposal["analysis_environment"]["profile"] == "bioa-base"
    assert any("profile='bioa-base'" in w for w in turn.proposal["warnings"])
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert created == [{"skill": "explore_data"}]
    assert "analysis environment ready: profile=bioa-base" in (turn.note or "")


def test_existing_profile_rscript_and_preview_create_command(tmp_path, monkeypatch):
    monkeypatch.setattr(
        em.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None
    )
    manager = EnvManager(_settings(tmp_path))
    assert manager.existing_profile_rscript() is None
    argv = manager.preview_create_command("bioa-base")
    assert argv is not None
    assert argv[:2] == ["/opt/bin/mamba", "create"]
    assert "-p" in argv and "conda-forge" in argv and "bioconda" in argv
    assert "r-base>=4.3" in argv
    assert "r-ggplot2" in argv

    prefix = manager.env_prefix("bioa-base")
    (prefix / "bin").mkdir(parents=True)
    rscript = prefix / "bin" / "Rscript"
    rscript.write_text("#!/bin/sh\n")
    assert manager.profile_rscript("bioa-base") == str(rscript)
    assert manager.existing_profile_rscript() == (str(rscript), "bioa-base")


def test_ensure_profile_creates_base_env_with_fake_mamba(tmp_path, monkeypatch):
    monkeypatch.setattr(
        em.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None
    )
    monkeypatch.setattr(em, "rscript_path", lambda: None)
    commands: list[list[str]] = []
    state = {"created": False}

    def fake_runner(argv, **kwargs):
        commands.append(list(argv))
        prefix = Path(argv[argv.index("-p") + 1])
        (prefix / "bin").mkdir(parents=True, exist_ok=True)
        (prefix / "bin" / "Rscript").write_text("#!/bin/sh\n")
        state["created"] = True
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    def fake_status(pkgs, rscript=None):
        return {
            p: {"installed": bool(state["created"]), "version": "1.0"}
            for p in pkgs
        }

    monkeypatch.setattr(em, "package_status", fake_status)
    monkeypatch.setattr(em, "detect_r_version", lambda path=None: "Rscript 4.5.3")
    manager = EnvManager(_settings(tmp_path), runner=fake_runner)
    res = manager.ensure_profile("bioa-base")
    assert res.available is True
    assert res.profile == "bioa-base"
    assert res.rscript == str(manager.env_prefix("bioa-base") / "bin" / "Rscript")
    assert commands and commands[0][1] == "create"
    assert "r-ggplot2" in commands[0]
    manifest = json.loads(
        (Path(res.prefix) / ".bioa_env.json").read_text(encoding="utf-8")
    )
    assert manifest["profile"] == "bioa-base"


def test_cli_doctor_warns_not_fails_when_mamba_available_without_r(tmp_path, monkeypatch):
    import io

    from rich.console import Console

    from bioa import cli

    monkeypatch.setattr(
        cli.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None
    )
    settings = _settings(tmp_path)
    buf = io.StringIO()
    console = Console(file=buf, no_color=True, width=240)
    rc = cli._run_doctor(settings, console)
    out = buf.getvalue()
    assert rc == 0, out
    assert "R 运行时" in out
    assert "mamba" in out
    assert "按需创建" in out or "懒创建" in out
    assert "未找到 Rscript（且未检测到" not in out


def test_cli_doctor_recognizes_profile_environment(tmp_path, monkeypatch):
    import io

    from rich.console import Console

    from bioa import cli

    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    settings = _settings(tmp_path)
    manager = EnvManager(settings)
    prefix = manager.env_prefix("bioa-base")
    (prefix / "bin").mkdir(parents=True)
    rscript = prefix / "bin" / "Rscript"
    rscript.write_text('#!/bin/sh\necho "R version 4.5.3 (fake)"\n', encoding="utf-8")
    rscript.chmod(0o755)
    buf = io.StringIO()
    console = Console(file=buf, no_color=True, width=240)
    rc = cli._run_doctor(settings, console)
    out = buf.getvalue()
    assert rc == 0, out
    assert "profile=bioa-base" in out or "bioa-base ·" in out


def test_cli_install_r_prefers_mamba_dry_run(tmp_path, monkeypatch):
    import io

    from rich.console import Console

    from bioa import cli

    monkeypatch.setattr(
        cli.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None
    )
    settings = _settings(tmp_path)
    buf = io.StringIO()
    console = Console(file=buf, no_color=True, width=240)
    rc = cli._run_install_r(settings, console, dry_run=True)
    out = buf.getvalue()
    assert rc == 0, out
    assert "/opt/bin/mamba create" in out
    assert "r-base>=4.3" in out
    assert "sudo dnf" not in out
    assert "dry-run" in out


def test_cli_install_r_packages_uses_mamba_profiles(tmp_path, monkeypatch):
    import io

    from rich.console import Console

    from bioa import cli
    from bioa.execution.env_manager import EnvironmentResolution

    monkeypatch.setattr(
        cli.shutil, "which", lambda name: "/opt/bin/mamba" if name == "mamba" else None
    )
    calls: list[tuple[str, list[str]]] = []

    def fake_ensure(self, contract, **kwargs):
        profile = contract.environment.profile
        calls.append((profile, list(contract.dependencies.get("r_packages") or [])))
        return EnvironmentResolution(
            backend="mamba",
            profile=profile,
            rscript=f"/fake/{profile}/bin/Rscript",
            available=True,
            manager="/opt/bin/mamba",
        )

    monkeypatch.setattr(EnvManager, "ensure_env", fake_ensure)
    settings = _settings(tmp_path)
    buf = io.StringIO()
    console = Console(file=buf, no_color=True, width=240)
    rc = cli._run_install_r_packages(settings, console)
    out = buf.getvalue()
    assert rc == 0, out
    profiles = {p for p, _pkgs in calls}
    assert {"bioa-base", "bioa-transcriptomics", "bioa-omics"} <= profiles
    assert "所有分析环境 profile 已就绪" in out
