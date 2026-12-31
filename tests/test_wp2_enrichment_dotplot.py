"""WP2-C3: enrichment dotplot adapter, renderer, operations and service flow."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, Visualization, VisualizationVersion
from bioa.presentation.renderer_registry import default_registry
from bioa.presentation.renderers.enrichment_dotplot import (
    EnrichmentDotplotRenderer,
)
from bioa.presentation.renderers.enrichment_plot import EnrichmentPlotRenderer
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization import (
    VISUALIZATION_SPEC_SCHEMA_VERSION,
    VisualizationAnnotations,
    VisualizationDataIntegrityError,
    VisualizationDataRef,
    VisualizationIntent,
    VisualizationOperation,
    VisualizationPatchError,
    VisualizationSpec,
    VisualizationSpecError,
    apply_intent,
    apply_patch,
    apply_visualization_intent,
    allowed_patch_paths,
    create_visualization_from_result,
    export_visualization,
    parse_visualization_intent,
    restore_visualization_version,
    spec_issues,
    validate_patch,
    validate_visualization_spec,
)
from bioa.visualization.data import (
    ADAPTER_VERSION,
    ChartAdapter,
    EnrichmentDotplotAdapter,
    VisualizationData,
)
from bioa.visualization.errors import VisualizationStaleError
from bioa.visualization.publication import (
    STAGING_DIRNAME,
    VISUALIZATIONS_DIRNAME,
    canonical_artifact_path,
)
from bioa.visualization.registry import (
    get_chart_registration,
    supported_visualization_charts,
)
from bioa.visualization.versioning import (
    get_current_version,
    list_versions,
    version_spec,
)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'enrichment.db'}")
    try:
        migrate_database(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        session = Session()
        session.add(Project(id="p1", name="P1"))
        session.commit()
        try:
            yield session
        finally:
            session.close()
    finally:
        engine.dispose()


_HEADER = ("pathway", "n_genes", "fold_enrichment", "padj")
_ROWS = [
    ("Pathway A", 12, 3.5, 0.001),
    ("Pathway B", 8, 2.1, 0.02),
    ("Pathway C", 25, 5.0, 0.0005),
    ("Pathway D", 4, 1.2, 0.2),
    ("Pathway E", 15, 4.2, 0.01),
]


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _file_state(source) -> tuple[bytes, str]:
    data = Path(source.artifact_path).read_bytes()
    return data, hashlib.sha256(data).hexdigest()


def _source(
    tmp_path: Path,
    rows,
    header=_HEADER,
    *,
    result_id: str = "res-enrichment-1",
    artifact_name: str = "enrichment_result",
    file_name: str = "enrichment_result.csv",
):
    root = Path(tmp_path) / f"src-{result_id}-{artifact_name}-{len(rows)}"
    root.mkdir(parents=True, exist_ok=True)
    path = root / file_name
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(list(header))
        for row in rows:
            writer.writerow(["" if value is None else value for value in row])
    artifact = ArtifactRecord.from_file(artifact_name, path)
    result = AnalysisResult(
        result_id=result_id,
        project_id="p1",
        skill_name="enrichment_analysis",
        summary={},
        parameters={},
        artifacts=[artifact],
    )
    data = path.read_bytes()
    return SimpleNamespace(
        result=result,
        artifact=artifact,
        artifact_path=path,
        sha256="sha256:" + hashlib.sha256(data).hexdigest(),
    )


def _spec(source, *, filters=None, annotations=None, chart_type="enrichment_dotplot"):
    return VisualizationSpec(
        analysis_result_id=source.result.result_id,
        chart_type=chart_type,
        data_ref=VisualizationDataRef(
            artifact_id=source.artifact.artifact_id,
            content_hash=source.sha256,
            name=source.artifact.name,
        ),
        filters=filters or {},
        annotations=annotations or {},
    )


def _table(rows, header=_HEADER):
    return list(header), [
        ["" if value is None else str(value) for value in row] for row in rows
    ]


def _svg_texts(svg: str) -> list[str]:
    return [
        unescape(match)
        for match in re.findall(r"<text\b[^>]*>([^<]*)</text>", svg)
    ]


def _svg_circles(svg: str) -> list[dict[str, str]]:
    return [
        dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        for tag in re.findall(r"<circle\b[^>]*/>", svg)
    ]


def _svg_metadata(svg: str) -> dict[str, Any]:
    raw = svg.split("<!-- bioa-metadata: ", 1)[1].split(" -->", 1)[0]
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


def test_enrichment_adapter_contract_validation_and_aliases(tmp_path):
    adapter = EnrichmentDotplotAdapter()
    assert isinstance(adapter, ChartAdapter)
    assert adapter.chart_type == "enrichment_dotplot"
    assert adapter.adapter_version == ADAPTER_VERSION == "bioa.viz_adapter/v1"

    source = _source(tmp_path, _ROWS)
    before_bytes, before_hash = _file_state(source)
    assert adapter.validate(source, _spec(source)) == []

    data = adapter.load(source, _spec(source))
    assert isinstance(data, VisualizationData)
    assert data.chart_type == "enrichment_dotplot"
    assert data.adapter_version == ADAPTER_VERSION
    assert data.header == _HEADER
    header, rows = data.to_table()
    assert header == list(_HEADER)
    # Sorted deterministically by padj asc, fold_enrichment desc, pathway asc.
    assert [row[0] for row in rows] == [
        "Pathway C",
        "Pathway A",
        "Pathway E",
        "Pathway B",
        "Pathway D",
    ]

    meta = data.metadata
    expected_keys = {
        "adapter_version",
        "source_sha256",
        "source_path",
        "display_filters",
        "n_total",
        "n_visible",
        "n_filtered_out",
        "n_invalid_rows_skipped",
        "max_padj",
        "min_gene_count",
        "top_n",
        "columns",
        "terms",
    }
    assert expected_keys <= set(meta)
    assert meta["adapter_version"] == ADAPTER_VERSION
    assert meta["source_sha256"] == source.sha256
    assert meta["source_path"] == str(source.artifact_path)
    assert meta["display_filters"] == {}
    assert meta["n_total"] == 5
    assert meta["n_visible"] == 5
    assert meta["n_filtered_out"] == 0
    assert meta["n_invalid_rows_skipped"] == 0
    assert meta["max_padj"] is None
    assert meta["min_gene_count"] is None
    assert meta["top_n"] is None
    assert meta["columns"] == {
        "pathway": "pathway",
        "n_genes": "n_genes",
        "fold_enrichment": "fold_enrichment",
        "padj": "padj",
    }
    assert meta["terms"] == [
        {
            "pathway": "Pathway C",
            "n_genes": 25,
            "fold_enrichment": 5.0,
            "padj": 0.0005,
        },
        {
            "pathway": "Pathway A",
            "n_genes": 12,
            "fold_enrichment": 3.5,
            "padj": 0.001,
        },
        {
            "pathway": "Pathway E",
            "n_genes": 15,
            "fold_enrichment": 4.2,
            "padj": 0.01,
        },
        {
            "pathway": "Pathway B",
            "n_genes": 8,
            "fold_enrichment": 2.1,
            "padj": 0.02,
        },
        {
            "pathway": "Pathway D",
            "n_genes": 4,
            "fold_enrichment": 1.2,
            "padj": 0.2,
        },
    ]
    assert _file_state(source) == (before_bytes, before_hash)

    # Lenient documented aliases: term/description, gene_count/n_overlap, fdr/qvalue.
    alias_source = _source(
        tmp_path,
        [("Term X", 7, 2.2, 0.03), ("Term Y", 9, 3.3, 0.01)],
        header=("term", "gene_count", "fold_enrichment", "fdr"),
        result_id="res-enrichment-alias",
    )
    alias_data = adapter.load(alias_source, _spec(alias_source))
    assert alias_data.metadata["columns"] == {
        "pathway": "term",
        "n_genes": "gene_count",
        "fold_enrichment": "fold_enrichment",
        "padj": "fdr",
    }
    assert [row[0] for row in alias_data.rows] == ["Term Y", "Term X"]

    description_source = _source(
        tmp_path,
        [("Description X", 5, 1.8, 0.04)],
        header=("description", "n_overlap", "fold_enrichment", "qvalue"),
        result_id="res-enrichment-desc",
    )
    description_data = adapter.load(
        description_source, _spec(description_source)
    )
    assert description_data.metadata["columns"] == {
        "pathway": "description",
        "n_genes": "n_overlap",
        "fold_enrichment": "fold_enrichment",
        "padj": "qvalue",
    }
    assert description_data.metadata["terms"][0]["n_genes"] == 5


def test_enrichment_adapter_missing_columns_and_empty_source_errors(tmp_path):
    adapter = EnrichmentDotplotAdapter()
    missing_pathway = _source(
        tmp_path,
        [(10, 2.5, 0.01)],
        header=("n_genes", "fold_enrichment", "padj"),
        result_id="res-missing-pathway",
    )
    issues = adapter.validate(missing_pathway, _spec(missing_pathway))
    assert any("pathway" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(missing_pathway, _spec(missing_pathway))

    missing_count = _source(
        tmp_path,
        [("Pathway A", 2.5, 0.01)],
        header=("pathway", "fold_enrichment", "padj"),
        result_id="res-missing-count",
    )
    issues = adapter.validate(missing_count, _spec(missing_count))
    assert any("n_genes" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(missing_count, _spec(missing_count))

    missing_fold = _source(
        tmp_path,
        [("Pathway A", 10, 0.01)],
        header=("pathway", "n_genes", "padj"),
        result_id="res-missing-fold",
    )
    issues = adapter.validate(missing_fold, _spec(missing_fold))
    assert any("fold" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(missing_fold, _spec(missing_fold))

    missing_padj = _source(
        tmp_path,
        [("Pathway A", 10, 2.5)],
        header=("pathway", "n_genes", "fold_enrichment"),
        result_id="res-missing-padj",
    )
    issues = adapter.validate(missing_padj, _spec(missing_padj))
    assert any(
        "padj" in issue.lower() or "fdr" in issue.lower() for issue in issues
    )
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(missing_padj, _spec(missing_padj))

    no_rows = _source(tmp_path, [], result_id="res-no-rows")
    issues = adapter.validate(no_rows, _spec(no_rows))
    assert issues and any("no valid" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(no_rows, _spec(no_rows))

    missing_file = SimpleNamespace(
        result=no_rows.result,
        artifact=no_rows.artifact,
        artifact_path=Path(tmp_path) / "does-not-exist.csv",
        sha256="sha256:" + "0" * 64,
    )
    issues = adapter.validate(missing_file, _spec(no_rows))
    assert issues and any("unable to read" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(missing_file, _spec(no_rows))


def test_enrichment_adapter_skips_invalid_rows_and_counts_skipped(tmp_path):
    adapter = EnrichmentDotplotAdapter()
    rows = [
        ("Good One", 10, 2.0, 0.01),
        ("", 10, 2.0, 0.01),
        ("Bad Count", "NA", 2.0, 0.01),
        ("Negative Count", -1, 2.0, 0.01),
        ("Fractional Count", 2.5, 2.0, 0.01),
        ("Infinite Fold", 10, "inf", 0.01),
        ("Negative Fold", 10, -1.0, 0.01),
        ("NaN Padj", 10, 2.0, "NaN"),
        ("Padj Too High", 10, 2.0, 1.2),
        ("Non Numeric Fold", 10, "abc", 0.01),
        ("Good Two", "12.0", "3.0", "0.05"),
    ]
    source = _source(tmp_path, rows, result_id="res-invalid-rows")
    before_bytes, before_hash = _file_state(source)
    data = adapter.load(source, _spec(source))
    assert data.metadata["n_total"] == 2
    assert data.metadata["n_visible"] == 2
    assert data.metadata["n_filtered_out"] == 0
    assert data.metadata["n_invalid_rows_skipped"] == 9
    assert [row[0] for row in data.rows] == ["Good One", "Good Two"]
    assert data.metadata["terms"][1]["n_genes"] == 12
    assert _file_state(source) == (before_bytes, before_hash)

    all_invalid = _source(
        tmp_path,
        [("", 10, 2.0, 0.01), ("Bad", "NA", "NA", "NA")],
        result_id="res-all-invalid",
    )
    issues = adapter.validate(all_invalid, _spec(all_invalid))
    assert issues and any("no valid" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(all_invalid, _spec(all_invalid))


def test_enrichment_adapter_display_filters_individual_combined_and_order(tmp_path):
    adapter = EnrichmentDotplotAdapter()
    rows = [
        ("P1", 10, 5.0, 0.001),
        ("P2", 5, 4.0, 0.02),
        ("P3", 20, 3.0, 0.005),
        ("P4", 3, 6.0, 0.01),
        ("P5", 15, 2.0, 0.001),
    ]
    source = _source(tmp_path, rows, result_id="res-filters")
    before_bytes, before_hash = _file_state(source)

    def _load(display_only):
        return adapter.load(
            source, _spec(source, filters={"display_only": display_only})
        )

    max_only = _load({"max_padj": 0.01})
    assert [row[0] for row in max_only.rows] == ["P1", "P5", "P3", "P4"]
    assert max_only.metadata["n_total"] == 5
    assert max_only.metadata["n_visible"] == 4
    assert max_only.metadata["n_filtered_out"] == 1
    assert max_only.metadata["display_filters"] == {"max_padj": 0.01}
    assert max_only.metadata["max_padj"] == 0.01

    min_only = _load({"min_gene_count": 10})
    assert [row[0] for row in min_only.rows] == ["P1", "P5", "P3"]
    assert min_only.metadata["n_total"] == 5
    assert min_only.metadata["n_visible"] == 3
    assert min_only.metadata["n_filtered_out"] == 2
    assert min_only.metadata["display_filters"] == {"min_gene_count": 10}
    assert min_only.metadata["min_gene_count"] == 10

    top_only = _load({"top_n": 2})
    assert [row[0] for row in top_only.rows] == ["P1", "P5"]
    assert top_only.metadata["n_total"] == 5
    assert top_only.metadata["n_visible"] == 2
    assert top_only.metadata["n_filtered_out"] == 3
    assert top_only.metadata["display_filters"] == {"top_n": 2}
    assert top_only.metadata["top_n"] == 2

    combined = _load(
        {"max_padj": 0.01, "min_gene_count": 10, "top_n": 2}
    )
    assert [row[0] for row in combined.rows] == ["P1", "P5"]
    assert combined.metadata["n_total"] == 5
    assert combined.metadata["n_visible"] == 2
    assert combined.metadata["n_filtered_out"] == 3
    assert combined.metadata["display_filters"] == {
        "max_padj": 0.01,
        "min_gene_count": 10,
        "top_n": 2,
    }
    assert combined.metadata["max_padj"] == 0.01
    assert combined.metadata["min_gene_count"] == 10
    assert combined.metadata["top_n"] == 2
    assert [t["pathway"] for t in combined.metadata["terms"]] == ["P1", "P5"]
    assert _file_state(source) == (before_bytes, before_hash)

    # Tie-breakers: padj asc, fold_enrichment desc, pathway name asc.
    tie_source = _source(
        tmp_path,
        [
            ("Zeta", 10, 2.0, 0.01),
            ("Beta", 10, 3.0, 0.01),
            ("Alpha", 10, 2.0, 0.01),
        ],
        result_id="res-ties",
    )
    tie = adapter.load(tie_source, _spec(tie_source))
    assert [row[0] for row in tie.rows] == ["Beta", "Alpha", "Zeta"]

    # Invalid filter values are reported by adapter validation as well.
    bad_cases = [
        {"max_padj": "0.1"},
        {"max_padj": float("nan")},
        {"max_padj": 1.5},
        {"max_padj": True},
        {"min_gene_count": -1},
        {"min_gene_count": 1.0},
        {"min_gene_count": True},
        {"top_n": 0},
        {"top_n": 1.5},
        {"top_n": True},
    ]
    for display_only in bad_cases:
        bad_spec = _spec(source, filters={"display_only": display_only})
        issues = adapter.validate(source, bad_spec)
        assert issues, display_only
        with pytest.raises(VisualizationDataIntegrityError):
            adapter.load(source, bad_spec)

    # Display filters cannot remove every visible term.
    empty_spec = _spec(
        source, filters={"display_only": {"max_padj": 0.0}}
    )
    issues = adapter.validate(source, empty_spec)
    assert issues and any("exclude all" in issue.lower() for issue in issues)
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(source, empty_spec)


# ---------------------------------------------------------------------------
# Renderer + registry
# ---------------------------------------------------------------------------


_RENDER_ROWS = [
    ("Pathway Alpha", 5, 1.5, 0.04),
    ("Pathway Beta", 40, 4.5, 0.0001),
    ("Pathway Gamma", 15, 3.0, 0.005),
    ("Pathway Delta", 25, 2.0, 0.02),
]

_PROTECTED_KEYS = {
    "renderer",
    "terms",
    "n_total",
    "n_visible",
    "n_filtered_out",
    "display_filters",
    "highlight_terms",
    "highlighted_terms",
    "n_highlighted",
    "style",
}


def test_enrichment_dotplot_renderer_svg_metadata_sizes_colors_and_determinism():
    renderer = EnrichmentDotplotRenderer()
    table = _table(_RENDER_ROWS)
    fig = renderer.render(table, style={"theme": "lancet"})
    meta = fig.metadata
    assert fig.renderer == "enrichment_dotplot"
    assert _PROTECTED_KEYS <= set(meta)
    assert meta["renderer"] == "enrichment_dotplot"
    assert meta["terms"] == [
        {
            "pathway": "Pathway Beta",
            "fold_enrichment": 4.5,
            "padj": 0.0001,
            "n_genes": 40,
        },
        {
            "pathway": "Pathway Gamma",
            "fold_enrichment": 3.0,
            "padj": 0.005,
            "n_genes": 15,
        },
        {
            "pathway": "Pathway Delta",
            "fold_enrichment": 2.0,
            "padj": 0.02,
            "n_genes": 25,
        },
        {
            "pathway": "Pathway Alpha",
            "fold_enrichment": 1.5,
            "padj": 0.04,
            "n_genes": 5,
        },
    ]
    assert meta["n_total"] == 4
    assert meta["n_visible"] == 4
    assert meta["n_filtered_out"] == 0
    assert meta["display_filters"] == {}
    assert meta["highlight_terms"] == []
    assert meta["highlighted_terms"] == []
    assert meta["n_highlighted"] == 0
    assert meta["style"]["theme"] == "lancet"

    svg = fig.svg
    texts = _svg_texts(svg)
    assert "Fold enrichment" in texts
    assert "Pathway term" in texts
    assert "Enrichment Dotplot" in texts
    for term in ("Pathway Alpha", "Pathway Beta", "Pathway Gamma", "Pathway Delta"):
        assert term in texts
    # Size legend uses representative n_genes values and is labelled.
    assert any("n_genes" in text or "gene" in text.lower() for text in texts)

    circles = _svg_circles(svg)
    dots = [c for c in circles if c.get("opacity") == "0.85"]
    assert len(dots) == 4
    # Dots are emitted in sorted term order: Beta(40), Gamma(15), Delta(25), Alpha(5).
    radii = [float(c["r"]) for c in dots]
    assert all(r > 0 for r in radii)
    assert radii[0] > radii[1] > 0
    assert radii[0] > radii[2] > radii[3] > 0
    assert len(set(radii)) == 4
    # Color uses resolved lancet theme palette endpoints for score extremes.
    fills = [c["fill"] for c in dots]
    assert len(set(fills)) >= 2
    assert all(re.fullmatch(r"#[0-9a-fA-F]{6}", fill) for fill in fills)
    assert "#00468b" in fills  # lowest padj (highest -log10 padj)
    assert "#1b1919" in fills  # highest padj
    # Legend circles are present in addition to data dots.
    assert len(circles) > len(dots)

    # Embedded SVG metadata mirrors artifact metadata.
    embedded = _svg_metadata(svg)
    assert embedded["renderer"] == "enrichment_dotplot"
    assert embedded["terms"] == meta["terms"]
    assert embedded["n_total"] == 4
    assert embedded["n_visible"] == 4
    assert embedded["n_filtered_out"] == 0

    # Deterministic across repeated renders.
    repeat = EnrichmentDotplotRenderer().render(
        table, style={"theme": "lancet"}
    )
    assert repeat.svg == fig.svg
    assert repeat.metadata == meta

    # Title comes from resolved style.
    titled = renderer.render(
        table, style={"theme": "lancet", "title": "Custom Dotplot"}
    )
    assert "Custom Dotplot" in _svg_texts(titled.svg)
    assert titled.metadata["style"]["title"] == "Custom Dotplot"


def test_enrichment_dotplot_renderer_highlights_and_extra_metadata_protection(tmp_path):
    renderer = EnrichmentDotplotRenderer()
    table = _table(_RENDER_ROWS)

    fig = renderer.render(
        table,
        params={
            "highlight_terms": ["Pathway Beta", " Pathway Beta ", "Pathway Z"],
            "display_filters": {"max_padj": 0.05, "min_gene_count": 1},
        },
    )
    meta = fig.metadata
    assert meta["highlight_terms"] == ["Pathway Beta", "Pathway Z"]
    assert meta["highlighted_terms"] == ["Pathway Beta"]
    assert meta["n_highlighted"] == 1
    assert meta["display_filters"] == {
        "max_padj": 0.05,
        "min_gene_count": 1,
    }
    circles = _svg_circles(fig.svg)
    rings = [c for c in circles if c.get("fill") == "none"]
    assert len(rings) == 1
    assert float(rings[0]["r"]) > 0
    assert "Pathway Beta" in _svg_texts(fig.svg)

    baseline = renderer.render(table)
    extra = {
        "visualization_id": "viz-enrichment",
        "visualization_version_id": "vviz-enrichment-1",
        "visualization_version_number": 3,
        "analysis_result_id": "res-enrichment",
        "source_result_id": "res-enrichment",
        "renderer": "evil-renderer",
        "terms": [{"pathway": "EVIL"}],
        "n_total": 999,
        "n_visible": 999,
        "n_filtered_out": 999,
        "display_filters": {"max_padj": 0.99},
        "highlight_terms": ["EVIL"],
        "highlighted_terms": ["EVIL"],
        "n_highlighted": 999,
        "style": {"theme": "dark"},
        "columns": {"pathway": "pathway"},
    }
    merged = renderer.render(table, params={"extra_metadata": extra})
    for key in (
        "visualization_id",
        "visualization_version_id",
        "visualization_version_number",
        "analysis_result_id",
        "source_result_id",
        "columns",
    ):
        assert merged.metadata[key] == extra[key]
    for key in _PROTECTED_KEYS:
        assert merged.metadata[key] == baseline.metadata[key]
    embedded = _svg_metadata(merged.svg)
    for key in (
        "visualization_id",
        "visualization_version_id",
        "visualization_version_number",
    ):
        assert embedded[key] == extra[key]
    for key in _PROTECTED_KEYS:
        assert embedded[key] == baseline.metadata[key]

    # With active display filters, consistent adapter-provided counts are kept;
    # inconsistent spoofed counts are ignored.
    context = renderer.render(
        table,
        params={
            "display_filters": {"max_padj": 0.05},
            "extra_metadata": {
                "n_total": 6,
                "n_visible": 4,
                "n_filtered_out": 2,
            },
        },
    )
    assert context.metadata["n_total"] == 6
    assert context.metadata["n_visible"] == 4
    assert context.metadata["n_filtered_out"] == 2

    spoofed = renderer.render(
        table,
        params={
            "display_filters": {"max_padj": 0.05},
            "extra_metadata": {
                "n_total": 9,
                "n_visible": 9,
                "n_filtered_out": 0,
            },
        },
    )
    assert spoofed.metadata["n_total"] == 4
    assert spoofed.metadata["n_visible"] == 4
    assert spoofed.metadata["n_filtered_out"] == 0

    # No highlight_terms param clears highlights (empty allowed).
    cleared = renderer.render(table, params={"highlight_terms": []})
    assert cleared.metadata["highlight_terms"] == []
    assert cleared.metadata["n_highlighted"] == 0

    # Adapter top_n output passed through publication-style params renders
    # only the visible terms and preserves pre-filter counts.
    top_source = _source(tmp_path, _ROWS, result_id="res-render-top")
    top_data = EnrichmentDotplotAdapter().load(
        top_source,
        _spec(top_source, filters={"display_only": {"top_n": 2}}),
    )
    top_fig = renderer.render(
        top_data.to_table(),
        params={
            "display_filters": top_data.metadata["display_filters"],
            "extra_metadata": top_data.metadata,
        },
    )
    assert [term["pathway"] for term in top_fig.metadata["terms"]] == [
        "Pathway C",
        "Pathway A",
    ]
    assert top_fig.metadata["n_total"] == 5
    assert top_fig.metadata["n_visible"] == 2
    assert top_fig.metadata["n_filtered_out"] == 3
    assert top_fig.metadata["display_filters"] == {"top_n": 2}
    top_texts = _svg_texts(top_fig.svg)
    assert "Pathway C" in top_texts and "Pathway A" in top_texts
    for hidden in ("Pathway B", "Pathway D", "Pathway E"):
        assert hidden not in top_texts
    embedded_top = _svg_metadata(top_fig.svg)
    assert embedded_top["n_total"] == 5
    assert embedded_top["n_visible"] == 2
    assert embedded_top["n_filtered_out"] == 3


def test_enrichment_dotplot_renderer_validation_errors_and_registry():
    renderer = EnrichmentDotplotRenderer()
    assert renderer.validate(_table(_RENDER_ROWS)) == []
    alias_table = _table(
        [("Term X", 5, 2.0, 0.01)],
        header=("term", "gene_count", "fold_enrichment", "fdr"),
    )
    assert renderer.validate(alias_table) == []

    missing = renderer.validate(
        _table([("Pathway A", 2.0, 0.01)], header=("pathway", "fold_enrichment", "padj"))
    )
    assert missing and any("n_genes" in issue.lower() for issue in missing)
    with pytest.raises(ValueError):
        renderer.render(
            _table(
                [("Pathway A", 2.0, 0.01)],
                header=("pathway", "fold_enrichment", "padj"),
            )
        )
    with pytest.raises(ValueError):
        renderer.render(_table([]))
    with pytest.raises(ValueError):
        renderer.render(_table([("Bad", "NA", "NA", "NA")]))

    registration = get_chart_registration("enrichment_dotplot")
    assert registration.chart_type == "enrichment_dotplot"
    assert registration.renderer_name == "enrichment_dotplot"
    assert registration.adapter_version == ADAPTER_VERSION
    assert isinstance(registration.adapter, EnrichmentDotplotAdapter)
    assert supported_visualization_charts() == (
        "enrichment_dotplot",
        "pca",
        "volcano",
    )

    registry = default_registry()
    assert isinstance(registry.get("enrichment_dotplot"), EnrichmentDotplotRenderer)
    legacy = registry.get("enrichment_plot")
    assert isinstance(legacy, EnrichmentPlotRenderer)
    assert legacy is not registry.get("enrichment_dotplot")
    assert {"enrichment_dotplot", "enrichment_plot"} <= set(registry.names())
    legacy_fig = legacy.render(
        _table(
            [["T cell activation", "1e-8", "1e-6", "12"]],
            header=("term", "pvalue", "padj", "count"),
        )
    )
    assert legacy_fig.metadata["renderer"] == "enrichment_plot"
    assert "T cell activation" in legacy_fig.svg


# ---------------------------------------------------------------------------
# Operations / spec validation
# ---------------------------------------------------------------------------


def _ops_spec(
    *,
    chart_type="enrichment_dotplot",
    filters=None,
    annotations=None,
):
    return VisualizationSpec(
        analysis_result_id="res-1",
        chart_type=chart_type,
        data_ref=VisualizationDataRef(artifact_id="art-1"),
        filters=filters or {},
        annotations=annotations or {},
    )


def test_enrichment_operations_allowlist_validation_and_cross_chart_rejection():
    style_paths = {p for p in allowed_patch_paths("volcano") if p.startswith("style.")}
    enrichment_paths = allowed_patch_paths("enrichment_dotplot")
    assert enrichment_paths == style_paths | {
        "filters.display_only.max_padj",
        "filters.display_only.min_gene_count",
        "filters.display_only.top_n",
        "annotations.highlight_terms",
    }
    assert "filters.display_only.min_gene_count" not in allowed_patch_paths("volcano")
    assert "filters.display_only.top_n" not in allowed_patch_paths("volcano")
    assert "annotations.highlight_terms" not in allowed_patch_paths("volcano")
    assert "filters.display_only.min_abs_logfc" not in enrichment_paths
    assert "annotations.reference_lines.padj_threshold" not in enrichment_paths
    assert "annotations.highlight_genes" not in enrichment_paths
    assert "annotations.top_n_up" not in enrichment_paths
    assert "annotations.top_n_down" not in enrichment_paths
    assert "filters.display_only.groups" not in enrichment_paths
    assert "annotations.highlight_samples" not in enrichment_paths
    assert "annotations.show_labels" not in enrichment_paths
    assert (
        "filters.display_only.max_padj"
        not in allowed_patch_paths("pca")
    )

    assert validate_patch(
        "DISPLAY_FILTER",
        chart_type="enrichment_dotplot",
        patch={
            "filters.display_only.max_padj": 0.05,
            "filters.display_only.min_gene_count": 10,
            "filters.display_only.top_n": 5,
        },
    ) == {
        "filters.display_only.max_padj": 0.05,
        "filters.display_only.min_gene_count": 10,
        "filters.display_only.top_n": 5,
    }
    raw_terms = [" Pathway A ", "Pathway A", "Pathway B"]
    snapshot = list(raw_terms)
    assert validate_patch(
        "ANNOTATION_UPDATE",
        chart_type="enrichment_dotplot",
        patch={"annotations.highlight_terms": raw_terms},
    ) == {"annotations.highlight_terms": ["Pathway A", "Pathway B"]}
    assert raw_terms == snapshot
    assert validate_patch(
        "ANNOTATION_UPDATE",
        chart_type="enrichment_dotplot",
        patch={"annotations.highlight_terms": []},
    ) == {"annotations.highlight_terms": []}

    for operation, path, value in (
        ("DISPLAY_FILTER", "filters.display_only.max_padj", -0.1),
        ("DISPLAY_FILTER", "filters.display_only.max_padj", 1.5),
        ("DISPLAY_FILTER", "filters.display_only.max_padj", "0.05"),
        ("DISPLAY_FILTER", "filters.display_only.max_padj", True),
        ("DISPLAY_FILTER", "filters.display_only.max_padj", float("nan")),
        ("DISPLAY_FILTER", "filters.display_only.max_padj", float("inf")),
        ("DISPLAY_FILTER", "filters.display_only.min_gene_count", -1),
        ("DISPLAY_FILTER", "filters.display_only.min_gene_count", 1.0),
        ("DISPLAY_FILTER", "filters.display_only.min_gene_count", True),
        ("DISPLAY_FILTER", "filters.display_only.min_gene_count", "3"),
        ("DISPLAY_FILTER", "filters.display_only.top_n", 0),
        ("DISPLAY_FILTER", "filters.display_only.top_n", -2),
        ("DISPLAY_FILTER", "filters.display_only.top_n", 2.0),
        ("DISPLAY_FILTER", "filters.display_only.top_n", True),
        ("DISPLAY_FILTER", "filters.display_only.top_n", "2"),
        ("ANNOTATION_UPDATE", "annotations.highlight_terms", "Pathway A"),
        ("ANNOTATION_UPDATE", "annotations.highlight_terms", [""]),
        ("ANNOTATION_UPDATE", "annotations.highlight_terms", ["   "]),
        ("ANNOTATION_UPDATE", "annotations.highlight_terms", [1]),
        ("ANNOTATION_UPDATE", "annotations.highlight_terms", [True]),
        ("ANNOTATION_UPDATE", "annotations.highlight_terms", ("A",)),
        ("ANNOTATION_UPDATE", "annotations.highlight_terms", None),
    ):
        with pytest.raises(VisualizationPatchError):
            validate_patch(
                operation,
                chart_type="enrichment_dotplot",
                patch={path: value},
            )

    # Cross-chart paths are rejected in both directions.
    cross_chart_cases = [
        ("enrichment_dotplot", "DISPLAY_FILTER", "filters.display_only.min_abs_logfc", 1.0),
        ("enrichment_dotplot", "ANNOTATION_UPDATE", "annotations.highlight_genes", ["A"]),
        ("enrichment_dotplot", "ANNOTATION_UPDATE", "annotations.top_n_up", 5),
        ("enrichment_dotplot", "ANNOTATION_UPDATE", "annotations.reference_lines.padj_threshold", 0.05),
        ("enrichment_dotplot", "DISPLAY_FILTER", "filters.display_only.groups", ["A"]),
        ("volcano", "DISPLAY_FILTER", "filters.display_only.min_gene_count", 5),
        ("volcano", "DISPLAY_FILTER", "filters.display_only.top_n", 5),
        ("volcano", "ANNOTATION_UPDATE", "annotations.highlight_terms", ["A"]),
        ("pca", "DISPLAY_FILTER", "filters.display_only.min_gene_count", 5),
        ("pca", "DISPLAY_FILTER", "filters.display_only.top_n", 5),
        ("pca", "ANNOTATION_UPDATE", "annotations.highlight_terms", ["A"]),
        ("pca", "DISPLAY_FILTER", "filters.display_only.max_padj", 0.05),
    ]
    for chart_type, operation, path, value in cross_chart_cases:
        with pytest.raises(VisualizationPatchError):
            validate_patch(operation, chart_type=chart_type, patch={path: value})
        with pytest.raises(VisualizationPatchError):
            validate_patch(operation, chart_type=chart_type, patch={path: value})
        with pytest.raises(VisualizationPatchError):
            apply_patch(
                _ops_spec(chart_type=chart_type),
                {path: value},
                operation=operation,
            )

    base = _ops_spec()
    patched = apply_patch(
        base,
        {
            "filters.display_only.max_padj": 0.01,
            "filters.display_only.min_gene_count": 5,
            "filters.display_only.top_n": 10,
        },
    )
    assert patched is not base
    assert base.filters.display_only == {}
    assert patched.filters.display_only == {
        "max_padj": 0.01,
        "min_gene_count": 5,
        "top_n": 10,
    }
    annotated = apply_patch(
        base, {"annotations.highlight_terms": ["Pathway A", "Pathway A"]}
    )
    assert annotated.annotations == {"highlight_terms": ["Pathway A"]}
    assert base.annotations == {}

    intent_filter = VisualizationIntent(
        operation=VisualizationOperation.DISPLAY_FILTER,
        patch={
            "filters.display_only.max_padj": 0.02,
            "filters.display_only.min_gene_count": 3,
            "filters.display_only.top_n": 4,
        },
    )
    assert apply_intent(base, intent_filter).filters.display_only == {
        "max_padj": 0.02,
        "min_gene_count": 3,
        "top_n": 4,
    }
    intent_highlight = VisualizationIntent(
        operation=VisualizationOperation.ANNOTATION_UPDATE,
        patch={"annotations.highlight_terms": ["Pathway B"]},
    )
    assert apply_intent(base, intent_highlight).annotations == {
        "highlight_terms": ["Pathway B"]
    }
    cross_intent = VisualizationIntent(
        operation=VisualizationOperation.ANNOTATION_UPDATE,
        patch={"annotations.highlight_genes": ["TP53"]},
    )
    with pytest.raises(VisualizationPatchError):
        apply_intent(base, cross_intent)

    parsed = parse_visualization_intent(
        "只显示 padj < 0.01 的点", chart_type="enrichment_dotplot"
    )
    assert parsed.operation is VisualizationOperation.DISPLAY_FILTER
    assert parsed.patch == {"filters.display_only.max_padj": 0.01}
    assert parsed.target_chart_type is None
    create_intent = parse_visualization_intent(
        "画富集点图", chart_type="volcano"
    )
    assert create_intent.target_chart_type == "enrichment_dotplot"


def test_enrichment_annotations_model_and_spec_issues_validation():
    model = VisualizationAnnotations.model_validate(
        {"highlight_terms": [" Pathway A ", "Pathway A", "Pathway B"]}
    )
    assert model.highlight_terms == ["Pathway A", "Pathway B"]
    assert VisualizationAnnotations.model_validate(
        {"highlight_terms": []}
    ).highlight_terms == []
    for bad in (
        {"highlight_terms": "Pathway A"},
        {"highlight_terms": [""]},
        {"highlight_terms": ["  "]},
        {"highlight_terms": [1]},
        {"highlight_terms": [True]},
        {"unknown": 1},
    ):
        with pytest.raises(Exception):
            VisualizationAnnotations.model_validate(bad)

    valid = _ops_spec(
        annotations={"highlight_terms": ["Pathway A"]}
    )
    assert spec_issues(valid) == []
    assert validate_visualization_spec(valid) is valid
    bad_annotation_spec = _ops_spec(
        annotations={"highlight_terms": ["Pathway A", ""]}
    )
    assert any(
        "annotations" in issue for issue in spec_issues(bad_annotation_spec)
    )
    with pytest.raises(VisualizationSpecError):
        validate_visualization_spec(bad_annotation_spec)

    bad_filters = [
        {"max_padj": 2.0},
        {"max_padj": -0.1},
        {"max_padj": "0.05"},
        {"max_padj": True},
        {"max_padj": float("nan")},
        {"min_gene_count": -1},
        {"min_gene_count": 1.0},
        {"min_gene_count": True},
        {"min_gene_count": "10"},
        {"top_n": 0},
        {"top_n": -1},
        {"top_n": 2.0},
        {"top_n": True},
        {"top_n": "2"},
    ]
    for display_only in bad_filters:
        spec = _ops_spec(filters={"display_only": display_only})
        issues = spec_issues(spec)
        assert issues, display_only
        with pytest.raises(VisualizationSpecError):
            validate_visualization_spec(spec)

    valid_filters = _ops_spec(
        filters={
            "display_only": {
                "max_padj": 0.05,
                "min_gene_count": 0,
                "top_n": 1,
            }
        }
    )
    assert spec_issues(valid_filters) == []


# ---------------------------------------------------------------------------
# Service end-to-end
# ---------------------------------------------------------------------------


_FLOW_HEADER = (
    "pathway",
    "n_genes",
    "n_background",
    "n_overlap",
    "expected",
    "fold_enrichment",
    "pvalue",
    "padj",
)
_FLOW_ROWS = [
    ("Pathway A", 10, 100, 4, 1.0, 2.5, 0.0002, 0.001),
    ("Pathway B", 25, 100, 10, 2.5, 4.0, 0.00005, 0.0005),
    ("Pathway C", 5, 100, 2, 0.5, 1.5, 0.004, 0.02),
    ("Pathway D", 30, 100, 9, 3.0, 3.2, 0.002, 0.01),
    ("Pathway E", 12, 100, 5, 1.2, 2.0, 0.0001, 0.0008),
    ("Invalid Row", "NA", 100, 0, 0, "bad", 0.5, 0.5),
]

_COMMON_REQUIRED_METADATA = {
    "visualization_id",
    "visualization_version_id",
    "visualization_version_number",
    "spec_schema_version",
    "analysis_result_id",
    "source_result_id",
    "data_ref",
    "adapter_version",
    "renderer",
    "analysis_rerun",
    "display_filters",
    "n_total",
    "n_visible",
    "n_filtered_out",
}
_CHART_ONLY_FORBIDDEN_METADATA = {
    "reference_lines",
    "n_up",
    "n_down",
    "n_not_significant",
    "labeled_genes",
    "top_n_up",
    "top_n_down",
    "n_features",
    "group",
}


@dataclass
class _EnrichmentEnv:
    store_root: Path
    store: ArtifactStore
    file_path: Path
    artifact: ArtifactRecord
    result: AnalysisResult
    result_json_path: Path
    source_bytes: bytes
    source_sha256: str
    output_root: Path


def _flow_env(tmp_path: Path, *, name: str = "ws-enrichment") -> _EnrichmentEnv:
    base = Path(tmp_path)
    store_root = base / name
    store = ArtifactStore(store_root)
    file_path = store_root / "source" / "enrichment_result.csv"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(list(_FLOW_HEADER))
        for row in _FLOW_ROWS:
            writer.writerow(["" if value is None else value for value in row])
    source_bytes = file_path.read_bytes()
    artifact = ArtifactRecord.from_file("enrichment_result", file_path)
    result = AnalysisResult(
        result_id="res-enrichment-flow",
        project_id="p1",
        skill_name="enrichment_analysis",
        summary={},
        parameters={},
        artifacts=[artifact],
    )
    store.save_result(result)
    return _EnrichmentEnv(
        store_root=store_root,
        store=store,
        file_path=file_path,
        artifact=artifact,
        result=result,
        result_json_path=store.results_dir / f"{result.result_id}.json",
        source_bytes=source_bytes,
        source_sha256="sha256:" + hashlib.sha256(source_bytes).hexdigest(),
        output_root=base / f"output-{name}",
    )


def _flow_data_ref(env: _EnrichmentEnv) -> VisualizationDataRef:
    return VisualizationDataRef(
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
        name=env.artifact.name,
    )


def _enrichment_create(db, env: _EnrichmentEnv, **overrides):
    kwargs = dict(
        db=db,
        project_id="p1",
        store_root=env.store_root,
        output_root=env.output_root,
        chart_type="enrichment_dotplot",
        data_ref=_flow_data_ref(env),
        analysis_result_id=env.result.result_id,
        user_request="画富集点图",
    )
    kwargs.update(overrides)
    return create_visualization_from_result(**kwargs)


def _apply_intent(db, env: _EnrichmentEnv, visualization_id, intent):
    return apply_visualization_intent(
        db,
        project_id="p1",
        visualization_id=visualization_id,
        intent=intent,
        store_root=env.store_root,
        output_root=env.output_root,
    )


def _version_snapshot(db, visualization_id: str) -> list[dict]:
    db.expire_all()
    rows = (
        db.execute(
            text(
                "SELECT * FROM visualization_versions "
                "WHERE visualization_id = :vid ORDER BY version_number"
            ),
            {"vid": visualization_id},
        )
        .mappings()
        .all()
    )
    return [dict(row) for row in rows]


def _version_row_snapshot(db, version_id: str) -> dict:
    db.expire_all()
    row = (
        db.execute(
            text("SELECT * FROM visualization_versions WHERE id = :id"),
            {"id": version_id},
        )
        .mappings()
        .one()
    )
    return dict(row)


def _output_files(output_root: Path) -> list[Path]:
    root = Path(output_root) / VISUALIZATIONS_DIRNAME
    if not root.is_dir():
        return []
    return sorted(path for path in root.rglob("*") if path.is_file())


def _staging_entries(output_root: Path) -> list[Path]:
    staging = Path(output_root) / VISUALIZATIONS_DIRNAME / STAGING_DIRNAME
    if not staging.is_dir():
        return []
    return sorted(staging.iterdir())


def _assert_enrichment_artifact(
    version,
    *,
    output_root: Path,
    visualization_id: str,
    version_number: int,
):
    refs = version.output_artifact_refs_json
    assert isinstance(refs, list) and len(refs) == 1
    ref = refs[0]
    path = canonical_artifact_path(
        output_root, visualization_id, version_number, "enrichment_dotplot"
    )
    assert Path(ref["path"]).resolve() == path.resolve()
    assert ref["format"] == "svg"
    assert ref["renderer"] == "enrichment_dotplot"
    assert path.is_file()
    data = path.read_bytes()
    assert data
    assert ref["sha256"] == "sha256:" + hashlib.sha256(data).hexdigest()
    return path, ref


def _assert_enrichment_metadata(
    version,
    *,
    visualization_id: str,
    version_number: int,
    result_id: str,
    artifact_id: str,
    content_hash: str,
):
    meta = version.renderer_metadata_json
    assert isinstance(meta, dict)
    assert _COMMON_REQUIRED_METADATA <= set(meta)
    for key in _CHART_ONLY_FORBIDDEN_METADATA:
        assert key not in meta, f"unexpected chart-specific metadata key {key}"
    assert meta["visualization_id"] == visualization_id
    assert meta["visualization_version_id"] == version.id
    assert meta["visualization_version_number"] == version_number
    assert meta["spec_schema_version"] == VISUALIZATION_SPEC_SCHEMA_VERSION
    assert meta["analysis_result_id"] == result_id
    assert meta["source_result_id"] == result_id
    assert meta["data_ref"] == {
        "artifact_id": artifact_id,
        "content_hash": content_hash,
    }
    assert meta["adapter_version"] == ADAPTER_VERSION
    assert meta["renderer"] == "enrichment_dotplot"
    assert meta["analysis_rerun"] is False
    return meta


def _forbid_execution(monkeypatch):
    calls: list[tuple[Any, ...]] = []

    def _fail(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError(
            "R/SkillExecutor/runner execution must not be called"
        )

    import bioa.execution.runner as runner
    from bioa.skills.executor import SkillExecutor

    monkeypatch.setattr(runner, "run_skill", _fail)
    monkeypatch.setattr(subprocess, "Popen", _fail)
    monkeypatch.setattr(SkillExecutor, "run", _fail)
    monkeypatch.setattr(SkillExecutor, "execute", _fail)
    return calls


def test_enrichment_dotplot_service_versions_restore_regenerate_export(
    db, tmp_path, monkeypatch
):
    calls = _forbid_execution(monkeypatch)
    env = _flow_env(tmp_path)
    result_json_before = env.result_json_path.read_bytes()

    viz, v1 = _enrichment_create(db, env)
    assert viz.chart_type == "enrichment_dotplot"
    assert viz.current_version_id == v1.id
    assert v1.version_number == 1
    assert v1.operation == "CREATE"
    v1_row = _version_row_snapshot(db, v1.id)
    meta1 = _assert_enrichment_metadata(
        v1,
        visualization_id=viz.id,
        version_number=1,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta1["display_filters"] == {}
    assert meta1["n_total"] == 5
    assert meta1["n_visible"] == 5
    assert meta1["n_filtered_out"] == 0
    assert meta1["n_invalid_rows_skipped"] == 1
    assert meta1["max_padj"] is None
    assert meta1["min_gene_count"] is None
    assert meta1["top_n"] is None
    assert [t["pathway"] for t in meta1["terms"]] == [
        "Pathway B",
        "Pathway E",
        "Pathway A",
        "Pathway D",
        "Pathway C",
    ]
    v1_path, v1_ref = _assert_enrichment_artifact(
        v1,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=1,
    )
    v1_bytes = v1_path.read_bytes()
    embedded1 = _svg_metadata(v1_path.read_text(encoding="utf-8"))
    assert embedded1["visualization_id"] == viz.id
    assert embedded1["visualization_version_id"] == v1.id
    assert embedded1["visualization_version_number"] == 1
    assert embedded1["analysis_result_id"] == env.result.result_id
    assert embedded1["n_total"] == 5
    assert embedded1["n_visible"] == 5
    svg_texts1 = _svg_texts(v1_path.read_text(encoding="utf-8"))
    assert "Fold enrichment" in svg_texts1
    assert "Pathway term" in svg_texts1
    for pathway in ("Pathway A", "Pathway B", "Pathway C", "Pathway D", "Pathway E"):
        assert pathway in svg_texts1
    assert "Invalid Row" not in svg_texts1

    # v2: style update via deterministic natural-language parser.
    style_phrase = "把标题改成 富集点图标题"
    style_intent = parse_visualization_intent(
        style_phrase, chart_type="enrichment_dotplot"
    )
    assert style_intent.operation is VisualizationOperation.STYLE_UPDATE
    v2 = _apply_intent(db, env, viz.id, style_intent)
    assert v2.version_number == 2
    assert v2.parent_version_id == v1.id
    assert v2.operation == "STYLE_UPDATE"
    assert v2.user_request == style_phrase
    spec2 = version_spec(v2)
    assert spec2.style.title == "富集点图标题"
    assert spec2.filters.display_only == {}
    assert spec2.annotations == {}
    meta2 = _assert_enrichment_metadata(
        v2,
        visualization_id=viz.id,
        version_number=2,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta2["style"]["title"] == "富集点图标题"
    assert meta2["n_total"] == 5
    assert meta2["n_visible"] == 5
    v2_path, _ = _assert_enrichment_artifact(
        v2,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=2,
    )
    v2_bytes = v2_path.read_bytes()
    assert v2_bytes != v1_bytes
    assert "富集点图标题" in _svg_texts(v2_path.read_text(encoding="utf-8"))
    v2_row = _version_row_snapshot(db, v2.id)
    assert _version_row_snapshot(db, v1.id) == v1_row
    assert v1_path.read_bytes() == v1_bytes

    # v3: combined display filters (max_padj, min_gene_count, top_n).
    filter_intent = VisualizationIntent(
        operation=VisualizationOperation.DISPLAY_FILTER,
        patch={
            "filters.display_only.max_padj": 0.02,
            "filters.display_only.min_gene_count": 10,
            "filters.display_only.top_n": 2,
        },
        raw_user_request="filter enrichment terms",
    )
    v3 = _apply_intent(db, env, viz.id, filter_intent)
    assert v3.version_number == 3
    assert v3.parent_version_id == v2.id
    assert v3.operation == "DISPLAY_FILTER"
    spec3 = version_spec(v3)
    assert spec3.filters.display_only == {
        "max_padj": 0.02,
        "min_gene_count": 10,
        "top_n": 2,
    }
    assert spec3.style.title == "富集点图标题"
    meta3 = _assert_enrichment_metadata(
        v3,
        visualization_id=viz.id,
        version_number=3,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta3["display_filters"] == {
        "max_padj": 0.02,
        "min_gene_count": 10,
        "top_n": 2,
    }
    assert meta3["max_padj"] == 0.02
    assert meta3["min_gene_count"] == 10
    assert meta3["top_n"] == 2
    assert meta3["n_total"] == 5
    assert meta3["n_visible"] == 2
    assert meta3["n_filtered_out"] == 3
    assert [t["pathway"] for t in meta3["terms"]] == ["Pathway B", "Pathway E"]
    v3_path, _ = _assert_enrichment_artifact(
        v3,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=3,
    )
    svg3_texts = _svg_texts(v3_path.read_text(encoding="utf-8"))
    assert "Pathway B" in svg3_texts and "Pathway E" in svg3_texts
    for hidden in ("Pathway A", "Pathway C", "Pathway D"):
        assert hidden not in svg3_texts
    embedded3 = _svg_metadata(v3_path.read_text(encoding="utf-8"))
    assert embedded3["n_total"] == 5
    assert embedded3["n_visible"] == 2
    assert embedded3["n_filtered_out"] == 3
    assert embedded3["display_filters"] == {
        "max_padj": 0.02,
        "min_gene_count": 10,
        "top_n": 2,
    }
    v3_row = _version_row_snapshot(db, v3.id)
    assert _version_row_snapshot(db, v1.id) == v1_row
    assert _version_row_snapshot(db, v2.id) == v2_row
    v3_bytes = v3_path.read_bytes()

    # v4: highlight_terms annotation update.
    highlight_intent = VisualizationIntent(
        operation=VisualizationOperation.ANNOTATION_UPDATE,
        patch={"annotations.highlight_terms": ["Pathway B", "Pathway Z"]},
        raw_user_request="highlight Pathway B",
    )
    v4 = _apply_intent(db, env, viz.id, highlight_intent)
    assert v4.version_number == 4
    assert v4.parent_version_id == v3.id
    assert v4.operation == "ANNOTATION_UPDATE"
    spec4 = version_spec(v4)
    assert spec4.annotations == {
        "highlight_terms": ["Pathway B", "Pathway Z"]
    }
    assert spec4.filters.display_only == {
        "max_padj": 0.02,
        "min_gene_count": 10,
        "top_n": 2,
    }
    assert spec4.style.title == "富集点图标题"
    meta4 = _assert_enrichment_metadata(
        v4,
        visualization_id=viz.id,
        version_number=4,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta4["highlight_terms"] == ["Pathway B", "Pathway Z"]
    assert meta4["highlighted_terms"] == ["Pathway B"]
    assert meta4["n_highlighted"] == 1
    assert meta4["n_total"] == 5
    assert meta4["n_visible"] == 2
    assert meta4["n_filtered_out"] == 3
    v4_path, v4_ref = _assert_enrichment_artifact(
        v4,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=4,
    )
    svg4 = v4_path.read_text(encoding="utf-8")
    rings4 = [c for c in _svg_circles(svg4) if c.get("fill") == "none"]
    assert len(rings4) == 1
    assert "Pathway B" in _svg_texts(svg4)
    v4_bytes = v4_path.read_bytes()
    v4_row = _version_row_snapshot(db, v4.id)
    assert v1_path.read_bytes() == v1_bytes
    assert v2_path.read_bytes() == v2_bytes
    assert v3_path.read_bytes() == v3_bytes
    assert _version_row_snapshot(db, v1.id) == v1_row
    assert _version_row_snapshot(db, v2.id) == v2_row
    assert _version_row_snapshot(db, v3.id) == v3_row

    # Restore v2, then branch: new v5 inherits v2 state at max+1.
    restored_v2 = restore_visualization_version(
        db,
        visualization_id=viz.id,
        version_id_or_number=2,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert restored_v2.id == v2.id
    assert get_current_version(db, viz.id).id == v2.id
    baseline_rows = {
        v1.id: v1_row,
        v2.id: v2_row,
        v3.id: v3_row,
        v4.id: v4_row,
    }
    branch_intent = VisualizationIntent(
        operation=VisualizationOperation.DISPLAY_FILTER,
        patch={"filters.display_only.top_n": 3},
        raw_user_request="top 3 terms",
    )
    v5 = _apply_intent(db, env, viz.id, branch_intent)
    assert v5.version_number == 5
    assert v5.parent_version_id == v2.id
    spec5 = version_spec(v5)
    assert spec5.style.title == "富集点图标题"
    assert spec5.filters.display_only == {"top_n": 3}
    assert spec5.annotations == {}
    meta5 = _assert_enrichment_metadata(
        v5,
        visualization_id=viz.id,
        version_number=5,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta5["display_filters"] == {"top_n": 3}
    assert meta5["n_total"] == 5
    assert meta5["n_visible"] == 3
    assert meta5["n_filtered_out"] == 2
    assert [t["pathway"] for t in meta5["terms"]] == [
        "Pathway B",
        "Pathway E",
        "Pathway A",
    ]
    v5_path, v5_ref = _assert_enrichment_artifact(
        v5,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=5,
    )
    v5_bytes = v5_path.read_bytes()
    v5_row = _version_row_snapshot(db, v5.id)
    # Old versions and their artifacts remain untouched by branching.
    for version_id, row in baseline_rows.items():
        assert _version_row_snapshot(db, version_id) == row
    assert v1_path.read_bytes() == v1_bytes
    assert v2_path.read_bytes() == v2_bytes
    assert v3_path.read_bytes() == v3_bytes
    assert v4_path.read_bytes() == v4_bytes
    assert [v.version_number for v in list_versions(db, viz.id)] == [
        1,
        2,
        3,
        4,
        5,
    ]

    # Missing canonical v4 artifact regenerates exact bytes without DB mutation.
    v4_path.unlink()
    assert not v4_path.exists()
    restored_v4 = restore_visualization_version(
        db,
        visualization_id=viz.id,
        version_id_or_number=4,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert restored_v4.id == v4.id
    assert v4_path.is_file()
    assert v4_path.read_bytes() == v4_bytes
    assert "sha256:" + hashlib.sha256(v4_bytes).hexdigest() == v4_ref["sha256"]
    assert _version_row_snapshot(db, v4.id) == v4_row
    assert _version_row_snapshot(db, v5.id) == v5_row
    assert len(list_versions(db, viz.id)) == 5
    assert get_current_version(db, viz.id).id == v4.id
    embedded_regen = _svg_metadata(v4_path.read_text(encoding="utf-8"))
    assert embedded_regen["visualization_version_id"] == v4.id
    assert embedded_regen["highlight_terms"] == ["Pathway B", "Pathway Z"]
    assert embedded_regen["n_total"] == 5
    assert embedded_regen["n_visible"] == 2
    assert embedded_regen["n_filtered_out"] == 3
    assert _staging_entries(env.output_root) == []

    # Export v4 as an independent copy with metadata IDs and no version mutation.
    rows_before_export = _version_snapshot(db, viz.id)
    files_before_export = {
        path: path.read_bytes() for path in _output_files(env.output_root)
    }
    export_dir = tmp_path / "exports-enrichment"
    exported = export_visualization(
        db,
        visualization_id=viz.id,
        out_dir=export_dir,
        store_root=env.store_root,
        output_root=env.output_root,
        version_id_or_number=4,
        formats=["svg"],
    )
    assert exported.visualization_id == viz.id
    assert exported.version_id == v4.id
    assert exported.version_number == 4
    assert exported.analysis_result_id == env.result.result_id
    assert set(exported.formats) == {"svg"}
    exported_path = Path(exported.formats["svg"])
    assert exported_path.is_file()
    assert exported_path.read_bytes() == v4_bytes
    assert exported.metadata["renderer"] == "enrichment_dotplot"
    assert exported.metadata["visualization_id"] == viz.id
    assert exported.metadata["version_id"] == v4.id
    assert exported.metadata["version_number"] == 4
    for key in _CHART_ONLY_FORBIDDEN_METADATA:
        assert key not in exported.metadata
    exported_embedded = _svg_metadata(exported_path.read_text(encoding="utf-8"))
    assert exported_embedded["visualization_id"] == viz.id
    assert exported_embedded["visualization_version_id"] == v4.id
    assert exported_embedded["visualization_version_number"] == 4
    assert exported_embedded["analysis_result_id"] == env.result.result_id
    assert _version_snapshot(db, viz.id) == rows_before_export
    assert {
        path: path.read_bytes() for path in _output_files(env.output_root)
    } == files_before_export
    assert _staging_entries(env.output_root) == []

    # Source and AnalysisResult bytes are immutable.
    assert env.file_path.read_bytes() == env.source_bytes
    assert _sha256(env.file_path) == env.source_sha256
    assert env.result_json_path.read_bytes() == result_json_before

    # Stale/tampered source is rejected without creating a version.
    env.file_path.write_bytes(
        env.source_bytes
        + b"Pathway Tampered,10,100,1,0.1,2.0,0.01,0.01\n"
    )
    versions_before = _version_snapshot(db, viz.id)
    files_before = _output_files(env.output_root)
    with pytest.raises(VisualizationStaleError):
        _apply_intent(
            db,
            env,
            viz.id,
            VisualizationIntent(
                operation=VisualizationOperation.STYLE_UPDATE,
                patch={"style.title": "should fail"},
            ),
        )
    assert _version_snapshot(db, viz.id) == versions_before
    assert _output_files(env.output_root) == files_before
    assert _staging_entries(env.output_root) == []
    assert get_current_version(db, viz.id).id == v4.id
    assert env.result_json_path.read_bytes() == result_json_before
    assert calls == []


def test_enrichment_dotplot_invalid_source_create_fails_without_rows(db, tmp_path):
    env = _flow_env(tmp_path, name="ws-enrichment-invalid")
    # Rewrite artifact without the required padj column while keeping valid record.
    file_path = env.store_root / "source" / "bad_enrichment.csv"
    with file_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["pathway", "n_genes", "fold_enrichment"])
        writer.writerow(["Pathway A", 10, 2.5])
    artifact = ArtifactRecord.from_file("enrichment_result", file_path)
    result = AnalysisResult(
        result_id="res-enrichment-invalid",
        project_id="p1",
        skill_name="enrichment_analysis",
        artifacts=[artifact],
    )
    env.store.save_result(result)
    result_json = env.store.results_dir / f"{result.result_id}.json"
    result_before = result_json.read_bytes()
    file_before = file_path.read_bytes()
    ref = VisualizationDataRef(
        artifact_id=artifact.artifact_id,
        content_hash=_sha256(file_path),
        name=artifact.name,
    )
    with pytest.raises(VisualizationDataIntegrityError):
        create_visualization_from_result(
            db,
            project_id="p1",
            store_root=env.store_root,
            output_root=env.output_root,
            chart_type="enrichment_dotplot",
            data_ref=ref,
            analysis_result_id=result.result_id,
        )
    assert db.query(Visualization).count() == 0
    assert db.query(VisualizationVersion).count() == 0
    assert _output_files(env.output_root) == []
    assert _staging_entries(env.output_root) == []
    assert result_json.read_bytes() == result_before
    assert file_path.read_bytes() == file_before
