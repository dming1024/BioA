"""Deterministic pre-flight inspection of skill inputs.

Every skill input may declare a machine-readable ``format`` (for example
``format: profile:counts_matrix``) in ``skill.md``.  Before a skill is
executed, declared file inputs are profiled against that target schema.  The
profiler is deterministic and never calls an LLM: it reports observed structure
and either ``ok``, an actionable ``adaptable`` plan (see ``adapters.py``), or a
``blocked`` diagnosis for the user.
"""

from __future__ import annotations

import csv
import gzip
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from bioa.execution.adapters import (
    AdapterError,
    detect_delimiter,
    detect_text_encoding,
    execute_adaptation,
    open_text,
    read_first_column_values,
    read_table,
    read_table_sample,
)
from bioa.data.column_mapping import apply_column_mapping
from bioa.data.group_table import (
    choose_group_column,
    detect_sample_group_columns,
)
from bioa.data.selection import (
    SAMPLE_SELECTION_SCHEMA,
    selection_display_parts,
)
from bioa.data.remediation import format_blocked_question, remediation_advice
from bioa.skills.contract import InputSpec, SkillContract

_NA_TOKENS = {"", "na", "nan", "null", "none", "n/a", "nat", "inf", "-inf", "+inf"}

_GENE_HEADER_NAMES = {
    "gene", "genes", "geneid", "genesymbol", "symbol", "feature", "featureid",
    "id", "ensembl", "ensemblid", "probe", "probeid", "transcript",
}
_SAMPLE_HEADER_NAMES = {"", "sample", "samples", "sampleid", "samplename", "sample_name"}
_SAMPLE_COL_ALIASES = {
    "sample", "sampleid", "samplename", "samplenumber", "id", "name", "gsm",
    "run", "runaccession", "样本", "样本id", "样本名", "样本编号",
    "samplebarcode", "bcrpatientbarcode", "bcrpatbarcode", "submitterid",
    "caseid", "patient", "patientid", "barcode", "aliquot", "tcgasampleid",
    "tcgasamplebarcode", "entityid", "title",
}
_GROUP_COL_ALIASES = {
    "group", "condition", "treatment", "class", "status", "type", "label",
    "phenotype", "groupname", "分组", "组别", "处理", "类别", "条件",
    "sampletype", "tissue", "cohort", "arm", "category", "subtype",
    "diseasetype", "stage", "grade", "grouping",
}
# Columns commonly found next to the gene-id column in public expression
# matrices (TCGA/GDC/GTEx/Xena exports).  They are annotation, not samples.
_ANNOTATION_HEADER_NAMES = {
    "genename", "genetype", "genebiotype", "geneannotation", "description",
    "entrezgeneid", "entrezid", "entrez", "symbol", "genesymbol",
    "hgncsymbol", "ensemblgeneid", "ensemblid", "chromosome", "chr",
    "start", "end", "strand", "length", "refseq", "transcriptid",
    "proteinid", "uniprotswissprot", "uniprot", "cytoband", "biotype",
}
_TCGA_SAMPLE_RE = re.compile(
    r"^TCGA-[A-Za-z0-9]{2}-[A-Za-z0-9]{4}(?:-[A-Za-z0-9]{2,4}){0,2}$", re.IGNORECASE
)
_SAMPLE_ID_RE = re.compile(
    r"^(?:GSM\d+|(?:SR|ER|DR)[RXS]?\d+|S(?:RX|RR|RS)\d+|SAM[A-Z]?\d+"
    r"|sample[_-]?\d+|S\d+|case[_-]?\d+"
    r"|[A-Za-z]{1,4}[-_.]\d+[A-Za-z]?)$",
    re.IGNORECASE,
)
_ENSEMBL_ID_RE = re.compile(r"^ENS[A-Z]*G\d{6,}(?:\.\d+)?$", re.IGNORECASE)
_PROBE_ID_RE = re.compile(
    r"^(?:\d+_[a-z]{2}_at|ILMN_\d+|A_\d+_P\d+|Affy_\w+|\d+_s_at)$",
    re.IGNORECASE,
)
_DE_ALIASES: dict[str, set[str]] = {
    "gene": {
        "gene", "genes", "geneid", "genesymbol", "symbol", "feature",
        "featureid", "id", "ensembl", "ensemblid", "probe",
    },
    "logFC": {
        "logfc", "log2fc", "log2foldchange", "log2fold", "logfoldchange",
        "logfold", "logfcchange", "lfc", "log2foldchangeaverage",
    },
    "pvalue": {"pvalue", "pval", "pvalues", "p", "praw", "pvalue_raw", "rawp"},
    "padj": {
        "padj", "padjust", "pvalueadj", "pvalueadjusted", "adjp", "adjpval",
        "adjpvalue", "adjustedpvalue", "fdr", "qvalue", "qval", "q", "bh",
        "padjbh", "fdrbh",
    },
}
_DE_CANONICAL_ORDER = ("gene", "logFC", "pvalue", "padj")
_TRUTHY = {"1", "true", "yes", "y", "x", "t", "+", "present", "pos", "case"}


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def _is_number(text: str) -> bool:
    text = (text or "").strip()
    if text.lower() in _NA_TOKENS:
        return True
    try:
        value = float(text)
        return value == value  # not NaN
    except ValueError:
        return False


def _is_blank(text: str) -> bool:
    return (text or "").strip().lower() in _NA_TOKENS


def resolve_profile(spec: InputSpec) -> str | None:
    fmt = spec.format
    if not fmt:
        return None
    fmt = fmt.strip()
    if fmt.startswith("profile:"):
        return fmt.split(":", 1)[1].strip() or None
    return fmt


def _issue(code: str, severity: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "severity": severity, "message": message}
    item.update(extra)
    return item


def _result(
    *,
    profile: str,
    path: str | Path,
    observed: dict[str, Any],
    issues: list[dict[str, Any]],
    plan: list[dict[str, Any]] | None = None,
    sample_names: list[str] | None = None,
) -> dict[str, Any]:
    plan = plan or []
    has_block = any(i["severity"] == "block" for i in issues)
    has_adapt = any(i["severity"] == "adapt" for i in issues) or bool(plan)
    status = "blocked" if has_block else ("adaptable" if has_adapt else "ok")
    return {
        "profile": profile,
        "path": str(path),
        "status": status,
        "observed": observed,
        "sample_names": sample_names,
        "issues": issues,
        "plan": plan,
    }


def _sample_names_from_counts_observed(observed: dict[str, Any]) -> list[str]:
    return list(observed.get("sample_names") or [])


def _looks_like_series_matrix(path: str | Path) -> bool:
    """Detect GEO series_matrix text (metadata lines starting with !Series_/!Sample_)."""
    p = Path(path)
    try:
        with open_text(p) as fh:
            for _ in range(5):
                line = fh.readline()
                if not line:
                    break
                if line.startswith(("!Series_", "!Sample_")):
                    return True
    except OSError:
        return False
    return False


def _is_missing_gene_id(value: str) -> bool:
    return (value or "").strip().lower() in _NA_TOKENS


def _numeric_scan(rows: list[list[str]], start_col: int) -> tuple[int, list[str]]:
    bad: list[str] = []
    missing = 0
    total = 0
    for row in rows:
        for cell in row[start_col:]:
            total += 1
            if _is_blank(cell):
                missing += 1
                continue
            if not _is_number(cell):
                if len(bad) < 5:
                    bad.append(cell)
    return missing, bad


# --- profile: counts_matrix --------------------------------------------------


def _looks_like_sample_id(value: str) -> bool:
    text = (value or "").strip()
    if not text:
        return False
    if _TCGA_SAMPLE_RE.match(text):
        return True
    return bool(_SAMPLE_ID_RE.match(text))


def _looks_like_strong_feature_id(value: str) -> bool:
    text = (value or "").strip()
    return bool(_ENSEMBL_ID_RE.match(text) or _PROBE_ID_RE.match(text))


def _looks_like_gene_id(value: str) -> bool:
    text = (value or "").strip()
    if not text or _is_number(text):
        return False
    if _looks_like_strong_feature_id(text):
        return True
    if _looks_like_sample_id(text):
        return False
    return bool(re.match(r"^[A-Za-z][A-Za-z0-9_.-]*$", text))


def _looks_transposed(header: list[str], rows: list[list[str]]) -> bool:
    """Infer gene-row orientation without assuming the first header name.

    Public matrices sometimes label the first column ``sample`` while its rows
    are actually genes (e.g. UCSC Xena exports).  Strong sample-ID patterns in
    the column headers (TCGA/GSM/Run) therefore take precedence over the header
    label heuristic.  Likewise, a blank corner cell is common in *standard*
    gene × sample tables (e.g. GEO supplementary counts with
    ``\\tST-1\\tST-10...``), so feature-like IDs in the first column must win
    over the blank header label.
    """
    first = _norm(header[0]) if header else ""
    header_ids = [c.strip() for c in header[1:]]
    row_ids = [r[0].strip() if r else "" for r in rows]
    header_sample_hits = sum(_looks_like_sample_id(c) for c in header_ids)
    row_sample_hits = sum(_looks_like_sample_id(c) for c in row_ids)
    if header_sample_hits >= 2 and header_sample_hits >= row_sample_hits:
        return False
    if row_sample_hits >= 2 and row_sample_hits > header_sample_hits:
        return True
    # Unambiguous Ensembl/probe IDs settle orientation even when sample labels
    # are generic (e.g. A1/B1) and would otherwise look symbol-like.
    header_strong = sum(_looks_like_strong_feature_id(c) for c in header_ids)
    row_strong = sum(_looks_like_strong_feature_id(c) for c in row_ids)
    if header_ids and header_strong >= max(2, int(0.6 * len(header_ids))) and row_strong <= int(
        0.2 * max(1, len(row_ids))
    ):
        return True
    if row_ids and row_strong >= max(2, int(0.6 * len(row_ids))) and header_strong <= int(
        0.2 * max(1, len(header_ids))
    ):
        return False
    # Feature-ID evidence: Ensembl/probe IDs or gene-symbol-like row labels.
    header_gene_hits = sum(_looks_like_gene_id(c) for c in header_ids)
    row_gene_hits = sum(_looks_like_gene_id(c) for c in row_ids)
    if (
        header_ids
        and len(header_ids) >= 2
        and header_gene_hits >= max(2, int(0.6 * len(header_ids)))
        and row_gene_hits <= int(0.4 * max(1, len(row_ids)))
    ):
        return True
    if (
        row_ids
        and row_gene_hits >= max(1, int(0.6 * len(row_ids)))
        and header_gene_hits <= int(0.4 * max(1, len(header_ids)))
    ):
        return False
    if first in {"", "sample", "samples", "sampleid", "samplename"}:
        # Blank corner cells and "sample" headers are ambiguous; fall back to
        # shape when the IDs did not settle orientation.
        if len(header) - 1 > 50 and len(rows) <= 50:
            return True
        if len(rows) > max(50, len(header) - 1):
            return False
        return True
    if first in {_norm(x) for x in _GENE_HEADER_NAMES}:
        return False
    if len(header) - 1 > 50 and len(rows) <= 50:
        return True
    return False


def _overlap(a: list[str], b: list[str]) -> int:
    return len({_norm(x) for x in a if x and x.strip()} & {_norm(x) for x in b if x and x.strip()})


def _scan_missing_cells(
    path: str | Path,
    header: list[str],
    sample_indices: list[int] | None = None,
) -> tuple[int, list[str]]:
    """Stream a delimited table and count blank/NA expression cells.

    ``sample_indices`` selects sample columns for standard gene×sample
    matrices.  When ``None``, every column after the first is scanned (used
    for transposed matrices where rows are samples and columns are genes).
    """
    p = Path(path)
    missing = 0
    examples: list[str] = []
    try:
        if p.suffix.lower() in (".xlsx", ".xlsm"):
            header_x, rows_x = read_table(p)
            for row_no, row in enumerate(rows_x, start=1):
                if not row or all(not c.strip() for c in row):
                    continue
                if sample_indices is None:
                    sample = row[0].strip() if row else f"row{row_no}"
                    for j in range(1, len(header_x)):
                        cell = row[j] if j < len(row) else ""
                        if _is_blank(cell):
                            missing += 1
                            if len(examples) < 5:
                                examples.append(f"{sample}@{header_x[j]}")
                else:
                    gene = row[0].strip() if row else f"row{row_no}"
                    for j in sample_indices:
                        cell = row[j] if j < len(row) else ""
                        if _is_blank(cell):
                            missing += 1
                            if len(examples) < 5:
                                label = (
                                    header_x[j]
                                    if j < len(header_x)
                                    else str(j)
                                )
                                examples.append(f"{gene}@{label}")
            return missing, examples
        with open_text(p) as fh:
            first_line = ""
            for line in fh:
                if line.strip():
                    first_line = line
                    break
            if not first_line:
                return 0, []
            delimiter = detect_delimiter(first_line)
            reader = csv.reader(fh, delimiter=delimiter)
            row_no = 0
            for row in reader:
                if not row or all(not c.strip() for c in row):
                    continue
                row_no += 1
                if sample_indices is None:
                    sample = row[0].strip() if row else f"row{row_no}"
                    for j in range(1, len(header)):
                        cell = row[j] if j < len(row) else ""
                        if _is_blank(cell):
                            missing += 1
                            if len(examples) < 5:
                                examples.append(f"{sample}@{header[j]}")
                else:
                    gene = row[0].strip() if row else f"row{row_no}"
                    for j in sample_indices:
                        cell = row[j] if j < len(row) else ""
                        if _is_blank(cell):
                            missing += 1
                            if len(examples) < 5:
                                label = header[j] if j < len(header) else str(j)
                                examples.append(f"{gene}@{label}")
    except OSError:
        return 0, []
    return missing, examples


