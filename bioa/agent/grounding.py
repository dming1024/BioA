"""Deterministic grounding checks for assistant answers.

LLM answers may only restate facts present in the provided context
(project memory, artifact previews, discovered-file previews, recent
messages, pending proposal).  This module validates numeric count claims,
condition/group names and gene/annotation tokens against that context and
falls back to a deterministic/safe answer when fabrication is detected.
"""

from __future__ import annotations

import json
import re
from typing import Any

_COUNT_NOUNS = (
    r"基因|样本|通路|基因集|差异基因|上调基因|下调基因|上调|下调|分组|组别|显著|行|列|"
    r"samples?|genes?|pathways?|gene[- ]?sets?|features?|rows?|columns?|groups?|conditions?"
)
_COUNT_PATTERNS = [
    re.compile(
        rf"(?:共|总共|一共|合计|有|包含|含|发现|检测到|identified|found|total(?:ling)?|contains?)\s*"
        rf"(\d+(?:\.\d+)?)\s*(?:个|条|名|种|组)?\s*(?:{_COUNT_NOUNS})",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(\d+(?:\.\d+)?)\s*(?:个|条|名|组)\s*(?:{_COUNT_NOUNS})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:n_significant|n_tested|n_up|n_down|n_genes|n_samples|n_pathways|n_sets)\s*[:=]\s*(\d+)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:{_COUNT_NOUNS})\s*(?:为|是|=|:|共|有|达)?\s*(\d+(?:\.\d+)?)\s*(?:个|条|名|组|分)?(?![A-Za-z0-9_.])",
        re.IGNORECASE,
    ),
]
# Only explicit "X is/are/colon <names>" claims are group-name assertions.
# A bare keyword followed by ordinary prose ("分组表（列：...）", "分组均衡",
# "条件完全混杂（fully confounded）") must NOT be parsed as a group listing.
_CONDITION_CLAIM_RE = re.compile(
    r"(?:分组|组别)\s*(?:为|是(?!否)|包括|包含|:|：|=)\s*"
    r"([^。.;；\n!?！？（(]+?)(?=[，,]\s*(?:例如|比如|如|其中|最显著|including|e\.g\.)|[。.;；\n!?！？]|$)"
    r"|(?:条件)\s*(?:为|是(?!否)|:|：|=)\s*"
    r"([^。.;；\n!?！？（(]+?)(?=[，,]\s*(?:例如|比如|如|其中|最显著|including|e\.g\.)|[。.;；\n!?！？]|$)"
    r"|\b(?:groups?|conditions?|classes?)\b\s*(?:are|is|were|include|includes|:|=)\s*"
    r"([^.;\n!?()]+?)(?=[,]\s*(?:e\.g\.|including|such as)|[.;\n!?]|$)",
    re.IGNORECASE,
)
_SPLIT_TOKENS_RE = re.compile(r"[,，、/;；]+|\s+(?:and|和|与|跟|及)\s+|\s+")
_CONDITION_STOP = {
    "the", "a", "an", "of", "in", "to", "is", "are", "and", "or", "with",
    "组", "分组", "组别", "样本", "条件", "分布", "分别", "为", "是", "有", "共",
    "包括", "包含", "两组", "三组", "多组", "情况", "如下", "对照", "处理",
    "表", "列表", "信息", "字段", "列", "行", "结构", "设计", "均衡", "是否",
    "完全", "混杂", "质控", "分析", "结果", "比较", "取值", "类型", "文件",
    "数据", "内容", "摘要", "检查", "探索", "命名", "名称", "编号", "表头",
}
# Generic Chinese words that indicate an ordinary prose phrase, not a group name.
_CONDITION_GENERIC_RE = re.compile(
    r"^(?:表|情况|信息|分布|均衡|是否|否|有无|完全|部分|存在|没有|可以|需要|应该|"
    r"不能|无法|已经|尚未|由|含|带|按|根|以|从|对|在|将|把|并|且|或|的|了|吗|呢|吧)"
)
_ENTITY_RE = re.compile(r"(?<![A-Za-z0-9_:-])([A-Z][A-Z0-9-]{1,11})(?![A-Za-z0-9_:-])")
_ENTITY_ALLOW = {
    "DNA", "RNA", "RNA-SEQ", "MRNA", "GSEA", "GO", "PCA", "TCGA", "DEG", "FDR",
    "BH", "NES", "TPM", "FPKM", "CSV", "TSV", "GMT", "JSON", "HTML", "SVG", "PNG",
    "PDF", "KEGG", "MSIGDB", "GEO", "UP", "DOWN", "ALL", "FC", "LFC", "LOGFC",
    "PADJ", "PVALUE", "OS", "HR", "CI", "QC", "DE", "AND", "OR", "NOT", "ON", "IN",
    "ANOVA", "DESEQ2", "EDGER", "LIMMA", "TMM", "CPM", "LOG2CPM", "IF", "TO", "OF",
}
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _normalize_number(text: str) -> str:
    try:
        value = float(text)
        if value == int(value):
            return str(int(value))
        return (f"{value:.10f}").rstrip("0").rstrip(".")
    except ValueError:
        return text.strip()


