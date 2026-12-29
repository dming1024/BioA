"""Deterministic rules for project-level intent, skill routing and extraction.

Used when no LLM is configured and as the safe fallback whenever an LLM call
fails or returns malformed JSON. Every extracted value is validated against
the selected skill contract before it is returned.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.agent.extract import FieldPatch
from bioa.agent.interview import is_affirmative
from bioa.agent.style import has_style_cue, parse_style_text
from bioa.data.column_mapping import parse_column_mapping_text
from bioa.execution.discovery import find_mentioned_file
from bioa.execution.r_packages import detect_r_package_request
from bioa.skills.contract import SkillContract, SkillContractError, check_param_value
from bioa.skills.inline_inputs import (
    find_inline_capability_request,
    parse_inline_input,
    tokens_look_structured,
)
from bioa.skills.registry import SkillRegistry

SKILL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "enrichment_analysis": (
        "富集", "enrichment", "enrich", "pathway", "通路", "基因集", "gmt", "go分析", "ora",
    ),
    "visualize_de": (
        "可视化", "画图", "画个图", "绘图", "plot", "visualize", "visualise",
        "条形图", "top基因", "top 基因", "排名图", "画一下", "展示",
    ),
    "explore_data": (
        "质控", "qc", "探索", "概览", "overview", "pca", "数据质量", "检查数据",
        "explore", "数据分布",
    ),
    "differential_expression": (
        "差异", "differential", "edger", "deseq2", "limma", "deg", "表达差异",
        "比较", "对比", "compare", "contrast", "fold change",
    ),
    "geo_series_matrix_extract": (
        "series_matrix", "series matrix", "geo数据", "geo 数据", "解析geo",
        "拆分", "拆表", "提取表达矩阵",
    ),
}

_GSE_ACCESSION_RE = re.compile(r"(?i)(?<![A-Za-z0-9])GSE\s*([0-9]+)(?![0-9])")
_TCGA_PROJECT_RE = re.compile(r"(?i)(?<![A-Za-z0-9])TCGA-[A-Za-z0-9]+")
_DOWNLOAD_REQUEST_RE = re.compile(
    r"(?:下载(?!的|了)|拉取|抓取|获取|download(?!ed)|fetch(?!ed))",
    re.IGNORECASE,
)
_EXTRACT_INTENT_RE = re.compile(
    r"(?:拆分|解析|拆表|提取表达|split|extract|preprocess)", re.IGNORECASE
)

def extract_inline_gene_list(content: str | None) -> list[str] | None:
    """Backward-compatible wrapper around the generic identifier-list parser."""
    return parse_inline_input("gene_list", content, None)


def looks_like_gene_symbols(tokens: list[str]) -> bool:
    """Backward-compatible alias for structured identifier-token detection."""
    return tokens_look_structured(tokens)


def _has_download_request(text: str) -> bool:
    return bool(_DOWNLOAD_REQUEST_RE.search(text or ""))


_QUESTION_MARKERS = (
    "为什么", "是什么", "什么", "怎么读", "怎么解释", "解读", "解释", "有哪些",
    "哪些", "多少", "几个", "在哪里", "在哪", "是否", "有没有", "总结", "概括",
    "查看", "看看", "看下", "看一下", "预览", "打开", "读取",
    "?", "？", "explain", "interpret", "what ", "why ", "how many", "which ",
    "show me the summary", "summarize", "summarise",
)
_RUN_VERBS = (
    "做", "跑", "运行", "分析", "重新", "再跑", "再跑一次", "生成", "画", "绘制",
    "计算", "执行", "开始", "换成", "改成", "改为", "重跑", "run", "perform",
    "redo", "rerun", "plot", "visualize", "calculate", "enrich", "explore",
    "compare", "use ",
)
_MODIFY_MARKERS = (
    "改成", "改为", "换成", "换用", "重跑", "重新跑", "再跑", "调整", "修改",
    "change", "rerun", "switch", "use ", "set ", "改为使用", "用limma", "用 limma",
    "用edger", "用 edger", "用deseq2", "用 deseq2",
)
_CONTRAST_RE = re.compile(
    r"(?<![A-Za-z0-9_.+/-])([A-Za-z][A-Za-z0-9_.+/-]*)"
    r"\s*(?:_vs_|vs\.?|versus)\s*([A-Za-z][A-Za-z0-9_.+/-]*)",
    re.IGNORECASE,
)
_CN_CONTRAST_RE = re.compile(
    r"(?:比较|对比)\s*(.+?)\s*(?:和|与|跟)\s*"
    r"(.+?)(?=\s*(?:做|进行|用|跑|重新|再跑|生成|计算|执行|分析|的|，|。|；|;|$))"
)
_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.])/(?:[^\s,;'\"()，。、；：！？\u4e00-\u9fff]+)")
_REL_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])([A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:csv|tsv|txt|gmt)(?:\.gz)?)"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_METHODS = ("edger", "deseq2", "limma")
_EXPRESSION_TYPES = ("counts", "tpm", "fpkm", "logcpm")
_NUMERIC_PATTERNS: dict[str, list[str]] = {
    "padj_cutoff": [
        r"(?:padj|fdr|q[-_ ]?value|校正\s*p\s*值?|校正后\s*p)[^0-9]{0,16}?(?:<|<=|=|＜|小于|低于|的)?\s*(0?\.\d+)",
        r"(?:padj|fdr)\s*(?:cutoff|阈值)\s*(?:=|为|改成|改为|设为)?\s*(0?\.\d+)",
    ],
    "lfc_cutoff": [
        r"(?:logfc|lfc|log2\s*fold|倍数)[^0-9]{0,16}?(?:>|>=|=|大于|超过|的)?\s*(\d+(?:\.\d+)?)",
        r"(?:lfc)\s*(?:cutoff|阈值)\s*(?:=|为|改成|改为|设为)?\s*(\d+(?:\.\d+)?)",
    ],
    "min_count": [
        r"(?:min_count|最小计数|最低计数)\s*(?:=|为|改成|改为|设为)?\s*(\d+)",
    ],
    "top_n": [
        r"(?:top[\s_-]*n|top|前)\s*(?:=|为|改成|改为|设为)?\s*(\d+)",
    ],
    "top_variable_genes": [
        r"(?:top_variable_genes|高变基因数|最高变基因数|可变基因数)\s*(?:=|为|改成|改为|设为)?\s*(\d+)",
    ],
    "n_clusters": [
        r"(?:n_clusters|聚成|分为|聚类数|簇数)\s*(?:=|为|改成|改为|设为)?\s*(\d+)",
    ],
    "min_gene_set_size": [
        r"(?:min_gene_set_size|最小基因集)\s*(?:=|为|改成|改为|设为)?\s*(\d+)",
    ],
    "max_gene_set_size": [
        r"(?:max_gene_set_size|最大基因集)\s*(?:=|为|改成|改为|设为)?\s*(\d+)",
    ],
    "max_file_mb": [
        r"(?:max_file_mb|单文件上限|文件大小上限|最大文件|下载上限)\s*(?:=|为|改成|改为|设为)?\s*(\d+(?:\.\d+)?)",
    ],
    "max_files": [
        r"(?:max_files|文件数上限|样本数上限)\s*(?:=|为|改成|改为|设为)?\s*(\d+)",
        r"最多(?:下载)?\s*(\d+)\s*个(?:文件|样本)",
    ],
    "max_total_mb": [
        r"(?:max_total_mb|总大小上限|总下载上限|总文件大小上限)\s*(?:=|为|改成|改为|设为)?\s*(\d+(?:\.\d+)?)",
    ],
}


@dataclass
class ProjectExtraction:
    intent: str = "unclear"
    skill: str | None = None
    inputs: list[FieldPatch] = field(default_factory=list)
    params: list[FieldPatch] = field(default_factory=list)
    answer: str | None = None
    degraded: bool = True
    note: str | None = None
    llm_intent: bool = False
    install_packages: list[str] = field(default_factory=list)
    additional: list["ProjectExtraction"] = field(default_factory=list)


def strip_fence(text: str) -> str:
    stripped = (text or "").strip()
    if stripped.startswith("```"):
        newline = stripped.find("\n")
        if newline != -1:
            stripped = stripped[newline + 1:]
        if stripped.rstrip().endswith("```"):
            stripped = stripped.rstrip()[:-3]
    return stripped.strip()


def _contains_any(text_lower: str, needles: tuple[str, ...]) -> bool:
    return any(n in text_lower for n in needles)


_SKILL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.])/(?:[^\s,;'\"()，。、；：！？\u4e00-\u9fff]+)"
    r"|(?<![A-Za-z0-9_/])[A-Za-z0-9_][A-Za-z0-9_./-]*"
    r"\.(?:csv|tsv|txt|gmt|xlsx|rds|h5ad)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _trigger_matches(keyword: str, text: str) -> bool:
    """Match a trigger without false positives inside paths/identifiers.

    Pure ASCII triggers (e.g. ora, gsea, qc) require identifier boundaries;
    Chinese triggers stay substring matches.
    """
    kw = keyword.lower().strip()
    if not kw:
        return False
    if kw.isascii() and re.search(r"[a-z]", kw):
        pattern = rf"(?<![a-z0-9_]){re.escape(kw)}(?![a-z0-9_])"
        return re.search(pattern, text) is not None
    return kw in text


def _mask_contrast_spans(text: str) -> str:
    """Blank out explicit contrast specifications (e.g. ``MSI vs MSS``).

    Group labels in a contrast can collide with another skill's trigger (for
    example ``MSI`` triggering ``msi_score_calculation``). Skill-keyword
    detection should ignore those labels; if no other trigger matches, the
    contrast itself selects differential expression.
    """
    masked = text
    for pattern in (_CONTRAST_RE, _CN_CONTRAST_RE):
        masked = pattern.sub(" ", masked)
    return masked


def detect_skill(content: str | None, registry: SkillRegistry) -> str | None:
    # Ignore file paths / filenames when detecting skill keywords so a path
    # like "/data/rda_ora_test/de_result.csv" does not trigger "ora".
    raw = _SKILL_PATH_RE.sub(" ", (content or ""))
    text = raw.lower()
    # An explicit skill name (e.g. "wgcna_coexpression") is authoritative even
    # when no trigger keyword matches the identifier as a whole word.
    for skill_name in sorted(registry.names(), key=len, reverse=True):
        if re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(skill_name)}(?![A-Za-z0-9_])",
            raw,
            re.IGNORECASE,
        ):
            return skill_name
    trigger_text = _mask_contrast_spans(text)
    dl_match = _DOWNLOAD_REQUEST_RE.search(text)
    ex_match = _EXTRACT_INTENT_RE.search(text)
    if "geo_download" in registry:
        geo_ref = bool(_GSE_ACCESSION_RE.search(raw)) or "geo" in text or "gse" in text
        if geo_ref and dl_match is not None and (
            ex_match is None or dl_match.start() < ex_match.start()
        ):
            return "geo_download"
    if "tcga_download" in registry:
        tcga_ref = bool(_TCGA_PROJECT_RE.search(raw)) or "tcga" in text
        if tcga_ref and dl_match is not None and (
            ex_match is None or dl_match.start() < ex_match.start()
        ):
            return "tcga_download"
    inline_matches = find_inline_capability_request(raw, registry)
    if inline_matches:
        return inline_matches[0][0]
    preferred = list(SKILL_KEYWORDS)
    ordered = [name for name in preferred if name in registry]
    ordered += [name for name in registry.names() if name not in ordered]
    best: tuple[int, int, str] | None = None
    for order_idx, skill_name in enumerate(ordered):
        contract = registry.get(skill_name)
        keywords = contract.triggers or SKILL_KEYWORDS.get(skill_name, ())
        hit_len = max(
            (len(k) for k in keywords if k and _trigger_matches(k, trigger_text)),
            default=0,
        )
        if hit_len <= 0:
            continue
        # Prefer the most specific (longest) trigger; ties keep historical order.
        candidate = (hit_len, -order_idx, skill_name)
        if best is None or candidate > best:
            best = candidate
    if best is not None:
        return best[2]
    # Word-boundary check for English "de".
    if "differential_expression" in registry and re.search(
        r"(?<![a-z0-9_])de(?![a-z0-9_])", trigger_text
    ):
        return "differential_expression"
    # An explicit contrast specification (e.g. "MSI vs MSS/EMT") implies DE.
    if "differential_expression" in registry and (
        _CONTRAST_RE.search(text) or _CN_CONTRAST_RE.search(text)
    ):
        return "differential_expression"
    return None


def has_question_marker(content: str | None) -> bool:
    text = (content or "").lower()
    return _contains_any(text, _QUESTION_MARKERS)


_RUN_VERB_NOUN_RE = re.compile(r"分析(?:结果|报告|表|里|中|情况|摘要|的)")


def has_run_verb(content: str | None) -> bool:
    text = _RUN_VERB_NOUN_RE.sub(" ", (content or "").lower())
    return _contains_any(text, _RUN_VERBS)


def has_modify_marker(content: str | None) -> bool:
    text = (content or "").lower()
    return _contains_any(text, _MODIFY_MARKERS)


_INSPECT_CUES = (
    "查看", "看看", "看下", "看一下", "看一看", "打开", "预览", "显示", "读取",
    "读出", "列出", "前几行", "头几行", "表头", "列名", "长什么样", "什么内容",
    "内容是什么", "inspect", "preview", "view ", "show me", "display", "head ",
    "first rows", "look at",
)
_FILE_QUERY_CUES = (
    "有哪些", "哪些", "多少", "几个", "什么", "分布", "列名", "表头", "行数",
    "列数", "样本数", "分组", "内容", "结构", "是否", "有没有", "包含", "长什么样",
    "how many", "columns", "rows", "groups", "samples",
)


def requests_file_inspection(content: str | None, *, has_target: bool = False) -> bool:
    """True when the user asks to view/inspect a file rather than run analysis.

    Any run/modify verb disqualifies the request so messages like
    ``查看 counts.csv 后做差异分析`` still plan an analysis skill.
    """
    text = (content or "").strip().lower()
    if not text:
        return False
    if has_run_verb(content) or has_modify_marker(content):
        return False
    cues = _INSPECT_CUES + (_FILE_QUERY_CUES if has_target else ())
    return any(cue in text for cue in cues)


_INFO_QUESTION_CUES = (
    "?", "？", "是什么", "什么", "哪些", "有哪些", "哪个", "哪条", "哪几条",
    "多少", "几个", "几条", "最显著", "前5", "前 5", "前几", "前 5 条",
    "有没有", "是否", "怎么样", "如何", "为什么", "排名前", "是谁",
    "包含哪些", "里面有什么", "是什么？",
)
_INFO_ACTION_CUES = (
    "帮我做", "做一下", "做一次", "做这个", "做差异", "做富集", "做gsea",
    "做聚类", "做质控", "帮我跑", "跑一下", "运行", "重新跑", "重跑", "再跑",
    "生成", "画图", "画一个", "画个", "帮我画", "给我画", "绘制", "执行",
    "计算一下", "开始分析", "分析一下", "帮我分析", "改成", "改为", "换成",
    "换用", "修改", "调整", "只做", "只保留", "导出", "保存", "重新分析",
)


def is_informational_question(
    content: str | None, registry: SkillRegistry | None = None
) -> bool:
    """True for pure questions about existing results/data.

    Distinguishes ``富集分析最显著的前5条通路是什么？`` (question) from
    ``帮我做一下富集分析`` (run request) even though both contain ``分析``.
    Requests that match a contract-declared inline input capability are
    analysis intents, not informational questions.
    """
    text = (content or "").strip().lower()
    if not text:
        return False
    if registry is not None and find_inline_capability_request(content, registry):
        return False
    if not any(cue in text for cue in _INFO_QUESTION_CUES):
        return False
    if any(cue in text for cue in _INFO_ACTION_CUES):
        return False
    if has_modify_marker(content):
        return False
    return True


def classify_intent(
    content: str | None,
    *,
    registry: SkillRegistry,
    pending: dict[str, Any] | None,
    last_skill: str | None,
) -> tuple[str, str | None]:
    text = content or ""
    requested = detect_skill(text, registry)
    if requested is not None and requested in registry:
        inline_matches = find_inline_capability_request(text, registry)
        if any(match[0] == requested for match in inline_matches):
            return "run_analysis", requested
    howto = any(cue in text.lower() for cue in ("怎么", "如何", "怎样", "how to"))
    if (
        requested in ("geo_download", "tcga_download")
        and not howto
        and _has_download_request(text)
    ):
        return "run_analysis", requested
    if is_informational_question(text, registry=registry):
        return "question", pending["skill"] if pending else None
    question = has_question_marker(text)
    run_verb = has_run_verb(text)
    modify = has_modify_marker(text)

    style_request = has_style_cue(text)
    if question and not run_verb and not modify and not style_request:
        return "question", pending["skill"] if pending else None
    if requested is not None:
        if (modify or style_request) and last_skill and last_skill == requested:
            return "modify_analysis", requested
        if pending and pending.get("skill") == requested and (modify or style_request):
            return "modify_analysis", requested
        return "run_analysis", requested
    if style_request and (pending or last_skill):
        skill = pending["skill"] if pending else last_skill
        if skill in registry and "style" in registry.get(skill).params:
            return "modify_analysis", skill
    if (
        parse_column_mapping_text(text) is not None
        and (pending or last_skill)
    ):
        skill = pending["skill"] if pending else last_skill
        if skill in registry:
            return "modify_analysis", skill
    if modify and (pending or last_skill):
        skill = pending["skill"] if pending else last_skill
        return "modify_analysis", skill
    if pending:
        return "modify_analysis", pending["skill"]
    if question:
        return "question", None
    return "unclear", None


def _match_input_key(
    contract: SkillContract, path: Path, role_hint: str | None = None
) -> str | None:
    name = path.name.lower()
    if role_hint and role_hint in contract.inputs:
        return role_hint
    if path.suffix.lower() == ".gmt" and "gene_sets" in contract.inputs:
        return "gene_sets"
    hints = {
        "group": ("group", "sample", "design", "meta", "pheno"),
        "counts": ("count", "expr", "matrix", "tpm", "fpkm", "cpm"),
        "de_result": ("de_result", "diff", "deg", "_de", "result"),
        "gene_list": (
            "gene_list", "genelist", "gene-list", "gene_names", "gene_symbols",
            "genes", "symbols", "基因列表", "基因名单",
        ),
        "gene_sets": ("pathway", "geneset", "gene_set", "hallmark", "go"),
        "series_matrix": ("series_matrix", "series", "gse", "geo"),
        "annotation": ("annotation", "subtype", "group", "sample", "meta", "pheno"),
    }
    for key in contract.inputs:
        if key not in hints:
            continue
        for hint in hints[key]:
            if hint in name:
                return key
    for key in contract.inputs:
        if key.lower() in name:
            return key
    stem = path.stem.lower()
    if "gene_list" in contract.inputs and stem in ("gene", "genes", "genelist", "gene_list"):
        return "gene_list"
    return None


def ordered_contrast_from_text(content: str | None) -> tuple[str, str] | None:
    """Return ``(A_vs_B, evidence)`` preserving the order stated by the user.

    English ``A vs B`` / ``A versus B`` and Chinese ``比较 A 和 B`` forms are
    supported.  This is the deterministic source of truth for contrast
    direction; an LLM-extracted contrast with the same two labels in the
    reversed order must be corrected rather than trusted.
    """
    text = content or ""
    match = _CONTRAST_RE.search(text)
    if match:
        left = match.group(1).strip()
        right = match.group(2).rstrip(".").strip()
        if left and right:
            return f"{left}_vs_{right}", match.group(0)
    cn_match = _CN_CONTRAST_RE.search(text)
    if cn_match:
        left = cn_match.group(1).strip().rstrip("，。；;,. ")
        right = cn_match.group(2).strip().rstrip("，。；;,. ")
        if left and right:
            return f"{left}_vs_{right}", cn_match.group(0)
    return None


def _add_param(
    contract: SkillContract,
    patches: dict[str, FieldPatch],
    notes: list[str],
    key: str,
    value: Any,
    evidence: str,
) -> None:
    spec = contract.params.get(key)
    if spec is None:
        return
    try:
        check_param_value(spec, value)
    except SkillContractError:
        notes.append(f"ignored {key} candidate {value!r}")
        return
    if key in patches:
        return
    patches[key] = FieldPatch(key, value, "user_confirmed", "rule", evidence)


def rule_extract_project(
    content: str | None,
    contract: SkillContract,
    files: list[dict[str, Any]] | None = None,
) -> tuple[list[FieldPatch], list[FieldPatch], list[str]]:
    text = content or ""
    files = files or []
    notes: list[str] = []
    inputs: dict[str, FieldPatch] = {}
    params: dict[str, FieldPatch] = {}

    # --- inputs from absolute paths -------------------------------------
    for raw in _ABS_PATH_RE.findall(text):
        raw = raw.rstrip(".,;:)]}")
        path = Path(raw)
        if path.is_dir():
            for key, spec in contract.inputs.items():
                if key in inputs:
                    continue
                if spec.kind in ("directory", "path"):
                    inputs[key] = FieldPatch(
                        key, str(path.resolve()), "user_confirmed", "rule", raw
                    )
                    break
            continue
        lower_name = path.name.lower()
        if not (
            path.suffix.lower() in {".csv", ".tsv", ".txt", ".gmt"}
            or lower_name.endswith((".csv.gz", ".tsv.gz", ".txt.gz", ".gmt.gz"))
        ):
            continue
        if not path.is_file():
            continue
        found = find_mentioned_file(files, raw)
        role = found["role"] if found else None
        key = _match_input_key(contract, path, role)
        if key is not None and key not in inputs:
            inputs[key] = FieldPatch(
                key, str(path.resolve()), "user_confirmed", "rule", raw
            )

    # --- inputs from filenames mentioned in the project files -----------
    for token in _REL_FILE_RE.findall(text):
        if token.startswith("/"):
            continue
        found = find_mentioned_file(files, token)
        if found is None:
            continue
        path = Path(found["path"])
        key = _match_input_key(contract, path, found.get("role"))
        if key is not None and key not in inputs:
            inputs[key] = FieldPatch(
                key, str(path.resolve()), "user_confirmed", "rule", found["rel_path"]
            )

    # --- contrast(s) -----------------------------------------------------
    if "contrast" in contract.params or "contrasts" in contract.params:
        found_contrasts: list[tuple[str, str]] = []
        for m in _CONTRAST_RE.finditer(text):
            found_contrasts.append((f"{m.group(1)}_vs_{m.group(2).rstrip('.')}", m.group(0)))
        if not found_contrasts:
            for m in _CN_CONTRAST_RE.finditer(text):
                left = m.group(1).strip()
                right = m.group(2).strip()
                found_contrasts.append((f"{left}_vs_{right}", m.group(0)))
        if found_contrasts:
            first_value, first_evidence = found_contrasts[0]
            if "contrast" in contract.params:
                _add_param(contract, params, notes, "contrast", first_value, first_evidence)
            if "contrasts" in contract.params:
                values = []
                seen_c = set()
                for value, _ev in found_contrasts:
                    key_c = value.strip().lower()
                    if key_c not in seen_c:
                        values.append(value)
                        seen_c.add(key_c)
                if len(values) > 1:
                    _add_param(contract, params, notes, "contrasts", values, first_evidence)

    lowered = text.lower()
    if "method" in contract.params:
        for method in _METHODS:
            if re.search(rf"(?<![A-Za-z0-9_]){method}(?![A-Za-z0-9_])", lowered):
                _add_param(contract, params, notes, "method", method, method)
                break
    if "expression_type" in contract.params:
        default = contract.params["expression_type"].default
        for etype in _EXPRESSION_TYPES:
            if etype == default:
                continue
            if re.search(rf"(?<![A-Za-z0-9_]){etype}(?![A-Za-z0-9_])", lowered):
                _add_param(contract, params, notes, "expression_type", etype, etype)
                break
    if "expression_source" in contract.params:
        m = re.search(
            r"expression_source\s*(?:=|为|是|：|:)\s*(counts|series_matrix)",
            lowered,
        )
        if m:
            _add_param(contract, params, notes, "expression_source", m.group(1), m.group(0))
        elif re.search(
            r"(?:用|使用|改用|基于|采用).{0,16}(?:补充|suppl|supplementary).{0,16}"
            r"(?:counts|表达矩阵|矩阵)",
            lowered,
        ):
            _add_param(contract, params, notes, "expression_source", "counts", "supplementary counts")
    if "sample_id_source" in contract.params:
        m = re.search(
            r"sample_id_source\s*(?:=|为|是|：|:)\s*(auto|title|gsm)", lowered
        )
        if m:
            _add_param(contract, params, notes, "sample_id_source", m.group(1), m.group(0))
        elif re.search(r"(?:用|按|以|使用)\s*(?:gsm|geo\s*accession).{0,8}(?:对齐|匹配|对应)", lowered):
            _add_param(contract, params, notes, "sample_id_source", "gsm", "gsm alignment")
        elif re.search(r"(?:用|按|以|使用)\s*(?:title|样本名|标题).{0,8}(?:对齐|匹配|对应)", lowered):
            _add_param(contract, params, notes, "sample_id_source", "title", "title alignment")
    if "duplicate_gene_policy" in contract.params:
        m = re.search(
            r"duplicate_gene_policy\s*(?:=|为|是|：|:)\s*(sum|mean|error|first)", lowered
        )
        if m:
            _add_param(contract, params, notes, "duplicate_gene_policy", m.group(1), m.group(0))
    if "source_type" in contract.params:
        if re.search(r"(目录|文件夹|directory|folder)", lowered):
            _add_param(contract, params, notes, "source_type", "directory", "directory")
        elif re.search(r"(单文件|矩阵文件|矩阵|matrix)", lowered):
            _add_param(contract, params, notes, "source_type", "matrix", "matrix")
    if "group_from" in contract.params:
        m = re.search(
            r"group_from\s*(?:=|为|是|：|:)\s*(auto|metadata|barcode|filename|directory|none)",
            lowered,
        )
        if m:
            _add_param(contract, params, notes, "group_from", m.group(1), m.group(0))
        elif re.search(r"(按|从|用).{0,6}(文件名|filename|文件名前缀)", lowered):
            _add_param(contract, params, notes, "group_from", "filename", "filename")
        elif re.search(r"(按|从|用).{0,6}(目录|文件夹|directory)", lowered):
            _add_param(contract, params, notes, "group_from", "directory", "directory")
        elif re.search(r"(按|从|用).{0,8}(tcga|条码|barcode)", lowered):
            _add_param(contract, params, notes, "group_from", "barcode", "barcode")
        elif re.search(r"(按|从|用).{0,6}(metadata|元数据|临床表|sample.?sheet)", lowered):
            _add_param(contract, params, notes, "group_from", "metadata", "metadata")
    for key_name in ("value_column", "gene_column", "sample_column", "group_regex", "sample_id_pattern"):
        if key_name in contract.params:
            m = re.search(
                rf"(?:{key_name}|{key_name.replace('_', ' ')})\s*(?:=|为|是|：|:)\s*([A-Za-z0-9_.*+?()\[\]|-]+)",
                text,
                re.IGNORECASE,
            )
            if m:
                _add_param(contract, params, notes, key_name, m.group(1), m.group(0))
    if "fill_missing" in contract.params:
        for value in ("zero", "intersection", "error"):
            if re.search(rf"(?<![a-z0-9_]){value}(?![a-z0-9_])", lowered):
                _add_param(contract, params, notes, "fill_missing", value, value)
                break
    if "header" in contract.params:
        m = re.search(r"header\s*(?:=|为|是|：|:)\s*(auto|yes|no|true|false)", lowered)
        if m:
            value = {"true": "yes", "false": "no"}.get(m.group(1), m.group(1))
            _add_param(contract, params, notes, "header", value, m.group(0))

    if "inference_type" in contract.params:
        for itype in ("confirmatory", "exploratory"):
            if re.search(rf"(?<![A-Za-z0-9_]){itype}(?![A-Za-z0-9_])", lowered):
                _add_param(contract, params, notes, "inference_type", itype, itype)
                break
    if "direction" in contract.params:
        if re.search(r"(上下调|双向|全部|所有|(?<![A-Za-z0-9_])all(?![A-Za-z0-9_])|both)", lowered):
            _add_param(contract, params, notes, "direction", "all", "all")
        elif re.search(r"(上调|up[- ]?regulated|(?<![A-Za-z0-9_])up(?![A-Za-z0-9_])|只.*上调)", lowered):
            _add_param(contract, params, notes, "direction", "up", "up")
        elif re.search(r"(下调|down[- ]?regulated|(?<![A-Za-z0-9_])down(?![A-Za-z0-9_])|只.*下调)", lowered):
            _add_param(contract, params, notes, "direction", "down", "down")

    if "gene_set_collection" in contract.params:
        collection = None
        if re.search(r"(go[-_ ]?cc|细胞组分|cellular component)", lowered):
            collection = "go_cc"
        elif re.search(r"(go[-_ ]?mf|分子功能|molecular function)", lowered):
            collection = "go_mf"
        elif re.search(r"(go[-_ ]?bp|生物学过程|biological process|go富集|go分析|go enrichment|(?<![a-z0-9])go(?![a-z0-9]))", lowered):
            collection = "go_bp"
        elif re.search(r"(演示|demo)", lowered):
            collection = "demo"
        if collection:
            _add_param(contract, params, notes, "gene_set_collection", collection, collection)

    if "group_field" in contract.params:
        for pattern in (
            r"(?:group_field|分组字段)\s*(?:=|为|是|用|：|:)?\s*([A-Za-z][A-Za-z0-9_. -]*)",
            r"(?:按|用|以)\s*(?:.{0,40}?的)?\s*([A-Za-z][A-Za-z0-9_. -]*?)\s*(?:字段|分组|组)",
        ):
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                field = m.group(1).strip()
                _add_param(contract, params, notes, "group_field", field, m.group(0))
                break

    # --- TCGA download params --------------------------------------------
    if "project" in contract.params:
        m = _TCGA_PROJECT_RE.search(text)
        if m:
            _add_param(
                contract, params, notes, "project",
                m.group(0).upper(), m.group(0),
            )
    if "workflow" in contract.params:
        if re.search(r"fpkm[- _]?uq|fpkm.?uq|uq\s*fpkm", lowered):
            _add_param(contract, params, notes, "workflow", "HTSeq - FPKM-UQ", "fpkm-uq")
        elif re.search(r"htseq.{0,12}fpkm|fpkm", lowered):
            _add_param(contract, params, notes, "workflow", "HTSeq - FPKM", "fpkm")
        elif re.search(r"htseq.{0,12}count|htseq", lowered):
            _add_param(contract, params, notes, "workflow", "HTSeq - Counts", "htseq counts")
        elif re.search(r"star.{0,12}count|star\b", lowered):
            _add_param(contract, params, notes, "workflow", "STAR - Counts", "star counts")
    if "sample_types" in contract.params:
        m = re.search(
            r"sample_types?\s*(?:=|为|是|：|:)\s*([^，。；;]+)",
            text, re.IGNORECASE,
        )
        if m:
            raw_types = m.group(1).strip().rstrip("，。；;")
            _add_param(contract, params, notes, "sample_types", raw_types, m.group(0))
        else:
            # Match bare "tumor" / "normal" tokens too (e.g. "包括tumor和normal"),
            # not only the full GDC phrase "Solid Tissue Normal".  Word
            # boundaries avoid false positives such as "normalize".
            wants_normal = bool(re.search(
                r"(solid tissue normal|正常样本|正常组织|癌旁|normal sample|only normal|"
                r"只要正常|(?<![a-z0-9])normal(?![a-z0-9]))",
                lowered,
            ))
            wants_tumor = bool(re.search(
                r"(primary tumor|肿瘤样本|肿瘤组织|癌组织|tumor sample|only tumor|"
                r"只要肿瘤|(?<![a-z0-9])tumou?r(?![a-z0-9]))",
                lowered,
            ))
            if wants_normal and wants_tumor:
                _add_param(
                    contract, params, notes, "sample_types",
                    "Primary Tumor,Solid Tissue Normal", "tumor+normal",
                )
            elif wants_normal:
                _add_param(contract, params, notes, "sample_types",
                           "Solid Tissue Normal", "normal")
            elif wants_tumor:
                _add_param(contract, params, notes, "sample_types",
                           "Primary Tumor", "tumor")

    # --- GEO download params --------------------------------------------
    if "accession" in contract.params:
        acc_match = _GSE_ACCESSION_RE.search(text)
        if acc_match:
            _add_param(
                contract, params, notes, "accession",
                f"GSE{acc_match.group(1)}", acc_match.group(0),
            )

    if "supplementary" in contract.params:
        if re.search(
            r"(不需要|不用|不要|无需|跳过|不下载|别下载).{0,8}(补充|suppl|附件|series)"
            r"|(仅|只)(要|下载|需|保留|取|看)?.{0,6}(series.?matrix|series_matrix|表达矩阵)"
            r"|series.?matrix\s*only|only\s+series.?matrix|no\s+suppl",
            lowered,
        ):
            _add_param(contract, params, notes, "supplementary", "none", "supplementary=none")
        elif re.search(r"(raw(?:\.tar)?|原始文件|原始数据|原始归档)", lowered):
            _add_param(contract, params, notes, "supplementary", "raw", "supplementary=raw")
        elif re.search(
            r"(全部补充|所有补充|包括\s*raw|含\s*raw|all\s+suppl|supplementary\s+all|include\s+raw)",
            lowered,
        ):
            _add_param(contract, params, notes, "supplementary", "all", "supplementary=all")
        elif re.search(r"(补充文件|补充数据|supplementary|suppl\b|附件)", lowered):
            _add_param(contract, params, notes, "supplementary", "processed", "supplementary=processed")

    if "supplementary_pattern" in contract.params:
        m = re.search(
            r"(?:supplementary_pattern|补充文件模式|文件模式|pattern)\s*(?:=|为|是|：|:)\s*([^\s，。；;]+)",
            text,
            re.IGNORECASE,
        )
        if m:
            _add_param(contract, params, notes, "supplementary_pattern", m.group(1), m.group(0))

    if "include_soft" in contract.params:
        if re.search(r"(不需要|不用|不要|不下载|跳过|排除|exclude).{0,6}soft", lowered) or re.search(
            r"soft.{0,4}(不需要|不用|不要|跳过|排除)", lowered
        ):
            _add_param(contract, params, notes, "include_soft", False, "include_soft=false")
        elif re.search(
            r"(下载|包含|需要|顺便|同时|include|with|and).{0,8}soft"
            r"|soft.{0,6}(元数据|metadata|family|文件)",
            lowered,
        ):
            _add_param(contract, params, notes, "include_soft", True, "include_soft=true")

    if "base_url" in contract.params:
        m = re.search(
            r"(?:base_url|镜像地址|下载源|数据源)\s*(?:=|为|是|：|:)\s*(https?://[^\s，。；;]+)",
            text,
            re.IGNORECASE,
        )
        if m:
            _add_param(contract, params, notes, "base_url", m.group(1).rstrip("/"), m.group(0))

    # --- visualization style / highlight refinement ----------------------
    style_patch, highlight_genes, highlight_clear = parse_style_text(text)
    if "style" in contract.params and style_patch:
        _add_param(contract, params, notes, "style", style_patch,
                   "style request in user message")
    if "highlight_genes" in contract.params:
        if highlight_clear:
            _add_param(contract, params, notes, "highlight_genes", "",
                       "clear highlight request")
        elif highlight_genes:
            _add_param(contract, params, notes, "highlight_genes",
                       ",".join(highlight_genes),
                       "highlight genes in user message")

    # --- visualization plot type / title ---------------------------------
    if "plot_type" in contract.params:
        if re.search(r"火山图|volcano", lowered):
            _add_param(contract, params, notes, "plot_type", "volcano",
                       "volcano plot request")
        elif re.search(r"条形图|bar\s*(?:chart|plot)?|top\s*基因图", lowered):
            _add_param(contract, params, notes, "plot_type", "bar",
                       "bar chart request")
    if "title" in contract.params:
        m = re.search(
            r"(?:标题|title)\s*(?:改成|改为|设为|设置为|用|是|为|:|：)?\s*"
            r"[“\"'《]?([^，。；;\n\"”'》]+)",
            text,
            re.IGNORECASE,
        )
        if m:
            title_val = m.group(1).strip().strip("“”\"'《》")
            if title_val:
                _add_param(contract, params, notes, "title", title_val,
                           m.group(0))

    # --- numeric params --------------------------------------------------
    for key, patterns in _NUMERIC_PATTERNS.items():
        if key not in contract.params or key in params:
            continue
        spec = contract.params[key]
        for pattern in patterns:
            m = re.search(pattern, lowered)
            if not m:
                continue
            raw_val = m.group(1)
            try:
                value: Any = int(raw_val) if spec.type == "integer" else float(raw_val)
            except ValueError:
                continue
            _add_param(contract, params, notes, key, value, m.group(0))
            break

    if (
        contract.name == "visualize_de"
        and "top_n" in contract.params
        and "top_n" not in params
        and re.search(
            r"标签(?:少一点|少一些|少|减少)|少一点标签|减少标签|fewer\s+labels|less\s+labels",
            lowered,
        )
    ):
        _add_param(contract, params, notes, "top_n", 10,
                   "fewer labels request")

    return list(inputs.values()), list(params.values()), notes


def rule_project_extraction(
    content: str | None,
    *,
    registry: SkillRegistry,
    pending: dict[str, Any] | None,
    last_skill: str | None,
    files: list[dict[str, Any]] | None,
    explicit_skill: str | None = None,
) -> ProjectExtraction:
    if explicit_skill is None:
        requested_packages = detect_r_package_request(content)
        if requested_packages is not None:
            return ProjectExtraction(
                intent="install_r_package",
                skill=None,
                install_packages=requested_packages,
                note="deterministic R package install request",
            )
    intent, skill = classify_intent(
        content, registry=registry, pending=pending, last_skill=last_skill
    )
    if explicit_skill and explicit_skill in registry:
        skill = explicit_skill
        intent = "run_analysis" if not pending else "modify_analysis"

    notes: list[str] = []
    if intent == "question" and explicit_skill is None and not pending:
        return ProjectExtraction(intent=intent, skill=None, note=None)

    if skill is None and explicit_skill is None:
        # If the user supplied data files without naming a skill, default to
        # differential expression when that skill exists.
        if "differential_expression" in registry and (
            re.search(
                r"\.(csv|tsv|txt)(?![A-Za-z0-9_.])",
                (content or "").lower(),
            )
        ):
            skill = "differential_expression"
            intent = "run_analysis"
        else:
            return ProjectExtraction(intent=intent, skill=None)

    contract = registry.get(skill)
    input_patches, param_patches, extract_notes = rule_extract_project(
        content, contract, files
    )
    notes.extend(extract_notes)
    return ProjectExtraction(
        intent=intent,
        skill=skill,
        inputs=input_patches,
        params=param_patches,
        note="; ".join(notes) if notes else None,
    )


def detect_multi_skill_intents(
    content: str | None,
    *,
    registry: SkillRegistry,
    files: list[dict[str, Any]] | None = None,
    last_skill: str | None = None,
) -> list[ProjectExtraction]:
    """Detect ordered multi-skill requests inside one user message.

    Splits on sequential/parallel connectors and maps each clause through the
    deterministic skill router.  Returns one extraction per detected skill in
    user order (empty when fewer than two distinct skills are requested).
    """
    raw = (content or "").strip()
    if not raw:
        return []
    text = re.sub(
        r"(?:然后|接着|随后|再做|最后|并且|并|同时|以及|和|与|,|，|;|；|。|\+|、|\bthen\b|\band\b)",
        "\n",
        raw,
        flags=re.IGNORECASE,
    )
    skills: list[str] = []
    for clause in text.splitlines():
        clause = clause.strip()
        if not clause:
            continue
        skill = detect_skill(clause, registry)
        if skill and skill not in skills:
            skills.append(skill)
    if len(skills) < 2:
        return []
    # Data acquisition/preparation multi-step requests already have dedicated
    # handoff flows (download -> extract -> analysis); keep those on the
    # existing path instead of creating a generic multi-analysis plan.
    if any(
        s in {"geo_download", "tcga_download", "geo_series_matrix_extract", "expression_import"}
        for s in skills
    ):
        return []
    out: list[ProjectExtraction] = []
    for skill in skills:
        extraction = rule_project_extraction(
            raw,
            registry=registry,
            pending=None,
            last_skill=last_skill,
            files=files,
            explicit_skill=skill,
        )
        extraction.intent = "run_analysis"
        out.append(extraction)
    return out
