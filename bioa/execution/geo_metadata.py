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

from bioa.execution.adapters import read_table_sample


def _open_text(path: str | Path):
    p = Path(path)
    if p.name.lower().endswith(".gz"):
        return gzip.open(p, "rt", encoding="utf-8-sig", errors="replace")
    return p.open("r", encoding="utf-8-sig", errors="replace")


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


def _choose_group_field(
    meta: dict[str, Any],
    *,
    group_field: str | None,
    contrast: str | None,
    user_text: str | None,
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
    return None, (
        "无法确定用哪个 characteristics 字段分组；可用字段及其取值见 "
        "geo_series_matrix_extract 的 characteristics_fields 输出，请指定 group_field。"
    )


def derive_group_table(
    series_matrix_path: str | Path,
    counts_path: str | Path,
    out_path: str | Path,
    *,
    group_field: str | None = None,
    contrast: str | None = None,
    user_text: str | None = None,
    counts_sample_hints: list[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Derive a sample/group CSV from series matrix metadata aligned to counts.

    Returns ``(info, error)``.  Sample IDs in the group table are the canonical
    counts column names so downstream alignment needs no whitespace rewriting.
    """
    meta = parse_series_matrix(series_matrix_path)
    if not meta:
        return None, "无法解析 series matrix 的样本元数据。"
    field, error = _choose_group_field(
        meta, group_field=group_field, contrast=contrast, user_text=user_text
    )
    if field is None:
        return None, error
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
    }
    return info, None