def _context_subset(payload: Any) -> tuple[dict[str, Any], str, set[str], bool]:
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            data = {"raw_context": payload}
    elif isinstance(payload, dict):
        data = payload
    else:
        data = {"raw_context": str(payload)}
    if not isinstance(data, dict):
        data = {"raw_context": data}
    subset = {
        key: value
        for key, value in data.items()
        if key not in ("skills", "system")
    }
    text = json.dumps(subset, ensure_ascii=False, default=str)
    numbers = {_normalize_number(n) for n in _NUM_RE.findall(text)}
    has_preview = False
    for entry in subset.get("artifact_previews") or []:
        if isinstance(entry, dict) and not entry.get("preview_error"):
            if any(
                entry.get(k) not in (None, "", [], {})
                for k in ("preview", "rows", "columns", "preview_rows", "column_stats", "summary")
            ):
                has_preview = True
                break
    for entry in subset.get("discovered_files") or []:
        if isinstance(entry, dict) and any(
            entry.get(k) not in (None, "", [], {})
            for k in ("columns", "preview_rows", "preview", "column_stats")
        ):
            has_preview = True
            break
    if not has_preview:
        for key, value in (subset.get("project_memory") or {}).items() if isinstance(subset.get("project_memory"), dict) else []:
            if key.startswith(("summary:", "last_summary", "latest_artifact:")) and isinstance(value, dict) and value:
                has_preview = True
                break
    return subset, text.lower(), numbers, has_preview


def validate_grounded_answer(
    answer: str, payload: Any
) -> tuple[bool, list[str]]:
    """Return (is_grounded, violations) for ``answer`` against ``payload``."""
    if not answer or not answer.strip():
        return True, []
    subset, ctx_lower, known_numbers, has_preview = _context_subset(payload)
    violations: list[str] = []
    # 1) Explicit numeric count claims must exist in the provided context.
    claimed_numbers: set[str] = set()
    for pattern in _COUNT_PATTERNS:
        for match in pattern.finditer(answer):
            claimed_numbers.add(_normalize_number(match.group(1)))
    for claim in sorted(claimed_numbers):
        if claim not in known_numbers:
            violations.append(f"numeric_claim_not_grounded:{claim}")
    # 2) Condition/group names must appear in the provided context.
    for match in _CONDITION_CLAIM_RE.finditer(answer):
        fragment = next((g for g in match.groups() if g is not None), "")
        for token in _SPLIT_TOKENS_RE.split(fragment):
            token = token.strip(" \t\"'“”‘’()（）[]【】:：")
            if not token or token.lower() in _CONDITION_STOP:
                continue
            if len(token) < 2 or len(token) > 40:
                continue
            if re.fullmatch(r"[\d.]+", token):
                continue
            if _CONDITION_GENERIC_RE.search(token):
                continue
            if token.lower() not in ctx_lower:
                # Tokens that are only punctuation/particles are ignored.
                if re.search(r"[A-Za-z0-9一-鿿]", token):
                    violations.append(f"condition_not_grounded:{token}")
    # 3) Gene/annotation-like uppercase tokens must appear in a real preview
    #    when previews are part of the provided context.
    if has_preview:
        for match in _ENTITY_RE.finditer(answer):
            token = match.group(1)
            if token in _ENTITY_ALLOW or token.lower() in _ENTITY_ALLOW:
                continue
            if token.lower() not in ctx_lower:
                violations.append(f"entity_not_grounded:{token}")
    # De-duplicate preserving order.
    violations = list(dict.fromkeys(violations))
    return (not violations), violations


_SAFE_FALLBACK = (
    "根据当前提供的文件与结果预览，无法验证该回答中的部分数值、分组或基因注释信息。"
    "请直接查看提供的预览或结果产物以获取确切内容；我不会编造未在预览中出现的数字或注释。"
)


def sanitize_answer(
    answer: str,
    payload: Any,
    *,
    content: str | None = None,
    memory: dict[str, Any] | None = None,
    project_name: str = "项目",
) -> tuple[str, bool, list[str]]:
    """Validate an answer; replace fabricated content with a grounded fallback.

    Returns ``(answer, was_grounded, violations)``.
    """
    ok, violations = validate_grounded_answer(answer, payload)
    if ok:
        return answer, True, []
    try:
        from bioa.agent.interpret import deterministic_answer

        fallback = deterministic_answer(content or "", memory or {}, project_name=project_name)
    except Exception:
        fallback = ""
    if fallback and validate_grounded_answer(fallback, payload)[0]:
        return fallback, False, violations
    return _SAFE_FALLBACK, False, violations
