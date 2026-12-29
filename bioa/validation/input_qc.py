"""Pre-analysis Scientific QC (Roadmap Phase 3.1).

Checks file integrity, data types, missingness, duplicates, grouping,
expression scale, replicates, experimental design, batch confounding and
statistical-method suitability.  Deterministic only; no LLM.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from bioa.data.group_table import detect_sample_group_columns
from bioa.data.profiler import DataProfiler, ProfileResult
from bioa.data.profiles import get_profile
from bioa.data.table_io import TableIOError, read_any_table
from bioa.execution.adapters import sha256_file
from bioa.validation.models import QCReport

_NA = {"", "na", "nan", "null", "none", "n/a", "nat", "#n/a"}
_SAMPLE_ALIASES = {
    "sample", "sampleid", "sample_id", "samplename", "sample_name", "gsm", "id",
    "name", "样本", "样本id", "样本名", "barcode", "patient", "patientid", "caseid",
}
_GROUP_ALIASES = {
    "group", "condition", "treatment", "class", "status", "type", "label",
    "phenotype", "分组", "组别", "处理", "条件", "diseasetype", "subtype",
}
_BATCH_ALIASES = {"batch", "plate", "run", "lane", "center", "site", "批次", "板", "测序批次"}


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def _parse_float(cell: str) -> float | None:
    if (cell or "").strip().lower() in _NA:
        return None
    try:
        v = float(cell)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _find_col(header: list[str], aliases: set[str]) -> str | None:
    norm_aliases = {_norm(a) for a in aliases}
    for h in header:
        if _norm(h) in norm_aliases:
            return h
    for h in header:
        nh = _norm(h)
        for alias in norm_aliases:
            if alias and (nh.startswith(alias) and len(alias) >= 4):
                return h
    return None


def _profile_safe(path: Path, sample_hints: list[str] | None = None) -> ProfileResult | None:
    try:
        if path.suffix.lower() in (".gmt",) or path.name.lower().endswith(".gmt"):
            return None
        return DataProfiler(sample_hints=sample_hints).inspect(path)
    except (TableIOError, OSError, ValueError):
        return None


def _read_metadata(path: Path) -> tuple[list[str], list[list[str]], str | None, str | None, str | None]:
    header, rows = read_any_table(path, max_rows=5000)
    rows = [list(r) for r in rows]
    sample_col, group_col = detect_sample_group_columns(header, rows)
    if sample_col is None or sample_col not in header:
        sample_col = _find_col(header, _SAMPLE_ALIASES)
    if group_col is None or group_col not in header:
        group_col = _find_col(header, _GROUP_ALIASES)
    batch_col = _find_col(header, _BATCH_ALIASES)
    return header, rows, sample_col, group_col, batch_col


_EXPLORATORY_SKILLS = {
    "explore_data",
    "sample_clustering",
    "deg_heatmap",
    "normalize_expression",
    "metadata_group_table",
}


def is_confirmatory_analysis(
    skill_name: str | None,
    params: dict[str, Any] | None = None,
) -> bool:
    """Whether pre-analysis QC should apply confirmatory (blocking) severity.

    Descriptive/QC skills and analyses explicitly marked exploratory only
    warn on small/absent replicate groups because they do not claim
    confirmatory statistical inference.
    """
    if skill_name in _EXPLORATORY_SKILLS:
        return False
    inference = str((params or {}).get("inference_type") or "").strip().lower()
    if inference == "exploratory":
        return False
    return True


def run_input_qc(
    inputs: dict[str, str | Path],
    *,
    target_profiles: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    expression_scale: str | None = None,
    design: dict[str, Any] | None = None,
    confirmatory: bool = True,
    skill_name: str | None = None,
) -> QCReport:
    """Run deterministic pre-analysis QC over declared skill inputs."""
    report = QCReport(stage="pre_analysis")
    params = dict(params or {})
    target_profiles = dict(target_profiles or {})
    method = str(params.get("method") or "auto").lower()
    scale = (expression_scale or params.get("expression_type") or "").lower() or None
    inference_type = str(params.get("inference_type") or "").lower()
    exploratory_override = inference_type == "exploratory"

    profiles: dict[str, ProfileResult] = {}
    metadata_path: Path | None = None
    counts_samples: list[str] = []
    meta_samples: list[str] = []
    meta_groups: dict[str, list[str]] = {}
    meta_batch: dict[str, str] = {}
    n_samples = 0

    for key, raw_path in inputs.items():
        path = Path(raw_path)
        if not path.exists():
            report.add("input_missing", "BLOCKER", f"输入文件不存在：{key} ({path})", field=key)
            continue
        if path.is_file() and path.stat().st_size == 0:
            report.add("empty_file", "BLOCKER", f"输入文件为空：{key} ({path.name})", field=key)
            continue
        if path.is_file():
            try:
                sha = sha256_file(path)
                report.metrics.setdefault("input_hashes", {})[key] = sha
            except OSError as exc:
                report.add("file_unreadable", "BLOCKER", f"无法读取输入文件 {key}：{exc}", field=key)
                continue
        target = target_profiles.get(key)
        if target is None:
            continue
        try:
            profile_def = get_profile(target)
        except KeyError:
            report.add("unknown_profile", "BLOCKER", f"未知数据 profile：{target}", field=key)
            continue
        if profile_def.kind == "text":
            continue
        if path.is_dir() and profile_def.name == "expression_source":
            # Directory-of-files expression sources are validated by preflight
            # (file discovery) rather than single-table profiling.
            continue
        prof = _profile_safe(path, sample_hints=counts_samples or None)
        if prof is None:
            report.add("unreadable_table", "BLOCKER", f"无法解析表格 {key}（{path.name}）", field=key)
            continue
        profiles[key] = prof

        # Missing values
        if prof.missing_cells > 0:
            sev = "BLOCKER" if prof.missing_ratio > 0.5 else "WARNING"
            report.add(
                "missing_values", sev,
                f"{key} 存在 {prof.missing_cells} 个缺失值（约 {prof.missing_ratio:.1%}）",
                field=key, missing_cells=prof.missing_cells, ratio=prof.missing_ratio,
            )
        # Duplicate feature ids: strict BLOCKER by default; explicit annotated
        # aggregation policy (sum/mean + reliable gene_annotation) may downgrade.
        # Only feature-keyed inputs (expression matrices / gene lists) have a
        # unique-feature invariant; edge lists and generic multi-column tables
        # legitimately repeat genes on many rows.
        feature_keyed = profile_def.kind == "matrix" or profile_def.name in {
            "gene_list",
            "ranked_gene_list",
        }
        if feature_keyed and prof.duplicate_feature_ids > 0:
            dup_policy = str(params.get("duplicate_gene_policy") or "error").strip().lower()
            skill_explicit = False
            if skill_name in {"geo_series_matrix_extract", "expression_import"}:
                if "duplicate_gene_policy" not in params:
                    # GEO extraction keeps an explicit skill-level auditable
                    # aggregation default; expression_import defaults to error.
                    dup_policy = "sum" if skill_name == "geo_series_matrix_extract" else "error"
                if dup_policy in {"sum", "mean", "first", "max"}:
                    skill_explicit = True
            authorized = False
            auth_detail: dict[str, Any] = {}
            if dup_policy in ("sum", "mean"):
                ann_path = inputs.get("gene_annotation")
                if ann_path and Path(str(ann_path)).is_file():
                    try:
                        from bioa.execution.preflight import _validate_duplicate_annotation
                        from bioa.execution.adapters import read_table
                        hdr, trows = read_table(path)
                        if getattr(prof, "orientation", "") == "samples_x_features":
                            ids = [str(h).strip() for h in hdr[1:]]
                        else:
                            ids = [str(r[0]).strip() for r in trows if r]
                        _na = {"", "na", "nan", "null", "none"}
                        valid_ids = [x for x in ids if x.strip() and x.strip().lower() not in _na]
                        dup_ids = sorted({x for x in valid_ids if sum(1 for y in valid_ids if y == x) > 1})
                        ok, reason, det = _validate_duplicate_annotation(ann_path, dup_ids)
                        authorized = ok
                        auth_detail = det
                        if not ok:
                            auth_detail = {"annotation_error": reason}
                    except Exception as exc:
                        auth_detail = {"annotation_error": str(exc)}
            if skill_explicit:
                report.add(
                    "duplicate_genes", "WARNING",
                    f"{key} 存在 {prof.duplicate_feature_ids} 个重复特征 ID；将按技能 {skill_name} 的显式配置 "
                    f"duplicate_gene_policy={dup_policy} 在技能内部聚合，并记录于输出 summary（可审计；非全局默认）",
                    field=key, count=prof.duplicate_feature_ids,
                    duplicate_gene_policy=dup_policy, **auth_detail,
                )
            elif authorized:
                report.add(
                    "duplicate_genes", "WARNING",
                    f"{key} 存在 {prof.duplicate_feature_ids} 个重复特征 ID；已显式启用 "
                    f"duplicate_gene_policy={dup_policy} 且 gene_annotation 校验通过（仅聚合重复 gene_id；"
                    "相同 gene_symbol 不同 gene_id 保持独立）",
                    field=key, count=prof.duplicate_feature_ids,
                    duplicate_gene_policy=dup_policy, **auth_detail,
                )
            else:
                detail = f"；显式聚合校验未通过：{auth_detail.get('annotation_error')}" if auth_detail.get("annotation_error") else ""
                report.add(
                    "duplicate_genes", "BLOCKER",
                    f"{key} 存在 {prof.duplicate_feature_ids} 个重复特征 ID；默认严格阻断，不得自动求和/平均聚合。"
                    "仅当提供可靠 gene_annotation（gene_id, feature_id, start, end）确认同一 gene 且 feature 互不重叠，"
                    "并显式设置 duplicate_gene_policy=sum|mean 时才允许聚合；相同 gene_symbol 不同 gene_id 保留独立记录"
                    + detail,
                    field=key, count=prof.duplicate_feature_ids,
                )
        # Orientation from target profile semantics
        wants_matrix = profile_def.kind == "matrix"
        if wants_matrix and prof.orientation == "samples_x_features":
            report.add(
                "transposed_matrix", "INFO",
                f"{key} 为 样本×基因 转置布局，可在适配阶段自动转置",
                field=key,
            )
        if wants_matrix:
            if prof.orientation in ("features_x_samples", "samples_x_features"):
                counts_samples = prof.sample_columns if prof.orientation == "features_x_samples" else prof.sample_columns
                n_samples = max(n_samples, len(prof.sample_columns))
            else:
                report.add("not_matrix", "BLOCKER", f"{key} 不是可识别的基因×样本矩阵", field=key)
            # Scale checks vs method
            if prof.has_negative:
                report.add(
                    "negative_expression_values", "WARNING",
                    f"{key} 存在负值（疑似 log/标准化数据），不能作为原始 counts",
                    field=key,
                )
            if method in {"deseq2", "edger"} and (
                prof.has_negative or prof.all_integer is False
            ):
                report.add(
                    "non_count_for_count_method",
                    "WARNING" if exploratory_override else "BLOCKER",
                    f"方法 {method} 需要原始整数 counts，但 {key} 含负值或非整数值"
                    + ("（用户已明确选择 exploratory 覆盖）" if exploratory_override else ""),
                    field=key, method=method,
                )
            if method in {"deseq2", "edger"} and scale in {"tpm", "fpkm", "logcpm"}:
                report.add(
                    "scale_method_mismatch",
                    "WARNING" if exploratory_override else "BLOCKER",
                    f"表达尺度 {scale} 与 counts 方法 {method} 不匹配"
                    + ("（用户已明确选择 exploratory 覆盖）" if exploratory_override else ""),
                    field=key,
                )
            elif scale in {"tpm", "fpkm", "logcpm"} and method in {"auto", "limma"}:
                report.add(
                    "non_count_scale", "INFO",
                    f"表达尺度为 {scale}，将按非 counts 适用方法分析（结果视为探索性）",
                    field=key,
                )
            # sample columns uniqueness
            if len(set(prof.sample_columns)) != len(prof.sample_columns):
                report.add("duplicate_sample_columns", "BLOCKER", f"{key} 存在重复样本列名", field=key)

        elif profile_def.name in {"sample_metadata", "sample_group_table"}:
            metadata_path = path
            try:
                header, rows, sample_col, group_col, batch_col = _read_metadata(path)
            except (TableIOError, OSError) as exc:
                report.add("invalid_metadata", "BLOCKER", f"无法读取样本元数据 {key}：{exc}", field=key)
                continue
            if sample_col is None:
                report.add("missing_sample_column", "BLOCKER", f"{key} 未找到样本 ID 列", field=key)
            if group_col is None:
                report.add("missing_group_column", "BLOCKER", f"{key} 未找到分组列", field=key)
            if sample_col:
                si = header.index(sample_col)
                samples = [r[si].strip() for r in rows if si < len(r)]
                meta_samples = samples
                empties = sum(1 for s in samples if not s or s.lower() in _NA)
                if empties:
                    report.add("empty_sample_ids", "WARNING", f"{key} 有 {empties} 个空样本 ID", field=key)
                dupes = {s for s in samples if samples.count(s) > 1 and s}
                if dupes:
                    report.add("duplicate_samples", "BLOCKER", f"{key} 存在重复样本 ID：{sorted(dupes)[:5]}", field=key)
            if group_col:
                gi = header.index(group_col)
                empty_groups: list[str] = []
                for r in rows:
                    if gi >= len(r):
                        continue
                    g = r[gi].strip()
                    sid = r[header.index(sample_col)].strip() if sample_col else str(len(meta_groups.get(g, [])))
                    if not g or g.lower() in _NA:
                        empty_groups.append(sid or "<unknown>")
                    meta_groups.setdefault(g or "NA", []).append(sid)
                if empty_groups:
                    report.add(
                        "empty_group_values", "BLOCKER",
                        f"{key} 有 {len(empty_groups)} 个样本缺少分组值（示例：{empty_groups[:5]}）",
                        field=key, samples=empty_groups[:20],
                    )
            if batch_col:
                bi = header.index(batch_col)
                si = header.index(sample_col) if sample_col else None
                for r in rows:
                    if bi < len(r):
                        sid = r[si].strip() if si is not None and si < len(r) else str(len(meta_batch))
                        meta_batch[sid] = r[bi].strip()
            n_samples = max(n_samples, len(meta_samples))

    report.metrics["n_samples"] = n_samples
    report.metrics["groups"] = {g: len(s) for g, s in meta_groups.items()}
    report.metrics["profiles"] = {
        k: {
            "n_rows": p.n_rows_sampled,
            "n_cols": p.n_cols,
            "orientation": p.orientation,
            "gene_id_type": p.gene_id_type,
            "expression_scale_hint": p.expression_scale_hint,
        }
        for k, p in profiles.items()
    }
    if counts_samples or meta_samples:
        report.metrics["sample_columns"] = counts_samples
        report.metrics["metadata_samples"] = meta_samples

    # Sample alignment between expression matrix and metadata
    if counts_samples and meta_samples:
        cset, mset = set(counts_samples), set(meta_samples)
        overlap = cset & mset
        if not overlap:
            report.add(
                "sample_name_mismatch", "BLOCKER",
                "表达矩阵样本列与分组表样本 ID 完全不一致",
                counts_sample_examples=counts_samples[:5], metadata_sample_examples=meta_samples[:5],
            )
        elif overlap != cset or overlap != mset:
            report.add(
                "sample_name_partial_mismatch",
                "BLOCKER" if confirmatory else "WARNING",
                f"表达矩阵与分组表样本不完全一致：共有 {len(overlap)}，"
                f"仅矩阵 {len(cset - mset)}，仅分组表 {len(mset - cset)}；"
                "请修复样本 ID 或元数据后再分析",
                only_in_counts=sorted(cset - mset)[:20],
                only_in_metadata=sorted(mset - cset)[:20],
            )

    # Group design checks
    if meta_groups:
        valid_groups = {g: s for g, s in meta_groups.items() if g and g.upper() != "NA" and s}
        if len(valid_groups) < 2:
            sev = "BLOCKER" if confirmatory else "WARNING"
            msg = f"分组表仅包含 {len(valid_groups)} 个有效分组"
            if confirmatory:
                msg += "，差异分析至少需要 2 组"
            else:
                msg += "（探索性质控/PCA 可继续按单组进行描述性分析）"
            report.add("insufficient_groups", sev, msg)
        # Only groups actually compared by the requested contrast(s) need
        # biological replicates; unrelated groups present in the metadata
        # table (e.g. a single Surveillance sample) must not block a
        # Cancer_vs_Benign comparison.
        def _contrast_texts() -> list[str]:
            texts: list[str] = []
            raw_scalar = params.get("contrast")
            if isinstance(raw_scalar, str) and raw_scalar.strip():
                texts.append(raw_scalar.strip())
            raw_multi = params.get("contrasts")
            if isinstance(raw_multi, str):
                raw_multi = [x.strip() for x in re.split(r"[,;，；]+", raw_multi) if x.strip()]
            if isinstance(raw_multi, (list, tuple)):
                texts.extend(str(x).strip() for x in raw_multi if str(x).strip())
            return texts

        compared_norm: set[str] = set()
        for text in _contrast_texts():
            for part in text.split("_vs_"):
                if part.strip():
                    compared_norm.add(_norm(part))
        if compared_norm:
            compared_groups = {
                g: s for g, s in valid_groups.items() if _norm(g) in compared_norm
            }
            small = {g: len(s) for g, s in compared_groups.items() if len(s) < 2}
            unused_small = {
                g: len(s) for g, s in valid_groups.items()
                if _norm(g) not in compared_norm and len(s) < 2
            }
            if unused_small:
                report.add(
                    "unused_small_groups", "INFO",
                    f"以下分组未参与当前对比，样本数较少也不影响本次差异分析：{unused_small}",
                    groups=unused_small,
                )
        else:
            small = {g: len(s) for g, s in valid_groups.items() if len(s) < 2}
        if small:
            sev = "BLOCKER" if confirmatory else "WARNING"
            report.add(
                "insufficient_replicates", sev,
                f"以下分组缺乏生物学重复：每个比较组至少需要 2 个生物学重复样本（当前：{small}）",
                groups=small,
            )
        # Contrast check
        contrast = str(params.get("contrast") or "")
        if contrast and "_vs_" in contrast:
            a, b = contrast.split("_vs_", 1)
            present = {_norm(g) for g in valid_groups}
            missing = [x for x in (a, b) if _norm(x) not in present]
            if missing:
                report.add(
                    "invalid_contrast", "BLOCKER",
                    f"contrast {contrast!r} 中的分组未出现在分组表中：{missing}",
                    contrast=contrast, groups=sorted(valid_groups),
                )
            else:
                report.add("contrast_valid", "INFO", f"对比方向：{a} 相对 {b}（logFC>0 表示 {a} 上调）")
        # Batch confounding
        if meta_batch:
            batch_to_groups: dict[str, set[str]] = {}
            group_to_batches: dict[str, set[str]] = {}
            sample_to_group = {
                sid: g for g, sids in meta_groups.items() for sid in sids
            }
            for sid, batch in meta_batch.items():
                g = sample_to_group.get(sid)
                if g is None:
                    continue
                batch_to_groups.setdefault(batch, set()).add(g)
                group_to_batches.setdefault(g, set()).add(batch)
            if batch_to_groups and len(batch_to_groups) >= 2:
                single_group_batches = all(len(v) == 1 for v in batch_to_groups.values())
                single_batch_groups = all(len(v) == 1 for v in group_to_batches.values())
                if single_group_batches and single_batch_groups:
                    report.add(
                        "batch_confounded", "BLOCKER",
                        "批次与实验分组完全混杂（每个分组仅来自单一批次），分组效应无法与批次效应区分",
                        batch_to_groups={k: sorted(v) for k, v in batch_to_groups.items()},
                    )
                    report.add(
                        "batch_present", "WARNING",
                        "数据包含批次信息，建议在模型中考虑批次效应",
                        batches=sorted(batch_to_groups),
                    )
                else:
                    report.add("batch_present", "WARNING", "数据包含批次信息，建议在模型中考虑批次效应", batches=sorted(batch_to_groups))
            else:
                report.add("batch_single", "INFO", "仅检测到单一批次")

    # Design-level batch info
    if isinstance(design, dict) and design.get("batch_confounded"):
        report.add("batch_confounded", "BLOCKER", "实验设计中批次与分组完全混杂")

    # Design-aware DE QC (paired/batch/subject/technical/contrast/estimability/low power).
    _valid_metadata_for_design = metadata_path is not None and not any(
        code in report.codes("BLOCKER")
        for code in ("missing_group_column", "missing_sample_column", "invalid_metadata", "duplicate_samples")
    )
    if _valid_metadata_for_design and (params.get("contrast") or params.get("contrasts")):
        try:
            from bioa.validation.design_qc import analyze_design_from_path

            design_res = analyze_design_from_path(metadata_path, params)
            for issue in design_res.get("issues") or []:
                report.add(
                    str(issue.get("code") or "design_qc"),
                    str(issue.get("severity") or "INFO"),
                    str(issue.get("message") or ""),
                    **dict(issue.get("details") or {}),
                )
            report.metrics["design"] = design_res.get("design") or {}
            report.metrics["contrasts"] = design_res.get("contrasts") or []
        except Exception as exc:
            report.add(
                "design_qc_error", "BLOCKER",
                f"实验设计 QC 执行失败：{type(exc).__name__}: {exc}",
            )

    return report
