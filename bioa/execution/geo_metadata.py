"""Helpers for GEO series matrix metadata and derived sample group tables.

Many GEO Series provide expression values only as supplementary files (the
series matrix contains sample metadata and an empty expression table).  These
helpers parse the ``!Sample_*`` metadata deterministically and can derive a
``sample,group`` table aligned to a supplementary counts matrix.
"""

from __future__ import annotations

import csv
import gzip
import re
from collections import Counter
from pathlib import Path
from typing import Any

from bioa.execution.adapters import open_text, read_table_sample


def _open_text(path: str | Path):
    return open_text(path)


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1]
    return value.strip()


def _parse_meta_values(line: str) -> list[str]:
    parts = line.rstrip("\r\n").split("\t")
    if len(parts) < 2:
        return []
    return [_strip_quotes(p) for p in parts[1:]]


def _norm_text(value: str | None) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (value or "").strip().lower())


def _load_characteristics(lines: list[tuple[str, list[str]]], n_samples: int) -> tuple[dict[str, list[str]], list[str]]:
    fields: dict[str, list[str | None]] = {}
    order: list[str] = []
    for idx, (_, values) in enumerate(lines, start=1):
        if len(values) < n_samples:
            values = values + [""] * (n_samples - len(values))
        values = values[:n_samples]
        has_colon = [":" in v for v in values]
        cell_keys = [
            v.split(":", 1)[0].strip() if has_colon[i] else ""
            for i, v in enumerate(values)
        ]
        keys_in_line = []
        for key in cell_keys:
            if key and key not in keys_in_line:
                keys_in_line.append(key)
        parsed_values = [
            v.split(":", 1)[1].strip() if has_colon[i] else v.strip()
            for i, v in enumerate(values)
        ]
        if not keys_in_line:
            key = f"characteristics_ch1_{idx}"
            if key not in fields:
                fields[key] = [None] * n_samples
                order.append(key)
            for i, val in enumerate(parsed_values):
                if val and fields[key][i] is None:
                    fields[key][i] = val
        elif len(keys_in_line) == 1:
            key = keys_in_line[0]
            if key not in fields:
                fields[key] = [None] * n_samples
                order.append(key)
            for i, val in enumerate(parsed_values):
                if val and fields[key][i] is None:
                    fields[key][i] = val
        else:
            for key in keys_in_line:
                if key not in fields:
                    fields[key] = [None] * n_samples
                    order.append(key)
            for key in keys_in_line:
                for i, ck in enumerate(cell_keys):
                    if ck == key:
                        val = parsed_values[i]
                        if val:
                            fields[key][i] = val
    return ({k: [v or "" for v in vals] for k, vals in fields.items()}, order)


def parse_series_matrix(path: str | Path) -> dict[str, Any]:
    """Parse sample metadata and detect whether the expression table has rows."""
    meta_lines: list[tuple[str, list[str]]] = []
    header_line: str | None = None
    has_expression = False
    in_table = False
    saw_table_header = False
    try:
        with _open_text(path) as fh:
            for raw in fh:
                line = raw.rstrip("\r\n")
                if not in_table:
                    if line.startswith("!series_matrix_table_begin"):
                        in_table = True
                        continue
                    if line.startswith("!Sample_"):
                        key = line.split("\t", 1)[0].strip()
                        meta_lines.append((key, _parse_meta_values(line)))
                else:
                    if not line.strip():
                        continue
                    if line.startswith("!series_matrix_table_end"):
                        break
                    if not saw_table_header:
                        header_line = line
                        saw_table_header = True
                        continue
                    # First non-marker row after the header means expression data exists.
                    has_expression = True
                    break
    except OSError:
        return {}

    keys = [k for k, _ in meta_lines]
    first_meta = lambda key: next((vals for k, vals in meta_lines if k == key), None)
    geo_acc = first_meta("!Sample_geo_accession")
    titles = first_meta("!Sample_title")
    source_names = first_meta("!Sample_source_name_ch1")

    table_samples: list[str] = []
    if header_line:
        parts = [_strip_quotes(p) for p in header_line.split("\t")]
        table_samples = [p for p in parts[1:] if p]

    n_samples = len(geo_acc or titles or table_samples or [])
    if n_samples == 0:
        return {}
    char_lines = [(k, v) for k, v in meta_lines if k == "!Sample_characteristics_ch1"]
    characteristics, field_order = _load_characteristics(char_lines, n_samples)
    return {
        "path": str(Path(path)),
        "sample_ids": geo_acc or table_samples or titles or [],
        "titles": titles or [],
        "source_names": source_names or [],
        "table_samples": table_samples,
        "characteristics": characteristics,
        "field_order": field_order,
        "n_samples": n_samples,
        "has_expression": has_expression,
    }


