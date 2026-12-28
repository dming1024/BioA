"""User-declared column mapping (BioA-side input preprocessing).

Skill code is fixed and expects exact input column names (for example
``sample``/``group``, ``time``/``status``, or a skill-specific schema).  Users
may supply tables whose columns use different names (``a1``, ``a2``, ``a3``).
When the user explicitly states the correspondence, e.g.::

    "a1就是sab, a2就是abc, a3就是scd"
    "将 a1 重命名为 sab; a2 映射为 abc"
    "rename a1 to sab, map a2 to abc"

BioA itself deterministically renames those columns on a normalized copy
(``rename_columns`` from the fixed adapter catalogue) before skill input
validation/execution.  Original files stay read-only and the mapping is
recorded in the adaptation record/provenance.  No skill code or skill
documentation is modified and no arbitrary code is generated.

This module contains:

* ``parse_column_mapping_text`` — deterministic natural-language parser;
* ``apply_column_mapping`` — apply validated mappings to skill inputs;
* helpers used by preflight and the conversational orchestrator.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from bioa.execution.adapters import AdapterError, execute_adaptation, read_table_sample

COLUMN_MAPPING_SCHEMA = "bioa.column_mapping/v1"

_TABULAR_SUFFIXES = {
    ".csv", ".tsv", ".txt", ".tab", ".dat", ".xlsx", ".xlsm",
}
_TABULAR_GZ_SUFFIXES = (".csv.gz", ".tsv.gz", ".txt.gz", ".tab.gz", ".dat.gz")

# Quoted or bare column identifiers.  ASCII identifiers are tried before
# CJK-only tokens so prose like "使用a1" still resolves the column "a1".
_QUOTED = (
    r"(?:`[^`\n]{1,64}`|\"[^\"\n]{1,64}\"|'[^'\n]{1,64}'"
    r"|“[^”\n]{1,64}”|‘[^’\n]{1,64}’)"
)
_ASCII_TOK = r"[A-Za-z_][A-Za-z0-9_.\-]{0,63}"
_CJK_TOK = r"[一-鿿][一-鿿0-9_.\-]{0,63}"
_TOK = rf"(?:{_QUOTED}|{_ASCII_TOK}|{_CJK_TOK})"
_TAIL = r"(?:\s*(?:列名|列|字段|column|col))?"

# Directional (source -> target) Chinese cues.
_CN_DIRECTIONAL = (
    r"(?:重命名(?:为|成|到)?|改名(?:为|成)?|改(?:为|成)|"
    r"映射(?:为|到|成|至)?|转换(?:为|成)|设置(?:为|成)|设为)"
)
# Symmetric Chinese cues; direction is resolved against real headers when
# available (e.g. "sab就是a1" with header a1 means a1 -> sab).
_CN_SYMMETRIC = (
    r"(?:就是|应该是|应当|对应(?:于|着)?|表示(?:为)?|代表|是)"
)
_CN_CUE = rf"(?:{_CN_DIRECTIONAL}|{_CN_SYMMETRIC})"

_CN_DIR_RE = re.compile(
    rf"(?P<left>{_TOK})\s*{_TAIL}\s*(?P<cue>{_CN_DIRECTIONAL})\s*(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
_CN_SYM_RE = re.compile(
    rf"(?P<left>{_TOK})\s*{_TAIL}\s*(?P<cue>{_CN_SYMMETRIC})\s*(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
# "X作为go分析的gene列" / "X作为Y列": the target is the identifier right before
# "列", not the analysis-domain modifier ("go分析") that precedes "的".
_CN_AS_RE = re.compile(
    rf"(?P<left>{_TOK})\s*{_TAIL}\s*(?:作为|当作|视为|用作|充当)\s*"
    rf"(?:[^，,。；;：:\n]{{1,40}}?的)?\s*(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
_ARROW_RE = re.compile(
    rf"(?P<left>{_TOK})\s*{_TAIL}\s*(?:->|=>|→|↦|⇒)\s*(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
_EN_DIR_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?P<left>{_TOK})\s*{_TAIL}\s+"
    r"(?:maps?\s+to|is\s+mapped\s+to|corresponds?\s+to|renamed?\s+to|"
    r"rename\s+to|converted?\s+to|changed?\s+to|should\s+be|is\s+called)\s+"
    rf"(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
_EN_VERB_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?:rename|map|convert|change|use|treat)\s+"
    rf"(?P<left>{_TOK})\s*{_TAIL}\s+(?:to|as|into)\s+(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
_EN_SYM_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?P<left>{_TOK})\s*{_TAIL}\s+"
    r"(?:is|means|stands\s+for|represents?|refers?\s+to)\s+"
    rf"(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
_EQ_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?P<left>{_TOK})\s*{_TAIL}\s*=\s*(?P<right>{_TOK})\s*{_TAIL}",
    re.IGNORECASE,
)
_MAPPING_CONTEXT_RE = re.compile(
    r"(?:列映射|字段映射|列名映射|重命名|映射|对应|"
    r"column\s*mapping|rename|map\s+columns?)",
    re.IGNORECASE,
)
_CLEAR_RE = re.compile(
    r"(?:取消|清除|清空|删除|去掉|移除|恢复).{0,8}(?:列映射|字段映射|列名映射|"
    r"column\s*mapping)|"
    r"(?:列映射|字段映射|列名映射|column\s*mapping).{0,8}(?:取消|清除|清空|删除|去掉|恢复)|"
    r"\bclear\s+(?:column\s+)?mapping\b",
    re.IGNORECASE,
)

_LEADING_NOISE_RE = re.compile(
    r"^(?:请把|请将|把|将|使用|采用|其中|数据中的|数据表的|表格中的|"
    r"原|当前|列名|列|字段|名为|叫做)+"
)
_TRAILING_NOISE_RE = re.compile(r"(?:列名|列|字段|column|col)$", re.IGNORECASE)
_QUOTES = "`\"'‘’“”"

_STOPWORDS = {
    "列", "字段", "列名", "数据", "表格", "文件", "分析", "结果", "参数",
    "column", "col", "field", "data", "table", "file", "analysis", "result",
    "param", "parameter", "name", "this", "that", "it", "the", "is", "to",
    "as", "and", "or", "means", "of", "in", "on", "for",
}


def _lookup_key(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "").strip().casefold())


def _loose_key(text: Any) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(text or "").strip().casefold())


def _clean_token(raw: str) -> str:
    token = (raw or "").strip()
    if len(token) >= 2 and token[0] in _QUOTES and token[-1] in _QUOTES:
        token = token[1:-1].strip()
    # Strip grammatical framing only when it leaves a non-empty identifier.
    stripped = _LEADING_NOISE_RE.sub("", token).strip()
    if stripped:
        token = stripped
    stripped = _TRAILING_NOISE_RE.sub("", token).strip()
    if stripped:
        token = stripped
    return token


def _valid_token(token: str) -> bool:
    if not token or len(token) > 64:
        return False
    if token.casefold() in _STOPWORDS:
        return False
    return True


def _parse_entries(text: str | None) -> list[tuple[str, str, bool, str]]:
    """Return ``(left, right, directional, cue_kind)`` mapping mentions.

    ``cue_kind`` is one of ``directional``, ``as`` ("X 作为 Y") or
    ``symmetric``.  Callers use it to require header-backed targets for the
    ambiguous "作为" phrasing.
    """
    raw = text or ""
    if not raw.strip():
        return []
    entries: list[tuple[str, str, bool, str]] = []
    claimed: list[tuple[int, int]] = []

    def add(match: re.Match[str], directional: bool, kind: str) -> None:
        # Avoid matching the same span twice across cue regexes.
        span = match.span()
        if any(lo <= span[0] < hi or lo < span[1] <= hi for lo, hi in claimed):
            return
        left = _clean_token(match.group("left"))
        right = _clean_token(match.group("right"))
        if not (_valid_token(left) and _valid_token(right)):
            return
        if left == right:
            return
        claimed.append(span)
        entries.append((left, right, directional, kind))

    for pattern, directional, kind in (
        (_CN_DIR_RE, True, "directional"),
        (_ARROW_RE, True, "directional"),
        (_EN_DIR_RE, True, "directional"),
        (_EN_VERB_RE, True, "directional"),
        (_CN_AS_RE, False, "as"),
        (_CN_SYM_RE, False, "symmetric"),
        (_EN_SYM_RE, False, "symmetric"),
    ):
        for match in pattern.finditer(raw):
            add(match, directional, kind)

    if _MAPPING_CONTEXT_RE.search(raw):
        for match in _EQ_RE.finditer(raw):
            add(match, True, "directional")
    else:
        eq_matches = list(_EQ_RE.finditer(raw))
        _param_like = {
            "method", "contrast", "contrasts", "padj", "fdr", "lfc",
            "min_count", "max_files", "max_total_mb", "expression_type",
            "inference_type", "direction", "style", "title", "header",
            "n_clusters", "top_n", "group_field", "time_col", "status_col",
            "group_col", "outcome_col", "score_cols",
        }
        if len(eq_matches) >= 2 and not any(
            _clean_token(m.group("left")).casefold() in _param_like
            for m in eq_matches
        ):
            for match in eq_matches:
                add(match, True, "directional")

    return entries


_ORDINAL_RE = re.compile(
    r"(?:第\s*(?P<cn>[0-9]+|[一二三四五六七八九十]+)\s*(?:个)?列"
    r"|列\s*(?P<bare>[0-9]+)"
    r"|(?:column|col)\s*#?\s*(?P<en>[0-9]+))",
    re.IGNORECASE,
)
_CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _ordinal_number(token: str | None) -> int | None:
    raw = (token or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    if raw in _CN_DIGITS:
        return _CN_DIGITS[raw]
    if raw.startswith("十") and len(raw) == 2:
        return 10 + _CN_DIGITS.get(raw[1], 0)
    if raw.endswith("十") and len(raw) == 2:
        return _CN_DIGITS.get(raw[0], 0) * 10
    if len(raw) == 3 and raw[1] == "十":
        return _CN_DIGITS.get(raw[0], 0) * 10 + _CN_DIGITS.get(raw[2], 0)
    return None


def _replace_ordinal_columns(text: str, columns: list[str]) -> str:
    if not columns:
        return text

    def _replace(match: re.Match[str]) -> str:
        token = (
            match.group("cn")
            or match.group("bare")
            or match.group("en")
        )
        number = _ordinal_number(token)
        if number is None or number < 1 or number > len(columns):
            return match.group(0)
        return f"`{columns[number - 1]}`"

    return _ORDINAL_RE.sub(_replace, text)


def parse_column_mapping_text(
    text: str | None,
    *,
    available_columns: Iterable[str] | None = None,
) -> dict[str, str] | None:
    """Extract explicit user column mappings from natural language.

    Returns an ordered ``{source_column: target_column}`` mapping or ``None``.
    With ``available_columns`` supplied, symmetric expressions such as
    ``"sab就是a1"`` / ``"time对应a1"`` are resolved against the real input
    headers (here ``a1 -> sab`` / ``a1 -> time``).  Directional expressions
    (``"把a1重命名为sab"``, ``"a1 -> sab"``, ``"rename a1 to sab"``) always
    use the stated source -> target order.
    """
    ordered_columns: list[str] = []
    available: set[str] = set()
    if available_columns is not None:
        if isinstance(available_columns, dict):
            values: Iterable[Any] = available_columns.values()
        else:
            values = available_columns  # type: ignore[assignment]
        for item in values:
            if isinstance(item, (list, tuple, set)):
                for col in item:
                    col_s = str(col).strip()
                    if col_s and col_s not in ordered_columns:
                        ordered_columns.append(col_s)
                    key = _lookup_key(col)
                    if key:
                        available.add(key)
            else:
                col_s = str(item).strip()
                if col_s and col_s not in ordered_columns:
                    ordered_columns.append(col_s)
                key = _lookup_key(item)
                if key:
                    available.add(key)
    prepared_text = _replace_ordinal_columns(text or "", ordered_columns)
    entries = _parse_entries(prepared_text)
    if not entries:
        return None
    has_available = bool(available)
    has_mapping_context = bool(_MAPPING_CONTEXT_RE.search(prepared_text))
    result: dict[str, str] = {}
    for left, right, directional, kind in entries:
        if not has_available:
            # "X 作为 <prose>" is almost always a semantic role description,
            # not a rename request; require real headers for this cue.
            if kind == "as":
                continue
            src, dst = left, right
        else:
            left_present = _lookup_key(left) in available
            right_present = _lookup_key(right) in available
            if kind == "as":
                # "X 作为 Y" is a rename only when Y is an actual target
                # column; otherwise it is prose like "cancer_status 作为分组
                # 字段生成分组表" and must not create a bogus mapping.
                if not (left_present and right_present):
                    continue
                src, dst = left, right
                if src == dst:
                    continue
                result[src] = dst
                continue
            if not (left_present or right_present) and not has_mapping_context:
                # Ordinary prose such as "表达类型是 tpm" / "把参数改为..." where
                # neither side is an actual header is not a column mapping.
                continue
            if directional:
                # A rename source must be an actual input column.
                if not left_present:
                    continue
                src, dst = left, right
            elif right_present and not left_present:
                src, dst = right, left
            elif left_present:
                src, dst = left, right
            elif right_present:
                src, dst = right, left
            else:
                src, dst = left, right
        if src == dst:
            continue
        result[src] = dst
    return result or None


def wants_clear_column_mapping(text: str | None) -> bool:
    return bool(_CLEAR_RE.search(text or ""))


def normalize_column_mapping(mapping: Any) -> dict[str, str]:
    """Validate/normalize a mapping object (also accepts a wrapper record)."""
    if not mapping:
        return {}
    if isinstance(mapping, dict) and isinstance(mapping.get("mapping"), dict):
        wrapper_keys = {
            "schema", "mapping", "source_text", "applied",
            "preprocessing_stage", "n_columns",
        }
        if set(mapping) <= wrapper_keys:
            mapping = mapping["mapping"]
    if not isinstance(mapping, dict):
        raise AdapterError("column_mapping 必须是 {源列: 目标列} 对象")
    out: dict[str, str] = {}
    for raw_src, raw_dst in mapping.items():
        src = str(raw_src).strip()
        dst = str(raw_dst).strip()
        if not src or not dst:
            raise AdapterError("column_mapping 的源列名和目标列名都不能为空")
        if src == dst:
            continue
        if src in out and out[src] != dst:
            raise AdapterError(
                f"源列 {src!r} 被映射到多个目标列：{out[src]!r} / {dst!r}"
            )
        out[src] = dst
    return out


def _input_header(path: Path) -> list[str]:
    name = path.name.lower()
    if not (
        path.suffix.lower() in _TABULAR_SUFFIXES
        or name.endswith(_TABULAR_GZ_SUFFIXES)
    ):
        return []
    try:
        header, _rows, _truncated = read_table_sample(path, max_rows=1)
    except (AdapterError, OSError, ValueError):
        return []
    return [str(c) for c in header if str(c).strip()]


def collect_input_columns(inputs: dict[str, Any]) -> dict[str, list[str]]:
    """Return readable table headers for each file input key."""
    headers: dict[str, list[str]] = {}
    for key, value in (inputs or {}).items():
        if not isinstance(value, (str, Path)):
            continue
        path = Path(value)
        if not path.is_file():
            continue
        header = _input_header(path)
        if header:
            headers[str(key)] = header
    return headers


def _match_column(header: list[str], name: str) -> tuple[str | None, bool]:
    """Resolve a declared column name to an actual header column.

    Returns ``(actual_column, ambiguous)``.  Exact match wins, then
    case/whitespace-insensitive match, then punctuation-insensitive match.
    """
    if name in header:
        return name, False
    key = _lookup_key(name)
    exact = [col for col in header if _lookup_key(col) == key]
    if len(exact) == 1:
        return exact[0], False
    if len(exact) > 1:
        return None, True
    loose_key = _loose_key(name)
    if loose_key:
        loose = [col for col in header if _loose_key(col) == loose_key]
        if len(loose) == 1:
            return loose[0], False
        if len(loose) > 1:
            return None, True
    return None, False


def resolve_mapping_for_headers(
    mapping: dict[str, str],
    headers: dict[str, list[str]],
) -> dict[str, str]:
    """Validate a source -> target mapping (direction is never guessed here).

    Symmetric natural-language phrasing (e.g. ``"sab就是a1"``) is resolved by
    ``parse_column_mapping_text(..., available_columns=...)`` before reaching
    this function.  Keeping this stage strict prevents a typo in the source
    column from silently renaming an existing target column.
    """
    resolved: dict[str, str] = {}
    for src, dst in mapping.items():
        if src in resolved and resolved[src] != dst:
            raise AdapterError(
                f"源列 {src!r} 被映射到多个目标列：{resolved[src]!r} / {dst!r}"
            )
        resolved[src] = dst
    return resolved


def apply_column_mapping(
    inputs: dict[str, str | Path],
    out_dir: str | Path,
    mapping: Any,
    *,
    source_text: str | None = None,
) -> tuple[dict[str, str | Path], list[dict[str, Any]], dict[str, Any] | None]:
    """Rename user-declared columns on normalized copies of skill inputs.

    Returns ``(updated_inputs, records, info)``.  Raises ``AdapterError`` with
    an actionable diagnosis when a declared source column is missing, the
    target column already exists, or two sources collide on one target.
    """
    normalized = normalize_column_mapping(mapping)
    if not normalized:
        return dict(inputs), [], None

    headers = collect_input_columns(inputs)
    if not headers:
        raise AdapterError(
            "未找到可读取的表格输入，无法应用列映射。"
        )
    resolved = resolve_mapping_for_headers(normalized, headers)

    plans: dict[str, list[dict[str, Any]]] = {}
    applied: dict[str, dict[str, str]] = {}
    conflicts: list[dict[str, Any]] = []
    matched_sources: set[str] = set()
    unmatched_sources: set[str] = set(resolved)

    for key, header in headers.items():
        header_keys = {_lookup_key(c) for c in header}
        rename: dict[str, str] = {}
        targets: dict[str, str] = {}
        # Resolve sources that exist in this file.
        for src_decl, dst in resolved.items():
            actual, ambiguous = _match_column(header, src_decl)
            if ambiguous:
                raise AdapterError(
                    f"输入 {key} 中有多个列与源列 {src_decl!r} 匹配，无法确定映射目标。"
                )
            if actual is None:
                continue
            matched_sources.add(src_decl)
            unmatched_sources.discard(src_decl)
            if actual == dst:
                continue
            key_dst = _lookup_key(dst)
            if not key_dst:
                raise AdapterError(f"目标列名无效：{dst!r}")
            if key_dst in targets and targets[key_dst] != actual:
                raise AdapterError(
                    f"输入 {key} 中多个源列映射到同一目标列 {dst!r}："
                    f"{targets[key_dst]!r}, {actual!r}。"
                )
            if actual in rename:
                continue
            rename[actual] = dst
            targets[key_dst] = actual

        # A target column may already exist in the input (e.g. the user wants
        # `converted_id` as `gene` while the table already has an Ensembl
        # `gene` column).  Renaming is applied simultaneously, so a chain
        # (`gene -> ensembl`, `converted_id -> gene`) resolves naturally.
        # Any remaining collision is vacated deterministically by renaming
        # the pre-existing column to a unique `__original` name instead of
        # blocking the user's explicit selection.
        if rename:
            occupied = set(header_keys) | set(targets)
            for _ in range(len(header) + len(rename) + 1):
                finals: dict[str, list[str]] = {}
                for col in header:
                    new_name = rename.get(col, col)
                    finals.setdefault(_lookup_key(new_name), []).append(col)
                declared_cols = {
                    targets[k]: rename[targets[k]] for k in targets
                }
                collided = False
                for final_key, cols in finals.items():
                    if len(cols) <= 1:
                        continue
                    declared = [c for c in cols if c in declared_cols]
                    if not declared:
                        continue
                    for col in cols:
                        if col in declared:
                            continue
                        backup = f"{col}__original"
                        suffix = 2
                        while _lookup_key(backup) in occupied:
                            backup = f"{col}__original{suffix}"
                            suffix += 1
                        rename[col] = backup
                        occupied.add(_lookup_key(backup))
                        target_dst = declared_cols[declared[0]]
                        conflicts.append({
                            "input": key,
                            "existing_column": col,
                            "renamed_to": backup,
                            "replaced_by": target_dst,
                        })
                        collided = True
                if not collided:
                    break
            # Final safety check: declared targets must not still collide.
            final_keys: dict[str, int] = {}
            for col in header:
                fk = _lookup_key(rename.get(col, col))
                final_keys[fk] = final_keys.get(fk, 0) + 1
            dupes = sorted(k for k, n in final_keys.items() if n > 1)
            if dupes:
                raise AdapterError(
                    f"输入 {key} 中列映射产生重名列：{dupes}。"
                )
        if rename:
            plans[key] = [
                {"op": "rename_columns", "params": {"mapping": rename}},
            ]
            applied[key] = dict(rename)

    if unmatched_sources:
        available = sorted({c for h in headers.values() for c in h})
        raise AdapterError(
            f"输入数据中未找到待映射的源列：{sorted(unmatched_sources)}；"
            f"可用列：{available[:30]}。"
        )
    if not plans:
        info: dict[str, Any] = {
            "schema": COLUMN_MAPPING_SCHEMA,
            "preprocessing_stage": "column_mapping",
            "mapping": {src: dst for src, dst in resolved.items() if src != dst},
            "applied": {},
            "n_columns": 0,
        }
        if source_text:
            info["source_text"] = source_text
        return dict(inputs), [], info

    # Preserve declared source -> target mapping in the info record.
    display_mapping: dict[str, str] = {}
    for key, rename in applied.items():
        display_mapping.update(rename)
    records = execute_adaptation(
        plans, inputs, Path(out_dir) / "column_mapping"
    )
    info = {
        "schema": COLUMN_MAPPING_SCHEMA,
        "preprocessing_stage": "column_mapping",
        "mapping": display_mapping,
        "applied": applied,
        "n_columns": sum(len(v) for v in applied.values()),
    }
    if conflicts:
        info["conflicts"] = list(conflicts)
    if source_text:
        info["source_text"] = source_text
    detail = "列映射：" + "，".join(
        f"{src} → {dst}" for src, dst in display_mapping.items()
    )
    if conflicts:
        detail += "（冲突列自动改名：" + "，".join(
            f"{c['existing_column']} → {c['renamed_to']}"
            for c in conflicts
        ) + "）"
    for rec in records:
        rec["column_mapping"] = dict(info)
        rec["preprocessing_stage"] = "column_mapping"
        rec["details"] = [detail]
    updated: dict[str, str | Path] = dict(inputs)
    for rec in records:
        updated[rec["input"]] = rec["output"]
    return updated, records, info
