"""Detection and installation of R packages.

The conversational agent uses this module when a user asks to install one or
more R packages (or when a skill fails because a package is missing):

1. check which packages are already available via a single ``Rscript`` call;
2. install the rest through CRAN mirrors, falling back to Bioconductor
   (``BiocManager``) and GitHub specs (``owner/repo``);
3. verify after every attempt and keep trying alternative sources until the
   package is usable;
4. stop early when the failure is an obvious irreconcilable environment
   conflict (R version mismatch, missing system compilation libraries,
   unwritable R library) and report it clearly.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._]*$")
_GITHUB_SPEC_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

DEFAULT_CRAN_MIRRORS = (
    "https://cloud.r-project.org",
    "https://mirrors.tuna.tsinghua.edu.cn/CRAN",
    "https://mirrors.ustc.edu.cn/CRAN",
    "https://mirrors.aliyun.com/CRAN",
)

# R package -> conda-forge/bioconda package name used when BioA runs inside a
# Conda environment (or BIOA_CONDA_ENV/BIOA_CONDA_PREFIX is configured).
CONDA_PACKAGE_MAP = {
    "DESeq2": "bioconductor-deseq2",
    "edgeR": "bioconductor-edger",
    "limma": "bioconductor-limma",
    "AnnotationDbi": "bioconductor-annotationdbi",
    "org.Hs.eg.db": "bioconductor-org.hs.eg.db",
    "GO.db": "bioconductor-go.db",
    "WGCNA": "r-wgcna",
    "fgsea": "bioconductor-fgsea",
    "Seurat": "r-seurat",
    "ggplot2": "r-ggplot2",
    "jsonlite": "r-jsonlite",
    "data.table": "r-data.table",
    "gridExtra": "r-gridextra",
    "pheatmap": "r-pheatmap",
    "pROC": "r-proc",
    "survival": "r-survival",
    "igraph": "r-igraph",
    "ggrepel": "r-ggrepel",
}

# ---------------------------------------------------------------------------
# User-message parsing
# ---------------------------------------------------------------------------

_INSTALL_CUE_RE = re.compile(
    r"(?:安装|装上|装好|装一下|装个|装下|装了|补装|重装|"
    r"install(?:ing)?|reinstall)",
    re.IGNORECASE,
)
_R_CONTEXT_RE = re.compile(
    r"(?:r\s*包|r\s*语言|\br\s*packages?\b|\br\s*pkg\b|\bcran\b|"
    r"bioconductor|biocmanager|install\.packages|install_github|"
    r"requirenamespace|library\s*\()",
    re.IGNORECASE,
)
_NON_R_CONTEXT_RE = re.compile(
    r"(?:\bpython\b|\bpip3?\b|\bconda\b|\bmamba\b|\bnpm\b|\byarn\b|"
    r"\bnode(?:js)?\b|\bjulia\b|\bperl\b|\bruby\b|\bapt(?:-get)?\b|"
    r"\byum\b|\bdnf\b|\bbrew\b|\brpm\b|\bdeb\b)",
    re.IGNORECASE,
)
_INSTALL_CALL_RE = re.compile(
    r"(?:install\.packages|BiocManager::install|biocLite|"
    r"(?:[A-Za-z0-9_.]+::)?install_github|pak::pak|renv::install)"
    r"\s*\((.*?)\)",
    re.IGNORECASE | re.DOTALL,
)
_QUOTED_RE = re.compile(r"['\"`]([A-Za-z][A-Za-z0-9._/-]*)['\"`]")
_GITHUB_SPEC_IN_TEXT_RE = re.compile(
    r"(?:github\.com/|github:|install_github\s*\(\s*['\"]?)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z][A-Za-z0-9._]*)(?![A-Za-z0-9_])")
_EN_CUT_RE = re.compile(
    r"\b(?:for|to|so|because|since|if|when|with|via|from|using|into|onto|"
    r"as|that|which|in\s+order|then|after|before|please)\b",
    re.IGNORECASE,
)
_CN_CUT_RE = re.compile(
    r"(?:用于|用来|以便|然后|之后|接着|并且|再做|再跑|同时|并且|来|去|并|做|跑|分析|画)"
)

_STOPWORDS = {
    "a", "an", "and", "any", "about", "after", "again", "all", "also",
    "analysis", "app", "application", "apt", "apt-get", "are", "as", "at",
    "available", "be", "because", "been", "before", "binary", "bioc",
    "bioconductor", "biocmanager", "bioinformatics", "brew", "by", "c", "can",
    "catch", "character", "code", "conda", "could", "cran", "create", "data",
    "deb", "depend", "dependencies", "dependency", "depends", "devtools",
    "did", "dir", "dnf", "do", "does", "draw", "first", "for", "from", "get",
    "getenv", "gitlab", "github", "got", "had", "has", "have", "help", "here",
    "in", "install", "install.packages", "installed", "installing", "installs",
    "into", "is", "it", "its", "julia", "latest", "lib", "libraries",
    "library", "libs", "like", "list", "make", "mamba", "me", "might",
    "mirror", "mirrors", "missing", "module", "modules", "must", "my", "na",
    "need", "needed", "needs", "new", "nginx", "node", "nodejs", "npm", "null",
    "of", "on", "onto", "options", "or", "pak", "perl", "pip", "pip3",
    "package", "packages", "pkg", "pkgs", "please", "plot", "plots", "python",
    "quiet", "r", "reinstall", "recursive", "remotes", "renv", "repo", "repos",
    "require", "requirenamespace", "required", "ruby", "run", "running",
    "script", "should", "showwarnings", "since", "so", "software", "some",
    "source", "sure", "sys", "system", "systemd", "that", "the", "then",
    "there", "these", "this", "those", "to", "today", "tool", "tools", "true",
    "try", "use", "used", "using", "version", "versions", "via", "want",
    "wants", "was", "we", "were", "when", "while", "will", "with", "without",
    "would", "yarn", "you",
}


def _dedupe(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _valid_package_name(token: str) -> bool:
    return bool(_PACKAGE_NAME_RE.match(token)) and token.lower() not in _STOPWORDS


def _valid_github_spec(token: str) -> bool:
    return bool(_GITHUB_SPEC_RE.match(token))


def _extract_tokens(segment: str, *, keep_cut: bool = False) -> list[str]:
    """Extract plausible R package names from a message segment."""
    text = segment or ""
    if not keep_cut:
        cn_cut = _CN_CUT_RE.search(text)
        if cn_cut:
            text = text[: cn_cut.start()]
        en_cut = _EN_CUT_RE.search(text)
        if en_cut:
            text = text[: en_cut.start()]
    found: list[str] = []
    for match in _TOKEN_RE.finditer(text):
        token = match.group(1).strip(".")
        if token and _valid_package_name(token):
            found.append(token)
    return found


def normalize_package_names(raw: Any) -> list[str]:
    """Normalize package names coming from LLM tool arguments or CLI input."""
    items: list[str] = []
    if raw is None:
        return items
    if isinstance(raw, str):
        for part in re.split(r"[\s,，、;；]+", raw.strip()):
            part = part.strip().strip("'\"`")
            if not part:
                continue
            if part.lower().startswith("github:"):
                part = part.split(":", 1)[1].strip()
            if "/" in part:
                if _valid_github_spec(part):
                    items.append(part)
                continue
            if _valid_package_name(part):
                items.append(part)
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            items.extend(normalize_package_names(item))
    elif isinstance(raw, dict):
        for value in raw.values():
            items.extend(normalize_package_names(value))
    return _dedupe(items)


def detect_r_package_request(content: str | None) -> list[str] | None:
    """Return requested R package names when the message asks to install some.

    Returns ``None`` when the message is not an R package installation request,
    and an empty list when it clearly asks to install R packages without naming
    any (so the agent can ask which packages are needed).
    """
    text = (content or "").strip()
    if not text:
        return None
    cue = _INSTALL_CUE_RE.search(text)
    call = _INSTALL_CALL_RE.search(text)
    github_specs = [
        m.group(1)
        for m in _GITHUB_SPEC_IN_TEXT_RE.finditer(text)
        if _valid_github_spec(m.group(1))
    ]
    if cue is None and call is None and not github_specs:
        return None
    if _NON_R_CONTEXT_RE.search(text) and call is None:
        return None

    packages: list[str] = []
    packages.extend(github_specs)

    # Explicit install.packages(...) / BiocManager::install(...) arguments.
    if call is not None:
        args = call.group(1)
        quoted: list[str] = []
        for token in _QUOTED_RE.findall(args):
            if "/" in token:
                if _valid_github_spec(token):
                    quoted.append(token)
            elif _valid_package_name(token):
                quoted.append(token)
        if quoted:
            packages.extend(quoted)
        else:
            packages.extend(_extract_tokens(args, keep_cut=True))

    # Any quoted package-like names in the message.
    for token in _QUOTED_RE.findall(text):
        if "/" in token:
            if _valid_github_spec(token):
                packages.append(token)
        elif _valid_package_name(token):
            packages.append(token)

    if call is not None and packages:
        return _dedupe(packages)

    if cue is not None:
        tail = text[cue.end():]
        tail_packages = _extract_tokens(tail)
        packages.extend(tail_packages)
        if not tail_packages:
            # Patterns like “把 pROC 装上” place the package before the cue.
            packages.extend(_extract_tokens(text[: cue.start()]))

    packages = _dedupe(packages)
    r_context = bool(_R_CONTEXT_RE.search(text))
    if packages:
        return packages
    if call is not None or r_context:
        # The user asked to install R packages but did not name any.
        return []
    return None


# ---------------------------------------------------------------------------
# Missing-package extraction from R execution errors
# ---------------------------------------------------------------------------

_MISSING_PATTERNS = (
    re.compile(
        r"there is no package called\s*[‘’'\"`]([A-Za-z][A-Za-z0-9._]*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"Error in\s+(?:library|require|requireNamespace)\s*\(\s*"
        r"[‘’'\"]?([A-Za-z][A-Za-z0-9._]*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"package\s+[‘’'\"`]([A-Za-z][A-Za-z0-9._]*)[‘’'\"`]\s+is not installed",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z0-9_.])([A-Za-z][A-Za-z0-9._]*)\s+package\s+is\s+required",
        re.IGNORECASE,
    ),
    re.compile(
        r"package\s+[‘’'\"`]([A-Za-z][A-Za-z0-9._]*)[‘’'\"`]\s+is required",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:缺少|缺失|需要|未安装|没有安装)\s*(?:R\s*)?包\s*"
        r"[‘’'\"`]?([A-Za-z][A-Za-z0-9._]*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"Failed to load[^\n]*?package\s+[‘’'\"`]?([A-Za-z][A-Za-z0-9._]*)",
        re.IGNORECASE,
    ),
)


def extract_missing_r_packages(output: str | None) -> list[str]:
    """Extract missing R package names from R stderr/stdout."""
    text = output or ""
    if not text:
        return []
    found: list[str] = []
    for pattern in _MISSING_PATTERNS:
        for match in pattern.finditer(text):
            token = match.group(1).strip(".")
            if token and _valid_package_name(token):
                found.append(token)
    return _dedupe(found)


# ---------------------------------------------------------------------------
# R package status / installation
# ---------------------------------------------------------------------------

def conda_package_name(package: str) -> str | None:
    """Map a CRAN/Bioconductor R package name to its conda package name."""
    name = package.split("/")[-1] if "/" in package else package
    return CONDA_PACKAGE_MAP.get(name) or CONDA_PACKAGE_MAP.get(name.lower())


def conda_environment() -> dict[str, str] | None:
    """Return active/configured Conda environment info, or None.

    Only used when BioA itself runs inside a Conda environment (``CONDA_PREFIX``
    set) or the user explicitly configured ``BIOA_CONDA_PREFIX`` /
    ``BIOA_CONDA_ENV``.  This avoids silently polluting an unrelated base env.
    """
    prefix = (
        os.environ.get("BIOA_CONDA_PREFIX", "").strip()
        or os.environ.get("CONDA_PREFIX", "").strip()
    )
    name = (
        os.environ.get("BIOA_CONDA_ENV", "").strip()
        or os.environ.get("CONDA_DEFAULT_ENV", "").strip()
    )
    if not prefix and not name:
        return None
    manager = os.environ.get("BIOA_CONDA_MANAGER", "").strip()
    if not manager:
        for candidate in ("mamba", "micromamba", "conda"):
            found = shutil.which(candidate)
            if found:
                manager = found
                break
    if not manager:
        conda_exe = os.environ.get("CONDA_EXE", "").strip()
        if conda_exe and os.path.exists(conda_exe):
            manager = conda_exe
    if not manager:
        return None
    rscript = (
        os.path.join(prefix, "bin", "Rscript")
        if prefix and os.path.exists(os.path.join(prefix, "bin", "Rscript"))
        else ""
    )
    return {
        "manager": manager,
        "prefix": prefix,
        "name": name,
        "rscript": rscript,
    }


def _run_conda(argv: list[str], *, timeout: float = 900.0) -> tuple[int, str, str]:
    """Run a conda/mamba command; kept small for test monkeypatching."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"conda command timed out after {timeout:.0f}s"
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _conda_install_argv(
    env: dict[str, str],
    conda_packages: list[str],
    *,
    channels: list[str] | None = None,
) -> list[str]:
    argv = [env["manager"], "install"]
    if env.get("prefix"):
        argv += ["-p", env["prefix"]]
    elif env.get("name"):
        argv += ["-n", env["name"]]
    for channel in (channels or ["conda-forge", "bioconda"]):
        argv += ["-c", channel]
    argv += ["-y", *conda_packages]
    return argv