_GROUP_FIELD_KEYWORDS: tuple[tuple[tuple[str, ...], float], ...] = (
    (("cancer", "tumor", "tumour", "carcinoma"), 6.0),
    (("diagnosis", "disease", "phenotype", "condition", "status"), 5.0),
    (("group", "分组", "组别"), 6.0),
    (("treatment", "response", "arm"), 4.0),
    (("tissue", "source", "organ"), 3.0),
    (("type", "subtype", "class"), 2.5),
    (("stage", "grade"), 1.5),
    (("smoking", "sex", "gender", "age"), 1.0),
)


def _is_mostly_numeric(values: list[str]) -> bool:
    vals = [str(v).strip() for v in values if str(v).strip()]
    if not vals:
        return False
    numeric = 0
    for value in vals:
        try:
            float(value)
            numeric += 1
        except ValueError:
            pass
    return numeric / len(vals) >= 0.8


def infer_group_field(meta: dict[str, Any]) -> tuple[str | None, str]:
    """Heuristically pick the most plausible grouping column.

    Returns ``(field, rationale)``.  Only metadata with clean, categorical
    values is considered: constant fields, sample-identifier fields and
    numeric measurements (age, SUVmax, ...) are ignored.  This is used to
    propose a default group_field during skill handoff; the proposal still
    requires explicit user confirmation before execution.
    """
    chars: dict[str, list[str]] = meta.get("characteristics") or {}
    n_samples = int(meta.get("n_samples") or 0)
    scored: list[tuple[float, str, str]] = []
    for field in meta.get("field_order") or []:
        vals = [str(v).strip() for v in chars.get(field, []) if str(v).strip()]
        if len(vals) < max(2, n_samples):
            # Missing values would make the group table incomplete.
            continue
        distinct = sorted(set(vals))
        n_distinct = len(distinct)
        if n_distinct < 2:
            continue
        # Look like a unique sample/subject identifier.
        if n_distinct >= max(2, int(0.8 * len(vals))):
            continue
        if _is_mostly_numeric(vals):
            continue
        counts = Counter(vals)
        name = field.lower()
        score = 0.0
        why: list[str] = []
        for keywords, weight in _GROUP_FIELD_KEYWORDS:
            hit = next((k for k in keywords if k in name), None)
            if hit is not None:
                score += weight
                why.append(f"字段名含 {hit!r}")
        for bad in ("id", "subject", "patient", "sample"):
            if bad in name:
                score -= 6.0
        if n_distinct == 2:
            score += 4.0
            why.append("2 个分组")
        elif n_distinct == 3:
            score += 2.5
            why.append("3 个分组")
        elif n_distinct <= 6:
            score += 1.0
            why.append(f"{n_distinct} 个分组")
        else:
            score -= 4.0
        top_ratio = max(counts.values()) / len(vals)
        if top_ratio > 0.9:
            score -= 2.0
        if min(counts.values()) < 2:
            score -= 1.0
        if score <= 0:
            continue
        summary = "、".join(f"{k}({v})" for k, v in counts.most_common(6))
        scored.append((score, field, f"{'；'.join(why)}: {summary}"))
    if not scored:
        return None, "series matrix 的 characteristics 字段中没有适合分组的分类字段。"
    scored.sort(key=lambda item: (-item[0], item[1]))
    if len(scored) > 1 and abs(scored[0][0] - scored[1][0]) < 1e-9:
        return None, (
            "多个 characteristics 字段权重相近，无法自动选择："
            + "、".join(item[1] for item in scored[:4])
        )
    best_score, best_field, reason = scored[0]
    if best_score < 3.0:
        return None, "没有足够可信的分组字段，请手动指定 group_field。"
    return best_field, reason


