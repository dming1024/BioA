from __future__ import annotations

import math
from typing import Any

from bioa.presentation.renderer_registry import (
    FigureArtifact, Renderer, load_display_table, new_svg, resolve_style_for,
)
from bioa.presentation.svg import nice_ticks, plot_area


def _col(header: list[str], names: tuple[str, ...]) -> int | None:
    norm = {h.lower().replace("_", "").replace("-", ""): i for i, h in enumerate(header)}
    for n in names:
        key = n.lower().replace("_", "").replace("-", "")
        if key in norm:
            return norm[key]
    return None


def _threshold(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _nonnegative_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


class VolcanoRenderer(Renderer):
    name = "volcano"

    def validate(self, result: Any) -> list[str]:
        issues: list[str] = []
        try:
            header, _, _ = load_display_table(result, preferred=("de_result",))
        except ValueError as exc:
            return [str(exc)]
        if _col(header, ("gene", "gene_id", "symbol")) is None:
            issues.append("missing gene column")
        if _col(header, ("logfc", "log2foldchange", "lfc")) is None:
            issues.append("missing logFC column")
        if _col(header, ("padj", "fdr", "qvalue")) is None:
            issues.append("missing padj/FDR column")
        return issues

    def render(self, result: Any, *, style: Any = None, params: dict[str, Any] | None = None) -> FigureArtifact:
        st = resolve_style_for(style)
        params = dict(params or {})
        if isinstance(result, dict) and "parameters" in result:
            base_params = result.get("parameters") or {}
        elif hasattr(result, "parameters"):
            base_params = result.parameters or {}
        else:
            base_params = {}
        header, rows, meta = load_display_table(result, preferred=("de_result",))
        gi = _col(header, ("gene", "gene_id", "symbol"))
        li = _col(header, ("logfc", "log2foldchange", "lfc"))
        pi = _col(header, ("padj", "fdr", "qvalue"))
        legacy_padj = _threshold(params.get("padj_cutoff"))
        if legacy_padj is None:
            legacy_padj = _threshold(base_params.get("padj_cutoff"))
        if legacy_padj is None:
            legacy_padj = 0.05
        legacy_lfc = _threshold(params.get("lfc_cutoff"))
        if legacy_lfc is None:
            legacy_lfc = _threshold(base_params.get("lfc_cutoff"))
        if legacy_lfc is None:
            legacy_lfc = 1.0
        ref_lines = params.get("reference_lines")
        if isinstance(ref_lines, dict):
            padj_cut = _threshold(ref_lines.get("padj_threshold"))
            if padj_cut is None:
                padj_cut = legacy_padj
            lfc_cut = _threshold(ref_lines.get("logfc_threshold"))
            if lfc_cut is None:
                lfc_cut = legacy_lfc
            raw_source = ref_lines.get("source")
            source = str(raw_source) if raw_source not in (None, "") else "params"
        else:
            padj_cut = legacy_padj
            lfc_cut = legacy_lfc
            source = "params"
        highlight = list(st.get("highlight_genes") or [])
        for g in params.get("highlight_genes") or []:
            if g not in highlight:
                highlight.append(g)
        top_n_up = _nonnegative_int(params.get("top_n_up"))
        top_n_down = _nonnegative_int(params.get("top_n_down"))
        points: list[tuple[str, float, float, float]] = []
        for r in rows:
            try:
                raw_gene = r[gi] if gi is not None and gi < len(r) else ""
                gene = "" if raw_gene is None else str(raw_gene)
                lfc = float(r[li])
                padj = float(r[pi])
                if not math.isfinite(lfc) or not math.isfinite(padj):
                    continue
                points.append((gene, lfc, padj, -math.log10(max(padj, 1e-300))))
            except (ValueError, TypeError, IndexError):
                continue
        if not points:
            raise ValueError("volcano: no numeric DE rows")

        svg = new_svg(st)
        x0, y0, x1, y1 = plot_area(svg, st)
        xmin = min(min(p[1] for p in points), -lfc_cut) * 1.15
        xmax = max(max(p[1] for p in points), lfc_cut) * 1.15
        ymax = max(max(p[3] for p in points), 1.0) * 1.1
        if xmin == xmax:
            xmin, xmax = xmin - 1, xmax + 1

        def sx(v: float) -> float:
            return x0 + (v - xmin) / (xmax - xmin) * (x1 - x0)

        def sy(v: float) -> float:
            return y1 - (v / ymax) * (y1 - y0)

        fg = st.get("foreground", "#222222")
        # threshold lines
        svg.line(sx(-lfc_cut), y0, sx(-lfc_cut), y1, stroke=fg, stroke_width=0.8, dash="4,3", opacity=0.6)
        svg.line(sx(lfc_cut), y0, sx(lfc_cut), y1, stroke=fg, stroke_width=0.8, dash="4,3", opacity=0.6)
        y_cut = -math.log10(max(padj_cut, 1e-300))
        if y_cut <= ymax:
            svg.line(x0, sy(y_cut), x1, sy(y_cut), stroke=fg, stroke_width=0.8, dash="4,3", opacity=0.6)
        # points
        n_up = n_down = n_ns = 0
        radius = max(1.6, 2.2 * (st.get("font_size", 15) / 15))
        for gene, lfc, padj, yval in points:
            sig = padj <= padj_cut and abs(lfc) >= lfc_cut
            if sig and lfc > 0:
                color = st.get("up", "#C0392B"); n_up += 1
            elif sig and lfc < 0:
                color = st.get("down", "#2471A3"); n_down += 1
            else:
                color = st.get("neutral", "#999999"); n_ns += 1
            svg.circle(sx(lfc), sy(yval), radius, fill=color, opacity=0.75)
        # top-N labels within the reference-line classification
        up_ranked = sorted(
            ((gene, yval) for gene, lfc, padj, yval in points
             if padj <= padj_cut and abs(lfc) >= lfc_cut and lfc > 0),
            key=lambda item: (-item[1], item[0]),
        )
        down_ranked = sorted(
            ((gene, yval) for gene, lfc, padj, yval in points
             if padj <= padj_cut and abs(lfc) >= lfc_cut and lfc < 0),
            key=lambda item: (-item[1], item[0]),
        )
        labeled_set = set(highlight)
        if top_n_up:
            labeled_set.update(gene for gene, _ in up_ranked[:top_n_up])
        if top_n_down:
            labeled_set.update(gene for gene, _ in down_ranked[:top_n_down])
        labeled_genes = sorted(labeled_set)
        # highlighted / top-N genes
        label_size = max(8.0, float(st.get("label_size", 3)) * 3.0)
        for gene, lfc, padj, yval in points:
            if gene in labeled_set:
                cx, cy = sx(lfc), sy(yval)
                svg.circle(cx, cy, radius + 2.5, fill="none", stroke=fg, stroke_width=1.3)
                svg.text(cx + 5, cy - 5, gene, size=label_size, fill=fg, anchor="start")
        # axes & ticks
        for tick in nice_ticks(xmin, xmax, 6):
            if xmin <= tick <= xmax:
                tx = sx(tick)
                svg.line(tx, y1, tx, y1 + 4, stroke=fg)
                svg.text(tx, y1 + 18, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg)
        for tick in nice_ticks(0, ymax, 5):
            if 0 <= tick <= ymax:
                ty = sy(tick)
                svg.line(x0 - 4, ty, x0, ty, stroke=fg)
                svg.text(x0 - 8, ty + 4, f"{tick:g}", size=max(9, st["font_size"] * 0.7), fill=fg, anchor="end")
        svg.text((x0 + x1) / 2, svg.height * 100 - 10, "log2 fold change", size=max(11, st["font_size"]), fill=fg)
        svg.text(16, (y0 + y1) / 2, "-log10(padj)", size=max(11, st["font_size"]), fill=fg, rotate=-90)
        title = st.get("title") or params.get("title") or "Volcano Plot"
        svg.text((x0 + x1) / 2, 22, title, size=max(13, st["font_size"] * 1.1), fill=fg, weight="bold")
        # legend
        lx = x1 + 12
        entries = [("Up", st.get("up", "#C0392B"), n_up), ("Down", st.get("down", "#2471A3"), n_down),
                   ("NS", st.get("neutral", "#999999"), n_ns)]
        for i, (label, color, n) in enumerate(entries):
            ly = y0 + 15 + i * 22
            svg.circle(lx, ly, 4, fill=color)
            svg.text(lx + 10, ly + 4, f"{label}: {n}", size=max(9, st["font_size"] * 0.72), fill=fg, anchor="start")
        metadata = {
            "renderer": "volcano", "n_points": len(points), "n_up": n_up, "n_down": n_down,
            "n_not_significant": n_ns, "padj_cutoff": padj_cut, "lfc_cutoff": lfc_cut,
            "highlight_genes": highlight, "labeled_genes": labeled_genes,
            "top_n_up": top_n_up, "top_n_down": top_n_down,
            "reference_lines": {
                "padj_threshold": padj_cut,
                "logfc_threshold": lfc_cut,
                "source": source,
            },
            "style": st, **meta,
        }
        extra = params.get("extra_metadata")
        if isinstance(extra, dict):
            for key, value in extra.items():
                metadata.setdefault(key, value)
        return FigureArtifact(renderer="volcano", svg=svg.to_svg(metadata=metadata), metadata=metadata, style=st)
