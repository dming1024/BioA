"""Professional HTML analysis report in the NSFChelp visual style.

The report is a single self-contained HTML document with an inline NSFChelp
brand mark, dark navy/teal design language, KPI cards, embedded figures,
tables, plain-language descriptions, quantitative conclusions and expert
interpretation for every saved analysis result.
"""

from __future__ import annotations

import base64
import csv
import html as _html
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bioa.presentation.renderer_registry import FigureArtifact
from bioa.presentation.report_builder import ReportArtifact
from bioa.presentation.result_interpreter import InterpretationResult, ResultInterpreter

SKILL_LABELS: dict[str, str] = {
    "explore_data": "数据探索与质量控制",
    "differential_expression": "差异表达分析",
    "enrichment_analysis": "通路富集分析",
    "gsea_prerank": "基因集富集分析（GSEA）",
    "visualize_de": "差异结果可视化",
    "deg_heatmap": "差异基因热图",
    "normalize_expression": "表达矩阵标准化",
    "batch_correction": "批次效应校正",
    "sample_clustering": "样本聚类分析",
    "gene_id_convert": "基因 ID 转换",
    "survival_analysis": "生存分析",
    "roc_analysis": "诊断效能（ROC）分析",
    "ppi_network_analysis": "蛋白质互作网络分析",
    "methylation_dmr_analysis": "甲基化 DMR 分析",
    "geo_download": "GEO 数据下载",
    "geo_series_matrix_extract": "GEO 数据提取",
    "report_generation": "分析报告",
}

FIGURE_TITLES: dict[str, str] = {
    "volcano": "火山图（Volcano Plot）",
    "volcano_plot": "火山图（Volcano Plot）",
    "top_genes_bar": "差异基因排序条形图",
    "enrichment_plot": "通路富集条形图",
    "gsea_plot": "GSEA 富集图",
    "pca": "主成分分析（PCA）",
    "boxplot": "样本分布箱线图",
    "deg_heatmap": "差异基因聚类热图",
    "correlation_heatmap": "样本相关性热图",
    "km_plot": "Kaplan-Meier 生存曲线",
    "roc_plot": "ROC 曲线",
    "network_plot": "蛋白质互作网络图",
    "normalized_pca": "标准化后 PCA",
    "pca_before_after": "批次校正前后 PCA",
    "forest_plot": "Cox 回归森林图",
}

_REPORT_REQUEST_RE = re.compile(
    r"(?:生成|导出|制作|产出|输出|写|做|给我|需要|来一?份|我要|想要|要一份|"
    r"create|generate|export|make)"
    r"[^。；;\n]{0,18}(?:分析|结果|专业|html|Html|HTML)?[^。；;\n]{0,8}(?:报告|report)"
    r"|(?:分析)?(?:结果)?(?:html|HTML)\s*报告"
    r"|(?:专业|完整|综合)(?:的)?(?:分析)?(?:结果)?报告"
    r"|nsfchelp",
    re.IGNORECASE,
)
_REPORT_SHORT_REQUESTS = {
    "报告", "分析报告", "结果报告", "分析结果报告", "html报告", "html 报告",
    "专业报告", "专业分析报告", "生成报告", "导出报告", "给我报告",
}


def detect_report_request(text: str | None) -> bool:
    if not text:
        return False
    raw = text.strip()
    if not raw:
        return False
    # Do not hijack pure questions asking where a report is / what it contains.
    if re.search(r"(?:报告|report).{0,8}(?:在哪里|是什么|多大|包含什么|路径|路径是|怎么打开)", raw, re.IGNORECASE):
        return False
    if raw.lower().replace(" ", "") in {x.replace(" ", "") for x in _REPORT_SHORT_REQUESTS}:
        return True
    return bool(_REPORT_REQUEST_RE.search(raw))


NSFCHELP_LOGO_SVG = """<svg class="logo-mark" viewBox="0 0 44 44" role="img" aria-label="NSFChelp logo" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <linearGradient id="nsfcGrad" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#62e0d2"/><stop offset="100%" stop-color="#8ba3ff"/>
    </linearGradient>
  </defs>
  <rect x="3" y="3" width="38" height="38" rx="13" fill="url(#nsfcGrad)"/>
  <rect x="12" y="12" width="20" height="20" rx="6" fill="none" stroke="rgba(255,255,255,.85)" stroke-width="1.4" transform="rotate(25 22 22)"/>
  <rect x="16" y="16" width="12" height="12" rx="4" fill="none" stroke="rgba(255,255,255,.65)" stroke-width="1.3" transform="rotate(-25 22 22)"/>
</svg>"""


NSFCHELP_LOGO_SMALL = """<svg class="logo-mark small" viewBox="0 0 44 44" aria-hidden="true" xmlns="http://www.w3.org/2000/svg">
  <defs><linearGradient id="nsfcGrad2" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#62e0d2"/><stop offset="100%" stop-color="#8ba3ff"/></linearGradient></defs>
  <rect x="3" y="3" width="38" height="38" rx="13" fill="url(#nsfcGrad2)"/>
  <rect x="12" y="12" width="20" height="20" rx="6" fill="none" stroke="rgba(255,255,255,.85)" stroke-width="1.4" transform="rotate(25 22 22)"/>
  <rect x="16" y="16" width="12" height="12" rx="4" fill="none" stroke="rgba(255,255,255,.65)" stroke-width="1.3" transform="rotate(-25 22 22)"/>
</svg>"""


def _esc(value: Any) -> str:
    return _html.escape(str(value if value is not None else ""), quote=True)


def _fmt_num(value: Any) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value:
            return "NA"
        if abs(value) >= 1000 or value == int(value):
            return f"{int(round(value)):,}" if abs(value) >= 1000 else str(int(round(value)))
        if value != 0 and abs(value) < 1e-3:
            return f"{value:.2e}"
        return f"{value:.4g}"
    if isinstance(value, (list, tuple)):
        return "、".join(str(v) for v in value[:10]) + ("…" if len(value) > 10 else "")
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in list(value.items())[:6])
    return str(value)


_ORDER = [
    "explore_data", "normalize_expression", "batch_correction",
    "geo_series_matrix_extract", "differential_expression", "enrichment_analysis",
    "gsea_prerank", "deg_heatmap", "visualize_de", "sample_clustering",
    "survival_analysis", "roc_analysis", "ppi_network_analysis",
    "methylation_dmr_analysis", "drug_response_correlation",
]