def _candidate_value_counts(values: list[str]) -> dict[str, int] | None:
    """Return value counts if a column looks like a categorical grouping field."""
    vals = [v.strip() for v in values if v and v.strip()]
    if not vals:
        return None
    counts = Counter(vals)
    if len(counts) < 2:
        return None
    # Too many distinct values relative to sample count => sample/patient ID-like.
    if len(counts) > 20 or (len(counts) >= len(vals) - 1 and len(vals) > 3):
        return None
    # Continuous numeric columns (e.g. age/expression) are poor grouping choices.
    numeric = sum(1 for v in vals if _is_number(v))
    if numeric == len(vals) and len(counts) > 5:
        return None
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return {k: int(v) for k, v in ordered}


def describe_group_candidates(
    metadata_path: str | Path,
    *,
    max_rows: int = 100000,
    max_fields: int = 8,
) -> list[dict[str, Any]]:
    """List grouping columns/fields available in a colData-like sample table.

    Supports direct columns (condition/sex/stage/...) and ``key: value`` cells
    (GEO characteristics exports).  Excludes the sample-ID column, constant
    columns, ID-like columns with too many levels and continuous numeric
    columns.  Group-like alias columns (group/condition/treatment/...) are
    ordered first; each entry carries its value counts.
    """
    try:
        header, rows, _ = read_table_sample(metadata_path, max_rows=max_rows)
    except (OSError, AdapterError):
        return []
    if not header or not rows:
        return []
    sample_idx = _find_alias_col(header, _SAMPLE_COL_ALIASES)
    if sample_idx is None:
        sample_idx = 0
    ordered: list[tuple[int, int, dict[str, Any]]] = []
    seen: set[str] = set()
    order_idx = 0
    for j, raw_name in enumerate(header):
        if j == sample_idx:
            continue
        name = (raw_name or "").strip()
        if not name:
            continue
        values = [
            (row[j].strip() if j < len(row) else "") for row in rows
        ]
        nonempty = [v for v in values if v]
        if not nonempty:
            continue
        colon_vals = [v for v in nonempty if ":" in v]
        if len(colon_vals) >= max(1, len(nonempty) // 2):
            keys: list[str] = []
            for cell in colon_vals:
                key = cell.split(":", 1)[0].strip()
                if key and key not in keys:
                    keys.append(key)
            if keys and len(keys) <= 8:
                for key in keys:
                    extracted = [
                        cell.split(":", 1)[1].strip()
                        if ":" in cell and cell.split(":", 1)[0].strip() == key
                        else ""
                        for cell in values
                    ]
                    counts = _candidate_value_counts(extracted)
                    if counts is None:
                        continue
                    norm_key = _norm(key)
                    if norm_key in seen:
                        continue
                    seen.add(norm_key)
                    ordered.append((
                        0 if norm_key in {_norm(a) for a in _GROUP_COL_ALIASES} else 1,
                        order_idx,
                        {
                            "field": key,
                            "column": name,
                            "n_distinct": len(counts),
                            "n_samples": sum(counts.values()),
                            "n_missing": len(rows) - sum(counts.values()),
                            "values": counts,
                            "is_group_like": norm_key in {
                                _norm(a) for a in _GROUP_COL_ALIASES
                            },
                        },
                    ))
                    order_idx += 1
                continue
        counts = _candidate_value_counts(values)
        if counts is None:
            continue
        norm_name = _norm(name)
        if norm_name in seen:
            continue
        seen.add(norm_name)
        ordered.append((
            0 if norm_name in {_norm(a) for a in _GROUP_COL_ALIASES} else 1,
            order_idx,
            {
                "field": name,
                "column": name,
                "n_distinct": len(counts),
                "n_samples": sum(counts.values()),
                "n_missing": len(rows) - sum(counts.values()),
                "values": counts,
                "is_group_like": norm_name in {
                    _norm(a) for a in _GROUP_COL_ALIASES
                },
            },
        ))
        order_idx += 1
    ordered.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ordered[:max_fields]]


def describe_group_values(
    group_path: str | Path, *, max_rows: int = 100000
) -> dict[str, int]:
    """Return {group_label: n_samples} for a sample/group table, or {}."""
    try:
        header, rows, _ = read_table_sample(group_path, max_rows=max_rows)
    except (OSError, AdapterError):
        return {}
    if not header:
        return {}
    group_idx = _find_alias_col(header, _GROUP_COL_ALIASES)
    if group_idx is None:
        if len(header) == 2:
            group_idx = 1
        else:
            return {}
    counts: Counter[str] = Counter()
    for row in rows:
        if group_idx < len(row):
            value = row[group_idx].strip()
            if value:
                counts[value] += 1
    return dict(counts)


def _non_utf8_encoding_issue(path: str | Path) -> dict[str, Any] | None:
    if Path(path).suffix.lower() in (".xlsx", ".xlsm", ".xls"):
        return None
    try:
        encoding = detect_text_encoding(path)
    except OSError:
        return None
    if encoding.lower() in ("utf-8", "utf-8-sig"):
        return None
    return _issue(
        "non_utf8_encoding",
        "adapt",
        f"检测到文件编码为 {encoding}（非 UTF-8），将自动转码为 UTF-8 副本后再分析。",
        encoding=encoding,
    )


