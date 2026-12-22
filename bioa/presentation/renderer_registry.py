"""Renderer protocol & registry (Roadmap Phase 5.2)."""

from __future__ import annotations

import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.data.table_io import read_any_table
from bioa.presentation.svg import SVG
from bioa.presentation.style import resolve_style


@dataclass
class FigureArtifact:
    renderer: str
    svg: str
    metadata: dict[str, Any] = field(default_factory=dict)
    style: dict[str, Any] = field(default_factory=dict)

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.svg, encoding="utf-8")
        return target

    def export(self, out_dir: str | Path, *, name: str | None = None,
               formats: tuple[str, ...] | list[str] = ("svg",)) -> dict[str, str]:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        stem = name or self.renderer
        result: dict[str, str] = {}
        svg_path = out / f"{stem}.svg"
        svg_path.write_text(self.svg, encoding="utf-8")
        result["svg"] = str(svg_path.resolve())
        for fmt in formats:
            fmt = fmt.lower().lstrip(".")
            if fmt == "svg":
                continue
            converted = _convert(svg_path, out / f"{stem}.{fmt}", fmt)
            if converted is None:
                raise RuntimeError(
                    f"cannot export {fmt}: no external SVG converter (rsvg-convert/inkscape/magick) found"
                )
            result[fmt] = str(converted.resolve())
        return result


def _convert(svg_path: Path, target: Path, fmt: str) -> Path | None:
    converters = [
        ("rsvg-convert", [["rsvg-convert", "-f", fmt, "-o", str(target), str(svg_path)]]),
        ("inkscape", [["inkscape", str(svg_path), f"--export-type={fmt}", f"--export-filename={target}"]]),
        ("magick", [["magick", str(svg_path), str(target)]]),
        ("convert", [["convert", str(svg_path), str(target)]]),
    ]
    for binary, cmds in converters:
        if shutil.which(binary) is None:
            continue
        for cmd in cmds:
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if proc.returncode == 0 and target.is_file():
                return target
    return None


class Renderer(ABC):
    name: str = "renderer"

    @abstractmethod
    def validate(self, result: Any) -> list[str]:
        """Return blocking input problems (empty list if renderable)."""

    @abstractmethod
    def render(self, result: Any, *, style: dict[str, Any] | None = None,
               params: dict[str, Any] | None = None) -> FigureArtifact:
        """Deterministically render a figure from a result/table."""

    def export(self, figure: FigureArtifact, out_dir: str | Path, *,
               formats: tuple[str, ...] | list[str] = ("svg",), name: str | None = None) -> dict[str, str]:
        return figure.export(out_dir, name=name, formats=formats)


class RendererRegistry:
    def __init__(self):
        self._renderers: dict[str, Renderer] = {}
        self._aliases: dict[str, str] = {}

    def register(self, renderer: Renderer, *, aliases: tuple[str, ...] = ()) -> None:
        self._renderers[renderer.name] = renderer
        for alias in aliases:
            self._aliases[alias] = renderer.name

    def get(self, name: str) -> Renderer:
        key = self._aliases.get(name, name)
        if key not in self._renderers:
            raise KeyError(f"unknown renderer {name!r}; available: {self.names()}")
        return self._renderers[key]

    def names(self) -> list[str]:
        return sorted(self._renderers)

    def renderers(self) -> list[Renderer]:
        return [self._renderers[k] for k in self.names()]

    def render(self, name: str, result: Any, *, style: dict[str, Any] | None = None,
               params: dict[str, Any] | None = None) -> FigureArtifact:
        renderer = self.get(name)
        issues = renderer.validate(result)
        if issues:
            raise ValueError(f"renderer {name!r} cannot render: {issues}")
        return renderer.render(result, style=style, params=params)


def load_display_table(result: Any, *, preferred: tuple[str, ...] = ()) -> tuple[list[str], list[list[str]], dict[str, Any]]:
    """Extract a tabular artifact from AnalysisResult/dict/path.

    Returns ``(header, rows, meta)`` where meta carries source_result_id,
    artifact name/path so figures stay traceable to the analysis result.
    """
    meta: dict[str, Any] = {}
    if isinstance(result, (list, tuple)) and len(result) == 2:
        header, rows = result
        return list(header), [list(r) for r in rows], meta
    if isinstance(result, (str, Path)):
        path = Path(result)
        header, rows = read_any_table(path)
        meta["source_path"] = str(path.resolve())
        return header, rows, meta
    if hasattr(result, "artifacts"):
        artifacts = result.artifacts
        result_id = getattr(result, "result_id", None)
        meta["source_result_id"] = result_id
        candidates = []
        for art in artifacts:
            if hasattr(art, "model_dump"):
                d = art.model_dump(by_alias=True)
            else:
                d = dict(art)
            candidates.append(d)
        return _pick_and_read(candidates, preferred, meta)
    if isinstance(result, dict):
        if "artifacts" in result:
            meta["source_result_id"] = result.get("result_id")
            return _pick_and_read(list(result["artifacts"]), preferred, meta)
        if "header" in result and "rows" in result:
            return list(result["header"]), [list(r) for r in result["rows"]], meta
        if "path" in result:
            path = Path(result["path"])
            header, rows = read_any_table(path)
            meta["source_path"] = str(path.resolve())
            return header, rows, meta
    raise ValueError("cannot extract a table from the provided result object")


def _pick_and_read(candidates: list[dict[str, Any]], preferred: tuple[str, ...], meta: dict[str, Any]):
    def path_of(c: dict[str, Any]) -> str | None:
        return c.get("file_path") or c.get("path")

    ordered = sorted(
        candidates,
        key=lambda c: (0 if (c.get("name") or c.get("artifact")) in preferred else 1),
    )
    for c in ordered:
        name = c.get("name") or c.get("artifact") or ""
        p = path_of(c)
        if not p:
            continue
        suffix = Path(p).suffix.lower()
        if suffix in {".csv", ".tsv", ".txt"}:
            header, rows = read_any_table(p)
            meta["artifact"] = name
            meta["source_path"] = str(Path(p).resolve())
            return header, rows, meta
    raise ValueError(f"no tabular artifact found (preferred={preferred}, available={[c.get('name') or c.get('artifact') for c in candidates]})")


def resolve_style_for(style: Any) -> dict[str, Any]:
    return resolve_style(style)


def new_svg(style: dict[str, Any]) -> SVG:
    return SVG(style["figure_width"], style["figure_height"], background=style.get("background", "#FFFFFF"))


def default_registry() -> RendererRegistry:
    from bioa.presentation.renderers import register_all

    reg = RendererRegistry()
    register_all(reg)
    return reg
