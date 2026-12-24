"""Deterministic experimental-design QC for v1 differential expression.

Implements approved v1 scope:
- independent groups, paired two-condition fixed subject effect,
  batch covariate (`~ batch + condition` / `~ subject + batch + condition`);
- condition always last; explicit contrasts; rank + contrast estimability checks;
- unbalanced Batch x Condition warning with sample distribution;
- fully confounded/rank-deficient/unsupported designs blocked pre-execution;
- biological vs technical replicate accounting and low-power thresholds;
- multi-contrast metadata (within-contrast BH FDR scope).

No LLM and no external numeric dependencies (stdlib only).
"""
from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path
from typing import Any

_BATCH_ALIASES = {"batch", "plate", "run", "lane", "center", "site", "批次", "测序批次", "板"}
_SUBJECT_ALIASES = {
    "subject", "subjectid", "subject_id", "patient", "patientid", "patient_id",
    "donor", "donorid", "donor_id", "pair", "pairid", "pair_id", "individual",
    "individualid", "individual_id", "受试者", "病人", "患者", "个体", "配对",
}
_TECH_ALIASES = {
    "technicalreplicate", "technical_replicate", "technicalreplicateid",
    "technical_replicate_id", "techreplicate", "tech_replicate", "techrep",
    "tech_rep", "technicalrep", "technical_rep",
}
_BIOLOGICAL_ALIASES = {
    "biologicalsample", "biological_sample", "biologicalsampleid",
    "biological_sample_id", "biologicalunit", "biological_unit",
    "biologicalunitid", "biological_unit_id", "biosample", "biosampleid",
    "biosample_id",
}
_REPLICATE_TYPE_ALIASES = {"replicatetype", "replicate_type"}
_TIMEPOINT_ALIASES = {
    "timepoint", "time_point", "visit", "visitday", "visit_day", "day", "week",
    "month", "timeseries", "time_series", "longitudinal", "时间点", "随访时间",
}
_SAMPLE_ALIASES = {
    "sample", "sampleid", "sample_id", "samplename", "sample_name", "gsm", "id",
    "name", "样本", "样本id", "样本名", "样本编号", "barcode", "title", "run",
}
_GROUP_ALIASES = {
    "group", "condition", "treatment", "class", "status", "type", "label",
    "phenotype", "分组", "组别", "处理", "条件", "sampletype", "tissue",
    "subtype", "diseasetype", "cohort",
}

_INTERACTION_RE = re.compile(
    r"(\binteraction\b|交互效应|交互作用|交互项|condition\s*[*×x]\s*batch|batch\s*[*×x]\s*condition|"
    r"\btime[\s_-]*series\b|时间序列|纵向|longitudinal|mixed[\s_-]*effects?|混合效应|随机效应|"
    r"repeated[\s_-]*measures?|重复测量模型)",
    re.IGNORECASE,
)


def _norm(text: Any) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(text or "").strip().lower())


def _find_col(header: list[str], aliases: set[str]) -> str | None:
    norm_aliases = {_norm(a) for a in aliases}
    for h in header:
        if _norm(h) in norm_aliases:
            return h
    return None


def _resolve_level(token: str, levels: list[str]) -> str | None:
    text = str(token or "").strip()
    if text in levels:
        return text
    n = _norm(text)
    hits = [lv for lv in levels if _norm(lv) == n]
    return hits[0] if len(hits) == 1 else None