def profile_counts_matrix(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    if _looks_like_series_matrix(path):
        return _result(
            profile="counts_matrix", path=path, observed={},
            issues=[_issue(
                "series_matrix_not_counts", "block",
                "这是 GEO series_matrix 文件（包含 !Sample_* 元数据），不是 gene × sample "
                "表达矩阵；请先用 geo_series_matrix_extract 拆分，或改用补充 counts 文件。",
            )],
        )
    try:
        header, rows, _sampled = read_table_sample(path, max_rows=200)
    except (OSError, AdapterError, ValueError) as exc:
        return _result(
            profile="counts_matrix", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not header or len(header) < 2:
        return _result(
            profile="counts_matrix", path=path,
            observed={"columns": header[:20], "n_rows": len(rows)},
            issues=[_issue(
                "too_few_columns", "block",
                "counts 矩阵至少需要 gene 列和 1 个样本列。",
            )],
        )

    first = _norm(header[0])
    header_samples = [c.strip() for c in header[1:]]
    col_ids = [r[0].strip() if r else "" for r in rows]
    transposed = False
    if sample_hints:
        hs = _overlap(header_samples, sample_hints)
        cs = _overlap(col_ids, sample_hints)
        if cs >= 2 and cs > hs:
            transposed = True
        elif hs >= 2:
            transposed = False
        else:
            transposed = _looks_transposed(header, rows)
    else:
        transposed = _looks_transposed(header, rows)

    if not rows:
        return _result(
            profile="counts_matrix", path=path,
            observed={"columns": header[:20], "n_rows": 0},
            issues=[_issue("no_rows", "block", "counts 矩阵没有数据行。")],
        )

    issues: list[dict[str, Any]] = []
    plan: list[dict[str, Any]] = []
    encoding_issue = _non_utf8_encoding_issue(path)
    if encoding_issue is not None:
        issues.append(encoding_issue)
        plan.append({"op": "transcode_text", "params": {}})

    if transposed:
        missing, bad = _numeric_scan(rows, start_col=1)
        if bad:
            issues.append(_issue(
                "non_numeric_values", "block",
                f"counts 矩阵包含非数值内容（示例：{bad}），无法自动换算。",
                examples=bad,
            ))
        full_missing, missing_examples = _scan_missing_cells(path, header, None)
        if full_missing:
            issues.append(_issue(
                "missing_expression_values", "block",
                f"counts 矩阵包含 {full_missing} 个空值/NA（示例：{missing_examples}），"
                "无法自动换算为数值。请补齐表达值或删除相应样本/基因后重试。",
                examples=missing_examples,
                n_missing=full_missing,
            ))
        sample_raw = [r[0] if r else "" for r in rows]
        if _sampled:
            # Rows are samples in a transposed matrix; make sure the full
            # sample list is known even when profiling sampled only a prefix.
            full_first_col = read_first_column_values(path)
            if full_first_col:
                sample_raw = full_first_col
        gene_ids = [c.strip() for c in header[1:]]
        observed = {
            "kind": "table",
            "orientation": "transposed",
            "gene_column": "gene",
            "columns": header[:20],
            "n_rows": len(rows),
            "n_cols": len(header),
            "sample_names": sample_raw,
            "missing_cells": full_missing,
            "truncated": False,
        }
        plan.append({"op": "transpose_table", "params": {"gene_column_name": "gene"}})
        issues.append(_issue(
            "transposed_matrix", "adapt",
            "检测到矩阵为转置方向（行为样本、列为基因），可自动转置为 gene × sample。",
        ))
        # After transpose: rows = genes, first column "gene", sample columns = sample_raw.
        if any(not g for g in gene_ids):
            issues.append(_issue(
                "empty_gene_id", "block",
                "转置后存在空的基因列名，无法自动命名。",
            ))
        dup_genes = [g for g, c in Counter(gene_ids).items() if c > 1 and g]
        if dup_genes:
            issues.append(_issue(
                "duplicate_gene_ids", "block",
                f"存在重复基因 ID（示例：{dup_genes[:5]}），默认严格阻断；不得作为全局默认自动按行求和/平均。"
                "仅当提供可靠 gene_annotation（gene_id, feature_id, start, end）确认同一基因且 feature 互不重叠，"
                "并显式设置 duplicate_gene_policy=sum|mean 时才允许聚合；相同 gene_symbol 但不同 gene_id 必须保留独立记录。",
                duplicate_ids=dup_genes[:50],
                duplicate_count=sum(c - 1 for c in Counter(gene_ids).values() if c > 1),
            ))
        bad_samples = [s for s in sample_raw if not s]
        if bad_samples:
            issues.append(_issue(
                "empty_sample_id", "block", "存在空的样本名（转置后的第一列）。",
            ))
        dup_samples = [s for s, c in Counter(sample_raw).items() if c > 1 and s]
        if dup_samples:
            issues.append(_issue(
                "duplicate_sample_ids", "block",
                f"样本名重复：{dup_samples[:5]}，无法唯一对应分组。",
            ))
        return _result(
            profile="counts_matrix", path=path, observed=observed,
            issues=issues, plan=plan, sample_names=sample_raw,
        )

    # Separate expression sample columns from leading/embedded annotation
    # columns (gene_name, gene_type, description, Entrez ID, ...).  A column
    # is treated as annotation noise when its header is a known annotation
    # name or when every observed value in it is non-numeric.
    annotation_cols: list[str] = []
    sample_indices: list[int] = []
    for j in range(1, len(header)):
        col_name = header[j]
        norm_name = _norm(col_name)
        if norm_name in _ANNOTATION_HEADER_NAMES:
            annotation_cols.append(col_name)
            continue
        observed_cells = [r[j] for r in rows if j < len(r) and not _is_blank(r[j])]
        numeric_cells = sum(1 for cell in observed_cells if _is_number(cell))
        if observed_cells and numeric_cells == 0 and not _looks_like_sample_id(col_name):
            annotation_cols.append(col_name)
            continue
        if not _looks_like_sample_id(col_name) and observed_cells and numeric_cells < len(observed_cells) and numeric_cells <= len(observed_cells) // 10:
            # Mostly non-numeric text column (e.g. a free-text annotation).
            annotation_cols.append(col_name)
            continue
        sample_indices.append(j)

    sample_raw = [header[j] for j in sample_indices]
    if annotation_cols:
        issues.append(_issue(
            "annotation_columns", "adapt",
            f"检测到非表达注释列（{annotation_cols[:5]}），将只保留基因 ID 与数值表达列。",
            columns=annotation_cols[:20],
        ))
        plan.append({
            "op": "select_columns",
            "params": {"columns": [header[0]] + sample_raw},
        })

    if sample_indices:
        missing = 0
        bad: list[str] = []
        for row in rows:
            for j in sample_indices:
                cell = row[j] if j < len(row) else ""
                if _is_blank(cell):
                    missing += 1
                    continue
                if not _is_number(cell) and len(bad) < 5:
                    bad.append(cell)
    else:
        bad = []
    if bad:
        issues.append(_issue(
            "non_numeric_values", "block",
            f"counts 矩阵包含非数值内容（示例：{bad}），无法自动换算。",
            examples=bad,
        ))
    if sample_indices:
        full_missing, missing_examples = _scan_missing_cells(
            path, header, sample_indices
        )
        if full_missing:
            issues.append(_issue(
                "missing_expression_values", "block",
                f"counts 矩阵包含 {full_missing} 个空值/NA（示例：{missing_examples}），"
                "无法自动换算为数值。请补齐表达值或删除相应基因/样本后重试。",
                examples=missing_examples,
                n_missing=full_missing,
            ))
    else:
        full_missing = 0
    if not sample_raw:
        issues.append(_issue(
            "no_sample_columns", "block",
            "未找到数值表达样本列（除基因 ID 列外均为注释列或空列）。",
        ))

    # Scan the full first column (not just the 200-row sample) so duplicate /
    # missing gene IDs later in the file are detected and adapted too.
    full_ids = read_first_column_values(path, max_rows=1_000_000)
    gene_ids = full_ids if full_ids else col_ids
    observed = {
        "kind": "table",
        "orientation": "standard",
        "gene_column": header[0],
        "columns": header[:20],
        "annotation_columns": annotation_cols,
        "n_rows": len(gene_ids),
        "n_cols": len(header),
        "sample_names": sample_raw,
        "missing_cells": full_missing,
        "truncated": False,
    }
    missing_gene_rows = [
        idx for idx, gene in enumerate(gene_ids) if _is_missing_gene_id(gene)
    ]
    if missing_gene_rows:
        issues.append(_issue(
            "missing_gene_ids", "adapt",
            f"有 {len(missing_gene_rows)} 行基因 ID 为空或为 NA，可自动丢弃这些行。",
        ))
        plan.append({"op": "drop_blank_rows", "params": {"first_column": True}})
    if any(not s for s in sample_raw):
        issues.append(_issue(
            "empty_sample_name", "block", "存在空的样本列名（表头）。",
        ))
    dup_genes = [
        g for g, c in Counter(
            g for g in gene_ids if not _is_missing_gene_id(g)
        ).items() if c > 1
    ]
    if dup_genes:
        issues.append(_issue(
            "duplicate_gene_ids", "block",
            f"存在重复基因 ID（示例：{dup_genes[:5]}），默认严格阻断；不得作为全局默认自动按行求和/平均。"
            "仅当提供可靠 gene_annotation（gene_id, feature_id, start, end）确认同一基因且 feature 互不重叠，"
            "并显式设置 duplicate_gene_policy=sum|mean 时才允许聚合；相同 gene_symbol 但不同 gene_id 必须保留独立记录。",
            duplicate_ids=dup_genes[:50],
            duplicate_count=sum(c - 1 for c in Counter(gene_ids).values() if c > 1),
        ))
    dup_samples = [s for s, c in Counter(sample_raw).items() if c > 1 and s]
    if dup_samples:
        issues.append(_issue(
            "duplicate_sample_ids", "block",
            f"样本列名重复：{dup_samples[:5]}，无法唯一对应分组。",
        ))
    # Non-integer / negative values are not blocking: DE supports expression_type=other.
    return _result(
        profile="counts_matrix", path=path, observed=observed,
        issues=issues, plan=plan, sample_names=sample_raw,
    )


# --- profile: sample_group_table --------------------------------------------


def _find_alias_col(header: list[str], aliases: set[str]) -> int | None:
    normalized = [_norm(c) for c in header]
    normalized_aliases = {_norm(a) for a in aliases}
    for idx, name in enumerate(normalized):
        if name in normalized_aliases:
            return idx
    return None


def _parse_indicator(cell: str) -> bool:
    text = (cell or "").strip().lower()
    if not text or text in {"0", "false", "no", "n", "f", "-", "none", "na"}:
        return False
    if text in _TRUTHY:
        return True
    try:
        return float(text) != 0
    except ValueError:
        return False


def _profile_group_wide(
    header: list[str],
    rows: list[list[str]],
    path: str | Path,
    *,
    sample_hints: list[str] | None,
    sample_col_idx: int | None = None,
    group_col_idx: int | None = None,
) -> dict[str, Any] | None:
    """Detect a group-as-rows / samples-as-columns indicator matrix."""
    if (
        (sample_col_idx is not None and group_col_idx is not None)
        or len(header) < 3
    ):
        return None
    first_norm = _norm(header[0])
    sample_cols = header[1:]
    first_is_group = first_norm in {_norm(a) for a in _GROUP_COL_ALIASES}
    hinted = bool(sample_hints) and _overlap(sample_cols, sample_hints) >= 2
    binary_like = all(
        (not cell.strip()) or _parse_indicator(cell) or (cell.strip().lower() in {"0", "false", "no", "n", "-"})
        for row in rows[:50]
        for cell in row[1:]
    )
    if not ((first_is_group or hinted) and (binary_like or hinted)):
        return None
    # Validate at most one truthy group per sample column.
    ambiguous: list[str] = []
    for j, col in enumerate(sample_cols, start=1):
        hits = [row[0].strip() for row in rows if j < len(row) and _parse_indicator(row[j])]
        if len(hits) > 1:
            ambiguous.append(col)
    if ambiguous:
        return _result(
            profile="sample_group_table", path=path,
            observed={"kind": "table", "orientation": "wide_indicator", "columns": header[:20]},
            issues=[_issue(
                "ambiguous_group_assignment", "block",
                f"宽表分组矩阵中样本 {ambiguous[:5]} 对应多个分组，无法自动确定唯一分组。",
            )],
        )
    plan = [{
        "op": "melt_group_indicator",
        "params": {
            "sample_columns": sample_cols,
            "sample_column_name": "sample",
            "group_column_name": "group",
        },
    }]
    observed = {
        "kind": "table",
        "orientation": "wide_indicator",
        "columns": header[:20],
        "n_rows": len(rows),
        "n_cols": len(header),
        "sample_names": sample_cols,
        "sample_raw": sample_cols,
    }
    return _result(
        profile="sample_group_table", path=path, observed=observed,
        issues=[_issue(
            "wide_group_table", "adapt",
            "检测到宽表分组矩阵（行为分组、列为样本），可自动展开为 sample/group 长表。",
        )],
        plan=plan, sample_names=sample_cols,
    )


def profile_sample_group_table(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    if _looks_like_series_matrix(path):
        return _result(
            profile="sample_group_table", path=path, observed={},
            issues=[_issue(
                "series_matrix_not_group_table", "block",
                "这是 GEO series_matrix 文件（包含 !Sample_* 元数据和表达矩阵），"
                "不是 sample/group 两列分组表。请先用 geo_series_matrix_extract "
                "提取样本元数据并按组字段生成分组表，或提供 sample,group 两列表格。",
            )],
        )
    try:
        header, rows, _sampled = read_table_sample(path, max_rows=5000)
    except OSError as exc:
        return _result(
            profile="sample_group_table", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not header:
        return _result(
            profile="sample_group_table", path=path, observed={},
            issues=[_issue("empty_file", "block", "分组文件为空。")],
        )

    sample_idx = _find_alias_col(header, _SAMPLE_COL_ALIASES)
    group_idx = _find_alias_col(header, _GROUP_COL_ALIASES)
    # Re-rank grouping candidates from the actual cell values so metadata
    # tables with extra columns (e.g. tissue=constant + cancer_status) pick
    # the informative grouping column instead of the first alias match.
    detected_sample_col, detected_group_col = detect_sample_group_columns(header, rows)
    if detected_sample_col is not None and detected_sample_col in header:
        sample_idx = header.index(detected_sample_col)
    if detected_group_col is not None and detected_group_col in header:
        group_idx = header.index(detected_group_col)
    if sample_idx is not None and group_idx is not None and sample_idx != group_idx:
        sample_col = header[sample_idx]
        group_col = header[group_idx]
        issues: list[dict[str, Any]] = []
        plan: list[dict[str, Any]] = []
        encoding_issue = _non_utf8_encoding_issue(path)
        if encoding_issue is not None:
            issues.append(encoding_issue)
            plan.append({"op": "transcode_text", "params": {}})
        rename: dict[str, str] = {}
        if sample_col != "sample":
            rename[sample_col] = "sample"
        if group_col != "group":
            rename[group_col] = "group"
        # Preserve additional metadata columns (batch, patient_id, covariates)
        # alongside the canonical sample/group columns so design-aware QC and
        # differential-expression models can consume them later.
        extra_columns = [
            c for c in header if c not in (sample_col, group_col)
        ]
        if rename:
            plan.append({"op": "rename_columns", "params": {"mapping": rename}})
        if any(
            (i < len(r) and r[i] != r[i].strip())
            for r in rows
            for i in (sample_idx, group_idx)
        ):
            plan.append({"op": "trim_values", "params": {"columns": [sample_col, group_col]}})
        if plan:
            extra_note = (
                f"；保留元数据列：{extra_columns}" if extra_columns else ""
            )
            issues.append(_issue(
                "group_column_layout", "adapt",
                f"分组表将整理为标准 sample/group 两列（当前列：{sample_col!r}, {group_col!r}）{extra_note}。",
            ))
        sample_values = [
            (r[sample_idx].strip() if sample_idx < len(r) else "") for r in rows
        ]
        group_values = [
            (r[group_idx].strip() if group_idx < len(r) else "") for r in rows
        ]
        cols = [rename.get(c, c) for c in header]
        # Ensure canonical sample/group columns are present exactly once.
        if "sample" not in cols or "group" not in cols:
            cols = [rename.get(sample_col, "sample"), rename.get(group_col, "group")] + [
                c for c in cols if c not in ("sample", "group")
            ]
        # Validate on canonical columns.
        blank_rows = [
            i for i, (s, g) in enumerate(zip(sample_values, group_values))
            if not s or not g
        ]
        if blank_rows:
            issues.append(_issue(
                "blank_group_rows", "block",
                f"有 {len(blank_rows)} 行缺少 sample 或 group 值，请修复样本或分组信息后再分析。",
            ))
        dup_samples = [
            s for s, c in Counter(s for s in sample_values if s).items() if c > 1
        ]
        if dup_samples:
            issues.append(_issue(
                "duplicate_sample_ids", "block",
                f"分组表中样本重复：{dup_samples[:5]}，无法确定唯一分组。",
            ))
        observed = {
            "kind": "table",
            "orientation": "long",
            "columns": cols,
            "n_rows": len(rows),
            "n_cols": len(header),
            "sample_names": [s for s in sample_values if s],
            "sample_raw": sample_values,
            "group_names": sorted({g for g in group_values if g}),
            "original_columns": header[:20],
        }
        return _result(
            profile="sample_group_table", path=path, observed=observed,
            issues=issues, plan=plan,
            sample_names=[s for s in sample_values if s],
        )

    if len(header) == 2:
        first_col, second_col = header
        issues = [_issue(
            "group_column_layout", "adapt",
            f"分组表为两列表格但列名不是标准的 sample/group（实际：{first_col!r}, {second_col!r}），"
            "将按第一列=sample、第二列=group 整理。",
        )]
        plan = [{
            "op": "rename_columns",
            "params": {"mapping": {first_col: "sample", second_col: "group"}},
        }]
        encoding_issue = _non_utf8_encoding_issue(path)
        if encoding_issue is not None:
            issues.append(encoding_issue)
            plan.insert(0, {"op": "transcode_text", "params": {}})
        if any(
            (i < len(r) and r[i] != r[i].strip())
            for r in rows
            for i in (0, 1)
        ):
            plan.append({"op": "trim_values", "params": {"columns": ["sample", "group"]}})
        sample_values = [(r[0].strip() if r else "") for r in rows]
        group_values = [(r[1].strip() if len(r) > 1 else "") for r in rows]
        if any(not s or not g for s, g in zip(sample_values, group_values)):
            issues.append(_issue(
                "blank_group_rows", "block",
                "存在缺少 sample 或 group 值的行，请修复样本或分组信息后再分析。",
            ))
        dup_samples = [
            s for s, c in Counter(s for s in sample_values if s).items() if c > 1
        ]
        if dup_samples:
            issues.append(_issue(
                "duplicate_sample_ids", "block",
                f"分组表中样本重复：{dup_samples[:5]}，无法确定唯一分组。",
            ))
        observed = {
            "kind": "table",
            "orientation": "long",
            "columns": ["sample", "group"],
            "n_rows": len(rows),
            "n_cols": len(header),
            "sample_names": [s for s in sample_values if s],
            "sample_raw": sample_values,
            "group_names": sorted({g for g in group_values if g}),
            "original_columns": header[:20],
        }
        return _result(
            profile="sample_group_table", path=path, observed=observed,
            issues=issues, plan=plan,
            sample_names=[s for s in sample_values if s],
        )

    wide = _profile_group_wide(
        header, rows, path, sample_hints=sample_hints,
        sample_col_idx=sample_idx, group_col_idx=group_idx,
    )
    if wide is not None:
        return wide

    return _result(
        profile="sample_group_table", path=path,
        observed={"kind": "table", "columns": header[:20], "n_rows": len(rows)},
        issues=[_issue(
            "missing_sample_group_columns", "block",
            "分组表缺少可识别的 sample 列或 group 列（实际列名："
            f"{header[:20]}；需要 sample, group，或两列表格）。",
        )],
    )


# --- profile: de_result_table -----------------------------------------------


def profile_de_result_table(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    try:
        header, rows, _sampled = read_table_sample(path, max_rows=500)
    except OSError as exc:
        return _result(
            profile="de_result_table", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not header:
        return _result(
            profile="de_result_table", path=path, observed={},
            issues=[_issue("empty_file", "block", "差异结果文件为空。")],
        )
    alias_map: dict[str, str] = {}
    for canonical, aliases in _DE_ALIASES.items():
        for alias in aliases:
            alias_map[_norm(alias)] = canonical
    found: dict[str, str] = {}
    mapping: dict[str, str] = {}
    duplicate_canonical: set[str] = set()
    _gene_preference = (
        "gene", "gene_id", "geneid", "symbol", "gene_symbol", "feature", "id", "ensembl", "ensemblid"
    )
    header_norms = {_norm(col) for col in header}
    has_explicit_gene = bool(
        header_norms & {"gene", "geneid", "gene_id", "ensembl", "ensemblid"}
    )
    for col in header:
        canonical = alias_map.get(_norm(col))
        if canonical is None:
            continue
        # Preserve a dedicated genesymbol column as annotation when the table
        # also has an explicit gene/gene_id column (new DE_result schema:
        # gene, genesymbol, entrezid, logFC, pvalue, padj).
        if (
            canonical == "gene"
            and has_explicit_gene
            and _norm(col) in {"genesymbol", "symbol", "genename"}
        ):
            continue
        if canonical in found:
            if canonical == "gene":
                # Multiple gene-like columns (e.g. gene_id + gene_symbol) are
                # common; deterministically prefer the canonical gene_id/gene
                # column instead of blocking.
                existing_norm = _norm(found[canonical])
                new_norm = _norm(col)
                old_rank = _gene_preference.index(existing_norm) if existing_norm in _gene_preference else 99
                new_rank = _gene_preference.index(new_norm) if new_norm in _gene_preference else 99
                if new_rank < old_rank:
                    mapping.pop(found[canonical], None)
                    found[canonical] = col
                    if col != canonical:
                        mapping[col] = canonical
                continue
            duplicate_canonical.add(canonical)
            continue
        found[canonical] = col
        if col != canonical:
            mapping[col] = canonical
    missing = [c for c in _DE_CANONICAL_ORDER if c not in found]
    issues: list[dict[str, Any]] = []
    plan: list[dict[str, Any]] = []
    if missing:
        issues.append(_issue(
            "missing_de_columns", "block",
            f"差异结果缺少必需列 {missing}（实际列名：{header[:20]}）。",
        ))
    if duplicate_canonical:
        issues.append(_issue(
            "ambiguous_de_columns", "block",
            f"多个列映射到同一必需字段：{sorted(duplicate_canonical)}。",
        ))
    if not missing and not duplicate_canonical:
        # Numeric check on required numeric fields.
        for canonical in ("logFC", "pvalue", "padj"):
            idx = header.index(found[canonical])
            bad = []
            for row in rows:
                cell = row[idx] if idx < len(row) else ""
                if _is_blank(cell):
                    continue
                if not _is_number(cell):
                    if len(bad) < 5:
                        bad.append(cell)
            if bad:
                issues.append(_issue(
                    "non_numeric_de_values", "block",
                    f"列 {found[canonical]!r} 包含非数值（示例：{bad}）。",
                ))
        if mapping:
            issues.append(_issue(
                "de_column_names", "adapt",
                f"差异结果列名将标准化为 {list(_DE_CANONICAL_ORDER)}（映射：{mapping}）。",
            ))
            plan.append({"op": "rename_columns", "params": {"mapping": mapping}})
        canonical_header = [mapping.get(c, c) for c in header]
        expected_order = ["gene"] + [
            c for c in ("genesymbol", "entrezid") if c in canonical_header
        ] + ["logFC", "pvalue", "padj"]
        if canonical_header[: len(expected_order)] != expected_order:
            plan.append({
                "op": "reorder_columns",
                "params": {"first_columns": expected_order},
            })
            issues.append(_issue(
                "de_column_order", "adapt",
                f"差异结果列顺序将调整为 {expected_order} 在前。",
            ))
    observed = {
        "kind": "table",
        "columns": header[:20],
        "n_rows": len(rows),
        "n_cols": len(header),
        "mapped_columns": {**found},
    }
    return _result(
        profile="de_result_table", path=path, observed=observed,
        issues=issues, plan=plan,
    )


# --- profile: gene_list ------------------------------------------------------


def profile_gene_list(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    gene_aliases = {
        "gene", "genes", "geneid", "gene_id", "genesymbol", "gene_symbol",
        "symbol", "symbols", "feature", "id", "ensembl", "ensemblid",
        "entrez", "entrezid", "基因", "基因名", "基因id",
    }
    normalized_aliases = {_norm(a) for a in gene_aliases}
    p = Path(path)
    headerless_single = False
    lines: list[str] = []
    if p.suffix.lower() not in (".xlsx", ".xlsm"):
        try:
            with _open_lines(p) as fh:
                first = ""
                for line in fh:
                    if line.strip():
                        first = line.rstrip("\r\n")
                        break
                if not first:
                    return _result(
                        profile="gene_list", path=path, observed={},
                        issues=[_issue("empty_file", "block", "基因列表文件为空。")],
                    )
                if not any(sep in first for sep in ("\t", ",", ";")):
                    lines.append(first.strip())
                    for line in fh:
                        if len(lines) >= 5001:
                            break
                        if line.strip():
                            lines.append(line.strip())
                    if _norm(first) not in normalized_aliases:
                        headerless_single = True
        except OSError as exc:
            return _result(
                profile="gene_list", path=path, observed={},
                issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
            )
    if headerless_single:
        header = ["gene"]
        rows = [[line] for line in lines]
    else:
        try:
            header, rows, _sampled = read_table_sample(path, max_rows=5000)
        except OSError as exc:
            return _result(
                profile="gene_list", path=path, observed={},
                issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
            )
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not header or all(not str(c).strip() for c in header):
        return _result(
            profile="gene_list", path=path, observed={},
            issues=[_issue("empty_file", "block", "基因列表文件为空。")],
        )
    gene_idx = next(
        (i for i, h in enumerate(header) if _norm(h) in normalized_aliases),
        None,
    )
    issues: list[dict[str, Any]] = []
    plan: list[dict[str, Any]] = []
    if gene_idx is None:
        if len(header) == 1:
            gene_idx = 0
        else:
            return _result(
                profile="gene_list", path=path,
                observed={"kind": "table", "columns": header[:20], "n_rows": len(rows)},
                issues=[_issue(
                    "missing_gene_column", "block",
                    "基因列表缺少可识别的基因列（gene/gene_id/symbol）；"
                    f"实际列名：{header[:20]}。",
                )],
            )
    genes = []
    for row in rows:
        cell = str(row[gene_idx]).strip() if gene_idx < len(row) else ""
        if cell and cell.upper() not in {"NA", "NAN", "NULL", "NONE"}:
            genes.append(cell)
    if not genes:
        issues.append(_issue("no_genes", "block", "基因列表没有任何有效的基因标识。"))
    if len(header) > 1:
        issues.append(_issue(
            "extra_columns", "warn",
            f"基因列表包含多余列（{header[:10]}），仅使用 {header[gene_idx]!r} 列。",
        ))
    observed = {
        "kind": "gene_list",
        "columns": header[:20],
        "gene_column": header[gene_idx],
        "n_rows": len(rows),
        "n_genes": len(genes),
        "n_unique_genes": len(set(genes)),
    }
    return _result(
        profile="gene_list", path=path, observed=observed,
        issues=issues, plan=plan,
    )


# --- profile: ranked_gene_list ----------------------------------------------

_RANKED_GENE_ALIASES = {
    "gene_id", "geneid", "gene", "gene_symbol", "genesymbol", "symbol",
    "feature", "feature_id", "id",
}
_RANKED_METRIC_ALIASES = {
    "rank_metric", "rankmetric", "rank_score", "rankscore", "score", "stat",
    "logfc", "log2foldchange", "lfc",
}
_RANKED_ORDER_ALIASES = {"rank", "rank_order", "rankorder", "rank_position"}


def profile_ranked_gene_list(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    try:
        header, rows, truncated = read_table_sample(path, max_rows=20000)
    except OSError as exc:
        return _result(
            profile="ranked_gene_list", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not header:
        return _result(
            profile="ranked_gene_list", path=path, observed={},
            issues=[_issue("empty_file", "block", "ranked gene list 文件为空。")],
        )
    norm = [_norm(h) for h in header]
    gene_col = next((header[i] for i, n in enumerate(norm) if n in _RANKED_GENE_ALIASES), None)
    metric_col = None
    for candidate in (
        "rank_metric", "rankmetric", "rank_score", "rankscore", "score",
        "stat", "logfc", "log2foldchange", "lfc",
    ):
        idx = next((i for i, n in enumerate(norm) if n == candidate), None)
        if idx is not None:
            metric_col = header[idx]
            break
    rank_col = next(
        (header[i] for i, n in enumerate(norm) if n in _RANKED_ORDER_ALIASES),
        None,
    )
    issues: list[dict[str, Any]] = []
    if gene_col is None:
        issues.append(_issue(
            "missing_ranked_gene_column", "block",
            f"ranked list 缺少基因标识列（gene_id/gene/symbol）；实际列：{header[:20]}。",
        ))
    if metric_col is None:
        issues.append(_issue(
            "missing_rank_metric_column", "block",
            f"ranked list 缺少带符号排序指标列（rank_metric/logFC/score）；实际列：{header[:20]}。",
        ))
    if not rows:
        issues.append(_issue("no_rows", "block", "ranked gene list 没有数据行。"))
    n_positive = n_negative = n_zero = 0
    if gene_col is not None and metric_col is not None and rows:
        gidx = header.index(gene_col)
        midx = header.index(metric_col)
        ridx = header.index(rank_col) if rank_col is not None else None
        genes: list[str] = []
        metrics: list[float] = []
        ranks: list[float] = []
        bad_metric: list[str] = []
        bad_gene: list[str] = []
        for row in rows:
            g = row[gidx].strip() if gidx < len(row) else ""
            m_cell = row[midx].strip() if midx < len(row) else ""
            if not g or g.lower() in _NA_TOKENS:
                bad_gene.append(m_cell or "<blank>")
                continue
            if not _is_number(m_cell) or _is_blank(m_cell):
                if len(bad_metric) < 5:
                    bad_metric.append(m_cell)
                continue
            try:
                metric = float(m_cell)
            except ValueError:
                if len(bad_metric) < 5:
                    bad_metric.append(m_cell)
                continue
            if not (metric == metric):
                if len(bad_metric) < 5:
                    bad_metric.append(m_cell)
                continue
            genes.append(g)
            metrics.append(metric)
            if metric > 0:
                n_positive += 1
            elif metric < 0:
                n_negative += 1
            else:
                n_zero += 1
            if ridx is not None:
                r_cell = row[ridx].strip() if ridx < len(row) else ""
                if not _is_number(r_cell) or _is_blank(r_cell):
                    issues.append(_issue(
                        "non_numeric_rank_values", "block",
                        f"rank 列包含非数值：{r_cell!r}。",
                    ))
                    break
                ranks.append(float(r_cell))
        if bad_gene:
            issues.append(_issue(
                "missing_ranked_gene_ids", "block",
                f"ranked list 包含空/缺失基因 ID（示例：{bad_gene[:5]}）。",
            ))
        if bad_metric:
            issues.append(_issue(
                "non_numeric_rank_metric", "block",
                f"rank_metric 列包含非数值：{bad_metric[:5]}。",
            ))
        counts: dict[str, int] = {}
        for g in genes:
            counts[g] = counts.get(g, 0) + 1
        dup = sorted(g for g, c in counts.items() if c > 1)
        if dup:
            issues.append(_issue(
                "duplicate_ranked_genes", "block",
                f"ranked list 包含重复基因标识：{dup[:5]}。",
            ))
        if ridx is not None and len(ranks) == len(metrics) and len(ranks) > 1:
            if len(set(ranks)) != len(ranks):
                issues.append(_issue(
                    "duplicate_ranks", "block", "rank 列包含重复秩。"
                ))
            ordered = [m for _r, m in sorted(zip(ranks, metrics), key=lambda x: x[0])]
            for prev, cur in zip(ordered, ordered[1:]):
                tol = 1e-6 * max(1.0, abs(cur))
                if cur - prev > tol:
                    issues.append(_issue(
                        "rank_direction_inconsistent", "block",
                        "rank 升序与 rank_metric 降序不一致：rank 1 应对应最大 signed rank_metric"
                        "（正向=up，负向=down）。",
                    ))
                    break
        if genes and n_positive + n_negative + n_zero != len(genes):
            issues.append(_issue(
                "rank_metric_summary_mismatch", "warn",
                "部分 rank_metric 未被计入方向统计。",
            ))
    if not issues and gene_col is not None and metric_col is not None:
        if n_positive == 0 and n_negative == 0:
            issues.append(_issue(
                "degenerate_rank_metric", "block",
                "rank_metric 全部为 0 或缺少有效数值，无法进行方向性 GSEA。",
            ))
        elif n_positive == 0 or n_negative == 0:
            issues.append(_issue(
                "one_sided_rank_metric", "warn",
                "rank_metric 仅包含单向（全正或全负）数值，请确认方向语义。",
            ))
    observed = {
        "kind": "ranked_gene_list",
        "columns": header[:20],
        "n_rows": len(rows),
        "truncated_sample": bool(truncated),
        "gene_column": gene_col,
        "metric_column": metric_col,
        "rank_column": rank_col,
        "rank_direction": "positive=up, negative=down",
        "rank_semantics": "signed",
        "n_positive": n_positive,
        "n_negative": n_negative,
        "n_zero": n_zero,
    }
    return _result(
        profile="ranked_gene_list", path=path, observed=observed, issues=issues
    )


# --- profile: gmt / series_matrix -------------------------------------------


def _open_lines(path: str | Path):
    return open_text(path)


def profile_gmt(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    try:
        with _open_lines(path) as fh:
            lines = [line.rstrip("\r\n") for line in fh if line.strip()]
    except OSError as exc:
        return _result(
            profile="gmt", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    issues: list[dict[str, Any]] = []
    names: list[str] = []
    for lineno, line in enumerate(lines, start=1):
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0].strip():
            issues.append(_issue(
                "bad_gmt_line", "block",
                f"GMT 第 {lineno} 行不是制表符分隔的基因集（至少需要 set 名、描述和基因）。",
            ))
            continue
        if len(parts) < 3:
            issues.append(_issue(
                "gmt_short_line", "warn",
                f"GMT 第 {lineno} 行只有 2 列（描述列可能缺失）。",
            ))
        names.append(parts[0].strip())
    dup = [n for n, c in Counter(names).items() if c > 1]
    if dup:
        issues.append(_issue(
            "duplicate_gene_sets", "block",
            f"GMT 中基因集名称重复：{dup[:5]}。",
        ))
    observed = {"kind": "gmt", "n_sets": len(names), "sets": names[:10]}
    return _result(profile="gmt", path=path, observed=observed, issues=issues)


def profile_series_matrix(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    try:
        with _open_lines(path) as fh:
            head = []
            for _ in range(20000):
                line = fh.readline()
                if not line:
                    break
                head.append(line)
    except OSError as exc:
        return _result(
            profile="series_matrix", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    has_begin = any("!series_matrix_table_begin" in line for line in head)
    has_end = any("!series_matrix_table_end" in line for line in head)
    issues = []
    if not (has_begin and has_end):
        issues.append(_issue(
            "not_series_matrix", "block",
            "文件缺少 GEO series_matrix 的 !series_matrix_table_begin/end 区块标记。",
        ))
    return _result(
        profile="series_matrix", path=path,
        observed={"kind": "series_matrix", "has_table": has_begin and has_end},
        issues=issues,
    )


def profile_generic_table(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    try:
        header, rows, _sampled = read_table_sample(path, max_rows=200)
    except (OSError, AdapterError) as exc:
        return _result(
            profile="generic_table", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    issues = []
    if not header:
        issues.append(_issue("empty_file", "block", "文件为空或无法解析表头。"))
    return _result(
        profile="generic_table", path=path,
        observed={
            "kind": "table",
            "columns": header[:20],
            "n_rows": len(rows),
            "n_cols": len(header),
        },
        issues=issues,
    )


_EXPRESSION_SUFFIXES = (
    ".csv", ".tsv", ".txt", ".tab", ".dat", ".counts",
    ".star_counts", ".htseq",
    ".csv.gz", ".tsv.gz", ".txt.gz", ".tab.gz", ".dat.gz", ".counts.gz",
)


def _is_expression_table_file(path: Path) -> bool:
    name = path.name.lower()
    return any(name.endswith(suffix) for suffix in _EXPRESSION_SUFFIXES)


def profile_expression_source(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    """Profile a wide matrix file or a directory of per-sample expression files."""
    p = Path(path)
    if p.is_dir():
        raw_candidates = [
            child for child in sorted(p.rglob("*"))
            if child.is_file()
            and not any(part.startswith(".") for part in child.relative_to(p).parts)
            and _is_expression_table_file(child)
        ]
        candidates: list[Path] = []
        for child in raw_candidates:
            try:
                header, rows, _sampled = read_table_sample(child, max_rows=20)
            except (OSError, AdapterError):
                continue
            if not header or len(header) < 2:
                continue
            has_numeric_column = False
            for j in range(1, len(header)):
                values = [
                    r[j] for r in rows if j < len(r) and not _is_blank(r[j])
                ]
                if values and any(_is_number(v) for v in values):
                    has_numeric_column = True
                    break
            if has_numeric_column:
                candidates.append(child)
        issues: list[dict[str, Any]] = []
        if not candidates:
            issues.append(_issue(
                "no_expression_files", "block",
                "目录中没有可导入的表达数据文件（支持 .csv/.tsv/.txt 及其 .gz）。",
            ))
        observed = {
            "kind": "directory",
            "n_files": len(candidates),
            "files": [str(c.relative_to(p)) for c in candidates[:20]],
        }
        return _result(
            profile="expression_source", path=path, observed=observed,
            issues=issues,
            sample_names=[c.name for c in candidates[:100]],
        )
    if _looks_like_series_matrix(p):
        return _result(
            profile="expression_source", path=path, observed={},
            issues=[_issue(
                "series_matrix_not_expression_source", "block",
                "这是 GEO series_matrix 文件，请先用 geo_series_matrix_extract 拆分。",
            )],
        )
    try:
        header, rows, _sampled = read_table_sample(p, max_rows=50)
    except (OSError, AdapterError) as exc:
        return _result(
            profile="expression_source", path=path, observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    rows = [r for r in rows if any(c.strip() for c in r)]
    issues = []
    if not header or len(header) < 2:
        issues.append(_issue(
            "too_few_columns", "block",
            "表达矩阵至少需要 gene 列和 1 个样本/数值列。",
        ))
    elif not rows:
        issues.append(_issue("no_rows", "block", "表达文件没有数据行。"))
    return _result(
        profile="expression_source", path=path,
        observed={
            "kind": "matrix",
            "columns": header[:20],
            "n_rows": len(rows),
            "n_cols": len(header),
            "sample_names": [c.strip() for c in header[1:]],
        },
        issues=issues,
        sample_names=[c.strip() for c in header[1:]] or None,
    )


_PROFILES = {
    "counts_matrix": profile_counts_matrix,
    "sample_group_table": profile_sample_group_table,
    "de_result_table": profile_de_result_table,
    "gene_list": profile_gene_list,
    "ranked_gene_list": profile_ranked_gene_list,
    "gmt": profile_gmt,
    "series_matrix": profile_series_matrix,
    "expression_source": profile_expression_source,
    "generic_table": profile_generic_table,
    "table": profile_generic_table,
}


def ranked_input_blockers(contract: Any, inputs: dict[str, Any]) -> list[str]:
    """Return blocking messages for declared ranked_gene_list inputs."""
    blockers: list[str] = []
    for key, spec in getattr(contract, "inputs", {}).items():
        if resolve_profile(spec) != "ranked_gene_list":
            continue
        path = inputs.get(key)
        if not path:
            continue
        try:
            prof = profile_input(path, spec)
        except Exception as exc:
            blockers.append(f"[ranked_gene_list:{key}] profile failed: {exc}")
            continue
        if prof.get("status") == "blocked":
            messages = [
                str(i.get("message") or i.get("code"))
                for i in prof.get("issues") or []
                if i.get("severity") == "block"
            ]
            blockers.append(
                f"[ranked_gene_list:{key}] " + "; ".join(messages or ["blocked input"])
            )
    return blockers


def profile_input(
    path: str | Path, spec: InputSpec, *, sample_hints: list[str] | None = None
) -> dict[str, Any]:
    profile = resolve_profile(spec) or "generic_table"
    fn = _PROFILES.get(profile, profile_generic_table)
    p = Path(path)
    if p.suffix.lower() == ".xls":
        return _result(
            profile=profile,
            path=path,
            observed={"format": "xls"},
            issues=[_issue(
                "legacy_xls_format",
                "block",
                f"检测到旧版 .xls 二进制表格（{p.name}），当前无法直接解析。",
                remedy="convert_xls",
            )],
        )
    try:
        result = fn(path, spec, sample_hints=sample_hints)
    except (AdapterError, OSError, ValueError) as exc:
        return _result(
            profile=profile,
            path=path,
            observed={},
            issues=[_issue("read_error", "block", f"无法读取文件：{exc}")],
        )
    if p.suffix.lower() in (".xlsx", ".xlsm"):
        plan = list(result.get("plan") or [])
        if not any(op.get("op") == "transcode_text" for op in plan):
            plan.insert(0, {"op": "transcode_text", "params": {}})
        issues = list(result.get("issues") or [])
        issues.append(_issue(
            "xlsx_format",
            "adapt",
            "检测到 XLSX 表格，将自动转换为 UTF-8 CSV 规范化副本后再分析"
            "（只读取第一个工作表；如有多个工作表请分别导出）。",
        ))
        result["plan"] = plan
        result["issues"] = issues
        has_block = any(i.get("severity") == "block" for i in issues)
        has_adapt = any(i.get("severity") == "adapt" for i in issues) or bool(plan)
        result["status"] = (
            "blocked" if has_block else ("adaptable" if has_adapt else "ok")
        )
    return result


# --- cross-input validation / plan assembly ---------------------------------


def _blocked_question(contract: SkillContract, report_inputs: dict[str, dict]) -> str:
    return format_blocked_question(contract.name, report_inputs)


def _tcga_alias_keys(sample: str) -> set[str]:
    """Return normalized TCGA barcode alises (patient / sample prefix)."""
    text = (sample or "").strip()
    match = re.match(
        r"^(TCGA-[A-Za-z0-9]{2}-[A-Za-z0-9]{4})(?:-([A-Za-z0-9]{2})[A-Za-z0-9]?)?",
        text,
        re.IGNORECASE,
    )
    if not match:
        return set()
    base = match.group(1).lower()
    keys = {_norm(base)}
    code = match.group(2)
    if code:
        keys.add(_norm(f"{base}-{code}"))
    return keys


def _align_counts_group(
    contract: SkillContract,
    results: dict[str, dict],
    inputs: dict[str, Path],
) -> None:
    counts_key = next(
        (k for k, r in results.items() if r["profile"] == "counts_matrix"), None
    )
    group_key = next(
        (k for k, r in results.items() if r["profile"] == "sample_group_table"
         and contract.inputs[k].required),
        None,
    )
    if counts_key is None or group_key is None:
        return
    c_res = results[counts_key]
    g_res = results[group_key]
    c_obs = c_res["observed"]
    g_obs = g_res["observed"]
    c_raw = list(_sample_names_from_counts_observed(c_obs))
    g_raw = list(g_obs.get("sample_raw") or [])
    if not c_raw or not g_raw:
        return
    c_trim = [s.strip() for s in c_raw]
    if len(set(c_trim)) != len(set(c_raw)):
        c_res["issues"].append(_issue(
            "ambiguous_sample_ids", "block",
            "counts 样本名去除空白后出现重复，无法唯一匹配。",
        ))
        c_res["status"] = "blocked"
        return
    c_by_norm = {_norm(s): s for s in c_trim}
    if len(c_by_norm) != len(c_trim):
        c_res["issues"].append(_issue(
            "ambiguous_sample_ids", "block",
            "counts 样本名在忽略大小写/空白后出现重复，无法唯一匹配分组。",
        ))
        c_res["status"] = "blocked"
        return
    # TCGA sample barcodes (e.g. TCGA-AB-1234-01A) are frequently abbreviated
    # to patient (TCGA-AB-1234) or sample (TCGA-AB-1234-01) IDs in clinical
    # tables.  Build a unique alias map so unambiguous abbreviations align.
    tcga_alias_map: dict[str, str] = {}
    ambiguous_aliases: set[str] = set()
    for canonical in c_trim:
        for alias in _tcga_alias_keys(canonical):
            if alias == _norm(canonical):
                continue
            if alias in tcga_alias_map and tcga_alias_map[alias] != canonical:
                ambiguous_aliases.add(alias)
            else:
                tcga_alias_map[alias] = canonical
    for alias in ambiguous_aliases:
        tcga_alias_map.pop(alias, None)
    c_rename = {raw: trim for raw, trim in zip(c_raw, c_trim) if raw != trim}
    g_canonical: list[str | None] = []
    g_rename: dict[str, str] = {}
    for raw in g_raw:
        trimmed = raw.strip()
        if trimmed in set(c_trim):
            canonical = trimmed
        else:
            canonical = c_by_norm.get(_norm(trimmed))
            if canonical is None:
                for alias in _tcga_alias_keys(trimmed):
                    if alias in tcga_alias_map:
                        canonical = tcga_alias_map[alias]
                        break
        g_canonical.append(canonical)
        if canonical is not None and raw != canonical:
            g_rename[raw] = canonical

    c_set = set(c_trim)
    matched_group = {c for c in g_canonical if c is not None}
    unmatched_group = [
        raw for raw, canon in zip(g_raw, g_canonical) if canon is None and raw.strip()
    ]
    common = [s for s in c_trim if s in matched_group]

    def add_counts_op(op: dict[str, Any]) -> None:
        c_res["plan"].append(op)

    def add_group_op(op: dict[str, Any]) -> None:
        g_res["plan"].append(op)

    blocked_either = c_res["status"] == "blocked" or g_res["status"] == "blocked"
    if c_rename and not blocked_either:
        # rename counts header sample columns (after any transpose op).
        add_counts_op({"op": "rename_columns", "params": {"mapping": c_rename}})
        c_res["issues"].append(_issue(
            "sample_name_whitespace", "adapt",
            f"counts 样本列名含多余空白，将标准化：{c_rename}。",
        ))
    if g_rename and not blocked_either:
        add_group_op({
            "op": "rename_column_values",
            "params": {"column": "sample", "mapping": g_rename},
        })
        g_res["issues"].append(_issue(
            "sample_name_normalized", "adapt",
            f"分组表样本名将与 counts 对齐：{g_rename}。",
        ))

    aligned_exactly = bool(
        common
        and len(common) == len(c_trim)
        and len(matched_group) == len([r for r in g_raw if r.strip()])
        and not unmatched_group
    )
    if aligned_exactly:
        if not blocked_either:
            # Everything aligns (possibly after renaming). Nothing more to do.
            for res in (c_res, g_res):
                plan = res["plan"]
                res["status"] = "blocked" if any(
                    i["severity"] == "block" for i in res["issues"]
                ) else ("adaptable" if any(
                    i["severity"] == "adapt" for i in res["issues"]
                ) or plan else "ok")
        return

    if len(common) < 2:
        msg = (
            f"counts 与分组表的样本无法对齐（counts: {c_raw[:8]}；group: {g_raw[:8]}）。"
        )
        for res in (c_res, g_res):
            res["issues"].append(_issue("no_matching_samples", "block", msg))
            res["status"] = "blocked"
        return

    # Partial sample mismatch: NEVER silently intersect/drop samples. Changing
    # the sample set alters the experimental design; require explicit repair.
    missing_from_group = [s for s in c_trim if s not in matched_group]
    extra_in_group = [
        raw for raw, canon in zip(g_raw, g_canonical)
        if raw.strip() and canon is None
    ]
    if not missing_from_group and not extra_in_group:
        # Difference is explained by already-blocking metadata defects
        # (e.g. duplicate sample rows); do not emit a misleading empty mismatch.
        return
    message = (
        f"counts 与分组表的样本不完全一致：counts 缺少分组信息的样本 "
        f"{missing_from_group[:8]}；分组表中 counts 不存在的样本 "
        f"{extra_in_group[:8]}。不得自动删除/交集样本，请修正样本 ID 或分组表后重试。"
    )
    for res in (c_res, g_res):
        res["issues"].append(_issue(
            "sample_name_mismatch", "block", message,
            missing_from_group=missing_from_group[:20],
            extra_in_group=extra_in_group[:20],
        ))
        res["status"] = "blocked"
    return


def profile_contract_inputs(
    contract: SkillContract,
    inputs: dict[str, str | Path],
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Profile all declared-profile inputs and build an adaptation plan."""
    results: dict[str, dict] = {}
    paths = {
        key: Path(value)
        for key, value in inputs.items()
        if resolve_profile(contract.inputs[key]) is not None
    }
    if not paths:
        return {"status": "ok", "inputs": {}, "question": None}
    # Group-ish tables first: their sample list disambiguates counts orientation.
    group_keys = [
        k for k in paths
        if resolve_profile(contract.inputs[k]) == "sample_group_table"
    ]
    for key in group_keys:
        results[key] = profile_input(paths[key], contract.inputs[key], sample_hints=None)
    group_hints: list[str] = []
    for key in group_keys:
        group_hints.extend(results[key].get("sample_names") or [])

    counts_key = next(
        (k for k in paths if resolve_profile(contract.inputs[k]) == "counts_matrix"),
        None,
    )
    counts_hints: list[str] = []
    if counts_key is not None:
        results[counts_key] = profile_input(
            paths[counts_key], contract.inputs[counts_key],
            sample_hints=group_hints or None,
        )
        counts_hints = results[counts_key].get("sample_names") or []

    for key, path in paths.items():
        if key in results:
            if key in group_keys and counts_hints:
                # Re-profile with counts hints to resolve wide indicator tables.
                results[key] = profile_input(
                    path, contract.inputs[key], sample_hints=counts_hints
                )
            continue
        results[key] = profile_input(path, contract.inputs[key], sample_hints=None)

    _align_counts_group(contract, results, paths)

    # GEO extraction and generic expression import have an explicit,
    # auditable skill-level duplicate_gene_policy config (recorded in their
    # summaries).  They aggregate internally; this is not a global default and
    # never applies to differential_expression (which requires reliable gene
    # annotation + explicit policy via apply_duplicate_gene_policy).
    if (
        contract.name in {"geo_series_matrix_extract", "expression_import"}
        and "duplicate_gene_policy" in contract.params
    ):
        spec = contract.params["duplicate_gene_policy"]
        supplied = dict(params or {})
        raw_policy = supplied.get("duplicate_gene_policy", spec.default)
        policy = str(raw_policy if raw_policy not in (None, "") else "error").strip().lower()
        if policy == "error":
            policy = ""
        for item in results.values():
            if not policy:
                break
            issues = list(item.get("issues") or [])
            changed = False
            new_issues = []
            for issue in issues:
                if issue.get("code") == "duplicate_gene_ids" and issue.get("severity") == "block":
                    changed = True
                    new_issues.append(_issue(
                        "duplicate_gene_ids_explicit_skill_config", "warn",
                        f"重复基因 ID 将按 {contract.name} 的显式配置 duplicate_gene_policy={policy} "
                        "在技能内部聚合，并在输出 summary 中记录（可审计；非全局默认）。",
                        duplicate_gene_policy=policy,
                        duplicate_ids=issue.get("duplicate_ids") or [],
                    ))
                else:
                    new_issues.append(issue)
            if changed:
                item["issues"] = new_issues
                if not any(i.get("severity") == "block" for i in new_issues):
                    item["status"] = "adaptable" if (item.get("plan") or []) else "ok"

    has_block = any(r["status"] == "blocked" for r in results.values())
    has_plan = any(r.get("plan") for r in results.values())
    if has_block:
        status = "blocked"
    elif has_plan:
        status = "adaptable"
    else:
        status = "ok"
    advice = (
        remediation_advice(results, contract_name=contract.name) if has_block else []
    )
    return {
        "status": status,
        "inputs": results,
        "question": _blocked_question(contract, results) if has_block else None,
        "advice": advice,
    }


_ADAPTER_CATALOG = [
    {"op": "transcode_text", "params": {}},
    {"op": "transpose_table", "params": {"gene_column_name": "optional string"}},
    {"op": "rename_columns", "params": {"mapping": {"old_name": "new_name"}}},
    {"op": "rename_first_column", "params": {"name": "new first column name"}},
    {"op": "select_columns", "params": {"columns": ["col1", "col2"]}},
    {"op": "reorder_columns", "params": {"first_columns": ["col1", "col2"]}},
    {"op": "drop_blank_rows", "params": {"column": "optional column", "first_column": "optional bool"}},
    {"op": "trim_values", "params": {"columns": ["optional list of columns"]}},
    {"op": "rename_column_values", "params": {"column": "col", "mapping": {"old": "new"}}},
    {"op": "filter_rows", "params": {"column": "col", "allowed": ["value"]}},
    {"op": "dedupe_first_column_sum", "params": {}},
    {"op": "dedupe_first_column_mean", "params": {}},
    {"op": "melt_group_indicator", "params": {
        "sample_columns": ["sample1", "sample2"],
        "sample_column_name": "sample",
        "group_column_name": "group",
    }},
]

def validate_contrast_against_group(
    contract: SkillContract,
    inputs: dict[str, str | Path],
    params: dict[str, Any],
) -> str | None:
    """Return an actionable message when contrast tokens do not match group labels.

    ``contrast`` is ``A_vs_B``.  Group labels may contain spaces (e.g.
    ``DCIS fibroblast``); matching ignores case and whitespace/underscore/hyphen
    differences, mirroring the tolerant lookup in the DE R script.
    """
    if "contrast" not in contract.params:
        return None
    contrast = params.get("contrast")
    group_path = inputs.get("group")
    if not isinstance(contrast, str) or not group_path:
        return None
    if "_vs_" not in contrast:
        return None
    try:
        header, rows, _ = read_table_sample(group_path, max_rows=100000)
    except (OSError, AdapterError):
        return None
    if not header:
        return None
    group_idx = _find_alias_col(header, _GROUP_COL_ALIASES)
    if group_idx is None:
        return None
    groups = sorted(
        {
            (row[group_idx].strip() if group_idx < len(row) else "")
            for row in rows
            if group_idx < len(row) and row[group_idx].strip()
        }
    )
    if not groups:
        return None
    norm = lambda s: re.sub(r"[\s_./-]+", "", (s or "").strip().lower())
    by_norm = {norm(g): g for g in groups}
    treatment, control = contrast.split("_vs_", 1)
    unknown = [
        token for token in (treatment, control) if norm(token) not in by_norm
    ]
    if unknown:
        return (
            f"参数 contrast={contrast!r} 与分组表的组名不匹配：分组表包含 "
            f"{groups}。请确认对比的两个组（格式 A_vs_B；组名中的空格可写成空格或下划线）。"
        )
    group_counts: dict[str, int] = {}
    for row in rows:
        if group_idx < len(row):
            label = row[group_idx].strip()
            if label:
                norm_label = by_norm.get(norm(label), label)
                group_counts[norm_label] = group_counts.get(norm_label, 0) + 1
    thin = [
        f"{by_norm[norm(token)]}（{group_counts.get(by_norm[norm(token)], 0)} 个样本）"
        for token in (treatment, control)
        if group_counts.get(by_norm[norm(token)], 0) < 2
    ]
    if thin:
        return (
            "分组样本数不足：每个比较组至少需要 2 个生物学重复样本，"
            "当前 " + "、".join(thin) + "。"
            "请补充重复样本或检查分组表后重试。"
        )
    return None


_LLM_ADAPT_SYSTEM = (
    "You diagnose why a user's data file does not match a skill input schema and "
    "propose a deterministic transformation plan using ONLY the listed operations. "
    "Return strict JSON: {\"plans\": {\"<input_key>\": [{\"op\": ..., \"params\": {...}}]}}, "
    "{\"explanation\": \"...\"}. Use the exact observed column names. Do not invent "
    "data values or write code. Prefer the minimal sequence of operations."
)


def _strip_json_fence(text: str) -> str:
    stripped = (text or "").strip()
    if stripped.startswith("```"):
        newline = stripped.find("\n")
        if newline != -1:
            stripped = stripped[newline + 1 :]
        if stripped.rstrip().endswith("```"):
            stripped = stripped.rstrip()[:-3]
    return stripped.strip()


def _preview_rows(path: str | Path, limit: int = 5, max_cols: int = 12) -> dict[str, Any]:
    try:
        header, rows = read_table(path)
    except Exception:
        return {}
    return {
        "header": header[:max_cols],
        "rows": [row[:max_cols] for row in rows[:limit]],
        "n_rows_observed": len(rows),
    }


def _llm_propose_plan(
    contract: SkillContract,
    inputs: dict[str, str | Path],
    report: dict[str, Any],
    provider: Any,
) -> dict[str, list[dict[str, Any]]] | None:
    if provider is None or not hasattr(provider, "complete_json"):
        return None
    payload_inputs: dict[str, Any] = {}
    for key, item in report.get("inputs", {}).items():
        if key not in inputs:
            continue
        payload_inputs[key] = {
            "profile": item.get("profile"),
            "observed": item.get("observed"),
            "issues": item.get("issues"),
            "suggested_plan": item.get("plan") or [],
            "preview": _preview_rows(inputs[key]),
        }
    user = json.dumps(
        {
            "skill": contract.name,
            "input_schemas": {
                key: {
                    "description": spec.description,
                    "format": spec.format,
                    "schema": spec.schema,
                }
                for key, spec in contract.inputs.items()
                if key in inputs
            },
            "inputs": payload_inputs,
            "adapter_operations": _ADAPTER_CATALOG,
        },
        ensure_ascii=False,
    )
    try:
        raw = provider.complete_json(_LLM_ADAPT_SYSTEM, user)
    except Exception:
        return None
    try:
        data = json.loads(_strip_json_fence(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    plans_raw = data.get("plans")
    if isinstance(plans_raw, dict):
        plans: dict[str, list[dict[str, Any]]] = {}
        for key, plan in plans_raw.items():
            if key in inputs and isinstance(plan, list):
                ops = [op for op in plan if isinstance(op, dict) and op.get("op")]
                if ops:
                    plans[key] = ops
        return plans or None
    # Also accept a single top-level plan when only one input is blocked.
    if isinstance(data.get("plan"), list) or isinstance(data.get("steps"), list):
        ops_raw = data.get("plan") if isinstance(data.get("plan"), list) else data.get("steps")
        ops = [op for op in ops_raw if isinstance(op, dict) and op.get("op")]
        if len(inputs) == 1 and ops:
            return {str(next(iter(inputs))): ops}
    return None


_DATA_QUALITY_BLOCK_CODES = {
    "missing_expression_values",
    "duplicate_gene_ids",
    "duplicate_sample_ids",
    "blank_group_rows",
    "empty_gene_id",
    "empty_sample_id",
    "empty_sample_name",
    "ambiguous_sample_ids",
    "no_matching_samples",
}


def matrix_semantics_for_path(path: str | Path) -> dict[str, Any] | None:
    """Read companion artifact-metadata JSON carrying matrix semantics.

    Artifact Metadata + Provenance are authoritative; numeric heuristics are
    only auxiliary.  Sidecar names are emitted by batch_correction / service:
    ``<file>.bioa_meta.json`` / ``<stem>.metadata.json`` / ``<file>.metadata.json``.
    """
    p = Path(path)
    candidates = [
        p.with_name(p.name + ".bioa_meta.json"),
        p.with_name(p.name + ".metadata.json"),
        p.parent / (p.stem + ".metadata.json"),
    ]
    tried = set()
    for cand in candidates:
        if cand in tried:
            continue
        tried.add(cand)
        if not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if isinstance(data.get("matrix_semantics"), str):
            return data
        nested = data.get("semantics")
        if isinstance(nested, dict) and isinstance(nested.get("matrix_semantics"), str):
            return nested
    return None


def semantics_issues_for_inputs(
    contract: SkillContract,
    inputs: dict[str, str | Path],
) -> list[dict[str, Any]]:
    """Reject batch-corrected log-expression matrices as count/de inputs everywhere."""
    issues: list[dict[str, Any]] = []
    for key, raw in inputs.items():
        path = Path(str(raw))
        if not path.is_file():
            continue
        sem = matrix_semantics_for_path(path)
        if not sem:
            continue
        ms = str(
            sem.get("matrix_semantics")
            or (sem.get("semantics") or {}).get("matrix_semantics")
            or ""
        )
        if ms != "log_expression_batch_adjusted":
            continue
        input_spec = contract.inputs.get(key)
        profile = resolve_profile(input_spec) if input_spec is not None else None
        if contract.name == "differential_expression" or profile in {
            "counts_matrix", "expression_matrix", "counts"
        }:
            issues.append(_issue(
                "batch_corrected_matrix_forbidden",
                "block",
                f"输入 {key}（{path.name}）的 Artifact Metadata 声明 matrix_semantics="
                "log_expression_batch_adjusted（removeBatchEffect log-expression/log2-CPM）。"
                "严禁将其作为 DESeq2/edgeR/limma-voom 的 raw counts 或 differential_expression 输入；"
                "DE 必须使用原始 raw counts + 完整 metadata（可估计时把 batch 作为模型协变量），"
                "完全混杂设计阻断。该矩阵仅限明确标记的探索性分析/可视化。",
                matrix_semantics=ms,
                count_based_de_allowed=False,
                semantics_source=sem.get("semantics_source") or "artifact_metadata",
            ))
    return issues


def _validate_duplicate_annotation(
    annotation_path: str | Path,
    duplicate_ids: list[str],
) -> tuple[bool, str, dict[str, Any]]:
    """Validate reliable gene annotation for duplicate gene-ID aggregation.

    Requires columns gene_id, feature_id, start, end; every duplicated gene ID
    must be annotated with at least as many distinct feature intervals as
    duplicate occurrences, and intervals must be pairwise non-overlapping.
    """
    try:
        header, rows = read_table(annotation_path)
    except Exception as exc:
        return False, f"gene_annotation 无法读取：{exc}", {}
    norm_map = {_norm(h): h for h in header}

    def _col(aliases: set[str]) -> str | None:
        for h in header:
            if _norm(h) in {_norm(a) for a in aliases}:
                return h
        return None

    gene_col = _col({"gene_id", "gene", "geneid"})
    feature_col = _col({"feature_id", "feature", "featureid", "exon_id", "segment_id"})
    start_col = _col({"start", "feature_start", "pos_start", "begin"})
    end_col = _col({"end", "feature_end", "pos_end", "stop"})
    missing_cols = [
        name for name, col in (
            ("gene_id", gene_col), ("feature_id", feature_col),
            ("start", start_col), ("end", end_col),
        ) if col is None
    ]
    if missing_cols:
        return False, f"gene_annotation 缺少必需列 {missing_cols}（需要 gene_id, feature_id, start, end）", {}
    gi, fi = header.index(gene_col), header.index(feature_col)
    si, ei = header.index(start_col), header.index(end_col)
    features: list[str] = []
    by_gene: dict[str, list[tuple[float, float, str]]] = {}
    for row in rows:
        if gi >= len(row) or fi >= len(row) or si >= len(row) or ei >= len(row):
            continue
        gid = row[gi].strip()
        fid = row[fi].strip()
        if not gid or not fid:
            continue
        features.append(fid)
        try:
            start = float(row[si])
            end = float(row[ei])
        except ValueError:
            return False, f"gene_annotation 坐标非数值：gene={gid!r}, feature={fid!r}", {}
        if not (start < end):
            return False, f"gene_annotation 坐标非法（start>=end）：gene={gid!r}, feature={fid!r}", {}
        by_gene.setdefault(gid, []).append((start, end, fid))
    if len(features) != len(set(features)):
        return False, "gene_annotation 中存在重复 feature_id，无法确认为独立非重叠 feature", {}
    missing = [g for g in duplicate_ids if g not in by_gene]
    if missing:
        return False, f"gene_annotation 未覆盖重复 gene_id：{missing[:10]}", {}
    insufficient = [g for g in duplicate_ids if len({f for _s, _e, f in by_gene[g]}) < 2]
    if insufficient:
        return False, f"gene_annotation 中以下重复 gene_id 的独立 feature 数不足 2：{insufficient[:10]}", {}
    for gid in duplicate_ids:
        intervals = sorted(by_gene[gid], key=lambda x: (x[0], x[1]))
        for prev, cur in zip(intervals, intervals[1:]):
            if cur[0] < prev[1]:
                return False, (
                    f"gene_annotation 中 gene_id={gid!r} 的 feature 区间重叠："
                    f"{prev[2]}[{prev[0]},{prev[1]}] vs {cur[2]}[{cur[0]},{cur[1]}]"
                ), {}
    return True, "", {"gene_ids": duplicate_ids, "n_features": len(features)}


def apply_duplicate_gene_policy(
    report: dict[str, Any],
    *,
    contract: SkillContract,
    inputs: dict[str, str | Path],
    params: dict[str, Any] | None,
) -> None:
    """Downgrade duplicate-gene blockers to explicit, annotated aggregation only."""
    params = dict(params or {})
    policy = str(params.get("duplicate_gene_policy") or "error").strip().lower()
    dup_entries = []
    for key, item in (report.get("inputs") or {}).items():
        for issue in item.get("issues") or []:
            if issue.get("code") == "duplicate_gene_ids" and issue.get("severity") == "block":
                dup_entries.append((key, item, issue))
    if not dup_entries:
        return

    def _refresh_question() -> None:
        report["question"] = _blocked_question(contract, report.get("inputs") or {})

    if policy not in ("sum", "mean"):
        return  # keep strict blocker; message already explains explicit policy requirement
    annotation_path = inputs.get("gene_annotation")
    if not annotation_path or not Path(str(annotation_path)).is_file():
        for _key, _item, issue in dup_entries:
            issue["message"] = (
                "存在重复 gene_id；显式 aggregation policy=%s 需要提供可靠 gene_annotation 输入"
                "（列：gene_id, feature_id, start, end），确认同一 gene 且 feature 互不重叠后才能聚合；"
                "相同 gene_symbol 但不同 gene_id 必须保留独立记录。" % policy
            )
        _refresh_question()
        return
    all_dup_ids: list[str] = []
    for _key, _item, issue in dup_entries:
        for g in (issue.get("duplicate_ids") or []):
            if g not in all_dup_ids:
                all_dup_ids.append(g)
    ok, reason, _details = _validate_duplicate_annotation(annotation_path, all_dup_ids)
    if not ok:
        for _key, _item, issue in dup_entries:
            issue["message"] = (
                f"显式 duplicate_gene_policy={policy} 被拒绝（gene_annotation 校验失败）：{reason}。"
                "仅当可靠 annotation 确认同一 gene 且 feature 互不重叠时才允许聚合。"
            )
        _refresh_question()
        return
    op_name = "dedupe_first_column_sum" if policy == "sum" else "dedupe_first_column_mean"
    for key, item, issue in dup_entries:
        issues = list(item.get("issues") or [])
        issues = [i for i in issues if i is not issue]
        issues.append(_issue(
            "duplicate_gene_ids_aggregated", "adapt",
            f"已显式启用 duplicate_gene_policy={policy}，并依据 gene_annotation（{Path(str(annotation_path)).name}）"
            "验证重复 gene_id 属于同一 gene 且 feature 互不重叠；聚合操作将记录于 adaptation provenance。",
            policy=policy,
            annotation_path=str(Path(str(annotation_path)).resolve()),
            duplicated_ids=all_dup_ids[:50],
        ))
        item["issues"] = issues
        plan = list(item.get("plan") or [])
        plan.append({"op": op_name, "params": {}})
        item["plan"] = plan
        item["status"] = "adaptable"
    report["status"] = "adaptable"
    report["question"] = None


def _has_data_quality_block(report: dict[str, Any]) -> bool:
    for item in (report.get("inputs") or {}).values():
        for issue in item.get("issues") or []:
            if (
                issue.get("severity") == "block"
                and str(issue.get("code")) in _DATA_QUALITY_BLOCK_CODES
            ):
                return True
    return False


def evaluate_pre_analysis_qc(
    contract: SkillContract,
    inputs: dict[str, str | Path],
    params: dict[str, Any] | None = None,
    *,
    expression_scale: str | None = None,
):
    """Deterministic pre-execution Scientific QC over declared skill inputs.

    Returns a ``bioa.validation.models.QCReport`` (or None if unavailable).
    This is the single pre-execution QC policy gate used before approval and
    again defensively inside execution.
    """
    from bioa.validation.input_qc import is_confirmatory_analysis, run_input_qc

    target_profiles: dict[str, str] = {}
    for key, spec in contract.inputs.items():
        prof = resolve_profile(spec)
        if prof:
            target_profiles[key] = prof
    return run_input_qc(
        inputs,
        target_profiles=target_profiles,
        params=dict(params or {}),
        expression_scale=expression_scale,
        skill_name=contract.name,
        confirmatory=is_confirmatory_analysis(contract.name, params),
    )


def _apply_sample_selection(
    contract: SkillContract,
    inputs: dict[str, str | Path],
    out_dir: str | Path,
    selection: dict[str, Any],
) -> tuple[dict[str, str | Path], list[dict[str, Any]], dict[str, Any] | None]:
    """Deterministically subset all relevant inputs for a selection request.

    Delegates to the shared preprocessing layer
    (``bioa.data.preprocessing.apply_sample_selection``), which recognizes
    canonical/generic matrices, sample/group metadata tables and sample-level
    tables across skill profiles.
    """
    from bioa.data.preprocessing import apply_sample_selection

    return apply_sample_selection(contract, inputs, out_dir, selection)


# Backward-compatible alias for callers/tests using the previous name.
_apply_group_selection = _apply_sample_selection


def _qc_block_question(qc: Any, existing: str | None = None) -> str:
    lines: list[str] = []
    if existing:
        lines.append(existing)
    lines.append("执行前科学 QC 阻断以下问题（BLOCKER）：")
    for issue in qc.blockers:
        lines.append(f"- [{issue.code}] {issue.message}")
    lines.append("请修正数据/设计或显式确认处理方式后重试。")
    return "\n".join(lines)


def prepare_input_adaptation(
    contract: SkillContract,
    inputs: dict[str, str | Path],
    out_dir: str | Path,
    *,
    provider: Any = None,
    params: dict[str, Any] | None = None,
    expression_scale: str | None = None,
    enforce_method_safety: bool = True,
    sample_selection: dict[str, Any] | None = None,
    group_selection: dict[str, Any] | None = None,
    column_mapping: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run pre-flight; if needed apply plans and re-validate normalized copies.

    Deterministic plans are tried first.  When a file is blocked and an LLM
    provider is available, the LLM may compose a declarative plan from the
    fixed adapter catalogue; the plan is only accepted after the adapted output
    passes the same deterministic input profile validation.  After adaptation
    a deterministic pre-analysis QC gate runs on the resulting inputs; any
    BLOCKER aborts before proposal/execution.

    ``column_mapping`` (user-declared ``{source_column: target_column}``) is
    applied first as a deterministic ``rename_columns`` stage on normalized
    copies, so fixed skill scripts receive the column names they require.
    ``sample_selection`` (from natural-language parsing; ``group_selection``
    is a backward-compatible alias) deterministically subsets the group table
    and expression matrix to the requested groups/samples before any format
    adaptation or QC runs.
    """
    selection = (
        sample_selection if sample_selection is not None else group_selection
    )
    qc_params = dict(params or {})
    if not enforce_method_safety:
        qc_params.pop("method", None)
        qc_params.pop("inference_type", None)

    working_inputs: dict[str, str | Path] = dict(inputs)
    mapping_records: list[dict[str, Any]] = []
    column_mapping_info: dict[str, Any] | None = None
    if column_mapping:
        try:
            (
                working_inputs,
                mapping_records,
                column_mapping_info,
            ) = apply_column_mapping(working_inputs, out_dir, column_mapping)
        except (AdapterError, OSError, ValueError) as exc:
            advice = [
                "确认用户声明的源列名与数据表头一致（区分大小写/空白；可用 "
                "`BioA --inspect-data <文件>` 查看列名与取值）。",
                "列映射写法示例：“a1就是sab, a2就是abc” 或 "
                "“rename a1 to sab, map a2 to abc”。",
                "目标列名应为分析技能脚本要求的列名；原始文件保持只读，"
                "映射结果写入规范化副本并记录在 provenance 中。",
            ]
            msg = (
                f"列映射应用失败：{exc}\n处理建议：\n"
                + "\n".join(f"{i}. {line}" for i, line in enumerate(advice, 1))
            )
            return {
                "status": "blocked",
                "report": {"status": "blocked", "inputs": {}, "question": msg},
                "records": [],
                "paths": {},
                "question": msg,
                "advice": advice,
            }
    selection_records: list[dict[str, Any]] = list(mapping_records)
    selection_info: dict[str, Any] | None = None
    if selection:
        selection_error: Exception | None = None
        try:
            working_inputs, sel_records, selection_info = _apply_sample_selection(
                contract, working_inputs, out_dir, selection
            )
            selection_records = list(mapping_records) + list(sel_records)
        except (AdapterError, OSError, ValueError) as exc:
            selection_error = exc
            # Some non-conforming inputs (e.g. wide group indicator tables,
            # non-UTF-8 files, transposed matrices) must be normalized before
            # subset selection can recognize samples/groups.  Try the
            # deterministic format plans first, then retry selection on the
            # normalized copies.  Original files remain untouched.
            try:
                pre_report = profile_contract_inputs(
                    contract, working_inputs, params=qc_params
                )
                if pre_report.get("status") == "adaptable":
                    pre_plans = {
                        key: item.get("plan") or []
                        for key, item in pre_report["inputs"].items()
                        if item.get("plan")
                    }
                    pre_records = execute_adaptation(
                        pre_plans,
                        working_inputs,
                        Path(out_dir) / "normalize_before_selection",
                    )
                    pre_mapping = dict(working_inputs)
                    for rec in pre_records:
                        pre_mapping[rec["input"]] = rec["output"]
                    retry_inputs, retry_records, retry_info = (
                        _apply_sample_selection(
                            contract, pre_mapping, out_dir, selection
                        )
                    )
                    working_inputs = retry_inputs
                    selection_records = (
                        list(mapping_records)
                        + list(pre_records)
                        + list(retry_records)
                    )
                    selection_info = retry_info
                    selection_error = None
            except (AdapterError, OSError, ValueError) as pre_exc:
                selection_error = pre_exc
        if selection_error is not None:
            exc = selection_error
            advice = [
                "确认分组/样本名称与样本注释表一致（区分大小写/空白；可用 "
                "`BioA --inspect-data <文件>` 查看列名与取值）。",
                "若按分组筛选，请提供包含 sample,group 列的样本注释表"
                "（可由 metadata_group_table 从临床/样本注释表生成）；"
                "若只有表达矩阵，可改用显式样本 ID 列表或区间筛选。",
                "原始文件保持只读；筛选结果会写入规范化目录并以副本传给认证技能。",
            ]
            msg = (
                f"应用样本分组筛选失败：{exc}\n处理建议：\n"
                + "\n".join(f"{i}. {line}" for i, line in enumerate(advice, 1))
            )
            return {
                "status": "blocked",
                "report": {"status": "blocked", "inputs": {}, "question": msg},
                "records": list(mapping_records),
                "paths": {},
                "question": msg,
                "advice": advice,
                **(
                    {"column_mapping": column_mapping_info}
                    if column_mapping_info else {}
                ),
            }

    selection_context = ""
    if selection:
        from bioa.data.preprocessing import (
            format_subset_requirement_message,
            selection_summary,
            subset_requirement_blockers,
        )

        selection_context = selection_summary(selection_info or selection)

        def _selection_notice(question: str) -> str:
            prefix = (
                f"当前样本筛选：{selection_context}。\n"
                if selection_context
                else "已应用样本/分组筛选。\n"
            )
            return (
                prefix
                + f"所选子集未满足技能 {contract.name} 的输入/QC 要求，"
                "可放宽筛选条件多保留样本或分组后重试：\n"
                + question
            )

        def _check_subset_requirements(
            final_inputs: dict[str, Any],
            *,
            records: list[dict[str, Any]] | None = None,
        ) -> dict[str, Any] | None:
            try:
                blockers = subset_requirement_blockers(
                    contract, final_inputs, params=qc_params
                )
            except Exception:
                blockers = []
            if not blockers:
                return None
            message = format_subset_requirement_message(
                contract.name, blockers, selection_context
            )
            return {
                "status": "blocked",
                "report": {"status": "blocked", "inputs": {}, "question": message},
                "records": list(
                    selection_records if records is None else records
                ),
                "paths": {},
                "question": message,
                "advice": blockers,
                "selection": selection_info or selection,
            }
    else:
        def _selection_notice(question: str) -> str:  # type: ignore[misc]
            return question

        def _check_subset_requirements(  # type: ignore[misc]
            final_inputs: dict[str, Any],
            *,
            records: list[dict[str, Any]] | None = None,
        ) -> dict[str, Any] | None:
            return None

    sem_issues = semantics_issues_for_inputs(contract, working_inputs)
    if sem_issues:
        msg = "执行前科学 QC 阻断以下问题（BLOCKER）：\n" + "\n".join(
            f"- [{i.get('code')}] {i.get('message')}" for i in sem_issues
        ) + "\n请修正数据/设计或显式确认处理方式后重试。"
        if selection:
            msg = _selection_notice(msg)
        return {
            "status": "blocked",
            "report": {"status": "blocked", "inputs": {
                "__semantics__": {"issues": sem_issues, "path": "", "status": "blocked"}
            }, "question": msg},
            "records": list(selection_records),
            "paths": {},
            "question": msg,
            **({"selection": selection_info or selection} if selection else {}),
            **(
                {"column_mapping": column_mapping_info}
                if column_mapping_info else {}
            ),
        }
    report = profile_contract_inputs(contract, working_inputs, params=qc_params)
    apply_duplicate_gene_policy(
        report, contract=contract, inputs=working_inputs, params=qc_params
    )
    if report["status"] == "ok":
        req_blocked = _check_subset_requirements(working_inputs)
        if req_blocked is not None:
            return req_blocked
        try:
            qc = evaluate_pre_analysis_qc(
                contract, working_inputs, qc_params, expression_scale=expression_scale
            )
        except Exception as exc:  # QC failures must be observable
            qc = None
            qc_error = f"{type(exc).__name__}: {exc}"
        else:
            qc_error = None
        if qc is not None and not qc.ok:
            question = _qc_block_question(qc)
            if selection:
                question = _selection_notice(question)
            return {
                "status": "blocked",
                "report": report,
                "records": list(selection_records),
                "paths": {},
                "question": question,
                "pre_qc": qc.to_dict(),
                **({"selection": selection_info or selection} if selection else {}),
                **(
                    {"column_mapping": column_mapping_info}
                    if column_mapping_info else {}
                ),
            }
        result = {
            "status": "adapted" if selection_records else "ok",
            "report": report,
            "recheck": report,
            "records": list(selection_records),
            "paths": {
                rec["input"]: rec["output"] for rec in selection_records
            },
            "question": None,
            "pre_qc": qc.to_dict() if qc is not None else None,
            "pre_qc_error": qc_error,
        }
        if selection_info is not None:
            result["selection"] = selection_info
        if column_mapping_info is not None:
            result["column_mapping"] = column_mapping_info
        return result
    if report["status"] == "blocked":
        original_report = report
        original_question = report["question"]
        # Missing values, duplicate samples and blank groups are scientific /
        # data-integrity defects that require a user decision; never let an
        # automatic adaptation plan mask them by dropping affected rows/columns.
        llm_plan = None if _has_data_quality_block(report) else _llm_propose_plan(
            contract, working_inputs, report, provider
        )
        if llm_plan:
            try:
                llm_records = execute_adaptation(llm_plan, working_inputs, out_dir)
                mapping = {str(key): str(value) for key, value in working_inputs.items()}
                for record in llm_records:
                    mapping[record["input"]] = record["output"]
                combined_records = list(selection_records) + list(llm_records)
                recheck = profile_contract_inputs(contract, mapping)
                if recheck["status"] == "ok":
                    for record in llm_records:
                        entry = (original_report.get("inputs") or {}).get(
                            record["input"]
                        ) or {}
                        details = [
                            str(issue.get("message"))
                            for issue in entry.get("issues") or []
                            if issue.get("severity") in ("adapt", "warn")
                            and issue.get("message")
                        ]
                        if details:
                            record["details"] = details
                    req_blocked = _check_subset_requirements(
                        mapping, records=combined_records
                    )
                    if req_blocked is not None:
                        return req_blocked
                    qc_result = _finalize_adapted_qc(
                        contract, mapping, combined_records, qc_params, expression_scale
                    )
                    if qc_result.get("blocked"):
                        if selection:
                            qc_result["question"] = _selection_notice(
                                qc_result.get("question")
                                or "执行前科学 QC 阻断。"
                            )
                            qc_result["selection"] = selection_info or selection
                        if column_mapping_info is not None:
                            qc_result["column_mapping"] = column_mapping_info
                        return qc_result
                    result = {
                        "status": "adapted",
                        "report": original_report,
                        "recheck": recheck,
                        "records": combined_records,
                        "paths": {
                            record["input"]: record["output"]
                            for record in combined_records
                        },
                        "question": None,
                        "llm_planned": True,
                        **{k: v for k, v in qc_result.items() if k in ("pre_qc", "pre_qc_error")},
                    }
                    if selection_info is not None:
                        result["selection"] = selection_info
                    if column_mapping_info is not None:
                        result["column_mapping"] = column_mapping_info
                    return result
            except (AdapterError, OSError, ValueError):
                pass
        return {
            "status": "blocked",
            "report": original_report,
            "records": list(selection_records),
            "paths": {},
            "question": (
                _selection_notice(original_question)
                if selection and original_question
                else original_question
            ),
            "advice": original_report.get("advice") or [],
            **({"selection": selection_info or selection} if selection else {}),
            **(
                {"column_mapping": column_mapping_info}
                if column_mapping_info else {}
            ),
        }
    plans = {
        key: item.get("plan") or []
        for key, item in report["inputs"].items()
    }
    try:
        records = execute_adaptation(plans, working_inputs, out_dir)
    except (AdapterError, OSError, ValueError) as exc:
        return {
            "status": "blocked",
            "report": report,
            "records": list(selection_records),
            "paths": {},
            "question": f"输入自动适配失败：{exc}",
            **(
                {"column_mapping": column_mapping_info}
                if column_mapping_info else {}
            ),
        }
    for record in records:
        entry = (report.get("inputs") or {}).get(record["input"]) or {}
        details = [
            str(issue.get("message"))
            for issue in entry.get("issues") or []
            if issue.get("severity") in ("adapt", "warn") and issue.get("message")
        ]
        if details:
            record["details"] = details
    combined_records = list(selection_records) + list(records)
    mapping = {str(key): str(value) for key, value in working_inputs.items()}
    for record in combined_records:
        mapping[record["input"]] = record["output"]
    recheck = profile_contract_inputs(contract, mapping)
    if recheck["status"] != "ok":
        question = recheck.get("question") or (
            "输入适配后的文件仍未通过技能输入校验，请检查原始数据格式。"
        )
        return {
            "status": "blocked",
            "report": recheck,
            "records": combined_records,
            "paths": {},
            "question": question,
            **(
                {"column_mapping": column_mapping_info}
                if column_mapping_info else {}
            ),
        }
    req_blocked = _check_subset_requirements(mapping, records=combined_records)
    if req_blocked is not None:
        return req_blocked
    qc_result = _finalize_adapted_qc(
        contract, mapping, combined_records, qc_params, expression_scale
    )
    if qc_result.get("blocked"):
        if selection:
            qc_result["question"] = _selection_notice(
                qc_result.get("question") or "执行前科学 QC 阻断。"
            )
            qc_result["selection"] = selection_info or selection
        if column_mapping_info is not None:
            qc_result["column_mapping"] = column_mapping_info
        return qc_result
    result = {
        "status": "adapted",
        "report": report,
        "recheck": recheck,
        "records": combined_records,
        "paths": {
            record["input"]: record["output"]
            for record in combined_records
        },
        "question": None,
        **{k: v for k, v in qc_result.items() if k in ("pre_qc", "pre_qc_error")},
    }
    if selection_info is not None:
        result["selection"] = selection_info
    if column_mapping_info is not None:
        result["column_mapping"] = column_mapping_info
    return result


def _finalize_adapted_qc(
    contract: SkillContract,
    mapping: dict[str, str],
    records: list[dict[str, Any]],
    params: dict[str, Any] | None,
    expression_scale: str | None,
) -> dict[str, Any]:
    """Run pre-analysis QC on the final (adapted) input mapping."""
    try:
        qc = evaluate_pre_analysis_qc(
            contract, mapping, params, expression_scale=expression_scale
        )
    except Exception as exc:
        return {
            "blocked": False,
            "pre_qc": None,
            "pre_qc_error": f"{type(exc).__name__}: {exc}",
        }
    result: dict[str, Any] = {
        "blocked": False,
        "pre_qc": qc.to_dict() if qc is not None else None,
        "pre_qc_error": None,
    }
    if qc is not None and not qc.ok:
        result.update({
            "blocked": True,
            "status": "blocked",
            "report": {"status": "blocked", "inputs": {}, "question": None},
            "records": records,
            "paths": {},
            "question": _qc_block_question(qc),
            "pre_qc": qc.to_dict(),
        })
    return result
