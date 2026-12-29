"""Deterministic skill usage guidance derived from ``skill.md`` contracts.

When a user finds a skill in the library and asks how to prepare its data or
how to launch it, BioA answers directly from the skill contract instead of
planning an analysis: required/optional inputs, expected table layout and
required columns (with common aliases), small illustrative examples, main
parameters, produced artifacts, and a concrete launch instruction for both
the conversational UI and one-shot CLI.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bioa.data.column_requirements import input_column_requirements
from bioa.skills.contract import SkillContract
from bioa.skills.registry import SkillRegistry


@dataclass(frozen=True)
class SkillGuideQuery:
    kind: str  # "skill" | "catalog"
    skill: str | None = None


_USAGE_CUE_PATTERNS = (
    r"怎么用", r"如何用", r"怎样用", r"咋用",
    r"怎么使用", r"如何使用", r"怎样使用", r"用这个技能", r"怎么调用",
    r"怎么开始", r"如何开始", r"怎样开始", r"怎么启动", r"如何启动", r"怎样启动",
    r"怎么跑", r"如何跑", r"怎么运行", r"如何运行", r"怎样运行",
    r"怎么执行", r"如何执行", r"怎么做", r"如何做", r"怎样做", r"咋做",
    r"用法", r"使用说明", r"使用指南", r"操作步骤", r"使用步骤", r"怎么玩",
    r"how\s+to\s+(?:use|run|start|launch|invoke)",
    r"how\s+do\s+i\s+(?:use|run|start|launch)",
    r"\busage\b", r"\bhow\s+to\b",
)

_DATA_PREP_PATTERNS = (
    r"准备(?:什么|哪些|哪些数据|什么数据|什么文件|哪些文件|什么样的数据|怎样的数据)",
    r"(?:要|需要|该|应该)准备",
    r"准备.{0,10}(?:数据|文件|输入|表|矩阵).{0,10}(?:吗|呢|什么|哪些|怎么|如何|要求)",
    r"数据.{0,4}(?:怎么|如何|怎样|该)?(?:准备|整理|组织)",
    r"(?:如何|怎么|怎样|该)(?:准备|整理|组织).{0,12}(?:数据|文件|输入|表|矩阵)",
    r"(?:所需|需要|要求)的?(?:数据|输入|文件|矩阵|格式)",
    r"需要.{0,8}(?:什么|哪些).{0,8}(?:数据|文件|输入|格式|矩阵|表|列)",
    r"需要.{0,4}(?:什么|哪些)(?:$|[?？呢吗。!！])",
    r"(?:什么|哪些).{0,8}(?:数据|文件|输入|格式|矩阵|表|列).{0,8}(?:要求|需要|准备|支持|行吗|可以吗)",
    r"数据(?:要求|格式要求|输入要求|标准|准备)",
    r"输入(?:要求|格式|文件|数据|是什么|有哪些|需要什么)",
    r"文件(?:要求|格式|怎么准备|需要准备)",
    r"(?:需要|要).{0,6}哪些列", r"表头(?:是|要|需要|什么样)",
    r"列名(?:有|是|要求|需要)", r"包含(?:哪些|什么)列",
    r"(?:什么|怎样|如何)的?(?:格式|矩阵|表格|文件)",
    r"数据.{0,6}(?:长什么样|怎么组织|怎么放)",
    r"(?:需要|要|支持|有哪些|有什么|哪些|如何设置|怎么设置).{0,10}参数",
    r"参数(?:是|有|怎么|如何|需要|默认)",
    r"\bwhat\s+(?:data|files?|inputs?|format)\b",
    r"\b(?:input|data)\s+(?:format|requirements?|files?)\b",
    r"\bwhat\s+(?:do|does|should)\s+(?:i|it|the\s+\w+)\s+need\b",
    r"\bprepare\s+(?:the\s+)?(?:data|input|files?)\b",
    r"\brequired\s+(?:inputs?|data|columns?|files?)\b",
)

_INTRO_CUE_PATTERNS = (
    r"介绍(?:一下)?", r"是(?:做|干)什么的", r"能(?:做|干)什么", r"可以做什么",
    r"有什么(?:用|功能|要求)", r"适用(?:于)?(?:什么|哪些)", r"用来做什么",
    r"是什么", r"\bwhat\s+(?:is|does)\b", r"\bintroduce\b",
)

_CATALOG_PATTERNS = (
    r"skill\s*库", r"技能库", r"技能列表", r"所有技能", r"全部技能", r"可用技能",
    r"支持的技能", r"有哪些技能", r"哪些技能", r"有什么技能", r"技能有什么",
    r"有哪些分析", r"支持哪些分析", r"能做什么分析", r"可以做什么分析",
    r"有什么分析", r"列出.{0,6}(?:技能|分析)", r"查看.{0,6}(?:技能库|技能列表|技能)",
    r"skill\s*catalog", r"skill\s*list", r"list\s+(?:all\s+)?skills",
    r"available\s+skills", r"what\s+skills", r"show\s+skills", r"all\s+skills",
)

_CATALOG_ACTION_CUES = (
    "有哪些", "有什么", "列出", "查看", "显示", "支持", "list", "show",
    "what", "available", "catalog", "库", "列表",
)

_RESULT_QUERY_MARKERS = (
    "结果", "产物", "报告", "上次", "刚才", "之前", "已经", "跑完", "完成",
    "显著", "上调", "下调", "p值", "padj", "logfc", "火山图", "热图", "图",
    "通路", "多少", "几条", "排名", "result", "output", "artifact",
    "previous", "last run", "completed", "significant",
)

_QUESTION_RE = re.compile(
    r"(?:[?？]|吗|呢|怎么|如何|怎样|什么|哪些|哪个|是否|能否|可以吗|能不能|"
    r"\bhow\b|\bwhat\b|\bwhich\b|\bcan\b|\bdo\b|\bis\b)",
    re.IGNORECASE,
)


def _matches(patterns: tuple[str, ...], text: str) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def _target_skill(
    text: str, registry: SkillRegistry, default_skill: str | None = None
) -> str | None:
    """Find the skill the message refers to.

    Explicit skill names win (longest first, identifier boundaries), then
    the deterministic trigger matcher, then a referential fallback to the
    pending / last / previously guided skill.
    """
    from bioa.agent.rules import detect_skill

    cleaned = re.sub(
        r"(?<![A-Za-z0-9_.])/[^\s,;'\"()，。、；：！？一-鿿]+", " ", text
    )
    for name in sorted(registry.names(), key=len, reverse=True):
        if re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])",
            cleaned,
            re.IGNORECASE,
        ):
            return name
    try:
        detected = detect_skill(text, registry)
    except Exception:
        detected = None
    if detected in registry:
        return detected
    if default_skill and default_skill in registry:
        referential = any(
            cue in text.lower()
            for cue in (
                "这个", "该技能", "该分析", "这个技能", "这个分析", "它",
                "那需要", "还有", "接着", "然后", "this", "that", "it ",
            )
        )
        only_generic_help = _matches(_USAGE_CUE_PATTERNS, text) or _matches(
            _DATA_PREP_PATTERNS, text
        )
        if referential or only_generic_help:
            return default_skill
    return None


def detect_skill_guide_query(
    content: str | None,
    registry: SkillRegistry,
    *,
    default_skill: str | None = None,
) -> SkillGuideQuery | None:
    """Recognise a request for skill usage/data-preparation guidance."""
    text = (content or "").strip()
    if not text:
        return None
    lowered = text.lower()

    catalog_request = _matches(_CATALOG_PATTERNS, text) and (
        _QUESTION_RE.search(text)
        or any(cue in lowered for cue in _CATALOG_ACTION_CUES)
    )
    target = _target_skill(text, registry, default_skill)

    usage_cue = _matches(_USAGE_CUE_PATTERNS, text)
    prep_cue = _matches(_DATA_PREP_PATTERNS, text)
    intro_cue = _matches(_INTRO_CUE_PATTERNS, text)
    result_like = any(marker in lowered for marker in _RESULT_QUERY_MARKERS)

    # "有哪些技能 / 技能库列表" -> catalog, unless the user clearly asked how
    # to prepare/use one specific skill.
    if catalog_request and not (target and (usage_cue or prep_cue)):
        return SkillGuideQuery(kind="catalog")
    if catalog_request and target and not (usage_cue or prep_cue):
        return SkillGuideQuery(kind="catalog")

    if target:
        if usage_cue or prep_cue:
            return SkillGuideQuery(kind="skill", skill=target)
        if intro_cue and not result_like:
            return SkillGuideQuery(kind="skill", skill=target)
    return None


def _clean(text: str | None, limit: int | None = None) -> str:
    value = " ".join((text or "").split())
    if limit and len(value) > limit:
        value = value[: limit - 1].rstrip() + "…"
    return value


def _profile_name(fmt: str | None) -> str:
    value = (fmt or "").strip()
    if value.startswith("profile:"):
        value = value.split(":", 1)[1].strip()
    return value


_PROFILE_FORMAT_NOTES: dict[str, str] = {
    "counts_matrix": (
        "CSV/TSV/XLSX 矩阵：每行一个基因（第一列为基因 ID，如 symbol/Ensembl），"
        "其余每列一个样本；数值为非负整数原始 counts。"
    ),
    "expression_matrix": (
        "基因 × 样本表达矩阵：第一列为基因 ID，其余每列一个样本；数值为表达量"
        "（counts/TPM/FPKM/logCPM，尺度需与参数 expression_type 一致）。"
    ),
    "sample_group_table": (
        "CSV/TSV 样本分组表：每行一个样本，至少包含 sample 和 group 两列；"
        "样本 ID 需与表达矩阵的列名一致。"
    ),
    "sample_metadata": (
        "CSV/TSV 样本信息表：每行一个样本，至少包含 sample 和 group 两列；"
        "样本 ID 需与表达矩阵的列名一致。"
    ),
    "de_result_table": (
        "差异分析结果表：至少包含 gene、logFC、pvalue、padj 列"
        "（有 genesymbol、entrezid 列更好）。"
    ),
    "gene_list": (
        "单列基因列表：每行一个基因符号或 Ensembl ID（列名 gene/gene_id/symbol 均可），"
        "仅需基因名称即可做 ORA 富集分析。"
    ),
    "ranked_gene_list": (
        "排序基因列表：包含 gene_id（或 gene）与 rank_metric 两列；"
        "正分表示上调、负分表示下调。"
    ),
    "survival_data": (
        "生存数据表：包含 time（随访时间，≥0）和 event/status（1=事件，0=删失）列。"
    ),
    "clinical_table": "临床/样本注释表：每行一个样本或患者，包含临床信息列。",
    "gmt": (
        "GMT 基因集文件：每行一个基因集，制表符分隔：集合名、描述、基因1、基因2……"
    ),
    "series_matrix": (
        "GEO series matrix 文本文件（.txt/.txt.gz）：包含 !Sample_* 元数据行，"
        "以及 !series_matrix_table_begin 与 !series_matrix_table_end 之间的表达矩阵。"
    ),
    "expression_source": (
        "表达数据源：可以是单个基因 × 样本表达矩阵文件，也可以是目录"
        "（目录中每个样本一个 CSV/TSV/TXT 文件）。"
    ),
}

_PROFILE_EXAMPLES: dict[str, str] = {
    "counts_matrix": "gene,S1,S2,S3\nTP53,120,98,131\nEGFR,540,610,575",
    "expression_matrix": "gene,S1,S2,S3\nTP53,5.2,6.1,5.8\nEGFR,8.4,8.9,8.7",
    "sample_group_table": "sample,group\nS1,treated\nS2,control\nS3,treated\nS4,control",
    "sample_metadata": "sample,group\nS1,treated\nS2,control\nS3,treated\nS4,control",
    "de_result_table": (
        "gene,genesymbol,logFC,pvalue,padj\n"
        "ENSG00000141510,TP53,2.31,0.00012,0.0012"
    ),
    "ranked_gene_list": "gene_id,rank_metric\nTP53,3.2\nEGFR,-2.5",
    "gene_list": "gene\nTP53\nBRCA1\nEGFR\nCDKN1A",
    "survival_data": "sample,time,event,group\nS1,365,1,treated\nS2,182,0,control",
    "gmt": "HALLMARK_P53_PATHWAY\thallmark\tCDKN1A\tMDM2\tBAX",
}

_COLUMN_HINTS: dict[str, str] = {
    "sample": "样本 ID",
    "group": "分组/条件",
    "time": "随访时间",
    "status": "事件状态（1=事件，0=删失）",
    "event": "事件状态（1=事件，0=删失）",
    "gene": "基因 ID",
    "gene_symbol": "基因符号（如 TP53）",
    "gene_id": "基因 ID",
    "genea": "基因 A（互作对第一列）",
    "geneb": "基因 B（互作对第二列）",
    "combined_score": "边权重/置信度",
    "outcome": "二分类结局列",
    "cell_line": "细胞系列",
    "drug": "药物列",
    "response": "药物反应数值列",
    "logfc": "log2 fold change",
    "pvalue": "原始 p 值",
    "padj": "校正后 p 值（FDR）",
    "rank_metric": "排序指标（正=上调，负=下调）",
    "chromosome": "染色体",
    "start": "起始位置",
    "end": "终止位置",
    "hugo_symbol": "基因名",
    "tumor_sample_barcode": "样本 ID",
    "variant_classification": "变异分类",
    "batch": "批次",
}

_EXAMPLE_FILENAMES: dict[str, str] = {
    "counts": "counts.csv",
    "group": "group.csv",
    "metadata": "metadata.csv",
    "expression": "expression.csv",
    "traits": "traits.csv",
    "de_result": "DE_result.csv",
    "gene_list": "gene_list.csv",
    "gene_sets": "gene_sets.gmt",
    "gene_annotation": "gene_annotation.csv",
    "drug_response": "drug_response.csv",
    "clinical": "clinical.csv",
    "data": "data.csv",
    "maf": "mutations.csv",
    "edges": "edges.tsv",
    "nodes": "nodes.tsv",
    "source": "expression.csv",
    "series_matrix": "GSE_series_matrix.txt",
    "parental_tsv": "parental.tsv",
    "resistance_tsv": "resistance.tsv",
    "cns_parental": "parental.cns",
    "cns_resistant": "resistant.cns",
    "count_summary": "count_summary.txt",
    "counts_sgrna": "counts.txt",
    "fastq": "reads.fastq.gz",
    "gene_table": "gene_table.csv",
    "mutations": "mutations.vcf",
    "reference_markers": "msi_markers.tsv",
    "dmr_result": "dmr_result.tsv",
}


def _example_filename(contract: SkillContract, key: str, spec: Any) -> str:
    if key in _EXAMPLE_FILENAMES:
        return _EXAMPLE_FILENAMES[key]
    if _profile_name(getattr(spec, "format", None)) == "gmt" or key.endswith("_gmt"):
        return f"{key}.gmt"
    if _profile_name(getattr(spec, "format", None)) == "series_matrix":
        return "series_matrix.txt"
    return f"{key}.csv"


def _example_param_value(spec: Any) -> str:
    key = spec.key
    if key == "contrast":
        return "treated_vs_control"
    if key == "project":
        return "TCGA-LUAD"
    if key == "accession":
        return "GSE10072"
    if key == "sgRNA":
        return "ACGTACGTACGTACGTACGT"
    if key == "reference":
        return "reference_amplicon.fasta"
    if spec.enum:
        return str(spec.enum[0])
    if spec.type in ("integer", "number"):
        return str(spec.default if spec.default not in (None, "") else 1)
    if spec.type == "boolean":
        return "true"
    return f"<{key}>"


def _format_requirements(contract: SkillContract, key: str, spec: Any) -> list[str]:
    lines: list[str] = []
    fmt = getattr(spec, "format", None)
    profile = _profile_name(fmt)
    note = _PROFILE_FORMAT_NOTES.get(profile)
    generic_note = (
        "  格式：通用表格（CSV/TSV/TXT，可 .gz，或 .xlsx）；"
        "列名不一致时 BioA 会先提示确认列映射。"
    )
    if note:
        lines.append(f"  格式：{note}")
    elif profile in ("generic_table", "table"):
        lines.append(generic_note)
    elif fmt and fmt not in ("generic_table", "table"):
        lines.append(f"  格式：{fmt}")
    else:
        lines.append(generic_note)

    reqs = input_column_requirements(contract, key)
    if reqs:
        parts: list[str] = []
        for req in reqs:
            aliases = [a for a in req.aliases if a != req.canonical][:4]
            hint = _COLUMN_HINTS.get(req.canonical.lower())
            if not hint and req.description and req.description != "必需列":
                hint = req.description
            piece = req.canonical
            details: list[str] = []
            if hint:
                details.append(hint)
            if aliases:
                details.append("别名: " + "/".join(aliases))
            if details:
                piece += "（" + "；".join(details) + "）"
            parts.append(piece)
        lines.append("  需要包含的列：" + "、".join(parts))

    example = _PROFILE_EXAMPLES.get(profile)
    if example is None and reqs:
        example = ",".join(req.canonical for req in reqs)
    if example:
        lines.append("  示例：")
        lines.append("  ```")
        for row in example.splitlines():
            lines.append("  " + row)
        lines.append("  ```")
    return lines


def _format_param(spec: Any) -> str:
    status = "必需" if spec.required else "可选"
    type_label = {
        "string": "文本",
        "number": "数值",
        "integer": "整数",
        "boolean": "布尔",
        "array": "数组",
        "object": "对象",
    }.get(spec.type, spec.type)
    bits = [f"{spec.key}（{status}，{type_label}"]
    if spec.enum:
        bits.append("，可选值：" + "/".join(str(v) for v in spec.enum))
    if spec.pattern:
        bits.append(f"，格式：{spec.pattern}")
    if not spec.required and spec.default not in (None, "", {}, []):
        bits.append(f"，默认：{spec.default}")
    bits.append("）")
    desc = _clean(spec.description, 180)
    return "- " + "".join(bits) + (f"：{desc}" if desc else "")


def _example_request(contract: SkillContract) -> str:
    parts: list[str] = []
    required_inputs = [
        (key, spec) for key, spec in contract.inputs.items() if spec.required
    ]
    if not required_inputs and contract.inputs:
        preferred = [
            (key, spec)
            for key, spec in contract.inputs.items()
            if _profile_name(getattr(spec, "format", None)) != "gmt"
        ]
        if preferred:
            required_inputs = preferred[:1]
    for key, spec in required_inputs:
        parts.append(f"{key}={_example_filename(contract, key, spec)}")
    for key, spec in contract.params.items():
        if spec.required:
            parts.append(f"{key}={_example_param_value(spec)}")
    base = f"用 {contract.name} 分析"
    if parts:
        base += "：" + "，".join(parts)
    return base


def format_skill_guide(
    contract: SkillContract,
    *,
    data_root: str | None = None,
    files: list[dict[str, Any]] | None = None,
) -> str:
    """Render a complete, actionable usage guide for one skill."""
    desc = _clean(contract.description)
    lines: list[str] = [f"技能 `{contract.name}` 使用指南", ""]
    if desc:
        lines.extend([desc, ""])

    lines.append("一、数据准备（把输入文件放到工作目录）")
    lines.append(
        "表格类输入支持 .csv/.tsv/.txt（可 .gz）和 .xlsx；"
        ".xls 请先另存为 .xlsx 或 CSV。"
    )
    if data_root:
        lines.append(f"当前工作目录：{data_root}")
    else:
        lines.append("当前尚未确认工作目录：可直接在对话中给出目录路径，或输入 /cd <目录>。")
    if files:
        names = [str(f.get("name") or "") for f in files if f.get("name")]
        names = [n for n in names if n][:10]
        if names:
            lines.append("当前目录已发现文件：" + "、".join(names))
    lines.append("")

    required_inputs = [(k, s) for k, s in contract.inputs.items() if s.required]
    optional_inputs = [(k, s) for k, s in contract.inputs.items() if not s.required]
    if not contract.inputs:
        lines.append("- 此技能不需要本地输入文件。")
    if required_inputs:
        lines.append("必需输入：")
        for key, spec in required_inputs:
            lines.append(f"- {key}（必需）：{_clean(spec.description, 300)}")
            lines.extend(_format_requirements(contract, key, spec))
            if isinstance(spec.inline, dict):
                hint = spec.inline.get("hint") or "支持在对话中直接粘贴输入"
                lines.append(f"  · 对话内直接输入：{_clean(hint, 240)}")
    if optional_inputs:
        lines.append("可选输入：")
        for key, spec in optional_inputs:
            lines.append(f"- {key}（可选）：{_clean(spec.description, 300)}")
            lines.extend(_format_requirements(contract, key, spec))
            if isinstance(spec.inline, dict):
                hint = spec.inline.get("hint") or "支持在对话中直接粘贴输入"
                lines.append(f"  · 对话内直接输入：{_clean(hint, 240)}")
    lines.append("")

    lines.append("二、主要参数")
    required_params = [s for s in contract.params.values() if s.required]
    optional_params = [
        s for s in contract.params.values() if not s.required and s.key != "style"
    ]
    if required_params:
        lines.append("必需参数：")
        lines.extend(_format_param(spec) for spec in required_params)
    if optional_params:
        lines.append("常用可选参数（不指定时使用默认值）：")
        for spec in optional_params[:12]:
            lines.append(_format_param(spec))
        if len(optional_params) > 12:
            lines.append(f"- 其余 {len(optional_params) - 12} 个可选参数均使用默认值，可在需求中指定。")
    if "style" in contract.params:
        lines.append("- style（可选）：图表样式（theme/palette/font_size/label_rotation 等），执行后可继续多轮微调。")
    if not required_params and not optional_params and "style" not in contract.params:
        lines.append("- 此技能无额外必填参数，使用默认参数即可。")
    lines.append("")

    lines.append("三、分析产出")
    if contract.outputs:
        for out in contract.outputs:
            label = "（可选）" if not out.required else ""
            lines.append(f"- {out.artifact}（{out.kind}）{label}：{out.path}")
    else:
        lines.append("- 结果写入统一结果目录。")
    if data_root:
        lines.append(f"结果默认写入 {Path(data_root) / 'BioA_results'}（可用 /output <目录> 修改）。")
    else:
        lines.append("结果默认写入 <数据目录>/BioA_results/（可用 /output <目录> 修改），原始数据只读。")
    lines.append("")

    example = _example_request(contract)
    triggers = [t for t in contract.triggers if t][:6]
    lines.append("四、如何启动分析")
    lines.append(
        "1. 准备数据：按上面的结构准备好文件，放到同一工作目录"
        "（输入 /cd <目录> 切换或创建目录）。"
    )
    lines.append(
        "2. 发送需求：直接在对话中输入自然语言需求，BioA 会生成待确认方案，"
        "确认后运行固定分析脚本。示例："
    )
    lines.append(f"   `{example}`")
    if triggers:
        lines.append("   也可以使用触发关键词：" + "、".join(triggers) + "。")
    lines.append(
        f"3. 单次命令行等价写法：`BioA -m \"{example}\"`"
        f"（也可加 `--skill {contract.name}` 显式指定技能）。"
    )
    lines.append(
        "4. 执行前 BioA 会自动检查必需输入/列名/参数，缺少信息时继续追问；"
        "R 环境与依赖包按技能声明自动准备，无需手动安装。"
    )
    lines.append(
        "提示：输入 `/skills` 查看全部技能列表，输入 `/skills <技能名>` 可随时查看本指南。"
    )
    return "\n".join(lines).strip()


def format_skill_catalog(registry: SkillRegistry) -> str:
    """List every skill in the library with a one-line description."""
    lines = [f"可用分析技能（共 {len(registry)} 个）："]
    for name in registry.names():
        contract = registry.get(name)
        summary = _clean(contract.description, 120)
        triggers = [t for t in contract.triggers if t][:4]
        suffix = f"（关键词：{'、'.join(triggers)}）" if triggers else ""
        required_inputs = [k for k, spec in contract.inputs.items() if spec.required]
        required_params = [spec.key for spec in contract.params.values() if spec.required]
        if required_inputs:
            prep = "必需输入：" + "、".join(f"`{k}`" for k in required_inputs)
        elif contract.inputs:
            prep = "输入：" + "、".join(f"`{k}`（可选）" for k in contract.inputs)
        else:
            prep = "无需本地输入文件"
        if required_params:
            prep += "；必需参数：" + "、".join(f"`{k}`" for k in required_params)
        lines.append(f"- `{name}`：{summary}{suffix}。{prep}。")
    lines.append("")
    lines.append(
        "查看某个技能的详细用法：发送“<技能名> 怎么用/需要准备什么数据”，"
        "或输入 `/skills <技能名>`。"
    )
    lines.append(
        "启动流程：/cd <数据目录> → 按指南准备输入文件 → 在对话中描述需求并确认方案。"
    )
    return "\n".join(lines)
