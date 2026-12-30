"""WP2-C1 Task 1: volcano data adapter and chart registry."""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import bioa.db.models  # noqa: F401
from bioa.db.migrations import migrate_database
from bioa.db.models import Project, Visualization, VisualizationVersion
from bioa.presentation.renderers.volcano import VolcanoRenderer
from bioa.results.artifact_store import ArtifactStore
from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization import (
    VISUALIZATION_SPEC_SCHEMA_VERSION,
    VisualizationDataIntegrityError,
    VisualizationDataRef,
    VisualizationPatchError,
    VisualizationSpec,
    VisualizationStaleError,
    VisualizationValidationError,
    apply_visualization_intent,
    create_visualization_from_result,
    parse_visualization_intent,
    restore_visualization_version,
)
from bioa.visualization.data import (
    ADAPTER_VERSION,
    ChartAdapter,
    PcaAdapter,
    VisualizationData,
    VolcanoAdapter,
)
from bioa.visualization.publication import (
    STAGING_DIRNAME,
    VISUALIZATIONS_DIRNAME,
    canonical_artifact_path,
)
from bioa.visualization.registry import (
    ChartRegistration,
    get_chart_registration,
    register_chart,
    supported_visualization_charts,
)
from bioa.visualization.versioning import (
    get_current_version,
    get_visualization,
    list_versions,
    version_spec,
)


def _source(
    tmp_path: Path,
    rows,
    header=("gene", "logFC", "pvalue", "padj"),
    *,
    summary: dict | None = None,
    parameters: dict | None = None,
    result_id: str = "res-volcano-1",
    artifact_name: str = "de_result",
    file_name: str = "DE_result.csv",
):
    root = Path(tempfile.mkdtemp(dir=str(tmp_path)))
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
        skill_name="demo",
        summary=dict(summary or {}),
        parameters=dict(parameters or {}),
        artifacts=[artifact],
    )
    data = path.read_bytes()
    sha256 = "sha256:" + hashlib.sha256(data).hexdigest()
    return SimpleNamespace(
        result=result,
        artifact=artifact,
        artifact_path=path,
        sha256=sha256,
    )


def _spec(source, *, filters=None, annotations=None, chart_type="volcano"):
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


def _file_state(source):
    path = Path(source.artifact_path)
    data = path.read_bytes()
    return data, hashlib.sha256(data).hexdigest()


def test_volcano_adapter_validates_required_columns_and_numeric_rows(tmp_path):
    adapter = VolcanoAdapter()
    assert isinstance(adapter, ChartAdapter)
    assert adapter.chart_type == "volcano"
    assert adapter.adapter_version == ADAPTER_VERSION == "bioa.viz_adapter/v1"

    valid = _source(
        tmp_path,
        [
            ("TP53", 2.5, 0.001, 0.01),
            ("EGFR", -2.0, 0.01, 0.02),
        ],
    )
    assert adapter.validate(valid, _spec(valid)) == []

    missing_gene = _source(tmp_path, [(2.5, 0.001, 0.01)], header=("logFC", "pvalue", "padj"))
    issues = adapter.validate(missing_gene, _spec(missing_gene))
    assert issues and any("gene" in issue.lower() for issue in issues)

    missing_logfc = _source(tmp_path, [("TP53", 0.001, 0.01)], header=("gene", "pvalue", "padj"))
    issues = adapter.validate(missing_logfc, _spec(missing_logfc))
    assert issues and any("logfc" in issue.lower() for issue in issues)

    missing_padj = _source(tmp_path, [("TP53", 2.5, 0.001)], header=("gene", "logFC", "pvalue"))
    issues = adapter.validate(missing_padj, _spec(missing_padj))
    assert issues and any("padj" in issue.lower() or "fdr" in issue.lower() for issue in issues)

    no_numeric = _source(
        tmp_path,
        [
            ("TP53", "NA", "NA", "NA"),
            ("EGFR", "inf", "0.1", "NaN"),
        ],
    )
    issues = adapter.validate(no_numeric, _spec(no_numeric))
    assert issues
    with pytest.raises(VisualizationDataIntegrityError):
        adapter.load(no_numeric, _spec(no_numeric))


def test_volcano_adapter_metadata_reference_lines_default_and_spec_override(tmp_path):
    adapter = VolcanoAdapter()
    source = _source(
        tmp_path,
        [
            ("TP53", 2.5, 0.001, 0.01),
            ("EGFR", -2.0, 0.01, 0.02),
        ],
        summary={"padj_cutoff": 0.01, "lfc_cutoff": 1.5},
    )
    before_bytes, before_hash = _file_state(source)

    data = adapter.load(source, _spec(source))
    assert isinstance(data, VisualizationData)
    assert data.chart_type == "volcano"
    assert data.adapter_version == ADAPTER_VERSION
    assert data.header == ("gene", "logFC", "pvalue", "padj")
    assert len(data.rows) == 2
    header, rows = data.to_table()
    assert header == ["gene", "logFC", "pvalue", "padj"]
    assert rows == [["TP53", "2.5", "0.001", "0.01"], ["EGFR", "-2.0", "0.01", "0.02"]]

    meta = data.metadata
    assert meta["adapter_version"] == ADAPTER_VERSION
    assert meta["n_total"] == 2
    assert meta["n_visible"] == 2
    assert meta["n_filtered_out"] == 0
    assert meta["n_invalid_skipped"] == 0
    assert meta["source_sha256"] == source.sha256
    assert meta["source_path"] == str(source.artifact_path)
    assert meta["display_filters"] == {}
    assert meta["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.5,
        "source": "result_default",
    }
    assert meta["columns"]["gene"] == "gene"
    assert meta["columns"]["logfc"] == "logFC"
    assert meta["columns"]["padj"] == "padj"
    assert _file_state(source) == (before_bytes, before_hash)

    override_spec = _spec(
        source,
        annotations={
            "reference_lines": {
                "padj_threshold": 0.001,
                "logfc_threshold": 2.0,
            }
        },
    )
    overridden = adapter.load(source, override_spec)
    assert overridden.metadata["reference_lines"] == {
        "padj_threshold": 0.001,
        "logfc_threshold": 2.0,
        "source": "spec",
    }
    # Reference lines never hide points.
    assert overridden.metadata["n_total"] == 2
    assert overridden.metadata["n_visible"] == 2
    assert len(overridden.rows) == 2
    assert _file_state(source) == (before_bytes, before_hash)

    fallback_source = _source(tmp_path, [("TP53", 2.5, 0.001, 0.01)])
    fallback = adapter.load(fallback_source, _spec(fallback_source))
    assert fallback.metadata["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "result_default",
    }

    params_source = _source(
        tmp_path,
        [("TP53", 2.5, 0.001, 0.01)],
        parameters={"padj_cutoff": 0.02, "lfc_cutoff": 0.8},
    )
    from_params = adapter.load(params_source, _spec(params_source))
    assert from_params.metadata["reference_lines"] == {
        "padj_threshold": 0.02,
        "logfc_threshold": 0.8,
        "source": "result_default",
    }


