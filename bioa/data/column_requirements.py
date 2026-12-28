"""Pre-analysis input column requirement checks and mapping suggestions.

Before a certified skill runs, BioA verifies that the selected input tables
actually contain the columns the skill expects.  When required columns are
missing (very often because the user's headers use different names such as
``a1, a2, a3``), BioA does not wait for the R script to fail: it asks the user
to confirm or specify a column mapping using the real headers and value
examples, suggests a deterministic mapping, and supports multi-turn answers
(``确认映射``, ``a1就是time``, ``第一列是 time`` ...).  The confirmed mapping is
applied to a read-only-preserving normalized copy by
``bioa.data.column_mapping.apply_column_mapping``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

from bioa.data.column_mapping import (
    _lookup_key,
    _loose_key,
    _match_column,
    collect_input_columns,
)
from bioa.execution.adapters import read_table_sample

COLUMN_CLARIFICATION_SCHEMA = "bioa.column_mapping_clarification/v1"

_CONFIRM_MAPPING_RE = re.compile(
    r"(?:确认映射|确认列映射|确认字段映射|按建议(?:映射)?|使用建议(?:映射)?|"
    r"采用建议(?:映射)?|同意建议(?:映射)?|按推荐(?:映射)?|使用推荐(?:映射)?|"
    r"确认建议(?:映射)?|就按这个(?:映射)?|映射无误|"
    r"\b(?:confirm\s+mapping|use\s+suggested\s+mapping|accept\s+suggested)\b)",
    re.IGNORECASE,
)
_AFFIRMATIVE_ONLY = {
    "确认", "确认一下", "确认正确", "确认无误", "无误", "可以", "行", "好",
    "好的", "是", "是的", "对", "对的", "正确", "没问题", "嗯", "确定",
    "继续", "ok", "okay", "yes", "y", "confirm",
}
_PUNCT = " \t\r\n.!?。！？、，,;；:：\"'“”‘’"


@dataclass(frozen=True)
class ColumnRequirement:
    canonical: str
    aliases: tuple[str, ...] = ()
    description: str = ""
    # True when the skill/profile itself auto-detects these aliases, so an
    # alias already present in the header satisfies the requirement.
    auto_aliases: bool = False
    # Optional skill parameter that can directly name the source column.
    param_key: str | None = None
    role: str = ""  # semantic hint for value-based suggestions


def _req(
    canonical: str,
    aliases: Iterable[str] = (),
    description: str = "",
    *,
    auto_aliases: bool = False,
    param_key: str | None = None,
    role: str = "",
) -> ColumnRequirement:
    names: list[str] = []
    for name in (canonical, *aliases):
        if name and name not in names:
            names.append(name)
    return ColumnRequirement(
        canonical=canonical,
        aliases=tuple(names),
        description=description,
        auto_aliases=auto_aliases,
        param_key=param_key,
        role=role or canonical.lower(),
    )


# Generic-table skills do not go through the profile registry, so their
# expected columns are declared here (derived from the fixed skill scripts).
_GENERIC_REQUIREMENTS: dict[tuple[str, str], tuple[ColumnRequirement, ...]] = {
    ("survival_analysis", "clinical"): (
        _req("time", ("os_time", "os.time", "survival_time", "survival_time_days",
                      "follow_up", "futime", "time_days", "随访时间", "生存时间"),
             "随访时间列", param_key="time_col", role="time"),
        _req("status", ("event", "os_status", "os.status", "dead", "vital_status",
                        "event_status", "censor", "结局", "事件状态"),
             "事件状态列，1=事件，0=删失", param_key="status_col", role="event"),
        _req("group", ("group_name", "分组", "组别", "condition", "treatment"),
             "分组列", param_key="group_col", role="group"),
    ),
    ("drug_response_correlation", "drug_response"): (
        _req("cell_line", ("cell_line_name", "cellline", "cclnames", "cell", "sample",
                           "depmap_id", "细胞系"),
             "细胞系列", auto_aliases=True, param_key="cell_line_col", role="sample"),
        _req("drug", ("drug_name", "compound", "drugname", "药物"),
             "药物列", auto_aliases=True, param_key="drug_col", role="categorical"),
        _req("response", ("ln_ic50", "ic50", "auc", "value", "sensitivity", "药敏"),
             "药物反应数值列", auto_aliases=True, param_key="response_col", role="numeric"),
    ),
    ("ppi_network_analysis", "edges"): (
        _req("geneA", ("from", "from_gene", "source", "p1_name", "protein1", "GeneA"),
             "基因 A（互作对第一列）", auto_aliases=True, role="gene"),
        _req("geneB", ("to", "to_gene", "target", "p2_name", "protein2", "GeneB"),
             "基因 B（互作对第二列）", auto_aliases=True, role="gene"),
        _req("combined_score", ("score", "weight", "confidence"),
             "边权重/置信度", auto_aliases=True, role="numeric"),
    ),
    ("batch_correction", "metadata"): (
        _req("sample", ("sampleid", "samplename", "id", "name", "gsm",
                        "geoaccession", "title", "样本", "样本id", "barcode"),
             "样本 ID 列", auto_aliases=True, param_key="sample_column", role="sample"),
        _req("batch", ("batchid", "batchnumber", "plate", "run", "lane", "center",
                       "centerid", "批次"),
             "批次列（或 'key: value' 单元中的 batch 字段）",
             auto_aliases=True, param_key="batch_field", role="group"),
    ),
    ("roc_analysis", "data"): (
        _req("outcome", ("label", "class", "status", "group", "target", "y", "结局"),
             "二分类结局列", param_key="outcome_col", role="event"),
    ),
    ("cnv_segment_comparison", "cns_parental"): (
        _req("chromosome", ("Chromosome", "chr", "chrom"), "染色体列", role="chromosome"),
        _req("start", ("Start", "Start_Position"), "片段起始位置", role="start"),
        _req("end", ("End", "End_Position"), "片段终止位置", role="end"),
        _req("gene", ("Gene", "gene_name", "symbol"), "基因列", role="gene"),
        _req("log2", ("log2_ratio", "log2Ratio"), "log2 拷贝数比", role="numeric"),
        _req("cn", ("copy_number", "CN"), "拷贝数", role="numeric"),
        _req("depth", ("Depth", "avg_depth"), "测序深度", role="numeric"),
        _req("probes", ("Probes", "n_probes"), "探针数", role="numeric"),
        _req("weight", ("Weight",), "权重", role="numeric"),
    ),
    ("cnv_segment_comparison", "cns_resistant"): (
        _req("chromosome", ("Chromosome", "chr", "chrom"), "染色体列", role="chromosome"),
        _req("start", ("Start", "Start_Position"), "片段起始位置", role="start"),
        _req("end", ("End", "End_Position"), "片段终止位置", role="end"),
        _req("gene", ("Gene", "gene_name", "symbol"), "基因列", role="gene"),
        _req("log2", ("log2_ratio", "log2Ratio"), "log2 拷贝数比", role="numeric"),
        _req("cn", ("copy_number", "CN"), "拷贝数", role="numeric"),
        _req("depth", ("Depth", "avg_depth"), "测序深度", role="numeric"),
        _req("probes", ("Probes", "n_probes"), "探针数", role="numeric"),
        _req("weight", ("Weight",), "权重", role="numeric"),
    ),
    ("mutation_comparison", "parental_tsv"): (
        _req("chroM", ("chr", "CHROM", "Chromosome", "chrom"), "染色体列", auto_aliases=True, role="chromosome"),
        _req("Start", ("start", "POS", "Pos"), "起始位置", auto_aliases=True, role="start"),
        _req("End", ("end",), "终止位置", auto_aliases=True, role="end"),
        _req("Gene", ("gene", "SYMBOL", "Hugo_Symbol"), "基因列", auto_aliases=True, role="gene"),
        _req("GeneLocation", ("Function", "Variant_Class", "Effect", "ExonicFunc.refGene"),
             "变异类型列", auto_aliases=True, role="categorical"),
        _req("AF", ("AF_Tumor", "VAF", "af", "Allele_Frequency"), "等位基因频率", auto_aliases=True, role="numeric"),
        _req("DP", ("Depth", "depth", "total_depth"), "测序深度", auto_aliases=True, role="numeric"),
    ),
    ("mutation_comparison", "resistance_tsv"): (
        _req("chroM", ("chr", "CHROM", "Chromosome", "chrom"), "染色体列", auto_aliases=True, role="chromosome"),
        _req("Start", ("start", "POS", "Pos"), "起始位置", auto_aliases=True, role="start"),
        _req("End", ("end",), "终止位置", auto_aliases=True, role="end"),
        _req("Gene", ("gene", "SYMBOL", "Hugo_Symbol"), "基因列", auto_aliases=True, role="gene"),
        _req("GeneLocation", ("Function", "Variant_Class", "Effect", "ExonicFunc.refGene"),
             "变异类型列", auto_aliases=True, role="categorical"),
        _req("AF", ("AF_Tumor", "VAF", "af", "Allele_Frequency"), "等位基因频率", auto_aliases=True, role="numeric"),
        _req("DP", ("Depth", "depth", "total_depth"), "测序深度", auto_aliases=True, role="numeric"),
    ),
    ("maf_mutation_landscape", "maf"): (
        _req("Hugo_Symbol", ("gene", "Gene", "SYMBOL", "Gene.refGene"),
             "基因列", auto_aliases=True, role="gene"),
        _req("Tumor_Sample_Barcode", ("sample", "Sample", "Tumor_Sample", "sample_id"),
             "样本列", auto_aliases=True, role="sample"),
        _req("Variant_Classification", ("variant_classification", "class", "type", "Effect"),
             "变异分类列", auto_aliases=True, role="categorical"),
    ),
    ("crispr_screen_qc", "count_summary"): (
        _req("Label", ("sample", "name"), "样本标签列", auto_aliases=True, role="sample"),
        _req("Reads", ("total_reads",), "总 reads 列", auto_aliases=True, role="numeric"),
        _req("Mapped", ("mapped_reads",), "比对 reads 列", auto_aliases=True, role="numeric"),
    ),
    ("msi_score_calculation", "reference_markers"): (
        _req("ref_id", ("id", "marker_id", "locus"), "标记位点 ID 列", auto_aliases=True, role="gene"),
        _req("ref_most", ("ref", "sequence", "allele", "motif"), "参考等位基因序列列", auto_aliases=True, role="gene"),
    ),
    ("methylation_dmr_analysis", "dmr_result"): (
        _req("chr", ("chrom", "chromosome"), "染色体列", auto_aliases=True, role="chromosome"),
        _req("start", ("pos",), "起始位置", auto_aliases=True, role="start"),
        _req("end", ("stop",), "终止位置", auto_aliases=True, role="end"),
        _req("q_value", ("qvalue", "q"), "q 值列", auto_aliases=True, role="pvalue"),
        _req("mean_methylation_difference", ("meth_diff", "difference", "mean_diff"),
             "甲基化差异列", auto_aliases=True, role="numeric"),
        _req("CpG_count", ("cpgs", "n_cpg"), "CpG 数目列", auto_aliases=True, role="numeric"),
    ),
}


def _profile_requirements(contract: Any, key: str, spec: Any) -> tuple[list[ColumnRequirement], bool]:
    """Return (requirements, is_profile) for an input specification."""
    fmt = (getattr(spec, "format", None) or "").strip()
    profile_name = fmt.split(":", 1)[1].strip() if fmt.startswith("profile:") else fmt
    if not fmt or profile_name in ("generic_table", "table"):
        return list(_GENERIC_REQUIREMENTS.get((contract.name, key), ())), False
    try:
        from bioa.data.profiles import get_profile

        profile = get_profile(profile_name)
    except Exception:
        return [], False
    if profile.kind != "table":
        return [], True
    schema = profile.schema or {}
    aliases_map = schema.get("column_aliases") or {}
    reqs: list[ColumnRequirement] = []
    for canonical in schema.get("required_columns") or []:
        aliases = tuple(aliases_map.get(canonical) or (canonical,))
        reqs.append(
            _req(
                str(canonical),
                aliases,
                "必需列",
                auto_aliases=True,
                role=_role_for_canonical(str(canonical)),
            )
        )
    return reqs, True


def input_column_requirements(contract: Any, key: str) -> list[ColumnRequirement]:
    """Return declared column requirements for one skill input.

    Used by the skill usage guide to tell users which columns (and common
    aliases) a table input needs.  Profile-backed tables resolve through the
    profile schema; generic-table skills resolve through the deterministic
    requirements table above.
    """
    spec = getattr(contract, "inputs", {}).get(key)
    if spec is None:
        return []
    reqs, _ = _profile_requirements(contract, key, spec)
    return list(reqs)


def _role_for_canonical(name: str) -> str:
    low = name.lower()
    if low in ("sample", "sample_id", "id", "cell_line"):
        return "sample"
    if low in ("group", "condition", "treatment", "class"):
        return "group"
    if low in ("time", "survival_time", "os_time"):
        return "time"
    if low in ("event", "status", "os_status"):
        return "event"
    if low in ("pvalue", "padj", "qvalue"):
        return "pvalue"
    if low in ("logfc", "metric", "rank_metric", "score"):
        return "numeric"
    if low in ("gene", "gene_id", "symbol", "term"):
        return "gene"
    return low


def _parse_values_as_float(value: str) -> float | None:
    text = (value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if number == number else None


def _column_stats(
    header: list[str], rows: list[list[str]]
) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for idx, col in enumerate(header):
        values = [
            (row[idx].strip() if idx < len(row) else "")
            for row in rows
        ]
        nonempty = [v for v in values if v]
        distinct = []
        seen: set[str] = set()
        for v in nonempty:
            key = v.casefold()
            if key not in seen:
                seen.add(key)
                distinct.append(v)
        nums = [_parse_values_as_float(v) for v in nonempty]
        numeric_vals = [n for n in nums if n is not None]
        numeric = bool(nonempty) and len(numeric_vals) == len(nonempty)
        all_int = numeric and all(
            float(n).is_integer() for n in numeric_vals
        )
        binary = bool(distinct) and len(distinct) <= 2
        lowered = {v.casefold() for v in distinct}
        binary_tokens = {
            "0", "1", "yes", "no", "y", "n", "true", "false", "dead", "alive",
            "deceased", "censored", "event", "case", "control", "positive",
            "negative", "a", "b",
        }
        binary_like = binary or (
            bool(lowered) and lowered <= binary_tokens and len(lowered) <= 2
        )
        chrom_like = bool(distinct) and all(
            re.match(r"^(?:chr)?(?:[0-9]{1,2}|X|Y|MT)$", v, re.IGNORECASE)
            for v in distinct[:50]
        )
        colon_keys: list[str] = []
        for v in nonempty[:200]:
            if ":" not in v:
                continue
            for match in re.finditer(r"(?:^|[;|])\s*([^:;|]{1,40}?)\s*:", v):
                key = match.group(1).strip()
                if key and key not in colon_keys:
                    colon_keys.append(key)
        colon_keys.sort()
        stats[col] = {
            "nonempty": len(nonempty),
            "distinct": distinct,
            "n_distinct": len(distinct),
            "numeric": numeric,
            "all_int": all_int,
            "binary": binary_like,
            "chrom_like": chrom_like,
            "colon_keys": colon_keys,
            "min": min(numeric_vals) if numeric_vals else None,
            "max": max(numeric_vals) if numeric_vals else None,
            "sample_values": distinct[:5],
        }
    return stats


def _role_score(role: str, col: str, stat: dict[str, Any], n_rows: int) -> float:
    role = (role or "").lower()
    name = _loose_key(col)
    score = 0.0
    if role == "time":
        if stat["numeric"] and not stat["binary"]:
            score += 2.0
            if stat["min"] is not None and stat["min"] >= 0:
                score += 1.0
            if stat["n_distinct"] >= 3:
                score += 0.8
        if any(k in name for k in ("time", "surv", "follow", "futime", "days", "month")):
            score += 1.5
    elif role == "event":
        if stat["binary"]:
            score += 2.5
        if stat["numeric"] and stat["all_int"] and stat["min"] is not None and stat["max"] is not None:
            if stat["min"] >= 0 and stat["max"] <= 1:
                score += 1.5
        if any(k in name for k in ("event", "status", "vital", "dead", "censor", "outcome", "label")):
            score += 1.5
    elif role == "group":
        if not stat["numeric"] and not stat["binary"]:
            score += 1.2
        if stat["n_distinct"] >= 2 and stat["n_distinct"] <= max(12, n_rows // 2):
            score += 1.5
        if stat["n_distinct"] == n_rows and n_rows > 2:
            score -= 0.8
        if any(k in name for k in ("group", "condition", "treatment", "class", "type", "stage", "tissue")):
            score += 1.5
    elif role == "sample":
        if stat["n_distinct"] >= max(2, int(n_rows * 0.8)):
            score += 1.0
        if any(k in name for k in ("sample", "id", "name", "cell", "patient", "gsm")):
            score += 1.5
    elif role == "gene":
        if not stat["numeric"]:
            score += 0.8
        if stat["n_distinct"] >= 2:
            score += 0.7
        if any(k in name for k in ("gene", "symbol", "id", "ref", "hugo", "barcode")):
            score += 1.2
    elif role == "chromosome":
        if stat["chrom_like"]:
            score += 3.0
        if "chr" in name or "chrom" in name:
            score += 1.5
    elif role in ("start", "end"):
        if stat["numeric"] and stat["min"] is not None and stat["min"] >= 0:
            score += 1.5
        if role in name:
            score += 1.2
    elif role == "pvalue":
        if stat["numeric"] and stat["min"] is not None and stat["max"] is not None:
            if stat["min"] >= 0 and stat["max"] <= 1:
                score += 2.5
            else:
                score += 0.5
        if any(k in name for k in ("pval", "p_value", "padj", "fdr", "qval", "q_value")):
            score += 1.2
    elif role in ("numeric", "score", "response", "logfc"):
        if stat["numeric"]:
            score += 2.0
            if stat["n_distinct"] >= 2:
                score += 0.5
        if any(k in name for k in ("score", "value", "response", "ic50", "auc", "logfc", "depth", "cn", "weight", "probes")):
            score += 1.2
    elif role == "categorical":
        if not stat["numeric"] and stat["n_distinct"] >= 2:
            score += 1.2
    else:
        if stat["n_distinct"] >= 2:
            score += 0.5
    return score


def _suggest_for_missing(
    header: list[str],
    stats: dict[str, dict[str, Any]],
    missing: list[ColumnRequirement],
    used_sources: set[str],
    rows_len: int,
    *,
    mapping: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Greedy deterministic suggestions for missing requirements."""
    remaining = [col for col in header if col not in used_sources]
    suggestions: dict[str, str] = {}
    reasons: dict[str, str] = {}
    taken: set[str] = set()
    whole_map = {(_loose_key(k), _loose_key(v)) for k, v in (mapping or {}).items()}

    def alias_match(col: str, req: ColumnRequirement) -> bool:
        key = _loose_key(col)
        aliases = {_loose_key(a) for a in req.aliases if a}
        if key in aliases:
            return True
        # Similarity fallback for near-identical names (e.g. status_flag).
        for alias in req.aliases:
            ak = _loose_key(alias)
            if not ak or not key:
                continue
            if len(ak) >= 3 and (ak in key or key in ak):
                return True
            if SequenceMatcher(None, key, ak).ratio() >= 0.82:
                return True
        return False

    for req in missing:
        if req.canonical in {v for v in suggestions.values()}:
            continue
        best_col: str | None = None
        best_score = -1.0
        best_reason = ""
        for col in remaining:
            if col in taken:
                continue
            stat = stats.get(col) or {}
            # A column that is explicitly mapped away cannot be suggested.
            if any(src_key == _loose_key(col) for src_key, _ in whole_map):
                continue
            score = _role_score(req.role, col, stat, rows_len)
            reason_bits: list[str] = []
            if alias_match(col, req):
                score += 4.0
                reason_bits.append("列名匹配")
            if req.role in ("time", "event", "group", "pvalue", "numeric") and score >= 1.0:
                if stat.get("binary") and req.role == "event":
                    reason_bits.append("取值为二分类")
                elif stat.get("numeric") and req.role == "time":
                    reason_bits.append("数值且非二分类")
                elif req.role == "group" and not stat.get("numeric"):
                    reason_bits.append(f"{stat.get('n_distinct', 0)} 个类别")
                elif req.role == "pvalue" and stat.get("numeric"):
                    reason_bits.append("取值在 0–1 之间")
                elif stat.get("numeric"):
                    reason_bits.append("数值列")
            if score > best_score:
                best_score = score
                best_col = col
                best_reason = "、".join(dict.fromkeys(reason_bits))
        if best_col is None:
            continue
        # Only suggest when we have at least some signal, or there are exactly
        # as many remaining columns as missing roles (positional fallback).
        if best_score < 0.6:
            if len([c for c in remaining if c not in taken]) != len([
                r for r in missing if r.canonical not in suggestions.values()
            ]):
                continue
            best_reason = "按列顺序推断（请确认）"
        suggestions[best_col] = req.canonical
        reasons[best_col] = best_reason
        taken.add(best_col)
    return suggestions, reasons


