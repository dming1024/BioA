"""Presentation-only updates for existing analysis results.

Changing figure appearance (theme, palette, font, labels, highlights, top-N)
must never re-run the statistical skill.  This module loads the latest saved
result for a skill, rebuilds figures with the deterministic presentation
renderers, and updates artifact records / project memory in place while keeping
the original analysis ``run_id`` and result ID untouched.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from bioa.agent.memory import (
    artifact_catalog,
    get_project_value,
    resolve_artifact_reference,
    upsert_project_field,
)
from bioa.agent.style import current_style, merge_style
from bioa.db.models import Artifact, Project, Task
from bioa.execution.outputs import resolve_output_root
from bioa.presentation.figure_manager import FigureManager
from bioa.presentation.style import resolve_style

logger = logging.getLogger("bioa.presentation.rerender")

# Parameters that only affect how an existing result is presented.  Anything
# else (method, contrast, inputs, cutoffs used for statistical inference, ...)
# must still go through the normal analysis pipeline.
SKILL_PRESENTATION_PARAMS: dict[str, set[str]] = {
    "differential_expression": {"style", "highlight_genes", "padj_cutoff", "lfc_cutoff"},
    "visualize_de": {"style", "highlight_genes", "top_n", "padj_cutoff", "lfc_cutoff"},
    "enrichment_analysis": {"style", "highlight_genes", "top_n"},
    "gsea_prerank": {"style", "highlight_genes", "top_n"},
    "explore_data": {"style", "highlight_genes", "top_n"},
    "deg_heatmap": {"style", "highlight_genes", "top_n"},
    "sample_clustering": {"style", "highlight_genes"},
    "normalize_expression": {"style", "highlight_genes"},
    "batch_correction": {"style", "highlight_genes"},
    "survival_analysis": {"style", "highlight_genes"},
    "roc_analysis": {"style", "highlight_genes"},
    "ppi_network_analysis": {"style", "highlight_genes", "max_nodes"},
    "methylation_dmr_analysis": {"style", "highlight_genes"},
}

# skill -> list of (renderer_name, logical_artifact_name, source_candidates)
# source candidate = (kind, key) where kind is "artifact" (saved output logical
# name) or "input" (original skill input resolved from provenance/context).
SKILL_FIGURE_PLANS: dict[str, list[tuple[str, str, list[tuple[str, str]]]]] = {
    "differential_expression": [
        ("volcano", "volcano", [("artifact", "de_result"), ("input", "de_result")]),
    ],
    "visualize_de": [
        ("deg_bar", "top_genes_bar", [
            ("input", "de_result"), ("artifact", "de_result"), ("artifact", "top_genes"),
        ]),
    ],
    "enrichment_analysis": [
        ("enrichment_plot", "enrichment_plot", [("artifact", "enrichment_result")]),
    ],
    "gsea_prerank": [
        ("gsea_plot", "gsea_plot", [("artifact", "gsea_result")]),
    ],
    "explore_data": [
        ("pca", "pca", [("input", "counts"), ("artifact", "counts")]),
        ("boxplot", "boxplot", [("input", "counts"), ("artifact", "counts")]),
    ],
    "deg_heatmap": [
        ("heatmap", "deg_heatmap", [
            ("input", "counts"), ("artifact", "counts"), ("input", "de_result"),
        ]),
    ],
    "sample_clustering": [
        ("heatmap", "correlation_heatmap", [("input", "counts"), ("artifact", "counts")]),
    ],
    "normalize_expression": [
        ("pca", "normalized_pca", [("artifact", "normalized_matrix")]),
    ],
    "batch_correction": [
        ("pca", "pca_before_after", [("artifact", "corrected_matrix")]),
    ],
    "survival_analysis": [
        ("survival_plot", "km_plot", [("input", "clinical")]),
    ],
    "roc_analysis": [
        ("roc_plot", "roc_plot", [("input", "data")]),
    ],
    "ppi_network_analysis": [
        ("network_plot", "network_plot", [("input", "edges"), ("artifact", "edges")]),
    ],
    "methylation_dmr_analysis": [
        ("volcano", "volcano_plot", [("artifact", "dmr_classified")]),
    ],
}

FIGURE_TITLES = {
    "volcano": "火山图",
    "volcano_plot": "火山图",
    "top_genes_bar": "差异基因排名条形图",
    "enrichment_plot": "通路富集条形图",
    "gsea_plot": "GSEA 富集图",
    "pca": "主成分分析（PCA）",
    "boxplot": "样本分布箱线图",
    "deg_heatmap": "差异基因热图",
    "correlation_heatmap": "样本相关性热图",
    "km_plot": "Kaplan-Meier 生存曲线",
    "roc_plot": "ROC 曲线",
    "network_plot": "PPI 网络图",
    "normalized_pca": "标准化后 PCA",
    "pca_before_after": "批次校正前后 PCA",
}


@dataclass
class PresentationUpdate:
    ok: bool
    skill: str
    message: str = ""
    reason: str | None = None
    analysis_rerun: bool = False
    run_id: str | None = None
    result_id: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    figures: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    style: dict[str, Any] = field(default_factory=dict)


def presentation_param_keys(skill: str) -> set[str]:
    return set(SKILL_PRESENTATION_PARAMS.get(skill, {"style", "highlight_genes"}))


def supports_presentation_update(skill: str) -> bool:
    return skill in SKILL_FIGURE_PLANS


def has_saved_result(db: Session, project_id: str, skill: str) -> bool:
    if not supports_presentation_update(skill):
        return False
    if get_project_value(db, project_id, f"latest_result_id:{skill}"):
        return True
    if get_project_value(db, project_id, f"latest_run:{skill}"):
        return True
    # Fall back to any artifact tagged with this skill.
    for row in artifact_catalog(db, project_id).values():
        meta = row.get("meta") or {}
        if meta.get("skill") == skill:
            return True
    return False


def _resolve_input_path(db: Session, project_id: str, key: str) -> str | None:
    raw = get_project_value(db, project_id, f"input:{key}")
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = raw.strip()
    if value.startswith(("artifact:", "latest:")):
        art = resolve_artifact_reference(db, project_id, value)
        if art is not None and art.path and Path(art.path).is_file():
            return str(Path(art.path).resolve())
        return None
    return str(Path(value).resolve()) if Path(value).is_file() else None


def _artifact_path(db: Session, project_id: str, logical: str, result: Any = None) -> str | None:
    if result is not None:
        try:
            for art in result.artifacts:
                if art.name == logical and art.file_path and Path(art.file_path).is_file():
                    return str(Path(art.file_path).resolve())
        except Exception:
            pass
    art = resolve_artifact_reference(db, project_id, f"latest:{logical}")
    if art is not None and art.path and Path(art.path).is_file():
        return str(Path(art.path).resolve())
    catalog = artifact_catalog(db, project_id)
    entry = catalog.get(logical)
    if entry and entry.get("path") and Path(entry["path"]).is_file():
        return str(Path(entry["path"]).resolve())
    return None


def _load_latest_result(db: Session, project: Project, skill: str, settings: Any):
    result = None
    result_id = get_project_value(db, project.id, f"latest_result_id:{skill}")
    if not result_id:
        info = get_project_value(db, project.id, f"latest_result:{skill}")
        if isinstance(info, dict):
            result_id = info.get("result_id")
    if result_id:
        try:
            from bioa.results.artifact_store import ArtifactStore

            store = ArtifactStore(Path(settings.data_dir) / "workspaces" / project.id)
            result = store.load_result(str(result_id))
        except Exception:
            logger.debug("could not load stored result %s", result_id, exc_info=True)
            result = None
    return result


def _previous_params(db: Session, project_id: str, skill: str, result: Any) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if result is not None and isinstance(getattr(result, "parameters", None), dict):
        params.update(result.parameters)
    mem_params = get_project_value(db, project_id, f"params:{skill}")
    if isinstance(mem_params, dict):
        params = {**mem_params, **params} if params else dict(mem_params)
    return params


def _previous_summary(db: Session, project_id: str, skill: str, result: Any) -> dict[str, Any]:
    if result is not None and isinstance(getattr(result, "summary", None), dict) and result.summary:
        return dict(result.summary)
    stored = get_project_value(db, project_id, f"summary:{skill}")
    return dict(stored) if isinstance(stored, dict) else {}


def _style_summary(style: dict[str, Any]) -> dict[str, Any]:
    return {
        "theme": style.get("theme", "classic"),
        "palette": style.get("palette", "npg"),
        "background": style.get("background", "white"),
        "font_family": style.get("font_family", "sans"),
        "font_size": int(style.get("font_size", 15)),
        "label_size": style.get("label_size", 3),
        "label_rotation": bool(style.get("label_rotation", False)),
        "show_grid": bool(style.get("show_grid", False)),
        "width": float(style.get("width", 6)),
        "height": float(style.get("height", 6)),
        "dpi": int(style.get("dpi", 300)),
    }


def _renderer_style(style: dict[str, Any], highlight: list[str]) -> dict[str, Any]:
    out = {
        "theme": style.get("theme", "classic"),
        "palette": style.get("palette"),
        "background": style.get("background", "white"),
        "font_family": style.get("font_family", "sans"),
        "font_size": int(style.get("font_size", 15)),
        "label_size": float(style.get("label_size", 3)),
        "label_rotation": bool(style.get("label_rotation", False)),
        "show_grid": bool(style.get("show_grid", False)),
        "figure_width": float(style.get("width", 6)),
        "figure_height": float(style.get("height", 6)),
        "dpi": int(style.get("dpi", 300)),
        "highlight_genes": list(highlight),
    }
    if not out.get("palette"):
        out.pop("palette", None)
    return out


def _outputs_root(
    project: Project, settings: Any, db: Session | None = None
) -> Path:
    root = resolve_output_root(db, project, settings, create=True)
    if root is not None:
        return root
    return Path(settings.data_dir) / "workspaces" / project.id / "outputs"


def _highlight_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [tok.strip() for tok in value.replace("，", ",").replace(";", ",").split(",") if tok.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _read_de_rows(path: str | Path) -> list[tuple[str, float, float | None]]:
    rows: list[tuple[str, float, float | None]] = []
    try:
        with Path(path).open(newline="", encoding="utf-8", errors="replace") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return rows
            lookup = {str(name).strip().lower(): name for name in reader.fieldnames}
            gene_col = lookup.get("gene") or lookup.get("gene_id") or lookup.get("symbol") or reader.fieldnames[0]
            lfc_col = lookup.get("logfc") or lookup.get("log2foldchange") or lookup.get("log2fc") or lookup.get("lfc")
            padj_col = lookup.get("padj") or lookup.get("fdr") or lookup.get("qvalue")
            if not lfc_col or not padj_col:
                return rows
            for row in reader:
                try:
                    lfc = float(row.get(lfc_col) or "nan")
                except (TypeError, ValueError):
                    continue
                if lfc != lfc:
                    continue
                try:
                    padj = float(row.get(padj_col) or "nan")
                except (TypeError, ValueError):
                    padj = None
                if padj is not None and padj != padj:
                    padj = None
                rows.append((str(row.get(gene_col) or ""), lfc, padj))
    except OSError:
        return rows
    return rows


def _refresh_summary_from_table(
    skill: str,
    summary: dict[str, Any],
    params: dict[str, Any],
    table_path: str | None,
    highlight: list[str],
) -> dict[str, Any]:
    if not table_path or skill not in ("differential_expression", "visualize_de"):
        return summary
    rows = _read_de_rows(table_path)
    if not rows:
        return summary
    out = dict(summary)
    padj_cut = float(params.get("padj_cutoff", out.get("padj_cutoff", 0.05)))
    lfc_cut = float(params.get("lfc_cutoff", out.get("lfc_cutoff", 1.0)))

    def is_sig(rec: tuple[str, float, float | None]) -> bool:
        _, lfc, padj = rec
        if padj is None:
            return abs(lfc) > lfc_cut
        return padj < padj_cut and abs(lfc) > lfc_cut

    sig = [r for r in rows if is_sig(r)]
    n_up = sum(1 for r in sig if r[1] > 0)
    n_down = sum(1 for r in sig if r[1] < 0)
    ordered = sorted(rows, key=lambda r: (0 if is_sig(r) else 1, r[2] if r[2] is not None else 1.0, -abs(r[1]), r[0]))
    if skill == "differential_expression":
        out.update({
            "padj_cutoff": padj_cut,
            "lfc_cutoff": lfc_cut,
            "n_tested": len(rows),
            "n_significant": len(sig),
            "n_up": n_up,
            "n_down": n_down,
            "top_genes": [r[0] for r in ordered[:10] if r[0]],
            "top_significant_genes": [r[0] for r in sorted(sig, key=lambda r: (r[2] if r[2] is not None else 1.0, -abs(r[1]), r[0]))[:10] if r[0]],
        })
    else:
        top_n = int(params.get("top_n", out.get("top_n", 20)) or 20)
        top_n = max(1, top_n)
        selected = ordered[:top_n]
        selected_genes = {r[0] for r in selected}
        highlights = list(highlight)
        for rec in ordered:
            if rec[0] in highlights and rec[0] not in selected_genes:
                selected.append(rec)
                selected_genes.add(rec[0])
        matched = [g for g in highlights if any(r[0] == g for r in rows)]
        missing = [g for g in highlights if g not in matched]
        out.update({
            "padj_cutoff": padj_cut,
            "lfc_cutoff": lfc_cut,
            "n_genes": len(rows),
            "n_significant": len(sig),
            "n_up": n_up,
            "n_down": n_down,
            "n_plotted": len(selected),
            "top_n": top_n,
            "top_gene": selected[0][0] if selected else None,
            "top_genes": [r[0] for r in selected[:10]],
            "highlight_genes_requested": highlights,
            "highlight_genes_matched": matched,
            "highlight_genes_missing": missing,
        })
    return out


def apply_presentation_update(
    db: Session,
    *,
    project: Project,
    task: Task,
    skill: str,
    param_overrides: dict[str, Any],
    settings: Any,
    prev_style: dict[str, Any] | None = None,
) -> PresentationUpdate:
    """Re-render figures from the latest saved result without re-running stats."""
    if not supports_presentation_update(skill):
        return PresentationUpdate(ok=False, skill=skill, reason="skill has no presentation renderer")

    result = _load_latest_result(db, project, skill, settings)
    prev_params = _previous_params(db, project.id, skill, result)
    prev_summary = _previous_summary(db, project.id, skill, result)

    # Merge nested style patch with previous style (relative edits like
    # "font bigger" were already resolved against prev_style by the caller).
    patch_style = param_overrides.get("style")
    if not isinstance(patch_style, dict):
        patch_style = {}
    base_style = merge_style(
        prev_params.get("style") if isinstance(prev_params.get("style"), dict) else None,
        prev_summary.get("style") if isinstance(prev_summary.get("style"), dict) else None,
        prev_style or {},
    )
    merged_style = current_style(merge_style(base_style, patch_style))

    new_params = dict(prev_params)
    if dict(prev_params.get("style") or {}).items():
        new_params["style"] = {**(prev_params.get("style") or {}), **patch_style}
    elif patch_style:
        new_params["style"] = dict(patch_style)
    for key, value in param_overrides.items():
        if key == "style":
            continue
        new_params[key] = value

    if "highlight_genes" in param_overrides:
        # Explicit highlight edit (including clearing) always wins over the
        # previous run's highlight list.
        highlight = _highlight_list(param_overrides.get("highlight_genes"))
        if highlight:
            new_params["highlight_genes"] = ",".join(highlight)
        else:
            new_params["highlight_genes"] = ""
    else:
        highlight = _highlight_list(new_params.get("highlight_genes"))
        if not highlight:
            highlight = _highlight_list(prev_summary.get("highlight_genes"))
        if not highlight:
            highlight = list(merged_style.get("highlight_genes") or [])
        if highlight:
            new_params["highlight_genes"] = ",".join(highlight)

    plan = SKILL_FIGURE_PLANS.get(skill) or []
    manager = FigureManager()
    out_dir = _outputs_root(project, settings, db)
    out_dir.mkdir(parents=True, exist_ok=True)

    rendered: list[tuple[str, Any, str]] = []
    failures: list[str] = []
    for renderer_name, logical, candidates in plan:
        source_path: str | None = None
        for kind, key in candidates:
            if kind == "artifact":
                source_path = _artifact_path(db, project.id, key, result)
            else:
                source_path = _resolve_input_path(db, project.id, key)
                if source_path is None and result is not None:
                    prov = getattr(result, "provenance", None) or {}
                    paths = prov.get("input_paths") if isinstance(prov, dict) else None
                    if isinstance(paths, dict) and paths.get(key) and Path(str(paths[key])).is_file():
                        source_path = str(Path(str(paths[key])).resolve())
            if source_path:
                break
        if not source_path or not Path(source_path).is_file():
            failures.append(f"{logical}: source table unavailable")
            continue
        try:
            fig_params = dict(new_params)
            fig_params["style"] = merged_style
            fig_params["highlight_genes"] = highlight
            fig = manager.render(
                source_path,
                renderer_name,
                style=_renderer_style(merged_style, highlight),
                params=fig_params,
            )
        except Exception as exc:
            logger.info("presentation rerender failed for %s/%s: %s", skill, renderer_name, exc)
            failures.append(f"{logical}: {exc}")
            continue
        tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        digest = hashlib.sha1(fig.svg.encode("utf-8")).hexdigest()[:6]
        target = out_dir / f"{logical}_{tag}_{digest}.svg"
        target.write_text(fig.svg, encoding="utf-8")
        fig.metadata.setdefault("source_result_id", getattr(result, "result_id", None))
        fig.metadata.setdefault("skill", skill)
        fig.metadata.setdefault("analysis_rerun", False)
        rendered.append((logical, fig, str(target.resolve())))

    if not rendered:
        return PresentationUpdate(
            ok=False,
            skill=skill,
            reason="; ".join(failures) or "no figure could be rendered from saved result",
            params=new_params,
            summary=prev_summary,
        )

    style_summary = _style_summary(merged_style)
    new_summary = dict(prev_summary)
    new_summary["style"] = style_summary
    if highlight:
        new_summary["highlight_genes"] = list(highlight)
    elif "highlight_genes" in param_overrides:
        new_summary.pop("highlight_genes", None)
    fig_meta = []
    for logical, fig, path in rendered:
        p = Path(path)
        fig_meta.append({
            "artifact": logical,
            "file": p.name,
            "format": p.suffix.lstrip("."),
            "bytes": p.stat().st_size,
            "renderer": fig.renderer,
            "title": FIGURE_TITLES.get(logical, logical),
        })
    new_summary["figures"] = fig_meta
    # Keep the durable visual metadata sidecar in sync with the re-rendered
    # figures (same schema as the R plot style finalizer).
    try:
        meta_payload = {
            "format": "bioa.visual_metadata/v1",
            "style": style_summary,
            "figures": fig_meta,
            "highlight_genes": list(highlight),
            "analysis_summary": new_summary,
        }
        meta_text = json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n"
        for meta_name in ("metadata.json", f"metadata_{skill}.json"):
            (out_dir / meta_name).write_text(meta_text, encoding="utf-8")
    except OSError:
        logger.exception("failed to update visual metadata for %s", skill)
    de_table = _artifact_path(db, project.id, "de_result", result)
    if de_table is None:
        de_table = _resolve_input_path(db, project.id, "de_result")
    new_summary = _refresh_summary_from_table(
        skill, new_summary, new_params, de_table, highlight
    )

    # Only persist a complete style object so relative refinements keep state.
    new_params["style"] = {**style_summary, **({"highlight_genes": highlight} if highlight else {})}

    run_id = getattr(result, "run_id", None)
    result_id = getattr(result, "result_id", None)
    if not result_id:
        info = get_project_value(db, project.id, f"latest_result:{skill}")
        if isinstance(info, dict):
            result_id = info.get("result_id")
            run_id = run_id or info.get("run_id")

    prev_by_logical: dict[str, Any] = {}
    if result is not None:
        for existing in result.artifacts:
            prev_by_logical.setdefault(existing.name, existing)
    lineage_by_logical: dict[str, dict[str, Any]] = {}
    artifact_payloads: list[dict[str, Any]] = []
    for logical, fig, path in rendered:
        p = Path(path)
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        previous = prev_by_logical.get(logical)
        previous_id = getattr(previous, "artifact_id", None)
        previous_checksum = getattr(previous, "checksum", None)
        try:
            version = int(((getattr(previous, "metadata", None) or {}).get("rerender_version", 0)) or 0) + 1
        except (TypeError, ValueError):
            version = 1
        new_artifact_id = f"art-{uuid.uuid4().hex[:12]}"
        lineage = {
            "artifact": logical,
            "artifact_id": new_artifact_id,
            "previous_artifact_id": previous_id,
            "previous_checksum": previous_checksum,
            "parent_result_id": result_id,
            "source_result_id": result_id,
            "source_run_id": run_id,
            "rerender_version": version,
            "analysis_rerun": False,
            "sha256": sha,
            "path": str(p),
        }
        lineage_by_logical[logical] = lineage
        artifact = Artifact(
            id=new_artifact_id,
            task_id=task.id,
            kind="figure",
            path=str(p),
            sha256=sha,
            size_bytes=p.stat().st_size,
            meta_json={
                "artifact": logical,
                "artifact_id": new_artifact_id,
                "skill": skill,
                "run_id": run_id,
                "rerendered": True,
                "analysis_rerun": False,
                "style": style_summary,
                "source_result_id": result_id,
                "source_run_id": run_id,
                "parent_result_id": result_id,
                "previous_artifact_id": previous_id,
                "previous_checksum": previous_checksum,
                "rerender_version": version,
                "lineage": lineage,
            },
        )
        db.add(artifact)
        db.flush()
        payload = {
            "artifact": logical,
            "artifact_id": new_artifact_id,
            "kind": "figure",
            "path": str(p),
            "size_bytes": p.stat().st_size,
            "sha256": sha,
            "renderer": fig.renderer,
            "title": FIGURE_TITLES.get(logical, logical),
            "parent_result_id": result_id,
            "source_result_id": result_id,
            "source_run_id": run_id,
            "previous_artifact_id": previous_id,
            "rerender_version": version,
            "analysis_rerun": False,
            "lineage": lineage,
        }
        artifact_payloads.append(payload)
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"latest_artifact:{logical}",
            value={
                "artifact_id": artifact.id,
                "artifact": logical,
                "kind": "figure",
                "path": str(p),
                "sha256": sha,
                "task_id": task.id,
                "skill": skill,
            },
            status="file_verified",
            source="presentation",
        )

    all_artifact_payloads: list[dict[str, Any]] = list(artifact_payloads)
    # Update stored AnalysisResult (same result_id/run_id: the analysis was not rerun).
    if result is not None:
        try:
            from bioa.results.artifact_store import ArtifactStore
            from bioa.results.models import ArtifactRecord

            by_logical = {logical: (fig, path) for logical, fig, path in rendered}
            for logical, (fig, path) in by_logical.items():
                p = Path(path)
                lineage = lineage_by_logical.get(logical) or {}
                metadata = {
                    "skill": skill,
                    "renderer": fig.renderer,
                    "rerendered": True,
                    "analysis_rerun": False,
                    "style": style_summary,
                    "artifact_id": lineage.get("artifact_id"),
                    "parent_result_id": result.result_id,
                    "source_result_id": result.result_id,
                    "source_run_id": run_id,
                    "previous_artifact_id": lineage.get("previous_artifact_id"),
                    "previous_checksum": lineage.get("previous_checksum"),
                    "rerender_version": lineage.get("rerender_version", 1),
                    "lineage": lineage,
                }
                rec = None
                rec_index = None
                for idx, existing in enumerate(result.artifacts):
                    if existing.name == logical:
                        rec = existing
                        rec_index = idx
                        break
                if rec is not None:
                    metadata["previous_checksum"] = (
                        metadata.get("previous_checksum") or rec.checksum
                    )
                    metadata["previous_artifact_id"] = (
                        metadata.get("previous_artifact_id") or rec.artifact_id
                    )
                new_rec = ArtifactRecord.from_file(
                    logical,
                    p,
                    kind="figure",
                    parent_result_id=result.result_id,
                    metadata=metadata,
                    checksum=hashlib.sha256(p.read_bytes()).hexdigest(),
                )
                if lineage.get("artifact_id"):
                    new_rec.artifact_id = lineage["artifact_id"]
                if rec_index is not None:
                    result.artifacts[rec_index] = new_rec
                else:
                    result.artifacts.append(new_rec)
            result.parameters = new_params
            result.summary = new_summary
            prov = dict(result.provenance or {})
            updates = list(prov.get("presentation_updates") or [])
            updates.append({
                "task_id": task.id,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "analysis_rerun": False,
                "source_result_id": result.result_id,
                "source_run_id": run_id,
                "style": style_summary,
                "figures": [a["path"] for a in artifact_payloads],
                "artifact_ids": [a.get("artifact_id") for a in artifact_payloads],
                "lineage": [a.get("lineage") for a in artifact_payloads],
            })
            prov["presentation_updates"] = updates
            result.provenance = prov
            store = ArtifactStore(Path(settings.data_dir) / "workspaces" / project.id)
            store.save_result(result)
        except Exception:
            logger.exception("failed to update stored AnalysisResult metadata")

    if result is not None and getattr(result, "artifacts", None):
        # The response must describe the complete current artifact set: the
        # re-rendered figures plus unchanged tables/summaries from the result.
        rendered_by_name = {item["artifact"]: item for item in artifact_payloads}
        type_to_kind = {
            "TABLE": "table",
            "FIGURE": "figure",
            "REPORT": "report",
            "MATRIX": "matrix",
            "DIRECTORY": "directory",
            "MODEL": "model",
            "JSON": "report",
            "OTHER": "other",
        }
        merged: list[dict[str, Any]] = []
        for rec in result.artifacts:
            path = Path(str(rec.file_path))
            if not path.is_file():
                continue
            rendered = rendered_by_name.get(rec.name)
            if rendered is not None:
                entry = dict(rendered)
                entry["artifact_id"] = rec.artifact_id or entry.get("artifact_id")
                merged.append(entry)
                continue
            atype = getattr(rec, "artifact_type", None)
            atype_val = getattr(atype, "value", str(atype or "OTHER"))
            merged.append(
                {
                    "artifact": rec.name,
                    "artifact_id": rec.artifact_id,
                    "kind": type_to_kind.get(str(atype_val), "other"),
                    "path": str(path.resolve()),
                    "size_bytes": rec.size_bytes or path.stat().st_size,
                    "sha256": rec.checksum or "",
                    "parent_result_id": result.result_id,
                    "analysis_rerun": False,
                }
            )
        if merged:
            all_artifact_payloads = merged

    # Update durable project memory so follow-up style edits start from the new state.
    upsert_project_field(
        db, project_id=project.id, key=f"params:{skill}", value=new_params,
        status="user_confirmed", source="presentation",
    )
    upsert_project_field(
        db, project_id=project.id, key="param:style", value=new_params["style"],
        status="user_confirmed", source="presentation",
    )
    if "highlight_genes" in new_params:
        upsert_project_field(
            db, project_id=project.id, key="param:highlight_genes",
            value=new_params["highlight_genes"], status="user_confirmed", source="presentation",
        )
    upsert_project_field(
        db, project_id=project.id, key=f"summary:{skill}", value=new_summary,
        status="file_verified", source="presentation",
    )
    if get_project_value(db, project.id, "last_skill") in (None, skill):
        upsert_project_field(
            db, project_id=project.id, key="last_summary", value=new_summary,
            status="file_verified", source="presentation",
        )
    upsert_project_field(
        db, project_id=project.id, key="last_skill", value=skill,
        status="file_verified", source="presentation",
    )
    upsert_project_field(
        db, project_id=project.id, key="last_task_id", value=task.id,
        status="file_verified", source="presentation",
    )
    upsert_project_field(
        db, project_id=project.id, key=f"latest_presentation:{skill}",
        value={
            "task_id": task.id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "analysis_rerun": False,
            "run_id": run_id,
            "result_id": result_id,
            "style": style_summary,
            "figures": artifact_payloads,
        },
        status="file_verified", source="presentation",
    )

    style_txt = ", ".join(f"{k}={v}" for k, v in style_summary.items())
    lines = [
        "已基于现有分析结果更新图表，**未重新运行统计分析**（统计参数与结果表保持不变）。",
        f"- 技能：`{skill}`" + (f"（沿用结果 `{result_id}`）" if result_id else ""),
        f"- 当前样式：{style_txt}",
    ]
    if highlight:
        lines.append("- 高亮基因：" + "、".join(highlight))
    lines.append("- 更新后的图表：")
    for item in artifact_payloads:
        title = item.get("title") or item["artifact"]
        lines.append(f"  - {title}（`{item['artifact']}`）：`{item['path']}`")
    if failures:
        lines.append("- 未能重绘：" + "；".join(failures))
    lines.append("如需继续调整，可直接说“字体再大一点”“换个配色”或“把某基因标出来”。")

    return PresentationUpdate(
        ok=True,
        skill=skill,
        message="\n".join(lines),
        reason=None,
        analysis_rerun=False,
        run_id=run_id,
        result_id=result_id,
        params=new_params,
        summary=new_summary,
        figures=fig_meta,
        artifacts=all_artifact_payloads,
        style=style_summary,
    )