def test_volcano_adapter_display_filters_only_hide_points_in_memory(tmp_path):
    adapter = VolcanoAdapter()
    source = _source(
        tmp_path,
        [
            ("TP53", 2.5, 0.0001, 0.005),
            ("EGFR", -2.0, 0.0001, 0.008),
            ("BRCA1", 2.0, 0.001, 0.02),
            ("KRAS", 0.5, 0.001, 0.002),
            ("MYC", 0.5, 0.5, 0.5),
            ("GAPDH", -0.2, 0.9, 0.8),
        ],
        summary={"padj_cutoff": 0.05, "lfc_cutoff": 1.0},
    )
    before_bytes, before_hash = _file_state(source)

    spec = _spec(
        source,
        filters={"display_only": {"max_padj": 0.01, "min_abs_logfc": 1.0}},
    )
    data = adapter.load(source, spec)
    assert data.metadata["n_total"] == 6
    assert data.metadata["n_visible"] == 2
    assert data.metadata["n_filtered_out"] == 4
    assert data.metadata["n_invalid_skipped"] == 0
    assert data.metadata["display_filters"] == {"max_padj": 0.01, "min_abs_logfc": 1.0}
    assert data.metadata["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "result_default",
    }
    header, rows = data.to_table()
    assert header == ["gene", "logFC", "pvalue", "padj"]
    assert [row[0] for row in rows] == ["TP53", "EGFR"]
    # Source file bytes and hash are untouched.
    assert _file_state(source) == (before_bytes, before_hash)

    # Filters are independent: max_padj only.
    padj_only = adapter.load(
        source, _spec(source, filters={"display_only": {"max_padj": 0.01}})
    )
    assert padj_only.metadata["n_visible"] == 3
    assert padj_only.metadata["n_filtered_out"] == 3
    assert [row[0] for row in padj_only.to_table()[1]] == ["TP53", "EGFR", "KRAS"]
    assert padj_only.metadata["reference_lines"]["padj_threshold"] == 0.05

    # Filters are independent: min_abs_logfc only.
    lfc_only = adapter.load(
        source, _spec(source, filters={"display_only": {"min_abs_logfc": 1.0}})
    )
    assert lfc_only.metadata["n_visible"] == 3
    assert lfc_only.metadata["n_filtered_out"] == 3
    assert [row[0] for row in lfc_only.to_table()[1]] == ["TP53", "EGFR", "BRCA1"]
    assert _file_state(source) == (before_bytes, before_hash)


def test_volcano_adapter_handles_invalid_rows_and_source_no_mutation(tmp_path):
    adapter = VolcanoAdapter()
    source = _source(
        tmp_path,
        [
            ("TP53", "abc", "0.1", "0.2"),
            ("EGFR", "NaN", "0.1", "0.001"),
            ("MYC", "inf", "0.1", "0.001"),
            ("KRAS", "1.2", "0.1", "-inf"),
            ("NOTCH1", "", "0.1", "0.001"),
            ("BRCA1", "1.5", "0.01", "0.02"),
        ],
    )
    before_bytes, before_hash = _file_state(source)

    assert adapter.validate(source, _spec(source)) == []
    data = adapter.load(source, _spec(source))
    assert data.metadata["n_invalid_skipped"] == 5
    assert data.metadata["n_total"] == 1
    assert data.metadata["n_visible"] == 1
    assert data.metadata["n_filtered_out"] == 0
    header, rows = data.to_table()
    assert header == ["gene", "logFC", "pvalue", "padj"]
    assert rows == [["BRCA1", "1.5", "0.01", "0.02"]]
    assert _file_state(source) == (before_bytes, before_hash)

    aliases = _source(
        tmp_path,
        [("TP53", 2.5, 0.001)],
        header=("gene_id", "log2FoldChange", "FDR"),
    )
    alias_spec = _spec(aliases)
    assert adapter.validate(aliases, alias_spec) == []
    alias_data = adapter.load(aliases, alias_spec)
    assert alias_data.metadata["columns"] == {
        "gene": "gene_id",
        "logfc": "log2FoldChange",
        "padj": "FDR",
        "pvalue": None,
    }
    assert alias_data.metadata["pvalue_available"] is False
    assert any("pvalue" in warning.lower() for warning in alias_data.metadata["warnings"])
    assert alias_data.to_table()[1] == [["TP53", "2.5", "0.001"]]

    other_aliases = _source(
        tmp_path,
        [("MYC", -1.8, 0.004, 0.03)],
        header=("symbol", "lfc", "pvalue", "qvalue"),
    )
    assert adapter.validate(other_aliases, _spec(other_aliases)) == []
    other_data = adapter.load(other_aliases, _spec(other_aliases))
    assert other_data.metadata["columns"] == {
        "gene": "symbol",
        "logfc": "lfc",
        "padj": "qvalue",
        "pvalue": "pvalue",
    }
    assert other_data.metadata["pvalue_available"] is True
    assert other_data.metadata["warnings"] == []


