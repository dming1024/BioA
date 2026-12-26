"""Deterministic, declarative input adapters.

Skills declare machine-readable input profiles (see ``preflight.py``).  When a
user's file does not match the declared profile, the agent builds a plan made
of the small, audited operations below instead of asking an LLM to write
arbitrary code.  Plans are JSON-serialisable lists of ``{"op": ..., "params":
{...}}`` entries, executed deterministically against a parsed table.  Original
user files are never modified; adapted copies are written to a normalized
workspace and recorded with provenance.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import os
import tempfile
from pathlib import Path
from typing import Any


class AdapterError(ValueError):
    """Raised when an adaptation plan is invalid or cannot be applied."""


def _read_probe_bytes(path: Path, size: int = 65536) -> bytes:
    if path.name.lower().endswith(".gz"):
        with gzip.open(path, "rb") as fh:
            return fh.read(size)
    with path.open("rb") as fh:
        return fh.read(size)


def detect_text_encoding(path: str | Path) -> str:
    """Best-effort text encoding detection for tabular inputs.

    UTF-8 (with/without BOM) is preferred; common legacy encodings from
    Chinese/Japanese Windows tools (GB18030/GBK, Big5, Shift-JIS) are detected
    by trying strict decoding on an initial byte sample.
    """
    p = Path(path)
    try:
        raw = _read_probe_bytes(p)
    except OSError:
        return "utf-8-sig"
    if not raw:
        return "utf-8-sig"
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        raw.decode("utf-8")
        return "utf-8-sig"
    except UnicodeDecodeError:
        pass
    for encoding in ("gb18030", "big5", "shift_jis"):
        try:
            raw.decode(encoding)
            return encoding
        except UnicodeDecodeError:
            continue
    return "utf-8-sig"


def open_text(path: str | Path):
    """Open a (possibly gzipped) text table with detected encoding."""
    p = Path(path)
    encoding = detect_text_encoding(p)
    if p.name.lower().endswith(".gz"):
        return gzip.open(p, "rt", encoding=encoding, errors="replace", newline="")
    return p.open("r", encoding=encoding, errors="replace", newline="")


def _open_text(path: Path):
    return open_text(path)


def detect_delimiter(first_line: str) -> str:
    line = first_line.rstrip("\r\n")
    if not line:
        return ","
    counts = {sep: line.count(sep) for sep in ("\t", ";", ",")}
    best = max(counts, key=lambda sep: counts[sep])
    return best if counts[best] > 0 else ","


def _is_xlsx_path(path: Path) -> bool:
    return path.suffix.lower() in (".xlsx", ".xlsm")


def _reject_legacy_xls(path: Path) -> None:
    if path.suffix.lower() == ".xls":
        raise AdapterError(
            f"旧版 .xls 二进制表格暂不能自动解析（{path.name}）。"
            "请在 Excel/WPS 中“另存为 .xlsx 或 CSV”后重试，或先用其他工具转换为 UTF-8 CSV。"
        )


def _read_xlsx_table(
    path: Path, *, max_rows: int | None = None
) -> tuple[list[str], list[list[str]]]:
    """Lazy wrapper around :mod:`bioa.data.table_io` XLSX reader.

    Imported lazily to avoid a circular import (``table_io`` reuses the text
    helpers defined in this module).
    """
    try:
        from bioa.data.table_io import TableIOError, read_xlsx
    except Exception as exc:  # pragma: no cover - import guard
        raise AdapterError(f"无法加载 XLSX 解析器：{exc}") from exc
    try:
        return read_xlsx(path, max_rows=max_rows)
    except TableIOError as exc:
        raise AdapterError(f"无法读取 XLSX 文件 {path.name}：{exc}") from exc


def read_table(path: str | Path) -> tuple[list[str], list[list[str]]]:
    """Read a CSV/TSV/TXT(.gz) or XLSX table with auto-detection."""
    path = Path(path)
    _reject_legacy_xls(path)
    if _is_xlsx_path(path):
        return _read_xlsx_table(path)
    with _open_text(path) as fh:
        lines = fh.readlines()
    if not lines:
        return [], []
    delimiter = detect_delimiter(lines[0])
    reader = csv.reader(io.StringIO("".join(lines)), delimiter=delimiter)
    rows: list[list[str]] = []
    header: list[str] | None = None
    for row in reader:
        if not row or all(not c.strip() for c in row):
            continue
        if header is None:
            header = [c.strip().strip('"') for c in row]
            continue
        rows.append([c.strip() for c in row])
    if header is None:
        return [], []
    width = len(header)
    normalized: list[list[str]] = []
    for row in rows:
        if len(row) < width:
            row = row + [""] * (width - len(row))
        elif len(row) > width:
            row = row[:width]
        normalized.append(row)
    return header, normalized


def read_table_sample(
    path: str | Path, max_rows: int = 200
) -> tuple[list[str], list[list[str]], bool]:
    """Read header + at most ``max_rows`` data rows; returns (header, rows, truncated)."""
    path = Path(path)
    _reject_legacy_xls(path)
    if _is_xlsx_path(path):
        header, rows = _read_xlsx_table(path, max_rows=max_rows + 1)
        truncated = len(rows) > max_rows
        return header, rows[:max_rows], truncated
    header: list[str] | None = None
    rows: list[list[str]] = []
    truncated = False
    with _open_text(path) as fh:
        # Read the first non-empty line to detect the delimiter, then continue
        # from the same stream so large files are never loaded fully.
        first_line = ""
        for line in fh:
            if line.strip():
                first_line = line
                break
        if not first_line:
            return [], [], False
        delimiter = detect_delimiter(first_line)
        buffer = io.StringIO(first_line)
        header = [c.strip().strip('"') for c in next(csv.reader(buffer, delimiter=delimiter))]
        width = len(header)
        reader = csv.reader(fh, delimiter=delimiter)
        for row in reader:
            if not row or all(not c.strip() for c in row):
                continue
            if len(rows) >= max_rows:
                truncated = True
                break
            cleaned = [c.strip() for c in row]
            if len(cleaned) < width:
                cleaned.extend([""] * (width - len(cleaned)))
            elif len(cleaned) > width:
                cleaned = cleaned[:width]
            rows.append(cleaned)
    return header, rows, truncated


def read_first_column_values(
    path: str | Path, max_rows: int = 100000
) -> list[str]:
    """Stream only the first column of a delimited file (skip header row)."""
    path = Path(path)
    _reject_legacy_xls(path)
    if _is_xlsx_path(path):
        _header, rows = _read_xlsx_table(path, max_rows=max_rows)
        return [row[0] if row else "" for row in rows]
    values: list[str] = []
    with _open_text(path) as fh:
        first_line = ""
        for line in fh:
            if line.strip():
                first_line = line
                break
        if not first_line:
            return []
        delimiter = detect_delimiter(first_line)
        for line in fh:
            if not line.strip():
                continue
            if len(values) >= max_rows:
                break
            first = line.split(delimiter, 1)[0].strip().strip('"').strip()
            values.append(first)
    return values


def write_csv(path: str | Path, header: list[str], rows: list[list[str]]) -> None:
    """Atomically write a UTF-8 CSV file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            writer.writerows(rows)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_col(header: list[str], name: str) -> int:
    for idx, col in enumerate(header):
        if col == name:
            return idx
    lowered = name.strip().lower()
    for idx, col in enumerate(header):
        if col.strip().lower() == lowered:
            return idx
    raise AdapterError(f"column {name!r} not found in header {header}")