@dataclass
class ReportResult:
    skill: str
    result_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    title: str = ""
    status: str = "SUCCESS"
    parameters: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = ""

    @property
    def label(self) -> str:
        return SKILL_LABELS.get(self.skill, self.skill or "分析结果")


def collect_project_results(db, project, settings) -> list[ReportResult]:
    """Load the latest saved result per skill for a project."""
    from bioa.agent.memory import artifact_catalog, get_project_value
    from bioa.results.artifact_store import ArtifactStore

    store = ArtifactStore(Path(settings.data_dir) / "workspaces" / project.id)
    found: dict[str, ReportResult] = {}
    project_ctx = get_project_value(db, project.id, "latest_result_ids")
    # Primary: latest_result_id:<skill> keys in project context.
    for skill in SKILL_LABELS:
        rid = get_project_value(db, project.id, f"latest_result_id:{skill}")
        if not rid:
            continue
        result = None
        try:
            result = store.load_result(str(rid))
        except Exception:
            result = None
        if result is not None:
            arts = []
            for art in result.artifacts:
                arts.append({
                    "name": art.name,
                    "kind": art.artifact_type.value.lower(),
                    "path": art.file_path,
                    "size_bytes": art.size_bytes,
                    "checksum": art.checksum,
                    "metadata": art.metadata,
                })
            found[skill] = ReportResult(
                skill=result.skill_name or skill,
                result_id=result.result_id,
                task_id=result.task_id,
                run_id=result.run_id,
                title=SKILL_LABELS.get(result.skill_name or skill, result.skill_name or skill),
                status=result.status,
                parameters=dict(result.parameters or {}),
                summary=dict(result.summary or {}),
                validation=dict(result.validation or {}),
                provenance=dict(result.provenance or {}),
                artifacts=arts,
                created_at=result.created_at,
            )
            continue
        info = get_project_value(db, project.id, f"latest_result:{skill}")
        summary = get_project_value(db, project.id, f"summary:{skill}") or {}
        params = get_project_value(db, project.id, f"params:{skill}") or {}
        if isinstance(info, dict) or isinstance(summary, dict) and summary:
            found[skill] = ReportResult(
                skill=skill,
                result_id=(info or {}).get("result_id") if isinstance(info, dict) else None,
                run_id=(info or {}).get("run_id") if isinstance(info, dict) else None,
                title=SKILL_LABELS.get(skill, skill),
                parameters=dict(params) if isinstance(params, dict) else {},
                summary=dict(summary) if isinstance(summary, dict) else {},
            )

    # Merge latest project artifacts (including presentation-only rerenders).
    catalog = artifact_catalog(db, project.id)
    by_skill: dict[str, list[dict[str, Any]]] = {}
    for logical, entry in catalog.items():
        meta = entry.get("meta") or {}
        skill = meta.get("skill")
        if not skill:
            continue
        by_skill.setdefault(skill, []).append({
            "name": logical,
            "kind": entry.get("kind") or "other",
            "path": entry.get("path"),
            "size_bytes": entry.get("size_bytes"),
            "checksum": entry.get("sha256"),
            "metadata": meta,
        })
    for skill, arts in by_skill.items():
        if skill not in found:
            summary = get_project_value(db, project.id, f"summary:{skill}")
            params = get_project_value(db, project.id, f"params:{skill}")
            found[skill] = ReportResult(
                skill=skill,
                title=SKILL_LABELS.get(skill, skill),
                parameters=dict(params) if isinstance(params, dict) else {},
                summary=dict(summary) if isinstance(summary, dict) else {},
                artifacts=arts,
            )
        else:
            existing = {a["name"]: a for a in found[skill].artifacts}
            for art in arts:
                existing[art["name"]] = art
            found[skill].artifacts = list(existing.values())

    def sort_key(item: ReportResult):
        if item.skill in _ORDER:
            return (0, _ORDER.index(item.skill), item.skill)
        return (1, 0, item.skill)

    return sorted(found.values(), key=sort_key)


def _qc_status(validation: dict[str, Any]) -> str:
    parts = []
    for label, key in (("输入质控", "input_qc"), ("输出质控", "output_qc")):
        qc = validation.get(key) if isinstance(validation, dict) else None
        if not qc:
            continue
        parts.append(f"{label}：{'通过' if qc.get('ok', True) else '阻断/需关注'}")
    return "；".join(parts) if parts else "未记录质控信息"


def _kpis(skill: str, summary: dict[str, Any], params: dict[str, Any]) -> list[tuple[str, str]]:
    s = summary or {}
    if skill == "differential_expression":
        return [
            ("检验基因数", _fmt_num(s.get("n_tested", "NA"))),
            ("显著基因", _fmt_num(s.get("n_significant", "NA"))),
            ("上调", _fmt_num(s.get("n_up", "NA"))),
            ("下调", _fmt_num(s.get("n_down", "NA"))),
        ]
    if skill == "enrichment_analysis":
        return [
            ("入选基因", _fmt_num(s.get("n_selected_genes", "NA"))),
            ("检验基因集", _fmt_num(s.get("n_pathways_tested", "NA"))),
            ("显著通路", _fmt_num(s.get("n_significant_pathways", "NA"))),
            ("方向", _fmt_num(s.get("direction", "NA"))),
        ]
    if skill == "gsea_prerank":
        return [
            ("检验基因集", _fmt_num(s.get("n_gene_sets_tested", s.get("n_pathways_tested", "NA")))),
            ("显著基因集", _fmt_num(s.get("n_significant_pathways", s.get("n_significant", "NA")))),
            ("排序基因", _fmt_num(s.get("n_ranked_genes", s.get("n_genes", "NA")))),
            ("方法", _fmt_num(s.get("method", params.get("method", "GSEA")))),
        ]
    if skill == "explore_data":
        return [
            ("基因数", _fmt_num(s.get("n_genes", "NA"))),
            ("样本数", _fmt_num(s.get("n_samples", "NA"))),
            ("分组数", _fmt_num(s.get("n_groups", "NA"))),
            ("文库大小中位数", _fmt_num(s.get("median_library_size", "NA"))),
        ]
    if skill == "visualize_de":
        return [
            ("基因总数", _fmt_num(s.get("n_genes", "NA"))),
            ("显著基因", _fmt_num(s.get("n_significant", "NA"))),
            ("绘制基因", _fmt_num(s.get("n_plotted", "NA"))),
            ("当前主题", _fmt_num((s.get("style") or {}).get("theme", "NA"))),
        ]
    # generic numeric KPI cards
    cards: list[tuple[str, str]] = []
    for key, value in s.items():
        if len(cards) >= 4:
            break
        if key in ("style", "figures", "warnings", "software", "top_genes", "top_significant_genes"):
            continue
        if isinstance(value, (int, float, str)) and str(value).strip() != "":
            label = {
                "n_genes": "基因数", "n_samples": "样本数", "n_significant": "显著数",
                "n_up": "上调", "n_down": "下调", "n_plotted": "绘图数",
                "n_cells": "细胞数", "n_clusters": "聚类数", "n_terms": "条目数",
                "n_edges": "边数", "n_nodes": "节点数", "auc": "AUC",
            }.get(key, key)
            cards.append((label, _fmt_num(value)))
    return cards or [("状态", "已完成")]


