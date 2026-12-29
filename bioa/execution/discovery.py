"""Local data discovery within a project's authorized data root.

Files are only scanned when ``project.data_root`` exists and is inside the
project's conversationally confirmed ``data_root`` (plus legacy allow-list
entries when provided).
Discovered files are registered in ``project_files`` and offered to the agent
as context so it can resolve natural-language references like
"use the counts and group files in my project folder".
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bioa.db.models import Project, ProjectFile
from bioa.execution.adapters import open_text
from bioa.execution.paths import path_is_allowed
from bioa.execution.workspace import RESULTS_MARKER
from bioa.skills.contract import SkillContract

_TABULAR_SUFFIXES = {".csv", ".tsv", ".txt"}
_COMPRESSED_TABULAR_SUFFIXES = {".csv.gz", ".tsv.gz", ".txt.gz"}
_MAX_FILES = 200
_MAX_DEPTH = 3


_GROUP_LIKE_COLUMNS = (
    "group", "condition", "treatment", "class", "status", "type",
    "分组", "组别", "处理", "类别", "条件",
)
_GENE_ID_COLUMNS = (
    "gene", "genes", "gene_id", "geneid", "feature", "feature_id", "id", "symbol",
    "gene_symbol", "id_ref", "ensembl", "ensembl_gene_id", "ensembl_id", "probe_id",
    "基因", "基因id", "基因名", "基因编号",
)
# Columns that identify differential-expression / transformed result tables.
# Such tables must never be auto-matched as raw counts inputs just because
# their first column is a gene identifier.
_DE_RESULT_COLUMNS = {
    "logfc", "log2foldchange", "log2_fold_change", "log2_foldchange",
    "pvalue", "p_value", "padj", "p_adj", "fdr", "qvalue", "q_value",
    "statistic", "stat", "wald_stat", "waldstat",
}
_NON_COUNT_OUTPUT_COLUMNS = {"converted_id", "mapping_status", "direction"}
_DERIVED_INPUT_TOKENS = (
    "converted", "de_result", "top_genes", "volcano", "gsea", "fgsea",
    "sex_by_group", "qc_metrics", "characteristics_fields", "normalized",
    "vst_", "filtered", "batch_corrected", "logcpm",
)


def _schema_role(columns: list[str]) -> str | None:
    """Infer a file's role from its header schema (independent of filename)."""
    cols = [c.strip().lower() for c in columns if c and c.strip()]
    if not cols:
        return None
    col_set = set(cols)
    if ("sample" in col_set or "样本" in col_set) and any(
        c in col_set for c in _GROUP_LIKE_COLUMNS
    ):
        return "group"
    if len(cols) == 1 and cols[0] in _GENE_ID_COLUMNS:
        return "gene_list"
    if len(cols) >= 3 and cols[0] in _GENE_ID_COLUMNS:
        if any(c in _DE_RESULT_COLUMNS for c in cols[1:]):
            return "de_result"
        if any(c in _NON_COUNT_OUTPUT_COLUMNS for c in cols[1:]):
            return None
        return "counts"
    return None


def _guess_role(name: str, suffix: str, columns: list[str] | None = None) -> str:
    lower = name.lower()
    if suffix == ".gmt" or lower.endswith(".gmt.gz"):
        return "gene_sets"
    if "series_matrix" in lower or "series matrix" in lower:
        return "series_matrix"
    if any(token in lower for token in ("de_result", "de_result.csv", "_de.", "deg", "diff")):
        return "de_result"
    stem = Path(lower).stem
    if (
        any(token in lower for token in ("gene_list", "genelist", "gene-list", "gene_names", "gene_symbols"))
        or stem in {"gene", "genes", "genelist", "gene_list"}
    ):
        return "gene_list"
    schema_role = _schema_role(columns or [])
    if schema_role is not None:
        return schema_role
    if any(token in lower for token in ("group", "sample", "design", "meta", "pheno")):
        return "group"
    if any(token in lower for token in ("count", "expr", "matrix", "tpm", "fpkm", "cpm")):
        return "counts"
    return "input"


def _effective_suffix(name: str) -> str:
    lower = name.lower()
    for suffix in _COMPRESSED_TABULAR_SUFFIXES:
        if lower.endswith(suffix):
            return suffix
    return Path(lower).suffix


def _read_header(path: Path) -> list[str]:
    try:
        with open_text(path) as fh:
            line = fh.readline().strip()
    except OSError:
        return []
    if not line:
        return []
    # Strip any remaining BOM byte (e.g. for unusual encodings).
    line = line.lstrip("\ufeff")
    if "\t" in line:
        sep = "\t"
    elif ";" in line and "," not in line:
        sep = ";"
    else:
        sep = ","
    parts = line.split(sep)
    return [p.strip().strip('"') for p in parts[:50] if p.strip()]