def _apply_op(
    header: list[str], rows: list[list[str]], op: dict[str, Any]
) -> tuple[list[str], list[list[str]]]:
    name = op.get("op")
    params = op.get("params") or {}
    if name == "transcode_text":
        # Rows were decoded with the detected source encoding; write_csv emits
        # a UTF-8 copy, so no further row transformation is needed here.
        return header, rows
    if name == "transpose_table":
        if not header or not rows:
            raise AdapterError("cannot transpose an empty table")
        gene_name = str(params.get("gene_column_name") or "gene")
        new_header = [gene_name] + [row[0] for row in rows]
        old_header = header
        new_rows: list[list[str]] = []
        for j in range(1, len(old_header)):
            new_rows.append(
                [old_header[j]] + [row[j] if j < len(row) else "" for row in rows]
            )
        return new_header, new_rows

    if name == "rename_columns":
        mapping = params.get("mapping") or {}
        if not isinstance(mapping, dict):
            raise AdapterError("rename_columns mapping must be an object")
        unknown = set(mapping) - set(header)
        if unknown:
            raise AdapterError(f"rename_columns: unknown column(s) {sorted(unknown)}")
        return [mapping.get(col, col) for col in header], rows

    if name == "rename_first_column":
        if not header:
            raise AdapterError("cannot rename first column of empty table")
        new_name = str(params.get("name") or "gene")
        return [new_name] + header[1:], rows

    if name == "select_columns":
        columns = params.get("columns")
        if not isinstance(columns, list) or not columns:
            raise AdapterError("select_columns requires a non-empty columns list")
        missing = [c for c in columns if c not in header]
        if missing:
            raise AdapterError(f"select_columns: missing column(s) {missing}")
        idx = [header.index(c) for c in columns]
        return list(columns), [[row[i] if i < len(row) else "" for i in idx] for row in rows]

    if name == "reorder_columns":
        first = params.get("first_columns") or []
        if not isinstance(first, list):
            raise AdapterError("reorder_columns first_columns must be a list")
        missing = [c for c in first if c not in header]
        if missing:
            raise AdapterError(f"reorder_columns: missing column(s) {missing}")
        ordered = list(first) + [c for c in header if c not in first]
        idx = [header.index(c) for c in ordered]
        return ordered, [[row[i] if i < len(row) else "" for i in idx] for row in rows]

    if name == "drop_blank_rows":
        column = params.get("column")
        if params.get("first_column"):
            # Treat NA-like gene IDs (e.g. exported "NA" symbols) as missing too;
            # they cannot be valid gene identifiers and would break R row names.
            blank_tokens = {"", "na", "nan", "null", "none", "n/a", "nat"}
            kept = [
                row for row in rows
                if row and row[0].strip().lower() not in blank_tokens
            ]
        elif column is not None:
            idx = _find_col(header, str(column))
            kept = [row for row in rows if idx < len(row) and row[idx].strip()]
        else:
            kept = [row for row in rows if any(c.strip() for c in row)]
        return header, kept

    if name == "trim_values":
        columns = params.get("columns")
        if columns is None:
            idxs = list(range(len(header)))
        else:
            idxs = [_find_col(header, str(c)) for c in columns]
        out: list[list[str]] = []
        for row in rows:
            new_row = list(row)
            for i in idxs:
                if i < len(new_row):
                    new_row[i] = new_row[i].strip()
            out.append(new_row)
        return header, out

    if name == "rename_column_values":
        column = params.get("column")
        mapping = params.get("mapping") or {}
        if not isinstance(mapping, dict):
            raise AdapterError("rename_column_values mapping must be an object")
        idx = _find_col(header, str(column))
        out = []
        for row in rows:
            new_row = list(row)
            if idx < len(new_row):
                value = new_row[idx]
                new_row[idx] = str(mapping.get(value, mapping.get(value.strip(), value)))
            out.append(new_row)
        return header, out

    if name == "filter_rows":
        column = params.get("column")
        allowed = params.get("allowed")
        if not isinstance(allowed, list):
            raise AdapterError("filter_rows requires allowed list")
        allowed_set = {str(v) for v in allowed}
        idx = _find_col(header, str(column))
        kept = [row for row in rows if idx < len(row) and row[idx] in allowed_set]
        return header, kept

    if name in ("dedupe_first_column_sum", "dedupe_first_column_mean"):
        if not header or not rows:
            return header, rows
        is_mean = name == "dedupe_first_column_mean"
        merged: dict[str, list[float]] = {}
        counts: dict[str, int] = {}
        order: list[str] = []
        for row in rows:
            key = row[0] if row else ""
            values: list[float] = []
            for cell in row[1:]:
                try:
                    values.append(float(cell))
                except ValueError as exc:
                    raise AdapterError(
                        f"{name}: non-numeric value {cell!r} for {key!r}"
                    ) from exc
            if key not in merged:
                merged[key] = list(values)
                counts[key] = 1
                order.append(key)
            else:
                for i, v in enumerate(values):
                    merged[key][i] += v
                counts[key] += 1
        out_rows = []
        for k in order:
            vals = merged[k]
            if is_mean:
                vals = [v / counts[k] for v in vals]
            out_rows.append([k] + [_format_number(v) for v in vals])
        return header, out_rows

    if name == "melt_group_indicator":
        sample_columns = params.get("sample_columns")
        if not isinstance(sample_columns, list) or not sample_columns:
            sample_columns = header[1:]
        missing = [c for c in sample_columns if c not in header]
        if missing:
            raise AdapterError(f"melt_group_indicator: missing column(s) {missing}")
        group_col_name = str(params.get("sample_column_name") or "sample")
        value_col_name = str(params.get("group_column_name") or "group")
        truthy = {
            str(v).strip().lower()
            for v in (params.get("truthy") or ["1", "true", "yes", "y", "x", "t", "+"])
        }
        long_rows: list[list[str]] = []
        for col in sample_columns:
            idx = header.index(col)
            label: str | None = None
            for row in rows:
                cell = (row[idx] if idx < len(row) else "").strip()
                if not cell:
                    continue
                is_truthy = cell.lower() in truthy
                if not is_truthy:
                    try:
                        is_truthy = float(cell) != 0
                    except ValueError:
                        is_truthy = False
                if is_truthy:
                    if label is not None:
                        raise AdapterError(
                            f"melt_group_indicator: sample {col!r} has multiple groups "
                            f"({label!r}, {row[0]!r})"
                        )
                    label = row[0]
            if label is not None:
                long_rows.append([col, label])
        return [group_col_name, value_col_name], long_rows

    raise AdapterError(f"unknown adapter op: {name!r}")