def _effective_header(header: list[str], mapping: dict[str, str] | None) -> tuple[list[str], dict[str, str]]:
    """Apply a column mapping to header names (without touching files)."""
    rename: dict[str, str] = {}
    for src, dst in (mapping or {}).items():
        actual, ambiguous = _match_column(header, src)
        if actual is not None and not ambiguous:
            rename[actual] = dst
    effective = [rename.get(col, col) for col in header]
    return effective, rename


def analyze_input_columns(
    contract: Any,
    inputs: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    mapping: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Inspect skill inputs for missing required columns.

    Returns ``None`` when every selected input already satisfies the skill's
    column requirements (or when no readable table inputs exist).  Otherwise
    returns a JSON-serialisable analysis object used to persist the pending
    clarification state and format the user-facing question.
    """
    headers_by_key = collect_input_columns(inputs)
    if not headers_by_key:
        return None
    params = dict(params or {})
    mapping = dict(mapping or {})

    all_header_cols: list[str] = []
    for header in headers_by_key.values():
        for col in header:
            if col not in all_header_cols:
                all_header_cols.append(col)
    matched_mapping_sources: set[str] = set()
    for key, header in headers_by_key.items():
        for src in mapping:
            actual, _ambiguous = _match_column(header, src)
            if actual is not None:
                matched_mapping_sources.add(src)
    invalid_sources = [src for src in mapping if src not in matched_mapping_sources]

    details_by_key: dict[str, dict[str, Any]] = {}
    for key, header in headers_by_key.items():
        spec = getattr(contract, "inputs", {}).get(key)
        if spec is None:
            continue
        reqs, is_profile = _profile_requirements(contract, key, spec)
        if not reqs:
            # Profile inputs without declared required_columns (e.g. counts
            # matrix) still get structural validation in preflight.
            continue
        path = inputs.get(key)
        effective, rename = _effective_header(header, mapping)
        profile_handled = False
        if is_profile:
            # Let preflight's deterministic profiler decide whether it can
            # adapt this input automatically (2-column group tables, wide
            # indicator tables, alias renames, ...).  Only ask the user when
            # it is actually blocked on missing columns.
            try:
                from bioa.execution.preflight import profile_input

                prof = profile_input(path, spec)
            except Exception:
                prof = None
            if prof is not None and prof.get("status") != "blocked":
                profile_handled = True
        if profile_handled:
            continue
        if header and all(
            _parse_values_as_float(col) is not None
            for col in header
            if str(col).strip()
        ):
            # Headerless numeric table (e.g. metilene 10-column DMR format);
            # column-name mapping does not apply.
            continue
        rows: list[list[str]] = []
        try:
            _h, rows, _truncated = read_table_sample(path, max_rows=200)
        except Exception:
            rows = []
        stats = _column_stats(header, rows)
        req_rows: list[dict[str, Any]] = []
        missing_reqs: list[ColumnRequirement] = []
        satisfied_sources: set[str] = set()
        for req in reqs:
            satisfied = False
            matched_col: str | None = None
            # Parameter explicitly naming an existing source column satisfies
            # the requirement without renaming (e.g. time_col=os_time).
            param_value = None
            if req.param_key:
                raw_param = params.get(req.param_key)
                if isinstance(raw_param, str) and raw_param.strip():
                    param_value = raw_param.strip()
                    if any(col == param_value for col in effective):
                        satisfied = True
                        matched_col = param_value
            if not satisfied:
                allowed = (
                    {_loose_key(a) for a in req.aliases}
                    if req.auto_aliases
                    else {_loose_key(req.canonical)}
                )
                for col in effective:
                    if _loose_key(col) in allowed:
                        satisfied = True
                        matched_col = col
                        break
                    if req.auto_aliases and _loose_key(col) in {
                        _loose_key(a) for a in req.aliases
                    }:
                        satisfied = True
                        matched_col = col
                        break
                if not satisfied and not req.auto_aliases:
                    if req.canonical in effective:
                        satisfied = True
                        matched_col = req.canonical
                if not satisfied and req.auto_aliases:
                    scale_keys = allowed
                    for col in header:
                        keys = stats.get(col, {}).get("colon_keys") or []
                        hit = next(
                            (k for k in keys if _loose_key(k) in scale_keys),
                            None,
                        )
                        if hit:
                            satisfied = True
                            matched_col = col
                            satisfied_sources.add(col)
                            break
            if satisfied and matched_col is not None:
                # Track the original source column(s) that provide this role.
                for orig, renamed in rename.items():
                    if renamed == matched_col:
                        satisfied_sources.add(orig)
                if matched_col in header:
                    satisfied_sources.add(matched_col)
            else:
                missing_reqs.append(req)
            req_rows.append(
                {
                    "canonical": req.canonical,
                    "aliases": list(req.aliases),
                    "description": req.description,
                    "param_key": req.param_key,
                    "role": req.role,
                    "satisfied": satisfied,
                    "matched": matched_col,
                }
            )
        if not missing_reqs:
            continue
        used_sources = set(rename) | satisfied_sources
        suggested, reasons = _suggest_for_missing(
            header,
            stats,
            missing_reqs,
            used_sources,
            len(rows),
            mapping=mapping,
        )
        sample_values = {
            col: [str(v) for v in (stats.get(col, {}).get("sample_values") or [])]
            for col in header
        }
        details_by_key[key] = {
            "path": str(path),
            "name": Path(str(path)).name,
            "columns": list(header),
            "requirements": req_rows,
            "missing": [req.canonical for req in missing_reqs],
            "suggested": suggested,
            "suggestion_reasons": reasons,
            "sample_values": sample_values,
            "mapping_applied": dict(rename),
        }

    if not details_by_key and not invalid_sources:
        return None
    return {
        "schema": COLUMN_CLARIFICATION_SCHEMA,
        "skill": getattr(contract, "name", None),
        "inputs": details_by_key,
        "invalid_mapping_sources": invalid_sources,
        "available_columns": all_header_cols,
        "mapping": mapping,
    }


def clarification_state(
    contract: Any,
    task_id: str,
    inputs: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    mapping: dict[str, str] | None = None,
    analysis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the persisted clarification state (with task/skill linkage)."""
    result = analysis or analyze_input_columns(
        contract, inputs, params=params, mapping=mapping
    )
    if not result:
        return {}
    state = dict(result)
    state["task_id"] = task_id
    state["skill"] = getattr(contract, "name", state.get("skill"))
    return state


def available_columns_from_state(state: dict[str, Any] | None) -> list[str]:
    if not isinstance(state, dict):
        return []
    cols = state.get("available_columns")
    if isinstance(cols, list) and cols:
        return [str(c) for c in cols]
    out: list[str] = []
    for item in (state.get("inputs") or {}).values():
        if not isinstance(item, dict):
            continue
        for col in item.get("columns") or []:
            col_s = str(col)
            if col_s not in out:
                out.append(col_s)
    return out


def suggested_mapping_from_state(state: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(state, dict):
        return out
    for item in (state.get("inputs") or {}).values():
        if not isinstance(item, dict):
            continue
        for src, dst in (item.get("suggested") or {}).items():
            if src and dst:
                out[str(src)] = str(dst)
    return out


def wants_confirm_column_mapping(
    text: str | None, state: dict[str, Any] | None = None
) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    if _CONFIRM_MAPPING_RE.search(raw):
        return True
    lowered = raw.lower().strip(_PUNCT)
    if lowered in _AFFIRMATIVE_ONLY:
        return bool(suggested_mapping_from_state(state) or (
            isinstance(state, dict)
            and not state.get("inputs")
            and state.get("mapping")
        ))
    return False


def format_column_clarification_question(
    contract_name: str, state: dict[str, Any]
) -> str:
    """Format a user-facing multi-turn column mapping confirmation question."""
    lines = [
        f"在开始分析前，检测到输入数据的列名与技能 {contract_name} 的输入要求不一致，"
        "需要先确认列映射（原始文件保持不变，确认后 BioA 会基于规范化副本重命名列再继续）："
    ]
    invalid = list(state.get("invalid_mapping_sources") or [])
    if invalid:
        lines.append(
            "注意：你指定的源列在表头中不存在："
            + "、".join(str(x) for x in invalid)
            + "。请核对实际列名后重新指定。"
        )
    any_suggestion = False
    for key, item in (state.get("inputs") or {}).items():
        if not isinstance(item, dict):
            continue
        lines.append("")
        lines.append(f"输入 {key}（{item.get('name') or item.get('path')}）")
        cols = [str(c) for c in item.get("columns") or []]
        lines.append("  实际列名：" + ("、".join(cols) if cols else "（无法读取）"))
        lines.append("  技能要求：")
        for req in item.get("requirements") or []:
            status = "已找到" if req.get("satisfied") else "缺失"
            desc = f"（{req.get('description')}）" if req.get("description") else ""
            alias_text = ""
            if not req.get("satisfied"):
                aliases = [str(a) for a in (req.get("aliases") or []) if str(a) != str(req.get("canonical"))]
                if aliases:
                    alias_text = "，常见别名：" + "/".join(aliases[:8])
            lines.append(
                f"  - {req.get('canonical')}{desc} [{status}]{alias_text}"
            )
        applied = item.get("mapping_applied") or {}
        if applied:
            lines.append(
                "  已接受列映射："
                + "，".join(f"{src} → {dst}" for src, dst in applied.items())
            )
        sample_values = item.get("sample_values") or {}
        if sample_values:
            lines.append("  列取值示例：")
            for col in cols:
                vals = sample_values.get(col) or []
                if vals:
                    lines.append(f"  - {col}: " + "、".join(str(v) for v in vals[:5]))
        suggested = item.get("suggested") or {}
        if suggested:
            any_suggestion = True
            lines.append("  建议映射（请确认或修改）：")
            reasons = item.get("suggestion_reasons") or {}
            for src, dst in suggested.items():
                reason = reasons.get(src)
                suffix = f"（{reason}）" if reason else ""
                lines.append(f"  - {src} → {dst}{suffix}")
        else:
            lines.append(
                "  暂未自动推断出映射，请从实际列名中指定缺失列对应的列。"
            )
    example_parts: list[str] = []
    for item in (state.get("inputs") or {}).values():
        if not isinstance(item, dict):
            continue
        cols = [str(c) for c in item.get("columns") or []]
        missing = [
            str(req.get("canonical"))
            for req in item.get("requirements") or []
            if not req.get("satisfied")
        ]
        suggested = item.get("suggested") or {}
        pairs = [
            (str(src), str(dst)) for src, dst in suggested.items()
        ]
        if not pairs:
            pairs = list(zip(cols, missing))
        for src, dst in pairs:
            text = f"{src}就是{dst}"
            if text not in example_parts:
                example_parts.append(text)
        if len(example_parts) >= 3:
            break
    example = "，".join(example_parts[:3]) or "a1就是time，a2就是status"
    lines.append("")
    if any_suggestion:
        lines.append(
            "请回复：\n"
            "- “确认映射”或“按建议映射”：采用以上建议映射；\n"
            f"- 或直接指定对应关系，例如：“{example}”"
            "（也支持“第一列是 time”“a1 -> time”）；\n"
            "- 如需更换输入文件，可重新说明文件路径。"
        )
    else:
        lines.append(
            f"请直接指定对应关系，例如：“{example}”"
            "（也支持“第一列是 time”“a1 -> time”），或更换输入文件。"
        )
    return "\n".join(lines)
