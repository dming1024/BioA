"""Target resolution for rendering analysis images inside the terminal.

Users can ask to inspect a figure directly in the terminal ("在终端查看结果图片",
"显示 top_genes.png", ...).  This module determines whether a message is such a
request and resolves which existing image file should be rendered.  The actual
terminal rendering lives in :mod:`bioa.ui.terminal_image` so the backend stays
UI-agnostic and returns a small JSON-serialisable descriptor.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable

from bioa.execution.paths import path_is_allowed

# Fixed terminal display area (in character cells). Images are scaled to fit
# inside this box while preserving their aspect ratio.
TERMINAL_IMAGE_WIDTH = 60
TERMINAL_IMAGE_MAX_HEIGHT = 24

IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}
)

_VIEW_CUE_RE = re.compile(
    r"(?:查看|看看|看下|看一下|看一看|显示|展示|预览|渲染|打开|呈现|"
    r"\b(?:show|view|display|render|preview|open)\b)",
    re.IGNORECASE,
)
_IMAGE_NOUN_RE = re.compile(
    r"(?:图片|图像|图表|结果图|分析图|可视化图|绘图结果|图片结果|截图|"
    r"\b(?:figure|figures|image|images|plot|plots|picture|graphic)\b|"
    r"\.(?:png|jpe?g|gif|bmp|webp|tiff?)\b|"
    r"(?<![试意地版构])图(?![书片像表论]))",
    re.IGNORECASE,
)
_TERMINAL_CUE_RE = re.compile(
    r"(?:终端|命令行|控制台|当前界面|这里|"
    r"\b(?:terminal|console|cli)\b)",
    re.IGNORECASE,
)
# Requests that create/run something should still be routed to the analysis
# planner instead of hijacking them as image previews.
_RUN_ACTION_RE = re.compile(
    r"(?:画图|画(?!好|的|完|了)[^\s，。；,.;]{0,12}图|绘制|重新画|重画|帮我画|给我画|"
    r"生成(?:一?张|图片|图|图表|报告)|"
    r"重做|重新分析|重新运行|重新生成|重跑|再跑|跑一下|运行|执行|"
    r"做一下|做差异|做富集|做质控|做聚类|"
    r"\b(?:plot|generate|create|make|save|export|run|rerun|redo|analy[sz]e)\b)",
    re.IGNORECASE,
)
_IMAGE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])("
    r"/(?:[^\s,;'\"()\[\]{}<>，。、；：！？]+)"
    r"|[A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:png|jpe?g|gif|bmp|webp|tiff?)"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def requests_terminal_image_view(content: str | None) -> bool:
    """True when the user asks to display an existing result image."""
    text = (content or "").strip()
    if not text:
        return False
    if not _VIEW_CUE_RE.search(text):
        return False
    if not (_IMAGE_NOUN_RE.search(text) or _TERMINAL_CUE_RE.search(text)):
        return False
    if _RUN_ACTION_RE.search(text):
        return False
    return True


def is_image_path(path: str | Path) -> bool:
    return Path(str(path)).suffix.lower() in IMAGE_SUFFIXES


def image_descriptor(
    path: str | Path,
    *,
    title: str | None = None,
    width: int = TERMINAL_IMAGE_WIDTH,
    max_height: int = TERMINAL_IMAGE_MAX_HEIGHT,
) -> dict[str, Any]:
    p = Path(path).expanduser().resolve()
    return {
        "kind": "image",
        "path": str(p),
        "name": p.name,
        "title": title or p.name,
        "width": int(width),
        "max_height": int(max_height),
    }


def _iter_message_image_refs(text: str) -> Iterable[str]:
    for match in _IMAGE_REF_RE.finditer(text or ""):
        token = match.group(1).strip().rstrip(".,;:)]}>，。；：！？）】").strip("'\"")
        if token and is_image_path(token):
            yield token


def _resolve_explicit_image(
    content: str,
    roots: list[str],
    artifacts: Iterable[Any],
    search_dirs: Iterable[Path] = (),
) -> tuple[Path | None, str | None]:
    """Return (path, error_message) for an explicitly referenced image."""
    text = content or ""
    lowered = text.lower()
    artifact_list = list(artifacts)
    for token in _iter_message_image_refs(text):
        candidate = Path(token).expanduser()
        if not candidate.is_absolute():
            base_candidates: list[Path] = []
            for root in roots:
                base_candidates.append(Path(root) / candidate)
            base_candidates.append(Path.cwd() / candidate)
            for base in base_candidates:
                if base.is_file():
                    candidate = base
                    break
        else:
            candidate = candidate.resolve()
        if candidate.is_file():
            if roots and not path_is_allowed(candidate, roots):
                # Project artifacts are trusted even when stored outside the
                # data root (e.g. a custom unified output directory).
                resolved = candidate.resolve()
                if not any(
                    Path(str(getattr(a, "path", "") or "")).resolve() == resolved
                    for a in artifact_list
                ):
                    return None, f"图片路径不在已授权目录内：{resolved}"
            return candidate.resolve(), None
        # Explicit filename that does not exist as given: still allow matching
        # a project artifact or an image under the project output/data roots.
        name = Path(token).name.lower()
        for artifact in reversed(artifact_list):
            raw = str(getattr(artifact, "path", "") or "")
            if raw and Path(raw).name.lower() == name and Path(raw).is_file():
                return Path(raw).resolve(), None
        matches: list[tuple[float, Path]] = []
        for directory in search_dirs:
            for candidate_path in _scan_images(Path(directory)):
                if candidate_path.name.lower() != name:
                    continue
                try:
                    matches.append((candidate_path.stat().st_mtime, candidate_path))
                except OSError:
                    continue
        if matches:
            matches.sort(key=lambda item: item[0], reverse=True)
            return matches[0][1].resolve(), None
        return None, f"未找到图片文件：{token}"
    # Artifact logical/file name mentioned bare in the message.
    for artifact in reversed(artifact_list):
        raw = str(getattr(artifact, "path", "") or "")
        if not raw or not is_image_path(raw) or not Path(raw).is_file():
            continue
        meta = getattr(artifact, "meta_json", None) or {}
        names = {
            str(getattr(artifact, "path", "")),
            Path(raw).name.lower(),
            str(meta.get("artifact") or "").lower(),
        }
        if any(name and name in lowered for name in names):
            return Path(raw).resolve(), None
    return None, None


_IMAGE_TYPE_HINTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("火山图", "火山", "volcano"),
        ("volcano",),
    ),
    (
        ("热图", "热力图", "聚类图", "heatmap", "heat map"),
        ("heatmap", "heat_map", "heat"),
    ),
    (
        ("主成分", "pca"),
        ("pca",),
    ),
    (
        ("基因集富集", "富集图", "富集分析图", "富集", "gsea"),
        ("gsea", "enrichment", "enrich"),
    ),
    (
        ("top基因", "top 基因", "top genes", "top_genes", "基因排序", "top条形图"),
        ("top_genes", "top"),
    ),
    (
        ("ma图", "ma plot", "ma-plot", "ma_plot", "均值差异图"),
        ("ma_plot", "ma-plot", "_ma.", "ma."),
    ),
    (
        ("样本距离", "距离热图", "distance"),
        ("distance",),
    ),
    (
        ("箱线图", "箱图", "boxplot", "box plot"),
        ("boxplot", "box_plot", "box"),
    ),
    (
        ("小提琴图", "violin"),
        ("violin",),
    ),
    (
        ("散点图", "scatter"),
        ("scatter",),
    ),
    (
        ("柱状图", "条形图", "barplot", "bar plot", "bar chart"),
        ("barplot", "bar_plot", "bar"),
    ),
    (
        ("森林图", "forest"),
        ("forest",),
    ),
    (
        ("生存曲线", "生存分析", "kaplan", "km曲线", "survival"),
        ("survival", "kaplan", "km_"),
    ),
    (
        ("韦恩图", "venn"),
        ("venn",),
    ),
    (
        ("通路图", "通路", "pathway"),
        ("pathway",),
    ),
    (
        ("pca图", "主成分图"),
        ("pca",),
    ),
)


def _image_type_tokens(content: str) -> tuple[str, ...]:
    """Filename keywords for a figure type mentioned in natural language."""
    text = (content or "").lower()
    if not text:
        return ()
    matched: list[tuple[int, tuple[str, ...]]] = []
    for triggers, tokens in _IMAGE_TYPE_HINTS:
        positions = [text.find(trigger) for trigger in triggers if trigger in text]
        if positions:
            matched.append((min(positions), tokens))
    if not matched:
        return ()
    matched.sort(key=lambda item: item[0])
    seen: set[str] = set()
    ordered: list[str] = []
    for _pos, tokens in matched:
        for token in tokens:
            if token not in seen:
                seen.add(token)
                ordered.append(token)
    return tuple(ordered)


def _collect_image_candidates(
    image_artifacts: Iterable[Any],
    directories: Iterable[Path],
) -> list[tuple[float, Path]]:
    candidates: list[tuple[float, Path]] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        try:
            resolved = path.resolve()
            key = str(resolved)
            if key in seen or not resolved.is_file():
                return
            seen.add(key)
            candidates.append((resolved.stat().st_mtime, resolved))
        except OSError:
            return

    for artifact in image_artifacts:
        raw = str(getattr(artifact, "path", "") or "")
        if raw and is_image_path(raw):
            _add(Path(raw))
    for directory in directories:
        if directory is None:
            continue
        for path in _scan_images(Path(directory)):
            _add(path)
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates


def _scan_images(directory: Path, *, limit: int = 4000) -> list[Path]:
    if not directory.is_dir():
        return []
    found: list[Path] = []
    try:
        for root, dirs, files in os.walk(directory):
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".") and d not in ("__pycache__", "node_modules")
            ]
            for name in files:
                if name.startswith("."):
                    continue
                if Path(name).suffix.lower() in IMAGE_SUFFIXES:
                    found.append(Path(root) / name)
                    if len(found) >= limit:
                        break
            if len(found) >= limit:
                break
    except OSError:
        return found
    return found


def _latest_image_in(directories: Iterable[Path]) -> Path | None:
    candidates: list[tuple[float, Path]] = []
    seen: set[str] = set()
    for directory in directories:
        if directory is None:
            continue
        for path in _scan_images(Path(directory)):
            try:
                key = str(path.resolve())
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            try:
                candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1].resolve()


def resolve_project_image(
    content: str,
    *,
    db: Any,
    project: Any,
    roots: list[str],
    extra_directories: Iterable[str | Path] = (),
) -> tuple[Path | None, str | None]:
    """Resolve the image the user wants to view.

    Returns ``(path, error)``.  ``path`` is ``None`` when nothing can be shown;
    ``error`` is a user-facing explanation when an explicit target failed.
    """
    try:
        from bioa.agent.memory import list_project_artifacts

        artifacts = list_project_artifacts(db, project.id)
    except Exception:
        artifacts = []

    image_artifacts = [
        a
        for a in artifacts
        if getattr(a, "kind", None) != "log"
        and is_image_path(str(getattr(a, "path", "") or ""))
    ]
    # Then scan the unified output directory, project data root and supplied
    # extra directories for the most recently written image.
    directories: list[Path] = []
    for raw in extra_directories:
        if raw:
            directories.append(Path(raw).expanduser().resolve())
    data_root = getattr(project, "data_root", None)
    if data_root:
        directories.append(Path(data_root).expanduser().resolve())
    for root in roots:
        if root:
            directories.append(Path(root).expanduser().resolve())

    explicit, error = _resolve_explicit_image(
        content, roots, artifacts, search_dirs=directories
    )
    if explicit is not None:
        return explicit, None
    if error:
        return None, error

    # Prefer images whose filename matches the requested figure type (e.g.
    # "火山图" -> volcano*.png), then fall back to the most recently modified.
    candidates = _collect_image_candidates(image_artifacts, directories)
    type_tokens = _image_type_tokens(content or "")
    if type_tokens:
        semantic_matches = [
            (mtime, path)
            for mtime, path in candidates
            if any(token in path.name.lower() for token in type_tokens)
        ]
        if semantic_matches:
            return semantic_matches[0][1], None
        if candidates:
            available = "、".join(path.name for _mtime, path in candidates[:8])
            return None, (
                f"未找到与“{(content or '').strip()}”匹配的图片；当前可用图片：{available}。"
                "请指定更明确的文件名，例如“查看 volcano.png”。"
            )
    if candidates:
        return candidates[0][1], None
    return None, None
