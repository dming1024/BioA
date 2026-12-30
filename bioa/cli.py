"""BioA command-line entry point.

    BioA                          launch the full-screen TUI
    BioA /path/to/data            bind data dir to current project + TUI
    BioA -p demo                  open (or create) project "demo"
    BioA -m "比较 treated 和 control 做差异分析"   one-shot
    BioA --confirm / --cancel     confirm or cancel the pending proposal
    BioA --delete-project NAME --yes   delete a project and its BioA records
    BioA --reset-project [NAME] --yes  clear a project's history/tasks/artifacts
    BioA --classic                plain-text REPL instead of the TUI
    BioA --list-projects | --doctor | --version
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from rich.console import Console
from rich.table import Table
from rich.text import Text

from bioa import __version__
from bioa.core.config import PROJECT_ROOT, Settings, get_settings
from bioa.execution.paths import PathNotAllowedError
from bioa.execution.r_packages import (
    format_install_report,
    install_r_packages,
)
from bioa.execution.r_runtime import (
    detect_r_version,
    format_r_install_report,
    install_r_runtime,
    reason_r_missing_message,
)
from bioa.execution.env_manager import ENV_PROFILES, EnvManager
from bioa.execution.replay import replay_run
from bioa.services import (
    ProjectInfo,
    TurnResult,
    create_project,
    delete_project,
    init_runtime,
    list_projects,
    project_cleanup_preview,
    reset_project,
    resolve_project,
    send_message,
    set_data_root,
    set_output_dir,
    start_session,
)
from bioa.onboarding import run_init
from bioa.skills.contract import SkillContractError
from bioa.skills.installer import install_skill_from_git
from bioa.skills.registry import discover
from bioa.ui import render as R
from bioa.ui.classic import ClassicCLI, print_turn


def _configure_stdio() -> None:
    """Make terminal I/O resilient to malformed bytes and legacy locales."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def _parse_attachments(items: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"附件格式应为 key=path，收到: {item!r}")
        key, path = item.split("=", 1)
        key = key.strip()
        path = path.strip()
        if not key or not path:
            raise ValueError(f"附件格式应为 key=path，收到: {item!r}")
        out[key] = path
    return out


def _print_projects(console: Console) -> None:
    projects = list_projects()
    if not projects:
        console.print(Text("（尚无项目）", style=R.MUTED))
        return
    table = Table(show_header=True, box=None, padding=(0, 2))
    table.add_column("项目", style=f"bold {R.ACCENT_SOFT}")
    table.add_column("ID", style=R.MUTED)
    table.add_column("数据目录", style=R.SUBTLE, overflow="fold")
    table.add_column("最近更新", style=R.MUTED)
    for p in projects:
        table.add_row(
            p.name,
            p.id[:8],
            p.data_root or "（未设置）",
            p.updated_at[:19].replace("T", " "),
        )
    console.print(table)


def _r_package_status(
    packages: list[str], *, rscript: str | None = None
) -> dict[str, bool]:
    if not packages:
        return {}
    rscript = rscript or shutil.which("Rscript")
    if not rscript:
        return {p: False for p in packages}
    safe = [p for p in packages if p.replace(".", "").isalnum()]
    pkg_literal = ", ".join(f'"{p}"' for p in safe)
    expr = (
        f"pkgs <- c({pkg_literal}); "
        'for (p in pkgs) cat(p, if (requireNamespace(p, quietly=TRUE)) "1" else "0", "\\n")'
    )
    try:
        proc = subprocess.run(
            [rscript, "-e", expr],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "LC_CTYPE": "C.UTF-8"},
        )
    except Exception:
        return {p: False for p in packages}
    installed: dict[str, bool] = {p: False for p in packages}
    for line in proc.stdout.splitlines():
        bits = line.split()
        if len(bits) == 2 and bits[0] in installed:
            installed[bits[0]] = bits[1] == "1"
    return installed


def _r_version_text(rscript: str) -> str:
    try:
        proc = subprocess.run(
            [rscript, "--version"], capture_output=True, text=True, timeout=10
        )
        text = proc.stdout or proc.stderr or ""
        return text.splitlines()[0].strip() if text else ""
    except Exception:
        return ""


def _run_install_r(
    settings: Settings, console: Console, *, dry_run: bool = False
) -> int:
    """Install R: prefer a Mamba/conda profile env (dual-track), else system R."""
    env_manager = EnvManager(settings)
    manager = env_manager.manager()
    path_rscript = shutil.which("Rscript")
    use_mamba = bool(manager) and env_manager.backend() != "legacy" and (
        not path_rscript or env_manager.backend() == "mamba"
    )
    if use_mamba:
        profile = "bioa-base"
        if dry_run:
            argv = env_manager.preview_create_command(profile)
            if not argv:
                console.print(Text("无法生成 Mamba 创建命令。", style=R.ERROR))
                return 1
            console.print(f"将使用 {Path(manager).name} 创建隔离分析环境（无需系统 R）：")
            console.print("  " + " ".join(shlex.quote(part) for part in argv))
            console.print(f"  profile={profile} · env_root={settings.env_root}")
            console.print("dry-run：仅展示命令，未实际执行。")
            return 0
        console.print(
            f"使用 {Path(manager).name} 准备 BioA 隔离分析环境 {profile}"
            f"（{env_manager.env_prefix(profile)}），无需系统级 R…"
        )
        res = env_manager.ensure_profile(
            profile, progress=lambda msg: console.print(f"  · {msg}")
        )
        if res.available:
            version = detect_r_version(res.rscript)
            console.print(
                Text(
                    f"✔ BioA 隔离 R 环境就绪：{res.rscript}"
                    + (f" · {version}" if version else "")
                    + f"（profile={profile}）",
                    style=R.SUCCESS,
                )
            )
            console.print("提示：分析技能会自动复用该 profile；也可运行 BioA --install-r-packages 预先安装全部 R 包。")
            return 0
        console.print(
            Text(
                f"✖ 使用 {manager} 准备隔离分析环境失败：{res.reason}",
                style=R.ERROR,
            )
        )
        console.print(
            "请检查网络/conda 镜像后重试；如只需使用系统 R，可设置 "
            "BIOA_ANALYSIS_ENV_BACKEND=legacy 并手动安装系统级 R。"
        )
        return 1

    if not manager:
        console.print(
            Text(
                "未检测到 mamba/micromamba/conda，回退到系统包管理器安装 R（可能需要 sudo）。"
                "推荐先安装 micromamba/Miniforge 再运行 BioA --install-r 使用隔离环境。",
                style=R.WARNING,
            )
        )
    report = install_r_runtime(dry_run=dry_run)
    if report.already_present or report.ok:
        console.print(f"✔ {format_r_install_report(report)}")
        return 0
    console.print(Text(format_r_install_report(report), style=R.ERROR))
    return 1


