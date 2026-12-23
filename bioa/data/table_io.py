"""Unified table reader/writer supporting CSV/TSV/TXT (incl. .gz) and XLSX.

Text tables reuse the audited helpers in ``bioa.execution.adapters`` and
preserve their encoding/delimiter detection.  XLSX is parsed with only the
Python standard library (``zipfile`` + ``xml.etree``) so no new mandatory
dependency is required; ``openpyxl`` is used when available for fancy files
(formulas cached values are read from the XML as well).

All readers return ``(header, rows)`` where cells are strings, matching the
legacy adapter contract.  The original file is never modified.
"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from typing import Any

from bioa.execution.adapters import (
    detect_delimiter,
    detect_text_encoding,
    read_table,
    read_table_sample,
    write_csv,
)

XLSX_EXTENSIONS = (".xlsx", ".xlsm")
TEXT_EXTENSIONS = (".csv", ".tsv", ".txt", ".tab", ".gz")


class TableIOError(ValueError):
    """Raised when a tabular file cannot be read."""


def _col_ref_to_index(ref: str) -> int:
    letters = re.match(r"([A-Z]+)", ref.upper())
    if not letters:
        return 0
    value = 0
    for ch in letters.group(1):
        value = value * 26 + (ord(ch) - ord("A") + 1)
    return value - 1


def _xlsx_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        raw = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    import xml.etree.ElementTree as ET

    root = ET.fromstring(raw)
    ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    strings: list[str] = []
    for si in root.findall("a:si", ns) or root.findall(".//si"):
        parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
        strings.append("".join(parts))
    return strings


def _xlsx_first_sheet(zf: zipfile.ZipFile) -> str:
    import xml.etree.ElementTree as ET

    try:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        for el in wb.iter():
            if el.tag.endswith("}sheet") and el.attrib.get("name"):
                name = el.attrib["name"]
                break
        else:
            name = "Sheet1"
    except KeyError:
        return "xl/worksheets/sheet1.xml"
    # Try workbook rels for the exact target.
    try:
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels.iter():
            if rel.attrib.get("Id") and "worksheets/sheet" in rel.attrib.get("Target", ""):
                target = rel.attrib["Target"].lstrip("/")
                if not target.startswith("xl/"):
                    target = "xl/" + target
                if target in zf.namelist():
                    return target
    except KeyError:
        pass
    candidates = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
    if not candidates:
        raise TableIOError("xlsx contains no worksheet")
    return candidates[0]


def read_xlsx(path: str | Path, *, max_rows: int | None = None) -> tuple[list[str], list[list[str]]]:
    """Read the first worksheet of an XLSX file via stdlib XML parsing."""
    import xml.etree.ElementTree as ET

    p = Path(path)
    if not zipfile.is_zipfile(p):
        raise TableIOError(f"not a valid xlsx file: {p}")
    try:
        with zipfile.ZipFile(p) as zf:
            shared = _xlsx_shared_strings(zf)
            sheet = zf.read(_xlsx_first_sheet(zf))
    except (KeyError, zipfile.BadZipFile) as exc:
        raise TableIOError(f"cannot read xlsx {p}: {exc}") from exc
    root = ET.fromstring(sheet)
    rows: list[list[str]] = []
    for row_el in root.iter():
        if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
            continue
        cells: dict[int, str] = {}
        for c in row_el:
            tag = c.tag
            if not (tag.endswith("}c") or tag == "c"):
                continue
            ref = c.attrib.get("r", "")
            idx = _col_ref_to_index(ref) if ref else (max(cells) + 1 if cells else 0)
            ctype = c.attrib.get("t", "")
            value = ""
            if ctype == "inlineStr":
                value = "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t") or t.tag == "t")
            else:
                for child in c:
                    if child.tag.endswith("}v") or child.tag == "v":
                        value = child.text or ""
                        break
                if ctype == "s":
                    try:
                        value = shared[int(value)]
                    except (ValueError, IndexError):
                        value = ""
            cells[idx] = value
        if not cells:
            continue
        width = max(cells) + 1
        rows.append([cells.get(i, "").strip() for i in range(width)])
        if max_rows is not None and len(rows) > max_rows:
            break
    if not rows:
        return [], []
    header = rows[0]
    width = len(header)
    normalized: list[list[str]] = []
    for row in rows[1:]:
        if not any(c for c in row):
            continue
        row = row + [""] * (width - len(row)) if len(row) < width else row[:width]
        normalized.append(row)
    return header, normalized


def detect_format(path: str | Path) -> str:
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix in XLSX_EXTENSIONS:
        return "xlsx"
    if suffix == ".gz":
        inner = Path(p.stem).suffix.lower()
        return {".tsv": "tsv", ".tab": "tsv", ".csv": "csv", ".txt": "txt"}.get(inner, "txt")
    if suffix == ".tsv" or suffix == ".tab":
        return "tsv"
    if suffix == ".csv":
        return "csv"
    if suffix == ".xls":
        return "xls"
    return "txt"


def read_any_table(path: str | Path, *, max_rows: int | None = None) -> tuple[list[str], list[list[str]]]:
    """Read a CSV/TSV/TXT(.gz)/XLSX file into ``(header, rows)``."""
    p = Path(path)
    if not p.is_file():
        raise TableIOError(f"file not found: {p}")
    fmt = detect_format(p)
    if fmt == "xlsx":
        return read_xlsx(p, max_rows=max_rows)
    if fmt == "xls":
        raise TableIOError(
            f"legacy .xls format is not supported ({p.name}); please save as .xlsx or .csv"
        )
    if max_rows is None:
        return read_table(p)
    header, rows, _truncated = read_table_sample(p, max_rows=max_rows)
    return header, rows


def probe_table(path: str | Path, *, max_rows: int = 200) -> dict[str, Any]:
    """Lightweight metadata probe for profiling."""
    p = Path(path)
    fmt = detect_format(p)
    header, rows = read_any_table(p, max_rows=max_rows)
    info: dict[str, Any] = {
        "path": str(p.resolve()),
        "format": fmt,
        "encoding": None if fmt == "xlsx" else detect_text_encoding(p),
        "delimiter": None,
        "header": header,
        "rows": rows,
    }
    if fmt in ("csv", "tsv", "txt"):
        try:
            raw = p.open("rb").read(4096)
            if p.name.lower().endswith(".gz"):
                import gzip
                raw = gzip.open(p, "rb").read(4096)
            first = raw.decode(detect_text_encoding(p), errors="replace").splitlines()[0] if raw else ""
            info["delimiter"] = detect_delimiter(first)
        except OSError:
            info["delimiter"] = "," if fmt == "csv" else "\t"
    return info


__all__ = [
    "TableIOError",
    "detect_format",
    "probe_table",
    "read_any_table",
    "read_xlsx",
    "write_csv",
    "TEXT_EXTENSIONS",
    "XLSX_EXTENSIONS",
]
