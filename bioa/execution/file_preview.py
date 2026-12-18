"""Read-only previews of project data files for inspection questions.

When a user asks the agent to view a file ("查看 group_table.csv"), the agent
needs to actually read it instead of proposing an analysis skill.  Previews are
strictly bounded: only files under authorized roots are accepted, only the
header plus a small number of sample rows are returned for large files, and
small files additionally get exact row counts and low-cardinality value counts.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from bioa.execution.adapters import read_table_sample
from bioa.execution.paths import path_is_allowed

_SMALL_FILE_BYTES = 5_000_000
_TEXT_SUFFIXES = {".csv", ".tsv", ".txt", ".gmt", ".json", ".md", ".yaml", ".yml"}
_TABLE_SUFFIXES = {
    ".csv", ".tsv", ".txt", ".gmt",
    ".csv.gz", ".tsv.gz", ".txt.gz", ".gmt.gz",
}
_BINARY_SUFFIXES = {".rds", ".h5ad", ".xlsx", ".xls", ".png", ".pdf", ".jpg", ".jpeg"}


def _effective_suffix(path: Path) -> str:
    lower = path.name.lower()
    for suffix in (".csv.gz", ".tsv.gz", ".txt.gz", ".gmt.gz"):
        if lower.endswith(suffix):
            return suffix
    return path.suffix.lower()


def preview_file(
    path: str | Path,
    *,
    roots: list[str] | None = None,
    max_rows: int = 5,
    max_cols: int = 12,
    max_cardinality: int = 20,
) -> dict[str, Any]:
    """Return a bounded, JSON-serialisable preview of a data file."""
    p = Path(path).resolve()
    if roots is not None and not path_is_allowed(p, roots):
        raise PermissionError(f"file is outside authorized data roots: {p}")
    if not p.is_file():
        raise FileNotFoundError(f"file not found: {p}")
    stat = p.stat()
    suffix = _effective_suffix(p)
    info: dict[str, Any] = {
        "path": str(p),
        "name": p.name,
        "suffix": suffix,
        "size_bytes": stat.st_size,
        "kind": "table",
    }
    is_table = suffix in _TABLE_SUFFIXES
    if suffix in _BINARY_SUFFIXES or (
        not is_table
        and suffix not in {".json", ".md", ".yaml", ".yml"}
        and stat.st_size > _SMALL_FILE_BYTES
    ):
        info.update(
            {
                "kind": "binary",
                "note": f"该文件类型（{suffix or 'unknown'}）暂不支持直接预览内容，仅返回文件信息。",
            }
        )
        return info

    if not is_table:
        try:
            with p.open("r", encoding="utf-8-sig", errors="replace") as fh:
                lines = [next(fh).rstrip("\n") for _ in range(max_rows)]
        except (OSError, StopIteration):
            lines = []
        info.update(
            {
                "kind": "text",
                "n_lines_preview": len(lines),
                "preview_lines": [line[:400] for line in lines],
            }
        )
        return info

    small = stat.st_size <= _SMALL_FILE_BYTES
    scan_limit = 100_000 if small else max_rows
    try:
        header, rows, truncated = read_table_sample(p, max_rows=scan_limit)
    except Exception as exc:  # pragma: no cover - defensive
        info.update({"kind": "unknown", "error": str(exc)})
        return info
    if not header:
        info.update({"kind": "empty", "columns": [], "n_rows": 0})
        return info

    n_columns = len(header)
    shown_columns = header[:max_cols]
    preview_rows: list[dict[str, str]] = []
    for row in rows[:max_rows]:
        item = {
            col: (row[i][:200] if i < len(row) else "")
            for i, col in enumerate(header[:max_cols])
        }
        preview_rows.append(item)

    column_stats: list[dict[str, Any]] = []
    if small and rows:
        for idx, col in enumerate(header[:max_cols]):
            values = [
                (row[idx].strip() if idx < len(row) else "")
                for row in rows
            ]
            non_empty = [v for v in values if v]
            counts = Counter(non_empty)
            if len(counts) <= max_cardinality:
                column_stats.append(
                    {
                        "column": col,
                        "n_distinct": len(counts),
                        "value_counts": dict(counts.most_common(max_cardinality)),
                        "missing": len(values) - len(non_empty),
                    }
                )

    info.update(
        {
            "kind": "delimited",
            "columns": shown_columns,
            "n_columns": n_columns,
            "n_rows": len(rows) if small and not truncated else None,
            "rows_scanned": len(rows),
            "truncated": truncated,
            "preview_rows": preview_rows,
            "column_stats": column_stats,
        }
    )
    if not small:
        info["note"] = "文件较大，仅抽样预览前几行，未完整扫描行数。"
    return info


def format_file_preview(preview: dict[str, Any]) -> str:
    """Render a preview dict as a concise chat answer."""
    name = preview.get("name") or preview.get("path") or "文件"
    lines = [f"已查看文件 {name}。"]
    if preview.get("kind") in {"binary", "unknown"}:
        lines.append(f"- 路径：{preview.get('path')}")
        lines.append(f"- 大小：{preview.get('size_bytes')} 字节")
        lines.append(
            f"- 说明：{preview.get('note') or preview.get('error') or '暂不支持预览内容。'}"
        )
        return "\n".join(lines)
    if preview.get("kind") == "text":
        lines.append(f"- 路径：{preview.get('path')}")
        lines.append("- 前几行：")
        for line in preview.get("preview_lines") or []:
            lines.append(f"  {line}")
        return "\n".join(lines)

    lines.append(f"- 路径：{preview.get('path')}")
    columns = preview.get("columns") or []
    n_cols = preview.get("n_columns")
    more = "（仅显示前几列）" if isinstance(n_cols, int) and n_cols > len(columns) else ""
    lines.append(
        f"- 结构：{n_cols} 列{more}："
        + ("、".join(columns) if columns else "（无表头）")
    )
    if preview.get("n_rows") is not None:
        lines.append(f"- 数据行数：{preview['n_rows']}")
    else:
        lines.append("- 数据行数：文件较大，未完整扫描")
    rows = preview.get("preview_rows") or []
    if rows:
        lines.append(f"- 前 {len(rows)} 行：")
        header_cols = list(rows[0].keys())
        lines.append("  " + " | ".join(header_cols))
        for row in rows:
            lines.append("  " + " | ".join(str(row.get(c, "")) for c in header_cols))
    stats = preview.get("column_stats") or []
    for stat in stats:
        counts = stat.get("value_counts") or {}
        if not counts:
            continue
        rendered = "、".join(f"{k}({v})" for k, v in counts.items())
        missing = stat.get("missing") or 0
        suffix = f"，缺失 {missing}" if missing else ""
        lines.append(
            f"- 列 {stat['column']} 取值分布（{stat['n_distinct']} 种{suffix}）：{rendered}"
        )
    if preview.get("note"):
        lines.append(f"- 说明：{preview['note']}")
    return "\n".join(lines)