def _preview_table(artifacts: list[dict[str, Any]], skill: str) -> tuple[list[str], list[list[str]], str] | None:
    preferred = {
        "differential_expression": ["de_result"],
        "enrichment_analysis": ["enrichment_result"],
        "gsea_prerank": ["gsea_result"],
        "visualize_de": ["top_genes"],
        "explore_data": ["sample_qc"],
    }.get(skill, [])
    candidates: list[dict[str, Any]] = []
    for art in artifacts:
        name = str(art.get("name") or "")
        path = str(art.get("path") or "")
        if not path or not Path(path).is_file():
            continue
        if Path(path).suffix.lower() not in (".csv", ".tsv", ".txt"):
            continue
        candidates.append(art)
    candidates.sort(key=lambda a: (0 if a.get("name") in preferred else 1, str(a.get("name") or "")))
    for art in candidates[:2]:
        path = Path(str(art["path"]))
        try:
            with path.open(newline="", encoding="utf-8", errors="replace") as fh:
                reader = csv.reader(fh)
                header = next(reader, [])
                rows = []
                for idx, row in enumerate(reader):
                    if idx >= 8:
                        break
                    rows.append([str(c) for c in row])
            if header and rows:
                return header[:12], [r[:12] for r in rows], str(art.get("name") or path.name)
        except OSError:
            continue
    return None


def _figure_artifacts(result: ReportResult) -> list[tuple[str, Path, str]]:
    out: list[tuple[str, Path, str]] = []
    seen: set[str] = set()
    for art in result.artifacts:
        path_raw = art.get("path")
        if not path_raw:
            continue
        path = Path(str(path_raw))
        if not path.is_file():
            continue
        kind = str(art.get("kind") or "").lower()
        if kind != "figure" and path.suffix.lower() not in (".svg", ".png", ".jpg", ".jpeg"):
            continue
        logical = str(art.get("name") or path.stem)
        if logical in seen:
            continue
        seen.add(logical)
        title = FIGURE_TITLES.get(logical) or str((art.get("metadata") or {}).get("title") or logical)
        out.append((title, path, logical))
    return out


