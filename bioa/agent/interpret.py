"""Result interpretation and grounded question answering for project chat."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from bioa.agent.llm import LLMError, LLMProvider
from bioa.agent.rules import strip_fence

INTERPRET_SYSTEM_PROMPT = (
    "You are interpreting the result of a completed scientific analysis skill. "
    "Use ONLY the provided structured summary, artifact names and preview rows; "
    "never invent numbers or biological claims not supported by the data. "
    "If skill_instructions includes result-interpretation guidance, follow it. "
    "Reply with STRICT JSON only: {\"summary\": <string>}. "
    "Answer in the same language as the user's request when known, otherwise Chinese. "
    "Keep it concise (2-5 sentences): key counts, method/contrast if present, "
    "caveats (e.g. exploratory vs confirmatory, warnings), and next-step hints."
)


def format_summary_warnings(summary: dict[str, Any] | None) -> str | None:
    """Render a summary's warnings list as a single plain-text sentence."""
    raw = (summary or {}).get("warnings")
    if not raw:
        return None
    items = [
        str(item).strip()
        for item in (raw if isinstance(raw, list) else [raw])
        if str(item).strip()
    ]
    if not items:
        return None
    return "风险提示：" + "；".join(items)


def deterministic_summary(
    skill: str, summary: dict[str, Any] | None, artifact_names: list[str]
) -> str:
    s = summary or {}
    artifacts = "、".join(artifact_names) if artifact_names else "（无产物）"
    if skill == "differential_expression":
        text = (
            f"差异表达分析完成（方法 {s.get('method')}，对比 {s.get('contrast')}，"
            f"推断类型 {s.get('inference_type')}）。共检验 {s.get('n_tested')} 个基因，"
            f"显著 {s.get('n_significant')} 个（上调 {s.get('n_up')}，下调 {s.get('n_down')}；"
            f"padj < {s.get('padj_cutoff')} 且 |logFC| > {s.get('lfc_cutoff')}）。"
        )
        style = s.get("style") if isinstance(s.get("style"), dict) else {}
        if style:
            text += f"当前图表样式：theme={style.get('theme')}，palette={style.get('palette')}。"
        warning_text = format_summary_warnings(s)
        if warning_text:
            text += warning_text + "。"
    elif skill == "explore_data":
        warnings = s.get("warnings") or []
        text = (
            f"数据探索与质控完成：{s.get('n_genes')} 个基因，{s.get('n_samples')} 个样本，"
            f"{s.get('n_groups')} 个分组；文库大小中位数 {s.get('median_library_size')}，"
            f"警告 {len(warnings) if isinstance(warnings, list) else 0} 条。"
        )
    elif skill == "enrichment_analysis":
        if s.get("input_kind") == "gene_list":
            text = (
                f"富集分析完成（输入基因列表，基因集来源 {s.get('gene_set_source')}，"
                f"背景来源 {s.get('background_source')}）："
                f"选中 {s.get('n_selected_genes')} 个基因，背景 {s.get('n_background_genes')} 个基因，"
                f"检验 {s.get('n_pathways_tested')} 个基因集，显著 "
                f"{s.get('n_significant_pathways')} 个；最显著通路：{s.get('top_pathway')}。"
            )
        else:
            text = (
                f"富集分析完成（方向 {s.get('direction')}，基因集来源 {s.get('gene_set_source')}）："
                f"选中 {s.get('n_selected_genes')} 个基因，背景 {s.get('n_background_genes')} 个基因，"
                f"检验 {s.get('n_pathways_tested')} 个基因集，显著 "
                f"{s.get('n_significant_pathways')} 个；最显著通路：{s.get('top_pathway')}。"
            )
    elif skill == "visualize_de":
        text = (
            f"差异结果可视化完成：共 {s.get('n_genes')} 个基因，显著 {s.get('n_significant')} 个"
            f"（上调 {s.get('n_up')}，下调 {s.get('n_down')}），绘制前 {s.get('n_plotted')} 个基因。"
        )
        style = s.get("style") if isinstance(s.get("style"), dict) else {}
        if style:
            text += (
                f"当前样式：theme={style.get('theme')}，palette={style.get('palette')}，"
                f"font_size={style.get('font_size')}。"
            )
        matched = s.get("highlight_genes_matched") or []
        if matched:
            text += "已标注基因：" + "、".join(str(g) for g in matched) + "。"
        missing = s.get("highlight_genes_missing") or []
        if missing:
            text += "未在 DE 结果中找到的标注基因：" + "、".join(str(g) for g in missing) + "。"
    elif skill == "gsea_prerank":
        text = (
            f"预排序基因集富集分析完成（排序指标 {s.get('ranking_metric')}，"
            f"基因集来源 {s.get('gene_set_source')}）：纳入 {s.get('n_genes')} 个基因，"
            f"检验 {s.get('n_pathways_tested')} 个基因集，显著 "
            f"{s.get('n_significant_pathways')} 个；最显著通路：{s.get('top_pathway')}。"
        )
    elif skill == "geo_series_matrix_extract":
        grp = s.get("group") if isinstance(s.get("group"), dict) else {}
        expr = s.get("expression") if isinstance(s.get("expression"), dict) else {}
        fields = s.get("fields") or []
        field_names = "、".join(
            f"{f.get('field')}({f.get('n_distinct')}类)"
            for f in fields
            if isinstance(f, dict)
        ) or "（无）"
        warnings = s.get("warnings") or []
        if grp.get("present"):
            group_text = (
                f"已按 {grp.get('source')}"
                + (f"={grp.get('field')}" if grp.get("field") else "")
                + f" 生成分组表，{grp.get('n_groups')} 组。"
            )
        else:
            group_text = "尚未生成分组表（需要指定 group_field 或提供 annotation）。"
        if expr.get("present") is False:
            expr_text = (
                "表达矩阵：无（series matrix 只有样本元数据/空表达表；"
                "下游 counts 需使用 GEO 补充文件，如 suppl/ 中的 counts 矩阵）"
            )
        else:
            source = s.get("expression_source") or expr.get("source") or "series_matrix"
            source_label = (
                "补充 counts 文件" if source == "supplementary_counts"
                else "series matrix 表达表"
            )
            expr_text = (
                f"表达来源：{source_label}，表达值范围 {expr.get('min')}–{expr.get('max')}，"
                f"提示：{expr.get('hint')}"
            )
        align = s.get("sample_alignment") if isinstance(s.get("sample_alignment"), dict) else {}
        align_text = ""
        if align:
            align_text = (
                f"样本对齐：{align.get('source')}，"
                f"匹配 {align.get('n_matched')}/{align.get('n_expression_samples') or align.get('n_metadata_samples')}。"
            )
        cleaning = s.get("gene_cleaning") if isinstance(s.get("gene_cleaning"), dict) else {}
        cleaning_text = ""
        if cleaning:
            cleaning_text = (
                f"基因清洗：丢弃缺失/NA ID {cleaning.get('dropped_missing_ids', 0)} 行，"
                f"合并重复基因 {cleaning.get('deduped_ids', 0)} 行（{cleaning.get('duplicate_gene_policy', 'sum')}）。"
            )
        features = s.get("n_features")
        dims = (
            f"{features} 个特征 × {s.get('n_samples')} 个样本"
            if features
            else f"{s.get('n_samples')} 个样本（无表达表）"
        )
        text = (
            f"GEO 数据预处理完成：{dims}，characteristics 字段 "
            f"{s.get('n_fields')} 个：{field_names}；{expr_text}。"
            f"{align_text}{cleaning_text}{group_text}"
            f"警告 {len(warnings) if isinstance(warnings, list) else 0} 条。"
        )
    elif skill == "geo_download":
        sm = s.get("series_matrix") if isinstance(s.get("series_matrix"), dict) else {}
        supp = s.get("supplementary") if isinstance(s.get("supplementary"), dict) else {}
        soft = s.get("soft") if isinstance(s.get("soft"), dict) else {}
        warnings = s.get("warnings") or []
        skipped = s.get("skipped") or []
        size_mb = float(sm.get("size_bytes") or 0) / 1024 / 1024
        n_matrix = sm.get("n_matrix_files", 1)
        supp_text = (
            f"补充文件（范围 {supp.get('scope')}）下载 {supp.get('downloaded_count', 0)}"
            f"/{supp.get('requested_count', 0)} 个"
        )
        if skipped:
            supp_text += f"，跳过 {len(skipped)} 个"
        soft_text = "SOFT 元数据已下载" if soft.get("downloaded") else "未下载 SOFT 元数据"
        shown = "、".join(artifact_names[:4])
        if len(artifact_names) > 4:
            shown += f" 等 {len(artifact_names)} 个"
        text = (
            f"GEO 数据下载完成：{s.get('accession')}，主矩阵 {sm.get('original_name')}"
            f"（{size_mb:.2f} MB，共 {n_matrix} 个平台矩阵）。{supp_text}；{soft_text}；"
            f"警告 {len(warnings) if isinstance(warnings, list) else 0} 条。"
        )
        if shown:
            text += f"产物：{shown}。"
        text += "可继续对 series_matrix 做 geo_series_matrix_extract 拆分，或查看下载清单。"
        return text
    elif skill == "sample_clustering":
        warnings = s.get("warnings") or []
        text = (
            f"样本聚类分析完成：{s.get('n_samples')} 个样本，使用 {s.get('n_genes_used')} 个高变基因，"
            f"聚类数 {s.get('n_clusters')}（连接方式 {s.get('linkage')}，"
            f"平均样本相关系数 {s.get('mean_offdiag_correlation')}；"
            f"警告 {len(warnings) if isinstance(warnings, list) else 0} 条）。"
        )
    else:
        text = f"技能 {skill} 执行完成：" + json.dumps(s, ensure_ascii=False, default=str)[:500] + "。"
    if artifact_names:
        text += f"产物：{artifacts}。"
    text += "可继续对结果做富集分析、可视化或询问结果含义。"
    return text


