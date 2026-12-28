"""Deterministic LLM-context compression helpers.

Long-running BioA sessions accumulate large structured summaries (for example
enrichment summaries with thousands of zero-overlap pathway names) and long
message histories.  These helpers bound the payload sent to the planning LLM
without discarding the scientific facts needed for grounded answers.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

# Runtime/internal fields that should never be sent to the planning LLM.
_SKIP_MEMORY_KEYS = {
    "conversation_state",
    "token_usage",
    "last_plan_results",
    "pending_task_id",
    "pending_skill",
}
_SKIP_MEMORY_PREFIXES = (
    "analysis_request:",
    "pending_plan_record:",
    "plan_results:",
    "dataset_spec:",
    "pending_workflow_plan:",
    "pending_workflow_plan_hash:",
    "workflow_request:",
    "data_interview:",
    "column_mapping_clarification:",
    "multi_plan:",
    "multi_plan_for_",
)
_SUMMARY_PRIORITY_KEYS = (
    "method",
    "contrast",
    "contrasts",
    "expression_type",
    "inference_type",
    "n_tested",
    "n_significant",
    "n_up",
    "n_down",
    "n_selected_genes",
    "n_selected_up",
    "n_selected_down",
    "n_background_genes",
    "n_pathways_tested",
    "n_gene_sets",
    "n_significant_pathways",
    "top_pathway",
    "gene_set_source",
    "gene_set_collection",
    "direction",
    "n_genes",
    "n_samples",
    "n_groups",
    "median_library_size",
    "pc1_variance_pct",
    "pc2_variance_pct",
    "n_genes_input",
    "n_de_genes_matched",
    "n_plotted",
    "n_clusters",
    "cluster_sizes",
    "mean_offdiag_correlation",
    "design_kind",
    "design_formula",
    "residual_df",
    "paired",
    "subject_column",
    "batch_column",
    "groups",
    "warnings",
    "style",
    "figures",
    "top_genes",
    "top_significant_genes",
    "top_pathway",
    "pca_variance",
    "expression",
)
_ARTIFACT_KEYS = {
    "artifact",
    "kind",
    "path",
    "size_bytes",
    "sha256",
    "skill",
    "task_id",
    "run_id",
    "artifact_id",
}


def _scalar(value: Any, *, max_str: int = 240) -> Any:
    if isinstance(value, str):
        return value if len(value) <= max_str else value[: max_str - 1] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:max_str]


def _compact_value(
    value: Any,
    *,
    max_str: int = 240,
    max_list: int = 25,
    max_dict: int = 25,
    depth: int = 0,
) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return _scalar(value, max_str=max_str)
    if depth >= 4:
        return _scalar(str(value), max_str=max_str)
    if isinstance(value, (list, tuple)):
        items = list(value)
        if len(items) <= max_list and all(
            not isinstance(x, (dict, list, tuple)) for x in items
        ):
            return [_scalar(x, max_str=max_str) for x in items]
        return [
            _compact_value(
                x, max_str=max_str, max_list=max_list, max_dict=max_dict, depth=depth + 1
            )
            for x in items[:max_list]
        ]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= max_dict:
                break
            out[str(k)] = _compact_value(
                v, max_str=max_str, max_list=max_list, max_dict=max_dict, depth=depth + 1
            )
        return out
    return _scalar(str(value), max_str=max_str)


def compact_summary(summary: Any, *, max_chars: int = 2600) -> Any:
    """Return a bounded copy of a skill summary dict for LLM prompts."""
    if not isinstance(summary, dict):
        return _compact_value(summary)
    compact: dict[str, Any] = {}
    for key, value in summary.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            compact[key] = _scalar(value)
        elif isinstance(value, (list, tuple)):
            items = list(value)
            if key in ("top_genes", "top_significant_genes", "warnings", "genes"):
                compact[key] = [
                    _scalar(x, max_str=120) for x in items[:15]
                ]
            elif len(items) <= 15 and all(
                not isinstance(x, (dict, list, tuple)) for x in items
            ):
                compact[key] = [_scalar(x, max_str=120) for x in items]
            elif len(items) <= 8 and all(isinstance(x, dict) for x in items):
                compact[key] = [
                    _compact_value(x, max_str=120, max_list=8, max_dict=12, depth=1)
                    for x in items[:8]
                ]
            # Large derived arrays (e.g. 9000 zero-overlap pathway names) are
            # omitted; their scalar counts remain in the summary.
        elif isinstance(value, dict):
            size = len(json.dumps(value, ensure_ascii=False, default=str))
            if size <= 1200:
                compact[key] = _compact_value(
                    value, max_str=160, max_list=15, max_dict=20, depth=1
                )
            else:
                compact[key] = _compact_value(
                    value, max_str=100, max_list=8, max_dict=12, depth=1
                )
    encoded = json.dumps(compact, ensure_ascii=False, default=str)
    if len(encoded) <= max_chars:
        return compact
    priority = {k: compact[k] for k in _SUMMARY_PRIORITY_KEYS if k in compact}
    if len(json.dumps(priority, ensure_ascii=False, default=str)) <= max_chars:
        return priority
    scalars = {
        k: v
        for k, v in priority.items()
        if isinstance(v, (str, int, float, bool)) or v is None
    }
    for key in ("warnings", "top_genes", "top_significant_genes", "style", "figures"):
        if key in priority:
            val = priority[key]
            if len(json.dumps(val, ensure_ascii=False, default=str)) <= 500:
                scalars[key] = val
    return scalars


def compact_memory(memory: dict[str, Any] | None, *, max_value_chars: int = 1600) -> dict[str, Any]:
    """Drop runtime bookkeeping and bound every project-memory value."""
    out: dict[str, Any] = {}
    for key, value in (memory or {}).items():
        key_s = str(key)
        if key_s in _SKIP_MEMORY_KEYS:
            continue
        if any(key_s.startswith(prefix) for prefix in _SKIP_MEMORY_PREFIXES):
            continue
        if key_s == "last_summary" or key_s.startswith("summary:"):
            out[key_s] = compact_summary(value)
            continue
        if key_s.startswith("latest_artifact:") or key_s == "latest_artifacts":
            if isinstance(value, dict):
                if key_s == "latest_artifacts":
                    out[key_s] = {
                        str(k): {
                            ak: _scalar(av, max_str=300)
                            for ak, av in item.items()
                            if ak in _ARTIFACT_KEYS
                        }
                        for k, item in list(value.items())[:20]
                        if isinstance(item, dict)
                    }
                else:
                    out[key_s] = {
                        ak: _scalar(av, max_str=300)
                        for ak, av in value.items()
                        if ak in _ARTIFACT_KEYS
                    }
            else:
                out[key_s] = _compact_value(value, max_str=300)
            continue
        if isinstance(value, dict) and key_s.startswith(("latest_result:", "latest_run:")):
            out[key_s] = _compact_value(value, max_str=200, max_list=8, max_dict=15)
            continue
        compacted = _compact_value(value, max_str=240, max_list=15, max_dict=20)
        if len(json.dumps(compacted, ensure_ascii=False, default=str)) > max_value_chars:
            if isinstance(compacted, dict):
                compacted = {
                    k: _scalar(v, max_str=160)
                    for k, v in compacted.items()
                    if isinstance(v, (str, int, float, bool)) or v is None
                }
            else:
                compacted = _scalar(str(compacted), max_str=max_value_chars)
        out[key_s] = compacted
    return out


def compress_recent_messages(
    messages: Iterable[dict[str, Any]] | None,
    *,
    max_recent: int = 8,
    max_chars: int = 400,
    max_digest_chars: int = 1200,
) -> tuple[list[dict[str, str]], str]:
    """Keep the last N messages verbatim-ish and digest older ones."""
    rows: list[dict[str, str]] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = str(item.get("content") or "")
        if len(content) > max_chars:
            content = content[: max_chars - 1] + "…"
        rows.append({"role": role, "content": content})
    if len(rows) <= max_recent:
        return rows[-max_recent:], ""
    older = rows[:-max_recent] if max_recent > 0 else rows
    recent = rows[-max_recent:] if max_recent > 0 else []
    lines: list[str] = []
    for item in older:
        role = item.get("role") or "msg"
        content = str(item.get("content") or "")
        snippet = content[:180] + ("…" if len(content) > 180 else "")
        lines.append(f"{role}: {snippet}")
    digest = "\n".join(lines)
    if len(digest) > max_digest_chars:
        keep = max(0, max_digest_chars - 1)
        digest = "…" + digest[-keep:] if keep else "…"
    return recent, digest
