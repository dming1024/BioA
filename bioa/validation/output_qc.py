"""Post-analysis Scientific QC (Roadmap Phase 3.2).

Validates declared output files, statistical field legality (p-value / FDR in
[0,1], finite logFC), result counts, consistency between summary and table and
between results and requested parameters.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from bioa.data.table_io import TableIOError, read_any_table
from bioa.execution.adapters import sha256_file
from bioa.validation.models import QCReport

_NA = {"", "na", "nan", "null", "none", "n/a", "nat", "#n/a"}


def _parse_float(cell: str) -> float | None:
    if (cell or "").strip().lower() in _NA:
        return None
    try:
        v = float(cell)
    except (TypeError, ValueError):
        return None
    return v


def _norm(text: str) -> str:
    import re

    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def _de_col(header: list[str], aliases: set[str]) -> str | None:
    norm_map = {_norm(h): h for h in header}
    for a in aliases:
        if _norm(a) in norm_map:
            return norm_map[_norm(a)]
    for h in header:
        nh = _norm(h)
        for a in aliases:
            na = _norm(a)
            if na and (nh.startswith(na) or na.startswith(nh)) and len(na) >= 4:
                return h
    return None


def run_output_qc(
    artifacts: dict[str, str | Path] | list[str | Path],
    *,
    skill: str | None = None,
    params: dict[str, Any] | None = None,
    summary: dict[str, Any] | None = None,
    expected_artifacts: dict[str, str] | list[str] | None = None,
    environment: dict[str, Any] | None = None,
) -> QCReport:
    report = QCReport(stage="post_analysis")
    params = dict(params or {})
    paths: dict[str, Path] = {}
    if isinstance(artifacts, dict):
        paths = {str(k): Path(v) for k, v in artifacts.items()}
    else:
        paths = {Path(v).name: Path(v) for v in artifacts}

    # Expected artifact presence
    def _has_artifact(name: str, rel: str | None = None) -> bool:
        if name in paths:
            return True
        # Multiple/directory outputs are recorded as "<artifact>:<relative file>".
        if any(k == name or k.startswith(name + ":") for k in paths):
            return True
        if rel:
            rel_path = Path(rel)
            if any(Path(p).name == rel_path.name for p in paths.values()):
                return True
        return False

    if isinstance(expected_artifacts, dict):
        expected_names = {name: str(path) for name, path in expected_artifacts.items()}
        for name, rel in expected_names.items():
            if not _has_artifact(name, rel):
                report.add("missing_output_artifact", "BLOCKER", f"缺少声明的输出产物：{name} ({rel})")
    elif expected_artifacts:
        for name in expected_artifacts:
            if not _has_artifact(str(name)):
                report.add("missing_output_artifact", "BLOCKER", f"缺少声明的输出产物：{name}")

    report.metrics["artifacts"] = {}
    for name, path in paths.items():
        if not path.exists():
            report.add("missing_output_file", "BLOCKER", f"输出文件不存在：{name} ({path})", field=name)
            continue
        size = path.stat().st_size
        report.metrics["artifacts"][name] = {
            "path": str(path), "size_bytes": size, "sha256": sha256_file(path) if path.is_file() else None,
        }
        if path.is_file() and size == 0:
            report.add("empty_output_file", "BLOCKER", f"输出文件为空：{name}", field=name)
            continue
        suffix = path.suffix.lower()
        if suffix == ".json":
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                report.add("invalid_json_output", "BLOCKER", f"JSON 输出无法解析：{name} ({exc})", field=name)
        elif suffix == ".csv":
            if skill == "differential_expression" or "de_result" in name.lower() or "DE_result" in path.name:
                _check_de_table(report, name, path, params, summary)
        elif suffix in {".png", ".jpg", ".jpeg", ".svg", ".pdf", ".tif", ".tiff"}:
            if size < 100:
                report.add("suspicious_figure_size", "WARNING", f"图像文件过小（{size} bytes），可能未正确渲染：{name}", field=name)

    # Parameter/summary consistency
    if isinstance(summary, dict):
        _check_summary_consistency(report, summary, params)
        if environment:
            report.metrics["environment"] = environment
    else:
        if skill == "differential_expression" and "de_summary" in paths:
            report.add("missing_summary_context", "WARNING", "未提供 de_summary 摘要内容用于一致性检查")
    if skill == "differential_expression" and "de_summary" not in paths and not summary:
        report.add("missing_de_summary", "WARNING", "差异分析结果未包含 de_summary.json")
    return report


def _check_de_table(
    report: QCReport,
    name: str,
    path: Path,
    params: dict[str, Any],
    summary: dict[str, Any] | None,
) -> None:
    try:
        header, rows = read_any_table(path)
    except (TableIOError, OSError) as exc:
        report.add("de_result_unreadable", "BLOCKER", f"无法读取差异结果表 {name}：{exc}", field=name)
        return
    col_gene = _de_col(header, {"gene", "gene_id", "geneid", "symbol", "gene_symbol", "id"})
    col_lfc = _de_col(header, {"logfc", "log2fc", "log2foldchange", "lfc"})
    col_p = _de_col(header, {"pvalue", "p_value", "pval", "p"})
    col_padj = _de_col(header, {"padj", "p_adj", "fdr", "qvalue", "adjp"})
    missing = [k for k, c in (("gene", col_gene), ("logFC", col_lfc), ("pvalue", col_p), ("padj", col_padj)) if c is None]
    if missing:
        report.add("de_schema_violation", "BLOCKER", f"差异结果缺少必需列：{missing}", field=name, header=header[:20])
        return
    n = len(rows)
    report.metrics["n_tested"] = n
    if n == 0:
        report.add("empty_de_result", "BLOCKER", "差异结果表没有任何基因行", field=name)
        return
    if n < 2:
        report.add("too_few_results", "WARNING", f"差异结果仅 {n} 行，结果可靠性需谨慎解读", field=name)
    i_lfc, i_p, i_padj = header.index(col_lfc), header.index(col_p), header.index(col_padj)
    bad_lfc = 0
    bad_p = 0
    bad_padj = 0
    na_p = 0
    na_padj = 0
    for row in rows:
        if i_lfc < len(row):
            v = _parse_float(row[i_lfc])
            if v is None or not math.isfinite(v):
                bad_lfc += 1
        if i_p < len(row):
            v = _parse_float(row[i_p])
            if v is None:
                na_p += 1
            elif not (0.0 <= v <= 1.0):
                bad_p += 1
        if i_padj < len(row):
            v = _parse_float(row[i_padj])
            if v is None:
                na_padj += 1
            elif not (0.0 <= v <= 1.0):
                bad_padj += 1
    if bad_lfc:
        report.add("invalid_logfc", "BLOCKER", f"logFC 存在 {bad_lfc} 个非法值（非数值/非有限）", field=name)
    if bad_p:
        report.add("invalid_pvalue", "BLOCKER", f"pvalue 存在 {bad_p} 个超出 [0,1] 的非法值", field=name)
    if bad_padj:
        report.add("invalid_fdr", "BLOCKER", f"padj/FDR 存在 {bad_padj} 个超出 [0,1] 的非法值", field=name)
    if na_p / n > 0.5 or na_padj / n > 0.5:
        report.add("excessive_na_statistics", "WARNING", "超过一半结果的 pvalue/padj 为 NA", field=name)
    elif na_padj:
        report.add("na_statistics", "INFO", f"存在 {na_padj} 个 NA padj（常见于被独立过滤的基因）", field=name)

    # Recompute significance counts and compare with summary
    padj_cut = _parse_float(str(params.get("padj_cutoff", 0.05)))
    lfc_cut = _parse_float(str(params.get("lfc_cutoff", 1.0)))
    padj_cut = 0.05 if padj_cut is None else padj_cut
    lfc_cut = 1.0 if lfc_cut is None else lfc_cut
    n_sig = n_up = n_down = 0
    for row in rows:
        if i_padj >= len(row) or i_lfc >= len(row):
            continue
        padj = _parse_float(row[i_padj])
        lfc = _parse_float(row[i_lfc])
        if padj is None or lfc is None:
            continue
        if padj < padj_cut and abs(lfc) >= lfc_cut:
            n_sig += 1
            if lfc > 0:
                n_up += 1
            else:
                n_down += 1
    report.metrics.update({
        "recomputed_n_significant": n_sig,
        "recomputed_n_up": n_up,
        "recomputed_n_down": n_down,
        "padj_cutoff": padj_cut,
        "lfc_cutoff": lfc_cut,
    })
    if isinstance(summary, dict):
        for key, val in (("n_significant", n_sig), ("n_up", n_up), ("n_down", n_down), ("n_tested", n)):
            if key in summary and summary[key] is not None:
                try:
                    if int(summary[key]) != int(val):
                        report.add(
                            "summary_table_mismatch", "WARNING",
                            f"summary.{key}={summary[key]} 与结果表重算值 {val} 不一致",
                            field=name, summary_key=key,
                        )
                except (TypeError, ValueError):
                    pass
    if n_sig == 0:
        report.add("no_significant_genes", "INFO", f"按当前阈值（padj<{padj_cut}, |logFC|>={lfc_cut}）未检出显著差异基因")


def _check_summary_consistency(
    report: QCReport, summary: dict[str, Any], params: dict[str, Any]
) -> None:
    method = str(params.get("method") or "").lower()
    if method and method != "auto" and summary.get("method"):
        sm = str(summary["method"]).lower()
        if method not in sm and sm not in method:
            report.add(
                "parameter_method_mismatch", "WARNING",
                f"请求方法 {method!r} 与实际结果方法 {summary['method']!r} 不一致",
            )
    requested_contrast = str(params.get("contrast") or "")
    actual_contrast = str(summary.get("contrast") or "")
    if requested_contrast and actual_contrast:
        if _norm(requested_contrast) != _norm(actual_contrast):
            report.add(
                "parameter_contrast_mismatch", "WARNING",
                f"请求 contrast {requested_contrast!r} 与实际 {actual_contrast!r} 不一致",
            )
    expression_type = str(params.get("expression_type") or "").lower()
    if expression_type and expression_type != "counts" and summary.get("inference_type") == "confirmatory":
        report.add(
            "inference_type_mismatch", "WARNING",
            "非 counts 表达输入的结果被标记为 confirmatory，应标记为 exploratory",
        )
    n_sig, n_up, n_down = summary.get("n_significant"), summary.get("n_up"), summary.get("n_down")
    try:
        if all(v is not None for v in (n_sig, n_up, n_down)):
            if int(n_up) + int(n_down) != int(n_sig):
                report.add(
                    "summary_counts_inconsistent", "WARNING",
                    f"summary 中 n_up({n_up}) + n_down({n_down}) != n_significant({n_sig})",
                )
    except (TypeError, ValueError):
        pass
