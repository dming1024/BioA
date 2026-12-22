"""M1 onboarding (`--init`) and M3 community skill market tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bioa.core.config import Settings
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.onboarding import run_init
from bioa.skills.contract import SkillContractError
from bioa.skills.installer import install_skill_from_git
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=str(tmp_path / "data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(SKILLS_DIR),
        community_skills_dir=str(tmp_path / "community_skills"),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _make_git_skill_repo(root: Path, *, name: str = "community_demo") -> Path:
    repo = root / "skill_repo"
    skill_dir = repo / name
    (skill_dir / "lib").mkdir(parents=True)
    (skill_dir / "skill.md").write_text(
        f'''---
name: {name}
version: 0.1.0
language: r
description: demo community skill
triggers:
  - {name}
  - 社区演示
entrypoint:
  file: lib/analysis.R
  call: run_community_demo
inputs:
  required: []
  properties: {{}}
params:
  required: []
  properties: {{}}
outputs:
  - artifact: community_report
    kind: report
    path: outputs/community_summary.json
    schema:
      required_keys: [message]
dependencies:
  r_packages: [jsonlite]
---

# {name}

社区测试技能。
''',
        encoding="utf-8",
    )
    (skill_dir / "lib" / "analysis.R").write_text(
        '''run_community_demo <- function(inputs, params, output_dir) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
  js <- jsonlite::toJSON(list(message = "ok"), auto_unbox = TRUE)
  writeLines(as.character(js), file.path(output_dir, "community_summary.json"))
  cat("[community_demo] ok\\n")
  invisible(list(message = "ok"))
}
''',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add skill"], check=True)
    return repo


def test_run_init_generates_config_without_touching_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    settings = _settings(tmp_path)
    report = run_init(settings, write_home_rprofile=False)
    rprofile = Path(report["paths"]["rprofile"])
    conda = Path(report["paths"]["conda_script"])
    assert rprofile.is_file()
    text = rprofile.read_text(encoding="utf-8")
    assert "mirrors.tuna.tsinghua.edu.cn/CRAN" in text
    assert "BioC_mirror" in text
    assert conda.is_file() and os.access(conda, os.X_OK)
    script = conda.read_text(encoding="utf-8")
    assert "conda-forge" in script and "bio a" not in script and "BioA" in script
    assert not (home / ".Rprofile").exists()
    assert report["platform"]["python"]
    assert report["suggestions"]


def test_run_init_optional_home_rprofile_is_idempotent(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    settings = _settings(tmp_path)
    run_init(settings, write_home_rprofile=True)
    run_init(settings, write_home_rprofile=True)
    text = (home / ".Rprofile").read_text(encoding="utf-8")
    assert text.count("# >>> BioA managed R profile >>>") == 1
    assert "mirrors.tuna.tsinghua.edu.cn/CRAN" in text


def test_cli_init_creates_files(tmp_path):
    env = os.environ.copy()
    env.update({
        "BIOA_ENV": "test",
        "BIOA_DATA_DIR": str(tmp_path / "data"),
        "BIOA_DATABASE_URL": f"sqlite:///{tmp_path}/bioa.db",
        "BIOA_SKILLS_DIR": str(SKILLS_DIR),
        "BIOA_LLM_PROVIDER": "disabled",
        "BIOA_LLM_BASE_URL": "",
        "BIOA_LLM_MODEL": "",
        "BIOA_LLM_API_KEY": "",
    })
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", "--init"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "首次初始化" in proc.stdout
    assert (tmp_path / "data" / "config" / "Rprofile").is_file()
    assert (tmp_path / "data" / "config" / "setup_conda_env.sh").is_file()


def test_install_community_skill_from_local_git_repo(tmp_path):
    repo = _make_git_skill_repo(tmp_path)
    settings = _settings(tmp_path)
    report = install_skill_from_git(str(repo), settings)
    assert [i["name"] for i in report["installed"]] == ["community_demo"]
    target = Path(report["installed"][0]["path"])
    assert (target / "skill.md").is_file()

    registry = discover(
        settings.skills_dir, extra_dirs=[settings.community_skills_dir]
    )
    assert "community_demo" in registry
    contract = registry.get("community_demo")
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "community")
    result = run_skill(contract, inputs={}, params={}, workspace=ws)
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "community_summary.json").read_text())
    assert summary == {"message": "ok"}

    # Reinstall requires --force
    with pytest.raises(RuntimeError, match="已存在"):
        install_skill_from_git(str(repo), settings)
    report2 = install_skill_from_git(str(repo), settings, force=True)
    assert report2["installed"][0]["name"] == "community_demo"


def test_install_community_skill_rejects_builtin_name_collision(tmp_path):
    repo = _make_git_skill_repo(tmp_path, name="explore_data")
    settings = _settings(tmp_path)
    with pytest.raises(SkillContractError, match="内置技能"):
        install_skill_from_git(str(repo), settings)


def test_cli_exposes_init_and_skill_install_flags():
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", "--help"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert "--init" in proc.stdout
    assert "--skill-install" in proc.stdout
