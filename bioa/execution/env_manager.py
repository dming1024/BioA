"""Analysis-layer environment manager (dual-track: uv app + Mamba R profiles).

The BioA application itself runs in the lightweight uv-managed Python
environment.  Analysis skills declare an optional ``environment.profile`` in
``skill.md`` (for example ``bioa-transcriptomics``).  This module resolves the
R executable for a skill:

1. If a profile environment already exists under ``settings.env_root`` and
   contains the required R packages, use its ``bin/Rscript`` directly.
2. In ``auto`` mode, if the existing R runtime already satisfies the skill's
   dependencies, keep using it (zero migration cost, works in Docker/current
   servers).
3. Otherwise, when mamba/micromamba/conda is available, lazily create/update the
   profile environment from conda-forge/bioconda under a file lock.
4. If mamba is unavailable or creation fails, fall back to the legacy Rscript
   + CRAN/Bioconductor installer.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from bioa.core.config import Settings, get_settings
from bioa.execution.r_packages import (
    CONDA_PACKAGE_MAP,
    conda_package_name,
    install_r_packages,
    package_status,
    rscript_path,
)
from bioa.execution.r_runtime import detect_r_version
from bioa.skills.contract import EnvironmentSpec, Entrypoint, SkillContract

BASE_R_PACKAGES = (
    "ggplot2", "jsonlite", "data.table", "pheatmap", "gridExtra", "ggrepel",
)

ENV_PROFILES: dict[str, dict[str, Any]] = {
    "bioa-base": {
        "description": "基础 R 环境：常用绘图、JSON、数据表与热图包",
        "r_packages": BASE_R_PACKAGES,
        "conda_packages": (),
        "python_packages": (),
    },
    "bioa-transcriptomics": {
        "description": "转录组分析：差异表达、标准化、批次校正、富集/GSEA 与注释",
        "r_packages": BASE_R_PACKAGES + (
            "edgeR", "limma", "DESeq2", "fgsea",
            "org.Hs.eg.db", "GO.db", "AnnotationDbi",
        ),
        "conda_packages": (),
        "python_packages": (),
    },
    "bioa-omics": {
        "description": "组学扩展：WGCNA、生存分析、ROC、PPI 网络",
        "r_packages": BASE_R_PACKAGES + ("WGCNA", "survival", "pROC", "igraph"),
        "conda_packages": (),
        "python_packages": (),
    },
    "bioa-singlecell": {
        "description": "单细胞可选环境（后续 Seurat/Scanpy 技能使用）",
        "r_packages": BASE_R_PACKAGES,
        "conda_packages": ("r-seurat",),
        "python_packages": ("scanpy", "anndata", "umap-learn"),
    },
}

DEFAULT_CHANNELS = ("conda-forge", "bioconda")


@dataclass
class EnvironmentResolution:
    backend: str = "legacy"  # legacy | mamba
    profile: str | None = None
    prefix: str | None = None
    rscript: str = "Rscript"
    extra_env: dict[str, str] = field(default_factory=dict)
    available: bool = False
    needs_create: bool = False
    missing_packages: list[str] = field(default_factory=list)
    manager: str | None = None
    spec_hash: str | None = None
    reason: str | None = None
    manifest: dict[str, Any] | None = None

    def to_dict(self, *, include_env: bool = False) -> dict[str, Any]:
        data = {
            "backend": self.backend,
            "profile": self.profile,
            "prefix": self.prefix,
            "rscript": self.rscript,
            "available": self.available,
            "needs_create": self.needs_create,
            "missing_packages": list(self.missing_packages),
            "manager": self.manager,
            "spec_hash": self.spec_hash,
            "reason": self.reason,
        }
        if include_env:
            data["env"] = dict(self.extra_env)
        return data


def _profile_names() -> list[str]:
    return sorted(ENV_PROFILES)


class EnvManager:
    """Resolve/create per-profile analysis environments for skills."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        runner: Callable[..., Any] | None = None,
        timeout: float = 1800.0,
    ):
        self.settings = settings or get_settings()
        self._runner = runner
        self.timeout = timeout
        self._manager_cache: tuple[bool, str | None] | None = None

    # --- discovery -------------------------------------------------------
    def manager(self) -> str | None:
        if self._manager_cache is None:
            override = os.environ.get("BIOA_CONDA_MANAGER", "").strip()
            if override and Path(override).exists():
                self._manager_cache = (True, override)
            else:
                found = None
                for candidate in ("mamba", "micromamba", "conda"):
                    path = shutil.which(candidate)
                    if path:
                        found = path
                        break
                self._manager_cache = (True, found)
        return self._manager_cache[1]

    def backend(self) -> str:
        value = str(getattr(self.settings, "analysis_env_backend", "auto")).strip().lower()
        return value if value in ("auto", "legacy", "mamba") else "auto"

    def env_root(self) -> Path:
        root = Path(getattr(self.settings, "env_root", "envs"))
        root.mkdir(parents=True, exist_ok=True)
        return root

    def env_prefix(self, profile: str) -> Path:
        return self.env_root() / profile

    def profile_for(self, contract: SkillContract) -> str:
        env = getattr(contract, "environment", None)
        return env.profile if env is not None else "bioa-base"

    def profile_rscript(self, profile: str) -> str | None:
        """Return the profile environment's ``Rscript`` path when it exists."""
        path = self.env_prefix(profile) / "bin" / "Rscript"
        return str(path) if path.is_file() else None

    def existing_profile_rscript(
        self, *, preferred: str = "bioa-base"
    ) -> tuple[str, str] | None:
        """Return ``(rscript, profile)`` for the first existing profile env."""
        order = [preferred] + [p for p in _profile_names() if p != preferred]
        for profile in order:
            rscript = self.profile_rscript(profile)
            if rscript:
                return rscript, profile
        return None

    def profile_manifest_path(self, profile: str) -> Path:
        return self.env_prefix(profile) / ".bioa_env.json"

    def read_profile_manifest(self, profile: str) -> dict[str, Any] | None:
        path = self.profile_manifest_path(profile)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def profile_contract(
        self,
        profile: str = "bioa-base",
        *,
        extra_r_packages: list[str] | None = None,
    ) -> SkillContract:
        """Build a synthetic contract for creating/verifying one profile."""
        if profile not in ENV_PROFILES:
            raise ValueError(
                f"未知分析环境 profile {profile!r}；可用: {', '.join(_profile_names())}"
            )
        return SkillContract(
            name=f"env:{profile}",
            version="0",
            language="r",
            description=ENV_PROFILES[profile].get("description", ""),
            entrypoint=Entrypoint(file="", call=""),
            params={},
            inputs={},
            outputs=(),
            dependencies={
                "r_packages": [str(p) for p in (extra_r_packages or []) if str(p).strip()]
            },
            validation={},
            path=Path(self.env_root()),
            environment=EnvironmentSpec(profile=profile),
        )

    # --- specs -----------------------------------------------------------
    def profile_spec(self, profile: str, contract: SkillContract | None = None) -> dict[str, Any]:
        if profile not in ENV_PROFILES:
            raise ValueError(
                f"未知分析环境 profile {profile!r}；可用: {', '.join(_profile_names())}"
            )
        info = ENV_PROFILES[profile]
        r_packages: list[str] = list(info.get("r_packages") or ())
        conda_packages: list[str] = list(info.get("conda_packages") or ())
        python_packages: list[str] = list(info.get("python_packages") or ())
        r_version = ">=4.3"
        if contract is not None:
            env = getattr(contract, "environment", None)
            if env is not None:
                if env.r_version:
                    r_version = env.r_version
                r_packages.extend(env.r_packages)
                conda_packages.extend(env.conda_packages)
                python_packages.extend(env.python_packages)
            deps = contract.dependencies or {}
            for pkg in deps.get("r_packages") or []:
                r_packages.append(str(pkg))
            for pkg in deps.get("r_optional") or []:
                # Optional heavy packages (e.g. DESeq2) are installed when the
                # profile already includes them; otherwise not forced here.
                r_packages.append(str(pkg))
        r_packages = list(dict.fromkeys(p for p in r_packages if p))
        python_packages = list(dict.fromkeys(p for p in python_packages if p))
        mapped = []
        unmapped = []
        for pkg in r_packages:
            cname = conda_package_name(pkg)
            if cname:
                mapped.append(cname)
            else:
                unmapped.append(pkg)
        mapped.extend(conda_packages)
        mapped = list(dict.fromkeys(mapped))
        spec_payload = {
            "profile": profile,
            "r_version": r_version,
            "conda_packages": sorted(mapped),
            "python_packages": sorted(python_packages),
            "unmapped_r_packages": sorted(unmapped),
        }
        digest = hashlib.sha256(
            json.dumps(spec_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        return {
            "profile": profile,
            "r_version": r_version,
            "r_packages": r_packages,
            "conda_packages": mapped,
            "unmapped_r_packages": unmapped,
            "python_packages": python_packages,
            "spec_hash": digest,
        }

    def preview_create_command(
        self,
        profile: str = "bioa-base",
        contract: SkillContract | None = None,
    ) -> list[str] | None:
        """Return the mamba/conda create command for a profile (or None)."""
        if profile not in ENV_PROFILES:
            raise ValueError(
                f"未知分析环境 profile {profile!r}；可用: {', '.join(_profile_names())}"
            )
        manager = self.manager()
        if not manager or self.backend() == "legacy":
            return None
        spec = self.profile_spec(profile, contract)
        prefix = self.env_prefix(profile)
        python_pkgs = list(spec["python_packages"])
        python_spec = ["python>=3.11"] if python_pkgs else []
        return [
            manager, "create", "-y", "-p", str(prefix),
            "-c", DEFAULT_CHANNELS[0], "-c", DEFAULT_CHANNELS[1],
            f"r-base{spec['r_version']}",
            *python_spec,
            *spec["conda_packages"],
            *python_pkgs,
        ]

    # --- resolution ------------------------------------------------------
    def prefix_env(self, profile: str, prefix: Path) -> dict[str, str]:
        return {
            "CONDA_PREFIX": str(prefix),
            "PATH": f"{prefix / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
            "BIOA_ANALYSIS_ENV_PROFILE": profile,
            "BIOA_ANALYSIS_ENV_PREFIX": str(prefix),
        }

    def verify_profile_env(
        self,
        profile: str,
        contract: SkillContract,
    ) -> tuple[bool, list[str], Path]:
        prefix = self.env_prefix(profile)
        rscript = prefix / "bin" / "Rscript"
        spec = self.profile_spec(profile, contract)
        required_r = list(spec["r_packages"])
        if not rscript.is_file():
            return False, required_r, prefix
        status = package_status(required_r, rscript=str(rscript)) if required_r else {}
        missing = [
            name for name in required_r
            if not bool((status.get(name) or {}).get("installed"))
        ]
        return (not missing), missing, prefix

    def _legacy_missing(self, contract: SkillContract) -> list[str]:
        required = [
            str(pkg)
            for pkg in ((contract.dependencies or {}).get("r_packages") or [])
            if str(pkg).strip()
        ]
        if not required:
            return []
        legacy_r = rscript_path()
        if not legacy_r:
            return required
        status = package_status(required, rscript=legacy_r)
        return [
            name for name in required
            if not bool((status.get(name) or {}).get("installed"))
        ]

    def resolve(
        self,
        contract: SkillContract,
        *,
        legacy_missing: list[str] | None = None,
        legacy_rscript: str | None = None,
        force_profile: bool = False,
    ) -> EnvironmentResolution:
        profile = self.profile_for(contract)
        if profile not in ENV_PROFILES:
            return EnvironmentResolution(
                backend="legacy",
                profile=profile,
                rscript=legacy_rscript or rscript_path() or "Rscript",
                available=False,
                reason=f"未知分析环境 profile {profile!r}",
            )
        backend_name = self.backend()
        legacy_r = legacy_rscript if legacy_rscript is not None else rscript_path()
        if legacy_missing is None:
            legacy_missing = self._legacy_missing(contract)
        spec = self.profile_spec(profile, contract)
        prefix = self.env_prefix(profile)
        prefix_rscript = prefix / "bin" / "Rscript"

        # 1) Existing profile environment (usable even without mamba binary).
        if prefix_rscript.is_file():
            ok, missing, _ = self.verify_profile_env(profile, contract)
            if ok:
                return EnvironmentResolution(
                    backend="mamba",
                    profile=profile,
                    prefix=str(prefix),
                    rscript=str(prefix_rscript),
                    extra_env=self.prefix_env(profile, prefix),
                    available=True,
                    missing_packages=[],
                    manager=self.manager(),
                    spec_hash=spec["spec_hash"],
                    manifest=self.read_profile_manifest(profile),
                    reason="existing profile environment satisfies dependencies",
                )
            manager = self.manager()
            if manager and backend_name != "legacy":
                return EnvironmentResolution(
                    backend="mamba",
                    profile=profile,
                    prefix=str(prefix),
                    rscript=str(prefix_rscript),
                    extra_env=self.prefix_env(profile, prefix),
                    available=False,
                    needs_create=True,
                    missing_packages=missing,
                    manager=manager,
                    spec_hash=spec["spec_hash"],
                    manifest=self.read_profile_manifest(profile),
                    reason="profile environment exists but is missing packages",
                )

        if backend_name != "legacy":
            manager = self.manager()
            if manager:
                if (
                    backend_name == "auto"
                    and legacy_r
                    and not legacy_missing
                    and not force_profile
                ):
                    return EnvironmentResolution(
                        backend="legacy",
                        profile=profile,
                        rscript=legacy_r,
                        extra_env={},
                        available=True,
                        missing_packages=[],
                        manager=manager,
                        spec_hash=spec["spec_hash"],
                        reason="existing R environment satisfies skill deps; profile not created",
                    )
                env_spec = getattr(contract, "environment", None)
                auto_create = True if env_spec is None else env_spec.auto_create
                if not auto_create:
                    return EnvironmentResolution(
                        backend="mamba",
                        profile=profile,
                        prefix=str(prefix),
                        rscript=str(prefix_rscript),
                        extra_env=self.prefix_env(profile, prefix),
                        available=False,
                        needs_create=False,
                        missing_packages=list(legacy_missing),
                        manager=manager,
                        spec_hash=spec["spec_hash"],
                        reason="profile environment missing and auto_create=false",
                    )
                return EnvironmentResolution(
                    backend="mamba",
                    profile=profile,
                    prefix=str(prefix),
                    rscript=str(prefix_rscript),
                    extra_env=self.prefix_env(profile, prefix),
                    available=False,
                    needs_create=True,
                    missing_packages=list(legacy_missing),
                    manager=manager,
                    spec_hash=spec["spec_hash"],
                    reason=(
                        f"analysis profile {profile!r} not created yet"
                        if not prefix_rscript.is_file()
                        else f"profile {profile!r} missing packages"
                    ),
                )
            # No mamba/conda manager: fall through to legacy mode.

        # Legacy fallback (system/user Rscript).
        rscript = legacy_r or "Rscript"
        return EnvironmentResolution(
            backend="legacy",
            profile=profile,
            rscript=rscript,
            extra_env={},
            available=bool(legacy_r),
            missing_packages=list(legacy_missing),
            manager=self.manager(),
            spec_hash=spec["spec_hash"],
            reason=(
                "mamba/conda not available; using legacy Rscript"
                if backend_name != "legacy" and not self.manager()
                else "legacy Rscript backend"
            ),
        )

    # --- creation / installation ----------------------------------------
    @contextmanager
    def _profile_lock(self, profile: str):
        lock_path = self.env_root() / f".{profile}.lock"
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except OSError:
                pass
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()

    def _run_cmd(self, argv: list[str], timeout: float) -> tuple[int, str, str]:
        if self._runner is not None:
            proc = self._runner(argv, capture_output=True, text=True, timeout=timeout)
            return (
                int(getattr(proc, "returncode", 1)),
                getattr(proc, "stdout", "") or "",
                getattr(proc, "stderr", "") or "",
            )
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            return proc.returncode, proc.stdout or "", proc.stderr or ""
        except subprocess.TimeoutExpired:
            return 124, "", f"command timed out after {timeout:.0f}s"
        except OSError as exc:
            return 127, "", str(exc)

    def _write_profile_manifest(
        self,
        profile: str,
        prefix: Path,
        spec: dict[str, Any],
        *,
        manager: str | None,
        action: str,
        detail: str = "",
    ) -> dict[str, Any]:
        rscript = prefix / "bin" / "Rscript"
        manifest = {
            "format": "bioa.analysis_env/v1",
            "profile": profile,
            "description": ENV_PROFILES.get(profile, {}).get("description", ""),
            "prefix": str(prefix),
            "spec_hash": spec["spec_hash"],
            "r_version_requested": spec["r_version"],
            "r_version_detected": detect_r_version(str(rscript)) if rscript.is_file() else None,
            "r_packages": spec["r_packages"],
            "conda_packages": spec["conda_packages"],
            "python_packages": spec["python_packages"],
            "channels": list(DEFAULT_CHANNELS),
            "manager": manager,
            "last_action": action,
            "last_detail": detail[-500:] if detail else "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        path = prefix / ".bioa_env.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return manifest

    def ensure_env(
        self,
        contract: SkillContract,
        *,
        progress: Callable[[str], None] | None = None,
        legacy_missing: list[str] | None = None,
        legacy_rscript: str | None = None,
        force: bool = False,
    ) -> EnvironmentResolution:
        """Ensure the contract's profile environment exists and is complete.

        Never called unless the user already confirmed analysis execution (or
        explicitly runs a setup command).  Falls back to legacy Rscript when
        mamba is unavailable.
        """
        resolution = self.resolve(
            contract,
            legacy_missing=legacy_missing,
            legacy_rscript=legacy_rscript,
            force_profile=force,
        )
        if resolution.available or not resolution.needs_create:
            return resolution
        manager = resolution.manager or self.manager()
        profile = resolution.profile or self.profile_for(contract)
        if not manager:
            return self._failed_resolution(
                contract, profile, "未找到 mamba/micromamba/conda，无法创建分析环境"
            )
        try:
            spec = self.profile_spec(profile, contract)
        except ValueError as exc:
            return self._failed_resolution(contract, profile, str(exc))
        prefix = self.env_prefix(profile)
        env_root = self.env_root()
        env_root.mkdir(parents=True, exist_ok=True)

        with self._profile_lock(profile):
            ok, missing, _ = self.verify_profile_env(profile, contract)
            if not ok and not missing and (prefix / "bin" / "Rscript").is_file():
                ok = True
            if ok:
                return self.resolve(
                    contract,
                    legacy_missing=legacy_missing,
                    legacy_rscript=legacy_rscript,
                    force_profile=force,
                )

            existing = (prefix / "bin" / "Rscript").is_file()
            conda_pkgs = list(spec["conda_packages"])
            python_pkgs = list(spec["python_packages"])
            if existing:
                missing_conda = [
                    conda_package_name(p)
                    for p in missing
                    if conda_package_name(p)
                ]
                missing_conda = [c for c in missing_conda if c]
                missing_conda.extend(
                    c for c in conda_pkgs if c not in missing_conda and c in ("r-seurat",)
                )
                if not missing_conda:
                    missing_conda = conda_pkgs
                argv = [
                    manager, "install", "-y", "-p", str(prefix),
                    "-c", DEFAULT_CHANNELS[0], "-c", DEFAULT_CHANNELS[1],
                    *missing_conda,
                ]
                action = "install"
                if progress:
                    progress(f"安装缺失 R 包到分析环境 {profile}: {', '.join(missing_conda)}")
            else:
                if python_pkgs:
                    python_spec = ["python>=3.11"]
                else:
                    python_spec = []
                argv = [
                    manager, "create", "-y", "-p", str(prefix),
                    "-c", DEFAULT_CHANNELS[0], "-c", DEFAULT_CHANNELS[1],
                    f"r-base{spec['r_version']}",
                    *python_spec,
                    *conda_pkgs,
                    *python_pkgs,
                ]
                action = "create"
                if progress:
                    progress(f"创建分析环境 {profile}: {', '.join(conda_pkgs + python_pkgs)}")
            code, stdout, stderr = self._run_cmd(argv, self.timeout)
            detail = (stderr or stdout or "").strip()
            if code != 0:
                return self._failed_resolution(
                    contract,
                    profile,
                    f"环境 {action} 失败（exit={code}）：{detail[-400:]}",
                )

            # Verify; for any R package not provided by conda, fall back to
            # the CRAN/Bioconductor installer into the profile R library.
            ok, missing_after, _ = self.verify_profile_env(profile, contract)
            if not ok:
                prefix_rscript = str(prefix / "bin" / "Rscript")
                if Path(prefix_rscript).is_file() and missing_after:
                    report = install_r_packages(
                        missing_after,
                        rscript=prefix_rscript,
                        backend="rscript",
                    )
                    detail = detail + "\n" + (report.error or "")
                    ok, missing_after, _ = self.verify_profile_env(profile, contract)
                    if not ok:
                        return self._failed_resolution(
                            contract,
                            profile,
                            "环境创建后仍缺少 R 包："
                            + ", ".join(missing_after)
                            + (f"；{report.error}" if report.error else ""),
                        )
                else:
                    return self._failed_resolution(
                        contract,
                        profile,
                        "环境创建后未找到 Rscript 或仍缺少包："
                        + ", ".join(missing_after),
                    )
            manifest = self._write_profile_manifest(
                profile,
                prefix,
                spec,
                manager=manager,
                action=action,
                detail=detail,
            )
            return EnvironmentResolution(
                backend="mamba",
                profile=profile,
                prefix=str(prefix),
                rscript=str(prefix / "bin" / "Rscript"),
                extra_env=self.prefix_env(profile, prefix),
                available=True,
                missing_packages=[],
                manager=manager,
                spec_hash=spec["spec_hash"],
                manifest=manifest,
                reason="profile environment ready",
            )

    def ensure_profile(
        self,
        profile: str = "bioa-base",
        *,
        progress: Callable[[str], None] | None = None,
    ) -> EnvironmentResolution:
        """Create/verify a profile environment without a concrete skill.

        Used by ``BioA --install-r`` so the dual-track mamba backend can
        provision an isolated R runtime instead of installing system R.
        """
        contract = self.profile_contract(profile)
        return self.ensure_env(contract, progress=progress, force=True)

    def _failed_resolution(
        self,
        contract: SkillContract,
        profile: str,
        reason: str,
    ) -> EnvironmentResolution:
        prefix = self.env_prefix(profile)
        return EnvironmentResolution(
            backend="mamba",
            profile=profile,
            prefix=str(prefix),
            rscript=str(prefix / "bin" / "Rscript"),
            extra_env=self.prefix_env(profile, prefix),
            available=False,
            needs_create=False,
            missing_packages=list(
                ((contract.dependencies or {}).get("r_packages") or [])
            ),
            manager=self.manager(),
            reason=reason,
        )

    def list_profiles(self) -> list[dict[str, Any]]:
        out = []
        for name, info in ENV_PROFILES.items():
            prefix = self.env_prefix(name)
            rscript = prefix / "bin" / "Rscript"
            out.append({
                "profile": name,
                "description": info.get("description", ""),
                "prefix": str(prefix),
                "exists": rscript.is_file(),
                "r_packages": [str(p) for p in info.get("r_packages") or ()],
                "conda_packages": [str(p) for p in info.get("conda_packages") or ()],
                "python_packages": [str(p) for p in info.get("python_packages") or ()],
                "manifest": self.read_profile_manifest(name),
            })
        return out