def _embed_figure(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".svg":
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        text = re.sub(r"<\?xml[^>]*\?>", "", text, count=1)
        text = re.sub(r"<!DOCTYPE[^>]*>", "", text, count=1)
        # Ensure responsive sizing without breaking nested SVG viewBox.
        return f'<div class="figure-frame">{text}</div>'
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(suffix)
    if not mime:
        return ""
    try:
        data = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return ""
    return f'<div class="figure-frame"><img alt="{_esc(path.stem)}" src="data:{mime};base64,{data}"></div>'


def _narrative(
    result: ReportResult,
    interp: InterpretationResult,
) -> tuple[str, str, str]:
    """Return (general_description, conclusion, expert_interpretation)."""
    skill = result.skill
    s = result.summary or {}
    p = result.parameters or {}
    prov = result.provenance or {}
    style = s.get("style") if isinstance(s.get("style"), dict) else {}
    warnings = s.get("warnings") or []
    expr_for_infer = s.get("expression_type") or p.get("expression_type")
    infer = s.get("inference_type") or p.get("inference_type")
    if not infer:
        infer = "exploratory" if expr_for_infer and expr_for_infer != "counts" else "unknown"

    if skill == "differential_expression":
        method = s.get("method") or p.get("method") or "未记录"
        contrast = s.get("contrast") or p.get("contrast") or "未记录"
        expr = s.get("expression_type") or p.get("expression_type") or "counts"
        padj = p.get("padj_cutoff", s.get("padj_cutoff", 0.05))
        lfc = p.get("lfc_cutoff", s.get("lfc_cutoff", 1.0))
        description = (
            f"本分析采用 {method} 方法比较 {contrast} 两组样本的转录组表达差异。"
            f"输入表达数据类型为 {expr}，推断类型为 {infer}；显著性判定阈值为 "
            f"padj < {padj} 且 |log2 fold change| ≥ {lfc}。"
            f"差异统计由预置分析流程确定性执行，图件仅在结果基础上渲染。"
        )
        n_sig = s.get("n_significant", "NA")
        n_up = s.get("n_up", "NA")
        n_down = s.get("n_down", "NA")
        tops = s.get("top_significant_genes") or s.get("top_genes") or []
        top_txt = f"代表性差异基因为 {'、'.join(str(g) for g in tops[:8])}。" if tops else ""
        if isinstance(n_sig, (int, float)) and n_sig == 0:
            conclusion = (
                f"在当前筛选阈值（padj < {padj}，|logFC| ≥ {lfc}）下未检出显著差异表达基因；"
                f"共检验 {s.get('n_tested', 'NA')} 个基因。{top_txt}"
            )
        else:
            conclusion = (
                f"共检验 {s.get('n_tested', 'NA')} 个基因，检出显著差异表达基因 {n_sig} 个，"
                f"其中上调 {n_up} 个、下调 {n_down} 个。{top_txt}"
            )
        expert_parts = [
            f"从统计角度看，logFC 的正负方向表示对比中前者相对后者的表达变化（{contrast}）。"
            "差异基因数量反映两组样本在转录水平上的整体分离程度，应结合效应量（logFC）与校正后 "
            "p 值共同判断，避免仅依赖 p 值筛选。"
        ]
        if infer != "confirmatory" or expr != "counts":
            expert_parts.append(
                f"需要注意：当前输入为 {expr} 尺度且推断类型为 {infer}，结果应作为探索性证据，"
                "不宜直接作为确证性结论用于临床或因果推断。"
            )
        if tops:
            expert_parts.append(
                "优先关注列表前部的基因（如 " + "、".join(str(g) for g in tops[:5]) +
                "）：建议结合其在通路中的位置、表达方向与样本一致性，开展 RT-qPCR、Western blot "
                "或独立队列验证；必要时可进一步进行富集分析与 GSEA，以判断差异基因是否汇聚到"
                "特定的生物学过程或信号通路。"
            )
        else:
            expert_parts.append(
                "建议检查样本分组、批次结构与测序深度等质控信息；若差异基因较少，可结合生物学背景"
                "评估阈值与样本量，并通过富集分析寻找协同变化的通路信号。"
            )
        if warnings:
            expert_parts.append("流程提示的风险信息包括：" + "；".join(str(w) for w in warnings[:4]) + "。")
        expert = " ".join(expert_parts)
        return description, conclusion, expert

    if skill == "enrichment_analysis":
        direction = s.get("direction") or p.get("direction") or "all"
        source = s.get("gene_set_source") or p.get("gene_set_collection") or "gene_sets"
        method = s.get("method") or p.get("method") or "ORA"
        if s.get("input_kind") == "gene_list":
            base_desc = "基于用户提供的基因列表"
        else:
            base_desc = f"基于差异分析结果中的 {direction} 方向基因"
        description = (
            f"{base_desc}，使用 {method} 对 {source} 基因集进行"
            f"过表达/富集分析：入选基因 {s.get('n_selected_genes', 'NA')} 个，背景基因 "
            f"{s.get('n_background_genes', 'NA')} 个，共检验基因集 {s.get('n_pathways_tested', 'NA')} 个。"
        )
        conclusion = (
            f"在既定显著性阈值下共获得 {s.get('n_significant_pathways', 'NA')} 个显著富集通路，"
            f"最显著通路为 {s.get('top_pathway', 'NA')}。"
        )
        expert = (
            "富集分析将分散的差异基因聚合到可解释的生物学通路/功能条目上，有助于从机制层面"
            "理解表型差异。解读时应同时关注通路的富集显著性与所含差异基因数量，警惕基因集之间"
            "的重叠冗余以及背景基因集选择带来的偏差；建议结合 GSEA 或蛋白互作网络分析进行交叉验证，"
            "并对核心通路中的关键基因做实验验证。"
        )
        return description, conclusion, expert

    if skill == "gsea_prerank":
        description = (
            f"使用预排序 GSEA 对差异结果的基因排序信息进行基因集富集分析，共评估 "
            f"{s.get('n_gene_sets_tested', s.get('n_pathways_tested', 'NA'))} 个基因集，"
            f"排序基因数 {s.get('n_ranked_genes', s.get('n_genes', 'NA'))}。"
        )
        conclusion = (
            f"显著富集基因集 {s.get('n_significant_pathways', s.get('n_significant', 'NA'))} 个，"
            f"最显著基因为 {s.get('top_pathway', s.get('top_gene_set', 'NA'))}。"
        )
        expert = (
            "GSEA 不依赖人为设定的差异阈值，而是利用全转录组的排序信息检测基因集的协同偏移，"
            "适合发现整体活性变化的通路。解读时建议综合归一化富集分数（NES）、FDR 与 leading-edge "
            "基因，优先选择在独立数据或实验中可重复的基因集，并注意探索性排序指标可能带来的偏差。"
        )
        return description, conclusion, expert

    if skill == "explore_data":
        description = (
            f"对输入表达矩阵进行数据质量控制与探索性分析，共纳入 "
            f"{s.get('n_genes', 'NA')} 个基因、{s.get('n_samples', 'NA')} 个样本"
            f"（{s.get('n_groups', 'NA')} 个分组），输出样本质控指标、PCA 与分布图。"
        )
        warn_txt = f"质控共记录 {len(warnings)} 条警告。" if isinstance(warnings, list) and warnings else "质控未报告额外警告。"
        conclusion = (
            f"样本文库大小中位数为 {s.get('median_library_size', 'NA')}，"
            f"分组结构与表达分布整体{'存在需关注异常' if warnings else '较为稳定'}。{warn_txt}"
        )
        expert = (
            "数据探索是下游差异分析与建模的前提。建议重点观察 PCA 中样本是否按生物学分组聚类、"
            "是否存在离群样本或批次效应，以及各样本文库大小与检测基因数是否均衡；若发现明显批次结构，"
            "应优先考虑批次校正或纳入协变量，避免将技术变异误判为生物学差异。"
        )
        return description, conclusion, expert

    if skill == "visualize_de":
        description = (
            "基于已有差异表达结果表绘制基因排序/条形图，按显著性排序展示前 "
            f"{s.get('n_plotted', 'NA')} 个基因，并保持原始统计结果不变。"
        )
        conclusion = (
            f"可视化共涉及 {s.get('n_genes', 'NA')} 个基因，其中显著 {s.get('n_significant', 'NA')} 个"
            f"（上调 {s.get('n_up', 'NA')}，下调 {s.get('n_down', 'NA')}）。"
            + (f"当前图表主题为 {style.get('theme')}，配色为 {style.get('palette')}。" if style else "")
        )
        expert = (
            "图表展示的是差异分析结果的排序与方向，并不引入新的统计检验。用于报告或发表时，"
            "应确保图注说明对比方向、阈值与排序依据；若需强调特定基因，可在不改变统计结果的前提下"
            "动态调整标注与样式，并对图中展示的代表性基因进行独立验证。"
        )
        return description, conclusion, expert

    if skill == "deg_heatmap":
        description = (
            "基于差异表达结果与表达矩阵绘制 top 差异基因热图："
            f"输入基因 {s.get('n_genes_input', 'NA')} 个，匹配到差异结果 "
            f"{s.get('n_de_genes_matched', 'NA')} 个，实际绘制 "
            f"{s.get('n_plotted', 'NA')} 个基因（行 z-score 标准化）。"
        )
        conclusion = (
            f"按阈值筛选得到显著基因 {s.get('n_significant', 'NA')} 个"
            f"（上调 {s.get('n_up', 'NA')}，下调 {s.get('n_down', 'NA')}），"
            f"热图展示 {s.get('n_plotted', 'NA')} 个基因。"
        )
        expert = (
            "热图仅对上游差异结果做可视化展示，不重新估计统计量；解读时应结合上游差异分析的"
            "表达尺度、推断类型（探索性/确证性）与阈值，并注意图中警告信息。"
        )
        if warnings:
            expert += " 流程提示：" + "；".join(str(w) for w in warnings[:4]) + "。"
        return description, conclusion, expert

    # Generic structured fallback (still uses only present numbers)
    label = result.label
    description = (
        f"已完成{label}（技能：{skill}），"
        + ("主要参数：" + "、".join(f"{k}={_fmt_num(v)}" for k, v in list(p.items())[:6]) + "。" if p else "使用默认流程参数。")
        + f" 数据质控：{_qc_status(result.validation)}。"
    )
    conclusion = interp.summary or (
        f"{label}已完成，共生成 {len(result.artifacts)} 个结果产物。"
    )
    if interp.key_findings:
        conclusion += " " + " ".join(interp.key_findings[:3])
    expert = interp.interpretation or (
        f"该结果由固定分析流程生成，统计量与产物可追溯。建议结合实验设计、质控指标与生物学背景"
        "综合解读；如需进一步分析，可在现有结果基础上开展下游功能解析或可视化调整，无需重复计算。"
    )
    if interp.limitations:
        expert += " 需注意：" + "；".join(interp.limitations[:3]) + "。"
    if interp.suggestions:
        expert += " 后续建议：" + "；".join(interp.suggestions[:3]) + "。"
    return description, conclusion, expert


def _llm_enhance(provider: Any, result: ReportResult, narrative: tuple[str, str, str]) -> tuple[str, str, str]:
    """Optionally enrich narrative text with an LLM, keeping numbers grounded."""
    if provider is None:
        return narrative
    try:
        from bioa.agent.llm import DisabledProvider, LLMError, strip_fence

        if isinstance(provider, DisabledProvider):
            return narrative
        facts = {
            "skill": result.skill,
            "skill_label": result.label,
            "parameters": result.parameters,
            "summary": result.summary,
            "validation": result.validation,
            "artifacts": [a.get("name") for a in result.artifacts],
            "draft_description": narrative[0],
            "draft_conclusion": narrative[1],
            "draft_expert": narrative[2],
        }
        prompt = (
            "你是资深生物信息学专家。请基于提供的结构化分析结果，用专业、克制的中文撰写报告解读。"
            "只能引用 facts 中出现的数字与事实，不得编造新数字、基因名或生物学结论。"
            "返回严格 JSON：{\"description\":\"一般性描述（方法、数据与参数）\","
            "\"conclusion\":\"结论性描述（量化结果）\","
            "\"expert_interpretation\":\"专家性解读（统计学含义、生物学意义、局限与后续建议）\"}。"
        )
        raw = provider.complete_json(prompt, json.dumps(facts, ensure_ascii=False, default=str))
        data = json.loads(strip_fence(raw))
        if not isinstance(data, dict):
            return narrative
        desc = data.get("description") if isinstance(data.get("description"), str) and data["description"].strip() else narrative[0]
        conc = data.get("conclusion") if isinstance(data.get("conclusion"), str) and data["conclusion"].strip() else narrative[1]
        exp = data.get("expert_interpretation") if isinstance(data.get("expert_interpretation"), str) and data["expert_interpretation"].strip() else narrative[2]
        return desc.strip(), conc.strip(), exp.strip()
    except Exception:
        return narrative


def _style_css() -> str:
    return """
:root{--bg:#07111f;--bg2:#0b1728;--panel:#101f34;--panel2:#132741;--line:rgba(210,230,255,.12);--text:#edf5ff;--muted:#a7b8ce;--teal:#62e0d2;--blue:#8ba3ff;--violet:#c1a1ff;--gold:#e9c98a;--max:1180px;--r:22px}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:radial-gradient(ellipse at 12% 0%,rgba(69,132,190,.17),transparent 34%),radial-gradient(ellipse at 90% 12%,rgba(83,205,194,.11),transparent 28%),var(--bg);color:var(--text);font:15px/1.75 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Arial,"Noto Sans SC","PingFang SC","Microsoft YaHei",sans-serif}
a{color:inherit;text-decoration:none}
.wrap{width:min(var(--max),calc(100% - 44px));margin:auto}
.nav{position:sticky;top:0;z-index:20;background:rgba(7,17,31,.86);backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}
.navin{height:72px;display:flex;align-items:center;justify-content:space-between;gap:22px}
.brand{display:flex;align-items:center;gap:12px}
.brand b{display:block;font-size:15px;letter-spacing:.02em}
.brand small{display:block;color:var(--muted);font-size:11px}
.logo-mark{width:40px;height:40px;border-radius:13px;filter:drop-shadow(0 8px 24px rgba(98,224,210,.22))}
.logo-mark.small{width:30px;height:30px}
.links{display:flex;align-items:center;gap:22px;color:#d4e0ef;font-size:13px}
.links a:hover{color:var(--teal)}
.actions{display:flex;gap:9px;align-items:center}
.btn{display:inline-flex;align-items:center;justify-content:center;border:1px solid var(--line);padding:9px 14px;border-radius:999px;font-size:12px;font-weight:650;background:rgba(255,255,255,.03);color:var(--text)}
.btn.primary{background:linear-gradient(120deg,var(--teal),#9db3ff);color:#071522;border:0}
.hero{padding:74px 0 42px}
.eyebrow{display:inline-flex;align-items:center;gap:9px;color:#bdf5ed;background:rgba(98,224,210,.07);border:1px solid rgba(98,224,210,.2);padding:7px 12px;border-radius:99px;font-size:11px;letter-spacing:.12em;text-transform:uppercase}
.dot{width:7px;height:7px;border-radius:50%;background:var(--teal);box-shadow:0 0 0 5px rgba(98,224,210,.11)}
.hero h1{font-size:clamp(36px,5vw,58px);line-height:1.06;letter-spacing:-.045em;margin:20px 0 14px}
.gradient{background:linear-gradient(100deg,#f4fbff 5%,#83e6dc 50%,#a9b9ff 95%);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero p{font-size:16px;color:var(--muted);max-width:820px;margin:0}
.tags{display:flex;gap:8px;flex-wrap:wrap;margin-top:22px}
.tag{font-size:11px;color:#c7d7e9;border:1px solid var(--line);background:rgba(255,255,255,.024);border-radius:99px;padding:6px 10px}
.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:30px}
.metric{border:1px solid var(--line);background:linear-gradient(155deg,rgba(20,38,61,.85),rgba(11,25,43,.85));border-radius:16px;padding:16px 18px}
.metric b{display:block;font-size:24px;color:#d9f8f3;line-height:1.25}
.metric span{font-size:11px;color:var(--muted)}
section{padding:34px 0}
.sectionHead{display:flex;justify-content:space-between;gap:24px;align-items:end;margin-bottom:20px}
.kicker{font-size:10px;color:var(--teal);letter-spacing:.16em;text-transform:uppercase}
.sectionHead h2{font-size:clamp(24px,3vw,34px);line-height:1.15;letter-spacing:-.035em;margin:8px 0 0}
.sectionHead p{max-width:620px;color:var(--muted);margin:0;font-size:13px}
.card{border:1px solid var(--line);border-radius:var(--r);background:linear-gradient(155deg,rgba(20,38,61,.82),rgba(11,25,43,.86));padding:24px;margin-bottom:18px;min-width:0}
.card h3{font-size:20px;line-height:1.3;letter-spacing:-.02em;margin:0 0 8px}
.card h4{font-size:13px;color:#d7e6f6;margin:20px 0 8px;letter-spacing:.01em}
.card p{margin:0 0 10px;color:#c8d7e8;font-size:13.5px}
.card ul{margin:8px 0 0;padding-left:18px;color:#c1d0e2;font-size:13px}
.card li{margin:5px 0}
.muted{color:var(--muted)}
.metaRow{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0 14px}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:11px;border:1px solid var(--line);border-radius:99px;padding:4px 9px;color:#cfe0f2;background:rgba(255,255,255,.03)}
.pill b{color:var(--teal);font-weight:600}
.kpiGrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0 8px}
.kpi{border:1px solid var(--line);border-radius:13px;padding:12px;background:rgba(255,255,255,.025)}
.kpi b{display:block;font-size:20px;color:#dffaf5;line-height:1.3}
.kpi small{font-size:10px;color:#91a7be}
.figureGrid{display:grid;grid-template-columns:1fr;gap:14px;margin:14px 0}
.figure{border:1px solid var(--line);border-radius:16px;background:#081522;padding:14px;overflow:hidden}
.figure-frame{overflow:auto;border-radius:10px;background:#fff}
.figure-frame svg{width:100%;height:auto;display:block}
.figure-frame img{width:100%;height:auto;display:block}
.FigureTitle{font-size:11px;color:#9eb2c9;margin-top:9px;display:flex;justify-content:space-between;gap:10px}
.dataTable{width:100%;border-collapse:collapse;font-size:11px;margin-top:8px;overflow:auto;display:block}
.dataTable th{text-align:left;color:#91a8c1;font-weight:500;border-bottom:1px solid var(--line);padding:7px 6px;white-space:nowrap}
.dataTable td{padding:7px 6px;border-bottom:1px solid rgba(255,255,255,.045);color:#c9d7e7;white-space:nowrap;max-width:280px;overflow:hidden;text-overflow:ellipsis}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.subtleBox{border:1px solid var(--line);border-radius:15px;background:rgba(98,224,210,.035);padding:16px 18px}
.subtleBox.warn{background:rgba(233,201,138,.05);border-color:rgba(233,201,138,.18)}
.subtleBox h4{margin-top:0}
details{border:1px solid var(--line);border-radius:13px;padding:12px 14px;margin-top:12px;background:rgba(255,255,255,.02)}
summary{cursor:pointer;color:#bcd2e8;font-size:12px}
pre{white-space:pre-wrap;word-break:break-word;font-size:11px;line-height:1.55;color:#b8c9db;background:#081522;border:1px solid var(--line);border-radius:10px;padding:12px;overflow:auto;max-height:320px}
.footer{padding:34px 0 46px;border-top:1px solid var(--line);color:var(--muted);font-size:12px;margin-top:30px}
.footerIn{display:flex;justify-content:space-between;gap:20px;flex-wrap:wrap;align-items:center}
.disclaimer{font-size:10.5px;color:#8095ad;max-width:900px;margin-top:12px}
.footerBrand{display:flex;align-items:center;gap:10px}
@media(max-width:860px){.metrics,.kpiGrid{grid-template-columns:repeat(2,1fr)}.grid2{grid-template-columns:1fr}.links{display:none}.hero{padding-top:48px}}
@media(max-width:520px){.metrics,.kpiGrid{grid-template-columns:1fr}.wrap{width:calc(100% - 28px)}}
@media print{body{background:#fff;color:#111}.card,.metric,.kpi,.subtleBox{background:#fff;border-color:#ddd}.gradient{color:#0b3b44;-webkit-text-fill-color:initial}.nav{position:static}}
"""


def _render_result_card(index: int, result: ReportResult, interp: InterpretationResult, narrative: tuple[str, str, str]) -> str:
    description, conclusion, expert = narrative
    kpis = _kpis(result.skill, result.summary, result.parameters)
    kpi_html = "".join(
        f'<div class="kpi"><b>{_esc(v)}</b><small>{_esc(k)}</small></div>' for k, v in kpis
    )
    figs = _figure_artifacts(result)
    fig_html = ""
    if figs:
        blocks = []
        for title, path, logical in figs:
            embedded = _embed_figure(path)
            if not embedded:
                continue
            blocks.append(
                f'<div class="figure">{embedded}<div class="FigureTitle">'
                f'<span>图 {index} · {_esc(title)}</span><span>{_esc(path.name)}</span></div></div>'
            )
        if blocks:
            fig_html = "<h4>结果图表</h4>" + '<div class="figureGrid">' + "".join(blocks) + "</div>"
    preview = _preview_table(result.artifacts, result.skill)
    table_html = ""
    if preview:
        header, rows, source_name = preview
        head = "".join(f"<th>{_esc(c)}</th>" for c in header)
        body_rows = "".join(
            "<tr>" + "".join(f"<td>{_esc(c)}</td>" for c in row) + "</tr>" for row in rows
        )
        table_html = (
            f"<h4>关键结果预览</h4><table class=\"dataTable\"><thead><tr>{head}</tr></thead>"
            f"<tbody>{body_rows}</tbody></table>"
            f'<div class="muted" style="font-size:10.5px;margin-top:6px">数据来源：{_esc(source_name)}（仅供预览，完整结果见产物文件）</div>'
        )
    findings_html = ""
    if interp.key_findings:
        findings_html = "<h4>关键发现</h4><ul>" + "".join(
            f"<li>{_esc(f)}</li>" for f in interp.key_findings
        ) + "</ul>"
    limitations = list(interp.limitations or [])
    suggestions = list(interp.suggestions or [])
    lim_html = (
        '<div class="subtleBox warn"><h4>局限性与注意事项</h4><ul>'
        + "".join(f"<li>{_esc(x)}</li>" for x in limitations)
        + "</ul></div>"
    ) if limitations else ""
    sug_html = (
        '<div class="subtleBox"><h4>后续建议</h4><ul>'
        + "".join(f"<li>{_esc(x)}</li>" for x in suggestions)
        + "</ul></div>"
    ) if suggestions else ""
    params_txt = json.dumps(result.parameters, ensure_ascii=False, indent=2, default=str)
    qc_txt = json.dumps(result.validation, ensure_ascii=False, indent=2, default=str)
    meta_pills = [
        f'<span class="pill"><b>技能</b>{_esc(result.skill)}</span>',
        f'<span class="pill"><b>状态</b>{_esc(result.status)}</span>',
    ]
    if result.result_id:
        meta_pills.append(f'<span class="pill"><b>Result</b>{_esc(result.result_id)}</span>')
    if result.run_id:
        meta_pills.append(f'<span class="pill"><b>Run</b>{_esc(result.run_id)}</span>')
    if result.summary.get("method"):
        meta_pills.append(f'<span class="pill"><b>方法</b>{_esc(result.summary.get("method"))}</span>')
    if result.summary.get("contrast"):
        meta_pills.append(f'<span class="pill"><b>对比</b>{_esc(result.summary.get("contrast"))}</span>')
    return f"""
<article class="card" id="result-{_esc(result.skill)}">
  <div class="kicker">{index:02d} / ANALYSIS RESULT</div>
  <h3>{_esc(result.label)}</h3>
  <div class="metaRow">{''.join(meta_pills)}</div>
  <div class="kpiGrid">{kpi_html}</div>
  <h4>一般性描述</h4>
  <p>{_esc(description)}</p>
  {findings_html}
  {table_html}
  {fig_html}
  <h4>结论性描述</h4>
  <p>{_esc(conclusion)}</p>
  <div class="subtleBox"><h4>专家性解读</h4><p>{_esc(expert)}</p></div>
  <div class="grid2" style="margin-top:14px">{lim_html}{sug_html}</div>
  <details><summary>查看分析参数与质控详情</summary><pre>参数：\n{_esc(params_txt)}\n\n质控：\n{_esc(qc_txt)}</pre></details>
</article>"""


def build_professional_report(
    results: list[ReportResult],
    *,
    project: dict[str, Any] | None = None,
    llm: Any = None,
    title: str | None = None,
    language: str = "zh",
) -> ReportArtifact:
    project = project or {}
    generated = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    project_name = str(project.get("name") or "default")
    data_root = str(project.get("data_root") or "未绑定数据目录")
    report_title = title or f"{project_name} · 生物信息学分析结果报告"

    interpreter = ResultInterpreter()
    card_html: list[str] = []
    all_figs = 0
    all_skills: list[str] = []
    conclusions: list[str] = []
    expert_summaries: list[str] = []
    repro_rows: list[str] = []
    for idx, result in enumerate(results, start=1):
        all_skills.append(result.label)
        interp = interpreter.interpret(
            {
                "result_id": result.result_id,
                "skill_name": result.skill,
                "summary": result.summary,
                "parameters": result.parameters,
                "validation": result.validation,
                "artifacts": [{"name": a.get("name")} for a in result.artifacts],
            },
            language=language,
        )
        narrative = _narrative(result, interp)
        narrative = _llm_enhance(llm, result, narrative)
        fig_count = len(_figure_artifacts(result))
        all_figs += fig_count
        card_html.append(_render_result_card(idx, result, interp, narrative))
        conclusions.append(f"{result.label}：{narrative[1]}")
        first_sentence = narrative[2].split("。")[0]
        if first_sentence.strip():
            expert_summaries.append(f"{result.label}——{first_sentence.strip()}。")
        prov = result.provenance or {}
        repro_rows.append(
            "<tr>"
            f"<td>{_esc(result.label)}</td>"
            f"<td>{_esc(result.result_id or 'NA')}</td>"
            f"<td>{_esc(result.run_id or 'NA')}</td>"
            f"<td>{_esc(result.created_at or 'NA')}</td>"
            f"<td>{_esc((prov.get('software') or {}).get('r') if isinstance(prov.get('software'), dict) else 'NA')}</td>"
            f"<td>{_esc((prov.get('contract_sha256') or 'NA'))[:16]}</td>"
            "</tr>"
        )

    kpi_total = len(results)
    summary_paragraph = (
        f"本报告汇总了项目「{project_name}」中已完成的分析结果，共纳入 {kpi_total} 项分析任务、"
        f"{all_figs} 幅结果图表。报告中的全部数值均直接来源于已保存的结构化分析结果与产物文件，"
        "统计计算由预置技能流程确定性完成；图表样式更新仅基于既有结果重绘，不改变统计结果。"
    )
    if not results:
        summary_paragraph = "当前项目尚无已完成的分析结果。请先运行至少一个分析技能，再生成专业分析报告。"

    conclusions_html = "".join(f"<li>{_esc(c)}</li>" for c in conclusions) or "<li>暂无分析结论。</li>"
    expert_synthesis = " ".join(expert_summaries) if expert_summaries else (
        "建议先从数据质控与探索性分析开始，在确认样本分组与数据质量后开展差异表达、功能富集与可视化，"
        "并结合实验设计对关键发现进行独立验证。"
    )

    result_sections = "\n".join(card_html) if card_html else (
        '<div class="card"><h3>暂无可用于生成报告的分析结果</h3>'
        '<p class="muted">请先完成至少一个分析技能（例如数据探索、差异表达分析或富集分析）。</p></div>'
    )
    sections_nav = [
        '<a href="#summary">报告摘要</a>',
        '<a href="#results">分析结果</a>' if results else "",
        '<a href="#synthesis">综合解读</a>',
        '<a href="#reproducibility">可复现性</a>',
    ]

    content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(report_title)}</title>
