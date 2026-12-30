"""WP2-B Task 1: reference lines and annotation schema validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from bioa.visualization import (
    ReferenceLines,
    VisualizationAnnotations,
    VisualizationDataRef,
    VisualizationPatchError,
    VisualizationSpec,
    VisualizationSpecError,
    VisualizationValidationError,
    spec_issues,
    validate_visualization_spec,
)


def _valid_spec_payload(**overrides):
    payload = {
        "analysis_result_id": "res-1",
        "chart_type": "volcano",
        "data_ref": {"artifact_id": "art-1"},
    }
    payload.update(overrides)
    return payload


def _valid_spec(**overrides) -> VisualizationSpec:
    return VisualizationSpec(**_valid_spec_payload(**overrides))


def test_reference_lines_model_validates_ranges_and_types():
    model = ReferenceLines(padj_threshold=0.01, logfc_threshold=1.5)
    assert model.padj_threshold == 0.01
    assert model.logfc_threshold == 1.5
    assert ReferenceLines().padj_threshold is None
    assert ReferenceLines().logfc_threshold is None

    for bad in (1.5, -0.1, "0.1", True):
        with pytest.raises(ValidationError):
            ReferenceLines(padj_threshold=bad)
    for bad in (-1, True, "1"):
        with pytest.raises(ValidationError):
            ReferenceLines(logfc_threshold=bad)


def test_annotations_model_validates_known_fields_and_rejects_unknown():
    model = VisualizationAnnotations.model_validate(
        {
            "highlight_genes": ["TP53", "EGFR"],
            "top_n_up": 10,
            "top_n_down": 5,
            "reference_lines": {"padj_threshold": 0.01, "logfc_threshold": 1.0},
        }
    )
    assert model.highlight_genes == ["TP53", "EGFR"]
    assert model.top_n_up == 10
    assert model.top_n_down == 5
    assert model.reference_lines is not None
    assert model.reference_lines.padj_threshold == 0.01
    assert model.reference_lines.logfc_threshold == 1.0

    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"nope": 1})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"top_n_up": -1})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"top_n_up": True})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"top_n_down": -1})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"top_n_down": True})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"highlight_genes": [""]})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"highlight_genes": ["TP53", "   "]})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate({"highlight_genes": ["TP53", 1]})
    with pytest.raises(ValidationError):
        VisualizationAnnotations.model_validate(
            {"reference_lines": {"padj_threshold": 2.0}}
        )

    deduped = VisualizationAnnotations.model_validate(
        {"highlight_genes": ["TP53", "EGFR", "TP53", " EGFR "]}
    )
    assert deduped.highlight_genes == ["TP53", "EGFR"]


def test_visualization_spec_validates_annotations_via_spec_issues():
    annotations = {
        "highlight_genes": ["TP53", "EGFR"],
        "top_n_up": 10,
        "top_n_down": 5,
        "reference_lines": {"padj_threshold": 0.01, "logfc_threshold": 1.0},
    }
    spec = _valid_spec(annotations=annotations)
    assert spec_issues(spec) == []
    assert validate_visualization_spec(spec) is spec
    assert validate_visualization_spec(_valid_spec_payload(annotations=annotations))

    bad = _valid_spec(annotations={"reference_lines": {"padj_threshold": 2.0}})
    assert any("annotations" in issue for issue in spec_issues(bad))
    with pytest.raises(VisualizationSpecError):
        validate_visualization_spec(bad)

    bad_filter_padj = _valid_spec(
        filters={"display_only": {"max_padj": 2.0}}
    )
    with pytest.raises(VisualizationSpecError):
        validate_visualization_spec(bad_filter_padj)
    bad_filter_logfc = _valid_spec(
        filters={"display_only": {"min_abs_logfc": -1}}
    )
    with pytest.raises(VisualizationSpecError):
        validate_visualization_spec(bad_filter_logfc)

    existing = _valid_spec(
        annotations={
            "top_n_up": 10,
            "top_n_down": 10,
            "highlight_genes": ["TP53"],
        }
    )
    assert spec_issues(existing) == []

    copied = spec.model_copy(update={"annotations": {"top_n_up": 5}})
    assert spec_issues(copied) == []
    assert validate_visualization_spec(copied) is copied

    bad_copied = spec.model_copy(
        update={"annotations": {"highlight_genes": [""]}}
    )
    with pytest.raises(VisualizationSpecError):
        validate_visualization_spec(bad_copied)


def test_visualization_patch_error_is_validation_error_subclass():
    assert issubclass(VisualizationPatchError, VisualizationValidationError)
