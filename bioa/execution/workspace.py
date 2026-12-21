"""Project-scoped execution workspace layout and file hashing.

Layout::

    <base>/<project_id>/
        outputs/<skill>/...   project-level results (stable, readable paths)
        logs/<skill>.log      latest execution log per skill
        _runs/<run_id>/       immutable per-run archive
            inputs/           copied, read-only source data
            _resolved/        resolved/intermediate inputs (reserved)
            scripts/          generated glue + run spec
            logs/             captured execution logs
            outputs/          declared output artifacts

Analysis results belong to the *analysis project*, not to individual tasks:
every run promotes its declared outputs into the shared project ``outputs``
directory (grouped by skill).  Per-run isolation is preserved under ``_runs``
so provenance and retries stay deterministic.

Raw inputs are always copied in; the skill never mutates the user's original
file. Every copied input is hashed so provenance can bind to the exact bytes.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

_SAFE = re.compile(r"^[A-Za-z0-9_.-]+$")
DEFAULT_RESULTS_DIRNAME = "BioA_results"
RESULTS_MARKER = ".bioa_results"


def resolve_project_output_root(
    data_root: str | Path | None,
    *,
    mode: str = "project",
    dirname: str = DEFAULT_RESULTS_DIRNAME,
    create: bool = False,
) -> Path | None:
    """Resolve the user-facing results root inside the project data folder.

    Returns ``<data_root>/<dirname>`` when mode is ``project`` and the folder
    exists/writable (or can be created with ``create=True``).  Returns ``None``
    for ``mode=app``, missing/unwritable data roots or unsafe dirnames so the
    caller can fall back to the legacy installation workspace.
    """
    if str(mode or "project").strip().lower() == "app":
        return None
    if not data_root:
        return None
    root = Path(data_root).expanduser()
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    name = (dirname or DEFAULT_RESULTS_DIRNAME).strip() or DEFAULT_RESULTS_DIRNAME
    if name in (".", "..") or Path(name).is_absolute() or "/" in name or "\\" in name:
        name = DEFAULT_RESULTS_DIRNAME
    target = root / name
    try:
        if target.exists():
            if not target.is_dir() or not os.access(target, os.W_OK):
                return None
        else:
            if not os.access(root, os.W_OK):
                return None
            if not create:
                return target.resolve()
            target.mkdir(parents=True, exist_ok=True)
        marker = target / RESULTS_MARKER
        if create and not marker.exists():
            marker.write_text("BioA results directory\n", encoding="utf-8")
        return target.resolve()
    except OSError:
        return None


def _safe_component(value: str, what: str) -> str:
    if not value or not _SAFE.match(value) or value in (".", ".."):
        raise ValueError(f"unsafe {what} component: {value!r}")
    return value


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class ProjectWorkspace:
    """Project-level workspace shared by all tasks/runs of a project."""

    root: Path
    outputs: Path
    logs: Path
    runs: Path

    @classmethod
    def create(
        cls,
        base: str | Path,
        project_id: str,
        *,
        output_root: str | Path | None = None,
    ) -> "ProjectWorkspace":
        project_id = _safe_component(project_id, "project id")
        technical_root = Path(base) / project_id
        runs = technical_root / "_runs"
        if output_root is not None:
            # Project-folder layout: artifacts live directly under
            # <data_root>/BioA_results/<skill>/... while run archives stay in
            # the installation data directory.
            root = Path(output_root)
            outputs = root
            logs = root / "logs"
        else:
            root = technical_root
            outputs = root / "outputs"
            logs = root / "logs"
        ws = cls(
            root=root,
            outputs=outputs,
            logs=logs,
            runs=runs,
        )
        for path in (ws.outputs, ws.logs, ws.runs):
            path.mkdir(parents=True, exist_ok=True)
        if output_root is not None:
            try:
                marker = outputs / RESULTS_MARKER
                if not marker.exists():
                    marker.write_text("BioA results directory\n", encoding="utf-8")
            except OSError:
                pass
        return ws


@dataclass(frozen=True)
class TaskWorkspace:
    """Technical workspace for a single skill execution run."""

    root: Path
    inputs: Path
    resolved: Path
    scripts: Path
    logs: Path
    outputs: Path

    @property
    def project_root(self) -> Path:
        """Project workspace root (``<base>/<project_id>``)."""
        return self.root.parent.parent

    @property
    def run_id(self) -> str:
        return self.root.name

    @classmethod
    def create(
        cls,
        base: str | Path,
        project_id: str,
        task_id: str,
        run_id: str | None = None,
    ) -> "TaskWorkspace":
        project_id = _safe_component(project_id, "project id")
        task_id = _safe_component(task_id, "task id")
        run_component = _safe_component(run_id, "run id") if run_id is not None else task_id
        root = Path(base) / project_id / "_runs" / run_component
        ws = cls(
            root=root,
            inputs=root / "inputs",
            resolved=root / "_resolved",
            scripts=root / "scripts",
            logs=root / "logs",
            outputs=root / "outputs",
        )
        for path in (ws.inputs, ws.resolved, ws.scripts, ws.logs, ws.outputs):
            path.mkdir(parents=True, exist_ok=True)
        return ws


def promote_artifact(
    *,
    source: Path,
    project_outputs: Path,
    skill: str,
    rel_output_path: str,
    sha256: str,
    run_id: str,
    return_root: Path | None = None,
) -> tuple[str, Path]:
    """Copy a run output into the project-level outputs tree.

    Returns ``(project_relative_path, target_path)`` where the relative path is
    relative to the project workspace root (e.g.
    ``outputs/differential_expression/DE_result.csv``).

    Existing files with identical content are reused.  If a different run
    already produced a file at the same readable path with different bytes,
    the new file is versioned with the run id so earlier artifacts stay
    immutable and valid.
    """
    skill_name = _safe_component(skill, "skill name")
    rel = Path(rel_output_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe output path: {rel_output_path!r}")
    if rel.parts and rel.parts[0] == "outputs":
        rel = Path(*rel.parts[1:]) if len(rel.parts) > 1 else Path(rel.name)

    dest_root = (project_outputs / skill_name).resolve()
    target = (dest_root / rel).resolve()
    if dest_root not in target.parents:
        raise ValueError(f"output escapes project outputs: {rel_output_path!r}")

    project_root = project_outputs.parent.resolve()
    base_root = Path(return_root).resolve() if return_root is not None else project_root
    if target.exists():
        if sha256_file(target) == sha256:
            return (target.resolve().relative_to(base_root).as_posix(), target)
        suffix = target.suffix
        stem = target.name[: -len(suffix)] if suffix else target.name
        target = target.with_name(f"{stem}_{run_id}{suffix}")

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return (target.resolve().relative_to(base_root).as_posix(), target)