<style>{_style_css()}</style>
</head>
<body>
<header class="nav"><div class="wrap navin">
  <a class="brand" href="#top">{NSFCHELP_LOGO_SVG}<span><b>NSFChelp</b><small>AI Biomedical Discovery Studio · BioA 智能分析报告</small></span></a>
  <nav class="links">{''.join(n for n in sections_nav if n)}</nav>
  <div class="actions"><span class="btn primary">BioA Report</span></div>
</div></header>
<main id="top">
<section class="hero"><div class="wrap">
  <div class="eyebrow"><i class="dot"></i>AI-POWERED BIOINFORMATICS REPORT</div>
  <h1><span class="gradient">生物信息学分析结果报告</span></h1>
  <p>{_esc(summary_paragraph)}</p>
  <div class="tags">
    <span class="tag">项目：{_esc(project_name)}</span>
    <span class="tag">生成时间：{_esc(generated)}</span>
    <span class="tag">数据目录：{_esc(data_root)}</span>
    {''.join(f'<span class="tag">{_esc(s)}</span>' for s in all_skills[:8])}
  </div>
  <div class="metrics">
    <div class="metric"><b>{kpi_total}</b><span>纳入分析结果</span></div>
    <div class="metric"><b>{all_figs}</b><span>嵌入结果图表</span></div>
    <div class="metric"><b>{len(all_skills)}</b><span>分析类型</span></div>
    <div class="metric"><b>{_esc(generated.split(' ')[0])}</b><span>报告生成日期</span></div>
  </div>