def parse_contrast_string(contrast: str, levels: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    text = str(contrast or "").strip()
    if "_vs_" not in text:
        return None, f"contrast {text!r} 必须为 A_vs_B 形式"
    parts = text.split("_vs_")
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        return None, f"contrast {text!r} 必须为单个 A_vs_B 形式"
    num = _resolve_level(parts[0], levels)
    den = _resolve_level(parts[1], levels)
    if num is None or den is None:
        return None, (
            f"contrast {text!r} 中的分组未出现在分组表中："
            f"numerator={parts[0]!r}, denominator={parts[1]!r}, available={levels}"
        )
    if num == den:
        return None, f"contrast {text!r} 的 numerator 与 denominator 不能相同"
    return {
        "contrast": str(contrast),
        "numerator": num,
        "denominator": den,
        "reference_level": den,
        "log2fc_direction": f"logFC > 0 means {num} up relative to {den}",
    }, None


def resolve_contrasts(params: dict[str, Any], levels: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve scalar ``contrast`` and optional multi-contrast ``contrasts``."""
    errors: list[str] = []
    raw_list: list[str] = []
    raw_multi = params.get("contrasts")
    if raw_multi not in (None, "", [], {}):
        if isinstance(raw_multi, str):
            text = raw_multi.strip()
            if text.startswith("["):
                try:
                    loaded = json.loads(text)
                    if isinstance(loaded, list):
                        raw_multi = loaded
                    else:
                        errors.append("contrasts JSON 必须是字符串列表")
                        raw_multi = []
                except json.JSONDecodeError as exc:
                    errors.append(f"contrasts JSON 无法解析：{exc}")
                    raw_multi = []
            else:
                raw_multi = [x.strip() for x in re.split(r"[,;，；]+", text) if x.strip()]
        if isinstance(raw_multi, (list, tuple)):
            raw_list = [str(x).strip() for x in raw_multi if str(x).strip()]
        else:
            errors.append("contrasts 必须是字符串列表或以逗号/分号分隔的字符串")
    scalar = str(params.get("contrast") or "").strip()
    if scalar:
        if raw_list:
            # scalar contrast must be included in contrasts or is prepended for compatibility
            if not any(_norm(c) == _norm(scalar) for c in raw_list):
                raw_list = [scalar] + raw_list
        else:
            raw_list = [scalar]
    if not raw_list:
        errors.append("缺少 contrast/contrasts 定义（需要形如 A_vs_B 的对比）")
        return [], errors
    resolved: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_list:
        meta, err = parse_contrast_string(item, levels)
        if err:
            errors.append(err)
            continue
        key = (meta["numerator"], meta["denominator"])
        if key in seen:
            continue
        seen.add(key)
        resolved.append(meta)
    return resolved, errors


def read_metadata_table(path: str | Path) -> tuple[list[str], list[list[str]]]:
    from bioa.execution.adapters import read_table

    header, rows = read_table(path)
    return header, [list(r) for r in rows]


def _analyze_matrix(
    rows: list[dict[str, Any]],
    *,
    term_columns: list[tuple[str, str]],
    references: dict[str, str],
) -> tuple[list[str], list[list[float]], int, dict[str, Any]]:
    """Build treatment-coded design matrix (intercept, covariates, condition last)."""
    columns = ["(Intercept)"]
    specs: list[tuple[str, str, str]] = []  # (term, column_name, level)
    for term, col in term_columns:
        values = sorted({str(r.get(col, "")) for r in rows})
        if len(values) < 2:
            continue
        ref = references.get(term, values[0])
        if ref not in values:
            ref = values[0]
        for lv in values:
            if lv == ref:
                continue
            specs.append((term, f"{term}[{lv}]", lv))
            columns.append(f"{term}[{lv}]")
    matrix: list[list[float]] = []
    col_map = dict(term_columns)
    for r in rows:
        vec = [1.0]
        # build using treatment-coded specs
        for term, _cname, lv in specs:
            val = str(r.get(col_map.get(term, ""), ""))
            vec.append(1.0 if val == lv else 0.0)
        matrix.append(vec)
    rank = matrix_rank(matrix)
    return columns, matrix, rank, {"references": references, "spanning_columns": columns}


def matrix_rank(matrix: list[list[float]], tol: float = 1e-9) -> int:
    if not matrix:
        return 0
    m = [[float(x) for x in row] for row in matrix]
    nr, nc = len(m), len(m[0]) if m else 0
    rank = 0
    col = 0
    while col < nc and rank < nr:
        pivot = None
        for r in range(rank, nr):
            if abs(m[r][col]) > tol:
                pivot = r
                break
        if pivot is None:
            col += 1
            continue
        m[rank], m[pivot] = m[pivot], m[rank]
        pv = m[rank][col]
        for r in range(rank + 1, nr):
            factor = m[r][col] / pv
            if factor:
                for c in range(col, nc):
                    m[r][c] -= factor * m[rank][c]
        rank += 1
        col += 1
    return rank


def detect_unsupported_design_text(content: str | None) -> str | None:
    """Detect requests for designs outside approved v1 scope."""
    text = str(content or "")
    m = _INTERACTION_RE.search(text)
    if m:
        token = m.group(0)
        return (
            f"检测到复杂/不支持的实验设计请求（{token!r}）。v1 仅支持独立比较、完整两条件配对固定 subject 效应、"
            "以及批次协变量（condition 作为最后一项，如 ~ batch + condition 或 ~ subject + batch + condition）。"
            "暂不支持 interaction / time-series / longitudinal / mixed-effects 模型，不能降级为简单差异分析；"
            "请改用受支持的设计或提供明确的简单对比方案。"
        )
    return None


def analyze_design_from_path(
    group_path: str | Path,
    params: dict[str, Any],
    *,
    n_counts_samples: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze sample metadata + design params and return issues + design summary."""
    try:
        header, raw_rows = read_metadata_table(group_path)
    except Exception as exc:
        return {
            "ok": False,
            "issues": [{
                "code": "metadata_unreadable", "severity": "BLOCKER",
                "message": f"无法读取分组表 {Path(group_path).name}: {exc}",
            }],
            "design": {},
        }
    norm_header = {_norm(h): h for h in header}
    sample_col = _find_col(header, _SAMPLE_ALIASES) or "sample"
    group_col = _find_col(header, _GROUP_ALIASES) or "group"
    # normalized group table uses sample/group canonical names
    if "sample" in header:
        sample_col = "sample"
    if "group" in header:
        group_col = "group"
    if sample_col not in header or group_col not in header:
        return {
            "ok": False,
            "issues": [{
                "code": "missing_sample_or_group_column", "severity": "BLOCKER",
                "message": f"分组表缺少 sample/group 列（实际列：{header}）",
            }],
            "design": {},
        }
    si, gi = header.index(sample_col), header.index(group_col)
    rows: list[dict[str, Any]] = []
    for raw in raw_rows:
        if si >= len(raw) or gi >= len(raw):
            continue
        sample = str(raw[si]).strip()
        group = str(raw[gi]).strip()
        if not sample:
            continue
        rec: dict[str, Any] = {"__sample": sample, "__group": group}
        for idx, h in enumerate(header):
            rec[h] = str(raw[idx]).strip() if idx < len(raw) else ""
        rows.append(rec)
    if not rows:
        return {
            "ok": False,
            "issues": [{
                "code": "empty_metadata", "severity": "BLOCKER",
                "message": "分组表没有可用样本行",
            }],
            "design": {},
        }
    levels_all = sorted({r["__group"] for r in rows if r["__group"]})
    if len(levels_all) < 2:
        return {
            "ok": False,
            "issues": [{
                "code": "insufficient_groups", "severity": "BLOCKER",
                "message": f"分组表仅包含 {len(levels_all)} 个有效分组，差异分析至少需要 2 组",
            }],
            "design": {"condition_levels": levels_all},
        }
    contrasts, contrast_errors = resolve_contrasts(params, levels_all)
    issues: list[dict[str, Any]] = []
    for err in contrast_errors:
        issues.append({"code": "invalid_contrast", "severity": "BLOCKER", "message": err})
    compared_groups = sorted({c["numerator"] for c in contrasts} | {c["denominator"] for c in contrasts})

    # --- metadata columns ---
    def _explicit_or_auto(param_key: str, aliases: set[str], disable_tokens: set[str]) -> tuple[str | None, str | None]:
        raw = str(params.get(param_key) or "").strip()
        if raw:
            if _norm(raw) in {_norm(x) for x in disable_tokens}:
                return None, None
            if raw in header:
                return raw, None
            # normalized match
            match = norm_header.get(_norm(raw))
            if match:
                return match, None
            return None, f"指定的 {param_key}={raw!r} 未出现在分组表列中（可用列：{header}）"
        col = _find_col(header, aliases)
        return col, None

    batch_col, batch_err = _explicit_or_auto("batch_column", _BATCH_ALIASES, {"none", "off", "false", "no", "无"})
    subject_col, subject_err = _explicit_or_auto("subject_column", _SUBJECT_ALIASES, {"none", "off", "false", "no", "无"})
    if batch_err:
        issues.append({"code": "invalid_batch_column", "severity": "BLOCKER", "message": batch_err})
    if subject_err:
        issues.append({"code": "invalid_subject_column", "severity": "BLOCKER", "message": subject_err})

    tech_col = _find_col(header, _TECH_ALIASES)
    bio_unit_col = _find_col(header, _BIOLOGICAL_ALIASES)
    rep_type_col = _find_col(header, _REPLICATE_TYPE_ALIASES)
    timepoint_col = _find_col(header, _TIMEPOINT_ALIASES)
    replicate_type_technical = False
    if rep_type_col:
        vals = {r.get(rep_type_col, "").lower() for r in rows}
        replicate_type_technical = any("tech" in v or "技术" in v for v in vals)
    technical_present = bool(tech_col or replicate_type_technical)
    timepoint_present = bool(timepoint_col and any(r.get(timepoint_col) for r in rows))

    warnings: list[str] = []
    info: list[str] = []
    design_kind = "independent"
    model_terms: list[str] = []
    term_columns: list[tuple[str, str]] = []
    biological_n_by_group: dict[str, int] = {}
    observations_by_group: dict[str, int] = {}
    for lv in levels_all:
        g_rows = [r for r in rows if r["__group"] == lv]
        observations_by_group[lv] = len(g_rows)

    unsupported_block = False
    # --- time-series / longitudinal ---
    if timepoint_present:
        unsupported_block = True
        design_kind = "unsupported_longitudinal"
        issues.append({
            "code": "unsupported_longitudinal_design", "severity": "BLOCKER",
            "message": (
                f"检测到时间点/纵向元数据列 {timepoint_col!r}；v1 不支持 time-series / longitudinal / "
                "mixed-effects 设计，不能降级为简单差异分析。请改用明确的简单对比方案或等待后续版本。"
            ),
        })

    # --- technical replicates ---
    if technical_present:
        unsupported_block = True
        design_kind = "unsupported_technical_replicates"
        unit_col = bio_unit_col or subject_col
        if unit_col:
            for lv in levels_all:
                units = {r.get(unit_col) for r in rows if r["__group"] == lv and r.get(unit_col)}
                biological_n_by_group[lv] = len(units)
        issues.append({
            "code": "technical_replicates_unsupported", "severity": "BLOCKER",
            "message": (
                "检测到 technical replicates（列：%s）；v1 不会把 technical replicates 当作独立生物学重复，"
                "也不支持直接将其作为独立观测建模。生物学重复数（按 biological unit 计）：%s；"
                "请先在分析前按生物学样本明确聚合/去重并提供明确的 aggregate 策略，不要直接执行差异分析。"
                % (tech_col or rep_type_col, biological_n_by_group or "无法判定（缺少 biological_sample_id）")
            ),
            "details": {"technical_column": tech_col or rep_type_col,
                        "biological_unit_column": unit_col,
                        "biological_n_by_group": biological_n_by_group},
        })

    # --- paired / repeated measures ---
    paired = False
    if subject_col and not technical_present and not timepoint_present:
        by_subject: dict[str, list[str]] = {}
        for r in rows:
            subj = r.get(subject_col) or ""
            if not subj:
                continue
            by_subject.setdefault(subj, []).append(r["__group"])
        repeated_subjects = {s: conds for s, conds in by_subject.items() if len(conds) > 1}
        if repeated_subjects:
            max_levels = max(len(set(c)) for c in repeated_subjects.values())
            has_duplicate_same_condition = any(
                len(c) != len(set(c)) for c in repeated_subjects.values()
            )
            if max_levels > 2:
                unsupported_block = True
                design_kind = "unsupported_repeated_measures"
                issues.append({
                    "code": "unsupported_repeated_measures", "severity": "BLOCKER",
                    "message": (
                        f"subject 列 {subject_col!r} 中存在每个 subject 多于 2 个条件/时间水平的设计；"
                        "v1 仅支持完整的两条件配对固定 subject 效应，不支持复杂的 repeated-measures / "
                        "longitudinal / mixed-effects 模型，不能降级为简单 DE。"
                    ),
                    "details": {"subject_column": subject_col, "max_levels_per_subject": max_levels},
                })
            elif has_duplicate_same_condition:
                unsupported_block = True
                design_kind = "unsupported_repeated_measures"
                issues.append({
                    "code": "unsupported_repeated_measures", "severity": "BLOCKER",
                    "message": (
                        f"subject 列 {subject_col!r} 中同一 subject 在同一条件下出现多次观测，"
                        "但未标记 technical replicate；v1 不支持该 repeated-measures 设计，"
                        "请提供明确的 technical replicate / biological unit 信息或聚合方案。"
                    ),
                    "details": {"subject_column": subject_col},
                })
            else:
                # complete pairing check: every subject must have same condition set (size 2)
                # determine expected condition set from all subjects with >1 condition
                expected_sets = {tuple(sorted(set(c))) for c in repeated_subjects.values()}
                all_subjects = set(by_subject)
                incomplete = {}
                if len(expected_sets) == 1:
                    expected = set(next(iter(expected_sets)))
                else:
                    expected = set(levels_all)
                for subj, conds in by_subject.items():
                    missing = sorted(expected - set(conds))
                    if missing:
                        incomplete[subj] = missing
                if incomplete:
                    unsupported_block = True
                    design_kind = "incomplete_pairing"
                    issues.append({
                        "code": "incomplete_pairing", "severity": "BLOCKER",
                        "message": (
                            f"不完整配对设计：subject 列 {subject_col!r} 中以下 subject 缺少条件 {sorted(expected)}："
                            f"{dict(list(incomplete.items())[:10])}。每个 subject 必须包含两个条件；"
                            "请修正元数据或由用户明确决定如何处理（v1 不自动删除/补齐不完整配对）。"
                        ),
                        "details": {"subject_column": subject_col, "incomplete_subjects": incomplete},
                    })
                else:
                    paired = True
                    design_kind = "paired"
                    model_terms = ["subject", "batch", "condition"]
                    term_columns = [("subject", subject_col)]
                    for lv in levels_all:
                        biological_n_by_group[lv] = len({
                            r.get(subject_col) for r in rows if r["__group"] == lv and r.get(subject_col)
                        })
        elif any(len(c) > 1 for c in by_subject.values()):
            # handled above repeated_subjects; each subject unique -> not paired
            pass
        if not paired and not unsupported_block:
            # subject column present but no repeated subjects -> not a paired design
            info.append(
                f"检测到 subject 列 {subject_col!r}，但每个 subject 仅出现于单一条件；按独立样本处理（不使用 subject 项）。"
            )
    elif subject_col and (technical_present or timepoint_present):
        pass

    # --- independent biological n ---
    if not paired and not biological_n_by_group:
        if bio_unit_col and not technical_present:
            # biological_sample_id without technical column: check duplicates
            for lv in levels_all:
                units = [r.get(bio_unit_col) for r in rows if r["__group"] == lv and r.get(bio_unit_col)]
                biological_n_by_group[lv] = len(set(units)) if units else 0
            if any(len([r for r in rows if r["__group"] == lv]) > biological_n_by_group.get(lv, 0) for lv in levels_all):
                unsupported_block = True
                design_kind = "unsupported_repeated_measures"
                issues.append({
                    "code": "unsupported_repeated_measures", "severity": "BLOCKER",
                    "message": (
                        f"检测到同一 biological unit（列 {bio_unit_col!r}）存在多行观测，但未提供 technical replicate 标记；"
                        "v1 不支持未明确标记的 repeated measurements，不能把它们当作独立生物学重复。"
                    ),
                })
        else:
            for lv in levels_all:
                biological_n_by_group[lv] = len([r for r in rows if r["__group"] == lv])

    # --- batch covariate ---
    batch_table: dict[str, dict[str, int]] = {}
    batch_term = False
    if batch_col and not unsupported_block:
        batches = sorted({r.get(batch_col, "") for r in rows if r.get(batch_col, "")})
        if len(batches) < 2:
            info.append(f"Batch 列 {batch_col!r} 只有一个水平（{batches}），无需批次校正项。")
        else:
            batch_term = True
            if "batch" not in model_terms:
                # insert batch after subject, before condition
                if "subject" in model_terms:
                    model_terms = ["subject", "batch", "condition"]
                else:
                    model_terms = ["batch", "condition"]
                term_columns.append(("batch", batch_col))
            for b in batches:
                batch_table[b] = {}
                for lv in levels_all:
                    batch_table[b][lv] = len([r for r in rows if r.get(batch_col) == b and r["__group"] == lv])
            cells = [batch_table[b][lv] for b in batches for lv in levels_all]
            if any(v == 0 for v in cells):
                issues.append({
                    "code": "batch_condition_unbalanced", "severity": "WARNING",
                    "message": (
                        "Batch × Condition 存在空组合（不平衡设计）；已在 design matrix 中检查秩与 contrast 可估计性。"
                        f"样本分布：{json.dumps(batch_table, ensure_ascii=False)}"
                    ),
                    "details": {"batch_table": batch_table},
                })
            elif len(set(cells)) > 1:
                issues.append({
                    "code": "batch_condition_unbalanced", "severity": "WARNING",
                    "message": (
                        "Batch × Condition 各单元格样本数不平衡；只要设计满秩且目标 contrast 可估计允许执行。"
                        f"样本分布：{json.dumps(batch_table, ensure_ascii=False)}"
                    ),
                    "details": {"batch_table": batch_table},
                })
            else:
                info.append(f"Batch × Condition 设计均衡：{json.dumps(batch_table, ensure_ascii=False)}")

    # --- build design matrix and check rank/estimability ---
    model_reference = contrasts[0]["denominator"] if contrasts else levels_all[0]
    references: dict[str, str] = {"condition": model_reference}
    # condition last always
    condition_term = ("condition", group_col)
    all_terms = list(term_columns) + [condition_term]
    if True:
        if unsupported_block:
            design_columns = []
            rank = 0
            residual_df = None
            contr_estimable: dict[str, bool] = {}
        else:
            design_columns, matrix, rank, meta = _analyze_matrix(
                rows, term_columns=all_terms, references=references
            )
            n_cols = len(design_columns)
            residual_df = len(rows) - rank
            if rank < n_cols:
                issues.append({
                    "code": "design_rank_deficient", "severity": "BLOCKER",
                    "message": (
                        f"设计矩阵秩亏（rank={rank} < columns={n_cols}；columns={design_columns}）。"
                        "condition 效应不可估计（例如 condition 与 batch 完全混杂）；v1 不允许执行 DE，"
                        "也不允许通过 exploratory override 绕过。可仅做明确标注的描述性统计/可视化，"
                        "但不能声称分离了 treatment 与 batch 的作用。"
                    ),
                    "details": {"design_columns": design_columns, "rank": rank, "n_columns": n_cols},
                })
                contr_estimable = {c["contrast"]: False for c in contrasts}
            else:
                condition_cols = [c for c in design_columns if c.startswith("condition[")]
                contr_estimable = {}
                for c in contrasts:
                    vec = {}
                    if c["numerator"] != model_reference:
                        vec[f"condition[{c['numerator']}]"] = 1.0
                    if c["denominator"] != model_reference:
                        vec[f"condition[{c['denominator']}]"] = vec.get(f"condition[{c['denominator']}]", 0.0) - 1.0
                    estimable = bool(vec and any(abs(v) > 0 for v in vec.values()) and condition_cols)
                    contr_estimable[c["contrast"]] = estimable
                    if not estimable:
                        issues.append({
                            "code": "contrast_not_estimable", "severity": "BLOCKER",
                            "message": (
                                f"目标 contrast {c['contrast']!r} 在当前设计中不可估计（模型参考组 {model_reference}）。"
                            ),
                            "details": {"contrast": c["contrast"], "design_columns": design_columns},
                        })
            # residual df issues
            if residual_df is not None:
                if residual_df <= 0:
                    issues.append({
                        "code": "zero_residual_df", "severity": "BLOCKER",
                        "message": (
                            f"残差自由度 residual_df={residual_df} ≤ 0（观测数 {len(rows)}，设计秩 {rank}）；"
                            "无法进行差异推断，请增加独立生物学重复或简化设计。"
                        ),
                    })
                elif residual_df <= 2:
                    issues.append({
                        "code": "low_residual_df", "severity": "WARNING",
                        "message": (
                            f"残差自由度 residual_df={residual_df}（1–2）偏低；模型诊断与不确定度需谨慎解读。"
                        ),
                    })

    # --- low-power diagnostics based on biological n ---
    low_power_notes = []
    n1_groups = [g for g in compared_groups if biological_n_by_group.get(g, 0) == 1]
    n2_groups = [g for g in compared_groups if biological_n_by_group.get(g, 0) == 2]
    if n1_groups:
        issues.append({
            "code": "insufficient_biological_replicates_n1", "severity": "BLOCKER",
            "message": (
                f"比较组中以下组仅 1 个独立生物学重复：{n1_groups}（biological n 按独立 biological unit / subject 计算，"
                "technical replicates 不计入）。v1 阻止 confirmatory 差异推断；可先使用 explore_data 做描述性分析，"
                "或增加独立生物学重复。"
            ),
            "details": {"groups": n1_groups, "biological_n_by_group": biological_n_by_group},
        })
    if n2_groups:
        issues.append({
            "code": "low_biological_replicates_n2", "severity": "WARNING",
            "message": (
                f"比较组中以下组仅 2 个独立生物学重复：{n2_groups}（当前 biological n：{biological_n_by_group}）。"
                "低生物学重复/低功效，结果需谨慎解读；n=2 属于低功效阈值。"
            ),
            "details": {"groups": n2_groups, "biological_n_by_group": biological_n_by_group},
        })
    if not n1_groups and not n2_groups:
        low_power_notes.append(
            "生物学重复数 n≥3 仅表示未触发低重复阈值，不能据此宣称统计功效充分；结果仍受效应大小、离散度与设计影响。"
        )

    # design kind refinement
    if not unsupported_block:
        if paired and batch_term:
            design_kind = "paired_batch"
        elif paired:
            design_kind = "paired"
        elif batch_term:
            design_kind = "batch_covariate"
        else:
            design_kind = "independent"
    formula_terms = (
        (["subject"] if paired else [])
        + (["batch"] if batch_term else [])
        + ["condition"]
    )
    formula = "~ " + " + ".join(formula_terms)
    design_summary = {
        "design_kind": design_kind,
        "formula": formula,
        "terms": [
            {"term": "condition", "column": group_col, "levels": levels_all, "reference_level": model_reference}
        ],
        "model_terms": formula_terms,
        "model_reference_level": model_reference,
        "condition_levels": levels_all,
        "contrasts": [
            {
                **c,
                "model_reference_level": model_reference,
                "fdr_scope": "within_contrast_bh",
                "fdr_method": "BH",
                "estimable": bool(contr_estimable.get(c["contrast"], False)),
            }
            for c in contrasts
        ],
        "paired": paired,
        "subject_column": subject_col if paired else None,
        "batch_column": batch_col if batch_term else None,
        "batch_levels": sorted(batch_table.keys()) if batch_table else [],
        "batch_condition_table": batch_table,
        "technical_replicates": {
            "detected": technical_present,
            "technical_column": tech_col or (rep_type_col if replicate_type_technical else None),
            "biological_unit_column": bio_unit_col,
        },
        "repeated_measures": {
            "timepoint_column": timepoint_col if timepoint_present else None,
            "supported": bool(paired and not timepoint_present),
        },
        "observations": len(rows),
        "observations_by_group": observations_by_group,
        "biological_n_by_group": biological_n_by_group,
        "biological_unit_rule": (
            "paired: distinct subjects/pairs per group; independent: distinct biological samples per group; "
            "technical replicates excluded"
        ),
        "design_columns": design_columns,
        "design_rank": rank if not unsupported_block else None,
        "residual_df": residual_df if not unsupported_block else None,
        "low_power_thresholds": {
            "n1": "BLOCK confirmatory inference (descriptive analysis only)",
            "n2": "WARNING",
            "n_ge_3": "does not guarantee sufficient statistical power",
            "residual_df_le_0": "BLOCK",
            "residual_df_1_2": "WARNING",
            "deseq2_dispersion_fallback": "reported separately, not equated with low power",
        },
        "limitations": low_power_notes,
    }
    if info:
        design_summary["notes"] = list(info)
    blockers = [i for i in issues if i["severity"] == "BLOCKER"]
    return {
        "ok": not blockers,
        "issues": issues,
        "design": design_summary,
        "contrasts": design_summary["contrasts"],
    }


def design_to_qc_issues(result: dict[str, Any]) -> list[dict[str, Any]]:
    return list(result.get("issues") or [])
