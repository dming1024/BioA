"""WP2-C1 Task 1: volcano data adapter and chart registry."""

from __future__ import annotations

import csv
import hashlib
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from bioa.results.models import AnalysisResult, ArtifactRecord
from bioa.visualization import (
    VisualizationDataIntegrityError,
    VisualizationDataRef,
    VisualizationSpec,
    VisualizationValidationError,
)
from bioa.visualization.data import (
    ADAPTER_VERSION,
    ChartAdapter,
    VisualizationData,
    VolcanoAdapter,
)
from bioa.visualization.registry import (
    ChartRegistration,
    get_chart_registration,
    register_chart,
    supported_visualization_charts,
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

    with pytest.raises(VisualizationValidationError):
        get_chart_registration("pca")
    with pytest.raises(VisualizationValidationError):
        get_chart_registration("does_not_exist")

    assert supported_visualization_charts() == ("volcano",)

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
    assert supported_visualization_charts() == ("volcano",)