def test_chart_registry_registers_volcano_and_rejects_unknown_chart():
    registration = get_chart_registration("volcano")
    assert isinstance(registration, ChartRegistration)
    assert registration.chart_type == "volcano"
    assert registration.renderer_name == "volcano"
    assert registration.adapter_version == ADAPTER_VERSION
    assert isinstance(registration.adapter, VolcanoAdapter)
    assert registration.adapter.chart_type == "volcano"

    pca_registration = get_chart_registration("pca")
    assert pca_registration.chart_type == "pca"
    assert pca_registration.renderer_name == "pca"
    assert pca_registration.adapter_version == ADAPTER_VERSION
    assert isinstance(pca_registration.adapter, PcaAdapter)
    assert pca_registration.adapter.chart_type == "pca"

    with pytest.raises(VisualizationValidationError):
        get_chart_registration("does_not_exist")

    assert supported_visualization_charts() == (
        "enrichment_dotplot",
        "pca",
        "volcano",
    )

    with pytest.raises(VisualizationValidationError):
        register_chart("not-a-registration")  # type: ignore[arg-type]

    class _MismatchedAdapter:
        chart_type = "pca"
        adapter_version = ADAPTER_VERSION

        def validate(self, source, spec):
            return []

        def load(self, source, spec):
            raise AssertionError("not called")

    with pytest.raises(VisualizationValidationError):
        register_chart(
            ChartRegistration(
                chart_type="volcano",
                adapter=_MismatchedAdapter(),  # type: ignore[arg-type]
                renderer_name="volcano",
                adapter_version=ADAPTER_VERSION,
            )
        )
    assert supported_visualization_charts() == (
        "enrichment_dotplot",
        "pca",
        "volcano",
    )


def _volcano_table(rows, header=("gene", "logFC", "pvalue", "padj")):
    data = VisualizationData(
        chart_type="volcano",
        adapter_version=ADAPTER_VERSION,
        header=tuple(header),
        rows=tuple(tuple("" if value is None else str(value) for value in row) for row in rows),
        metadata={},
    )
    return data.to_table()


_REFERENCE_ROWS = [
    ("UP1", 2.5, 1e-5, 1e-4),
    ("DOWN1", -2.5, 1e-5, 1e-4),
    ("MID1", 2.2, 1e-3, 0.02),
    ("NULL1", 0.1, 0.4, 0.5),
]


def test_volcano_renderer_reference_lines_change_lines_and_classification_without_hiding():
    renderer = VolcanoRenderer()
    table = _volcano_table(_REFERENCE_ROWS)

    base = renderer.render(
        table,
        style={"theme": "lancet"},
        params={
            "reference_lines": {
                "padj_threshold": 0.05,
                "logfc_threshold": 1.0,
                "source": "spec",
            }
        },
    )
    assert base.metadata["n_points"] == 4
    assert base.metadata["n_up"] == 2
    assert base.metadata["n_down"] == 1
    assert base.metadata["n_not_significant"] == 1
    assert base.metadata["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "spec",
    }
    assert base.metadata["padj_cutoff"] == 0.05
    assert base.metadata["lfc_cutoff"] == 1.0
    # Style palette colors are respected for the classified points and legend.
    assert "#ED0000" in base.svg
    assert "#00468B" in base.svg

    stricter_padj = renderer.render(
        table,
        style={"theme": "lancet"},
        params={
            "reference_lines": {
                "padj_threshold": 0.01,
                "logfc_threshold": 1.0,
                "source": "spec",
            }
        },
    )
    # Reference lines never hide points; MID1 reclassifies Up -> NS.
    assert stricter_padj.metadata["n_points"] == 4
    assert stricter_padj.metadata["n_up"] == 1
    assert stricter_padj.metadata["n_down"] == 1
    assert stricter_padj.metadata["n_not_significant"] == 2
    assert stricter_padj.metadata["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.0,
        "source": "spec",
    }
    assert stricter_padj.svg != base.svg

    stricter_lfc = renderer.render(
        table,
        params={
            "reference_lines": {
                "padj_threshold": 0.05,
                "logfc_threshold": 3.0,
                "source": "spec",
            }
        },
    )
    assert stricter_lfc.metadata["n_points"] == 4
    assert stricter_lfc.metadata["n_up"] == 0
    assert stricter_lfc.metadata["n_down"] == 0
    assert stricter_lfc.metadata["n_not_significant"] == 4


def test_volcano_renderer_legacy_padj_cutoff_params_still_work():
    renderer = VolcanoRenderer()
    table = _volcano_table(_REFERENCE_ROWS)

    legacy = renderer.render(table, params={"padj_cutoff": 0.05, "lfc_cutoff": 1.0})
    assert legacy.metadata["n_points"] == 4
    assert legacy.metadata["n_up"] == 2
    assert legacy.metadata["n_down"] == 1
    assert legacy.metadata["n_not_significant"] == 1
    assert legacy.metadata["padj_cutoff"] == 0.05
    assert legacy.metadata["lfc_cutoff"] == 1.0
    assert legacy.metadata["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "params",
    }

    defaults = renderer.render(table)
    assert defaults.metadata["padj_cutoff"] == 0.05
    assert defaults.metadata["lfc_cutoff"] == 1.0
    assert defaults.metadata["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "params",
    }

    stricter_legacy = renderer.render(table, params={"padj_cutoff": 0.01, "lfc_cutoff": 1.0})
    assert stricter_legacy.metadata["n_points"] == 4
    assert stricter_legacy.metadata["n_up"] == 1
    assert stricter_legacy.metadata["n_not_significant"] == 2
    assert stricter_legacy.metadata["padj_cutoff"] == 0.01
    assert stricter_legacy.metadata["reference_lines"]["padj_threshold"] == 0.01

    # Explicit reference_lines take precedence over legacy cutoff params.
    explicit = renderer.render(
        table,
        params={
            "padj_cutoff": 0.01,
            "lfc_cutoff": 1.0,
            "reference_lines": {
                "padj_threshold": 0.05,
                "logfc_threshold": 1.0,
                "source": "spec",
            },
        },
    )
    assert explicit.metadata["n_up"] == 2
    assert explicit.metadata["padj_cutoff"] == 0.05
    assert explicit.metadata["reference_lines"]["source"] == "spec"