</div></section>

<section id="summary"><div class="wrap">
  <div class="sectionHead"><div><div class="kicker">01 / Executive Summary</div><h2>报告摘要</h2></div>
  <p>报告结构遵循专业科研服务交付规范：一般性描述、量化结论、专家性解读、局限性与后续建议。</p></div>
  <div class="card">
    <h3>项目与分析概览</h3>
    <p>{_esc(summary_paragraph)}</p>
    <div class="metaRow">
      <span class="pill"><b>项目</b>{_esc(project_name)}</span>
      <span class="pill"><b>数据目录</b>{_esc(data_root)}</span>
      <span class="pill"><b>生成时间</b>{_esc(generated)}</span>
    </div>
    <h4>核心结论速览</h4>
    <ul>{conclusions_html}</ul>
  </div>
</div></section>

<section id="results"><div class="wrap">
  <div class="sectionHead"><div><div class="kicker">02 / Analysis Results</div><h2>分析结果与解读</h2></div>
  <p>每项分析均包含方法描述、关键指标、结果图表、结论性描述与专家性解读。</p></div>
  {result_sections}
</div></section>

<section id="synthesis"><div class="wrap">
  <div class="sectionHead"><div><div class="kicker">03 / Expert Synthesis</div><h2>综合解读与建议</h2></div></div>
  <div class="card">
    <h3>专家综合意见</h3>
    <p>{_esc(expert_synthesis)}</p>
    <p class="muted">本报告由 BioA 固定分析流水线生成，LLM 仅用于理解、编排与解读辅助，不参与核心统计计算。
    所有生物学结论均需结合实验设计、样本来源与独立实验验证综合判断。</p>
  </div>