def _format_number(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return repr(value)


def apply_plan(
    header: list[str], rows: list[list[str]], plan: list[dict[str, Any]]
) -> tuple[list[str], list[list[str]]]:
    if not isinstance(plan, list):
        raise AdapterError("adaptation plan must be a list")
    for op in plan:
        if not isinstance(op, dict):
            raise AdapterError("adaptation plan entries must be objects")
        header, rows = _apply_op(header, rows, op)
    return header, rows


def _copy_semantics_sidecars(source: Path, out_path: Path) -> None:
    """Carry companion artifact-metadata sidecars onto adapted copies."""
    candidates = [
        (source.with_name(source.name + ".bioa_meta.json"),
         out_path.with_name(out_path.name + ".bioa_meta.json")),
        (source.with_name(source.name + ".metadata.json"),
         out_path.with_name(out_path.name + ".metadata.json")),
        (source.parent / (source.stem + ".metadata.json"),
         out_path.parent / (out_path.stem + ".metadata.json")),
    ]
    for src, dst in candidates:
        if not src.is_file():
            continue
        try:
            dst.write_bytes(src.read_bytes())
        except OSError:
            continue


def execute_adaptation(
    plans: dict[str, list[dict[str, Any]]],
    sources: dict[str, str | Path],
    out_dir: str | Path,
) -> list[dict[str, Any]]:
    """Apply per-input plans and write normalized CSV copies.

    Returns one provenance record per adapted input.  Inputs without a plan
    are not touched.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    for key, plan in plans.items():
        if not plan:
            continue
        source = Path(sources[key])
        header, rows = read_table(source)
        header, rows = apply_plan(header, rows, plan)
        out_path = out_dir / f"{key}.csv"
        write_csv(out_path, header, rows)
        _copy_semantics_sidecars(source, out_path)
        records.append(
            {
                "input": key,
                "source": str(source.resolve()),
                "source_sha256": sha256_file(source),
                "output": str(out_path.resolve()),
                "output_sha256": sha256_file(out_path),
                "ops": plan,
                "n_rows": len(rows),
                "n_cols": len(header),
                "columns": header[:20],
                "preview": [row[:12] for row in rows[:5]],
            }
        )
    return records
