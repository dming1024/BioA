"""Deterministic dataset profiler (Roadmap Phase 1.3).

``DataProfiler.inspect(path)`` observes a tabular file and returns a
``ProfileResult`` describing structure, candidate Data Profiles and data
quality signals.  Recognition results are *evidence*, never facts: scale and
experimental-design fields are only hints and must be confirmed by the user
(see ``DatasetSpec`` / ``DataInterviewer``).

No LLM is used here.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from bioa.data.profiles import DataProfile, get_profile, list_profiles
from bioa.data.table_io import probe_table

_NA = {"", "na", "nan", "null", "none", "n/a", "n/a.", "nat", "#n/a", "inf", "-inf", "+inf", "infinity"}
_ENSEMBL_RE = re.compile(r"^ENS[A-Z]*G\d{6,}(?:\.\d+)?$", re.IGNORECASE)
_ENTREZ_RE = re.compile(r"^\d+$")
_SYMBOL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_\-\.@]*$")
_SAMPLE_LIKE_RE = re.compile(
    r"^(?:sample[_-]?\d+|s\d+|gsm\d+|tcga-[a-z0-9-]+"
    r"|(?:ctrl|control|trt|treat|treated|drug|case|patient|mouse|rep)[_-]?\d+"
    r"|p\d+(?:[_-][a-z0-9]+)?"
    r"|[a-z]{1,4}[-_.]\d+[a-z]?"
    r"|[a-z]+[_-](?:ctrl|control|trt|treat|treated|drug|case)\d*)$",
    re.IGNORECASE,
)
_GROUP_LIKE_NAMES = {
    "group", "condition", "treatment", "class", "status", "type", "label",
    "phenotype", "分组", "组别", "处理", "条件", "sampletype", "tissue",
}
# Column headers that describe table metrics/annotations rather than samples.
_FEATURE_HEADER_NAMES = {
    "gene", "genes", "geneid", "gene_id", "symbol", "feature", "featureid",
    "id", "ensembl", "ensemblid", "ensemblgeneid", "entrez", "entrezid",
    "probe", "probeid",
}
_METRIC_COLUMN_NAMES = {
    "gene", "genes", "geneid", "gene_id", "gene_name", "symbol", "feature",
    "id", "ensembl", "ensemblid", "ensemblgeneid", "entrez", "entrezid",
    "logfc", "log2fc", "log2foldchange", "logfoldchange", "lfc",
    "pvalue", "p_value", "pval", "p", "praw", "padj", "p_adj", "padjust",
    "adjp", "fdr", "qvalue", "qval", "adjpvalue", "aveexpr", "stat", "b",
    "basemean", "basemean", "chromosome", "chr", "start", "end", "strand",
    "length", "biotype", "description", "count", "gene_count", "overlap_size",
    "size", "ngenes", "term", "pathway", "name", "sample", "sampleid",
    "sample_id", "group", "condition", "treatment", "class", "status",
    "type", "label", "phenotype", "os_time", "os.time", "os.status", "time",
    "event", "survival_time", "futime", "vital_status", "drug", "response",
}


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def _is_blank(cell: str) -> bool:
    return (cell or "").strip().lower() in _NA


def _parse_float(cell: str) -> float | None:
    if _is_blank(cell):
        return None
    try:
        value = float(cell.strip())
    except ValueError:
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    return value


class ProfileResult(BaseModel):
    path: str
    format: str = "txt"
    encoding: str | None = None
    delimiter: str | None = None
    header_row: int = 0
    n_rows: int = 0
    n_rows_sampled: int = 0
    truncated: bool = False
    n_cols: int = 0
    header: list[str] = Field(default_factory=list)

    orientation: str = "table"  # features_x_samples | samples_x_features | table
    feature_column: str | None = None
    feature_column_index: int | None = None
    sample_columns: list[str] = Field(default_factory=list)
    metadata_columns: list[str] = Field(default_factory=list)
    numeric_columns: list[str] = Field(default_factory=list)
    column_profiles: list[dict[str, Any]] = Field(default_factory=list)

    candidate_profiles: list[dict[str, Any]] = Field(default_factory=list)
    data_type: str | None = None

    missing_cells: int = 0
    missing_ratio: float = 0.0
    duplicate_rows: int = 0
    duplicate_feature_ids: int = 0
    feature_examples: list[str] = Field(default_factory=list)
    gene_id_type: str = "unknown"

    numeric_min: float | None = None
    numeric_max: float | None = None
    has_negative: bool = False
    integer_ratio: float | None = None
    all_integer: bool | None = None
    expression_scale_hint: str | None = None
    scale_evidence: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    issues: list[dict[str, Any]] = Field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()

    @property
    def numeric_columns_used(self) -> list[str]:
        if self.orientation == "features_x_samples":
            return list(self.sample_columns)
        return list(self.numeric_columns)

    def numeric_values(self, header: list[str], rows: list[list[str]]) -> list[float]:
        cols = self.numeric_columns_used
        if not cols:
            return []
        idxs = [header.index(c) for c in cols if c in header]
        values: list[float] = []
        for row in rows[:2000]:
            for i in idxs:
                if i < len(row):
                    value = _parse_float(row[i])
                    if value is not None:
                        values.append(value)
        return values


class DataProfiler:
    """Deterministic profiler for tabular datasets."""

    def __init__(self, *, max_rows: int = 200, sample_hints: list[str] | None = None):
        self.max_rows = max_rows
        self.sample_hints = list(sample_hints or [])

    # -- public API --------------------------------------------------------
    def inspect(self, path: str | Path) -> ProfileResult:
        source = Path(path)
        probe = probe_table(source, max_rows=self.max_rows + 1)
        header = probe["header"]
        rows = probe["rows"]
        truncated = len(rows) > self.max_rows
        if truncated:
            rows = rows[: self.max_rows]
        if probe["format"] == "xlsx" and not header:
            pass
        result = ProfileResult(
            path=str(source.resolve()),
            format=probe["format"],
            encoding=probe["encoding"],
            delimiter=probe["delimiter"],
            header_row=0,
            n_cols=len(header),
            n_rows=len(rows),
            n_rows_sampled=len(rows),
            truncated=truncated,
            header=list(header),
        )
        if not header:
            result.warnings.append("文件为空或无法解析出表头")
            result.issues.append({"code": "empty_table", "severity": "block", "message": "空表格"})
            return result
        result.column_profiles = profile_columns(header, rows)
        if len(set(header)) != len(header):
            dupes = [h for h, n in Counter(header).items() if n > 1]
            result.warnings.append(f"表头存在重复列名：{dupes[:5]}")
            result.issues.append({"code": "duplicate_headers", "severity": "warn", "message": f"重复列名 {dupes[:5]}"})

        self._profile_structure(result, header, rows)
        self._profile_numeric(result, header, rows)
        self._profile_features(result, header, rows)
        self._classify(result, header, rows)
        return result

    def profile_matrix_values(
        self, header: list[str], rows: list[list[str]]
    ) -> ProfileResult:
        """Profile already-loaded rows (used for in-memory transformed data)."""
        result = ProfileResult(
            path="<memory>", header=list(header), n_cols=len(header),
            n_rows=len(rows), n_rows_sampled=len(rows),
        )
        if not header:
            return result
        result.column_profiles = profile_columns(header, rows)
        self._profile_structure(result, header, rows)
        self._profile_numeric(result, header, rows)
        self._profile_features(result, header, rows)
        self._classify(result, header, rows)
        return result

    # -- internal steps ----------------------------------------------------
    def _profile_structure(self, result: ProfileResult, header: list[str], rows: list[list[str]]) -> None:
        n_rows = len(rows)
        if n_rows == 0:
            result.warnings.append("表格没有数据行")
            return
        # Column numeric ratio
        col_numeric_ratio: dict[int, float] = {}
        for j in range(len(header)):
            values = [row[j] for row in rows if j < len(row) and not _is_blank(row[j])]
            if not values:
                col_numeric_ratio[j] = 0.0
                continue
            numeric = sum(1 for v in values if _parse_float(v) is not None)
            col_numeric_ratio[j] = numeric / len(values)
        result.numeric_columns = [header[j] for j in range(len(header)) if col_numeric_ratio.get(j, 0) >= 0.6]

        first_numeric = col_numeric_ratio.get(0, 0.0) >= 0.8 if header else False
        rest_numeric_cols = [j for j in range(1, len(header)) if col_numeric_ratio.get(j, 0) >= 0.8]
        rest_non_numeric = [j for j in range(1, len(header)) if col_numeric_ratio.get(j, 0) < 0.2]
        header_rest = header[1:]
        metric_headers = {_norm(h) for h in header_rest if _norm(h) in {_norm(m) for m in _METRIC_COLUMN_NAMES}}
        gene_like_header = sum(
            1 for h in header_rest
            if _norm(h) not in {_norm(m) for m in _METRIC_COLUMN_NAMES} and _looks_like_gene_id(h)
        )
        row_ids = [row[0] for row in rows[:20] if row]
        sample_like_rows = sum(1 for r in row_ids if _SAMPLE_LIKE_RE.match(r.strip())) + sum(
            1 for r in row_ids if r.strip() in self.sample_hints
        )

        # Orientation: samples × features (gene ids across header, sample ids down first column)
        if (
            not first_numeric
            and header_rest
            and len(rest_numeric_cols) >= max(1, len(header_rest) - len(metric_headers))
            and not metric_headers
            and len(header_rest) >= 2
            and gene_like_header >= max(2, int(0.6 * len(header_rest)))
            and sample_like_rows >= max(1, int(0.5 * len(row_ids)))
        ):
            result.orientation = "samples_x_features"
            result.feature_column = header[0]
            result.feature_column_index = 0
            result.sample_columns = [row[0] for row in rows if row]
            result.metadata_columns = []
            return

        # Orientation: features × samples (first column ids, remaining mostly numeric, no metric columns)
        feature_header = bool(header) and _norm(header[0]) in {_norm(f) for f in _FEATURE_HEADER_NAMES}
        # A transposed matrix (samples as rows, features across the header) can
        # look similar when its sample IDs are not recognised by the sample
        # regex (e.g. GEO titles like ``ST-1``).  Never treat feature-like
        # column headers with fewer rows than columns as genes-as-rows.
        header_gene_like = gene_like_header >= max(2, int(0.6 * len(header_rest))) if header_rest else False
        shape_is_transposed = bool(header_rest) and len(rows) < len(header_rest)
        # An explicit feature header (gene/feature/id) means columns are
        # samples by declaration; short broad sample-panel matrices (e.g. 2
        # genes × 6 samples T1..C3) must not be mistaken for transposed data.
        likely_transposed = (
            header_gene_like and shape_is_transposed and not feature_header
        )
        if (
            (not first_numeric or feature_header)
            and rest_numeric_cols
            and not metric_headers
            and not likely_transposed
            and len(rest_numeric_cols) >= len(rest_non_numeric)
            and len(rest_numeric_cols) >= max(1, len(header) - 1 - len(rest_non_numeric))
            and (
                sample_like_rows >= 0
            )
        ):
            # Reject generic tables whose headers look like group/annotation columns
            group_like_norm = {_norm(g) for g in _GROUP_LIKE_NAMES}
            header_groups = sum(1 for h in header_rest if _norm(h) in group_like_norm)
            if header_groups == 0:
                numeric_idx = set(rest_numeric_cols)
                result.orientation = "features_x_samples"
                result.feature_column_index = 0
                result.feature_column = header[0]
                result.sample_columns = [header[j] for j in rest_numeric_cols]
                result.metadata_columns = [
                    header[j] for j in range(1, len(header)) if j not in numeric_idx
                ]
                return
        result.orientation = "table"
        result.metadata_columns = [h for h in header if h not in result.numeric_columns]

    def _profile_numeric(self, result: ProfileResult, header: list[str], rows: list[list[str]]) -> None:
        if result.orientation == "features_x_samples":
            col_names = result.sample_columns
        elif result.orientation == "samples_x_features":
            # values are numeric cells across columns; use header[1:] candidates
            col_names = [h for h in header if _parse_float(str(h)) is None]
            col_names = []
            # Transposed: sample rows x gene columns; count numerics in columns 1..n
            cell_cols = list(range(1, len(header)))
            values: list[float] = []
            missing = 0
            total = 0
            for row in rows:
                for j in cell_cols:
                    total += 1
                    if j >= len(row) or _is_blank(row[j]):
                        missing += 1
                        continue
                    v = _parse_float(row[j])
                    if v is None:
                        missing += 1
                    else:
                        values.append(v)
            result.missing_cells = missing
            result.missing_ratio = round(missing / total, 4) if total else 0.0
            self._apply_scale_evidence(result, values)
            return
        else:
            col_names = result.numeric_columns

        values = []
        missing = 0
        total = 0
        for row in rows:
            for c in col_names:
                j = header.index(c)
                total += 1
                if j >= len(row) or _is_blank(row[j]):
                    missing += 1
                    continue
                v = _parse_float(row[j])
                if v is None:
                    # non-numeric in a numeric column counts as missing-ish
                    missing += 1
                else:
                    values.append(v)
        # Also count non-numeric columns' blanks? Keep numeric-focused ratio.
        result.missing_cells = missing
        result.missing_ratio = round(missing / total, 4) if total else 0.0
        if result.orientation == "table":
            all_cells = 0
            all_missing = 0
            for row in rows:
                for cell in row:
                    all_cells += 1
                    if _is_blank(cell):
                        all_missing += 1
            result.missing_cells = all_missing
            result.missing_ratio = round(all_missing / all_cells, 4) if all_cells else 0.0
        self._apply_scale_evidence(result, values)

    @staticmethod
    def _apply_scale_evidence(result: ProfileResult, values: list[float]) -> None:
        if not values:
            result.scale_evidence = {"n_values": 0}
            result.expression_scale_hint = None
            return
        vmin = min(values)
        vmax = max(values)
        integers = sum(1 for v in values if abs(v - round(v)) < 1e-9)
        ratio = integers / len(values)
        negatives = sum(1 for v in values if v < 0)
        result.numeric_min = vmin
        result.numeric_max = vmax
        result.has_negative = negatives > 0
        result.integer_ratio = round(ratio, 4)
        result.all_integer = ratio >= 0.999
        evidence: dict[str, Any] = {
            "n_values": len(values),
            "min": vmin,
            "max": vmax,
            "integer_ratio": round(ratio, 4),
            "has_negative": negatives > 0,
            "n_negative": negatives,
        }
        hint: str | None = None
        if negatives > 0:
            hint = "log_or_normalized"
            evidence["reason"] = "存在负值，通常是 log 转换或中心化后的表达矩阵"
        elif ratio >= 0.999 and vmax >= 50:
            hint = "counts_like"
            evidence["reason"] = "全部为非负整数且最大值较大，可能为原始 counts（需用户确认）"
        elif ratio >= 0.999 and vmax < 50:
            hint = "integer_ambiguous"
            evidence["reason"] = "非负整数但数值范围较小，可能是 counts 也可能为其他整数化表达"
        elif ratio < 0.999 and vmax <= 30:
            hint = "log_like"
            evidence["reason"] = "含小数且范围较小，疑似 log 转换后的表达值"
        else:
            hint = "continuous_nonnegative"
            evidence["reason"] = "非负连续值，可能为 TPM/FPKM 等标准化表达"
        result.expression_scale_hint = hint
        result.scale_evidence = evidence

    def _profile_features(self, result: ProfileResult, header: list[str], rows: list[list[str]]) -> None:
        ids: list[str] = []
        if result.orientation == "features_x_samples" and rows:
            ids = [row[0].strip() for row in rows if row and not _is_blank(row[0])]
        elif result.orientation == "samples_x_features":
            # genes are in header (row orientation transposed): header[1:]
            ids = [h.strip() for h in header[1:] if not _is_blank(h)]
        if ids:
            counts = Counter(ids)
            result.duplicate_feature_ids = sum(n - 1 for n in counts.values() if n > 1)
            if result.duplicate_feature_ids:
                result.issues.append({
                    "code": "duplicate_feature_ids", "severity": "warn",
                    "message": f"存在 {result.duplicate_feature_ids} 个重复特征 ID",
                })
            result.feature_examples = ids[:5]
            result.gene_id_type = _classify_id_type(ids)
            if result.gene_id_type == "ensembl":
                result.warnings.append("特征 ID 为 Ensembl 格式（含版本号时注意与注释文件匹配）")
        # duplicate rows
        seen: Counter[tuple[str, ...]] = Counter(tuple(r) for r in rows)
        result.duplicate_rows = sum(n - 1 for n in seen.values() if n > 1)

    def _classify(self, result: ProfileResult, header: list[str], rows: list[list[str]]) -> None:
        candidates: list[dict[str, Any]] = []
        for profile in list_profiles(include_legacy=False):
            score, reasons = _score_profile(profile, result, header, rows)
            if score > 0:
                candidates.append({"name": profile.name, "score": round(score, 3), "reasons": reasons})
        candidates.sort(key=lambda c: (-c["score"], c["name"]))
        result.candidate_profiles = candidates
        if candidates:
            result.data_type = candidates[0]["name"]
        # Non-negative value issue for counts-like interpretation
        if result.orientation == "features_x_samples" and result.has_negative:
            result.issues.append({
                "code": "negative_values", "severity": "warn",
                "message": "表达矩阵存在负值（通常为 log 转换或标准化数据），不能作为原始 counts 输入",
            })
        if result.missing_cells and result.missing_ratio > 0:
            result.issues.append({
                "code": "missing_values", "severity": "warn",
                "message": f"存在缺失值（约 {result.missing_ratio:.1%}）",
            })


def profile_columns(header: list[str], rows: list[list[str]]) -> list[dict[str, Any]]:
    """Deterministic per-column profiles for already-loaded rows.

    Shared by ``DataProfiler`` (matrix files) and metadata/group table
    understanding so both report the same column statistics.  Only the
    provided (possibly sampled) rows are observed: ``missing_ratio`` is
    relative to those observed rows.
    """
    profiles: list[dict[str, Any]] = []
    n_rows = len(rows)
    for idx, name in enumerate(header):
        non_null: list[str] = []
        for row in rows:
            cell = row[idx] if idx < len(row) else ""
            if _is_blank(cell):
                continue
            non_null.append(cell.strip())
        n_non_null = len(non_null)
        n_missing = n_rows - n_non_null
        numeric_values: list[float] = []
        for cell in non_null:
            value = _parse_float(cell)
            if value is not None:
                numeric_values.append(value)
        numeric_ratio = round(len(numeric_values) / n_non_null, 4) if n_non_null else 0.0
        n_unique = len(set(non_null))
        vmin: float | None = None
        vmax: float | None = None
        all_integer: bool | None = None
        if numeric_values:
            vmin = min(numeric_values)
            vmax = max(numeric_values)
            int_ratio = sum(
                1 for v in numeric_values if abs(v - round(v)) < 1e-9
            ) / len(numeric_values)
            all_integer = int_ratio >= 0.999
        if n_non_null == 0:
            dtype = "unknown"
        elif numeric_ratio >= 0.6:
            dtype = "integer" if all_integer else "numeric"
        elif n_unique <= 20 and n_unique <= max(2, int(0.5 * n_non_null)):
            dtype = "categorical"
        else:
            dtype = "text"
        profiles.append({
            "name": name,
            "index": idx,
            "dtype": dtype,
            "n_non_null": n_non_null,
            "n_missing": n_missing,
            "missing_ratio": round(n_missing / n_rows, 4) if n_rows else 0.0,
            "n_unique": n_unique,
            "numeric_ratio": numeric_ratio,
            "min": vmin,
            "max": vmax,
            "all_integer": all_integer,
            "sample_values": list(dict.fromkeys(non_null))[:5],
        })
    return profiles


def _looks_like_gene_id(text: str) -> bool:
    t = (text or "").strip()
    if not t or _norm(t) in {_norm(m) for m in _METRIC_COLUMN_NAMES}:
        return False
    if _SAMPLE_LIKE_RE.match(t):
        return False
    if _numeric_or_dotted(t):
        return False
    return bool(_ENSEMBL_RE.match(t) or _SYMBOL_RE.match(t))


def _numeric_or_dotted(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def _classify_id_type(ids: list[str]) -> str:
    sample = [i for i in ids[:500] if i]
    if not sample:
        return "unknown"
    ens = sum(1 for i in sample if _ENSEMBL_RE.match(i))
    ent = sum(1 for i in sample if _ENTREZ_RE.match(i))
    sym = sum(
        1 for i in sample
        if _SYMBOL_RE.match(i) and not _ENTREZ_RE.match(i) and not _ENSEMBL_RE.match(i)
    )
    n = len(sample)
    hits = [name for name, c in (("ensembl", ens), ("entrez", ent), ("symbol", sym)) if c / n >= 0.6]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        return "mixed"
    if ens / n > 0.1:
        return "mixed"
    return "unknown"


def _column_match(header: list[str], aliases: list[str]) -> str | None:
    norm_map = {_norm(h): h for h in header}
    for alias in aliases:
        key = _norm(alias)
        if key in norm_map:
            return norm_map[key]
    for alias in aliases:
        key = _norm(alias)
        for nh, original in norm_map.items():
            if key and (nh == key or (nh.startswith(key) and len(key) >= 4)) and len(key) >= 3:
                return original
    return None


def _score_profile(
    profile: DataProfile, result: ProfileResult, header: list[str], rows: list[list[str]]
) -> tuple[float, list[str]]:
    schema = profile.schema
    reasons: list[str] = []
    score = 0.0

    if profile.kind == "matrix":
        if result.orientation not in ("features_x_samples", "samples_x_features"):
            return 0.0, []
        if len(result.sample_columns) < 1:
            return 0.0, []
        score += 2.0
        reasons.append("matrix layout")
        scale_sem = (schema.get("semantics") or {}).get("scale")
        vals = [v for v in [result.numeric_min, result.numeric_max] if v is not None]
        if profile.name == "counts_matrix":
            if result.has_negative or result.all_integer is False:
                return 0.0, []
            if result.all_integer and result.numeric_min is not None and result.numeric_min >= 0:
                score += 3.0
                reasons.append("non-negative integers")
            elif result.integer_ratio is not None and result.integer_ratio >= 0.9:
                score += 1.0
                reasons.append("mostly integers")
        elif profile.name == "expression_matrix":
            if result.orientation in ("features_x_samples", "samples_x_features"):
                score += 2.5
                reasons.append("numeric gene × sample matrix")
            if scale_sem == "declared":
                score += 0.5
        elif profile.name == "expression_source":
            score += 1.0
        return score, reasons

    if profile.kind == "table":
        if result.orientation != "table":
            return 0.0, []
        aliases = schema.get("column_aliases") or {}
        required = schema.get("required_columns") or []
        matched = 0
        total_required = max(1, len(required))
        for canonical in required:
            if _column_match(header, aliases.get(canonical, [canonical])):
                matched += 1
                reasons.append(f"column {canonical}")
        if required and matched < len(required):
            # allow partial single-col gene_list
            if profile.name != "gene_list":
                return 0.0, []
            if profile.name == "gene_list" and len(header) == 1 and result.orientation == "table":
                score += 1.0
                reasons.append("single identifier column")
        elif required:
            score += 2.0 + 2.0 * (matched / total_required)
        # structure bonuses
        if profile.name == "gene_list":
            if len(header) == 1 and rows:
                score += 2.0
            elif result.orientation == "features_x_samples":
                return 0.0, []
            else:
                score -= 1.0
        if profile.name == "sample_metadata":
            cols = [h.lower() for h in header]
            if any(c in _GROUP_LIKE_NAMES or _norm(c) in {_norm(g) for g in _GROUP_LIKE_NAMES} for c in cols):
                score += 0.5
            if len(rows) < 2:
                score -= 1.0
        if profile.name == "de_result":
            p_cols = [c for c in ("pvalue", "padj")]
            for canonical in p_cols:
                col = _column_match(header, aliases.get(canonical, [canonical]))
                if col:
                    idx = header.index(col)
                    vals = [_parse_float(r[idx]) for r in rows[:200] if idx < len(r)]
                    vals = [v for v in vals if v is not None]
                    if vals and all(0 <= v <= 1 for v in vals):
                        score += 0.5
                    elif vals:
                        score -= 1.0
        if profile.name == "survival_data" and len(rows) >= 2:
            pass
        if profile.name == "enrichment_result":
            pass
        if profile.name == "clinical_table":
            if result.orientation == "table" and len(header) >= 2:
                score += 0.5
                reasons.append("generic clinical table")
            else:
                return 0.0, []
        if profile.name == "generic_table":
            score += 0.1
        return score, reasons

    # text profiles: gmt / series_matrix
    if profile.name == "gmt":
        return 0.0, []
    return 0.0, []
