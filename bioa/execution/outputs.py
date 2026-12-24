"""Per-project user-facing output directory resolution.

BioA writes all skill outputs into one user-visible results directory.  The
location can be:

1. explicitly set by the user for the project (``/output <dir>`` or a chat
   instruction such as "结果保存到 /path/out");
2. configured globally via ``BIOA_OUTPUT_DIR``;
3. defaulted to ``<data_root>/<results_dirname>`` (``BioA_results``).

All results from every skill are written directly into that directory rather
than into per-skill subdirectories.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from bioa.agent.memory import get_project_value
from bioa.execution.workspace import resolve_project_output_root

OUTPUT_DIR_KEY = "output_dir"


def configured_output_dir(
    db: Session | None,
    project_id: str,
    settings: Any | None = None,
) -> str | None:
    """Return the explicit output directory for a project, if any."""
    value: Any = None
    if db is not None:
        try:
            value = get_project_value(db, project_id, OUTPUT_DIR_KEY)
        except Exception:
            value = None
    if not value and settings is not None:
        value = getattr(settings, "output_dir", "") or None
    if isinstance(value, str):
        value = value.strip()
    return str(value) if value else None


def resolve_output_root(
    db: Session | None,
    project: Any,
    settings: Any,
    *,
    create: bool = False,
) -> Path | None:
    """Resolve the unified results directory for ``project``."""
    data_root = getattr(project, "data_root", None)
    explicit = configured_output_dir(db, getattr(project, "id", ""), settings)
    root = resolve_project_output_root(
        data_root,
        mode=getattr(settings, "output_mode", "project"),
        dirname=getattr(settings, "results_dirname", "BioA_results"),
        create=create,
        explicit_dir=explicit,
    )
    if root is None and explicit:
        # Explicit paths configured through settings still work even when a
        # project has no data_root yet.
        root = resolve_project_output_root(
            None,
            mode=getattr(settings, "output_mode", "project"),
            dirname=getattr(settings, "results_dirname", "BioA_results"),
            create=create,
            explicit_dir=explicit,
        )
    return root
