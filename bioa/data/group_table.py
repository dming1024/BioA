"""Shared helpers for sample/group metadata tables.

This module centralizes two things that used to be re-implemented (with
slightly different rules) in preflight, input QC and the dataset flow:

* choosing the sample and grouping columns from metadata tables that may hold
  many extra columns (e.g. ``sample, tissue, cancer_status, sex, ...``);
* parsing natural-language sample-group subset requests such as
  "只保留 Cancer 和 Benign，剔除 Surveillance".

The helpers are deterministic and dependency-free so they can be used from
every layer (preflight, validation, conversation orchestration).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from bioa.execution.adapters import read_table_sample

_NA_VALUES = {"", "na", "nan", "null", "none", "n/a", "nat"}

_SAMPLE_ALIASES = {
    "sample", "sampleid", "sample_id", "samplename", "sample_name",
    "samplenumber", "gsm", "id", "name", "样本", "样本id", "样本名", "样本编号",
    "barcode", "patient", "patientid", "caseid", "title", "entityid",
    "run", "runaccession", "samplebarcode", "bcrpatientbarcode",
    "bcrpatbarcode", "submitterid", "aliquot", "tcgasampleid",
    "tcgasamplebarcode",
}

# Columns whose *name* strongly indicates an experimental grouping field.
_STRONG_GROUP_NAMES = {
    "group", "groupname", "condition", "treatment", "class", "label",
    "phenotype", "分组", "组别", "处理", "类别", "条件", "cohort", "arm",
    "category", "subtype", "diseasetype", "sampletype",
}

# Partial-name keyword weights used to rank candidate grouping columns.
_GROUP_KEYWORDS: tuple[tuple[str, float], ...] = (
    ("cancer", 8.0),
    ("tumor", 8.0),
    ("tumour", 8.0),
    ("carcinoma", 8.0),
    ("diagnosis", 7.0),
    ("disease", 7.0),
    ("condition", 7.0),
    ("group", 7.0),
    ("分组", 7.0),
    ("组别", 7.0),
    ("status", 6.0),
    ("treatment", 6.0),
    ("phenotype", 6.0),
    ("diseasetype", 6.0),
    ("subtype", 5.0),
    ("cohort", 5.0),
    ("class", 4.0),
    ("category", 4.0),
    ("response", 4.0),
    ("arm", 4.0),
    ("sampletype", 4.0),
    ("stage", 3.0),
    ("grade", 3.0),
    ("type", 3.0),
    ("tissue", 2.0),
    ("organ", 1.0),
    ("source", 1.0),
    ("sex", 1.0),
    ("gender", 1.0),
    ("smoking", 1.0),
    ("batch", 0.0),
    ("plate", 0.0),
    ("subject", -5.0),
    ("patient", -5.0),
    ("sample", -5.0),
    ("gsm", -5.0),
    ("title", -4.0),
    ("id", -4.0),
)


def _norm(text: str | None) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def _is_numeric_like(value: str) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


def _column_values(rows: list[list[str]], idx: int) -> list[str]:
    out: list[str] = []
    for row in rows:
        if idx < len(row):
            value = str(row[idx]).strip()
            if value and value.lower() not in _NA_VALUES:
                out.append(value)
    return out


def rank_group_columns(
    header: list[str],
    rows: list[list[str]],
    *,
    sample_col: str | None = None,
) -> list[tuple[float, str]]:
    """Return candidate grouping columns ranked by plausibility (best first).

    Constant / near-unique / numeric columns are penalized rather than
    simply dropped, so an explicitly named ``group`` column is still
    recognized even in tiny or degenerate tables, while low-information
    columns such as a constant ``tissue`` value lose to ``cancer_status``.
    """
    ranked: list[tuple[float, str]] = []
    n_rows = len(rows)
    for idx, col in enumerate(header):
        if sample_col is not None and col == sample_col:
            continue
        vals = _column_values(rows, idx)
        if not vals:
            continue
        distinct = sorted(set(vals))
        n_distinct = len(distinct)
        name = _norm(col)
        if not name:
            continue

        # Skip columns that look like explicit sample/feature identifiers.
        if name in {_norm(a) for a in _SAMPLE_ALIASES} and name != _norm("id"):
            continue

        score = 0.0
        if name in {_norm(a) for a in _STRONG_GROUP_NAMES}:
            score += 12.0
        for keyword, weight in _GROUP_KEYWORDS:
            if keyword in name:
                score += weight
        # Avoid double-counting exact strong names that are also keywords.
        if name in {_norm(a) for a in _STRONG_GROUP_NAMES} and any(
            k in name for k, _ in _GROUP_KEYWORDS if k in {"group", "condition", "treatment"}
        ):
            score -= 2.0

        numeric = sum(1 for v in vals if _is_numeric_like(v))
        if vals and numeric / len(vals) >= 0.8:
            if score < 8.0:
                continue
            score -= 4.0

        if n_distinct < 2:
            score -= 8.0
        elif n_distinct == 2:
            score += 4.0
        elif n_distinct <= 6:
            score += 3.0
        elif n_distinct <= 12:
            score += 1.0
        else:
            score -= 2.0

        # Near-unique columns are almost always IDs, not groups.
        if n_rows >= 4 and n_distinct >= max(2, int(0.8 * len(vals))):
            score -= 8.0
        missing = n_rows - len(vals)
        if n_rows and missing / n_rows > 0.2:
            score -= 4.0
            if missing / n_rows > 0.5:
                score -= 4.0

        if score <= 0.0:
            continue
        ranked.append((score, col))
    ranked.sort(key=lambda item: (-item[0], header.index(item[1])))
    return ranked


def choose_group_column(
    header: list[str],
    rows: list[list[str]],
    *,
    sample_col: str | None = None,
) -> tuple[str | None, str]:
    """Pick the most plausible grouping column; returns ``(column, reason)``."""
    ranked = rank_group_columns(header, rows, sample_col=sample_col)
    if not ranked:
        return None, "no categorical grouping column detected"
    best_score, best_col = ranked[0]
    reason = f"column {best_col!r} scored {best_score:.1f}"
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 2.0:
        reason += f" (runner-up: {ranked[1][1]!r} {ranked[1][0]:.1f})"
    return best_col, reason


def detect_sample_group_columns(
    header: list[str],
    rows: list[list[str]],
) -> tuple[str | None, str | None]:
    """Detect sample-id and grouping column names from a metadata table.

    Falls back to "first column is sample, second column is group" for plain
    two-column tables whose headers are not recognized, matching the long
    standing behavior of the group-table profile.
    """
    sample_col: str | None = None
    for col in header:
        if _norm(col) in {_norm(a) for a in _SAMPLE_ALIASES}:
            sample_col = col
            break
    if sample_col is None and len(header) == 2:
        sample_col = header[0]

    group_col, _ = choose_group_column(header, rows, sample_col=sample_col)
    if group_col is None and len(header) == 2 and sample_col == header[0]:
        group_col = header[1]
    return sample_col, group_col


def read_group_table_info(path: str | Path, *, max_rows: int = 100000) -> dict[str, Any] | None:
    """Read a metadata table and summarize its detected sample/group columns."""
    try:
        header, rows, _ = read_table_sample(path, max_rows=max_rows)
    except OSError:
        return None
    if not header:
        return None
    rows = [[str(c) for c in row] for row in rows if any(str(c).strip() for c in row)]
    sample_col, group_col = detect_sample_group_columns(header, rows)
    samples: list[str] = []
    groups: dict[str, list[str]] = {}
    if sample_col is not None and sample_col in header:
        si = header.index(sample_col)
        gi = header.index(group_col) if group_col in header else None
        for row in rows:
            sample = row[si].strip() if si < len(row) else ""
            if not sample:
                continue
            samples.append(sample)
            if gi is not None:
                group = row[gi].strip() if gi < len(row) else ""
                if group and group.lower() not in _NA_VALUES:
                    groups.setdefault(group, []).append(sample)
    return {
        "path": str(Path(path)),
        "header": header,
        "rows": rows,
        "sample_column": sample_col,
        "group_column": group_col,
        "samples": samples,
        "groups": groups,
        "n_samples": len(samples),
    }


# ---------------------------------------------------------------------------
# Natural-language group subset parsing
# ---------------------------------------------------------------------------

_EXCLUDE_RE = re.compile(
    r"(?:剔除|排除|去掉|去除|删除|删去|移除|不要|不包含|不含|不使用|不用|"
    r"不纳入|不选择|除了|除去|excluding|exclude|except|drop|remove|without|not\s+use)",
    re.IGNORECASE,
)
_RESTRICTIVE_INCLUDE_RE = re.compile(
    r"(?:只保留|仅保留|只使用|仅使用|只用|仅用|只分析|仅分析|只选择|仅选择|"
    r"只取|只要|仅要|只纳入|仅纳入|只看|仅看|只关注|仅关注|只针对|仅针对|"
    r"专门|单独|针对|聚焦|筛选出|筛选|指定|限定为|限制为|"
    r"keep\s+only|only\s+"
    r"(?:use|keep|include|analy[sz]e|select|retain)|only|"
    r"subset\s+to|filter\s+to|restrict\s+to|specified\s+groups?)",
    re.IGNORECASE,
)
_INCLUDE_RE = re.compile(
    r"(?:使用|采用|提取|选择|选取|保留|纳入|分析|using|use|select|include|keep)",
    re.IGNORECASE,
)
_QUESTION_LIKE_RE = re.compile(
    r"(?:多少|几|哪些|哪个|什么|是否|吗|呢|\?|？|\bhow\s+many\b|\bwhich\b|\bwhat\b)",
    re.IGNORECASE,
)
_GROUP_SUBSET_INTENT_RE = re.compile(
    r"(?:只|仅|专门|单独|筛选|指定|限定|选取|选择|抽取|挑出|部分|其中|"
    r"subset|filter|specified|particular|only)"
    r"[^。；;\n]{0,24}(?:分组|组别|类别|group(?:s)?|class(?:es)?)"
    r"|(?:分组|组别|类别|group(?:s)?)[^。；;\n]{0,12}"
    r"(?:只|仅|筛选|指定|subset|filter|only)"
    r"|(?:两|二|2|三|3|几|[0-9]+)\s*(?:个)?\s*(?:分组|组|类|groups?)"
    r"\s*(?:的)?\s*(?:数据|样本|进行|做|用于|分析)",
    re.IGNORECASE,
)


def wants_group_subset(text: str | None) -> bool:
    """Does the message ask to restrict analysis to some (but not all) groups?

    Used to decide when to ask a clarification question if the user did not
    name concrete group labels (e.g. "只分析其中两个分组").
    """
    raw = (text or "").strip()
    if not raw or wants_clear_group_selection(raw):
        return False
    return bool(_GROUP_SUBSET_INTENT_RE.search(raw))
_CLEAR_SELECTION_RE = re.compile(
    r"(?:全部样本|所有样本|全部分组|所有分组|不筛选|不做筛选|取消筛选|清除筛选|"
    r"不(?:做|进行|使用|应用|要).{0,10}(?:样本|分组)?筛选|"
    r"(?:取消|清除|去掉|移除).{0,10}(?:样本|分组)?筛选|"
    r"使用全部|全部\s*[0-9]+\s*(?:个|例)?\s*样本|"
    r"all\s+samples|all\s+groups|no\s+filter|clear\s+filter)",
    re.IGNORECASE,
)


def wants_clear_group_selection(text: str | None) -> bool:
    return bool(text and _CLEAR_SELECTION_RE.search(text))


# Contrast expressions (A_vs_B / "A 相对 B" / "contrast=A_vs_B") name the
# comparison direction, NOT a sample subset.  Mask them before group-label
# parsing so "Cancer_vs_Benign" never turns into "keep Cancer + Benign only".
_CONTRAST_SPAN_RES = (
    re.compile(r"(?i)\bcontrast(?:s)?\s*=\s*[^\s,，;；()（）]+"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9_])[A-Za-z0-9][A-Za-z0-9_.\-]*"
        r"(?:\s*_vs_\s*|\s+vs\.?\s+|\s+versus\s+)"
        r"[A-Za-z0-9][A-Za-z0-9_.\-]*"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z0-9_])[A-Za-z0-9][A-Za-z0-9_.\-]*\s*"
        r"(?:相对|相比于|相比|对比于|对比)\s*"
        r"[A-Za-z0-9][A-Za-z0-9_.\-]*"
    ),
)


def _mask_contrast_spans(text: str) -> str:
    masked = text or ""
    for pattern in _CONTRAST_SPAN_RES:
        masked = pattern.sub(lambda m: " " * len(m.group(0)), masked)
    return masked


def _label_pattern(label: str) -> str:
    parts = [p for p in re.split(r"\s+", label.strip()) if p]
    return r"\s+".join(re.escape(p) for p in parts)


def _labels_in_clause(clause: str, available: list[str]) -> list[str]:
    """Return group labels present as standalone tokens in ``clause``.

    Matching is boundary-aware (ASCII identifiers such as ``cancer_status``
    must not match the group label ``Cancer``).  Longest labels are matched
    first and their spans masked so shorter labels cannot match inside them.
    """
    text = clause or ""
    if not text.strip():
        return []
    found: list[str] = []
    masked = text
    ordered = sorted(available, key=lambda g: len(g), reverse=True)
    for label in ordered:
        pat = _label_pattern(label)
        if not pat:
            continue
        regex = re.compile(
            rf"(?<![A-Za-z0-9_]){pat}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        )
        match = regex.search(masked)
        if match is None:
            continue
        found.append(label)
        masked = (
            masked[: match.start()]
            + (" " * (match.end() - match.start()))
            + masked[match.end():]
        )
    return [g for g in available if g in found]


def _labels_with_counts(text: str, available: list[str]) -> list[str]:
    found: list[str] = []
    for label in available:
        esc = re.escape(label.strip())
        if not esc:
            continue
        patterns = (
            rf"(?<![A-Za-z0-9_]){esc}\s*[（(]\s*\d+\s*[)）]",
            rf"\d+\s*(?:例|个|samples?|cases?)?\s*[（(]?\s*{esc}(?![A-Za-z0-9_])",
            rf"(?<![A-Za-z0-9_]){esc}\s*[:：]?\s*\d+\s*(?:例|个|samples?|cases?)",
        )
        if any(re.search(pat, text, re.IGNORECASE) for pat in patterns):
            found.append(label)
    return found


def _group_cue_segments(sentence: str) -> list[tuple[str, str]]:
    """Split a sentence into ``(kind, text_after_cue_until_next_cue)``."""
    candidates: list[tuple[int, int, str]] = []
    for match in _EXCLUDE_RE.finditer(sentence):
        candidates.append((match.start(), match.end(), "exclude"))
    for match in _RESTRICTIVE_INCLUDE_RE.finditer(sentence):
        candidates.append((match.start(), match.end(), "restrictive"))
    for match in _INCLUDE_RE.finditer(sentence):
        candidates.append((match.start(), match.end(), "include"))
    priority = {"exclude": 0, "restrictive": 1, "include": 2}
    candidates.sort(key=lambda item: (item[0], priority[item[2]], -(item[1] - item[0])))
    chosen: list[tuple[int, int, str]] = []
    for start, end, kind in candidates:
        if any(start < c_end and c_start < end for c_start, c_end, _ in chosen):
            continue
        chosen.append((start, end, kind))
    chosen.sort(key=lambda item: item[0])
    segments: list[tuple[str, str]] = []
    for idx, (_, end, kind) in enumerate(chosen):
        next_start = chosen[idx + 1][0] if idx + 1 < len(chosen) else len(sentence)
        segments.append((kind, sentence[end:next_start]))
    return segments


def parse_group_selection_text(
    text: str | None,
    available_groups: Iterable[str],
) -> dict[str, Any] | None:
    """Resolve a natural-language subset request into concrete group labels.

    Returns ``None`` when the message does not express a subset, or when the
    resolved subset would keep every available group (a no-op).  Recognized
    patterns include explicit exclusions ("剔除 Surveillance"), restrictive
    inclusions ("只使用 Cancer 和 Benign"), soft inclusions when two or more
    known labels are named ("使用 cancer 和 Benign 两类"), and count-annotated
    labels ("Cancer(10) + Benign(4)", "10个cancer").
    """
    raw = (text or "").strip()
    if not raw:
        return None
    available: list[str] = []
    seen_norm: set[str] = set()
    for group in available_groups:
        label = str(group).strip()
        if not label or label.lower() in _NA_VALUES:
            continue
        n = _norm(label)
        if not n or n in seen_norm:
            continue
        seen_norm.add(n)
        available.append(label)
    if len(available) < 2:
        return None

    # Contrast specifications (Cancer_vs_Benign, "Cancer 相对 Benign",
    # contrast=...) describe a comparison, never a sample subset.
    work = _mask_contrast_spans(raw)

    excluded: list[str] = []
    restrictive: list[str] = []
    soft: list[str] = []
    for sentence in re.split(r"[。；;\n]+", work):
        if not sentence.strip():
            continue
        for kind, segment_text in _group_cue_segments(sentence):
            labels = _labels_in_clause(segment_text, available)
            if kind == "exclude":
                for label in labels:
                    if label not in excluded:
                        excluded.append(label)
            elif kind == "restrictive":
                for label in labels:
                    if label not in restrictive:
                        restrictive.append(label)
            else:
                for label in labels:
                    if label not in soft:
                        soft.append(label)
        # Trailing "only" (e.g. "Cancer group only") puts labels before the
        # cue; capture them as restrictive.
        trailing_only = re.search(r"\bonly\b", sentence, re.IGNORECASE)
        if trailing_only is not None:
            before = sentence[: trailing_only.start()]
            for label in _labels_in_clause(before, available):
                if label not in restrictive:
                    restrictive.append(label)
        # Group-mention heuristic: "Cancer 和 Benign 组的数据做 PCA" or
        # "Cancer 组的样本做分析" names explicit group(s) without an
        # inclusion cue.  Questions like "Cancer 组有几个样本" are excluded.
        if not _QUESTION_LIKE_RE.search(sentence):
            labels_in_sentence = _labels_in_clause(sentence, available)
            has_group_token = bool(
                re.search(r"(?:分组|组别|组|group)", sentence, re.IGNORECASE)
            )
            if labels_in_sentence and has_group_token:
                if len(labels_in_sentence) >= 2:
                    for label in labels_in_sentence:
                        if label not in restrictive and label not in soft:
                            soft.append(label)
                elif len(labels_in_sentence) == 1:
                    label = labels_in_sentence[0]
                    adjacency = re.search(
                        rf"(?:{re.escape(label)}\s*(?:分组|组别|组)|"
                        rf"(?:分组|组别|组)\s*{re.escape(label)})",
                        sentence,
                        re.IGNORECASE,
                    )
                    if adjacency and re.search(
                        r"(?:数据|样本|分析|做|用于|质控|pca|差异|聚类|wgcna|"
                        r"enrichment|回归|分析)",
                        sentence,
                        re.IGNORECASE,
                    ):
                        if label not in soft:
                            soft.append(label)

    # Count-annotated labels (e.g. "Cancer(10) + Benign(4)") act as
    # restrictive inclusion hints, unless they occur only inside an explicit
    # exclusion phrase ("剔除 Surveillance(1)").
    counted_raw = _labels_with_counts(work, available)
    # Explicit "X 和 Y 两组/两个分组" wording (even without 只/仅) is a
    # restrictive two-group selection request.
    group_count_raw: list[str] = []
    for sentence in re.split(r"[。；;\n]+", work):
        if not re.search(
            r"(?:两|二|2|三|3|四|4|几|[0-9]+)\s*(?:个)?\s*"
            r"(?:分组|组|类|groups?)",
            sentence,
            re.IGNORECASE,
        ):
            continue
        for label in _labels_in_clause(sentence, available):
            if label not in group_count_raw:
                group_count_raw.append(label)
    counted = [
        label
        for label in dict.fromkeys([*counted_raw, *group_count_raw])
        if (label not in excluded) or (label in restrictive) or (label in soft)
    ]

    included_raw: list[str] = []
    for label in [*restrictive, *soft, *counted]:
        if label not in included_raw:
            included_raw.append(label)

    has_restrictive = bool(restrictive) or bool(counted)
    # A soft "使用 X" mention of a single label is usually just describing a
    # contrast ("使用 Cancer 做...") rather than a sample subset; require at
    # least two labels unless the wording is explicitly restrictive.  A
    # single group is accepted when the message explicitly says "X 组/分组"
    # (e.g. "使用 Cancer 组的数据做 PCA").
    if not has_restrictive and len(included_raw) < 2:
        if len(included_raw) == 1 and re.search(
            r"(?:分组|组别|组|group)", work, re.IGNORECASE
        ):
            has_restrictive = True
        else:
            included_raw = []

    if not excluded and not included_raw:
        return None

    included_ordered = [g for g in available if g in included_raw]
    excluded_set = set(excluded)
    base = included_ordered if included_ordered else available
    keep = [g for g in base if g not in excluded_set]
    if not keep:
        return None
    if set(keep) == set(available):
        return None
    dropped = [g for g in available if g not in keep]
    return {
        "keep_groups": keep,
        "excluded_groups": dropped,
        "matched_included": included_ordered,
        "matched_excluded": excluded,
    }


def group_subset_clarification(
    text: str | None, available_groups: Iterable[str]
) -> str | None:
    """Return a clarification question for an underspecified group subset.

    Example: "只分析其中两个分组" without naming which groups.  If concrete
    labels are present the parser resolves them (or determines the request is
    a no-op), so no clarification is needed here.
    """
    raw = (text or "").strip()
    groups = [str(g).strip() for g in available_groups if str(g).strip()]
    if not raw or len(groups) < 2 or not wants_group_subset(raw):
        return None
    if _labels_in_clause(raw, groups):
        # The user did name group labels; parse_group_selection_text either
        # resolved them or found the selection is a no-op.
        return None
    shown = "、".join(groups[:20])
    return (
        "已识别到你想只分析部分分组，但还没有确定具体保留哪些分组。"
        f"当前数据包含分组：{shown}。\n"
        "请直接说明要保留或剔除的分组名称，例如："
        f"“只保留 {groups[0]} 和 {groups[1]} 组”或“剔除 {groups[-1]} 组”。"
    )