def _install_r_packages_with_mamba(
    env_manager: EnvManager,
    registry: Any,
    console: Console,
) -> int:
    """Provision each skill profile env with its declared R packages."""
    manager = env_manager.manager()
    if not manager:
        return 1
    profile_packages: dict[str, list[str]] = {}
    for name in registry.names():
        contract = registry.get(name)
        profile = env_manager.profile_for(contract)
        try:
            spec = env_manager.profile_spec(profile, contract)
        except ValueError:
            continue
        bucket = profile_packages.setdefault(profile, [])
        for pkg in spec.get("r_packages") or []:
            pkg = str(pkg)
            if pkg not in bucket:
                bucket.append(pkg)
    if not profile_packages:
        console.print("没有声明需要安装的 R 包。")
        return 0
    console.print(
        f"将通过 {Path(manager).name} 准备 {len(profile_packages)} 个分析环境 profile："
        + ", ".join(sorted(profile_packages))
    )
    failed: list[str] = []
    for profile in sorted(profile_packages):
        contract = env_manager.profile_contract(
            profile, extra_r_packages=profile_packages[profile]
        )
        console.print(f"· profile={profile}：{', '.join(profile_packages[profile])}")
        res = env_manager.ensure_env(
            contract,
            progress=lambda msg: console.print(f"    {msg}"),
            force=True,
        )
        if res.available:
            console.print(f"  ✔ {res.rscript}")
        else:
            failed.append(profile)
            console.print(Text(f"  ✖ {res.reason}", style=R.ERROR))
    if failed:
        console.print(
            Text("以下 profile 未就绪：" + ", ".join(failed), style=R.ERROR)
        )
        return 1
    console.print(Text("✔ 所有分析环境 profile 已就绪。", style=R.SUCCESS))
    return 0


def _run_install_r_packages(settings: Settings, console: Console) -> int:
    try:
        registry = discover(settings.skills_dir, extra_dirs=[getattr(settings, "community_skills_dir", "")])
    except SkillContractError as exc:
        console.print(f"错误：无法加载技能库：{exc}", style=R.ERROR)
        return 2
    rscript = shutil.which("Rscript")
    if not rscript:
        env_manager = EnvManager(settings)
        if env_manager.manager() and env_manager.backend() != "legacy":
            return _install_r_packages_with_mamba(env_manager, registry, console)
        console.print(Text(reason_r_missing_message(), style=R.ERROR))
        return 1
    required: list[str] = []
    for name in registry.names():
        contract = registry.get(name)
        deps = contract.dependencies or {}
        for pkg in deps.get("r_packages", []) or []:
            pkg = str(pkg)
            if pkg not in required:
                required.append(pkg)
    if not required:
        console.print("没有声明需要安装的 R 包。")
        return 0
    console.print(f"准备安装技能声明的 {len(required)} 个 R 包：{', '.join(required)}")
    report = install_r_packages(required)
    text = format_install_report(report)
    console.print(text, style=R.SUCCESS if report.ok else R.ERROR)
    return 0 if report.ok else 1


def _run_init(settings: Settings, console: Console, *, write_home_rprofile: bool = False) -> int:
    init_runtime(settings)
    report = run_init(settings, write_home_rprofile=write_home_rprofile)
    platform_info = report["platform"]
    console.print(Text(f"✻ BioA {report['version']} 首次初始化", style=f"bold {R.ACCENT}"))
    console.print(f"项目根目录: {report['paths']['root']}")
    console.print(
        f"Python: {platform_info['python']} ({platform_info['python_executable']})"
    )
    console.print(
        "R 运行时: "
        + (f"{platform_info['rscript']} · {platform_info['r_version']}" if platform_info["r_present"]
           else "未检测到（请运行 BioA --install-r）")
    )
    console.print(
        "Conda/Mamba: "
        + (str(platform_info["conda_manager"]) if platform_info["conda_manager"] else "未检测到（可使用 uv/.venv 或手动安装 Miniforge）")
    )
    console.print()
    console.print("已生成/更新：")
    console.print(f"- R 镜像配置: {report['paths']['rprofile']}")
    if report["paths"].get("conda_script"):
        console.print(f"- Conda 建议脚本: {report['paths']['conda_script']}")
    console.print(f"- 环境配置: {report['paths']['env_file']}")
    if report["actions"].get("env_created"):
        console.print("  （已从 .env.example 创建 .env，默认规则模式）")
    if report["actions"].get("home_rprofile_updated"):
        console.print("- 已更新 ~/.Rprofile 中的 BioA 镜像配置块")
    missing = report["checks"].get("missing_r_packages") or []
    if missing:
        console.print()
        console.print(f"缺少 R 包：{', '.join(missing)}")
        console.print("可运行：BioA --install-r-packages")
    if not platform_info["r_present"]:
        console.print()
        console.print(Text("未检测到 R，建议先运行 BioA --install-r（或使用 ./install.sh --conda）。", style=R.WARNING))
    console.print()
    console.print("建议下一步：")
    for item in report["suggestions"]:
        if item:
            console.print(f"- {item}")
    return 0


def _run_skill_install(
    settings: Settings,
    console: Console,
    url: str,
    *,
    ref: str | None = None,
    force: bool = False,
) -> int:
    try:
        report = install_skill_from_git(url, settings, ref=ref, force=force)
    except (RuntimeError, SkillContractError, ValueError) as exc:
        console.print(Text(f"技能安装失败：{exc}", style=R.ERROR))
        return 1
    console.print(Text("✔ 社区技能安装完成：", style=R.SUCCESS))
    for item in report["installed"]:
        console.print(
            f"- {item['name']} {item['version']} -> {item['path']}"
        )
    console.print("提示：第三方技能包含本地可执行的 R/Python 脚本，请仅安装可信来源；重启 BioA 后生效。")
    return 0


