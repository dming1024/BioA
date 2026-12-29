"""Install third-party skill directories from a Git repository.

Community skills are validated with the same ``skill.md`` contract parser as
built-in skills and installed under ``settings.community_skills_dir`` (never
overwriting built-in skills).  Code in third-party skills runs locally with the
same permissions as BioA; users should only install repositories they trust.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from bioa.core.config import Settings
from bioa.skills.contract import SkillContractError, find_contract_file, load_contract
from bioa.skills.registry import discover
from bioa.validation.skill_capabilities import audit_contract


def _find_skill_dirs(repo: Path) -> list[Path]:
    dirs: list[Path] = []
    if find_contract_file(repo) is not None:
        dirs.append(repo)
    for root, subdirs, files in __import__("os").walk(repo):
        subdirs[:] = [d for d in subdirs if d not in (".git", "__pycache__", ".venv")]
        p = Path(root)
        if p == repo:
            continue
        if find_contract_file(p) is not None:
            dirs.append(p)
    # deterministic order, avoid nested duplicates (only direct contract dirs)
    seen: set[Path] = set()
    out: list[Path] = []
    for d in sorted(dirs, key=lambda x: (len(x.parts), str(x))):
        if d in seen:
            continue
        seen.add(d)
        out.append(d)
    return out


def install_skill_from_git(
    url: str,
    settings: Settings,
    *,
    ref: str | None = None,
    force: bool = False,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Clone a git repo, validate its skills and install into community dir."""
    if not url or not str(url).strip():
        raise ValueError("skill repository URL is required")
    if shutil.which("git") is None:
        raise RuntimeError("未找到 git，无法安装第三方技能")
    tmp = Path(tempfile.mkdtemp(prefix="bioa_skill_"))
    try:
        cmd = ["git", "clone", "--depth", "1"]
        if ref:
            cmd += ["--branch", ref]
        cmd += [str(url), str(tmp / "repo")]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-500:]
            raise RuntimeError(f"git clone 失败：{detail}")
        repo = tmp / "repo"
        skill_dirs = _find_skill_dirs(repo)
        if not skill_dirs:
            raise RuntimeError("仓库中未找到 skill.md / SKILL.md / skill.yaml")

        builtin_names = set(discover(settings.skills_dir).names())
        contracts = []
        seen_names: set[str] = set()
        for d in skill_dirs:
            contract_file = find_contract_file(d)
            assert contract_file is not None
            contract = load_contract(contract_file)
            if contract.name in builtin_names:
                raise SkillContractError(
                    f"技能 {contract.name!r} 与内置技能重名，拒绝覆盖内置技能"
                )
            if contract.name in seen_names:
                raise SkillContractError(f"仓库内存在重复技能名：{contract.name}")
            cap_errors = [
                issue for issue in audit_contract(contract)
                if issue.severity == "error"
            ]
            if cap_errors:
                detail = "; ".join(
                    f"{issue.code}: {issue.message}" for issue in cap_errors[:5]
                )
                raise SkillContractError(
                    f"技能 {contract.name!r} 能力契约审计失败：{detail}"
                )
            seen_names.add(contract.name)
            contracts.append((d, contract))

        community = Path(settings.community_skills_dir)
        community.mkdir(parents=True, exist_ok=True)
        installed: list[dict[str, Any]] = []
        for src_dir, contract in contracts:
            target = community / contract.name
            if target.exists():
                if not force:
                    raise RuntimeError(
                        f"社区技能 {contract.name!r} 已存在：{target}（更新请加 --skill-force）"
                    )
                shutil.rmtree(target)
            shutil.copytree(
                src_dir,
                target,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
            )
            # verify installed contract loads
            load_contract(find_contract_file(target))
            installed.append({
                "name": contract.name,
                "version": contract.version,
                "path": str(target),
            })
        return {
            "url": str(url),
            "installed": installed,
            "community_dir": str(community),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