def describe_file(
    path: str | Path,
    *,
    rel_path: str | None = None,
    name: str | None = None,
) -> dict[str, Any] | None:
    """Describe a single tabular data file as a discovery entry.

    Returns ``None`` for unsupported/binary files.  Used to make project
    artifacts (e.g. downloaded GEO supplementary counts and series matrices)
    visible to input matching without requiring a data directory.
    """
    p = Path(path)
    if not p.is_file():
        return None
    suffix = _effective_suffix(p.name)
    allowed = _TABULAR_SUFFIXES | _COMPRESSED_TABULAR_SUFFIXES | {".gmt", ".rds", ".h5ad", ".xlsx"}
    if suffix not in allowed or suffix not in (
        _TABULAR_SUFFIXES | _COMPRESSED_TABULAR_SUFFIXES
    ):
        return None
    try:
        size = p.stat().st_size
    except OSError:
        return None
    header = _read_header(p)
    display_name = name or p.name
    return {
        "path": str(p.resolve()),
        "rel_path": rel_path or display_name,
        "name": p.name,
        "suffix": suffix,
        "size_bytes": size,
        "role": _guess_role(p.name, suffix, header),
        "columns": header,
        "file_format": suffix.lstrip("."),
    }


def _hash_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def scan_project_files(
    project: Project, allowed_roots: list[str]
) -> list[dict[str, Any]]:
    data_root = project.data_root
    if not data_root:
        return []
    root = Path(data_root).resolve()
    if not root.is_dir() or not path_is_allowed(root, allowed_roots):
        return []

    def _scan(*, include_results: bool) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack and len(found) < _MAX_FILES:
            directory, depth = stack.pop()
            try:
                children = sorted(directory.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for child in children:
                if len(found) >= _MAX_FILES:
                    break
                if child.name.startswith("."):
                    continue
                try:
                    is_dir = child.is_dir()
                except OSError:
                    continue
                if is_dir:
                    try:
                        has_marker = (child / RESULTS_MARKER).exists()
                    except OSError:
                        has_marker = False
                    is_results = child.name.lower() == "bioa_results" or has_marker
                    if is_results and not include_results:
                        # Prefer raw inputs; BioA outputs are only used as a
                        # fallback when the folder contains nothing else.
                        continue
                    if depth < _MAX_DEPTH:
                        stack.append((child, depth + 1))
                    continue
                try:
                    is_file = child.is_file()
                except OSError:
                    continue
                if not is_file:
                    continue
                suffix = _effective_suffix(child.name)
                allowed = (
                    _TABULAR_SUFFIXES
                    | _COMPRESSED_TABULAR_SUFFIXES
                    | {".gmt", ".rds", ".h5ad", ".xlsx"}
                )
                if suffix not in allowed:
                    continue
                try:
                    rel = child.relative_to(root).as_posix()
                    size_bytes = child.stat().st_size
                except OSError:
                    continue
                header = (
                    _read_header(child)
                    if suffix in _TABULAR_SUFFIXES | _COMPRESSED_TABULAR_SUFFIXES
                    else []
                )
                found.append(
                    {
                        "path": str(child.resolve()),
                        "rel_path": rel,
                        "name": child.name,
                        "suffix": suffix,
                        "size_bytes": size_bytes,
                        "role": _guess_role(child.name, suffix, header),
                        "columns": header,
                        "file_format": suffix.lstrip("."),
                    }
                )
        return found

    files = _scan(include_results=False)
    if files:
        return files
    # A folder that only holds an existing BioA_results tree (e.g. the user
    # says "文件就在当前文件夹下" with results in ./BioA_results) should still
    # expose those files so they can be inspected or used for follow-up work.
    return _scan(include_results=True)


def discover_project_files(
    db: Session, project: Project, allowed_roots: list[str]
) -> list[dict[str, Any]]:
    """Scan and persist discovered files (idempotent by path)."""
    files = scan_project_files(project, allowed_roots)
    existing = {
        row.path: row
        for row in db.execute(
            select(ProjectFile).where(ProjectFile.project_id == project.id)
        ).scalars()
    }
    for item in files:
        row = existing.get(item["path"])
        if row is None:
            row = ProjectFile(
                project_id=project.id,
                path=item["path"],
                rel_path=item["rel_path"],
                size_bytes=item["size_bytes"],
                sha256=_hash_file(Path(item["path"])),
                file_format=item["file_format"],
                role=item["role"],
                read_only=True,
            )
            db.add(row)
            existing[item["path"]] = row
        else:
            row.rel_path = item["rel_path"]
            row.size_bytes = item["size_bytes"]
            row.role = item["role"]
    db.flush()
    return files


def _hints_for_input(contract: SkillContract, key: str) -> tuple[str, ...]:
    if key == "group":
        return ("group", "sample", "design", "meta", "pheno")
    if key == "counts":
        return ("count", "expr", "matrix", "tpm", "fpkm", "cpm")
    if key == "de_result":
        return ("de_result", "diff", "deg", "_de", "result")
    if key == "gene_list":
        return (
            "gene_list", "genelist", "gene-list", "gene_names", "gene_symbols",
            "genes", "symbols", "基因列表",
        )
    if key == "gene_sets":
        return ("pathway", "geneset", "gene_set", "hallmark", "go")
    if key == "series_matrix":
        return ("series_matrix", "series matrix", "gse", "geo")
    if key == "annotation":
        return ("annotation", "subtype", "group", "sample", "meta", "pheno")
    if key == "source":
        return (
            "expression", "expr", "tcga", "gtex", "xena", "matrix",
            "counts", "count", "tpm", "fpkm", "cpm",
        )
    return (key.lower(),)


def match_inputs_from_files(
    contract: SkillContract, files: list[dict[str, Any]], *, key: str | None = None
) -> dict[str, str]:
    """Greedy deterministic input->file matching from discovered files."""
    remaining = list(files)
    matched: dict[str, str] = {}
    for input_key in contract.inputs:
        if key is not None and input_key != key:
            continue
        hints = _hints_for_input(contract, input_key)
        best = None
        best_score = -1
        for item in remaining:
            name = item["name"].lower()
            rel = item["rel_path"].lower()
            if input_key == "counts" and (
                item.get("role") == "series_matrix"
                or "series_matrix" in name
                or "series matrix" in name
            ):
                # GEO series matrices contain sample metadata (and possibly an
                # expression table) but are not gene x sample count matrices.
                continue
            if input_key == "annotation" and not any(
                tok in name for tok in ("annot", "subtype", "clinical")
            ):
                continue
            score = 0
            if item["role"] == input_key:
                score += 5
            for idx, hint in enumerate(hints):
                if hint in name:
                    score += 3 - min(idx, 2)
                elif hint in rel:
                    score += max(1, 2 - min(idx, 1))
            if input_key == "group" and name.endswith((".gmt",)):
                score -= 10
            if input_key in ("counts", "group") and any(
                tok in name or tok in rel for tok in _DERIVED_INPUT_TOKENS
            ):
                # Derived/result tables (converted IDs, normalized matrices,
                # QC summaries, ...) are poor default inputs for a fresh
                # analysis when raw inputs may also exist.
                score -= 8
            if input_key == "gene_sets" and item["suffix"] == ".gmt":
                score += 6
            if input_key == "counts" and item["columns"] and len(item["columns"]) >= 2:
                score += 1
            if input_key == "source":
                if item["role"] in ("counts", "input"):
                    score += 4
                if item["columns"] and len(item["columns"]) >= 2:
                    score += 1
                if item["suffix"] in {".csv", ".tsv", ".txt", ".csv.gz", ".tsv.gz", ".txt.gz"}:
                    score += 1
            if input_key == "group" and item["columns"]:
                schema = _schema_role(item["columns"])
                if schema == "group":
                    score += 6
            if input_key == "counts" and item["columns"]:
                schema = _schema_role(item["columns"])
                if schema == "counts":
                    score += 5
            if input_key == "de_result" and item["columns"]:
                cols = {c.lower() for c in item["columns"]}
                if {"gene", "logfc", "padj"} <= cols:
                    score += 6
            if input_key == "gene_list":
                cols = [c.strip().lower() for c in (item["columns"] or []) if c and c.strip()]
                if len(cols) == 1 and cols[0] in _GENE_ID_COLUMNS:
                    score += 8
                elif len(cols) > 1:
                    # Multi-column tables are not the single-column gene_list input.
                    score -= 4
                if item.get("role") == "de_result":
                    score -= 10
                if item["suffix"] == ".gmt":
                    score -= 10
            if input_key == "series_matrix" and "series_matrix" in name:
                score += 6
            if input_key == "series_matrix" and item["role"] == "series_matrix":
                score += 5
            if score > best_score and score > 0:
                best_score = score
                best = item
        if best is not None:
            matched[input_key] = best["path"]
            remaining = [item for item in remaining if item is not best]
    return matched


def find_mentioned_file(
    files: list[dict[str, Any]], token: str
) -> dict[str, Any] | None:
    """Find a discovered file by basename/relative-path suffix match."""
    token = token.strip().strip("'\".,;:，。；：")
    if not token:
        return None
    name = Path(token).name.lower()
    for item in files:
        if item["name"].lower() == name:
            return item
    for item in files:
        if item["rel_path"].lower().endswith(name):
            return item
    return None