def test_volcano_renderer_top_n_labels_and_highlights():
    renderer = VolcanoRenderer()
    table = _volcano_table(
        [
            ("ZETA", 3.0, 1e-8, 1e-6),
            ("ALPHA", 2.5, 1e-6, 1e-4),
            ("BETA", 2.5, 1e-6, 1e-4),
            ("TP53", 2.1, 1e-5, 1e-3),
            ("DELTA", -2.5, 1e-7, 1e-5),
            ("EPS", -2.0, 1e-5, 1e-3),
            ("NS1", 0.1, 0.4, 0.5),
        ]
    )
    fig = renderer.render(
        table,
        params={"top_n_up": 2, "top_n_down": 1, "highlight_genes": ["TP53"]},
    )
    # Up ranked by -log10(padj) desc then gene asc: ZETA, then ALPHA before BETA.
    # Down top 1: DELTA; highlight adds TP53.
    assert fig.metadata["labeled_genes"] == ["ALPHA", "DELTA", "TP53", "ZETA"]
    assert fig.metadata["top_n_up"] == 2
    assert fig.metadata["top_n_down"] == 1
    assert fig.metadata["highlight_genes"] == ["TP53"]
    for gene in ("ALPHA", "DELTA", "TP53", "ZETA"):
        assert f">{gene}<" in fig.svg
    for gene in ("BETA", "EPS", "NS1"):
        assert f">{gene}<" not in fig.svg

    style_highlight = renderer.render(
        table,
        style={"highlight_genes": ["TP53"]},
        params={"top_n_up": 2},
    )
    assert style_highlight.metadata["labeled_genes"] == ["ALPHA", "TP53", "ZETA"]
    assert style_highlight.metadata["top_n_up"] == 2
    assert style_highlight.metadata["top_n_down"] == 0

    no_top = renderer.render(table, params={"top_n_up": 0, "top_n_down": None})
    assert no_top.metadata["labeled_genes"] == []
    assert no_top.metadata["top_n_up"] == 0
    assert no_top.metadata["top_n_down"] == 0
    for gene in ("ZETA", "ALPHA", "DELTA"):
        assert f">{gene}<" not in no_top.svg


def test_volcano_renderer_extra_metadata_merged_into_svg_and_artifact():
    renderer = VolcanoRenderer()
    table = _volcano_table([("TP53", 2.5, 1e-5, 1e-4), ("NS1", 0.1, 0.4, 0.5)])
    extra = {
        "visualization_id": "viz-1",
        "visualization_version_id": "vviz-1",
        "visualization_version_number": 2,
        "spec_schema_version": "bioa.viz_spec/v1",
        "analysis_result_id": "res-1",
        "analysis_rerun": False,
        "renderer": "not-volcano",
        "n_points": 999,
        "n_up": 999,
    }
    fig = renderer.render(table, params={"extra_metadata": extra})
    for key in (
        "visualization_id",
        "visualization_version_id",
        "visualization_version_number",
        "spec_schema_version",
        "analysis_result_id",
        "analysis_rerun",
    ):
        assert fig.metadata[key] == extra[key]
    # Core renderer keys take precedence over conflicting extra metadata.
    assert fig.metadata["renderer"] == "volcano"
    assert fig.metadata["n_points"] == 2
    assert fig.metadata["n_up"] == 1
    assert fig.metadata["n_not_significant"] == 1

    comment = fig.svg.split("<!-- bioa-metadata: ", 1)[1].split(" -->", 1)[0]
    embedded = json.loads(comment)
    assert embedded["visualization_id"] == "viz-1"
    assert embedded["visualization_version_id"] == "vviz-1"
    assert embedded["renderer"] == "volcano"
    assert embedded["n_points"] == 2
    assert '"visualization_id": "viz-1"' in fig.svg


def test_volcano_renderer_empty_table_raises_value_error():
    renderer = VolcanoRenderer()
    with pytest.raises(ValueError):
        renderer.render((["gene", "logFC", "padj"], []))
    with pytest.raises(ValueError):
        renderer.render((["gene", "logFC", "padj"], [["TP53", "NA", "NA"]]))


# ---------------------------------------------------------------------------
# WP2-C1 Task 4: volcano MVP service flow (create / apply intent / restore)
# ---------------------------------------------------------------------------

_FLOW_ROWS = [
    ("GUP1", 2.5, 1e-4, 0.001),
    ("GUP2", 2.2, 1e-4, 0.02),
    ("GDOWN1", -2.5, 1e-4, 0.001),
    ("GNUL1", 0.1, 0.5, 0.8),
    ("TP53", 2.8, 1e-6, 1e-5),
    ("EGFR", -2.4, 1e-4, 0.001),
    ("MYC", 2.3, 1e-5, 0.0005),
]

_REQUIRED_METADATA_KEYS = (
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
    "reference_lines",
    "n_total",
    "n_visible",
    "n_filtered_out",
    "n_up",
    "n_down",
    "n_not_significant",
    "labeled_genes",
    "top_n_up",
    "top_n_down",
)


@pytest.fixture
def flow_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'volcano_flow.db'}")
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