def _run_audit_skills(
    settings: Settings, console: Console, *, json_output: bool = False
) -> int:
    from bioa.validation.skill_capabilities import (
        audit_skill_capabilities,
        capability_summary,
    )

    try:
        registry = discover(
            settings.skills_dir,
            extra_dirs=[getattr(settings, "community_skills_dir", "")],
        )
    except SkillContractError as exc:
        if json_output:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            console.print(Text(f"无法加载技能库：{exc}", style=R.ERROR))
        return 2
    issues = audit_skill_capabilities(registry)
    summaries = capability_summary(registry)
    errors = [issue for issue in issues if issue.severity == "error"]
    warnings = [issue for issue in issues if issue.severity != "error"]
    if json_output:
        print(
            json.dumps(
                {
                    "ok": not errors,
                    "n_skills": len(registry),
                    "n_errors": len(errors),
                    "n_warnings": len(warnings),
                    "issues": [issue.to_dict() for issue in issues],
                    "capabilities": [item.to_dict() for item in summaries],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if not errors else 1
    table = Table(show_header=True, box=None, padding=(0, 2))
    table.add_column("技能", style=f"bold {R.ACCENT_SOFT}", no_wrap=True)
    table.add_column("必需输入")
    table.add_column("备选输入")
    table.add_column("对话内粘贴输入")
    for item in summaries:
        alternatives = "；".join(" / ".join(group) for group in item.input_alternatives)
        inline_txt = "；".join(
            f"{entry['input']}({entry.get('kind')})" for entry in item.inline_inputs
        )
        table.add_row(
            item.skill,
            ", ".join(item.required_inputs) or "（无）",
            alternatives or "（无）",
            inline_txt or "（无）",
        )
    console.print(table)
    console.print()
    if errors:
        console.print(Text("能力契约错误：", style=f"bold {R.ERROR}"))
        for issue in errors:
            console.print(
                Text(
                    f"  ✖ [{issue.skill}] {issue.code}: {issue.message}",
                    style=R.ERROR,
                )
            )
    if warnings:
        console.print(Text("能力契约提示：", style=f"bold {R.WARNING}"))
        for issue in warnings:
            console.print(
                Text(
                    f"  ⚠ [{issue.skill}] {issue.code}: {issue.message}",
                    style=R.WARNING,
                )
            )
    if not issues:
        console.print(
            Text(
                f"✔ {len(registry)} 个技能契约能力声明通过审计。",
                style=R.SUCCESS,
            )
        )
    return 0 if not errors else 1


def _run_validate_skill(
    settings: Settings,
    console: Console,
    skill_name: str,
    *,
    execute: bool = False,
    write_report: bool = False,
    json_output: bool = False,
    level: str | None = None,
) -> int:
    from bioa.validation.skill_validator import validate_skill
    from bioa.validation.validation_levels import (
        ValidationStatus,
        level_definition,
        parse_level,
    )

    if write_report and not execute:
        msg = "--write-validation-report 需要配合 --validate-skill-execute 使用"
        if json_output:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        else:
            console.print(Text(f"错误：{msg}", style=R.ERROR))
        return 2
    minimum_level = None
    if level is not None:
        try:
            minimum_level = parse_level(level)
        except ValueError as exc:
            if json_output:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            else:
                console.print(Text(f"错误：{exc}", style=R.ERROR))
            return 2
    result = validate_skill(
        skill_name,
        settings=settings,
        execute=execute,
        write_report=write_report,
        minimum_level=minimum_level,
    )
    if json_output:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        if not result.skill_found:
            return 2
        return 0 if result.ok else 1

    colors = {
        ValidationStatus.VALID: R.SUCCESS,
        ValidationStatus.STALE: R.WARNING,
        ValidationStatus.FAILED: R.ERROR,
        ValidationStatus.NOT_VALIDATED: R.MUTED,
    }
    status_text = result.status.value
    level_text = result.validation_level or "—"
    if result.validation_level:
        try:
            info = level_definition(result.validation_level)
            level_text = f"{info.level.value} {info.name} ({info.label})"
        except Exception:
            pass
    console.print(
        Text(
            f"技能 {result.skill_name}: {status_text} · 验证级别 {level_text}",
            style=f"bold {colors.get(result.status, R.TEXT)}",
        )
    )
    if result.report_path:
        console.print(f"报告: {result.report_path}")
    if result.required_level:
        console.print(f"要求级别: {result.required_level}")
    if result.validated_at:
        console.print(f"验证时间: {result.validated_at}")
    if result.report_status:
        console.print(f"报告状态: {result.report_status}")
    if result.status == ValidationStatus.NOT_VALIDATED:
        console.print(Text("该技能尚未有验证报告（未验证）。", style=R.MUTED))
    if result.status == ValidationStatus.STALE:
        console.print(
            Text(
                "验证报告已过期：技能契约/入口/代码哈希与报告不一致，不能视为已验证。",
                style=R.WARNING,
            )
        )
    for issue in result.issues:
        console.print(Text(f"  - {issue}", style=R.ERROR if result.status == ValidationStatus.FAILED else R.WARNING))
    hash_checks = result.hash_checks or {}
    actual = hash_checks.get("actual") or {}
    if actual:
        console.print(
            "当前哈希: "
            + ", ".join(f"{key}={value}" for key, value in actual.items())
        )
    execution = result.execution
    if execution is not None:
        if execution.get("performed"):
            verdict = "通过" if execution.get("passed") else "失败"
            console.print(
                Text(
                    f"验证套件执行: {verdict}",
                    style=R.SUCCESS if execution.get("passed") else R.ERROR,
                )
            )
            for test in execution.get("tests") or []:
                icon = "✔" if test.get("status") == "pass" else "✖"
                level = test.get("level") or "—"
                console.print(
                    f"  {icon} [{level}] {test.get('id')} ({test.get('status')})"
                )
                if test.get("status") != "pass":
                    for check_item in test.get("checks") or []:
                        if not check_item.get("passed"):
                            console.print(
                                Text(
                                    f"      - {check_item.get('name')}: {check_item.get('detail')}",
                                    style=R.ERROR,
                                )
                            )
        else:
            console.print(Text(f"验证套件未执行: {execution.get('error')}", style=R.WARNING))
    if not result.skill_found:
        return 2
    return 0 if result.ok else 1


def _run_doctor(settings: Settings, console: Console) -> int:
    problems: list[str] = []
    warnings: list[str] = []

    console.print(Text(f"✻ BioA {__version__} 环境检查", style=f"bold {R.ACCENT}"))
    console.print(Text(f"项目根目录: {PROJECT_ROOT}", style=R.MUTED))
    console.print()

    table = Table(show_header=True, box=None, padding=(0, 2))
    table.add_column("检查项", style=f"bold {R.SUBTLE}", no_wrap=True)
    table.add_column("状态", no_wrap=True)
    table.add_column("详情", style=R.TEXT, overflow="fold")

    def add(name: str, status: str, detail: str) -> None:
        icons = {"ok": ("✔", R.SUCCESS), "warn": ("⚠", R.WARNING), "fail": ("✖", R.ERROR)}
        icon, color = icons[status]
        table.add_row(name, f"[{color}]{icon} {status}[/{color}]", detail)

    add(
        "Python",
        "ok" if sys.version_info >= (3, 11) else "fail",
        f"{platform.python_version()}  ({sys.executable})",
    )
    if sys.version_info < (3, 11):
        problems.append("需要 Python >= 3.11")

    try:
        registry = discover(settings.skills_dir, extra_dirs=[getattr(settings, "community_skills_dir", "")])
        add("技能库", "ok" if len(registry) else "warn", f"{settings.skills_dir} · {len(registry)} 个技能")
        add("技能列表", "ok", ", ".join(registry.names()) or "（空）")
        if not len(registry):
            warnings.append("技能库为空")
    except SkillContractError as exc:
        registry = None
        add("技能库", "fail", str(exc))
        problems.append(f"技能库不可用: {exc}")

    if registry is not None:
        try:
            from bioa.validation.skill_capabilities import audit_skill_capabilities

            cap_issues = audit_skill_capabilities(registry)
            cap_errors = [i for i in cap_issues if i.severity == "error"]
            cap_warnings = [i for i in cap_issues if i.severity != "error"]
            if cap_errors:
                add(
                    "技能能力契约",
                    "fail",
                    f"{len(cap_errors)} 个错误，{len(cap_warnings)} 个提示",
                )
                for issue in cap_errors[:5]:
                    problems.append(
                        f"技能能力契约 [{issue.skill}] {issue.code}: {issue.message}"
                    )
            elif cap_warnings:
                add(
                    "技能能力契约",
                    "warn",
                    f"{len(cap_warnings)} 个提示（可用 BioA --audit-skills 查看）",
                )
                warnings.append(
                    f"技能能力契约有 {len(cap_warnings)} 个提示；可运行 BioA --audit-skills"
                )
            else:
                add("技能能力契约", "ok", f"{len(registry)} 个技能通过能力审计")
        except Exception as exc:  # audit must never crash doctor
            add("技能能力契约", "warn", f"审计未执行：{exc}")

    data_dir = Path(settings.data_dir)
    if data_dir.is_dir() and os.access(data_dir, os.W_OK):
        add("数据目录", "ok", str(data_dir))
    else:
        add("数据目录", "warn", f"{data_dir} 尚不存在或不可写（首次运行时会创建）")
    db_file = ""
    if settings.database_url.startswith("sqlite:///"):
        db_file = settings.database_url[len("sqlite:///") :]
        exists = Path(db_file).is_file()
        add("数据库", "ok" if exists else "warn", f"{db_file}{'' if exists else '（尚未创建）'}")
    else:
        add("数据库", "ok", settings.database_url)

    env_manager = EnvManager(settings)
    env_manager_path = env_manager.manager()
    env_profiles = env_manager.list_profiles()
    existing_profiles = [p["profile"] for p in env_profiles if p["exists"]]

    path_rscript = shutil.which("Rscript")
    profile_hit = env_manager.existing_profile_rscript() if not path_rscript else None
    rscript: str | None = path_rscript
    if path_rscript:
        add("R 运行时", "ok", f"{path_rscript} · {_r_version_text(path_rscript)}")
    elif profile_hit:
        rscript, runtime_profile = profile_hit
        add(
            "R 运行时",
            "ok",
            f"{runtime_profile} · {rscript} · {_r_version_text(rscript)}",
        )
    elif env_manager_path:
        manager_name = Path(env_manager_path).name
        add(
            "R 运行时",
            "warn",
            f"尚未创建 R 环境；将使用 {manager_name} 在 {settings.env_root} 按需创建"
            "（无需系统 R；可运行 BioA --install-r 预创建）",
        )
        warnings.append(
            f"尚未创建 R 环境（将由 {manager_name} 按需创建；可运行 BioA --install-r）"
        )
    else:
        add(
            "R 运行时",
            "fail",
            "未找到 Rscript，也未检测到 mamba/conda"
            "（请安装 micromamba/Miniforge 后运行 BioA --install-r）",
        )
        problems.append("未找到 Rscript（且未检测到 mamba/micromamba/conda）")

    add(
        "分析环境",
        "ok" if (env_manager_path or existing_profiles) else "warn",
        f"backend={env_manager.backend()} · manager={env_manager_path or '未检测到 mamba/conda'}"
        f" · env_root={settings.env_root}"
        f" · profiles={', '.join(existing_profiles) if existing_profiles else '（未创建，可按需懒创建）'}",
    )

    required: list[str] = []
    optional: list[str] = []
    if registry is not None:
        for name in registry.names():
            contract = registry.get(name)
            deps = contract.dependencies or {}
            for pkg in deps.get("r_packages", []) or []:
                if pkg not in required:
                    required.append(str(pkg))
            for pkg in deps.get("r_optional", []) or []:
                if pkg not in optional and pkg not in required:
                    optional.append(str(pkg))

    status: dict[str, bool] = {}
    missing_required: list[str] = []
    missing_optional: list[str] = []
    profile_pkg_mode = False
    use_profile_backend = (
        env_manager.backend() != "legacy"
        and bool(env_manager_path or profile_hit)
    )
    if use_profile_backend:
        if path_rscript:
            status = _r_package_status(required + optional, rscript=path_rscript)
            missing_required = [p for p in required if not status.get(p)]
            missing_optional = [p for p in optional if not status.get(p)]
        if not path_rscript or missing_required:
            profile_pkg_mode = True

    if profile_pkg_mode:
        profile_req: dict[str, list[str]] = {}
        if registry is not None:
            for name in registry.names():
                contract = registry.get(name)
                profile = env_manager.profile_for(contract)
                try:
                    spec = env_manager.profile_spec(profile, contract)
                except ValueError:
                    continue
                bucket = profile_req.setdefault(profile, [])
                for pkg in spec.get("r_packages") or []:
                    pkg = str(pkg)
                    if pkg not in bucket:
                        bucket.append(pkg)
        checked: list[str] = []
        incomplete: list[tuple[str, list[str]]] = []
        for profile in sorted(profile_req):
            pr = env_manager.profile_rscript(profile)
            if not pr:
                continue
            st = _r_package_status(profile_req[profile], rscript=pr)
            missing = [p for p in profile_req[profile] if not st.get(p)]
            checked.append(profile)
            if missing:
                incomplete.append((profile, missing))
        if not checked:
            add(
                "R 必需包",
                "warn",
                "尚未创建 profile 环境；首次分析时按技能自动创建（无需系统 R）",
            )
            warnings.append(
                "分析环境 profile 尚未创建（首次分析时自动创建；可运行 BioA --install-r）"
            )
        elif incomplete:
            detail = "；".join(
                f"{prof} 缺少 {', '.join(miss)}" for prof, miss in incomplete
            )
            add("R 必需包", "warn", detail + "（首次分析时自动补齐）")
            warnings.append("部分 profile 环境缺少 R 包：" + detail)
        else:
            add("R 必需包", "ok", "profile 环境就绪: " + ", ".join(checked))
        add("R 可选包", "ok", "由 profile 环境按技能声明管理")
        missing_required = []
        missing_optional = []
    elif rscript:
        status = status or _r_package_status(required + optional, rscript=rscript)
        missing_required = [p for p in required if not status.get(p)]
        missing_optional = [p for p in optional if not status.get(p)]
        if missing_required:
            add("R 必需包", "fail", "缺少: " + ", ".join(missing_required))
            problems.append("缺少 R 必需包: " + ", ".join(missing_required))
        else:
            add("R 必需包", "ok", ", ".join(required) or "（无）")
        opt_detail = (
            "缺少可选: " + ", ".join(missing_optional)
            if missing_optional
            else ("已安装: " + ", ".join(optional) if optional else "（无）")
        )
        add("R 可选包", "warn" if missing_optional else "ok", opt_detail)
        if missing_optional:
            warnings.append("缺少 R 可选包: " + ", ".join(missing_optional))

    llm_status = "ok" if settings.llm_enabled else "warn"
    llm_detail = (
        f"{settings.llm_provider} · {settings.llm_model} · {settings.llm_base_url} · "
        f"API Key {'已配置' if settings.llm_api_key else '未配置'}"
        if settings.llm_enabled
        else f"provider={settings.llm_provider}; 未启用 LLM，将使用确定性规则模式"
    )
    add("LLM", llm_status, llm_detail)
    if not settings.llm_enabled:
        warnings.append("未启用 LLM（规则模式仍可完成常用流程）")
    env_file = PROJECT_ROOT / ".env"
    add("配置文件", "ok" if env_file.is_file() else "warn", str(env_file) + ("" if env_file.is_file() else "（未创建，使用默认值）"))

    console.print(table)
    console.print()
    if problems:
        console.print(Text("存在问题：", style=f"bold {R.ERROR}"))
        for item in problems:
            console.print(Text(f"  ✖ {item}", style=R.ERROR))
        if not rscript and not env_manager_path:
            console.print()
            console.print(Text(reason_r_missing_message(), style=R.WARNING))
        elif missing_required and not profile_pkg_mode:
            console.print(
                Text(
                    "提示：可运行 `BioA --install-r-packages` 自动安装技能声明的 R 包。",
                    style=R.WARNING,
                )
            )
    elif warnings:
        console.print(Text("基本可用，但有以下提示：", style=f"bold {R.WARNING}"))
        for item in warnings:
            console.print(Text(f"  ⚠ {item}", style=R.WARNING))
    else:
        console.print(Text("环境检查通过。", style=f"bold {R.SUCCESS}"))
    return 1 if problems else 0


def _select_project(args: argparse.Namespace) -> ProjectInfo:
    if args.new:
        return create_project(args.new, args.data_root)
    if args.project:
        return resolve_project(args.project, data_root=args.data_root)
    if args.data_root:
        current = resolve_project(None)
        return set_data_root(current.id, args.data_root)
    return resolve_project(None)


def _tui_mouse_enabled() -> bool:
    """Mouse capture is on by default; ``BIOA_TUI_MOUSE=0`` opts out."""
    value = os.environ.get("BIOA_TUI_MOUSE", "").strip().lower()
    if not value:
        return True
    return value not in ("0", "false", "no", "off")


def _tui_inline_enabled() -> bool:
    """Use the alternate-screen full-screen TUI by default (Claude Code style).

    The alternate screen gives Textual its partial ``ChopsUpdate`` diff engine
    (only changed cells are written — flicker-free and smooth over SSH),
    hides the cursor, enables mouse capture, and leaves the shell's previous
    scrollback untouched on exit.  Set ``BIOA_TUI_INLINE=1`` to run embedded
    inline in the current shell buffer instead.
    """
    value = os.environ.get("BIOA_TUI_INLINE", "").strip().lower()
    if value:
        return value not in ("0", "false", "no", "off")
    return False


def _tui_color_system() -> str | None:
    """Choose Textual's color depth for a smooth, Claude-style terminal UI.

    SSH clients frequently leave ``TERM=xterm`` even when they render 24-bit
    color, which makes Rich/Textual fall back to 16 ANSI colours and turns
    terminal images into coarse colour blocks.  Default to truecolor on
    modern terminals, use 256 colours inside multiplexers, and respect an
    explicit ``BIOA_TUI_COLOR_SYSTEM`` / ``TEXTUAL_COLOR_SYSTEM`` override.
    """
    explicit = (
        os.environ.get("BIOA_TUI_COLOR_SYSTEM", "").strip().lower()
    )
    aliases = {
        "truecolor": "truecolor",
        "24bit": "truecolor",
        "24-bit": "truecolor",
        "256": "256",
        "256color": "256",
        "eight_bit": "256",
        "standard": "standard",
        "16": "standard",
        "16color": "standard",
        "auto": "auto",
    }
    if explicit:
        return aliases.get(explicit, explicit)
    if os.environ.get("TEXTUAL_COLOR_SYSTEM"):
        return None
    term = os.environ.get("TERM", "").strip().lower()
    if term in ("", "dumb", "linux", "vt100", "vt220"):
        return None
    color_term = os.environ.get("COLORTERM", "").strip().lower()
    if color_term in ("truecolor", "24bit", "24-bit"):
        return "truecolor"
    term_program = os.environ.get("TERM_PROGRAM", "").strip().lower()
    if term_program in (
        "iterm.app", "wezterm", "vscode", "ghostty", "kitty", "hyper", "tabby",
    ):
        return "truecolor"
    if any(
        marker in term
        for marker in ("kitty", "alacritty", "wezterm", "foot", "direct", "contour")
    ):
        return "truecolor"
    if term.startswith(("screen", "tmux")) or os.environ.get("TMUX"):
        return "256"
    # Modern SSH terminals usually handle 24-bit SGR even when the remote
    # TERM is plain xterm; keep the full palette for figures and the UI.
    return "truecolor"


def _configure_tui_colors() -> None:
    choice = _tui_color_system()
    if choice:
        os.environ["TEXTUAL_COLOR_SYSTEM"] = choice


def _launch_tui(
    settings: Settings,
    project: ProjectInfo | None,
    *,
    blank_session: bool = False,
) -> int:
    _configure_tui_colors()
    try:
        from bioa.ui.terminal_image import probe_image_protocol

        detected_protocol = probe_image_protocol()
        if detected_protocol:
            os.environ.setdefault(
                "BIOA_DETECTED_IMAGE_PROTOCOL", detected_protocol
            )
    except Exception:
        pass
    try:
        from bioa.ui.tui import BioAApp
    except Exception as exc:
        print(f"无法加载 TUI（{exc}），回退到经典模式。", file=sys.stderr)
        return ClassicCLI(
            settings=settings,
            project=project or start_session(os.getcwd()),
            blank_session=blank_session,
        ).run_repl()
    try:
        from textual import constants as _textual_constants

        choice = os.environ.get("TEXTUAL_COLOR_SYSTEM")
        if choice:
            _textual_constants.COLOR_SYSTEM = choice
    except Exception:
        pass
    try:
        app = BioAApp(
            settings=settings,
            project=project,
            blank_session=blank_session if project is not None else None,
        )
        # Enable Textual mouse capture by default so the mouse wheel and the
        # right-hand scrollbar can scroll the conversation.  Set
        # BIOA_TUI_MOUSE=0 to opt out and leave all mouse handling to the
        # terminal (e.g. when relying purely on native drag selection).
        mouse_enabled = _tui_mouse_enabled()
        if _tui_inline_enabled():
            app.run(
                inline=True,
                inline_no_clear=True,
                mouse=mouse_enabled,
            )
        else:
            app.run(mouse=mouse_enabled)
        if getattr(app, "_shell_mode_requested", False):
            current = resolve_project(str(app.project.get("id")))
            return ClassicCLI(
                settings=settings,
                project=current,
                blank_session=False,
            ).run_repl()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"TUI 启动失败：{exc}", file=sys.stderr)
        print("已回退到经典命令行模式。", file=sys.stderr)
        return ClassicCLI(
            settings=settings,
            project=project or start_session(os.getcwd()),
            blank_session=blank_session,
        ).run_repl()


def _run_benchmark(
    settings: Settings,
    console: Console,
    *,
    selected: Sequence[str] | None = None,
    run_skills: bool = False,
    out_path: str | None = None,
    json_output: bool = False,
) -> int:
    import tempfile
    from pathlib import Path

    from bioa.benchmark import CASES, CASES_BY_NAME, run_all

    if selected:
        unknown = [name for name in selected if name not in CASES_BY_NAME]
        if unknown:
            print(f"未知 benchmark 案例：{unknown}；可用：{sorted(CASES_BY_NAME)}", file=sys.stderr)
            return 2
        cases = [CASES_BY_NAME[name] for name in selected]
    else:
        cases = list(CASES)
    with tempfile.TemporaryDirectory(prefix="bioa_benchmark_") as tmp:
        report = run_all(Path(tmp), cases=cases, run_skills=run_skills)
    target = Path(out_path) if out_path else Path(__file__).resolve().parents[1] / "benchmarks" / "reports" / "latest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if json_output:
        print(json.dumps(report.to_dict(), ensure_ascii=False))
    else:
        console.print(report.summary_text())
        console.print(Text(f"报告已写入：{target}", style=R.SUCCESS))
    return 0 if report.passed == report.total else 1


def _run_inspect_data(console: Console, paths: Sequence[str], *, json_output: bool = False) -> int:
    from pathlib import Path

    from bioa.data.profiler import DataProfiler

    profiler = DataProfiler()
    results = []
    for item in paths:
        try:
            results.append(profiler.inspect(Path(item)).model_dump())
        except Exception as exc:
            results.append({"path": item, "error": str(exc)})
    if json_output:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for res in results:
            if "error" in res:
                console.print(Text(f"{res['path']}: {res['error']}", style=R.ERROR))
                continue
            console.print(
                f"{res['path']}: type={res.get('data_type')} orientation={res.get('orientation')} "
                f"rows={res.get('n_rows')} cols={res.get('n_cols')} "
                f"scale_hint={res.get('expression_scale_hint')} gene_id={res.get('gene_id_type')}"
            )
    return 0 if all("error" not in r for r in results) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="BioA",
        description="BioA — 终端优先的生物信息学分析 Agent（输入 BioA 直接启动）",
        epilog=(
            "示例:\n"
            "  BioA                                  启动空白会话（直接在对话中给出数据路径）\n"
            "  BioA /path/to/data                    以指定目录启动 TUI\n"
            '  BioA -m "比较 treated 和 control 做差异分析"   单次执行\n'
            "  BioA --confirm                        确认待执行方案\n"
            "  BioA --classic / --shell              纯文本交互模式（shell 原生滚动）\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "prompt",
        nargs="*",
        help="单次消息；若只给一个已存在目录则绑定为当前项目的数据目录",
    )
    parser.add_argument("-p", "--project", help="项目名或 ID（不存在时自动创建）")
    parser.add_argument("-m", "--message", help="单次发送的消息（非交互模式）")
    parser.add_argument(
        "--action",
        choices=("message", "confirm", "cancel"),
        default=None,
        help="单次动作：message（默认）/ confirm / cancel",
    )
    parser.add_argument("--confirm", action="store_true", help="确认并执行待确认方案")
    parser.add_argument("--cancel", action="store_true", help="取消待确认方案")
    parser.add_argument(
        "-a",
        "--attach",
        action="append",
        default=[],
        metavar="KEY=PATH",
        help="附加输入文件（可重复），随单次消息发送",
    )
    parser.add_argument("--skill", help="显式指定技能名（单次模式）")
    parser.add_argument("--new", metavar="NAME", help="新建项目（可配合 --data-root）")
    parser.add_argument("--data-root", metavar="DIR", help="为项目绑定数据目录")
    parser.add_argument(
        "--output-dir",
        metavar="DIR",
        help="指定统一的分析结果输出目录（所有技能结果写入同一目录，不再按技能分文件夹）",
    )
    parser.add_argument("--list-projects", action="store_true", help="列出项目后退出")
    parser.add_argument(
        "--delete-project",
        metavar="NAME|ID",
        help="删除项目及其 BioA 记录（需配合 --yes；原始数据目录保留）",
    )
    parser.add_argument(
        "--reset-project",
        nargs="?",
        const="",
        metavar="NAME|ID",
        help="清空项目历史/上下文/任务/产物记录（保留项目；默认最近项目；需 --yes）",
    )
    parser.add_argument("--yes", "-y", action="store_true", help="确认删除/重置操作")
    parser.add_argument(
        "--purge-results",
        action="store_true",
        help="删除/重置项目时同时删除数据目录下的 BioA_results 结果目录",
    )
    parser.add_argument(
        "--classic",
        "--shell",
        dest="classic",
        action="store_true",
        help="使用 shell 原生滚动模式（纯文本交互模式，消息进入终端回滚缓冲区，使用终端自带滚动条）",
    )
    parser.add_argument("--tui", action="store_true", help="强制启动全屏 TUI（需要终端）")
    parser.add_argument("--json", action="store_true", help="单次模式以 JSON 输出结果")
    parser.add_argument("--no-llm", action="store_true", help="本次运行强制使用规则模式")
    parser.add_argument("--doctor", action="store_true", help="检查 Python / R / 技能 / LLM 环境")
    parser.add_argument(
        "--audit-skills",
        action="store_true",
        help="审计技能契约的输入能力声明（备选输入 / 对话内粘贴输入 / profile）并输出能力矩阵",
    )
    parser.add_argument(
        "--validate-skill",
        metavar="SKILL",
        help="校验技能验证报告（schema/哈希/是否为 stale）并报告 VALID/STALE/FAILED/NOT_VALIDATED",
    )
    parser.add_argument(
        "--validate-skill-execute",
        action="store_true",
        help="配合 --validate-skill：执行该技能适用的验证套件（L1 功能 / L2 已知答案统计验证）",
    )
    parser.add_argument(
        "--write-validation-report",
        action="store_true",
        help="配合 --validate-skill --validate-skill-execute：执行成功后将新验证报告写入技能包",
    )
    parser.add_argument(
        "--validate-skill-level",
        "--level",
        dest="validate_skill_level",
        metavar="LEVEL",
        help="配合 --validate-skill：要求验证状态为 VALID 且级别至少达到该级别（L0–L4）",
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="首次初始化：检测环境、生成 R 镜像配置与 Conda 建议脚本",
    )
    parser.add_argument(
        "--write-home-rprofile",
        action="store_true",
        help="配合 --init：把 BioA 镜像配置块写入 ~/.Rprofile（默认不修改用户家目录）",
    )
    parser.add_argument(
        "--skill-install",
        metavar="GIT_URL",
        help="从 Git 仓库安装第三方社区技能到社区技能目录",
    )
    parser.add_argument(
        "--skill-ref",
        metavar="REF",
        help="配合 --skill-install：指定分支/标签/提交",
    )
    parser.add_argument(
        "--skill-force",
        action="store_true",
        help="配合 --skill-install：覆盖同名的已安装社区技能（不会覆盖内置技能）",
    )
    parser.add_argument(
        "--install-r",
        action="store_true",
        help="准备 R 运行时：优先用 mamba/conda 创建隔离分析环境（无需 sudo），无 mamba 时回退系统包管理器",
    )
    parser.add_argument(
        "--replay",
        metavar="RUN_ID",
        help="使用归档输入和参数一键复现历史分析运行",
    )
    parser.add_argument(
        "--install-r-packages",
        action="store_true",
        help="安装所有技能声明的必需 R 包（有 mamba/conda 时按 profile 自动创建隔离环境）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅配合 --install-r：展示将执行的 mamba 创建命令或系统安装命令，不实际安装",
    )
    parser.add_argument(
        "--benchmark",
        nargs="*",
        metavar="CASE",
        help="运行内置科学基准测试（默认全部；可指定案例名）并输出报告",
    )
    parser.add_argument(
        "--benchmark-run-skills",
        action="store_true",
        help="配合 --benchmark：额外执行真实 R 技能做科学一致性检查（较慢）",
    )
    parser.add_argument(
        "--benchmark-out",
        metavar="FILE",
        help="配合 --benchmark：报告 JSON 输出路径（默认 benchmarks/reports/latest.json）",
    )
    parser.add_argument(
        "--inspect-data",
        nargs="+",
        metavar="FILE",
        help="对数据文件运行确定性 DataProfiler 并输出 JSON 画像",
    )
    parser.add_argument("--version", action="store_true", help="显示版本号")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    cleanup_requested = (
        args.delete_project is not None or args.reset_project is not None
    )
    if cleanup_requested:
        if args.delete_project is not None and args.reset_project is not None:
            parser.error("--delete-project 与 --reset-project 不能同时使用")
        if (
            args.prompt
            or args.message
            or args.project
            or args.new
            or args.confirm
            or args.cancel
            or args.action
            or args.attach
            or args.list_projects
            or args.doctor
            or args.audit_skills
            or args.validate_skill is not None
            or args.classic
            or args.tui
            or args.no_llm
            or args.skill
            or args.json
            or args.version
        ):
            parser.error(
                "--delete-project/--reset-project 不能与其他操作参数同时使用"
            )
    elif args.purge_results:
        parser.error("--purge-results 需要配合 --delete-project 或 --reset-project")
    elif args.yes:
        parser.error("--yes 仅用于 --delete-project 或 --reset-project")

    if args.version:
        print(f"BioA {__version__}")
        return 0

    settings = get_settings()
    if args.no_llm:
        settings = settings.model_copy(update={"llm_provider": "disabled"})

    console = Console(no_color=bool(args.json))

    if args.init:
        return _run_init(
            settings, console, write_home_rprofile=args.write_home_rprofile
        )

    if args.skill_install:
        return _run_skill_install(
            settings,
            console,
            args.skill_install,
            ref=args.skill_ref,
            force=args.skill_force,
        )

    if args.benchmark is not None:
        return _run_benchmark(
            settings,
            console,
            selected=args.benchmark,
            run_skills=args.benchmark_run_skills,
            out_path=args.benchmark_out,
            json_output=bool(args.json),
        )

    if args.inspect_data:
        return _run_inspect_data(console, args.inspect_data, json_output=bool(args.json))

    if args.doctor:
        return _run_doctor(settings, console)

    if args.audit_skills:
        return _run_audit_skills(settings, console, json_output=bool(args.json))

    if args.validate_skill is not None:
        return _run_validate_skill(
            settings,
            console,
            args.validate_skill,
            execute=bool(args.validate_skill_execute),
            write_report=bool(args.write_validation_report),
            json_output=bool(args.json),
            level=args.validate_skill_level,
        )
    if (
        args.validate_skill_execute
        or args.write_validation_report
        or args.validate_skill_level is not None
    ):
        parser.error(
            "--validate-skill-execute / --write-validation-report / "
            "--validate-skill-level 需要配合 --validate-skill 使用"
        )

    if args.install_r:
        return _run_install_r(settings, console, dry_run=args.dry_run)

    if args.install_r_packages:
        return _run_install_r_packages(settings, console)

    if args.replay:
        init_runtime(settings)
        try:
            report = replay_run(args.replay, settings)
        except Exception as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            else:
                console.print(Text(f"复现失败：{exc}", style=R.ERROR))
            return 1
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            console.print(
                Text(
                    f"复现完成：{report['skill']} "
                    f"{report['source_run_id']} -> {report['replay_run_id']}",
                    style=R.SUCCESS if report["ok"] else R.ERROR,
                )
            )
            console.print(
                "产物哈希一致：" + ("是" if report["artifact_hashes_match"] else "否")
            )
            if report["mismatched_artifacts"]:
                console.print(f"不一致产物：{report['mismatched_artifacts']}")
            for art in report["artifacts"]:
                console.print(f"- [{art['kind']}] {art['artifact']}: {art['path']}")
            console.print(f"manifest: {report['manifest_path']}")
        return 0 if report["ok"] else 1

    if cleanup_requested:
        init_runtime(settings)
        cleanup_kind = "delete" if args.delete_project is not None else "reset"
        raw_target = (
            args.delete_project
            if cleanup_kind == "delete"
            else (args.reset_project or None)
        )
        try:
            preview = project_cleanup_preview(raw_target, settings)
        except LookupError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        if not args.yes:
            console.print(
                R.cleanup_preview_renderable(
                    preview,
                    action=cleanup_kind,
                    purge_results=args.purge_results,
                )
            )
            flag = (
                "--delete-project"
                if cleanup_kind == "delete"
                else "--reset-project"
            )
            hint = (
                f"BioA {flag} {preview.name} --yes"
                + (" --purge-results" if args.purge_results else "")
            )
            console.print(
                Text(f"确认无误请再次执行：{hint}", style=R.WARNING)
            )
            return 0
        try:
            if cleanup_kind == "delete":
                result = delete_project(
                    preview.project_id,
                    settings=settings,
                    purge_results=args.purge_results,
                )
            else:
                result = reset_project(
                    preview.project_id,
                    settings=settings,
                    purge_results=args.purge_results,
                )
        except Exception as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        console.print(R.cleanup_result_text(result))
        return 0

    if args.list_projects:
        init_runtime(settings)
        _print_projects(console)
        return 0

    # ---- normalize one-shot message / positional args --------------------
    message: str | None = args.message
    data_root: str | None = args.data_root
    if args.prompt:
        if message is not None:
            parser.error("不能同时使用 -m/--message 和位置参数")
        if len(args.prompt) == 1 and data_root is None and args.new is None:
            candidate = Path(args.prompt[0]).expanduser()
            if candidate.is_dir():
                data_root = str(candidate)
            else:
                message = args.prompt[0]
        else:
            message = " ".join(args.prompt).strip()

    args.data_root = data_root
    action = args.action or "message"
    if args.confirm and args.cancel:
        parser.error("--confirm 与 --cancel 不能同时使用")
    if args.confirm:
        if action != "message":
            parser.error("--confirm 与 --action 冲突")
        action = "confirm"
    if args.cancel:
        if action != "message":
            parser.error("--cancel 与 --action 冲突")
        action = "cancel"
    one_shot = message is not None or action != "message"
    if args.action and action == "message" and message is None:
        parser.error("--action message 需要配合 -m/--message 或位置参数")
    if one_shot and message is not None and action != "message":
        parser.error("确认/取消动作不能再附带消息")
    if args.json and not one_shot:
        parser.error("--json 仅适用于单次模式（-m 或 --confirm/--cancel）")
    if args.new and one_shot and action != "message":
        parser.error("--new 不能与确认/取消动作一起使用")

    try:
        attachments = _parse_attachments(args.attach)
    except ValueError as exc:
        parser.error(str(exc))

    init_runtime(settings)

    fresh_session = (
        not one_shot
        and not args.new
        and not args.project
        and not args.data_root
        and not args.prompt
    )
    try:
        if fresh_session:
            # Startup working directory defaults to the current directory.
            project = start_session(os.getcwd())
        else:
            project = _select_project(args)
    except (ValueError, LookupError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.output_dir:
        try:
            set_output_dir(
                project.id, args.output_dir, relative_to_data_root=False
            )
        except Exception as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2

    if args.new and not one_shot:
        root_text = f" · 数据目录 {project.data_root}" if project.data_root else ""
        print(f"已创建项目：{project.name} ({project.id}){root_text}")
        return 0

    if one_shot:
        try:
            result: TurnResult = send_message(
                project.id,
                content=message if action == "message" else None,
                action=action,
                attachments=attachments,
                explicit_skill=args.skill,
                settings=settings,
            )
        except (PathNotAllowedError, SkillContractError, ValueError, LookupError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            else:
                print(f"错误：{exc}", file=sys.stderr)
            return 2
        print_turn(result, console, json_mode=args.json)
        return 0

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if args.tui and not interactive:
        print("错误：--tui 需要交互式终端（stdin/stdout 均为 TTY）。", file=sys.stderr)
        return 2
    if args.classic or not interactive:
        cli = ClassicCLI(
            settings=settings,
            project=project,
            console=Console(),
            blank_session=fresh_session,
        )
        return cli.run_repl()
    return _launch_tui(settings, project, blank_session=fresh_session)


if __name__ == "__main__":
    raise SystemExit(main())
