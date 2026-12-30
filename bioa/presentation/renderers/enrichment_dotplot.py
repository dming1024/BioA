"""Deterministic SVG enrichment dotplot renderer (WP2-C3).

Renders pathway terms (y categories) against fold enrichment (x) with dot
size proportional to ``n_genes`` (sqrt area scale, never zero) and color
derived from ``-log10(padj)`` along the resolved StyleSpec palette.  All
display filtering and deterministic ordering happen in the adapter; this
renderer only sorts defensively and draws the supplied visible table.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact,
    Renderer,
    load_display_table,
    new_svg,
    resolve_style_for,
)
from bioa.presentation.renderers.common import col
from bioa.presentation.svg import color_scale, nice_ticks, plot_area

_PATHWAY_ALIASES = (
    "pathway",
    "term",
    "description",
    "name",
    "gene_set",
    "term_name",
    "id",
)
_GENE_COUNT_ALIASES = (
    "n_genes",
    "n_overlap",
    "gene_count",
    "count",
    "overlap_size",
    "size",
    "ngenes",
)
_FOLD_ALIASES = (
    "fold_enrichment",
    "fold",
    "fold_ratio",
    "enrichment_factor",
)
_PADJ_ALIASES = (
    "padj",
    "p_adj",
    "fdr",
    "qvalue",
    "adjusted_pvalue",
)

def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _gene_count(value: str) -> int | None:
    number = _finite_float(value)
    if number is None or number < 0.0:
        return None
    rounded = int(round(number))
    if abs(number - rounded) > 1e-9:
        return None
    return rounded


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _normalize_display_filters(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    if "max_padj" in raw:
        value = raw["max_padj"]
        number = _finite_float(value)
        if (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and number is not None
            and 0.0 <= number <= 1.0
        ):
            out["max_padj"] = number
    if "min_gene_count" in raw:
        value = raw["min_gene_count"]
        if _is_nonneg_int(value):
            out["min_gene_count"] = value
    if "top_n" in raw:
        value = raw["top_n"]
        if _is_nonneg_int(value) and value >= 1:
            out["top_n"] = value
    return out


def _normalize_highlight_terms(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for token in raw:
        if not isinstance(token, str):
            continue
        term = token.strip()
        if term and term not in out:
            out.append(term)
    return out


class EnrichmentDotplotRenderer(Renderer):
    name = "enrichment_dotplot"

    def _inspect(self, result: Any) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
        header, rows, meta = load_display_table(
            result, preferred=("enrichment_result",)
        )
        pathway_idx = col(header, _PATHWAY_ALIASES)
        n_genes_idx = col(header, _GENE_COUNT_ALIASES)
        fold_idx = col(header, _FOLD_ALIASES)
        padj_idx = col(header, _PADJ_ALIASES)
        issues: list[str] = []
        if pathway_idx is None:
            issues.append("missing pathway/term column")
        if n_genes_idx is None:
            issues.append("missing n_genes column")
        if fold_idx is None:
            issues.append("missing fold_enrichment column")
        if padj_idx is None:
            issues.append("missing padj/FDR column")
        if issues:
            return [], issues, meta

        terms: list[dict[str, Any]] = []
        for row in rows:
            cells = [str(cell) for cell in row]
            pathway = cells[pathway_idx].strip() if pathway_idx < len(cells) else ""
            n_genes = (
                _gene_count(cells[n_genes_idx])
                if n_genes_idx < len(cells)
                else None
            )
            fold = (
                _finite_float(cells[fold_idx])
                if fold_idx < len(cells)
                else None
            )
            padj = (
                _finite_float(cells[padj_idx])
                if padj_idx < len(cells)
                else None
            )
            if (
                not pathway
                or n_genes is None
                or fold is None
                or fold < 0.0
                or padj is None
                or not (0.0 <= padj <= 1.0)
            ):
                continue
            terms.append(
                {
                    "pathway": pathway,
                    "fold_enrichment": fold,
                    "padj": padj,
                    "n_genes": n_genes,
                }
            )
        if not terms:
            issues.append("enrichment_dotplot: no valid term rows")
        terms.sort(
            key=lambda item: (
                item["padj"],
                -item["fold_enrichment"],
                item["pathway"],
            )
        )
        return terms, issues, meta

    def validate(self, result: Any) -> list[str]:
        try:
            _terms, issues, _meta = self._inspect(result)
        except ValueError as exc:
            return [str(exc)]
        return issues

    def render(
        self,
        result: Any,
        *,
        style: Any = None,
        params: dict[str, Any] | None = None,
    ) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        terms, issues, meta = self._inspect(result)
        if issues:
            raise ValueError("; ".join(issues))

        n_visible = len(terms)
        display_filters = _normalize_display_filters(
            params.get("display_filters")
        )
        extra = params.get("extra_metadata")
        if not isinstance(extra, dict):
            extra = {}
        # The adapter owns pre-filter counts.  Trust consistent adapter counts
        # (passed through extra_metadata by publication) only when display
        # filters are active; otherwise core counts are derived from the table.
        n_total = n_visible
        n_filtered_out = 0
        if display_filters:
            extra_total = extra.get("n_total")
            extra_visible = extra.get("n_visible")
            extra_filtered = extra.get("n_filtered_out")
            if (
                _is_nonneg_int(extra_total)
                and _is_nonneg_int(extra_visible)
                and _is_nonneg_int(extra_filtered)
                and extra_visible == n_visible
                and extra_total - extra_filtered == extra_visible
                and extra_total >= extra_visible
            ):
                n_total = extra_total
                n_filtered_out = extra_filtered

        highlight_terms = _normalize_highlight_terms(
            params.get("highlight_terms")
        )
        highlight_set = set(highlight_terms)
        highlighted_terms = [
            term["pathway"]
            for term in terms
            if term["pathway"] in highlight_set
        ]
        highlighted_set = set(highlighted_terms)

        svg = new_svg(st)
        width_px = svg.width * 100.0
        left = min(190.0, max(80.0, width_px * 0.34))
        right = min(120.0, max(70.0, width_px * 0.20))
        x0, y0, x1, y1 = plot_area(
            svg, st, left=left, top=45.0, right=right, bottom=65.0
        )
        fg = st.get("foreground", "#222222")
        font_size = float(st.get("font_size", 15))
        label_size = max(9.0, font_size * 0.65)
        axis_size = max(11.0, font_size)
        title_size = max(13.0, font_size * 1.1)

        max_fold = max(term["fold_enrichment"] for term in terms)
        xmin = 0.0
        xmax = max_fold * 1.1 if max_fold > 0.0 else 1.0
        if xmax <= xmin:
            xmax = xmin + 1.0

        def sx(value: float) -> float:
            return x0 + (value - xmin) / (xmax - xmin) * (x1 - x0)

        n_terms = len(terms)
        step = (y1 - y0) / max(n_terms, 1)
        centers = [y0 + (index + 0.5) * step for index in range(n_terms)]

        palette = [
            str(color)
            for color in (st.get("palette") or [])
            if isinstance(color, str) and color
        ] or ["#0072B2"]
        if len(palette) == 1:
            palette = [palette[0], palette[0]]
        scores = [
            -math.log10(max(term["padj"], 1e-300)) for term in terms
        ]
        score_lo = min(scores)
        score_hi = max(scores)
        colors = [
            color_scale(score, score_lo, score_hi, palette)
            for score in scores
        ]

        scale = max(font_size / 15.0, 0.5)
        min_radius = max(3.0, 3.5 * scale)
        max_radius = max(min_radius + 4.0, 12.0 * scale)
        max_gene_count = max(term["n_genes"] for term in terms)

        def radius(count: int) -> float:
            if max_gene_count <= 0:
                return min_radius
            fraction = math.sqrt(max(0, count) / max_gene_count)
            return min_radius + (max_radius - min_radius) * fraction

        for index, term in enumerate(terms):
            cx = sx(term["fold_enrichment"])
            cy = centers[index]
            dot_radius = radius(term["n_genes"])
            highlighted = term["pathway"] in highlighted_set
            svg.circle(
                cx,
                cy,
                dot_radius,
                fill=colors[index],
                stroke=fg,
                stroke_width=0.6,
                opacity=0.85,
            )
            if highlighted:
                svg.circle(
                    cx,
                    cy,
                    dot_radius + 2.5,
                    fill="none",
                    stroke=fg,
                    stroke_width=1.5,
                )
            svg.text(
                x0 - 8,
                cy + 4,
                term["pathway"],
                size=label_size,
                fill=fg,
                anchor="end",
                weight="bold" if highlighted else "normal",
            )

        # X axis ticks and labels.
        for tick in nice_ticks(xmin, xmax, 5):
            if xmin <= tick <= xmax:
                tx = sx(tick)
                svg.line(tx, y1, tx, y1 + 4, stroke=fg)
                svg.text(
                    tx,
                    y1 + 18,
                    f"{tick:g}",
                    size=max(9.0, font_size * 0.7),
                    fill=fg,
                )
        svg.text(
            (x0 + x1) / 2,
            svg.height * 100 - 10,
            "Fold enrichment",
            size=axis_size,
            fill=fg,
        )
        svg.text(
            16,
            (y0 + y1) / 2,
            "Pathway term",
            size=axis_size,
            fill=fg,
            rotate=-90,
        )
        title = (
            st.get("title") or params.get("title") or "Enrichment Dotplot"
        )
        svg.text(
            (x0 + x1) / 2,
            22,
            title,
            size=title_size,
            fill=fg,
            weight="bold",
        )

        # Size legend (sqrt area scale, radii never zero).
        legend_size = max(9.0, font_size * 0.7)
        legend_x = x1 + 20.0
        legend_center_x = legend_x + max_radius + 2.0
        svg.text(
            legend_x,
            y0 + 4,
            "n_genes (size)",
            size=legend_size,
            fill=fg,
            anchor="start",
            weight="bold",
        )
        unique_counts = sorted({term["n_genes"] for term in terms})
        if len(unique_counts) <= 3:
            legend_counts = unique_counts
        else:
            legend_counts = [
                unique_counts[0],
                unique_counts[len(unique_counts) // 2],
                unique_counts[-1],
            ]
        for index, count in enumerate(legend_counts):
            ly = y0 + 30 + index * 28.0
            legend_radius = radius(count)
            svg.circle(
                legend_center_x,
                ly,
                legend_radius,
                fill=fg,
                stroke=fg,
                stroke_width=0.6,
                opacity=0.25,
            )
            svg.text(
                legend_center_x + max_radius + 6.0,
                ly + 4,
                str(count),
                size=legend_size,
                fill=fg,
                anchor="start",
            )

        metadata: dict[str, Any] = {
            "renderer": "enrichment_dotplot",
            "terms": [dict(term) for term in terms],
            "n_total": n_total,
            "n_visible": n_visible,
            "n_filtered_out": n_filtered_out,
            "display_filters": dict(display_filters),
            "highlight_terms": list(highlight_terms),
            "highlighted_terms": list(highlighted_terms),
            "n_highlighted": len(highlighted_terms),
            "style": st,
        }
        # Core keys are already in metadata, so setdefault below protects them
        # from conflicting extra_metadata while still merging IDs/provenance.
        for key, value in meta.items():
            metadata.setdefault(key, value)
        for key, value in extra.items():
            metadata.setdefault(key, value)
        return FigureArtifact(
            renderer="enrichment_dotplot",
            svg=svg.to_svg(metadata=metadata),
            metadata=metadata,
            style=st,
        )
