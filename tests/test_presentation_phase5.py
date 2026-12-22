"""Tests for Phase 5: presentation & visualization engine."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from bioa.presentation import (
    FigureManager,
    FigurePanel,
    ReportBuilder,
    ResultInterpreter,
    StyleSpec,
    default_registry,
    resolve_style,
)
from bioa.results import AnalysisResult, ArtifactRecord


def _write(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    path.write_text("\n".join([",".join(header)] + [",".join(r) for r in rows]) + "\n", encoding="utf-8")
    return path


def _de_result(tmp_path: Path) -> AnalysisResult:
    de = _write(
        tmp_path / "DE_result.csv",
        ["gene", "logFC", "pvalue", "padj"],
        [
            ["TP53", "2.5", "1e-6", "1e-4"],
            ["EGFR", "1.8", "1e-5", "5e-4"],
            ["MYC", "3.0", "1e-7", "2e-5"],
            ["BRCA1", "-2.1", "2e-5", "1e-3"],
            ["ACTB", "0.1", "0.5", "0.9"],
            ["GAPDH", "-0.2", "0.6", "0.95"],
            ["CDK4", "0.3", "0.4", "0.8"],
        ],
    )
    summary = {
        "method": "limma-voom", "contrast": "treated_vs_control",
        "expression_type": "tpm", "inference_type": "exploratory",
        "n_tested": 7, "n_significant": 4, "n_up": 3, "n_down": 1,
    }
    art = ArtifactRecord.from_file("de_result", de, kind="table")
    return AnalysisResult(
        result_id="res-de-1", project_id="p", skill_name="differential_expression",
        skill_version="0.1.0", status="SUCCESS", dataset_id="ds-1",
        parameters={"contrast": "treated_vs_control", "padj_cutoff": 0.05, "lfc_cutoff": 1.0,
                    "expression_type": "tpm", "method": "limma"},
        summary=summary, outputs={"de_result": "outputs/DE_result.csv"}, artifacts=[art],
        validation={
            "input_qc": {"ok": True, "issues": [{"severity": "WARNING", "message": "非 counts 尺度"}]},
            "output_qc": {"ok": True, "issues": []},
        },
        provenance={"input_hashes": {"counts": "abc"}, "output_hashes": {"de_result": "def"},
                    "software": {"python": "3.13"}, "contract_sha256": "xyz",
                    "llm": {"provider": "test", "model": "m"}},
    )


def _matrix(tmp_path: Path, name: str = "expr.csv") -> Path:
    return _write(
        tmp_path / name,
        ["gene", "S1", "S2", "S3", "S4"],
        [
            ["TP53", "100", "110", "20", "25"],
            ["EGFR", "50", "55", "200", "210"],
            ["MYC", "300", "310", "80", "90"],
            ["ACTB", "1000", "1100", "950", "980"],
            ["GAPDH", "500", "520", "480", "490"],
            ["BRCA1", "30", "35", "300", "320"],
        ],
    )


def test_style_spec_presets_and_overrides():
    st = resolve_style({"theme": "nature", "font_size": 18, "highlight_genes": ["TP53"]})
    assert st["theme"] == "nature"
    assert st["font_size"] == 18
    assert st["up"].startswith("#")
    assert st["highlight_genes"] == ["TP53"]
    dark = resolve_style({"theme": "nature", "background": "dark"})
    assert dark["background"] == "#1E1E1E"
    with pytest.raises(ValueError):
        StyleSpec(theme="not_a_theme")
    with pytest.raises(ValueError):
        StyleSpec(palette="not_a_palette")


def test_volcano_render_metadata_highlights_and_style_only_rerender(tmp_path):
    result = _de_result(tmp_path)
    reg = default_registry()
    fig = reg.render("volcano", result, style={"theme": "nature", "highlight_genes": ["TP53", "EGFR"]})
    svg = fig.svg
    assert svg.startswith("<?xml")
    assert "Volcano Plot" in svg
    assert "TP53" in svg and "EGFR" in svg
    assert fig.metadata["n_up"] == 3 and fig.metadata["n_down"] == 1
    assert fig.metadata["n_not_significant"] == 3
    assert fig.metadata["padj_cutoff"] == 0.05
    assert fig.metadata["highlight_genes"] == ["TP53", "EGFR"]
    file_before = hashlib.sha256(Path(result.artifacts[0].file_path).read_bytes()).hexdigest()
    fig2 = reg.render("volcano", result, style={"theme": "lancet", "highlight_genes": ["MYC"]})
    file_after = hashlib.sha256(Path(result.artifacts[0].file_path).read_bytes()).hexdigest()
    assert file_before == file_after  # no analysis re-run / data unchanged
    assert fig2.svg != fig.svg
    assert fig2.metadata["n_up"] == 3 and fig2.metadata["n_down"] == 1
    assert "MYC" in fig2.svg
    assert fig2.style["theme"] == "lancet"


def test_volcano_validate_rejects_missing_columns(tmp_path):
    bad = _write(tmp_path / "bad.csv", ["gene", "x"], [["TP53", "1"]])
    with pytest.raises(ValueError):
        default_registry().render("volcano", bad)


def test_all_renderers_produce_svg_and_metadata(tmp_path):
    reg = default_registry()
    matrix = _matrix(tmp_path)
    # heatmap / ma / pca / boxplot consume matrix or DE table
    h = reg.render("heatmap", matrix, params={"top_n": 5})
    assert h.metadata["renderer"] == "heatmap" and h.metadata["n_cols"] == 4
    assert "<svg" in h.svg
    pca = reg.render("pca", matrix)
    assert pca.metadata["renderer"] == "pca"
    assert pca.metadata["pc1_variance_explained"] + pca.metadata["pc2_variance_explained"] <= 100.0001
    assert len(pca.metadata["coordinates"]) == 4
    box = reg.render("boxplot", matrix)
    assert box.metadata["n_groups"] == 4
    de_result = _de_result(tmp_path)
    ma = reg.render("ma_plot", de_result)
    assert ma.metadata["renderer"] == "ma_plot"

    surv = _write(tmp_path / "surv.csv", ["sample", "time", "event", "group"],
                  [["A", "5", "1", "high"], ["B", "10", "0", "high"],
                   ["C", "8", "1", "low"], ["D", "12", "0", "low"],
                   ["E", "15", "1", "low"], ["F", "20", "0", "high"]])
    s = reg.render("survival_plot", surv)
    assert "high" in s.svg and "low" in s.svg
    assert set(s.metadata["groups"]) == {"high", "low"}

    roc = _write(tmp_path / "roc.csv", ["sample", "label", "score"],
                 [["a", "1", "0.95"], ["b", "1", "0.85"], ["c", "1", "0.7"],
                  ["d", "0", "0.3"], ["e", "0", "0.2"], ["f", "0", "0.1"]])
    r = reg.render("roc_plot", roc)
    assert r.metadata["auc"] == pytest.approx(1.0)

    enr = _write(tmp_path / "enr.csv", ["term", "pvalue", "padj", "count"],
                 [["T cell activation", "1e-8", "1e-6", "12"],
                  ["Apoptosis", "1e-4", "1e-2", "8"]])
    e = reg.render("enrichment_plot", enr)
    assert e.metadata["terms"][0]["term"] == "T cell activation"
    assert "Apoptosis" in e.svg

    gsea_bar = _write(tmp_path / "gsea.csv", ["term", "NES", "pvalue"],
                      [["Interferon", "2.1", "0.001"], ["Cell cycle", "-1.8", "0.01"]])
    gb = reg.render("gsea_plot", gsea_bar)
    assert len(gb.metadata["terms"]) == 2
    gsea_line = _write(tmp_path / "running.csv", ["gene", "metric"],
                       [["G1", "0.1"], ["G2", "0.5"], ["G3", "0.3"], ["G4", "-0.2"]])
    gl = reg.render("gsea_plot", gsea_line)
    assert gl.metadata["n_points"] == 4

    net = _write(tmp_path / "net.csv", ["source", "target", "weight"],
                 [["TP53", "MDM2", "0.9"], ["TP53", "BAX", "0.8"], ["MDM2", "BAX", "0.4"]])
    n = reg.render("network_plot", net)
    assert n.metadata["n_nodes"] == 3 and n.metadata["n_edges"] == 3


def test_figure_manager_composition_and_export(tmp_path):
    result = _de_result(tmp_path)
    manager = FigureManager()
    fig_a = manager.render(result, "volcano", style={"theme": "nature"})
    fig_b = manager.render(result, "ma_plot", style={"theme": "nature"})
    comp = manager.compose(
        [FigurePanel("A", fig_a), FigurePanel("B", fig_b)],
        style={"theme": "nature"}, cols=2, title="Figure 1",
    )
    assert comp.renderer == "composition"
    assert comp.svg.count("<svg") >= 3  # root + nested panels
    assert ">A<" in comp.svg and ">B<" in comp.svg
    assert "Figure 1" in comp.svg
    assert [p["label"] for p in comp.metadata["panels"]] == ["A", "B"]
    assert fig_a.metadata["source_result_id"] == "res-de-1"
    paths = fig_a.export(tmp_path / "figs", name="volcano", formats=["svg"])
    assert Path(paths["svg"]).is_file()


def test_result_interpreter_uses_only_result_numbers(tmp_path):
    result = _de_result(tmp_path)
    interp = ResultInterpreter().interpret(result)
    assert interp.result_id == "res-de-1"
    assert interp.statistics["n_tested"] == 7
    assert interp.statistics["n_significant"] == 4
    assert interp.statistics["n_up"] == 3
    assert any("7" in f for f in interp.key_findings)
    assert any("4" in f for f in interp.key_findings)
    assert any("limma-voom" in f for f in interp.key_findings)
    assert any("探索性" in x for x in interp.limitations)
    assert any("非 counts" in x for x in interp.limitations)
    assert any("enrichment_analysis" in s for s in interp.suggestions)
    # generic result without summary still yields structured interpretation
    generic = {"result_id": "res-2", "skill_name": "explore_data", "summary": {},
               "artifacts": [{"name": "qc_report"}], "validation": {}}
    g = ResultInterpreter().interpret(generic)
    assert g.skill == "explore_data"
    assert any("qc_report" in f for f in g.key_findings)


def test_report_builder_sections_figures_and_reproducibility(tmp_path):
    result = _de_result(tmp_path)
    interp = ResultInterpreter().interpret(result)
    fig = default_registry().render("volcano", result, style={"theme": "nature"})
    builder = ReportBuilder()
    artifact = builder.build(result, research_question="药物处理后的差异表达基因有哪些？",
                             interpretation=interp, figures={"volcano": fig}, fmt="markdown")
    text = artifact.content
    for section in (
        "1. Research Question", "2. Input Dataset", "3. Data QC", "4. Methodology",
        "5. Statistical Parameters", "6. Main Results", "7. Visualization",
        "8. Interpretation", "9. Limitations", "10. Reproducibility Information",
    ):
        assert section in text
    assert "药物处理后的差异表达基因有哪些？" in text
    assert "limma-voom" in text
    assert "{{FIGURE:volcano}}" in text
    md_path = artifact.save(tmp_path / "out" / "report.md")
    saved = md_path.read_text(encoding="utf-8")
    assert "{{FIGURE:volcano}}" not in saved
    assert (tmp_path / "out" / "report_figures" / "volcano.svg").is_file()
    assert "![volcano]" in saved
    html_artifact = builder.build(result, interpretation=interp, figures={"volcano": fig}, fmt="html")
    html_path = html_artifact.save(tmp_path / "out" / "report.html")
    html_text = html_path.read_text(encoding="utf-8")
    assert "<h2>10. Reproducibility Information</h2>" in html_text
    assert "<svg" in html_text
    assert "res-de-1" in html_text
