"""Deterministic gene-set overlap validation (Phase 5 Step 5).

Detects zero-overlap GMT gene-set mismatch against the DE/ranked/counts input
genes.  All sets having zero overlap with the tested genes is a scientific
mismatch (blocked before execution); partial zero-overlap sets are reported as
warnings and must not be presented as enriched.
"""

from __future__ import annotations

import csv
import gzip
from pathlib import Path
from typing import Any

_DE_GENE_COLS = (
    "genesymbol",
    "gene_symbol",
    "symbol",
    "gene",
    "gene_id",
    "geneid",
    "feature",
    "id",
)
_RANK_GENE_COLS = (
    "genesymbol",
    "gene_symbol",
    "symbol",
    "gene_id",
    "gene",
    "feature",
)


def _open_text(path: Path):
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("r", encoding="utf-8", errors="replace", newline="")


def _detect_delimiter(header_line: str) -> str:
    if "\t" in header_line:
        return "\t"
    if "," in header_line:
        return ","
    if ";" in header_line:
        return ";"
    return None  # type: ignore[return-value]


def read_genes_from_table(path: str | Path) -> list[str]:
    p = Path(path)
    if not p.is_file():
        return []
    try:
        with _open_text(p) as fh:
            first = fh.readline()
            if not first.strip():
                return []
            delim = _detect_delimiter(first)
            fh.seek(0)
            if delim is None:
                lines = [line.strip() for line in fh if line.strip()]
                if lines and lines[0].lower() in {
                    "gene", "genes", "gene_id", "geneid", "symbol",
                    "gene_symbol", "genesymbol", "id", "ensembl", "feature",
                }:
                    lines = lines[1:]
                return lines
            reader = csv.reader(fh, delimiter=delim)
            header = next(reader, [])
            norm = [str(h).strip().lower() for h in header]
            col = None
            # Ranked-list tables use gene_id as the identifier in the skill
            # (falling back to gene/gene_symbol); DE tables may carry both a
            # stable gene id column and a genesymbol annotation column and
            # enrichment matches the symbol column when present.  Pick the
            # same column the target skill will rank on so zero-overlap checks
            # don't compare GMT symbols against the wrong column.
            # A DE result table also carries logFC, so only classify as a
            # ranked list when it has a ranking/significance statistic without
            # DE p-value columns.
            has_de_stats = any(
                c in norm for c in ("pvalue", "p_value", "padj", "p_adj", "fdr", "qvalue", "adjp")
            )
            is_ranked_table = (not has_de_stats) and any(
                c in norm
                for c in (
                    "rank_metric",
                    "rank_score",
                    "rankscore",
                    "rank",
                    "stat",
                    "logfc",
                    "log2foldchange",
                    "lfc",
                )
            )
            candidates = (
                ("gene_id", "gene", "gene_symbol", "genesymbol", "symbol", "feature", "id")
                if is_ranked_table
                else (*_DE_GENE_COLS, *_RANK_GENE_COLS)
            )
            for candidate in candidates:
                if candidate in norm:
                    col = norm.index(candidate)
                    break
            if col is None:
                col = 0
            genes = []
            for row in reader:
                if not row:
                    continue
                cell = str(row[col]).strip() if col < len(row) else ""
                if cell and cell.upper() not in {"NA", "NAN", "NULL"}:
                    genes.append(cell)
            return genes
    except OSError:
        return []


def parse_gmt(path: str | Path) -> dict[str, list[str]]:
    p = Path(path)
    sets: dict[str, list[str]] = {}
    if not p.is_file():
        return sets
    try:
        with _open_text(p) as fh:
            for line in fh:
                if not line.strip():
                    continue
                parts = line.rstrip("\n\r").split("\t")
                if len(parts) < 3:
                    continue
                name = parts[0].strip()
                genes = [g.strip() for g in parts[2:] if g.strip()]
                if name and genes:
                    seen = set()
                    uniq = []
                    for g in genes:
                        if g not in seen:
                            seen.add(g)
                            uniq.append(g)
                    sets[name] = uniq
    except OSError:
        return sets
    return sets


