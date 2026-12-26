"""Unified deterministic preprocessing layer (subset selection + input roles).

BioA's scientific analysis is performed only by certified skills.  Input
preprocessing belongs to BioA itself and is implemented deterministically in
Python (no LLM-generated conversion code):

* recognize which inputs are expression matrices, sample/group metadata
  tables, sample-level tables, or directories;
* apply the canonical ``bioa.sample_selection/v1`` subset request consistently
  to **every** relevant input before the skill runs: matrices lose excluded
  sample columns/rows, metadata/group/sample tables lose excluded rows, and
  other annotation columns are preserved;
* keep original files read-only and materialize normalized CSV copies with
  adaptation records/provenance.

This generalizes the previous counts/group-only behavior so that skills using
``expression_matrix``, generic expression matrices (e.g. WGCNA), generic
sample metadata (e.g. batch correction) and sample-level clinical tables can
all be subsetted with the same audited pipeline.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from bioa.data.group_table import (
    _NA_VALUES,
    _norm,
    choose_group_column,
    detect_sample_group_columns,
    rank_group_columns,
)
from bioa.data.selection import (
    SAMPLE_SELECTION_SCHEMA,
    selection_display_parts,
)
from bioa.execution.adapters import (
    AdapterError,
    execute_adaptation,
    read_first_column_values,
    read_table,
    read_table_sample,
)

_MATRIX_PROFILES = {"counts_matrix", "expression_matrix"}
_GROUP_PROFILES = {
    "sample_group_table",
    "sample_metadata",
    "group_table",
    "metadata",
}
_UNSUPPORTED_FILTER_PROFILES = {
    "gmt",
    "series_matrix",
    "ranked_gene_list",
    "de_result_table",
    "de_result",
    "enrichment_result",
    "enrichment_result_table",
    "gene_list",
}
_TABULAR_SUFFIXES = {
    ".csv", ".tsv", ".txt", ".tab", ".dat", ".gz", ".xlsx", ".xlsm", ".xls",
}

# First-column names that unambiguously describe a per-sample table rather
# than a gene-by-sample expression matrix.
_STRONG_SAMPLE_HEADERS = {
    "sample", "samples", "sampleid", "samplename", "samplenumber", "gsm",
    "样本", "样本id", "样本名", "样本编号",
    "patient", "patientid", "subject", "subjectid", "donor", "donorid",
    "cellline", "celllinename", "cell_line", "run", "runaccession",
    "barcode", "aliquot", "submitterid", "individual", "individualid",
    "tcgasampleid", "tcgasamplebarcode", "tumorsamplebarcode",
    "tumor_sample_barcode", "samplebarcode", "sample_barcode",
    "cell_line_name", "cellline_name", "specimen", "specimenid",
    "casename", "caseid",
}


def resolve_input_profile(spec: Any) -> str | None:
    """Resolve ``profile:<name>`` from a skill input spec (same as preflight)."""
    fmt = getattr(spec, "format", None)
    if not fmt:
        return None
    text = str(fmt).strip()
    if text.startswith("profile:"):
        return text.split(":", 1)[1].strip() or None
    return text or None


@dataclass
class InputRole:
    """Detected preprocessing role of one skill input file."""

    key: str
    path: Path
    profile: str | None
    kind: str  # matrix | group_table | sample_table | directory | other
    sample_column: str | None = None
    group_column: str | None = None
    orientation: str | None = None
    header: list[str] = field(default_factory=list)
    sample_names: list[str] = field(default_factory=list)
    sample_columns: list[str] = field(default_factory=list)
    required: bool = False


def _read_sample(path: Path, max_rows: int = 200):
    try:
        header, rows, _truncated = read_table_sample(path, max_rows=max_rows)
        return header, rows
    except (AdapterError, OSError, ValueError):
        return [], []


def _column_values(header: list[str], rows: list[list[str]], column: str) -> list[str]:
    if column not in header:
        return []
    idx = header.index(column)
    values: list[str] = []
    for row in rows:
        if idx < len(row):
            value = str(row[idx]).strip()
            if value and value.lower() not in _NA_VALUES:
                values.append(value)
    return values


def _sample_column_index(
    header: list[str], rows: list[list[str]], column: str
) -> tuple[int | None, list[str]]:
    if column not in header:
        return None, []
    idx = header.index(column)
    values: list[str] = []
    for row in rows:
        if idx < len(row):
            value = str(row[idx]).strip()
            if value and value.lower() not in _NA_VALUES:
                values.append(value)
    return idx, values


def _profiler_inspect(path: Path):
    try:
        from bioa.data.profiler import DataProfiler

        return DataProfiler().inspect(path)
    except Exception:
        return None


def _is_tabular(path: Path) -> bool:
    name = path.name.lower()
    if path.suffix.lower() in _TABULAR_SUFFIXES:
        return True
    return any(name.endswith(s) for s in (".csv.gz", ".tsv.gz", ".txt.gz", ".tab.gz"))


_NON_SAMPLE_METRIC_HEADERS = {
    _norm(h)
    for h in (
        "start", "end", "position", "pvalue", "p_value", "padj", "qvalue",
        "fdr", "logfc", "log2fc", "stat", "score", "combinedscore",
        "reads", "mapped", "giniindex", "zerocounts", "time", "event",
        "chromosome", "chr", "q_value", "p_mwu", "p_2d_ks",
    )
}
_FEATURE_FIRST_HEADERS = {
    _norm(h)
    for h in (
        "gene", "genes", "geneid", "gene_id", "genesymbol", "symbol",
        "feature", "featureid", "region", "regionid", "probe", "probeid",
        "transcript", "transcriptid", "sgrna", "guide", "id",
    )
}
_GENERIC_SAMPLE_ALIASES = {
    _norm(h) for h in _STRONG_SAMPLE_HEADERS
} | {
    _norm(h)
    for h in (
        "sample", "sample_id", "sampleid", "sample_name", "samplename",
        "sample_barcode", "samplebarcode", "tumor_sample_barcode",
        "tumorsamplebarcode", "cell_line", "cell_line_name", "cellline",
        "celllinename", "patient", "patient_id", "patientid", "subject",
        "subject_id", "subjectid", "donor", "donor_id", "donorid",
        "individual", "individual_id", "biosample", "biosample_id",
        "specimen", "specimen_id", "aliquot", "barcode", "gsm",
        "样本", "样本id", "样本名", "样本编号",
    )
}


def _is_sample_column_header(norm_header: str) -> bool:
    return norm_header in _GENERIC_SAMPLE_ALIASES


def _find_sample_column_anywhere(
    header: list[str], rows: list[list[str]]
) -> str | None:
    """Find a sample-ID column anywhere (long-format tables like MAF/drug)."""
    for col in header:
        if _norm(col) in _GENERIC_SAMPLE_ALIASES:
            # Prefer columns that actually hold values.
            if _sample_column_index(header, rows, col)[1]:
                return col
    return None


def _best_group_column(
    header: list[str],
    rows: list[list[str]],
    *,
    sample_col: str | None,
    min_score: float = 4.0,
) -> str | None:
    ranked = rank_group_columns(header, rows, sample_col=sample_col)
    if ranked and ranked[0][0] >= min_score:
        return ranked[0][1]
    return None


def _classify_input(
    key: str,
    path: Path,
    profile: str | None,
    *,
    required: bool = False,
) -> InputRole:
    if not path.exists():
        return InputRole(key=key, path=path, profile=profile, kind="other", required=required)
    if path.is_dir():
        return InputRole(
            key=key, path=path, profile=profile, kind="directory", required=required
        )
    if profile in _UNSUPPORTED_FILTER_PROFILES:
        return InputRole(key=key, path=path, profile=profile, kind="other", required=required)
    if not _is_tabular(path):
        return InputRole(key=key, path=path, profile=profile, kind="other", required=required)

    header, rows = _read_sample(path)
    header = [str(c) for c in header]
    if not header:
        return InputRole(key=key, path=path, profile=profile, kind="other", required=required)

    if profile in _GROUP_PROFILES:
        sample_col, group_col = detect_sample_group_columns(header, rows)
        if sample_col is None:
            # Still a metadata table: fall back to first column if it is not a
            # matrix-like numeric column.
            sample_col = header[0]
        else:
            sample_col = sample_col
        idx, samples = _sample_column_index(header, rows, sample_col)
        if idx is None:
            sample_col = header[0]
            idx, samples = _sample_column_index(header, rows, sample_col)
        return InputRole(
            key=key,
            path=path,
            profile=profile,
            kind="group_table",
            sample_column=sample_col,
            group_column=group_col,
            header=header,
            sample_names=samples,
            required=required,
        )

    if profile in _MATRIX_PROFILES or profile == "expression_source":
        pr = _profiler_inspect(path)
        orientation = None
        sample_columns: list[str] = []
        sample_names: list[str] = []
        if pr is not None:
            if pr.orientation in ("features_x_samples", "samples_x_features"):
                orientation = pr.orientation
            if pr.orientation == "features_x_samples":
                sample_columns = [str(c) for c in pr.sample_columns]
                sample_names = list(sample_columns)
            elif pr.orientation == "samples_x_features":
                sample_names = [str(c) for c in pr.sample_columns]
        if orientation is None:
            # Fallback for explicit matrix profiles: inspect header/columns.
            sample_columns = [
                str(c) for c in header[1:]
                if str(c).strip()
            ]
            sample_names = list(sample_columns)
            orientation = "features_x_samples"
        return InputRole(
            key=key,
            path=path,
            profile=profile,
            kind="matrix",
            orientation=orientation,
            header=header,
            sample_names=sample_names,
            sample_columns=sample_columns,
            required=required,
        )

    # Generic / unknown tabular inputs: classify by structure so preprocessing
    # can still subset them (batch metadata, traits, clinical tables, long
    # format tables such as MAF/drug response, generic expression matrices
    # such as WGCNA).
    header0 = _norm(header[0])
    sample_col, group_col = detect_sample_group_columns(header, rows)
    first_is_strong_sample = header0 in {_norm(h) for h in _STRONG_SAMPLE_HEADERS}
    sample_col_any = _find_sample_column_anywhere(header, rows)
    if first_is_strong_sample or sample_col_any is not None or sample_col == header[0]:
        chosen_sample = (
            header[0]
            if first_is_strong_sample
            else (
                sample_col_any
                or (sample_col if sample_col == header[0] else None)
                or header[0]
            )
        )
        # The generic two-column fallback in detect_sample_group_columns treats
        # any second column as a group (e.g. ``sample,Age``); require a
        # plausible grouping column by value/name, and avoid weak annotation
        # columns (e.g. Variant_Classification in a MAF table).
        strong_group = _best_group_column(
            header, rows, sample_col=chosen_sample, min_score=4.0
        )
        if chosen_sample == header[0]:
            group_col = strong_group
        elif group_col is not None and chosen_sample == sample_col:
            group_col = strong_group or group_col
        else:
            group_col = strong_group
        _idx, samples = _sample_column_index(header, rows, chosen_sample)
        return InputRole(
            key=key,
            path=path,
            profile=profile,
            kind="group_table" if group_col is not None else "sample_table",
            sample_column=chosen_sample,
            group_column=group_col,
            header=header,
            sample_names=samples,
            required=required,
        )

    pr = _profiler_inspect(path)
    if pr is not None and pr.orientation in (
        "features_x_samples",
        "samples_x_features",
    ) and pr.sample_columns:
        orientation = pr.orientation
        sample_columns = (
            [str(c) for c in pr.sample_columns]
            if orientation == "features_x_samples"
            else []
        )
        sample_names = [str(c) for c in pr.sample_columns]
        # For generic/unknown tables, require a plausible gene×sample matrix
        # rather than a summary/metrics table (e.g. PPI edges / summary stats
        # / DMR metrics).  Explicit matrix profiles always pass.
        metric_like = any(
            _norm(col) in _NON_SAMPLE_METRIC_HEADERS
            for col in sample_columns
        )
        header0_norm = _norm(header[0]) if header else ""
        plausible_generic_matrix = (
            len(sample_columns) >= 2
            and not metric_like
            and (
                header0_norm in _FEATURE_FIRST_HEADERS
                or not _is_sample_column_header(header0_norm)
            )
        )
        if plausible_generic_matrix:
            return InputRole(
                key=key,
                path=path,
                profile=profile,
                kind="matrix",
                orientation=orientation,
                header=header,
                sample_names=sample_names,
                sample_columns=sample_columns,
                required=required,
            )

    # Group-only tables (no sample ID column, e.g. clinical rows with a
    # grouping column): still support direct group-row filtering when no
    # sample-bearing matrix needs sample-level mapping.
    group_only = _best_group_column(header, rows, sample_col=None, min_score=8.0)
    if group_only is not None and header0 not in _FEATURE_FIRST_HEADERS:
        return InputRole(
            key=key,
            path=path,
            profile=profile,
            kind="group_table",
            sample_column=None,
            group_column=group_only,
            header=header,
            sample_names=[],
            required=required,
        )

    if sample_col is not None:
        _idx, samples = _sample_column_index(header, rows, sample_col)
        return InputRole(
            key=key,
            path=path,
            profile=profile,
            kind="group_table" if group_col is not None else "sample_table",
            sample_column=sample_col,
            group_column=group_col,
            header=header,
            sample_names=samples,
            required=required,
        )
    return InputRole(key=key, path=path, profile=profile, kind="other", required=required)


def inspect_input_roles(contract: Any, inputs: dict[str, Any]) -> list[InputRole]:
    """Inspect every existing input and return its preprocessing role."""
    roles: list[InputRole] = []
    specs = getattr(contract, "inputs", None) or {}
    for key, raw in inputs.items():
        if raw is None:
            continue
        spec = specs.get(key) if isinstance(specs, dict) else None
        profile = resolve_input_profile(spec)
        required = bool(getattr(spec, "required", False))
        roles.append(
            _classify_input(
                key,
                Path(str(raw)),
                profile,
                required=required,
            )
        )
    return roles


def _choose_group_source(roles: list[InputRole]) -> InputRole | None:
    candidates = [
        role
        for role in roles
        if role.kind == "group_table"
        and role.group_column
        and role.sample_column
        and role.path.is_file()
    ]
    if not candidates:
        return None

    def score(role: InputRole) -> tuple[int, int]:
        preferred = 1 if (role.profile in _GROUP_PROFILES) else 0
        # Prefer tables whose samples look like real sample IDs and have groups.
        has_groups = 1 if role.sample_names else 0
        return (preferred, has_groups)

    candidates.sort(key=score, reverse=True)
    return candidates[0]


def build_selection_scope(contract: Any, inputs: dict[str, Any]) -> dict[str, Any]:
    """Collect groups/samples available for natural-language subset parsing.

    Works for canonical group tables as well as generic metadata/traits tables
    and generic/counts/expression matrices.
    """
    roles = inspect_input_roles(contract, inputs)
    group_role = _choose_group_source(roles)
    groups: dict[str, list[str]] = {}
    available_groups: list[str] = []
    group_samples: list[str] = []
    sample_columns_by_key: dict[str, list[str]] = {}
    group_key = group_role.key if group_role is not None else None
    if group_role is not None and group_role.path.is_file():
        try:
            header, rows = read_table(group_role.path)
        except (AdapterError, OSError, ValueError):
            header, rows = [], []
        if header and group_role.sample_column in header and group_role.group_column in header:
            si = header.index(group_role.sample_column)
            gi = header.index(group_role.group_column)
            for row in rows:
                if not any(str(c).strip() for c in row):
                    continue
                sample = row[si].strip() if si < len(row) else ""
                group = row[gi].strip() if gi < len(row) else ""
                if not sample or not group or group.lower() in _NA_VALUES:
                    continue
                if sample not in group_samples:
                    group_samples.append(sample)
                if group not in groups:
                    groups[group] = []
                    available_groups.append(group)
                if sample not in groups[group]:
                    groups[group].append(sample)
    elif group_key is None:
        # Group-only tables (no sample ID column) still expose their group
        # labels for parsing/clarification and direct row filtering.
        for role in roles:
            if (
                role.kind != "group_table"
                or not role.group_column
                or role.sample_column
                or not role.path.is_file()
            ):
                continue
            group_key = role.key
            try:
                header, rows = read_table(role.path)
            except (AdapterError, OSError, ValueError):
                continue
            if not header or role.group_column not in header:
                continue
            gi = header.index(role.group_column)
            for row in rows:
                if not any(str(c).strip() for c in row):
                    continue
                group = row[gi].strip() if gi < len(row) else ""
                if not group or group.lower() in _NA_VALUES:
                    continue
                if group not in groups:
                    groups[group] = []
                    available_groups.append(group)
            break
    available_samples: list[str] = []
    seen: set[str] = set()
    for sample in group_samples:
        key_n = _norm(sample)
        if key_n and key_n not in seen:
            seen.add(key_n)
            available_samples.append(sample)
    matrix_key: str | None = None
    for role in roles:
        if role.kind == "matrix" and role.path.is_file():
            if matrix_key is None:
                matrix_key = role.key
            if role.sample_columns:
                sample_columns_by_key[role.key] = list(role.sample_columns)
            if not available_samples and role.sample_names:
                for sample in role.sample_names:
                    key_n = _norm(sample)
                    if key_n and key_n not in seen:
                        seen.add(key_n)
                        available_samples.append(sample)
        elif role.kind in ("sample_table", "group_table") and role.sample_names:
            if not available_samples and role.path != (group_role.path if group_role else None):
                for sample in role.sample_names:
                    key_n = _norm(sample)
                    if key_n and key_n not in seen:
                        seen.add(key_n)
                        available_samples.append(sample)
    if matrix_key is None:
        for role in roles:
            if role.kind == "matrix":
                matrix_key = role.key
                break
    return {
        "group_key": group_key,
        "counts_key": matrix_key,
        "matrix_keys": [r.key for r in roles if r.kind == "matrix"],
        "roles": roles,
        "groups": groups,
        "available_groups": available_groups,
        "available_samples": available_samples,
        "sample_columns_by_key": sample_columns_by_key,
    }


def _target_sample_norms(
    selection: dict[str, Any],
    *,
    group_source: InputRole | None,
    groups_map: dict[str, list[str]],
    group_samples: list[str],
    available_groups: list[str],
    available_samples: list[str],
) -> tuple[set[str] | None, dict[str, Any]]:
    """Resolve selection into normalized target sample IDs.

    Returns ``(target_norms, context)`` where ``target_norms`` is ``None`` when
    no sample-level restriction can be computed yet (e.g. excluded-only with no
    known sample universe), or a set of normalized selected sample IDs.
    """
    keep_groups = [
        str(g).strip() for g in (selection.get("keep_groups") or []) if str(g).strip()
    ]
    keep_samples = [
        str(s).strip() for s in (selection.get("keep_samples") or []) if str(s).strip()
    ]
    excluded_samples = [
        str(s).strip() for s in (selection.get("excluded_samples") or []) if str(s).strip()
    ]
    explicit_sample_filter = bool(
        selection.get("explicit_sample_filter")
        or keep_samples
        or excluded_samples
    )
    keep_group_norm = {_norm(g) for g in keep_groups if _norm(g)}
    keep_sample_norm = {_norm(s) for s in keep_samples if _norm(s)}
    excluded_norm = {_norm(s) for s in excluded_samples if _norm(s)}
    all_known_samples = list(group_samples or available_samples)
    known_norms = {_norm(s) for s in all_known_samples}

    context: dict[str, Any] = {
        "keep_groups": keep_groups,
        "keep_samples": keep_samples,
        "excluded_samples": excluded_samples,
        "explicit_sample_filter": explicit_sample_filter,
        "keep_group_norm": keep_group_norm,
        "keep_sample_norm": keep_sample_norm,
        "excluded_norm": excluded_norm,
        "actual_keep_group_labels": [],
        "dropped_groups": [],
    }

    if keep_group_norm:
        if group_source is None:
            raise AdapterError(
                "请求按分组筛选数据，但未找到可识别的分组表（需要包含 sample 与 group 列，"
                "或可被识别的样本注释表）。请提供分组表（如 sample,group 两列），"
                "或改用样本 ID 列表/区间筛选。"
            )
        available_group_norms = {_norm(g): g for g in available_groups}
        missing_groups = [
            g for g in keep_groups if _norm(g) not in available_group_norms
        ]
        if missing_groups:
            raise AdapterError(
                f"请求保留的分组不存在：{missing_groups}（可用分组：{available_groups}）。"
            )
        actual_keep_labels = [
            g for g in available_groups if _norm(g) in keep_group_norm
        ]
        context["actual_keep_group_labels"] = actual_keep_labels
        selected_group_norms: set[str] = set()
        for label in actual_keep_labels:
            for sample in groups_map.get(label, []):
                selected_group_norms.add(_norm(sample))
        selected = set(selected_group_norms)
        if keep_sample_norm:
            missing_samples = [
                s for s in keep_samples if _norm(s) not in known_norms
            ] if known_norms else []
            if missing_samples:
                raise AdapterError(
                    f"请求保留的样本不存在于样本注释表：{missing_samples}。"
                )
            selected &= keep_sample_norm
        selected -= excluded_norm
        context["dropped_groups"] = [
            g for g in available_groups if g not in actual_keep_labels
        ]
        if not selected:
            raise AdapterError(
                "样本筛选后没有保留任何样本（可用分组："
                f"{available_groups}；请求保留分组：{keep_groups}；"
                f"请求保留样本：{keep_samples}）。"
            )
        return selected, context

    if keep_sample_norm:
        missing_samples = [
            s for s in keep_samples if _norm(s) not in known_norms
        ] if known_norms else []
        if missing_samples:
            raise AdapterError(
                f"请求保留的样本不存在：{missing_samples}（可用样本示例：{all_known_samples[:10]}）。"
            )
        selected = keep_sample_norm - excluded_norm
        if not selected:
            raise AdapterError("样本筛选后没有保留任何样本。")
        return selected, context

    if excluded_norm:
        if known_norms:
            selected = known_norms - excluded_norm
            if not selected:
                raise AdapterError("剔除样本后没有保留任何样本。")
            return selected, context
        return None, context

    return None, context


def apply_sample_selection(
    contract: Any,
    inputs: dict[str, str | Path],
    out_dir: str | Path,
    selection: dict[str, Any],
) -> tuple[dict[str, str | Path], list[dict[str, Any]], dict[str, Any] | None]:
    """Apply a ``bioa.sample_selection/v1`` subset to all relevant inputs.

    Returns ``(working_inputs, records, applied_selection)``.  When no input
    needs filtering (e.g. selection is a no-op / already subset) no file is
    written and ``records`` is empty.
    """
    keep_groups = [
        str(g).strip() for g in (selection.get("keep_groups") or []) if str(g).strip()
    ]
    keep_samples = [
        str(s).strip() for s in (selection.get("keep_samples") or []) if str(s).strip()
    ]
    excluded_samples = [
        str(s).strip() for s in (selection.get("excluded_samples") or []) if str(s).strip()
    ]
    if not keep_groups and not keep_samples and not excluded_samples:
        return dict(inputs), [], None

    roles = inspect_input_roles(contract, inputs)
    if not roles:
        return dict(inputs), [], None
    group_source = _choose_group_source(roles)

    # Gather group/sample information from the chosen group source.
    groups_map: dict[str, list[str]] = {}
    available_groups: list[str] = []
    group_samples: list[str] = []
    if group_source is not None and group_source.path.is_file():
        try:
            g_header, g_rows = read_table(group_source.path)
        except (AdapterError, OSError, ValueError) as exc:
            raise AdapterError(
                f"无法读取分组表 {group_source.path.name}：{exc}"
            ) from exc
        if not g_header or group_source.sample_column not in g_header:
            raise AdapterError(
                f"无法在分组表 {group_source.path.name} 中识别 sample 列，无法应用样本筛选。"
            )
        if group_source.group_column not in g_header:
            group_source.group_column = None
        si = g_header.index(group_source.sample_column)
        gi = g_header.index(group_source.group_column) if group_source.group_column else None
        for row in g_rows:
            if not any(str(c).strip() for c in row):
                continue
            sample = row[si].strip() if si < len(row) else ""
            if not sample:
                continue
            if sample not in group_samples:
                group_samples.append(sample)
            if gi is not None:
                label = row[gi].strip() if gi < len(row) else ""
                if label and label.lower() not in _NA_VALUES:
                    if label not in groups_map:
                        groups_map[label] = []
                        available_groups.append(label)
                    if sample not in groups_map[label]:
                        groups_map[label].append(sample)

    available_samples: list[str] = []
    seen_samples: set[str] = set()
    for sample in group_samples:
        n = _norm(sample)
        if n and n not in seen_samples:
            seen_samples.add(n)
            available_samples.append(sample)
    for role in roles:
        if role.kind == "matrix":
            for sample in role.sample_names:
                n = _norm(sample)
                if n and n not in seen_samples:
                    seen_samples.add(n)
                    available_samples.append(sample)
        elif role.kind in ("sample_table", "group_table"):
            for sample in role.sample_names:
                n = _norm(sample)
                if n and n not in seen_samples:
                    seen_samples.add(n)
                    available_samples.append(sample)

    group_only_roles = [
        role
        for role in roles
        if role.kind == "group_table"
        and role.group_column
        and not role.sample_column
        and role.path.is_file()
    ]
    direct_group_only = False
    if (
        group_source is None
        and (keep_groups or selection.get("excluded_groups"))
        and group_only_roles
    ):
        sample_bearing = [
            role
            for role in roles
            if role.kind in ("matrix", "sample_table")
            or (role.kind == "group_table" and role.sample_column)
        ]
        if sample_bearing:
            # A matrix/sample table needs sample IDs to apply a group subset;
            # without a sample+group table we must ask for clearer mapping.
            _target_sample_norms(
                selection,
                group_source=None,
                groups_map={},
                group_samples=[],
                available_groups=[],
                available_samples=available_samples,
            )
        if not available_groups:
            for role in group_only_roles:
                try:
                    header, rows = read_table(role.path)
                except (AdapterError, OSError, ValueError):
                    continue
                if not header or role.group_column not in header:
                    continue
                gi = header.index(role.group_column)
                for row in rows:
                    if not any(str(c).strip() for c in row):
                        continue
                    label = row[gi].strip() if gi < len(row) else ""
                    if label and label.lower() not in _NA_VALUES:
                        if label not in groups_map:
                            groups_map[label] = []
                            available_groups.append(label)
        direct_group_only = True

    excluded_groups_req = [
        str(g).strip()
        for g in (selection.get("excluded_groups") or [])
        if str(g).strip()
    ]
    if not keep_groups and excluded_groups_req and available_groups:
        ex_group_norm = {_norm(g) for g in excluded_groups_req if _norm(g)}
        keep_groups = [
            g for g in available_groups if _norm(g) not in ex_group_norm
        ]
        if keep_groups:
            selection = dict(selection)
            selection["keep_groups"] = list(keep_groups)
    if direct_group_only:
        if keep_samples or excluded_samples:
            raise AdapterError(
                "所选分组表不包含样本 ID 列，无法同时按样本 ID 精确筛选；"
                "请提供包含 sample,group 两列的样本注释表后重试。"
            )
        available_group_norms = {_norm(g): g for g in available_groups}
        missing_groups = [
            g for g in keep_groups if _norm(g) not in available_group_norms
        ]
        if missing_groups:
            raise AdapterError(
                f"请求保留的分组不存在：{missing_groups}（可用分组：{available_groups}）。"
            )
        target_norms = None
    else:
        target_norms, _ctx = _target_sample_norms(
            selection,
            group_source=group_source,
            groups_map=groups_map,
            group_samples=group_samples,
            available_groups=available_groups,
            available_samples=available_samples,
        )
    keep_group_norm = {_norm(g) for g in keep_groups if _norm(g)}
    excluded_norm = {_norm(s) for s in excluded_samples if _norm(s)}
    explicit_sample_filter = bool(
        selection.get("explicit_sample_filter")
        or keep_samples
        or excluded_samples
    )

    # Check for directory-valued expression inputs that cannot be filtered.
    for role in roles:
        if role.kind == "directory" and (keep_groups or explicit_sample_filter):
            raise AdapterError(
                f"输入 {role.key} 是目录型表达数据（{role.path.name}），无法直接按样本/分组筛选。"
                "请先运行 expression_import 合并为基因×样本矩阵（或提供单文件表达矩阵），"
                "然后再筛选并分析。"
            )

    plans: dict[str, list[dict[str, Any]]] = {}
    selected_sample_values: list[str] = []
    selected_norms: set[str] = set(target_norms or set())

    # 1) Group/metadata/sample tables -------------------------------------------------
    primary_group_path = group_source.path if group_source is not None else None
    for role in roles:
        if role.kind not in ("group_table", "sample_table"):
            continue
        if role.path == primary_group_path and group_source is not None:
            try:
                header, rows = read_table(role.path)
            except (AdapterError, OSError, ValueError) as exc:
                raise AdapterError(f"无法读取表 {role.path.name}：{exc}") from exc
            if not header or role.sample_column not in header:
                raise AdapterError(
                    f"无法在表 {role.path.name} 中识别 sample 列，无法应用样本筛选。"
                )
            si = header.index(role.sample_column)
            gi = (
                header.index(role.group_column)
                if role.group_column and role.group_column in header
                else None
            )
            if keep_group_norm and gi is None:
                raise AdapterError(
                    f"无法在分组表 {role.path.name} 中识别 group 列，无法应用分组筛选。"
                )
            all_group_labels: set[str] = set()
            all_sample_norms: set[str] = set()
            kept_rows: list[list[str]] = []
            blank_group_rows = 0
            blank_sample_rows = 0
            nonempty_rows = 0
            for row in rows:
                if not any(str(c).strip() for c in row):
                    continue
                nonempty_rows += 1
                sample = row[si].strip() if si < len(row) else ""
                label = row[gi].strip() if gi is not None and gi < len(row) else ""
                if not sample:
                    blank_sample_rows += 1
                    continue
                if gi is not None and (not label or label.lower() in _NA_VALUES):
                    blank_group_rows += 1
                    continue
                all_sample_norms.add(_norm(sample))
                if gi is not None:
                    all_group_labels.add(label)
                if keep_group_norm and gi is not None and _norm(label) not in keep_group_norm:
                    continue
                if target_norms is not None and _norm(sample) not in target_norms:
                    continue
                kept_rows.append(row)
            if blank_group_rows:
                raise AdapterError(
                    f"分组表中有 {blank_group_rows} 行缺少有效分组值，无法自动应用样本筛选；"
                    "请先修复分组表或补充分组信息。"
                )
            if blank_sample_rows:
                raise AdapterError(
                    f"分组表中有 {blank_sample_rows} 行缺少样本 ID，无法自动应用样本筛选；"
                    "请先修复分组表。"
                )
            if not kept_rows:
                raise AdapterError(
                    "样本筛选后没有保留任何样本（分组表分组："
                    f"{sorted(all_group_labels)}；请求保留分组：{keep_groups}；"
                    f"请求保留样本：{keep_samples}）。"
                )
            selected_norms = {
                _norm(row[si].strip())
                for row in kept_rows
                if si < len(row) and row[si].strip()
            }
            selected_sample_values = []
            for row in kept_rows:
                sample = row[si].strip() if si < len(row) else ""
                if sample and sample not in selected_sample_values:
                    selected_sample_values.append(sample)
            if len(kept_rows) < nonempty_rows:
                if keep_group_norm and gi is not None:
                    allowed_group_values = sorted(
                        (
                            label
                            for label in all_group_labels
                            if _norm(label) in keep_group_norm
                        ),
                        key=lambda x: (_norm(x), x),
                    )
                    if len(allowed_group_values) < len(all_group_labels) and (
                        not keep_samples and not excluded_samples
                    ):
                        plans[role.key] = [{
                            "op": "filter_rows",
                            "params": {
                                "column": role.group_column,
                                "allowed": allowed_group_values,
                            },
                        }]
                if role.key not in plans:
                    allowed_samples = [
                        row[si].strip()
                        for row in kept_rows
                        if si < len(row) and row[si].strip()
                    ]
                    plans[role.key] = [{
                        "op": "filter_rows",
                        "params": {
                            "column": role.sample_column,
                            "allowed": allowed_samples,
                        },
                    }]
            continue

        # Other group/metadata/sample tables: filter rows to selected samples
        # (and by explicit group labels when the table has the same grouping
        # column and no sample target was resolved).
        try:
            header, rows = read_table(role.path)
        except (AdapterError, OSError, ValueError):
            continue
        if not header:
            continue
        if role.sample_column is None:
            # Group-only table (no sample ID column): filter rows directly by
            # group when the requested subset consists only of groups.
            if (
                not role.group_column
                or role.group_column not in header
                or not keep_group_norm
            ):
                continue
            gi = header.index(role.group_column)
            nonempty = [r for r in rows if any(str(c).strip() for c in r)]
            kept = []
            for row in nonempty:
                label = row[gi].strip() if gi < len(row) else ""
                if label and _norm(label) in keep_group_norm:
                    kept.append(row)
            if not kept:
                raise AdapterError(
                    "按分组筛选后分组表中没有匹配的行（可用分组："
                    f"{available_groups}；请求保留分组：{keep_groups}）。"
                )
            if len(kept) < len(nonempty):
                allowed_labels = sorted(
                    {
                        row[gi].strip()
                        for row in kept
                        if gi < len(row) and row[gi].strip()
                    },
                    key=lambda x: (_norm(x), x),
                )
                plans[role.key] = [{
                    "op": "filter_rows",
                    "params": {
                        "column": role.group_column,
                        "allowed": allowed_labels,
                    },
                }]
            continue
        if role.sample_column not in header:
            continue
        si = header.index(role.sample_column)
        gi = (
            header.index(role.group_column)
            if role.group_column and role.group_column in header
            else None
        )
        row_samples = [
            row[si].strip() if si < len(row) else "" for row in rows
        ]
        if selected_norms:
            overlap = sum(1 for s in row_samples if s and _norm(s) in selected_norms)
            if overlap == 0:
                # Unrelated table (e.g. clinical table with different IDs);
                # leave untouched rather than emptying it.
                continue
            kept = [
                row
                for row, sample in zip(rows, row_samples)
                if sample and _norm(sample) in selected_norms
            ]
        elif keep_group_norm and gi is not None:
            kept = []
            for row in rows:
                label = row[gi].strip() if gi < len(row) else ""
                if label and _norm(label) in keep_group_norm:
                    kept.append(row)
            if not kept:
                continue
        else:
            continue
        if len(kept) < len([r for r in rows if any(str(c).strip() for c in r)]):
            allowed_samples = [
                row[si].strip()
                for row in kept
                if si < len(row) and row[si].strip()
            ]
            if allowed_samples:
                plans[role.key] = [{
                    "op": "filter_rows",
                    "params": {
                        "column": role.sample_column,
                        "allowed": allowed_samples,
                    },
                }]

    # Resolve selected samples for matrix filtering even if only a single
    # matrix is present (no metadata table).
    if target_norms is None and excluded_norm:
        # Excluded-only selection without metadata: resolve per matrix/table
        # using the discovered sample universe when available.
        if selected_norms:
            selected_norms = selected_norms - excluded_norm
        else:
            selected_norms = set()
    elif target_norms is not None:
        selected_norms = set(target_norms) - excluded_norm

    # 2) Matrix inputs -----------------------------------------------------------------
    for role in roles:
        if role.kind != "matrix" or not role.path.is_file():
            continue
        header, rows = _read_sample(role.path, max_rows=200)
        if not header:
            continue
        if role.path.suffix.lower() == ".xls":
            continue
        metadata_norms = {_norm(s) for s in group_samples} if group_samples else set()
        first_col_values: list[str] = []
        if len(header) >= 2:
            try:
                first_col_values = read_first_column_values(role.path, max_rows=200000)
            except (AdapterError, OSError, ValueError):
                first_col_values = [row[0] for row in rows if row]
        header_sample_cols = [str(c) for c in header[1:]]
        matrix_sample_cols = (
            [c for c in role.sample_columns if c in header[1:]]
            if role.sample_columns
            else list(header_sample_cols)
        )
        matrix_sample_norms = {_norm(c) for c in matrix_sample_cols}
        col_overlap = sum(1 for c in header_sample_cols if _norm(c) in metadata_norms)
        row_overlap = sum(1 for c in first_col_values if _norm(c) in metadata_norms)
        transposed = False
        if metadata_norms:
            transposed = row_overlap > col_overlap and row_overlap >= 1
        elif role.orientation == "samples_x_features":
            transposed = True
        elif role.orientation is None:
            # Fallback heuristic: first column values look like selected
            # sample IDs while header columns look like features.
            probe_norms = selected_norms or excluded_norm
            if probe_norms:
                row_hit = sum(1 for c in first_col_values if _norm(c) in probe_norms)
                col_hit = sum(1 for c in header_sample_cols if _norm(c) in probe_norms)
                transposed = row_hit > col_hit and row_hit >= 1

        if transposed:
            all_row_samples = first_col_values or [
                row[0] for row in rows if row
            ]
            matrix_all_norms = {_norm(s) for s in all_row_samples if str(s).strip()}
            desired = selected_norms
            if not desired and excluded_norm:
                desired = matrix_all_norms - excluded_norm
            if not desired:
                continue
            missing = [
                s for s in (target_norms or set())
                if s not in matrix_all_norms
            ] if target_norms else []
            if missing and matrix_all_norms:
                raise AdapterError(
                    f"筛选后的样本未出现在输入 {role.key}（{role.path.name}）的样本行中："
                    f"{sorted(missing)[:10]}。请检查样本 ID 是否一致。"
                )
            allowed_rows = [
                s for s in all_row_samples if s and _norm(s) in desired
            ]
            if not allowed_rows:
                raise AdapterError(
                    f"筛选后的样本未出现在输入 {role.key}（{role.path.name}）中，"
                    "请检查样本 ID 是否与筛选条件一致。"
                )
            if len(allowed_rows) < len([s for s in all_row_samples if str(s).strip()]):
                plans[role.key] = [{
                    "op": "filter_rows",
                    "params": {"column": header[0], "allowed": allowed_rows},
                }]
                if not selected_sample_values:
                    selected_sample_values = list(allowed_rows)
            continue

        # features x samples
        if not matrix_sample_cols:
            matrix_sample_cols = list(header_sample_cols)
            matrix_sample_norms = {_norm(c) for c in matrix_sample_cols}
        all_matrix_cols = header_sample_cols
        if role.sample_columns:
            matrix_sample_cols = [c for c in role.sample_columns if c in all_matrix_cols]
        else:
            # For generic matrices use profiler columns if present; otherwise
            # treat all columns after the first as sample-like.
            matrix_sample_cols = list(all_matrix_cols)
        if not matrix_sample_cols:
            continue
        matrix_sample_norms = {_norm(c) for c in matrix_sample_cols}
        desired = selected_norms
        if not desired and excluded_norm:
            desired = matrix_sample_norms - excluded_norm
        if not desired:
            # No sample-level restriction resolved; if group selection was
            # requested without metadata we already raised earlier.
            continue
        missing = [
            s for s in (target_norms or set()) if s not in matrix_sample_norms
        ] if target_norms else []
        if missing and matrix_sample_norms:
            raise AdapterError(
                f"筛选后的样本未出现在输入 {role.key}（{role.path.name}）的样本列中："
                f"{sorted(missing)[:10]}。请检查样本 ID 是否与样本注释表一致。"
            )
        sample_cols_set = set(matrix_sample_cols)
        keep_cols = [header[0]] + [
            col
            for col in header[1:]
            if col not in sample_cols_set or _norm(col) in desired
        ]
        if len(keep_cols) <= 1:
            raise AdapterError(
                f"筛选后的样本未出现在输入 {role.key}（{role.path.name}）的样本列中，"
                "请检查样本 ID 是否与分组表一致。"
            )
        if len(keep_cols) < len(header):
            plans[role.key] = [{
                "op": "select_columns",
                "params": {"columns": keep_cols},
            }]
            if not selected_sample_values:
                selected_sample_values = [
                    col for col in keep_cols[1:] if _norm(col) in desired
                ]
        if not selected_norms:
            selected_norms.update(desired)

    if not plans:
        return dict(inputs), [], None

    records = execute_adaptation(plans, inputs, Path(out_dir) / "selection")
    info: dict[str, Any] = {
        "schema": str(selection.get("schema") or SAMPLE_SELECTION_SCHEMA),
        "preprocessing_stage": "subset_selection",
    }
    if keep_groups:
        actual_kept_groups = [
            g for g in available_groups if _norm(g) in keep_group_norm
        ]
        info["keep_groups"] = list(keep_groups)
        info["excluded_groups"] = [
            g for g in available_groups if g not in actual_kept_groups
        ]
    if explicit_sample_filter:
        info["explicit_sample_filter"] = True
        info["keep_samples"] = list(
            selection.get("keep_samples") or selected_sample_values
        )
        info["excluded_samples"] = list(excluded_samples)
    info["n_samples_selected"] = len(
        selected_sample_values or selected_norms
    )
    if selection.get("source_text"):
        info["source_text"] = selection["source_text"]
    parts = selection_display_parts(info)
    detail = "按用户要求筛选样本：" + "；".join(parts) if parts else "按用户要求筛选样本"
    for rec in records:
        rec["selection"] = dict(info)
        rec["details"] = [detail]
        rec["preprocessing_stage"] = "subset_selection"
    mapping: dict[str, str | Path] = dict(inputs)
    for rec in records:
        mapping[rec["input"]] = rec["output"]
    return mapping, records, info


def selection_summary(selection: dict[str, Any] | None) -> str:
    """Human-readable one-line summary of the active subset selection."""
    if not isinstance(selection, dict):
        return ""
    parts = selection_display_parts(selection)
    count = selection.get("n_samples_selected")
    if count:
        try:
            n = int(count)
        except (TypeError, ValueError):
            n = 0
        if n > 0 and not any("保留样本" in part for part in parts):
            parts.append(f"共 {n} 个样本")
    return "；".join(parts)


def subset_requirement_blockers(
    contract: Any,
    inputs: dict[str, str | Path],
    *,
    params: dict[str, Any] | None = None,
) -> list[str]:
    """Check that the (selected) subset still satisfies the skill's input reqs.

    Runs the skill's declared ``preconditions`` (``min_samples`` / ``min_rows``
    / ``min_genes`` / ``min_events`` / ``require_valid_contrast`` /
    ``require_any_input`` / ``allowed_scales``) against the **final** input
    files after preprocessing.  Returns human-readable blocker messages; an
    empty list means the selected subset is acceptable to the skill.
    """
    blockers: list[str] = []
    try:
        from bioa.skills.base import evaluate_preconditions

        declared = {
            str(k): Path(str(v))
            for k, v in inputs.items()
            if v is not None and Path(str(v)).is_file()
        }
        pre_blockers, _warnings = evaluate_preconditions(
            contract, declared_inputs=declared, params=dict(params or {})
        )
        blockers.extend(pre_blockers)
    except Exception:
        pre_blockers = []
    pre = getattr(contract, "preconditions", None) or {}
    roles = inspect_input_roles(contract, inputs)
    min_samples = pre.get("min_samples")
    min_genes = pre.get("min_genes")
    for role in roles:
        if role.kind != "matrix" or not role.path.is_file():
            continue
        if min_samples is not None:
            pr = _profiler_inspect(role.path)
            count = 0
            if pr is not None and pr.sample_columns:
                count = len(pr.sample_columns)
            if not count:
                count = len(role.sample_names)
            if count and count < int(min_samples):
                msg = (
                    f"输入 {role.key!r} 筛选后仅保留 {count} 个样本"
                    f"（技能要求至少 {min_samples} 个样本）"
                )
                if msg not in blockers:
                    blockers.append(msg)
        if min_genes is not None:
            try:
                header, rows, truncated = read_table_sample(
                    role.path, max_rows=int(min_genes) + 1
                )
            except (AdapterError, OSError, ValueError):
                continue
            count = max(len(rows), int(min_genes) if truncated else 0)
            if count and count < int(min_genes):
                msg = (
                    f"输入 {role.key!r} 筛选后仅保留 {count} 个基因/行"
                    f"（技能要求至少 {min_genes} 个基因）"
                )
                if msg not in blockers:
                    blockers.append(msg)
    min_events = pre.get("min_events")
    if min_events is not None:
        event_aliases = {
            "event", "eventstatus", "osstatus", "os_status", "vitalstatus",
            "status", "dead", "censor", "event_type", "结局", "事件",
        }
        truthy = {"1", "true", "yes", "y", "dead", "deceased", "event", "死亡", "进展"}
        for role in roles:
            if not role.path.is_file() or role.kind not in (
                "group_table",
                "sample_table",
                "matrix",
            ):
                continue
            try:
                header, rows = read_table(role.path)
            except (AdapterError, OSError, ValueError):
                continue
            event_idx = next(
                (i for i, col in enumerate(header) if _norm(col) in event_aliases),
                None,
            )
            if event_idx is None:
                continue
            n_events = sum(
                1
                for row in rows
                if event_idx < len(row)
                and str(row[event_idx]).strip().lower() in truthy
            )
            if n_events < int(min_events):
                msg = (
                    f"输入 {role.key!r} 筛选后仅保留 {n_events} 个事件"
                    f"（技能要求至少 {min_events} 个事件）"
                )
                if msg not in blockers:
                    blockers.append(msg)
    # De-duplicate while preserving order.
    unique: list[str] = []
    for item in blockers:
        if item not in unique:
            unique.append(item)
    return unique


def format_subset_requirement_message(
    contract_name: str,
    blockers: list[str],
    selection_context: str | None = None,
) -> str:
    """Friendly reminder when the selected subset cannot satisfy the skill."""
    lines = [
        f"所选数据子集不满足技能 {contract_name} 的输入要求，暂不能执行该分析："
    ]
    if selection_context:
        lines.append(f"当前筛选：{selection_context}")
    for item in blockers:
        lines.append(f"- {item}")
    lines.extend(
        [
            "处理建议：",
            "1. 放宽筛选条件，多保留一些样本或分组后重试；",
            "2. 若只需要探索性查看小规模子集，可改用描述性/探索性技能（如 explore_data 的 PCA/质控）；",
            "3. 或补充满足技能要求的样本/分组后再分析。",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "InputRole",
    "apply_sample_selection",
    "build_selection_scope",
    "format_subset_requirement_message",
    "inspect_input_roles",
    "resolve_input_profile",
    "selection_summary",
    "subset_requirement_blockers",
]