def _verify_packages_installed(
    packages: list[str], rscript: str
) -> dict[str, dict[str, Any]]:
    return package_status(packages, rscript=rscript)


@dataclass
class InstallAttempt:
    package: str
    strategy: str
    source: str
    exit_code: int
    ok: bool
    detail: str = ""


@dataclass
class PackageInstallReport:
    requested: list[str] = field(default_factory=list)
    installed: list[str] = field(default_factory=list)
    already_present: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    conflicts: dict[str, str] = field(default_factory=dict)
    attempts: list[InstallAttempt] = field(default_factory=list)
    error: str | None = None
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.failed and not self.error

    @property
    def conflict(self) -> str | None:
        if not self.conflicts:
            return None
        return "; ".join(f"{pkg}: {reason}" for pkg, reason in self.conflicts.items())


def rscript_path() -> str | None:
    return shutil.which("Rscript") or shutil.which("Rscript.exe")


def _r_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("LC_CTYPE", "C.UTF-8")
    return env


def _run_r(rscript: str, expr: str, *, timeout: float) -> tuple[int, str, str]:
    """Run an R expression, returning ``(exit_code, stdout, stderr)``.

    Kept as a small module-level function so tests can monkeypatch it without
    touching subprocess or requiring a real R installation.
    """
    try:
        proc = subprocess.run(
            [rscript, "-e", expr],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_r_env(),
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"R command timed out after {timeout:.0f}s"
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _quote_r(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _status_expr(packages: list[str]) -> str:
    pkg_literal = ", ".join(_quote_r(p) for p in packages)
    return (
        f"pkgs <- c({pkg_literal}); "
        "for (p in pkgs) { "
        "ok <- suppressWarnings(requireNamespace(p, quietly = TRUE)); "
        'ver <- if (ok) tryCatch(as.character(utils::packageVersion(p)), '
        'error = function(e) "") else ""; '
        'cat(p, if (ok) "1" else "0", ver, "\\n", sep = "\\t") }'
    )


def package_status(
    packages: Iterable[str], *, rscript: str | None = None, timeout: float = 30.0
) -> dict[str, dict[str, Any]]:
    """Return ``{package: {"installed": bool, "version": str}}``."""
    names = _dedupe(str(p) for p in packages if str(p).strip())
    if not names:
        return {}
    rscript = rscript or rscript_path()
    if not rscript:
        return {name: {"installed": False, "version": ""} for name in names}
    valid = [name for name in names if _valid_package_name(name)]
    result: dict[str, dict[str, Any]] = {
        name: {"installed": False, "version": ""} for name in names
    }
    if not valid:
        return result
    code, stdout, _stderr = _run_r(
        rscript, _status_expr(valid), timeout=timeout
    )
    if code != 0:
        return result
    for line in stdout.splitlines():
        bits = line.split("\t")
        if len(bits) >= 2 and bits[0] in result:
            result[bits[0]] = {
                "installed": bits[1].strip() == "1",
                "version": bits[2].strip() if len(bits) > 2 else "",
            }
    return result


def r_packages_installed(
    packages: Iterable[str], *, rscript: str | None = None, timeout: float = 30.0
) -> dict[str, bool]:
    status = package_status(packages, rscript=rscript, timeout=timeout)
    return {name: bool(info.get("installed")) for name, info in status.items()}


def _mirror_list(mirrors: Iterable[str] | None) -> list[str]:
    candidates: list[str] = []
    if mirrors:
        candidates.extend(str(m).strip() for m in mirrors)
    env_mirror = os.environ.get("BIOA_CRAN_MIRROR", "").strip()
    if env_mirror:
        candidates.append(env_mirror)
    candidates.extend(DEFAULT_CRAN_MIRRORS)
    return _dedupe(m for m in candidates if m)


def _library_setup() -> str:
    return (
        "lib <- Sys.getenv('R_LIBS_USER', ''); "
        "if (nzchar(lib)) { dir.create(lib, recursive = TRUE, showWarnings = FALSE); "
        "if (dir.exists(lib) && file.access(lib, 2) == 0) "
        ".libPaths(c(lib, .libPaths())) }; "
    )


def _cran_expr(package: str, mirror: str) -> str:
    return (
        _library_setup()
        + f"options(repos = c(CRAN = {_quote_r(mirror)}), timeout = 300, warn = 1); "
        + f"install.packages({_quote_r(package)}, "
        "dependencies = c('Depends', 'Imports', 'LinkingTo'), quiet = TRUE)"
    )


def _bioc_expr(package: str, mirror: str) -> str:
    return (
        _library_setup()
        + f"options(repos = c(CRAN = {_quote_r(mirror)}), timeout = 300, warn = 1); "
        "if (!requireNamespace('BiocManager', quietly = TRUE)) "
        f"install.packages('BiocManager', repos = {_quote_r(mirror)}, quiet = TRUE); "
        f"BiocManager::install({_quote_r(package)}, ask = FALSE, "
        "update = FALSE, quiet = TRUE)"
    )


def _github_expr(repo: str, mirror: str) -> str:
    return (
        _library_setup()
        + f"options(repos = c(CRAN = {_quote_r(mirror)}), timeout = 300, warn = 1); "
        "if (!requireNamespace('remotes', quietly = TRUE)) "
        f"install.packages('remotes', repos = {_quote_r(mirror)}, quiet = TRUE); "
        f"remotes::install_github({_quote_r(repo)}, upgrade = 'never', "
        "build_vignettes = FALSE, quiet = TRUE)"
    )


_HARD_CONFLICT_PATTERNS = (
    (
        re.compile(
            r"(?:requires|needs|depends on)\s+R(?:\s+version)?\s*"
            r"(?:>=|>|==)?\s*[0-9]",
            re.IGNORECASE,
        ),
        "R 版本不满足包的要求",
    ),
    (
        re.compile(
            r"package\s+[‘’'\"][^’'\"]+[’'\"]\s+requires\s+R\s+version|"
            r"Bioconductor version[^\n]*requires",
            re.IGNORECASE,
        ),
        "R 版本不满足包的要求",
    ),
    (
        re.compile(
            r"cannot find -l[A-Za-z0-9_+-]+|"
            r"fatal error:\s*[^\n]*No such file or directory|"
            r"configuration failed because [^\n]*was not found",
            re.IGNORECASE,
        ),
        "缺少系统编译依赖",
    ),
    (
        re.compile(
            r"Permission denied|Read-only file system|is not writable|"
            r"cannot open file[^\n]*Permission denied",
            re.IGNORECASE,
        ),
        "R 库目录不可写",
    ),
)

_UNAVAILABLE_RE = re.compile(
    r"is not available(?: for this version of R| \(for R version|$)|"
    r"not available in repository",
    re.IGNORECASE,
)
_NETWORK_RE = re.compile(
    r"cannot open URL|unable to access index|Could not resolve host|"
    r"Failed to connect|Connection timed out|SSL connect error|"
    r"internet routines|download failed|HTTP error [45][0-9][0-9]",
    re.IGNORECASE,
)


def _meaningful_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("Warning message:", "In addition:")):
            continue
        if re.match(r"^\d+:", line):  # numbered warning tails
            continue
        lines.append(line)
    return lines


def _reason_from_output(text: str) -> str:
    lines = _meaningful_lines(text)
    if not lines:
        return "安装命令未成功，且未返回具体错误信息"
    if _UNAVAILABLE_RE.search(text):
        return (
            "在当前 CRAN/Bioconductor 源中不可用，"
            "或与当前 R 版本不兼容（" + lines[-1][:220] + "）"
        )
    if _NETWORK_RE.search(text):
        return "网络无法访问 R 包源（" + lines[-1][:220] + "）"
    return lines[-1][:300]


def _detect_hard_conflict(text: str) -> str | None:
    for pattern, label in _HARD_CONFLICT_PATTERNS:
        if pattern.search(text or ""):
            lines = _meaningful_lines(text)
            detail = lines[-1][:200] if lines else pattern.pattern[:120]
            return f"{label}：{detail}"
    return None


def _is_installed(package: str, rscript: str) -> bool:
    name = package.split("/")[-1] if "/" in package else package
    return bool(package_status([name], rscript=rscript).get(name, {}).get("installed"))


def _verify_name(package: str) -> str:
    return package.split("/")[-1] if "/" in package else package


def _install_one(
    package: str,
    *,
    rscript: str,
    mirrors: list[str],
    timeout: float,
    report: PackageInstallReport,
) -> tuple[bool, str | None, str]:
    """Attempt to install one package until success or hard conflict.

    Returns ``(ok, conflict_reason, last_detail)``.
    """
    verify_name = _verify_name(package)
    last_detail = ""
    conflict_reason: str | None = None

    if "/" in package:
        strategies = [
            ("github", mirrors[0], _github_expr(package, mirrors[0]))
        ]
    else:
        strategies = []
        for mirror in mirrors:
            strategies.append(("cran", mirror, _cran_expr(package, mirror)))
        for mirror in mirrors[:2]:
            strategies.append(("bioconductor", mirror, _bioc_expr(package, mirror)))

    index = 0
    while index < len(strategies):
        strategy, source, expr = strategies[index]
        index += 1
        code, stdout, stderr = _run_r(rscript, expr, timeout=timeout)
        combined = "\n".join(part for part in (stdout, stderr) if part)
        ok = False
        if code == 0:
            ok = _is_installed(verify_name, rscript)
        attempt = InstallAttempt(
            package=package,
            strategy=strategy,
            source=source,
            exit_code=code,
            ok=ok,
            detail=_reason_from_output(combined) if not ok else "",
        )
        report.attempts.append(attempt)
        if ok:
            return True, None, ""
        last_detail = attempt.detail or combined.strip()[-400:]
        conflict = _detect_hard_conflict(combined)
        if conflict:
            conflict_reason = conflict
            break
        # CRAN mirrors host the same index; only try the next mirror on
        # transport failures. If the package is unavailable, move on to
        # Bioconductor right away.
        if strategy == "cran" and _UNAVAILABLE_RE.search(combined):
            while index < len(strategies) and strategies[index][0] == "cran":
                index += 1
            continue
        if strategy == "bioconductor" and _UNAVAILABLE_RE.search(combined):
            break
        if strategy == "github":
            # GitHub has a single source; no point retrying.
            break
    return False, conflict_reason, last_detail


def install_r_packages(
    packages: Iterable[str],
    *,
    rscript: str | None = None,
    mirrors: Iterable[str] | None = None,
    timeout: float = 900.0,
    backend: str | None = None,
) -> PackageInstallReport:
    """Install R packages, verifying each attempt and trying multiple sources."""
    started = time.monotonic()
    raw_names = [str(p).strip() for p in packages if str(p).strip()]
    requested = _dedupe(raw_names)
    report = PackageInstallReport(requested=requested)
    if not requested:
        report.error = "未指定要安装的 R 包"
        return report

    valid: list[str] = []
    invalid: list[str] = []
    for name in requested:
        clean = name[7:].strip() if name.lower().startswith("github:") else name
        if _valid_package_name(clean) or _valid_github_spec(clean):
            valid.append(clean)
        else:
            invalid.append(name)
            report.failed.append(name)
            report.reasons[name] = "无效的 R 包名"
    if invalid and not valid:
        report.error = "无效的 R 包名：" + "、".join(invalid)
        report.duration_s = time.monotonic() - started
        return report

    backend_name = (
        backend or os.environ.get("BIOA_PKG_BACKEND", "auto")
    ).strip().lower()
    if backend_name not in ("auto", "conda", "rscript"):
        backend_name = "auto"
    conda_env = conda_environment() if backend_name in ("auto", "conda") else None
    if not rscript and conda_env and conda_env.get("rscript"):
        rscript = conda_env["rscript"]
    rscript = rscript or rscript_path()
    if not rscript:
        failed = [n for n in valid]
        report.failed.extend(failed)
        for name in failed:
            report.reasons[name] = "未找到 Rscript（R 运行时不可用）"
        report.error = "未找到 Rscript，无法安装 R 包"
        report.duration_s = time.monotonic() - started
        return report

    mirror_list = _mirror_list(mirrors)
    status = package_status(
        [_verify_name(name) for name in valid], rscript=rscript
    )
    pending: list[str] = []
    for name in valid:
        verify_name = _verify_name(name)
        info = status.get(verify_name, {})
        if info.get("installed"):
            report.already_present.append(name)
            if info.get("version"):
                report.versions[name] = str(info["version"])
        else:
            pending.append(name)

    # Lazy-install strategy: when BioA runs inside a Conda environment prefer
    # conda-forge/bioconda packages (no compilation), then fall back to R's
    # CRAN/Bioconductor installers for anything conda could not provide.
    if conda_env and pending:
        conda_map = {
            name: conda_package_name(name)
            for name in pending
            if conda_package_name(name)
        }
        if conda_map:
            conda_pkgs = _dedupe(list(conda_map.values()))
            argv = _conda_install_argv(conda_env, conda_pkgs)
            code, stdout, stderr = _run_conda(argv, timeout=timeout)
            combined = "\n".join(part for part in (stdout, stderr) if part)
            verified = _verify_packages_installed(
                [_verify_name(n) for n in conda_map], rscript=rscript
            )
            for name in conda_map:
                verify_name = _verify_name(name)
                info = verified.get(verify_name, {})
                ok = bool(info.get("installed")) and code == 0
                report.attempts.append(
                    InstallAttempt(
                        package=name,
                        strategy="conda",
                        source=os.path.basename(conda_env["manager"])
                        + (f" ({conda_env.get('name') or conda_env.get('prefix')})"),
                        exit_code=code,
                        ok=ok,
                        detail="" if ok else (
                            _reason_from_output(combined)
                            if combined.strip()
                            else f"conda exit code {code}"
                        ),
                    )
                )
                if ok:
                    if name in pending:
                        pending.remove(name)
                    report.installed.append(name)
                    if info.get("version"):
                        report.versions[name] = str(info["version"])
                elif combined.strip():
                    report.reasons[name] = _reason_from_output(combined)

    for name in pending:
        ok, conflict, detail = _install_one(
            name,
            rscript=rscript,
            mirrors=mirror_list,
            timeout=timeout,
            report=report,
        )
        if ok:
            report.installed.append(name)
        else:
            report.failed.append(name)
            if conflict:
                report.conflicts[name] = conflict
                report.reasons[name] = conflict
            else:
                report.reasons[name] = detail or "多次尝试后仍安装失败"

    final_status = package_status(
        [_verify_name(name) for name in valid], rscript=rscript
    )
    for name in valid:
        verify_name = _verify_name(name)
        info = final_status.get(verify_name, {})
        if info.get("installed"):
            if info.get("version"):
                report.versions[name] = str(info["version"])
            if name in report.failed:
                # Verification after the last attempt may succeed even if the
                # command reported a non-zero status (e.g. warning-only exit).
                report.failed.remove(name)
                report.reasons.pop(name, None)
                report.conflicts.pop(name, None)
                if name not in report.installed and name not in report.already_present:
                    report.installed.append(name)

    report.duration_s = time.monotonic() - started
    return report


def format_install_report(report: PackageInstallReport) -> str:
    """Format a package installation report as concise Chinese text."""
    lines: list[str] = ["R 包安装结果："]
    if report.installed:
        items = []
        for name in report.installed:
            version = report.versions.get(name)
            items.append(f"{name} {version}".strip())
        lines.append("- 本次安装成功：" + "、".join(items))
    if report.already_present:
        items = []
        for name in report.already_present:
            version = report.versions.get(name)
            items.append(f"{name} {version}".strip())
        lines.append("- 已安装（无需重复安装）：" + "、".join(items))
    if report.failed:
        for name in report.failed:
            reason = report.reasons.get(name) or "多次尝试后仍安装失败"
            conflict = report.conflicts.get(name)
            if conflict:
                lines.append(
                    f"- 安装失败（与当前 R 环境存在明显冲突）：{name} — {conflict}"
                )
            else:
                lines.append(f"- 安装失败：{name} — {reason}")
    if report.error and not report.failed:
        lines.append(f"- {report.error}")
    elif report.error and report.failed and report.error not in lines[-1]:
        lines.append(f"- 说明：{report.error}")
    if report.ok and report.attempts:
        tried = _dedupe(
            f"{a.strategy}({a.source})" for a in report.attempts if a.ok
        )
        if tried:
            lines.append("- 成功来源：" + "、".join(tried))
    if not report.ok and report.attempts:
        tried = _dedupe(
            f"{a.strategy}({a.source})" for a in report.attempts
        )
        if tried:
            lines.append("- 已尝试来源：" + "、".join(tried))
    return "\n".join(lines)