def validate_gene_set_overlap(
    gene_sets_path: str | Path,
    *,
    target_path: str | Path | None = None,
    target_genes: list[str] | None = None,
) -> dict[str, Any]:
    """Check GMT gene sets against target genes; returns a deterministic report."""
    sets = parse_gmt(gene_sets_path)
    genes = list(target_genes or [])
    if target_path is not None:
        genes.extend(read_genes_from_table(target_path))
    genes = [str(g).strip() for g in genes if str(g).strip()]
    target_set = set(genes)
    result: dict[str, Any] = {
        "gene_sets": str(gene_sets_path),
        "n_sets": len(sets),
        "n_target_genes": len(target_set),
        "n_overlap_sets": 0,
        "zero_overlap_sets": [],
        "overlap_genes": 0,
        "all_zero": False,
        "ok": True,
        "severity": "INFO",
        "message": "",
    }
    if not sets or not target_set:
        return result
    zero_sets: list[str] = []
    all_overlap_genes: set[str] = set()
    overlap_set_count = 0
    for name, members in sets.items():
        overlap = target_set & set(members)
        if overlap:
            overlap_set_count += 1
            all_overlap_genes |= overlap
        else:
            zero_sets.append(name)
    result["n_overlap_sets"] = overlap_set_count
    result["zero_overlap_sets"] = sorted(zero_sets)
    result["overlap_genes"] = len(all_overlap_genes)
    if overlap_set_count == 0:
        result["all_zero"] = True
        result["ok"] = False
        result["severity"] = "BLOCKER"
        result["message"] = (
            "zero-overlap gene-set mismatch: GMT 基因集与输入基因没有任何重叠"
            f"（{len(sets)} 个基因集，{len(target_set)} 个输入基因）。"
            "请确认基因 ID 类型/物种/基因集版本是否一致；零重叠基因集不能作为富集结果解读。"
        )
    elif zero_sets:
        result["severity"] = "WARNING"
        result["message"] = (
            "zero-overlap gene-set mismatch: 以下基因集与输入基因无重叠，已报告且不会视为富集："
            + ", ".join(sorted(zero_sets))
        )
    return result


def gene_sets_input_key(contract: Any) -> str | None:
    for key in ("gene_sets", "gmt", "gene_set"):
        if key in getattr(contract, "inputs", {}):
            return key
    return None


def target_input_key(contract: Any) -> str | None:
    inputs = getattr(contract, "inputs", {})
    for key in ("de_result", "ranked_genes", "ranked_gene_list", "gene_list"):
        if key in inputs:
            return key
    return None


def gene_set_preflight_issues(
    contract: Any, inputs: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Return (blockers, warnings) for gene-set overlap on enrichment/GSEA."""
    name = getattr(contract, "name", "")
    if name not in ("enrichment_analysis", "gsea_prerank"):
        return [], []
    gs_key = gene_sets_input_key(contract)
    if not gs_key or gs_key not in inputs:
        return [], []
    gs_path = inputs.get(gs_key)
    try:
        if not gs_path or not Path(str(gs_path)).is_file():
            return [], []
    except OSError:
        return [], []
    target_path = None
    for key in ("de_result", "ranked_genes", "ranked_gene_list", "gene_list", *tuple(getattr(contract, "inputs", {}).keys())):
        val = inputs.get(key)
        if val and Path(str(val)).is_file():
            target_path = val
            break
    if target_path is None:
        return [], []
    qc = validate_gene_set_overlap(gs_path, target_path=target_path)
    blockers: list[str] = []
    warnings: list[str] = []
    if qc.get("severity") == "BLOCKER":
        blockers.append(f"[zero_overlap_gene_sets] {qc.get('message')}")
    elif qc.get("severity") == "WARNING":
        warnings.append(f"[zero_overlap_gene_sets] {qc.get('message')}")
    return blockers, warnings
