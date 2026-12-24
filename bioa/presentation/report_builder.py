"""Structured research report builder (Roadmap Phase 5.6).

Sections: Research Question, Input Dataset, Data QC, Methodology, Statistical
Parameters, Main Results, Visualization, Interpretation, Limitations,
Reproducibility Information.  All numbers come from the AnalysisResult /
InterpretationResult; the builder never fabricates statistics.
"""

from __future__ import annotations

import html as _html
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.presentation.renderer_registry import FigureArtifact
from bioa.presentation.result_interpreter import InterpretationResult, ResultInterpreter


@dataclass
class ReportArtifact:
    content: str
    format: str
    title: str
    figures: dict[str, FigureArtifact] = field(default_factory=dict)

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        content = self.content
        fig_dir = target.parent / f"{target.stem}_figures"
        for name, fig in self.figures.items():
            if self.format == "html":
                content = content.replace(f"{{{{FIGURE:{name}}}}}", fig.svg)
            else:
                fig_dir.mkdir(parents=True, exist_ok=True)
                fig_path = fig_dir / f"{name}.svg"
                fig_path.write_text(fig.svg, encoding="utf-8")
                rel = fig_path.relative_to(target.parent).as_posix()
                content = content.replace(f"{{{{FIGURE:{name}}}}}", f"![{name}]({rel})")
        for name in list(self.figures):
            content = content.replace(f"{{{{FIGURE:{name}}}}}", "")
        target.write_text(content, encoding="utf-8")
        return target