def _flow_env(
    base: Path,
    *,
    root_name: str = "ws",
    output_name: str = "output",
    result_id: str = "res-flow-1",
):
    base = Path(base)
    store_root = base / root_name
    store = ArtifactStore(store_root)
    file_path = store_root / "source" / "DE_result.csv"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj"])
        for row in _FLOW_ROWS:
            writer.writerow(row)
    source_bytes = file_path.read_bytes()
    artifact = ArtifactRecord.from_file("de_result", file_path)
    result = AnalysisResult(
        result_id=result_id,
        project_id="p1",
        skill_name="demo",
        summary={"padj_cutoff": 0.05, "lfc_cutoff": 1.0},
        parameters={},
        artifacts=[artifact],
    )
    store.save_result(result)
    return SimpleNamespace(
        store_root=store_root,
        store=store,
        file_path=file_path,
        artifact=artifact,
        result=result,
        result_json_path=store.results_dir / f"{result_id}.json",
        source_bytes=source_bytes,
        source_sha256="sha256:" + hashlib.sha256(source_bytes).hexdigest(),
        output_root=base / output_name,
    )


def _flow_data_ref(env) -> VisualizationDataRef:
    return VisualizationDataRef(
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
        name=env.artifact.name,
    )


def _create_flow_v1(db, env, **overrides):
    kwargs = dict(
        db=db,
        project_id="p1",
        store_root=env.store_root,
        output_root=env.output_root,
        chart_type="volcano",
        data_ref=_flow_data_ref(env),
        user_request="画火山图",
    )
    kwargs.update(overrides)
    return create_visualization_from_result(**kwargs)


