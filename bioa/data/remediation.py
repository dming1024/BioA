"""Actionable remediation advice for non-conforming skill inputs.

BioA never fabricates analysis code: statistical analysis is performed only by
certified skills.  Input *preprocessing* is different: BioA owns a deterministic
preprocessing layer (declarative adapter operations + subset selection) that can
repair common format issues automatically.  When a problem cannot be repaired
safely and deterministically (missing values, duplicate gene/sample IDs, sample
ID mismatches, unsupported legacy formats, ...), this module turns the
preflight issue records into concrete, actionable instructions so the user can
fix the data or choose an appropriate preprocessing/skill path.

The advice is derived purely from deterministic issue codes/messages — no LLM
is involved, and no suggestion changes data semantics silently.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# Issue code -> ordered, user-facing remediation steps.
_ADVICE_BY_CODE: dict[str, tuple[str, ...]] = {
    "legacy_xls_format": (
        "用 Excel/WPS 将 .xls 另存为 .xlsx 或 CSV（UTF-8）后重新发送需求；"
        "BioA 可直接读取 .xlsx/.csv/.tsv/.txt 及 .gz。",
    ),
    "read_error": (
        "确认文件未损坏/加密且为受支持的表格格式（.csv/.tsv/.txt/.gz/.xlsx）；"
        "文本文件请使用 UTF-8 编码，必要时在 Excel 中另存为 CSV 或 XLSX 后重试。",
    ),
    "empty_file": (
        "确认文件包含表头与至少一行数据；可先运行 `BioA --inspect-data <文件>` 查看识别结果。",
    ),
    "empty_table": (
        "确认文件第一行是表头且后面有数据行；表达矩阵第一列为基因 ID，其余列为样本表达值。",
    ),
    "no_rows": (
        "文件只有表头没有数据行，请补全数据或确认是否选错了文件/工作表。",
    ),
    "too_few_columns": (
        "表达矩阵至少需要“基因 ID 列 + 1 个样本数值列”；"
        "分组表至少需要“sample + group”两列。",
    ),
    "no_sample_columns": (
        "请确认第一列是基因 ID，其余列是样本的数值表达量；"
        "若原始文件还包含注释列（gene_name、length 等），BioA 会自动剔除注释列，"
        "但至少需要保留一个数值样本列。",
    ),
    "empty_sample_name": (
        "请为每个样本列填写唯一非空的列名；样本名需与分组表的 sample 列一致。",
    ),
    "series_matrix_not_counts": (
        "这是 GEO series_matrix 文件而不是基因×样本 counts 矩阵。请先发送类似"
        "“用 geo_series_matrix_extract 提取该 series matrix”的需求（或直接说"
        "“提取这个 GEO 数据的表达矩阵和样本信息”），再对提取出的 counts/表达矩阵开展分析。",
    ),
    "series_matrix_not_group_table": (
        "这是 GEO series_matrix 文件而不是 sample/group 分组表。请先用"
        " geo_series_matrix_extract 提取样本元数据并生成分组表，或提供 sample,group 两列表格。",
    ),
    "series_matrix_not_expression_source": (
        "这是 GEO series_matrix 文件，请先用 geo_series_matrix_extract 拆分出表达矩阵和样本信息。",
    ),
    "no_expression_files": (
        "确认目录内包含 .csv/.tsv/.txt（可 .gz）表达文件，且每个文件有基因 ID 列和数值列；"
        "也可以直接提供单个基因×样本表达矩阵文件，或用 expression_import 先导入。",
    ),
    "missing_sample_group_columns": (
        "请提供包含 sample 与 group 两列的样本分组表（列名可为 sample/sample_id/样本 与 "
        "group/condition/分组 等别名）；若只有临床/样本注释表，可先用 metadata_group_table "
        "技能生成分组表，再继续分析。",
    ),
    "ambiguous_group_assignment": (
        "宽表分组矩阵中有些样本同时对应多个分组，无法自动确定唯一分组。请确保每个样本"
        "只属于一个分组（每列仅一个分组行为真值），或改为 sample,group 长表后重试。",
    ),
    "blank_group_rows": (
        "分组表中存在缺少 sample 或 group 的行。请删除这些行或补齐 sample/group 信息；"
        "空分组/空样本不会被静默丢弃，以免改变实验设计。",
    ),
    "duplicate_sample_ids": (
        "分组表或其他样本表中存在重复样本 ID。请合并/重命名重复项，确保每个样本只出现一次，"
        "且与表达矩阵列名一一对应。",
    ),
    "duplicate_gene_ids": (
        "表达矩阵存在重复基因 ID。BioA 不会默认求和/平均（会改变统计语义）。请二选一："
        "① 提供可靠 gene_annotation（gene_id, feature_id, start, end）并显式设置 "
        "duplicate_gene_policy=sum|mean 后再分析；② 在原始文件中按 gene_id 去重/重命名"
        "（相同 gene_symbol 但不同 gene_id 的记录应保留独立行）。",
    ),
    "missing_gene_ids": (
        "表达矩阵存在空/NA 基因 ID 行，BioA 已可自动丢弃这些行；若占比很高请先检查原始数据"
        "是否导出有误。",
    ),
    "missing_expression_values": (
        "表达矩阵存在空值/NA（或非数值占位符）。BioA 不会静默填补缺失值或删除基因/样本，"
        "因为这会改变统计结果。请补齐表达值，或先明确删除含缺失值的基因/样本后重新提供文件"
        "（也可先运行 normalize_expression/explore_data 等认证技能做质控确认缺失比例）。",
    ),
    "non_numeric_values": (
        "表达矩阵的非样本列或样本列中出现非数值内容（如 '-'、'N/A'、带逗号/单位文本）。"
        "请将其改为数值、NA 或删除对应行/列后重试；不要用文本占位符代替缺失值。",
    ),
    "negative_values": (
        "表达矩阵包含负值，通常表示已做 log 转换或标准化，不能作为原始 counts 输入。"
        "请确认表达尺度（如 expression_type=logcpm/tpm/fpkm/other）；差异分析建议改用 limma，"
        "BioA 不会擅自做 log/反 log 或取整。",
    ),
    "sample_name_mismatch": (
        "表达矩阵的样本列名与分组表 sample 值不一致。请把两边的样本 ID 统一为同一命名"
        "（空白/大小写/常见 TCGA 简称 BioA 会自动对齐，其余需要手动修正）；"
        "不要通过删除样本静默取交集，以免改变实验设计。",
    ),
    "no_matching_samples": (
        "表达矩阵与分组表几乎没有可匹配的样本 ID。请确认是否选错分组表，或把样本 ID "
        "统一为相同格式（例如 GSM 与 title、TCGA-AB-1234-01A 与 TCGA-AB-1234）。",
    ),
    "ambiguous_sample_ids": (
        "表达矩阵样本名在去除空白/忽略大小写后出现重复，无法与分组表唯一对应。"
        "请先重命名重复样本列（确保每列唯一）。",
    ),
    "missing_ranked_gene_column": (
        "GSEA/ranked list 需要基因标识列（gene_id/gene/symbol）。请重命名对应列，"
        "或直接提供 differential_expression 生成的 de_result 表。",
    ),
    "missing_rank_metric_column": (
        "GSEA/ranked list 需要一个带符号的排序指标列（rank_metric/logFC/score/stat）。"
        "请确认列名，或提供 de_result 表（含 logFC）。",
    ),
    "missing_ranked_gene_ids": (
        "ranked list 存在空基因 ID 行，请删除或补齐这些行后重试。",
    ),
    "non_numeric_rank_metric": (
        "rank_metric 列包含非数值，请改为数值或删除对应行；正向=up、负向=down。",
    ),
    "non_numeric_rank_values": (
        "rank 列应为数值（1-based 且与 rank_metric 降序一致），请修正后重试。",
    ),
    "duplicate_ranked_genes": (
        "ranked list 有重复基因 ID，请去重（保留最显著/最大值一条）后重试。",
    ),
    "duplicate_ranks": (
        "rank 列存在重复秩；rank 应唯一且升序对应 rank_metric 降序。",
    ),
    "rank_direction_inconsistent": (
        "rank 升序与 rank_metric 降序不一致：请确保 rank=1 对应最大的带符号 rank_metric"
        "（正值=上调，负值=下调），或直接提供 de_result 表。",
    ),
    "degenerate_rank_metric": (
        "rank_metric 全部为 0 或无有效数值，无法进行方向性 GSEA；请检查差异分析结果或排序指标。",
    ),
    "duplicate_headers": (
        "表头存在重复列名，请为重名列改名（尤其是样本列与样本 ID 必须唯一）。",
    ),
    "ambiguous_group_assignment_wide": (
        "宽表分组矩阵存在多样本多分组冲突，请改为 sample,group 长表。",
    ),
    "duplicate_rows": (
        "表格存在完全重复的记录行，请确认是否需要去重（尤其是样本分组表重复样本会导致阻断）。",
    ),
}

# Profiles / skills whose input normally needs a preprocessing skill first.
_PROFILE_SKILL_HINTS: dict[str, str] = {
    "expression_source": "expression_import",
    "series_matrix": "geo_series_matrix_extract",
    "sample_group_table": "metadata_group_table",
}


def _issue_advice(
    issue: dict[str, Any],
    *,
    contract_name: str | None = None,
    input_key: str | None = None,
    profile: str | None = None,
) -> list[str]:
    code = str(issue.get("code") or "")
    advice: list[str] = []
    mapped = _ADVICE_BY_CODE.get(code)
    if mapped:
        advice.extend(mapped)
    # Issue-specific concrete examples when available.
    if code == "sample_name_mismatch":
        missing = issue.get("missing_from_group") or []
        extra = issue.get("extra_in_group") or []
        if missing:
            advice.append(
                f"表达矩阵中缺少分组信息的样本：{', '.join(str(x) for x in missing[:10])}。"
            )
        if extra:
            advice.append(
                f"分组表中表达矩阵不存在的样本：{', '.join(str(x) for x in extra[:10])}。"
            )
    if code in ("missing_expression_values", "non_numeric_values") and issue.get("examples"):
        advice.append(
            "示例位置：" + ", ".join(str(x) for x in (issue.get("examples") or [])[:8])
        )
    if code == "duplicate_gene_ids" and issue.get("duplicate_ids"):
        advice.append(
            "重复基因示例：" + ", ".join(str(x) for x in issue["duplicate_ids"][:8])
        )
    if profile in ("expression_source", "series_matrix") and code.startswith("no_"):
        hint = _PROFILE_SKILL_HINTS.get(profile)
        if hint:
            advice.append(f"可先用认证预处理技能 {hint} 把原始文件转换为标准输入。")
    if contract_name == "metadata_group_table" and code in (
        "missing_sample_group_columns",
        "group_column_layout",
    ):
        advice.append(
            "metadata_group_table 接受任意带样本 ID 列与分组字段的注释表：可直接在需求中"
            "指定分组字段（例如“用 cancer_status 分组”），或补充 sample/group 两列。"
        )
    if contract_name == "expression_import" and code in (
        "too_few_columns",
        "no_rows",
        "empty_table",
    ):
        advice.append(
            "expression_import 支持宽表表达矩阵（第一列基因、其余列为样本）或按样本分文件的目录；"
            "若为单细胞/其他特殊格式，请先转换为 CSV/TSV 表格。"
        )
    # Deduplicate while preserving order.
    seen: set[str] = set()
    unique: list[str] = []
    for item in advice:
        if item and item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def remediation_advice(
    report_inputs: dict[str, dict],
    *,
    contract_name: str | None = None,
) -> list[str]:
    """Collect actionable advice for every blocking issue in a preflight report."""
    advice: list[str] = []
    seen: set[str] = set()
    for key, item in (report_inputs or {}).items():
        profile = item.get("profile")
        for issue in item.get("issues") or []:
            if str(issue.get("severity") or "") != "block":
                continue
            for line in _issue_advice(
                issue,
                contract_name=contract_name,
                input_key=key,
                profile=profile,
            ):
                if line not in seen:
                    seen.add(line)
                    advice.append(line)
    return advice


def format_blocked_question(
    contract_name: str,
    report_inputs: dict[str, dict],
) -> str:
    """Build a blocked response with concrete remediation suggestions."""
    lines = [f"输入数据与技能 {contract_name} 的要求不匹配，无法自动修复："]
    for key, item in (report_inputs or {}).items():
        issues = list(item.get("issues") or [])
        # Surface blocking issues first, then adaptation/warning needs so no
        # detected data-quality defect is hidden behind a single blocker.
        ordered = sorted(
            issues,
            key=lambda i: {"block": 0, "adapt": 1, "warn": 2}.get(
                str(i.get("severity")), 3
            ),
        )
        for issue in ordered:
            sev = str(issue.get("severity") or "")
            prefix = "" if sev == "block" else f"[{sev}] "
            lines.append(
                f"- {prefix}{key}（{Path(str(item.get('path', ''))).name}）："
                f"{issue.get('message', '')}"
            )
    advice = remediation_advice(report_inputs, contract_name=contract_name)
    if advice:
        lines.append("处理建议：")
        lines.extend(f"{idx}. {text}" for idx, text in enumerate(advice, start=1))
    lines.append(
        "处理后请重新发送需求；如需自动预处理（筛选/转置/列名整理/格式转换），"
        "可直接说明希望保留的分组/样本或目标格式。"
    )
    return "\n".join(lines)


__all__ = [
    "format_blocked_question",
    "remediation_advice",
]