class ReportBuilder:
    def __init__(self, interpreter: ResultInterpreter | None = None):
        self.interpreter = interpreter or ResultInterpreter()

    def build(
        self,
        result: Any,
        *,
        research_question: str | None = None,
        interpretation: InterpretationResult | None = None,
        figures: dict[str, FigureArtifact] | None = None,
        fmt: str = "markdown",
        title: str | None = None,
        language: str = "zh",
    ) -> ReportArtifact:
        fmt = "html" if fmt.lower() in ("html", "htm") else "markdown"
        interp = interpretation or self.interpreter.interpret(result, language=language)
        figures = dict(figures or {})

        def get(attr: str, default: Any = None) -> Any:
            if isinstance(result, dict):
                return result.get(attr, default)
            return getattr(result, attr, default)

        skill = get("skill_name", "") or get("skill", "")
        result_id = get("result_id")
        created = get("created_at")
        params = get("parameters", {}) or {}
        summary = get("summary", {}) or {}
        validation = get("validation", {}) or {}
        artifacts = get("artifacts", []) or []
        provenance = get("provenance", {}) or {}
        dataset_id = get("dataset_id")
        title = title or f"BioA Analysis Report — {skill}"

        input_qc = validation.get("input_qc") or {}
        output_qc = validation.get("output_qc") or {}
        qc_lines: list[str] = []
        for label, qc in (("Pre-analysis QC", input_qc), ("Post-analysis QC", output_qc)):
            if not qc:
                continue
            status = "PASS" if qc.get("ok", True) else "BLOCKED"
            qc_lines.append(f"- {label}: {status}")
            for issue in qc.get("issues") or []:
                qc_lines.append(f"  - [{issue.get('severity')}] {issue.get('message')}")
        if not qc_lines:
            qc_lines.append("- No QC report recorded for this result.")

        art_lines: list[str] = []
        for a in artifacts:
            if isinstance(a, dict):
                name, atype, csum = a.get("name"), a.get("artifact_type"), a.get("checksum")
            else:
                name = getattr(a, "name", None)
                atype = getattr(a, "artifact_type", None)
                atype = atype.value if hasattr(atype, "value") else atype
                csum = getattr(a, "checksum", None)
            art_lines.append(f"- {name} ({atype}) — sha256 `{str(csum)[:16] if csum else 'NA'}...`")

        repro = {
            "skill": skill,
            "skill_version": get("skill_version"),
            "result_id": result_id,
            "run_id": get("run_id"),
            "dataset_id": dataset_id,
            "upstream_result_ids": get("upstream_result_ids") or [],
            "created_at": created,
            "input_hashes": provenance.get("input_hashes"),
            "output_hashes": provenance.get("output_hashes"),
            "software": provenance.get("software"),
            "llm": provenance.get("llm"),
            "contract_sha256": provenance.get("contract_sha256"),
        }

        sections: list[tuple[str, list[str]]] = [
            ("1. Research Question", [research_question or f"执行 {skill} 分析任务。"]),
            ("2. Input Dataset", [
                f"- Dataset ID: {dataset_id or 'NA'}",
                f"- Input hashes: `{json.dumps(provenance.get('input_hashes') or {}, ensure_ascii=False)}`",
            ]),
            ("3. Data QC", qc_lines),
            ("4. Methodology", [
                f"- Skill: {skill} (v{get('skill_version') or 'NA'})",
                "- 核心统计由固定技能脚本执行；LLM 仅参与理解、编排与解读。",
                f"- Summary: `{json.dumps(summary, ensure_ascii=False)}`",
            ]),
            ("5. Statistical Parameters", [f"- `{k}` = {v}" for k, v in params.items()] or ["- None"]),
            ("6. Main Results", [
                f"- {interp.summary}",
                *[f"- {f}" for f in interp.key_findings],
                *(["- Artifacts:"] + ["  " + a for a in art_lines] if art_lines else []),
            ]),
            ("7. Visualization", [f"{{{{FIGURE:{name}}}}}" for name in figures] or ["- 未附加图表。"]),
            ("8. Interpretation", [interp.interpretation]),
            ("9. Limitations", [f"- {x}" for x in interp.limitations]),
            ("10. Reproducibility Information", [
                "```json", json.dumps(repro, ensure_ascii=False, indent=2), "```",
            ]),
            ("11. 一般性描述与结论性描述", [
                interp.summary,
                *[f"- {f}" for f in interp.key_findings],
            ]),
            ("12. 专家性解读", [
                interp.interpretation,
                *[f"- 建议：{s}" for s in interp.suggestions],
            ]),
        ]

        if fmt == "html":
            from bioa.presentation.professional_report import _style_css, NSFCHELP_LOGO_SVG

            body: list[str] = []
            for heading, lines in sections:
                body.append(f'<article class="card"><h2>{_html.escape(heading)}</h2>')
                buf: list[str] = []
                in_code = False
                for line in lines:
                    if line.strip() == "```json":
                        if buf:
                            body.append("<ul>" + "".join(f"<li>{_html.escape(b)}</li>" for b in buf) + "</ul>")
                            buf = []
                        in_code = True
                        continue
                    if line.strip() == "```" and in_code:
                        in_code = False
                        continue
                    if in_code:
                        body.append(f"<pre>{_html.escape(line)}</pre>")
                    elif line.startswith("{{FIGURE:"):
                        body.append(line)
                    else:
                        buf.append(line.lstrip("- ").replace("`", ""))
                if buf:
                    body.append("<ul>" + "".join(f"<li>{_html.escape(b)}</li>" for b in buf) + "</ul>")
                body.append("</article>")
            generated = __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M")
            content = (
                "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width, initial-scale=1'>"
                f"<title>{_html.escape(title)}</title>"
                f"<style>{_style_css()}</style>"
                "</head><body>"
                "<header class='nav'><div class='wrap navin'>"
                f"<a class='brand' href='#top'>{NSFCHELP_LOGO_SVG}<span><b>NSFChelp</b>"
                "<small>AI Biomedical Discovery Studio · BioA 分析报告</small></span></a>"
                "<div class='actions'><span class='btn primary'>BioA Report</span></div>"
                "</div></header>"
                "<main id='top'><section class='hero'><div class='wrap'>"
                "<div class='eyebrow'><i class='dot'></i>AI-POWERED BIOINFORMATICS REPORT</div>"
                f"<h1><span class='gradient'>{_html.escape(title)}</span></h1>"
                f"<p>本报告由 BioA 固定技能流程生成：统计结果可追溯，图表样式调整不重新运行统计分析。"
                f" 生成时间：{_html.escape(generated)}</p></div></section>"
                "<section><div class='wrap'>" + "\n".join(body) + "</div></section></main>"
                "<footer class='footer'><div class='wrap'><div class='footerIn'>"
                "<div class='footerBrand'><span><b style='color:#eaf4ff'>NSFChelp · BioA</b>"
                "<div>From biological insight to experimental validation.</div></span></div>"
                f"<div>生成时间：{_html.escape(generated)}</div></div>"
                "<div class='disclaimer'>本报告由自动化分析流程生成，解读仅供科研参考，不构成临床诊断或治疗依据。</div>"
                "</div></footer></body></html>\n"
            )
        else:
            parts = [f"# {title}", ""]
            for heading, lines in sections:
                parts.append(f"## {heading}")
                parts.extend(lines)
                parts.append("")
            content = "\n".join(parts)
        return ReportArtifact(content=content, format=fmt, title=title, figures=figures)
