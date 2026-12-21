"""Path authorization for user-supplied input files.

The authorized data root is confirmed conversationally for each project
(``Project.data_root``). Legacy ``RDA_ALLOWED_DATA_ROOTS`` entries may still be
supplied as additional roots for backwards compatibility, but are not required.
"""

from __future__ import annotations

from pathlib import Path


class PathNotAllowedError(PermissionError):
    """Raised when an input path falls outside the configured allow-list."""


def combined_roots(
    data_root: str | Path | None,
    extra_roots: list[str] | None = None,
) -> list[str]:
    """Build the effective allow-list roots for a project.

    A project's conversationally confirmed data root is always authorized;
    optional extra roots are kept for backwards compatibility/tests.
    """
    roots: list[str] = []
    if data_root:
        resolved = str(Path(data_root).expanduser().resolve())
        if resolved not in roots:
            roots.append(resolved)
    for raw in extra_roots or []:
        if not raw:
            continue
        resolved = str(Path(raw).expanduser().resolve())
        if resolved not in roots:
            roots.append(resolved)
    return roots


def path_is_allowed(path: str | Path, roots: list[str]) -> bool:
    """True only when ``path`` equals or lives under a configured root."""
    if not roots:
        return False
    resolved = Path(path).resolve()
    for root in roots:
        root_path = Path(root).resolve()
        if resolved == root_path or root_path in resolved.parents:
            return True
    return False


def ensure_allowed_files(
    inputs: dict[str, str | Path], roots: list[str]
) -> dict[str, Path]:
    if not inputs:
        return {}
    if not roots:
        raise PathNotAllowedError(
            "no data directory confirmed for this project; "
            "provide the data directory in the conversation first"
        )
    resolved: dict[str, Path] = {}
    for key, raw in inputs.items():
        path = Path(raw).resolve()
        if not path_is_allowed(path, roots):
            raise PathNotAllowedError(
                f"input {key!r} is outside allowed data roots: {path}; "
                f"请将文件放入项目数据目录（允许的根目录：{', '.join(roots)}），"
                "或先在对话中确认包含该文件的数据目录。"
            )
        resolved[key] = path
    return resolved
