"""Deterministic DataAdapter (Roadmap Phase 1.4).

Interface::

    adapter = DataAdapter()
    view = adapter.inspect(path)                      # ProfileResult
    proposal = adapter.propose(path, "counts_matrix") # dict (auditable plan)
    transformed = adapter.transform(path, proposal)   # header/rows + operation log
    report = adapter.validate(transformed, "counts_matrix")
    out = adapter.materialize(transformed, out_dir)   # CSV + dataset_adaptation.json

Every conversion is expressed as an audited declarative operation from the
fixed catalogue in ``bioa.execution.adapters``.  LLM-written arbitrary code is
never executed and original files are never modified.  Any conversion that
would change biological meaning (e.g. log/linear scale change, group rewiring)
is refused and flagged ``requires_confirmation`` instead of being applied.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bioa.data.profiles import get_profile
from bioa.data.profiler import DataProfiler, ProfileResult, _column_match
from bioa.data.table_io import read_any_table
from bioa.execution.adapters import AdapterError, apply_plan, sha256_file, write_csv

_SCALE_EVIDENCE_HINT = {
    "counts_like": "检测到非负整数且数值范围较大，疑似原始 counts",
    "integer_ambiguous": "检测到非负整数但数值范围较小，尺度需确认",
    "log_like": "检测到含小数且范围较小，疑似 log 转换数据",
    "continuous_nonnegative": "检测到非负连续值，疑似 TPM/FPKM 等标准化数据",
    "log_or_normalized": "检测到负值，通常为 log 转换或中心化数据",
}


class DataSemanticError(ValueError):
    """Raised when a requested transformation would change data semantics."""


class DataAdapter:
    def __init__(self, *, profiler: DataProfiler | None = None):
        self.profiler = profiler or DataProfiler()

    # -- inspect -----------------------------------------------------------
    def inspect(self, dataset: str | Path) -> ProfileResult:
        return self.profiler.inspect(dataset)

    # -- propose -----------------------------------------------------------
    def propose(
        self,
        dataset: str | Path,
        target_profile: str,
        *,
        confirmed_scale: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        profile = get_profile(target_profile)
        result = self.inspect(dataset)
        ops: list[dict[str, Any]] = []
        warnings: list[str] = []
        requires_confirmation = False
        confirmation_reasons: list[str] = []

        if profile.kind == "matrix":
            if result.orientation not in ("features_x_samples", "samples_x_features"):
                raise DataSemanticError(
                    f"无法将 {Path(dataset).name} 识别为基因×样本矩阵（orientation={result.orientation}）"
                )
            if result.orientation == "samples_x_features":
                ops.append({"op": "transpose_table", "params": {"gene_column_name": "gene"}})
                warnings.append("检测到样本为行、基因为列的转置矩阵，将转置为 基因×样本")
            target_cols = list(result.sample_columns)
            if result.orientation == "features_x_samples":
                feature_col = result.feature_column or result.header[0]
                if mapping:
                    # Explicit user mapping takes precedence
                    selected = self._apply_mapping_header(result.header, mapping)
                    if selected:
                        ops.append({"op": "select_columns", "params": {"columns": selected}})
                        target_cols = selected[1:]
                else:
                    if _norm_header(feature_col) not in {"gene", "geneid", "gene_id", "symbol", "feature", "id"}:
                        ops.append({"op": "rename_first_column", "params": {"name": "gene"}})
                    keep = [result.header[0]] + target_cols
                    if keep != result.header:
                        ops.append({"op": "select_columns", "params": {"columns": keep}})
                        warnings.append("剔除注释/元数据列，仅保留特征列与样本表达列")
            if result.duplicate_feature_ids > 0:
                # v1 strict policy: never auto-aggregate duplicate feature IDs.
                # Explicit auditable aggregation requires reliable gene annotation
                # and an explicit duplicate_gene_policy (handled by preflight).
                requires_confirmation = True
                confirmation_reasons.append(
                    f"检测到 {result.duplicate_feature_ids} 个重复特征 ID；默认严格阻断，"
                    "不得自动求和/平均聚合。仅当提供可靠 gene_annotation（gene_id, feature_id, start, end）"
                    "并显式设置 duplicate_gene_policy=sum|mean 时才能聚合；相同 gene_symbol 不同 gene_id 保留独立记录"
                )
                warnings.append(
                    f"检测到 {result.duplicate_feature_ids} 个重复特征 ID，未自动聚合"
                )
            if result.missing_cells > 0:
                warnings.append("表达矩阵存在缺失值，技能端将按既定规则处理或报错")
            # Scale semantics: never transform scale silently.
            hint = result.expression_scale_hint
            src_scale = confirmed_scale or ("counts" if hint == "counts_like" else None)
            if profile.name == "counts_matrix":
                if confirmed_scale and confirmed_scale != "counts":
                    requires_confirmation = True
                    confirmation_reasons.append(
                        f"目标 profile 为 counts_matrix，但用户确认的表达尺度为 {confirmed_scale}；"
                        "不得擅自改变表达量尺度，请改用表达矩阵/合适的分析方法"
                    )
                elif result.has_negative or result.all_integer is False or hint in {
                    "log_like", "continuous_nonnegative", "log_or_normalized", "integer_ambiguous"
                }:
                    if not confirmed_scale:
                        requires_confirmation = True
                        confirmation_reasons.append(
                            _SCALE_EVIDENCE_HINT.get(hint or "", "表达尺度不明确，需要确认是否为原始 counts")
                        )
                    warnings.append(
                        "表达量尺度未确认为原始 counts；不会自动进行 log/线性转换或取整"
                    )
            # metadata columns dropped warning
            if result.metadata_columns and result.orientation == "features_x_samples":
                for col in result.metadata_columns:
                    if col.startswith("__"):
                        continue
            proposal = {
                "source": str(Path(dataset).resolve()),
                "target_profile": profile.name,
                "operations": ops,
                "warnings": warnings,
                "requires_confirmation": requires_confirmation,
                "confirmation_reasons": confirmation_reasons,
                "confirmed": False,
                "observed": {
                    "orientation": result.orientation,
                    "n_rows_sampled": result.n_rows_sampled,
                    "n_samples": len(target_cols),
                    "feature_column": result.feature_column,
                    "sample_columns": target_cols[:10],
                    "expression_scale_hint": hint,
                    "scale_evidence": result.scale_evidence,
                    "gene_id_type": result.gene_id_type,
                    "duplicate_feature_ids": result.duplicate_feature_ids,
                    "missing_cells": result.missing_cells,
                },
                "scale_semantics": {
                    "source_hint": hint,
                    "declared_scale": confirmed_scale,
                    "scale_changed": False,
                },
            }
            return proposal

        if profile.kind == "table":
            schema = profile.schema
            aliases = schema.get("column_aliases") or {}
            rename: dict[str, str] = {}
            if mapping:
                rename.update({k: v for k, v in mapping.items() if k in result.header})
            else:
                for canonical, alias_list in aliases.items():
                    found = _column_match(result.header, alias_list)
                    if found and found != canonical:
                        rename[found] = canonical
            if rename:
                ops.append({"op": "rename_columns", "params": {"mapping": rename}})
            if profile.name == "gene_list":
                id_col = _column_match(result.header, aliases.get("gene", ["gene"]))
                col = renaming_lookup(rename, id_col) if id_col else (result.header[0] if result.header else None)
                if col and len(result.header) > 1:
                    ops.append({"op": "select_columns", "params": {"columns": [col]}})
                    warnings.append("基因列表仅保留基因 ID 列")
            if result.duplicate_rows > 0 and profile.name == "sample_metadata":
                warnings.append(f"分组表存在 {result.duplicate_rows} 行完全重复记录")
            reasons = _check_table_columns(result, profile.name, schema, rename)
            if reasons:
                requires_confirmation = True
                confirmation_reasons.extend(reasons)
            proposal = {
                "source": str(Path(dataset).resolve()),
                "target_profile": profile.name,
                "operations": ops,
                "warnings": warnings,
                "requires_confirmation": requires_confirmation,
                "confirmation_reasons": confirmation_reasons,
                "confirmed": False,
                "observed": {
                    "orientation": result.orientation,
                    "n_rows_sampled": result.n_rows_sampled,
                    "columns": result.header,
                    "numeric_columns": result.numeric_columns,
                    "missing_cells": result.missing_cells,
                },
                "scale_semantics": {"source_hint": None, "declared_scale": None, "scale_changed": False},
            }
            return proposal

        raise DataSemanticError(f"profile {profile.name!r} does not support tabular adaptation")

    @staticmethod
    def _apply_mapping_header(header: list[str], mapping: dict[str, str]) -> list[str]:
        """User mapping: canonical role -> source column name."""
        roles = {"gene": "gene", "feature": "gene"}
        ordered: list[str] = []
        gene_src = None
        for role, source_col in mapping.items():
            if role in roles:
                gene_src = source_col
        if gene_src and gene_src in header:
            ordered.append(gene_src)
        for role, source_col in mapping.items():
            if role in roles:
                continue
            if source_col in header and source_col not in ordered:
                ordered.append(source_col)
        return ordered if gene_src else []

    # -- transform ---------------------------------------------------------
    def transform(self, dataset: str | Path, proposal_or_mapping: dict[str, Any]) -> dict[str, Any]:
        if "operations" not in proposal_or_mapping:
            raise DataSemanticError("transform requires a proposal from propose()")
        operations = proposal_or_mapping.get("operations") or []
        if proposal_or_mapping.get("requires_confirmation") and not proposal_or_mapping.get("confirmed"):
            raise DataSemanticError(
                "转换涉及关键语义确认，尚未确认：" + "；".join(proposal_or_mapping.get("confirmation_reasons") or [])
            )
        header, rows = read_any_table(dataset)
        original_header = list(header)
        try:
            new_header, new_rows = apply_plan(header, rows, operations)
        except AdapterError as exc:
            raise DataSemanticError(f"适配计划执行失败：{exc}") from exc
        return {
            "source": str(Path(dataset).resolve()),
            "source_sha256": sha256_file(dataset),
            "target_profile": proposal_or_mapping.get("target_profile"),
            "original_header": original_header,
            "header": new_header,
            "rows": new_rows,
            "operations": operations,
            "warnings": list(proposal_or_mapping.get("warnings") or []),
        }

    # -- validate ----------------------------------------------------------
    def validate(self, transformed_data: dict[str, Any], target_profile: str) -> dict[str, Any]:
        profile = get_profile(target_profile)
        header = transformed_data.get("header") or []
        rows = transformed_data.get("rows") or []
        prof = self.profiler.profile_matrix_values(header, rows)
        issues: list[dict[str, Any]] = []
        if not header:
            issues.append({"code": "empty_output", "severity": "BLOCKER", "message": "转换结果为空"})
        reasons = _check_table_columns(prof, profile.name, profile.schema, {})
        for reason in reasons:
            issues.append({"code": "profile_structure", "severity": "BLOCKER", "message": reason})
        if profile.kind == "matrix":
            if prof.orientation != "features_x_samples":
                issues.append({
                    "code": "not_matrix_layout", "severity": "BLOCKER",
                    "message": f"转换结果不是 基因×样本 矩阵（orientation={prof.orientation}）",
                })
            if not prof.sample_columns:
                issues.append({"code": "no_sample_columns", "severity": "BLOCKER", "message": "未识别到样本列"})
            if profile.name == "counts_matrix":
                if prof.has_negative or prof.all_integer is False:
                    issues.append({
                        "code": "non_count_values", "severity": "BLOCKER",
                        "message": "counts_matrix 要求非负整数；转换不会改变数值尺度",
                    })
            if prof.duplicate_feature_ids > 0:
                issues.append({
                    "code": "duplicate_feature_ids", "severity": "WARNING",
                    "message": f"存在 {prof.duplicate_feature_ids} 个重复特征 ID",
                })
        elif profile.kind == "table":
            required = profile.schema.get("required_columns") or []
            missing = [c for c in required if c not in header]
            if missing:
                issues.append({
                    "code": "missing_required_columns", "severity": "BLOCKER",
                    "message": f"缺少必需列：{missing}",
                })
            value_rules = profile.schema.get("value_rules") or {}
            for col, rule in value_rules.items():
                if col not in header:
                    continue
                idx = header.index(col)
                vals = []
                for row in rows[:500]:
                    if idx < len(row):
                        try:
                            vals.append(float(row[idx]))
                        except (ValueError, TypeError):
                            continue
                if "min" in rule and any(v < rule["min"] for v in vals):
                    issues.append({"code": "value_out_of_range", "severity": "BLOCKER" if "max" in rule and rule.get("max") == 1.0 else "WARNING", "message": f"列 {col} 存在小于 {rule['min']} 的值"})
                if "max" in rule and any(v > rule["max"] for v in vals):
                    issues.append({"code": "value_out_of_range", "severity": "BLOCKER", "message": f"列 {col} 存在大于 {rule['max']} 的值"})
        ok = not any(i["severity"] == "BLOCKER" for i in issues)
        return {
            "ok": ok,
            "target_profile": profile.name,
            "n_rows": len(rows),
            "n_cols": len(header),
            "header": header,
            "issues": issues,
            "profile_summary": prof.to_dict(),
        }

    # -- materialize -------------------------------------------------------
    def materialize(
        self,
        transformed_data: dict[str, Any],
        output_dir: str | Path,
        *,
        filename: str | None = None,
        confirmed: bool = True,
    ) -> dict[str, Any]:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        target_profile = str(transformed_data.get("target_profile") or "generic_table")
        out_path = out_dir / (filename or f"standard_{target_profile}.csv")
        write_csv(out_path, transformed_data.get("header") or [], transformed_data.get("rows") or [])
        record = {
            "schema_version": "bioa.adaptation_record/v1",
            "source": transformed_data.get("source"),
            "source_sha256": transformed_data.get("source_sha256"),
            "target_profile": target_profile,
            "operations": transformed_data.get("operations") or [],
            "warnings": transformed_data.get("warnings") or [],
            "confirmed": bool(confirmed),
            "output": str(out_path.resolve()),
            "output_sha256": sha256_file(out_path),
            "n_rows": len(transformed_data.get("rows") or []),
            "n_cols": len(transformed_data.get("header") or []),
            "scale_semantics": transformed_data.get("scale_semantics") or {},
        }
        record_path = out_dir / f"{out_path.stem}.adaptation.json"
        record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"output_path": str(out_path.resolve()), "record_path": str(record_path.resolve()), "record": record}


def _norm_header(text: str) -> str:
    import re

    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def renaming_lookup(rename: dict[str, str], col: str | None) -> str | None:
    if col is None:
        return None
    return rename.get(col, col)


def _check_table_columns(
    result: ProfileResult,
    profile_name: str,
    schema: dict[str, Any],
    rename: dict[str, str],
) -> list[str]:
    reasons: list[str] = []
    if profile_name in ("sample_group_table", "sample_metadata"):
        if result.orientation != "table":
            reasons.append("无法自动识别样本分组表结构，请确认列映射")
        renamed = [rename.get(h, h) for h in result.header]
        aliases = schema.get("column_aliases") or {}
        if _column_match(renamed, aliases.get("sample", ["sample"])) is None and "sample" not in renamed:
            reasons.append("未找到样本 ID 列，请指定样本列")
        if _column_match(renamed, aliases.get("group", ["group"])) is None and "group" not in renamed:
            reasons.append("未找到分组列，请指定分组列（或说明样本分组关系）")
    return reasons