def _choose_group_field(
    meta: dict[str, Any],
    *,
    group_field: str | None,
    contrast: str | None,
    user_text: str | None,
    auto_select: bool = False,
) -> tuple[str | None, str | None]:
    chars: dict[str, list[str]] = meta.get("characteristics") or {}
    usable = [
        f for f in meta.get("field_order") or []
        if len({v for v in chars.get(f, []) if v}) >= 2
    ]
    if not usable:
        return None, "series matrix 的 characteristics 字段中没有可用于分组的字段（需至少 2 个取值）。"

    if group_field:
        target = _norm_text(group_field)
        for field in meta.get("field_order") or []:
            if _norm_text(field) == target:
                if field not in usable:
                    return None, f"字段 {field!r} 只有一个取值或为空，无法分组。"
                return field, None
        available = "、".join(meta.get("field_order") or []) or "（无）"
        return None, f"series matrix 中找不到分组字段 {group_field!r}；可用字段：{available}。"

    text_norm = _norm_text(user_text)
    if text_norm:
        name_hits = [
            f for f in usable if _norm_text(f) and _norm_text(f) in text_norm
        ]
        if len(name_hits) == 1:
            return name_hits[0], None
        if len(name_hits) > 1:
            # Prefer the most specific (longest) field name mentioned.
            name_hits.sort(key=lambda f: -len(_norm_text(f)))
            return name_hits[0], None

    if contrast and "_vs_" in contrast:
        tokens = [_norm_text(t) for t in contrast.split("_vs_", 1)]
        if all(tokens):
            matches = []
            for field in usable:
                vals = {_norm_text(v) for v in chars.get(field, []) if v}
                if all(t in vals for t in tokens):
                    matches.append(field)
            if len(matches) == 1:
                return matches[0], None
            if len(matches) > 1:
                # If the user mentioned exactly one of the candidate field names
                # use it; otherwise do not guess.
                in_text = [f for f in matches if _norm_text(f) in text_norm]
                if len(in_text) == 1:
                    return in_text[0], None
                return None, (
                    "多个 characteristics 字段同时包含对比组名："
                    + "、".join(matches)
                    + "；请用 group_field 指定一个字段。"
                )
    if auto_select:
        inferred, reason = infer_group_field(meta)
        if inferred is not None:
            return inferred, None
    return None, (
        "无法确定用哪个 characteristics 字段分组；可用字段及其取值见 "
        "geo_series_matrix_extract 的 characteristics_fields 输出，请指定 group_field。"
    )


def resolve_group_field(
    meta: dict[str, Any],
    *,
    group_field: str | None = None,
    contrast: str | None = None,
    user_text: str | None = None,
    auto_select: bool = False,
) -> tuple[str | None, str | None]:
    """Public wrapper around the deterministic group-field resolver."""
    return _choose_group_field(
        meta,
        group_field=group_field,
        contrast=contrast,
        user_text=user_text,
        auto_select=auto_select,
    )


_CONTROL_GROUP_RE = re.compile(
    r"(?<![a-z0-9])(normal|normals|control|controls|ctrl|healthy|benign|adjacent|"
    r"untreated|vehicle|mock|wild[-_ ]?type|wt|baseline|non[-_ ]?tumor|non[-_ ]?cancer)"
    r"(?![a-z0-9])|(正常|对照|健康|良性|癌旁|未处理|阴性)",
    re.IGNORECASE,
)
_CASE_GROUP_RE = re.compile(
    r"(?<![a-z0-9])(tumou?r|tumours?|tumors?|cancer|carcinoma|disease|treated|treatment|"
    r"case|cases|patient|patients|lesion|metastatic|dcis|idc)(?![a-z0-9])|"
    r"(肿瘤|癌|疾病|处理组|患病|患者)",
    re.IGNORECASE,
)


def _pick_contrast_pair(groups: dict[str, int]) -> tuple[str, str] | None:
    names = [str(name).strip() for name in groups if str(name).strip()]
    if len(names) < 2:
        return None
    controls = [n for n in names if _CONTROL_GROUP_RE.search(n)]
    cases = [n for n in names if _CASE_GROUP_RE.search(n) and n not in controls]
    by_count = sorted(names, key=lambda n: (-int(groups.get(n, 0)), n))
    if len(names) == 2:
        left, right = by_count[0], by_count[1]
        if controls and cases:
            # Prefer the larger group as the case group when both look canonical.
            case = cases[0]
            ctrl = controls[0]
            if case != ctrl:
                return case, ctrl
        if len(cases) == 1:
            other = next(n for n in names if n != cases[0])
            return cases[0], other
        if len(controls) == 1:
            other = next(n for n in names if n != controls[0])
            return other, controls[0]
        return None
    # More than two groups: prefer a clear case/control pair (e.g. Cancer vs
    # Benign, Tumor vs Normal); otherwise the two largest groups only when one
    # is case-like and the other is not another case/control label.
    if cases and controls:
        return cases[0], controls[0]
    if cases:
        case_candidates = cases[:2]
        if len(case_candidates) == 2:
            return case_candidates[0], case_candidates[1]
    return None


