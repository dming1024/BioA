"""Detection and installation guidance for the R runtime itself.

BioA's analysis skills are implemented in R, so a machine without ``Rscript``
cannot execute analyses even though the Python side, the skill catalog and the
conversational agent work.  This module:

* detects whether R (``Rscript``) is available and reports its version;
* produces platform-specific installation commands (Debian/Ubuntu, RHEL-family,
  Alpine, macOS, Windows);
* can run those commands when the user explicitly requests ``BioA --install-r``;
* formats an actionable Chinese message used by ``BioA --doctor``, the chat
  error path and the runner when R is missing.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass
class RInstallReport:
    already_present: bool = False
    dry_run: bool = False
    family: str = ""
    manager: str | None = None
    commands: list[str] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)
    ok: bool = False
    detail: str = ""
    error: str | None = None


def os_family() -> str:
    """Return a coarse OS family used to choose install commands."""
    system = platform.system().lower()
    if system == "darwin":
        return "macos"
    if system in ("windows", "msys", "cygwin"):
        return "windows"
    release = Path("/etc/os-release")
    ids: set[str] = set()
    if release.is_file():
        try:
            for line in release.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith(("ID=", "ID_LIKE=")):
                    value = line.split("=", 1)[1].strip().strip("\"'")
                    ids.update(x.lower() for x in re.split(r"\s+", value) if x)
        except OSError:
            pass
    if ids & {"debian", "ubuntu", "linuxmint", "raspbian", "kali"}:
        return "debian"
    if ids & {
        "rhel", "centos", "rocky", "almalinux", "fedora", "anolis",
        "alinux", "alibabalinux", "openEuler", "openeuler", "ol",
    }:
        return "rhel"
    if "alpine" in ids:
        return "alpine"
    if system == "linux":
        return "debian" if shutil.which("apt-get") else "rhel"
    return "unknown"


def _command_manager_plan(family: str) -> tuple[str | None, list[list[str]]]:
    """Return (manager, argv plan) for the OS family.

    Plans include a leading ``sudo`` token; execution strips it when already
    running as root.
    """
    if family == "debian":
        if not shutil.which("apt-get"):
            return None, []
        packages = [
            "r-base", "r-base-dev", "build-essential",
            "libcurl4-openssl-dev", "libssl-dev", "libxml2-dev",
            "zlib1g-dev", "libbz2-dev", "liblzma-dev", "libpng-dev",
            "libjpeg-dev", "libfreetype6-dev", "libsqlite3-dev",
        ]
        return "apt-get", [
            ["sudo", "apt-get", "update"],
            ["sudo", "apt-get", "install", "-y", *packages],
        ]
    if family == "rhel":
        manager = "dnf" if shutil.which("dnf") else ("yum" if shutil.which("yum") else None)
        if manager is None:
            return None, []
        packages = [
            "R", "R-devel", "gcc", "gcc-c++", "make",
            "openssl-devel", "libcurl-devel", "libxml2-devel",
            "libpng-devel", "libjpeg-turbo-devel", "freetype-devel",
            "sqlite-devel", "zlib-devel", "bzip2-devel", "xz-devel",
        ]
        return manager, [["sudo", manager, "install", "-y", *packages]]
    if family == "alpine":
        if not shutil.which("apk"):
            return None, []
        packages = [
            "R", "R-dev", "build-base", "curl-dev", "openssl-dev",
            "libxml2-dev", "libpng-dev", "jpeg-dev", "freetype-dev",
            "sqlite-dev", "zlib-dev", "bzip2-dev", "xz-dev",
        ]
        return "apk", [["sudo", "apk", "add", "--no-cache", *packages]]
    if family == "macos":
        if not shutil.which("brew"):
            return None, []
        return "brew", [
            ["brew", "install", "r"],
            ["brew", "install", "libpng", "jpeg", "freetype", "libxml2", "curl", "openssl"],
        ]
    if family == "windows":
        if shutil.which("winget"):
            return "winget", [
                ["winget", "install", "--id", "RProject.R", "-e", "--accept-package-agreements", "--accept-source-agreements"]
            ]
        if shutil.which("choco"):
            return "choco", [["choco", "install", "r.project", "-y"]]
        return None, []
    return None, []


def install_commands(family: str | None = None) -> list[str]:
    """Human-readable shell commands for installing R on this OS."""
    family = family or os_family()
    _manager, plan = _command_manager_plan(family)
    if plan:
        return [" ".join(shlex.quote(part) for part in argv) for argv in plan]
    return {
        "debian": [
            "sudo apt-get update && sudo apt-get install -y r-base r-base-dev build-essential",
        ],
        "rhel": [
            "sudo dnf install -y R R-devel gcc gcc-c++ make openssl-devel libcurl-devel",
        ],
        "macos": ["brew install r"],
        "windows": ["winget install --id RProject.R -e"],
    }.get(family, [
        "请根据操作系统安装 R (>= 4.0)：https://cran.r-project.org/",
    ])


def detect_r_version(rscript: str | None = None) -> str | None:
    path = rscript or shutil.which("Rscript") or shutil.which("Rscript.exe")
    if not path:
        return None
    try:
        proc = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (proc.stdout or proc.stderr or "").strip()
    return text.splitlines()[0].strip() if text else "unknown"


def reason_r_missing_message(family: str | None = None) -> str:
    """Chinese actionable message shown when Rscript is unavailable."""
    family = family or os_family()
    commands = install_commands(family)
    cmd_lines = "\n".join(f"    {cmd}" for cmd in commands)
    return (
        "未检测到 R 运行时（Rscript）。BioA 的分析技能全部由预置 R 脚本执行，"
        "因此当前只能进行对话/规划，无法真正运行分析。\n"
        f"当前系统类型：{family}\n"
        "处理方式（推荐使用隔离环境，无需系统级 R）：\n"
        "  1) 安装 conda/mamba/micromamba（如 Miniforge 或 micromamba，通常无需 sudo）；\n"
        "     然后运行 `BioA --install-r`，BioA 会在隔离环境 env_root/<profile> 中安装 R；\n"
        "  2) 运行 `BioA --doctor` 检查 R 运行时与 R 包；\n"
        "  3) 运行 `BioA --install-r-packages` 按 profile 安装技能所需的 R 包"
        "（或首次执行分析时由 BioA 自动创建环境并安装缺失包）；\n"
        "  4) 也可使用 `./install.sh --conda` 创建带 R 的隔离环境；\n"
        "  5) 如确实需要系统级 R，可手动执行对应平台的安装命令（可能需要 sudo/管理员权限）：\n"
        f"{cmd_lines}\n"
        "注意：系统安装需要可访问软件源/CRAN 的网络；优先推荐方式 1 以避免路径冲突与权限问题。"
    )


def _run_plan(
    plan: list[list[str]],
    *,
    runner: Callable[..., Any] | None = None,
    timeout: float = 1800.0,
) -> tuple[bool, str, list[str]]:
    runner = runner or subprocess.run
    executed: list[str] = []
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    for argv in plan:
        cmd = list(argv)
        if is_root and cmd and cmd[0] == "sudo":
            cmd = cmd[1:]
        executed.append(" ".join(shlex.quote(part) for part in cmd))
        try:
            proc = runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc), executed
        code = getattr(proc, "returncode", 1)
        if code != 0:
            out = (
                (getattr(proc, "stderr", "") or "")
                + "\n"
                + (getattr(proc, "stdout", "") or "")
            ).strip()
            return False, out[-600:] or f"command failed (exit {code}): {executed[-1]}", executed
    return True, "", executed


def install_r_runtime(
    *,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
    find_rscript: Callable[[], str | None] | None = None,
    version_detector: Callable[[str | None], str | None] | None = None,
    timeout: float = 1800.0,
    family: str | None = None,
) -> RInstallReport:
    """Install R on the current machine when explicitly requested.

    Never called automatically during normal analysis; the user invokes
    ``BioA --install-r``.  Returns a structured report including the commands
    attempted and verification result.
    """
    find_rscript = find_rscript or (
        lambda: shutil.which("Rscript") or shutil.which("Rscript.exe")
    )
    version_detector = version_detector or detect_r_version
    fam = family or os_family()
    report = RInstallReport(family=fam, dry_run=dry_run)

    existing = find_rscript()
    if existing:
        report.already_present = True
        report.ok = True
        report.detail = f"{existing} · {version_detector(existing) or 'R'}"
        return report

    manager, plan = _command_manager_plan(fam)
    report.manager = manager
    display = [" ".join(shlex.quote(part) for part in argv) for argv in plan]
    report.commands = display or install_commands(fam)
    if not plan:
        report.error = (
            f"未在当前系统（{fam}）找到可用的系统包管理器；请手动安装 R：\n"
            + "\n".join(f"  {c}" for c in install_commands(fam))
        )
        return report
    if dry_run:
        report.ok = True
        report.detail = "dry-run：仅展示将执行的安装命令，未实际安装"
        return report

    ok, detail, executed = _run_plan(plan, runner=runner, timeout=timeout)
    report.executed = executed
    if not ok:
        report.error = f"安装 R 的命令执行失败：{detail}"
        return report

    found = find_rscript()
    if not found:
        report.error = (
            "安装命令已执行完成，但仍未在 PATH 中找到 Rscript。"
            "请重新打开终端后运行 `BioA --doctor`，或按输出检查包管理器日志。"
        )
        return report
    report.ok = True
    report.detail = f"{found} · {version_detector(found) or 'R'}"
    return report


def format_r_install_report(report: RInstallReport) -> str:
    lines: list[str] = ["R 运行时安装结果："]
    if report.already_present:
        lines.append(f"- 已安装 R，无需重复安装：{report.detail}")
        return "\n".join(lines)
    if report.commands:
        lines.append("- 命令：")
        lines.extend(f"  {cmd}" for cmd in report.commands)
    if report.executed:
        lines.append("- 已执行：")
        lines.extend(f"  {cmd}" for cmd in report.executed)
    if report.ok:
        lines.append(f"- 结果：{report.detail or '安装成功'}")
    elif report.error:
        lines.append(f"- 安装失败：{report.error}")
    lines.append(
        "- 下一步：运行 `BioA --doctor` 检查；也可运行 `BioA --install-r-packages`。"
        "推荐安装 micromamba/Miniforge 后使用 `BioA --install-r` 创建隔离 R 环境。"
    )
    return "\n".join(lines)


_R_RUNTIME_INSTALL_RE = re.compile(
    r"(?:安装|装|install)\s*(?:一下|一个)?\s*"
    r"(?:r\s*runtime|r\s*语言(?:运行时)?|r)\s*(?:运行时|环境|本身)?"
    r"(?!\s*包|\s*packages?|\s*pkg)",
    re.IGNORECASE,
)
_R_RUNTIME_MISSING_RE = re.compile(
    r"(?:没有|没装|未安装|缺少)\s*r\s*(?:运行时|语言|环境|本身)?(?![a-z0-9_]|包)"
    r"|no\s+r\s+(?:runtime|installed)|r\s+is\s+not\s+installed",
    re.IGNORECASE,
)


def detect_r_runtime_request(content: str | None) -> bool:
    """True when the user asks to install/check the R runtime (not R packages)."""
    text = (content or "").strip()
    if not text:
        return False
    if re.search(r"r\s*包|r\s*packages?|\bcran\b|bioconductor|install\.packages", text, re.IGNORECASE):
        return False
    return bool(_R_RUNTIME_INSTALL_RE.search(text) or _R_RUNTIME_MISSING_RE.search(text))