def _apply_flow_phrase(db, env, visualization_id, phrase, **overrides):
    intent = parse_visualization_intent(phrase, chart_type="volcano")
    kwargs = dict(
        db=db,
        project_id="p1",
        visualization_id=visualization_id,
        intent=intent,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    kwargs.update(overrides)
    return apply_visualization_intent(**kwargs)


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


def _assert_final_artifact(
    version: VisualizationVersion,
    *,
    output_root: Path,
    visualization_id: str,
    version_number: int,
):
    refs = version.output_artifact_refs_json
    assert isinstance(refs, list) and len(refs) == 1
    ref = refs[0]
    path = canonical_artifact_path(
        output_root, visualization_id, version_number, "volcano"
    )
    assert Path(ref["path"]).resolve() == path.resolve()
    assert ref["format"] == "svg"
    assert ref["renderer"] == "volcano"
    assert path.is_file()
    data = path.read_bytes()
    assert data
    assert ref["sha256"] == "sha256:" + hashlib.sha256(data).hexdigest()
    return path, ref


def _assert_required_metadata(
    version: VisualizationVersion,
    *,
    visualization_id: str,
    version_number: int,
    result_id: str,
    artifact_id: str,
    content_hash: str,
):
    meta = version.renderer_metadata_json
    assert isinstance(meta, dict)
    for key in _REQUIRED_METADATA_KEYS:
        assert key in meta, f"missing metadata key {key}"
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
    assert meta["renderer"] == "volcano"
    assert meta["analysis_rerun"] is False
    return meta


def _forbid_r(monkeypatch):
    calls: list[tuple[str, tuple, dict]] = []
    import bioa.execution.runner as runner

    def _fail_run_skill(*args, **kwargs):
        calls.append(("run_skill", args, kwargs))
        raise AssertionError("R skill execution must not be called")

    def _fail_popen(*args, **kwargs):
        calls.append(("Popen", args, kwargs))
        raise AssertionError("subprocess execution must not be called")

    monkeypatch.setattr(runner, "run_skill", _fail_run_skill)
    monkeypatch.setattr(subprocess, "Popen", _fail_popen)
    return calls


def test_create_visualization_from_result_v1_persists_rendered_artifact_and_metadata(
    flow_db, tmp_path, monkeypatch
):
    env = _flow_env(tmp_path)
    calls = _forbid_r(monkeypatch)
    result_json_before = env.result_json_path.read_bytes()

    viz, version = _create_flow_v1(flow_db, env, user_request="画火山图")

    assert isinstance(viz, Visualization)
    assert isinstance(version, VisualizationVersion)
    assert viz.project_id == "p1"
    assert viz.analysis_result_id == env.result.result_id
    assert viz.chart_type == "volcano"
    assert viz.current_version_id == version.id
    assert viz.current_version_number == 1
    assert version.visualization_id == viz.id
    assert version.version_number == 1
    assert version.parent_version_id is None
    assert version.operation == "CREATE"
    assert version.user_request == "画火山图"
    assert get_current_version(flow_db, viz.id).id == version.id

    spec = version_spec(version)
    assert spec.visualization_id == viz.id
    assert spec.analysis_result_id == env.result.result_id
    assert spec.chart_type == "volcano"
    assert spec.data_ref.artifact_id == env.artifact.artifact_id
    assert spec.data_ref.content_hash == env.source_sha256

    path, _ref = _assert_final_artifact(
        version,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=1,
    )
    meta = _assert_required_metadata(
        version,
        visualization_id=viz.id,
        version_number=1,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta["display_filters"] == {}
    assert meta["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "result_default",
    }
    assert meta["n_total"] == 7
    assert meta["n_visible"] == 7
    assert meta["n_filtered_out"] == 0
    assert meta["n_points"] == 7
    assert meta["n_up"] == 4
    assert meta["n_down"] == 2
    assert meta["n_not_significant"] == 1
    assert meta["labeled_genes"] == []
    assert meta["top_n_up"] == 0
    assert meta["top_n_down"] == 0

    comment = (
        path.read_text(encoding="utf-8")
        .split("<!-- bioa-metadata: ", 1)[1]
        .split(" -->", 1)[0]
    )
    embedded = json.loads(comment)
    assert embedded["visualization_id"] == viz.id
    assert embedded["visualization_version_id"] == version.id
    assert embedded["visualization_version_number"] == 1
    assert embedded["analysis_result_id"] == env.result.result_id
    assert embedded["analysis_rerun"] is False

    assert env.file_path.read_bytes() == env.source_bytes
    assert (
        "sha256:" + hashlib.sha256(env.file_path.read_bytes()).hexdigest()
        == env.source_sha256
    )
    assert env.result_json_path.read_bytes() == result_json_before
    assert _staging_entries(env.output_root) == []
    assert calls == []


def test_apply_intent_creates_sequential_versions_with_reference_lines_and_display_filters_independent(
    flow_db, tmp_path
):
    env = _flow_env(tmp_path)
    result_json_before = env.result_json_path.read_bytes()
    viz, v1 = _create_flow_v1(flow_db, env)
    v1_row = _version_row_snapshot(flow_db, v1.id)

    intent_style = parse_visualization_intent(
        "把上调基因改成红色", chart_type="volcano"
    )
    v2 = apply_visualization_intent(
        flow_db,
        project_id="p1",
        visualization_id=viz.id,
        intent=intent_style,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert v2.version_number == 2
    assert v2.parent_version_id == v1.id
    assert v2.operation == intent_style.operation.value == "STYLE_UPDATE"
    assert v2.user_request == "把上调基因改成红色"
    spec2 = version_spec(v2)
    assert spec2.style.up_color == "#D62728"
    meta2 = _assert_required_metadata(
        v2,
        visualization_id=viz.id,
        version_number=2,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta2["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "result_default",
    }
    assert meta2["display_filters"] == {}
    assert meta2["n_points"] == 7
    assert meta2["n_up"] == 4
    assert meta2["n_down"] == 2
    assert meta2["n_not_significant"] == 1
    _assert_final_artifact(
        v2,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=2,
    )
    v2_row = _version_row_snapshot(flow_db, v2.id)

    intent_ref = parse_visualization_intent("把阈值线改到 0.01", chart_type="volcano")
    v3 = apply_visualization_intent(
        flow_db,
        project_id="p1",
        visualization_id=viz.id,
        intent=intent_ref,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert v3.version_number == 3
    assert v3.parent_version_id == v2.id
    assert v3.operation == intent_ref.operation.value == "ANNOTATION_UPDATE"
    spec3 = version_spec(v3)
    assert spec3.filters.display_only == {}
    assert spec3.annotations["reference_lines"]["padj_threshold"] == 0.01
    meta3 = _assert_required_metadata(
        v3,
        visualization_id=viz.id,
        version_number=3,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta3["display_filters"] == {}
    assert meta3["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.0,
        "source": "spec",
    }
    assert meta3["n_total"] == 7
    assert meta3["n_visible"] == 7
    assert meta3["n_filtered_out"] == 0
    assert meta3["n_points"] == 7
    assert meta3["n_up"] == 3
    assert meta3["n_down"] == 2
    assert meta3["n_not_significant"] == 2
    _assert_final_artifact(
        v3,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=3,
    )
    v3_row = _version_row_snapshot(flow_db, v3.id)

    intent_filter = parse_visualization_intent(
        "只显示 padj < 0.01 的点", chart_type="volcano"
    )
    v4 = apply_visualization_intent(
        flow_db,
        project_id="p1",
        visualization_id=viz.id,
        intent=intent_filter,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert v4.version_number == 4
    assert v4.parent_version_id == v3.id
    assert v4.operation == intent_filter.operation.value == "DISPLAY_FILTER"
    spec4 = version_spec(v4)
    assert spec4.filters.display_only == {"max_padj": 0.01}
    assert spec4.annotations["reference_lines"]["padj_threshold"] == 0.01
    meta4 = _assert_required_metadata(
        v4,
        visualization_id=viz.id,
        version_number=4,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta4["display_filters"] == {"max_padj": 0.01}
    assert meta4["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.0,
        "source": "spec",
    }
    assert meta4["n_total"] == 7
    assert meta4["n_visible"] == 5
    assert meta4["n_filtered_out"] == 2
    assert meta4["n_points"] == 5
    assert meta4["n_up"] == 3
    assert meta4["n_down"] == 2
    assert meta4["n_not_significant"] == 0
    _assert_final_artifact(
        v4,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=4,
    )

    # Previous immutable version rows and canonical artifacts are untouched.
    assert _version_row_snapshot(flow_db, v1.id) == v1_row
    assert _version_row_snapshot(flow_db, v2.id) == v2_row
    assert _version_row_snapshot(flow_db, v3.id) == v3_row
    for version, number in ((v1, 1), (v2, 2), (v3, 3), (v4, 4)):
        _assert_final_artifact(
            version,
            output_root=env.output_root,
            visualization_id=viz.id,
            version_number=number,
        )

    assert env.file_path.read_bytes() == env.source_bytes
    assert (
        "sha256:" + hashlib.sha256(env.file_path.read_bytes()).hexdigest()
        == env.source_sha256
    )
    assert env.result_json_path.read_bytes() == result_json_before
    assert get_current_version(flow_db, viz.id).id == v4.id
    assert _staging_entries(env.output_root) == []


def test_apply_intent_highlight_and_bare_threshold_clarification_and_analysis_update(
    flow_db, tmp_path, monkeypatch
):
    env = _flow_env(tmp_path)
    calls = _forbid_r(monkeypatch)
    viz, v1 = _create_flow_v1(flow_db, env)

    highlight_intent = parse_visualization_intent(
        "只标记 TP53、EGFR 和 MYC", chart_type="volcano"
    )
    assert highlight_intent.operation.value == "ANNOTATION_UPDATE"
    v2 = apply_visualization_intent(
        flow_db,
        project_id="p1",
        visualization_id=viz.id,
        intent=highlight_intent,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert v2.version_number == 2
    assert v2.parent_version_id == v1.id
    assert v2.operation == "ANNOTATION_UPDATE"
    assert v2.user_request == "只标记 TP53、EGFR 和 MYC"
    spec2 = version_spec(v2)
    assert spec2.annotations["highlight_genes"] == ["TP53", "EGFR", "MYC"]
    meta2 = _assert_required_metadata(
        v2,
        visualization_id=viz.id,
        version_number=2,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    assert meta2["highlight_genes"] == ["TP53", "EGFR", "MYC"]
    assert meta2["labeled_genes"] == ["EGFR", "MYC", "TP53"]
    assert {"TP53", "EGFR", "MYC"} <= set(meta2["labeled_genes"])
    assert meta2["top_n_up"] == 0
    assert meta2["top_n_down"] == 0
    path2, _ref2 = _assert_final_artifact(
        v2,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=2,
    )
    svg = path2.read_text(encoding="utf-8")
    for gene in ("TP53", "EGFR", "MYC"):
        assert f">{gene}<" in svg

    versions_before = _version_snapshot(flow_db, viz.id)
    files_before = _output_files(env.output_root)

    bare = parse_visualization_intent(
        "把显著性阈值改为 0.01", chart_type="volcano"
    )
    assert bare.needs_clarification is True
    assert bare.operation is None
    assert bare.patch == {}
    with pytest.raises(VisualizationPatchError):
        apply_visualization_intent(
            flow_db,
            project_id="p1",
            visualization_id=viz.id,
            intent=bare,
            store_root=env.store_root,
            output_root=env.output_root,
        )
    assert _version_snapshot(flow_db, viz.id) == versions_before
    assert _output_files(env.output_root) == files_before
    assert _staging_entries(env.output_root) == []
    assert get_current_version(flow_db, viz.id).id == v2.id

    analysis = parse_visualization_intent(
        "用 FDR 0.01 重新计算差异分析", chart_type="volcano"
    )
    assert analysis.operation.value == "ANALYSIS_UPDATE"
    assert analysis.patch == {}
    with pytest.raises(VisualizationPatchError):
        apply_visualization_intent(
            flow_db,
            project_id="p1",
            visualization_id=viz.id,
            intent=analysis,
            store_root=env.store_root,
            output_root=env.output_root,
        )
    assert _version_snapshot(flow_db, viz.id) == versions_before
    assert _output_files(env.output_root) == files_before
    assert _staging_entries(env.output_root) == []
    assert get_current_version(flow_db, viz.id).id == v2.id
    assert calls == []


def test_apply_intent_rejects_stale_source_and_unknown_chart_without_new_version(
    flow_db, tmp_path
):
    env = _flow_env(tmp_path)
    viz, v1 = _create_flow_v1(flow_db, env)
    versions_before = _version_snapshot(flow_db, viz.id)
    files_before = _output_files(env.output_root)
    result_json_before = env.result_json_path.read_bytes()

    env.file_path.write_bytes(env.source_bytes + b"EXTRA,1.0,0.01,0.001\n")
    tampered_sha = "sha256:" + hashlib.sha256(env.file_path.read_bytes()).hexdigest()
    assert tampered_sha != env.source_sha256

    with pytest.raises(VisualizationStaleError):
        _apply_flow_phrase(flow_db, env, viz.id, "把上调基因改成红色")
    assert _version_snapshot(flow_db, viz.id) == versions_before
    assert _output_files(env.output_root) == files_before
    assert _staging_entries(env.output_root) == []
    assert get_current_version(flow_db, viz.id).id == v1.id
    assert env.result_json_path.read_bytes() == result_json_before
    assert not canonical_artifact_path(env.output_root, viz.id, 2).exists()

    env2 = _flow_env(
        tmp_path,
        root_name="ws-pca",
        output_name="output-pca",
        result_id="res-pca-1",
    )
    env2_result_before = env2.result_json_path.read_bytes()
    viz_count = flow_db.query(Visualization).count()
    version_count = flow_db.query(VisualizationVersion).count()
    with pytest.raises(VisualizationValidationError):
        create_visualization_from_result(
            flow_db,
            project_id="p1",
            store_root=env2.store_root,
            output_root=env2.output_root,
            chart_type="heatmap",
            data_ref=_flow_data_ref(env2),
        )
    assert flow_db.query(Visualization).count() == viz_count
    assert flow_db.query(VisualizationVersion).count() == version_count
    assert _output_files(env2.output_root) == []
    assert env2.file_path.read_bytes() == env2.source_bytes
    assert env2.result_json_path.read_bytes() == env2_result_before


def test_restore_then_branch_and_missing_artifact_regeneration(flow_db, tmp_path):
    env = _flow_env(tmp_path)
    viz, v1 = _create_flow_v1(flow_db, env)
    v2 = _apply_flow_phrase(flow_db, env, viz.id, "把上调基因改成红色")
    v3 = _apply_flow_phrase(flow_db, env, viz.id, "把阈值线改到 0.01")
    v4 = _apply_flow_phrase(flow_db, env, viz.id, "只显示 padj < 0.01 的点")
    baseline = _version_snapshot(flow_db, viz.id)
    assert [row["version_number"] for row in baseline] == [1, 2, 3, 4]

    restored_v2 = restore_visualization_version(
        flow_db,
        visualization_id=viz.id,
        version_id_or_number=2,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert restored_v2.id == v2.id
    assert restored_v2.version_number == 2
    flow_db.expire_all()
    assert get_visualization(flow_db, viz.id).current_version_id == v2.id
    assert get_visualization(flow_db, viz.id).current_version_number == 2
    assert get_current_version(flow_db, viz.id).id == v2.id
    assert _version_snapshot(flow_db, viz.id) == baseline

    # Deleting v4's canonical file: restore regenerates exact recorded bytes.
    v4_path, v4_ref = _assert_final_artifact(
        v4,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=4,
    )
    v4_bytes = v4_path.read_bytes()
    v4_row_before = _version_row_snapshot(flow_db, v4.id)
    v4_path.unlink()
    assert not v4_path.exists()
    restored_v4 = restore_visualization_version(
        flow_db,
        visualization_id=viz.id,
        version_id_or_number=v4.id,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert restored_v4.id == v4.id
    assert restored_v4.version_number == 4
    assert v4_path.is_file()
    assert v4_path.read_bytes() == v4_bytes
    assert "sha256:" + hashlib.sha256(v4_bytes).hexdigest() == v4_ref["sha256"]
    assert _version_row_snapshot(flow_db, v4.id) == v4_row_before
    assert get_current_version(flow_db, viz.id).id == v4.id
    assert _staging_entries(env.output_root) == []

    # Corrupted v3 canonical: restore regenerates exact recorded bytes.
    v3_path, v3_ref = _assert_final_artifact(
        v3,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=3,
    )
    v3_bytes = v3_path.read_bytes()
    v3_row_before = _version_row_snapshot(flow_db, v3.id)
    v3_path.write_bytes(b"not an svg")
    restored_v3 = restore_visualization_version(
        flow_db,
        visualization_id=viz.id,
        version_id_or_number=v3.id,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert restored_v3.id == v3.id
    assert v3_path.read_bytes() == v3_bytes
    assert "sha256:" + hashlib.sha256(v3_path.read_bytes()).hexdigest() == v3_ref[
        "sha256"
    ]
    assert _version_row_snapshot(flow_db, v3.id) == v3_row_before
    assert get_current_version(flow_db, viz.id).id == v3.id
    assert _version_snapshot(flow_db, viz.id) == baseline

    # Foreign and missing versions are rejected without moving the pointer.
    other_viz, other_v1 = _create_flow_v1(
        flow_db, env, user_request="另一个火山图"
    )
    assert other_viz.id != viz.id
    for selector in (other_v1.id, 99, "vviz-missing"):
        with pytest.raises(VisualizationValidationError):
            restore_visualization_version(
                flow_db,
                visualization_id=viz.id,
                version_id_or_number=selector,
                store_root=env.store_root,
                output_root=env.output_root,
            )
    assert get_current_version(flow_db, viz.id).id == v3.id
    assert get_current_version(flow_db, other_viz.id).id == other_v1.id
    assert _version_snapshot(flow_db, viz.id) == baseline
    assert [v.version_number for v in list_versions(flow_db, viz.id)] == [
        1,
        2,
        3,
        4,
    ]

    # Restore v2 then branch: next apply creates v5 with parent v2 at max+1.
    restore_visualization_version(
        flow_db,
        visualization_id=viz.id,
        version_id_or_number=2,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert get_current_version(flow_db, viz.id).id == v2.id
    v5 = _apply_flow_phrase(flow_db, env, viz.id, "只显示 padj < 0.01 的点")
    assert v5.version_number == 5
    assert v5.parent_version_id == v2.id
    assert v5.operation == "DISPLAY_FILTER"
    spec5 = version_spec(v5)
    assert spec5.style.up_color == "#D62728"
    assert spec5.filters.display_only == {"max_padj": 0.01}
    assert "reference_lines" not in spec5.annotations
    meta5 = _assert_required_metadata(
        v5,
        visualization_id=viz.id,
        version_number=5,
        result_id=env.result.result_id,
        artifact_id=env.artifact.artifact_id,
        content_hash=env.source_sha256,
    )
    # Branch inherits v2 defaults, not v3/v4's 0.01 reference-line override.
    assert meta5["reference_lines"] == {
        "padj_threshold": 0.05,
        "logfc_threshold": 1.0,
        "source": "result_default",
    }
    assert meta5["n_total"] == 7
    assert meta5["n_visible"] == 5
    assert meta5["n_filtered_out"] == 2
    assert meta5["n_points"] == 5
    assert meta5["n_up"] == 3
    assert meta5["n_down"] == 2
    assert meta5["n_not_significant"] == 0
    _assert_final_artifact(
        v5,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=5,
    )
    assert get_current_version(flow_db, viz.id).id == v5.id
    assert [v.version_number for v in list_versions(flow_db, viz.id)] == [
        1,
        2,
        3,
        4,
        5,
    ]
    after = _version_snapshot(flow_db, viz.id)
    assert after[:4] == baseline
    for version, number in ((v1, 1), (v2, 2), (v3, 3), (v4, 4)):
        _assert_final_artifact(
            version,
            output_root=env.output_root,
            visualization_id=viz.id,
            version_number=number,
        )


def test_no_r_execution_on_any_visualization_flow(
    flow_db, tmp_path, monkeypatch
):
    calls = _forbid_r(monkeypatch)
    env = _flow_env(tmp_path)
    viz, _v1 = _create_flow_v1(flow_db, env)
    v2 = _apply_flow_phrase(flow_db, env, viz.id, "把上调基因改成红色")
    v3 = _apply_flow_phrase(flow_db, env, viz.id, "只显示 padj < 0.01 的点")

    v3_path, v3_ref = _assert_final_artifact(
        v3,
        output_root=env.output_root,
        visualization_id=viz.id,
        version_number=3,
    )
    v3_bytes = v3_path.read_bytes()
    v3_path.unlink()
    restored = restore_visualization_version(
        flow_db,
        visualization_id=viz.id,
        version_id_or_number=v3.id,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert restored.id == v3.id
    assert v3_path.read_bytes() == v3_bytes
    assert "sha256:" + hashlib.sha256(v3_bytes).hexdigest() == v3_ref["sha256"]

    back = restore_visualization_version(
        flow_db,
        visualization_id=viz.id,
        version_id_or_number=2,
        store_root=env.store_root,
        output_root=env.output_root,
    )
    assert back.id == v2.id
    assert get_current_version(flow_db, viz.id).id == v2.id
    assert calls == []