</div></section>

<section id="reproducibility"><div class="wrap">
  <div class="sectionHead"><div><div class="kicker">04 / Reproducibility</div><h2>可复现性信息</h2></div>
  <p>记录结果 ID、运行 ID、时间、R 版本与技能契约哈希，便于结果追溯与复现。</p></div>
  <div class="card">
    <table class="dataTable"><thead><tr><th>分析类型</th><th>Result ID</th><th>Run ID</th><th>创建时间</th><th>R 版本</th><th>契约哈希</th></tr></thead>
    <tbody>{''.join(repro_rows) or '<tr><td colspan="6">暂无记录</td></tr>'}</tbody></table>
  </div>
</div></section>
</main>
<footer class="footer"><div class="wrap">
  <div class="footerIn">
    <div class="footerBrand">{NSFCHELP_LOGO_SMALL}<div><b style="color:#eaf4ff">NSFChelp · BioA</b><div>From biological insight to experimental validation.</div></div></div>
    <div>生成时间：{_esc(generated)}</div>
  </div>
  <div class="disclaimer">免责声明：本报告基于输入数据与预置分析流程自动生成，统计结果受样本量、实验设计、数据质量与模型假设影响。
  报告中的解读与建议仅供科研参考，不构成临床诊断或治疗依据；关键结论请结合实验验证与专业判断。</div>
</div></footer>
</body></html>
"""
    from bioa.presentation.renderer_registry import FigureArtifact

    figures = {}
    for result in results:
        for title_fig, path, logical in _figure_artifacts(result):
            try:
                figures[f"{result.skill}_{logical}"] = FigureArtifact(
                    renderer=logical,
                    svg=path.read_text(encoding="utf-8") if path.suffix.lower() == ".svg" else "",
                    metadata={"path": str(path), "title": title_fig},
                )
            except OSError:
                continue
    return ReportArtifact(content=content, format="html", title=report_title, figures=figures)


class ProfessionalReportBuilder:
    def __init__(self, provider: Any | None = None):
        self.provider = provider

    def build_for_project(self, db, project, settings, *, title: str | None = None) -> ReportArtifact:
        results = collect_project_results(db, project, settings)
        return build_professional_report(
            results,
            project={"name": project.name, "data_root": project.data_root},
            llm=self.provider,
            title=title,
        )