def interpret_result(
    *,
    skill: str,
    summary: dict[str, Any] | None,
    artifact_names: list[str],
    preview: list[dict[str, Any]] | None,
    provider: LLMProvider | None,
    user_message: str | None = None,
    skill_instructions: str | None = None,
) -> tuple[str, bool, str | None]:
    fallback = deterministic_summary(skill, summary, artifact_names)
    if provider is None:
        return fallback, True, "LLM disabled; used template interpretation"

    payload = json.dumps(
        {
            "skill": skill,
            "skill_instructions": (skill_instructions or "")[:6000],
            "summary": summary,
            "artifacts": artifact_names,
            "preview_rows": preview or [],
            "user_message": user_message or "",
        },
        ensure_ascii=False,
        default=str,
    )
    try:
        raw = provider.complete_json(INTERPRET_SYSTEM_PROMPT, payload)
        data = json.loads(strip_fence(raw))
        if not isinstance(data, dict):
            raise ValueError("interpretation JSON must be an object")
        text = data.get("summary")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("interpretation JSON missing non-empty 'summary'")
        return text.strip(), False, None
    except (LLMError, ValueError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        return fallback, True, f"LLM interpretation failed ({exc}); used template interpretation"


def _artifact_lines(memory: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key, value in sorted(memory.items()):
        if key.startswith("latest_artifact:") and isinstance(value, dict):
            lines.append(
                f"- {value.get('artifact', key)}（{value.get('kind')}）：{value.get('path')}"
            )
    return lines


def _de_gene_answer_lines(content: str | None, memory: dict[str, Any]) -> list[str]:
    text = (content or "").lower()
    if not any(k in text for k in ("基因", "上调", "下调", "哪些", "列表", "名单", "top")):
        return []
    artifact = memory.get("latest_artifact:de_result")
    path = artifact.get("path") if isinstance(artifact, dict) else None
    if not isinstance(path, str) or not Path(path).is_file():
        return []
    summary = memory.get("summary:differential_expression")
    summary = summary if isinstance(summary, dict) else {}
    try:
        padj_cut = float(summary.get("padj_cutoff", 0.05))
    except (TypeError, ValueError):
        padj_cut = 0.05
    try:
        lfc_cut = float(summary.get("lfc_cutoff", 1.0))
    except (TypeError, ValueError):
        lfc_cut = 1.0
    rows: list[tuple[float, str, float]] = []
    try:
        with Path(path).open(newline="", encoding="utf-8", errors="replace") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return []
            lookup = {name.strip().lower(): name for name in reader.fieldnames}
            gene_col = lookup.get("gene") or lookup.get("gene_id") or reader.fieldnames[0]
            lfc_col = lookup.get("logfc") or lookup.get("log2foldchange")
            padj_col = lookup.get("padj") or lookup.get("fdr")
            if not lfc_col or not padj_col:
                return []
            for row in reader:
                try:
                    padj = float(row.get(padj_col) or "nan")
                    lfc = float(row.get(lfc_col) or "nan")
                except ValueError:
                    continue
                if padj == padj and padj < padj_cut and abs(lfc) > lfc_cut:
                    rows.append((padj, str(row.get(gene_col) or ""), lfc))
    except OSError:
        return []
    if not rows:
        return []
    rows.sort(key=lambda item: (item[0], -abs(item[2]), item[1]))
    up = [g for _, g, lfc in rows if lfc > 0 and g]
    down = [g for _, g, lfc in rows if lfc < 0 and g]
    lines = [
        f"差异结果中显著基因共 {len(rows)} 个（上调 {len(up)}，下调 {len(down)}；"
        f"阈值 padj<{padj_cut} 且 |logFC|>{lfc_cut}）。"
    ]
    if up:
        lines.append("上调（按 padj 排序前 10 个）：" + "、".join(up[:10]))
    if down:
        lines.append("下调（按 padj 排序前 10 个）：" + "、".join(down[:10]))
    lines.append(f"完整列表见产物：{path}")
    return lines


def _pathway_answer_lines(content: str | None, memory: dict[str, Any]) -> list[str]:
    text = (content or "").lower()
    gsea = any(k in text for k in ("gsea", "预排序", "prerank"))
    enrich = any(k in text for k in ("富集", "enrich", "go", "通路", "pathway", "ora"))
    if gsea:
        skill, artifact = "gsea_prerank", "gsea_result"
    elif enrich:
        skill, artifact = "enrichment_analysis", "enrichment_result"
    else:
        return []
    if not any(
        k in text
        for k in ("最显著", "前", "top", "哪些", "通路", "pathway", "列表", "结果", "显著", "排名")
    ):
        return []
    entry = memory.get(f"latest_artifact:{artifact}")
    path = entry.get("path") if isinstance(entry, dict) else None
    if not isinstance(path, str) or not Path(path).is_file():
        return []
    import re as _re

    match = _re.search(r"(?:前|top\s*)(\d+)", text)
    limit = int(match.group(1)) if match else 5
    limit = max(1, min(limit, 20))
    try:
        with Path(path).open(newline="", encoding="utf-8", errors="replace") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return []
    if not rows:
        return []
    def _padj(row: dict[str, str]) -> float:
        try:
            value = float(row.get("padj") or "nan")
            return value if value == value else float("inf")
        except ValueError:
            return float("inf")
    rows.sort(key=_padj)
    out = [f"{'GSEA' if gsea else '富集'}结果最显著的前 {min(limit, len(rows))} 条通路："]
    for row in rows[:limit]:
        pathway = row.get("pathway") or row.get("term") or "?"
        padj = row.get("padj", "")
        if gsea:
            out.append(
                f"- {pathway}（NES={row.get('NES', '')}，padj={padj}，size={row.get('size', '')}）"
            )
        else:
            out.append(
                f"- {pathway}（padj={padj}，overlap={row.get('n_overlap', '')}，"
                f"fold={row.get('fold_enrichment', '')}）"
            )
    out.append(f"完整结果见产物：{path}")
    return out


def deterministic_answer(
    content: str | None,
    memory: dict[str, Any],
    *,
    project_name: str,
) -> str:
    text = (content or "").lower()
    lines: list[str] = []
    style_query = any(
        k in text
        for k in ("风格", "样式", "主题", "配色", "style", "theme", "palette", "字体", "字号")
    )

    def _add_summary(skill: str) -> bool:
        summary = memory.get(f"summary:{skill}")
        if isinstance(summary, dict) and summary:
            lines.append(deterministic_summary(skill, summary, []).replace("可继续对结果做富集分析、可视化或询问结果含义。", ""))
            return True
        return False

    if any(k in text for k in ("富集", "enrich", "通路", "pathway")):
        if not _add_summary("enrichment_analysis"):
            lines.append("项目中尚无富集分析结果。可先完成差异分析，再说“对结果做富集分析”。")
    elif any(k in text for k in ("质控", "qc", "样本", "基因数", "pca", "探索")):
        if not _add_summary("explore_data"):
            lines.append("项目中尚无数据探索/质控结果。可以说“先做数据质控探索”。")
    elif any(k in text for k in ("可视化", "画图", "图", "plot", "可视化结果")):
        if not _add_summary("visualize_de") and not style_query:
            lines.append("项目中尚无差异结果可视化产物。可对已有差异结果说“画 top 基因图”。")
    elif any(
        k in text
        for k in ("显著", "上调", "下调", "多少", "几个", "差异", "结果", "summary", "summary")
    ):
        if not _add_summary("differential_expression"):
            if not _add_summary(str(memory.get("last_skill") or "")):
                lines.append("项目中尚无已完成的差异分析结果。")

    if any(k in text for k in ("参数", "方法", "对比", "contrast", "method", "阈值", "阈值")):
        last_skill = memory.get("last_skill")
        params = memory.get(f"params:{last_skill}") if last_skill else None
        if isinstance(params, dict) and params:
            lines.append(
                "上次运行的参数："
                + "、".join(f"{k}={v}" for k, v in params.items() if v is not None)
                + "。"
            )
        summary = memory.get(f"summary:{last_skill}") if last_skill else None
        if isinstance(summary, dict) and summary:
            actual_parts = []
            if summary.get("method"):
                actual_parts.append(f"实际方法={summary.get('method')}")
            if summary.get("contrast"):
                actual_parts.append(f"对比={summary.get('contrast')}")
            if summary.get("expression_type"):
                actual_parts.append(f"表达类型={summary.get('expression_type')}")
            if summary.get("inference_type"):
                actual_parts.append(f"推断类型={summary.get('inference_type')}")
            if actual_parts:
                lines.append("实际运行结果：" + "、".join(actual_parts) + "。")

    if style_query:
        style_skill = None
        style_value = None
        for candidate in (
            memory.get("last_skill"),
            "visualize_de",
            "differential_expression",
        ):
            if not isinstance(candidate, str):
                continue
            params = memory.get(f"params:{candidate}")
            if isinstance(params, dict) and isinstance(params.get("style"), dict):
                style_skill = candidate
                style_value = params["style"]
                break
        if style_value:
            lines.append(
                f"上次 {style_skill} 的可视化样式："
                + "、".join(f"{k}={v}" for k, v in style_value.items())
                + "。可以直接说“换成 Nature 风格”“字体大一点”“旋转标签”等继续调整。"
            )
        else:
            lines.append("项目中尚未记录可视化样式设置。")

    if any(k in text for k in ("文件", "产物", "结果在哪", "路径", "artifact", "产物路径", "图在哪")):
        arts = _artifact_lines(memory)
        if arts:
            lines.append("当前可用的最新产物：\n" + "\n".join(arts))
        else:
            lines.append("项目中尚无已生成的产物。")

    lines.extend(_de_gene_answer_lines(content, memory))
    lines.extend(_pathway_answer_lines(content, memory))

    if not lines:
        last_task = memory.get("last_task_id")
        last_skill = memory.get("last_skill")
        summary_parts = [f"项目「{project_name}」"]
        if last_task:
            summary_parts.append(f"最近完成的分析是 {last_skill}")
        known_inputs = [
            f"{k.split(':', 1)[1]}={v}"
            for k, v in memory.items()
            if k.startswith("input:") and isinstance(v, str)
        ]
        if known_inputs:
            summary_parts.append("已知数据：" + "、".join(known_inputs[:4]))
        arts = _artifact_lines(memory)
        if arts:
            summary_parts.append("已有产物：\n" + "\n".join(arts))
        else:
            summary_parts.append(
                "尚未完成分析。你可以直接描述需求与数据路径，例如"
                "“比较 treated 和 control 做差异分析”，或指定项目目录中的 counts/group 文件。"
            )
        lines.append("；".join(summary_parts) + "。")

    return "\n".join(lines)