def suggest_contrast_from_groups(groups: dict[str, int]) -> str | None:
    """Suggest an ``A_vs_B`` contrast from group counts when unambiguous.

    The result is only a proposal; execution still requires user confirmation.
    """
    pair = _pick_contrast_pair(groups)
    if pair is None:
        return None
    a, b = pair
    if not a or not b or a == b or "_vs_" in a or "_vs_" in b:
        return None
    return f"{a}_vs_{b}"


def derive_group_table(
    series_matrix_path: str | Path,
    counts_path: str | Path,
    out_path: str | Path,
    *,
    group_field: str | None = None,
    contrast: str | None = None,
    user_text: str | None = None,
    counts_sample_hints: list[str] | None = None,
    auto_select: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Derive a sample/group CSV from series matrix metadata aligned to counts.

    Returns ``(info, error)``.  Sample IDs in the group table are the canonical
    counts column names so downstream alignment needs no whitespace rewriting.

    When ``auto_select`` is true and neither an explicit ``group_field`` nor a
    resolvable contrast is given, the most plausible categorical
    characteristics field is inferred (recorded in ``info["inferred"]``) so a
    download → DE request does not dead-end on a missing group file.
    """
    meta = parse_series_matrix(series_matrix_path)
    if not meta:
        return None, "无法解析 series matrix 的样本元数据。"
    explicit_field = bool(group_field and str(group_field).strip())
    field, error = _choose_group_field(
        meta, group_field=group_field, contrast=contrast, user_text=user_text,
        auto_select=auto_select,
    )
    if field is None:
        return None, error
    text_norm = _norm_text(user_text)
    user_named_field = bool(
        text_norm
        and any(
            _norm_text(f) and _norm_text(f) in text_norm
            for f in meta.get("field_order") or []
        )
    )
    contrast_resolved = bool(
        contrast and "_vs_" in contrast and not explicit_field and not user_named_field
    )
    inferred = bool(
        auto_select and not explicit_field and not user_named_field and not contrast_resolved
    )
    infer_reason = ""
    if inferred:
        _, infer_reason = infer_group_field(meta)
    values = (meta.get("characteristics") or {}).get(field) or []

    if counts_sample_hints:
        counts_cols = [str(s).strip() for s in counts_sample_hints]
    else:
        try:
            header, _rows, _ = read_table_sample(counts_path, max_rows=1)
        except Exception as exc:  # pragma: no cover - defensive
            return None, f"无法读取 counts 表头：{exc}"
        counts_cols = [c.strip() for c in header[1:]] if len(header) >= 2 else []
    if not counts_cols:
        return None, "counts 矩阵没有样本列，无法对齐分组表。"

    candidates = {
        "!Sample_title": meta.get("titles") or [],
        "!Sample_geo_accession": meta.get("sample_ids") or [],
    }
    counts_by_norm = {_norm_text(c): c for c in counts_cols if c}
    best_source = None
    best_map: dict[str, str] = {}
    for source, ids in candidates.items():
        if len(ids) != meta.get("n_samples"):
            continue
        mapping: dict[str, str] = {}
        for idx, raw in enumerate(ids):
            canonical = counts_by_norm.get(_norm_text(raw))
            if canonical is not None and canonical not in mapping:
                mapping[canonical] = values[idx] if idx < len(values) else ""
        if len(mapping) > len(best_map):
            best_source = source
            best_map = mapping
    if len(best_map) < 2:
        return None, (
            "无法把 series matrix 的样本名（!Sample_title / GSM）与 counts 列对齐；"
            "请提供 annotation 样本注释表。"
        )
    rows = [
        (sample, best_map[sample])
        for sample in counts_cols
        if sample in best_map and best_map[sample]
    ]
    groups = Counter(group for _, group in rows)
    if len(rows) < 2 or len(groups) < 2:
        return None, f"字段 {field!r} 对齐到 counts 后不足 2 个样本或不足 2 个分组。"

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        writer.writerows(rows)
    info = {
        "group_field": field,
        "path": str(out.resolve()),
        "sample_id_source": best_source,
        "n_samples": len(rows),
        "groups": dict(groups),
        "field_values": sorted(groups),
        "inferred": inferred,
        "inference_reason": infer_reason,
    }
    return info, None
