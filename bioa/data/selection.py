"""Unified user-driven data subset selection.

BioA lets users restrict an analysis to part of a dataset using natural
language, for example:

* group-level: "只保留 Cancer 和 Benign，剔除 Surveillance"
* sample-level: "只使用样本 ST-1, ST-2, ST-5 做 PCA"
* sample ranges: "使用 ST-1 到 ST-5" / "only use samples ST-1 to ST-5"
* combined: "使用 Cancer 组并排除 ST-9"
* clearing: "使用全部样本 / 取消筛选"

This module is the deterministic parser for that request and defines the
canonical ``bioa.sample_selection/v1`` selection object consumed by
``bioa.execution.preflight.prepare_input_adaptation(sample_selection=...)``.
It never reads or writes data files; validation against real sample IDs and
group labels happens in the orchestration layer and preflight adapter.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from bioa.data.group_table import (
    _norm,
    parse_group_selection_text,
    wants_clear_group_selection,
)

SAMPLE_SELECTION_SCHEMA = "bioa.sample_selection/v1"

_EXCLUDE_CUE = re.compile(
    r"(?:剔除|排除|去掉|去除|删除|删去|移除|不要|不包含|不含|不使用|不用|"
    r"不纳入|不选择|除了|除去|excluding|exclude|except|drop|remove|without|not\s+use)",
    re.IGNORECASE,
)
_INCLUDE_CUE = re.compile(
    r"(?:只保留|仅保留|只使用|仅使用|只用|仅用|只分析|仅分析|只选择|仅选择|"
    r"只取|只要|仅要|只纳入|仅纳入|保留|选择|选取|使用|采用|提取|纳入|筛选|"
    r"指定|限定|用|"
    r"keep\s+only|only\s+(?:use|keep|include|analy[sz]e|select|retain)|"
    r"using|use|include|select|keep|specified|filter)",
    re.IGNORECASE,
)
_SAMPLE_COLON_CUE = re.compile(r"(?:样本|sample(?:s)?)\s*[:：]", re.IGNORECASE)
_RANGE_CUE = re.compile(r"(?:到|至|~|～|\bto\b)", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"[。；;\n]+")


def _sample_occurrences(
    sentence: str, available: list[str]
) -> list[tuple[int, int, str]]:
    occurrences: list[tuple[int, int, str]] = []
    ordered = sorted(available, key=lambda s: len(s), reverse=True)
    for sample in ordered:
        token = sample.strip()
        if not token:
            continue
        esc = re.escape(token)
        if token.isdigit():
            # Numeric-only sample IDs are too ambiguous (and "14 个/例" is a
            # count, not a sample ID); require a standalone token and a
            # "sample" cue in the sentence (checked by the caller).
            pattern = rf"(?<![A-Za-z0-9_.-]){esc}(?![A-Za-z0-9_.-])(?!\s*(?:例|个))"
        elif re.fullmatch(r"[A-Za-z0-9_.-]+", token):
            pattern = rf"(?<![A-Za-z0-9_.-]){esc}(?![A-Za-z0-9_.-])"
        else:
            pattern = re.escape(token)
        for match in re.finditer(pattern, sentence, re.IGNORECASE):
            occurrences.append((match.start(), match.end(), sample))
    occurrences.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    # Drop any overlapping span (defensive for overlapping sample ID patterns).
    selected: list[tuple[int, int, str]] = []
    last_end = -1
    for start, end, sample in occurrences:
        if start < last_end:
            continue
        selected.append((start, end, sample))
        last_end = end
    return selected


def _cue_spans(sentence: str) -> list[tuple[int, str]]:
    exclude_spans: list[tuple[int, int]] = []
    cues: list[tuple[int, str]] = []
    for match in _EXCLUDE_CUE.finditer(sentence):
        exclude_spans.append((match.start(), match.end()))
        cues.append((match.start(), "exclude"))
    for match in _INCLUDE_CUE.finditer(sentence):
        if any(lo <= match.start() < hi for lo, hi in exclude_spans):
            continue
        cues.append((match.start(), "include"))
    for match in _SAMPLE_COLON_CUE.finditer(sentence):
        if any(lo <= match.start() < hi for lo, hi in exclude_spans):
            continue
        cues.append((match.start(), "include"))
    cues.sort(key=lambda item: item[0])
    return cues


def _expand_ranges(
    sentence: str,
    included_occs: list[tuple[int, int, str]],
    available: list[str],
) -> list[str]:
    """Expand ``ST-1 到 ST-5`` style ranges over the available sample order."""
    if len(included_occs) < 2 or not _RANGE_CUE.search(sentence):
        return [s for _, _, s in included_occs]
    index = {sample: idx for idx, sample in enumerate(available)}
    included = {sample for _, _, sample in included_occs}
    ordered_occs = sorted(included_occs, key=lambda item: item[0])
    for left, right in zip(ordered_occs, ordered_occs[1:]):
        between = sentence[left[1]:right[0]]
        if not _RANGE_CUE.search(between):
            continue
        a = index.get(left[2])
        b = index.get(right[2])
        if a is None or b is None:
            continue
        if a > b:
            a, b = b, a
        included.update(available[a:b + 1])
    return [sample for sample in available if sample in included]


def parse_sample_selection_text(
    text: str | None,
    available_samples: Iterable[str],
) -> dict[str, Any] | None:
    """Resolve explicit sample-ID inclusion/exclusion mentions.

    Returns ``{"keep_samples": [...], "included_samples": [...],
    "excluded_samples": [...]}`` or ``None`` when no sample-level subset is
    requested (or the request is a no-op keeping every available sample).
    """
    raw = (text or "").strip()
    if not raw:
        return None
    available: list[str] = []
    seen: set[str] = set()
    for sample in available_samples:
        token = str(sample).strip()
        key = _norm(token)
        if not token or not key or key in seen:
            continue
        seen.add(key)
        available.append(token)
    if len(available) < 1:
        return None

    included: set[str] = set()
    excluded: set[str] = set()
    for sentence in _SENTENCE_SPLIT_RE.split(raw):
        if not sentence.strip():
            continue
        occurrences = _sample_occurrences(sentence, available)
        if not occurrences:
            continue
        numeric_ids = [s for s in available if s.isdigit()]
        if numeric_ids and not re.search(r"(?:样本|sample(?:s)?|例|号)", sentence, re.I):
            occurrences = [occ for occ in occurrences if not occ[2].isdigit()]
            if not occurrences:
                continue
        cues = _cue_spans(sentence)
        if not cues:
            continue
        included_occs: list[tuple[int, int, str]] = []
        for start, end, sample in occurrences:
            prior = [cue for cue in cues if cue[0] <= start]
            if not prior:
                continue
            kind = prior[-1][1]
            if kind == "exclude":
                excluded.add(sample)
            else:
                included_occs.append((start, end, sample))
                included.add(sample)
        if included_occs:
            expanded = _expand_ranges(sentence, included_occs, available)
            included.update(expanded)

    if not included and not excluded:
        return None
    if included:
        included_ordered = [s for s in available if s in included]
        keep = [s for s in included_ordered if s not in excluded]
    else:
        included_ordered = []
        keep = [s for s in available if s not in excluded]
    if not keep:
        return None
    if set(keep) == set(available) and not excluded:
        return None
    return {
        "keep_samples": keep,
        "included_samples": included_ordered,
        "excluded_samples": [s for s in available if s in excluded],
    }


def group_ids_for_samples(
    samples: Iterable[str], groups: dict[str, list[str]] | None
) -> list[str]:
    """Return group labels (in group-table order) represented by ``samples``."""
    if not groups:
        return []
    wanted = {_norm(s) for s in samples}
    return [
        label for label, members in groups.items()
        if any(_norm(m) in wanted for m in members)
    ]


def build_sample_selection(
    text: str | None,
    *,
    available_groups: Iterable[str],
    available_samples: Iterable[str],
    groups: dict[str, list[str]] | None = None,
) -> dict[str, Any] | None:
    """Parse group + sample subset instructions into one canonical selection."""
    raw = (text or "").strip()
    if not raw:
        return None
    groups_list = [str(g).strip() for g in available_groups if str(g).strip()]
    samples_list = [str(s).strip() for s in available_samples if str(s).strip()]
    group_sel = (
        parse_group_selection_text(raw, groups_list) if len(groups_list) >= 2 else None
    )
    sample_sel = parse_sample_selection_text(raw, samples_list)
    if group_sel is None and sample_sel is None:
        return None
    selection: dict[str, Any] = {
        "schema": SAMPLE_SELECTION_SCHEMA,
        "source_text": raw[:300],
    }
    if group_sel is not None:
        selection["keep_groups"] = list(group_sel.get("keep_groups") or [])
        selection["excluded_groups"] = list(group_sel.get("excluded_groups") or [])
    if sample_sel is not None:
        keep_samples = list(sample_sel.get("keep_samples") or [])
        if group_sel is not None and groups:
            allowed = {
                member
                for label in group_sel.get("keep_groups") or []
                for member in groups.get(label, [])
            }
            keep_samples = [s for s in keep_samples if s in allowed]
        if not keep_samples:
            return None
        selection["keep_samples"] = keep_samples
        selection["excluded_samples"] = list(
            sample_sel.get("excluded_samples") or []
        )
        selection["explicit_sample_filter"] = True
    # If the combined request is a no-op (every group/sample kept), ignore it.
    if (
        selection.get("keep_groups")
        and len(selection["keep_groups"]) == len(groups_list)
        and not selection.get("keep_samples")
    ):
        return None
    return selection


def validate_stored_selection(
    stored: dict[str, Any] | None,
    *,
    available_groups: Iterable[str],
    available_samples: Iterable[str],
    groups: dict[str, list[str]] | None = None,
) -> dict[str, Any] | None:
    """Re-project a persisted selection onto the currently available data.

    When inputs have already been replaced by filtered copies, the stored
    selection keeps surfacing (for proposal transparency) without looping.
    """
    if not isinstance(stored, dict):
        return None
    groups_list = [str(g).strip() for g in available_groups if str(g).strip()]
    samples_list = [str(s).strip() for s in available_samples if str(s).strip()]
    selection: dict[str, Any] = {"schema": SAMPLE_SELECTION_SCHEMA}
    if stored.get("keep_groups"):
        keep_groups = [g for g in stored["keep_groups"] if g in groups_list]
        if keep_groups:
            selection["keep_groups"] = keep_groups
        selection["excluded_groups"] = list(stored.get("excluded_groups") or [])
    explicit = bool(
        stored.get("explicit_sample_filter")
        or stored.get("keep_samples")
        or stored.get("excluded_samples")
    )
    if explicit:
        stored_keep = list(stored.get("keep_samples") or [])
        if stored_keep:
            keep_samples = [s for s in stored_keep if s in samples_list]
            if not keep_samples:
                keep_samples = stored_keep
            selection["keep_samples"] = keep_samples
        else:
            excluded = {_norm(s) for s in stored.get("excluded_samples") or []}
            selection["keep_samples"] = [
                s for s in samples_list if _norm(s) not in excluded
            ]
        excluded_samples = list(stored.get("excluded_samples") or [])
        if excluded_samples:
            selection["excluded_samples"] = excluded_samples
        selection["explicit_sample_filter"] = True
    if stored.get("source_text"):
        selection["source_text"] = stored["source_text"]
    if not (selection.get("keep_groups") or selection.get("keep_samples")):
        return None
    if groups and selection.get("keep_groups") and len(groups_list) == len(selection["keep_groups"]):
        if set(selection["keep_groups"]) == set(groups_list) and not selection.get("keep_samples"):
            # Already materialized full data (e.g. legacy stored no-op):
            # keep group fields for display only when an exclusion is recorded.
            if not stored.get("excluded_groups"):
                return None
    return selection


def selection_display_parts(selection: dict[str, Any] | None) -> list[str]:
    """Human-readable Chinese labels for proposal cards / notes."""
    if not isinstance(selection, dict):
        return []
    parts: list[str] = []
    keep_groups = [str(g) for g in selection.get("keep_groups") or []]
    excluded_groups = [str(g) for g in selection.get("excluded_groups") or []]
    if keep_groups:
        parts.append("保留分组 " + "、".join(keep_groups))
    if excluded_groups:
        parts.append("剔除分组 " + "、".join(excluded_groups))
    explicit = bool(
        selection.get("explicit_sample_filter")
        or selection.get("keep_samples")
        or selection.get("excluded_samples")
    )
    if explicit:
        keep_samples = [str(s) for s in selection.get("keep_samples") or []]
        excluded_samples = [str(s) for s in selection.get("excluded_samples") or []]
        if keep_samples:
            shown = "、".join(keep_samples[:8])
            if len(keep_samples) > 8:
                shown += " 等"
            parts.append(f"保留样本 {len(keep_samples)} 个（{shown}）")
        if excluded_samples:
            parts.append("剔除样本 " + "、".join(excluded_samples[:8]))
    return parts


__all__ = [
    "SAMPLE_SELECTION_SCHEMA",
    "build_sample_selection",
    "group_ids_for_samples",
    "parse_group_selection_text",
    "parse_sample_selection_text",
    "selection_display_parts",
    "validate_stored_selection",
    "wants_clear_group_selection",
]
