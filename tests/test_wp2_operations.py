"""WP2-B Tasks 1-4: annotation schema, operation taxonomy, patch allowlist,
intent schema/parser, and apply-intent integration."""

from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from bioa.presentation.style import STYLE_PALETTES, STYLE_THEMES, StyleSpec
from bioa.visualization import (
    ANALYSIS_OPERATIONS,
    COMPATIBLE_CHART_CONVERSIONS,
    EXECUTABLE_OPERATIONS,
    VISUALIZATION_INTENT_SCHEMA_VERSION,
    ReferenceLines,
    VisualizationAnnotations,
    VisualizationControl,
    VisualizationDataRef,
    VisualizationIntent,
    VisualizationOperation,
    VisualizationPatchError,
    VisualizationSpec,
    VisualizationSpecError,
    VisualizationValidationError,
    allowed_patch_paths,
    apply_intent,
    apply_patch,
    is_executable_operation,
    parse_visualization_intent,
    spec_issues,
    validate_intent,
    validate_patch,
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


# --- Task 2: operation taxonomy, patch allowlist, validate_patch/apply_patch ---


def test_enum_and_executable_sets_exact():
    assert [o.value for o in VisualizationOperation] == [
        "STYLE_UPDATE",
        "DISPLAY_FILTER",
        "PLOT_TRANSFORM",
        "ANNOTATION_UPDATE",
        "CHART_TYPE_CHANGE",
        "ANALYSIS_UPDATE",
        "NEW_ANALYSIS",
    ]
    assert [c.value for c in VisualizationControl] == [
        "CREATE_VISUALIZATION",
        "RESTORE_VERSION",
        "LIST_VERSIONS",
        "EXPORT",
    ]
    assert EXECUTABLE_OPERATIONS == frozenset(
        {
            VisualizationOperation.STYLE_UPDATE,
            VisualizationOperation.DISPLAY_FILTER,
            VisualizationOperation.PLOT_TRANSFORM,
            VisualizationOperation.ANNOTATION_UPDATE,
        }
    )
    assert ANALYSIS_OPERATIONS == frozenset(
        {
            VisualizationOperation.ANALYSIS_UPDATE,
            VisualizationOperation.NEW_ANALYSIS,
        }
    )
    assert COMPATIBLE_CHART_CONVERSIONS == {}
    assert is_executable_operation("STYLE_UPDATE", chart_type="volcano") is True
    assert (
        is_executable_operation(
            VisualizationOperation.DISPLAY_FILTER, chart_type="volcano"
        )
        is True
    )
    assert is_executable_operation("PLOT_TRANSFORM", chart_type="volcano") is True
    assert is_executable_operation("ANNOTATION_UPDATE", chart_type="pca") is True
    assert is_executable_operation("CHART_TYPE_CHANGE", chart_type="volcano") is False
    assert is_executable_operation("ANALYSIS_UPDATE", chart_type="volcano") is False
    assert is_executable_operation("NEW_ANALYSIS", chart_type="volcano") is False
    assert is_executable_operation("STYLE_UPDATE", chart_type=None) is False
    assert is_executable_operation("STYLE_UPDATE") is False
    assert is_executable_operation("STYLE_UPDATE", chart_type="not-a-chart") is False
    assert is_executable_operation("NOT_AN_OPERATION", chart_type="volcano") is False


def test_allowed_patch_paths_volcano_and_style_vocab_only_from_presentation_style():
    paths = allowed_patch_paths("volcano")
    assert {
        "style.theme",
        "style.palette",
        "style.font_family",
        "style.font_size",
        "style.figure_width",
        "style.figure_height",
        "style.dpi",
        "style.background",
        "style.show_grid",
        "style.label_size",
        "style.label_rotation",
        "style.label_size_pt",
        "style.up_color",
        "style.down_color",
        "style.neutral_color",
        "style.title",
    } <= paths
    assert {
        "filters.display_only.max_padj",
        "filters.display_only.min_abs_logfc",
        "annotations.reference_lines.padj_threshold",
        "annotations.reference_lines.logfc_threshold",
        "annotations.highlight_genes",
        "annotations.top_n_up",
        "annotations.top_n_down",
    } <= paths
    assert "style.highlight_genes" not in paths
    assert "annotations.unknown" not in paths

    style_fields = {p.split(".", 1)[1] for p in paths if p.startswith("style.")}
    assert style_fields == set(StyleSpec.model_fields) - {"highlight_genes"}

    assert allowed_patch_paths("pca") == {
        p for p in paths if p.startswith("style.")
    } | {
        "filters.display_only.groups",
        "annotations.highlight_samples",
        "annotations.show_labels",
    }
    with pytest.raises(VisualizationPatchError):
        allowed_patch_paths("not-a-chart")

    for theme in STYLE_THEMES:
        assert validate_patch(
            "STYLE_UPDATE", chart_type="volcano", patch={"style.theme": theme}
        ) == {"style.theme": theme}
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "STYLE_UPDATE", chart_type="volcano", patch={"style.theme": "neon"}
        )
    for palette in STYLE_PALETTES:
        assert validate_patch(
            "STYLE_UPDATE", chart_type="volcano", patch={"style.palette": palette}
        ) == {"style.palette": palette}
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "STYLE_UPDATE",
            chart_type="volcano",
            patch={"style.palette": "notapalette"},
        )
    assert validate_patch(
        "STYLE_UPDATE", chart_type="volcano", patch={"style.palette": None}
    ) == {"style.palette": None}


def test_validate_patch_accepts_style_and_volcano_paths_and_normalizes_without_mutation():
    style_patch = {
        "style.theme": "nature",
        "style.palette": "okabe_ito",
        "style.font_family": "serif",
        "style.font_size": 18,
        "style.figure_width": 7.5,
        "style.figure_height": 5,
        "style.dpi": 600,
        "style.background": "dark",
        "style.show_grid": True,
        "style.label_size": 4.5,
        "style.label_rotation": True,
        "style.label_size_pt": 12.5,
        "style.up_color": "#D62728",
        "style.down_color": "#1f77b4",
        "style.neutral_color": "Gray",
        "style.title": "Differential expression",
    }
    style_snapshot = copy.deepcopy(style_patch)
    normalized_style = validate_patch(
        VisualizationOperation.STYLE_UPDATE,
        chart_type="volcano",
        patch=style_patch,
    )
    assert normalized_style == style_patch
    assert normalized_style is not style_patch
    assert style_patch == style_snapshot

    assert validate_patch(
        "STYLE_UPDATE",
        chart_type="volcano",
        patch={"style.label_size_pt": None},
    ) == {"style.label_size_pt": None}

    for color in (
        "#abc",
        "#A1B2C3",
        "#000000",
        "red",
        "RED",
        "gray",
        "grey",
        "green",
        "orange",
        "purple",
        "yellow",
        "black",
        "white",
        "Blue",
    ):
        assert validate_patch(
            "STYLE_UPDATE", chart_type="volcano", patch={"style.up_color": color}
        ) == {"style.up_color": color}

    filter_patch = {
        "filters.display_only.max_padj": 0.05,
        "filters.display_only.min_abs_logfc": 1,
    }
    filter_snapshot = copy.deepcopy(filter_patch)
    assert validate_patch(
        "DISPLAY_FILTER", chart_type="volcano", patch=filter_patch
    ) == filter_patch
    assert filter_patch == filter_snapshot
    assert validate_patch(
        "DISPLAY_FILTER",
        chart_type="volcano",
        patch={"filters.display_only.max_padj": 0},
    ) == {"filters.display_only.max_padj": 0}

    raw_genes = [" TP53 ", "EGFR", "TP53", "MYC", "EGFR "]
    genes_snapshot = list(raw_genes)
    annotation_patch = {
        "annotations.reference_lines.padj_threshold": 0.01,
        "annotations.reference_lines.logfc_threshold": 1.5,
        "annotations.highlight_genes": raw_genes,
        "annotations.top_n_up": 10,
        "annotations.top_n_down": 0,
    }
    normalized_annotations = validate_patch(
        "ANNOTATION_UPDATE", chart_type="volcano", patch=annotation_patch
    )
    assert normalized_annotations == {
        "annotations.reference_lines.padj_threshold": 0.01,
        "annotations.reference_lines.logfc_threshold": 1.5,
        "annotations.highlight_genes": ["TP53", "EGFR", "MYC"],
        "annotations.top_n_up": 10,
        "annotations.top_n_down": 0,
    }
    assert annotation_patch["annotations.highlight_genes"] == genes_snapshot
    normalized_annotations["annotations.highlight_genes"].append("X")
    assert annotation_patch["annotations.highlight_genes"] == genes_snapshot


@pytest.mark.parametrize(
    "operation,patch",
    [
        ("STYLE_UPDATE", {"analysis_result_id": "res-2"}),
        ("STYLE_UPDATE", {"data_ref.artifact_id": "art-2"}),
        ("STYLE_UPDATE", {"chart_type": "pca"}),
        ("STYLE_UPDATE", {"parameters.method": "welch"}),
        ("STYLE_UPDATE", {"parameters": {"method": "welch"}}),
        ("STYLE_UPDATE", {"style.unknown": 1}),
        ("STYLE_UPDATE", {"style.highlight_genes": ["TP53"]}),
        ("DISPLAY_FILTER", {"filters.display_only.max_padj": 1.5}),
        ("DISPLAY_FILTER", {"filters.display_only.max_padj": -0.1}),
        ("DISPLAY_FILTER", {"filters.display_only.max_padj": True}),
        ("DISPLAY_FILTER", {"filters.display_only.min_abs_logfc": -0.1}),
        ("DISPLAY_FILTER", {"filters.display_only.min_abs_logfc": False}),
        ("DISPLAY_FILTER", {"filters.display_only.unknown": 1}),
        (
            "ANNOTATION_UPDATE",
            {"annotations.reference_lines.padj_threshold": -0.1},
        ),
        (
            "ANNOTATION_UPDATE",
            {"annotations.reference_lines.padj_threshold": 1.1},
        ),
        (
            "ANNOTATION_UPDATE",
            {"annotations.reference_lines.padj_threshold": True},
        ),
        (
            "ANNOTATION_UPDATE",
            {"annotations.reference_lines.logfc_threshold": -1},
        ),
        (
            "ANNOTATION_UPDATE",
            {"annotations.reference_lines.logfc_threshold": "1"},
        ),
        ("ANNOTATION_UPDATE", {"annotations.top_n_up": True}),
        ("ANNOTATION_UPDATE", {"annotations.top_n_up": -1}),
        ("ANNOTATION_UPDATE", {"annotations.top_n_down": -1}),
        ("ANNOTATION_UPDATE", {"annotations.top_n_down": 1.5}),
        ("ANNOTATION_UPDATE", {"annotations.highlight_genes": [""]}),
        ("ANNOTATION_UPDATE", {"annotations.highlight_genes": ["   "]}),
        ("ANNOTATION_UPDATE", {"annotations.highlight_genes": ["TP53", 1]}),
        ("ANNOTATION_UPDATE", {"annotations.highlight_genes": "TP53"}),
        ("ANNOTATION_UPDATE", {"annotations.unknown": 1}),
        ("STYLE_UPDATE", {"filters.display_only.max_padj": 0.05}),
        ("DISPLAY_FILTER", {"annotations.highlight_genes": ["TP53"]}),
        ("ANNOTATION_UPDATE", {"style.theme": "dark"}),
        ("STYLE_UPDATE", {}),
        ("DISPLAY_FILTER", {}),
        ("ANNOTATION_UPDATE", {}),
        ("PLOT_TRANSFORM", {}),
        ("PLOT_TRANSFORM", {"transforms.filter": {"min": 1}}),
        ("PLOT_TRANSFORM", {"style.theme": "dark"}),
        ("CHART_TYPE_CHANGE", {"chart_type": "pca"}),
        ("CHART_TYPE_CHANGE", {}),
        ("ANALYSIS_UPDATE", {}),
        ("ANALYSIS_UPDATE", {"style.theme": "dark"}),
        ("NEW_ANALYSIS", {"style.theme": "dark"}),
        ("NOT_AN_OPERATION", {"style.theme": "dark"}),
    ],
)
def test_validate_patch_rejects_forbidden_paths_values_operation_mismatch(
    operation, patch
):
    with pytest.raises(VisualizationPatchError):
        validate_patch(operation, chart_type="volcano", patch=patch)


def test_validate_patch_rejects_invalid_style_values_and_bad_inputs():
    bad_style_patches = [
        {"style.theme": "neon"},
        {"style.theme": 1},
        {"style.palette": "notapalette"},
        {"style.font_family": "comic"},
        {"style.background": "black"},
        {"style.font_size": 5},
        {"style.font_size": 201},
        {"style.font_size": 15.0},
        {"style.font_size": True},
        {"style.label_size": 0.4},
        {"style.label_size": 20.5},
        {"style.label_size": False},
        {"style.label_size_pt": 0.4},
        {"style.label_size_pt": 50.5},
        {"style.label_size_pt": True},
        {"style.figure_width": 0.5},
        {"style.figure_width": 51},
        {"style.figure_height": "6"},
        {"style.dpi": 49},
        {"style.dpi": 1201},
        {"style.dpi": True},
        {"style.show_grid": "true"},
        {"style.show_grid": 1},
        {"style.label_rotation": "false"},
        {"style.up_color": "notacolor"},
        {"style.up_color": "#12"},
        {"style.up_color": "#12345"},
        {"style.up_color": "#GGGGGG"},
        {"style.down_color": 123},
        {"style.neutral_color": None},
        {"style.title": ""},
        {"style.title": "   "},
        {"style.title": 5},
    ]
    for patch in bad_style_patches:
        with pytest.raises(VisualizationPatchError):
            validate_patch("STYLE_UPDATE", chart_type="volcano", patch=patch)

    assert validate_patch(
        "STYLE_UPDATE", chart_type="volcano", patch={"style.font_size": 6}
    ) == {"style.font_size": 6}
    assert validate_patch(
        "STYLE_UPDATE", chart_type="volcano", patch={"style.font_size": 200}
    ) == {"style.font_size": 200}
    assert validate_patch(
        "STYLE_UPDATE", chart_type="volcano", patch={"style.dpi": 50}
    ) == {"style.dpi": 50}
    assert validate_patch(
        "STYLE_UPDATE", chart_type="volcano", patch={"style.dpi": 1200}
    ) == {"style.dpi": 1200}
    assert validate_patch(
        "STYLE_UPDATE",
        chart_type="volcano",
        patch={"style.label_size": 0.5},
    ) == {"style.label_size": 0.5}

    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "STYLE_UPDATE",
            chart_type="volcano",
            patch=[("style.theme", "dark")],  # type: ignore[arg-type]
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "STYLE_UPDATE",
            chart_type="volcano",
            patch={1: "dark"},  # type: ignore[dict-item]
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "STYLE_UPDATE",
            chart_type="not-a-chart",
            patch={"style.theme": "dark"},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "ANNOTATION_UPDATE",
            chart_type="pca",
            patch={"annotations.highlight_genes": ["TP53"]},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "DISPLAY_FILTER",
            chart_type="pca",
            patch={"filters.display_only.max_padj": 0.05},
        )


def test_apply_patch_returns_new_valid_spec_and_keeps_reference_lines_display_filters_independent():
    base = _valid_spec(
        filters={"display_only": {"max_padj": 0.05, "min_abs_logfc": 1.0}},
        annotations={
            "reference_lines": {"padj_threshold": 0.01, "logfc_threshold": 1.0},
            "highlight_genes": ["TP53"],
            "top_n_up": 5,
        },
        style={"theme": "classic", "up_color": "#000000"},
    )
    base_dump = base.model_dump(mode="json")

    styled = apply_patch(
        base, {"style.up_color": "#D62728"}, operation="STYLE_UPDATE"
    )
    assert isinstance(styled, VisualizationSpec)
    assert styled is not base
    assert styled.style.up_color == "#D62728"
    assert styled.style.theme == "classic"
    assert styled.annotations == base.annotations
    assert styled.filters == base.filters
    assert styled.annotations is not base.annotations
    assert base.model_dump(mode="json") == base_dump
    assert apply_patch(base, {"style.up_color": "#D62728"}).style.up_color == "#D62728"

    reference = apply_patch(
        base,
        {"annotations.reference_lines.padj_threshold": 0.02},
        operation=VisualizationOperation.ANNOTATION_UPDATE,
    )
    assert reference.annotations["reference_lines"]["padj_threshold"] == 0.02
    assert reference.annotations["reference_lines"]["logfc_threshold"] == 1.0
    assert reference.filters.display_only == {
        "max_padj": 0.05,
        "min_abs_logfc": 1.0,
    }
    assert reference.style.up_color == "#000000"
    assert base.annotations["reference_lines"]["padj_threshold"] == 0.01
    assert base.model_dump(mode="json") == base_dump

    reference_inferred = apply_patch(
        base, {"annotations.reference_lines.logfc_threshold": 2.0}
    )
    assert reference_inferred.annotations["reference_lines"]["logfc_threshold"] == 2.0
    assert reference_inferred.annotations["reference_lines"]["padj_threshold"] == 0.01
    assert reference_inferred.filters == base.filters

    filtered = apply_patch(
        base, {"filters.display_only.max_padj": 0.1}, operation="DISPLAY_FILTER"
    )
    assert filtered.filters.display_only == {
        "max_padj": 0.1,
        "min_abs_logfc": 1.0,
    }
    assert filtered.annotations == base.annotations
    assert filtered.annotations["reference_lines"]["padj_threshold"] == 0.01
    assert base.filters.display_only["max_padj"] == 0.05
    assert base.model_dump(mode="json") == base_dump

    filtered_inferred = apply_patch(
        base, {"filters.display_only.min_abs_logfc": 0.5}
    )
    assert filtered_inferred.filters.display_only["min_abs_logfc"] == 0.5
    assert filtered_inferred.filters.display_only["max_padj"] == 0.05
    assert filtered_inferred.annotations == base.annotations

    highlighted = apply_patch(
        base, {"annotations.highlight_genes": ["TP53", "EGFR", "MYC", "TP53"]}
    )
    assert highlighted.annotations["highlight_genes"] == ["TP53", "EGFR", "MYC"]
    assert highlighted.annotations["top_n_up"] == 5
    assert highlighted.annotations["reference_lines"] == base.annotations["reference_lines"]
    assert highlighted.filters == base.filters
    assert base.annotations["highlight_genes"] == ["TP53"]
    assert base.model_dump(mode="json") == base_dump

    assert highlighted.visualization_id == base.visualization_id
    assert highlighted.analysis_result_id == base.analysis_result_id
    assert highlighted.chart_type == base.chart_type
    assert highlighted.data_ref == base.data_ref
    assert highlighted.created_at == base.created_at

    bare = _valid_spec()
    assert "reference_lines" not in bare.annotations
    with_reference = apply_patch(
        bare, {"annotations.reference_lines.padj_threshold": 0.01}
    )
    assert with_reference.annotations == {
        "reference_lines": {"padj_threshold": 0.01}
    }
    assert with_reference.filters.display_only == {}
    assert bare.annotations == {}

    both = apply_patch(with_reference, {"filters.display_only.max_padj": 0.05})
    assert both.annotations["reference_lines"]["padj_threshold"] == 0.01
    assert both.filters.display_only == {"max_padj": 0.05}


def test_apply_patch_rejects_invalid_without_changing_spec():
    base = _valid_spec(
        filters={"display_only": {"max_padj": 0.05}},
        annotations={
            "reference_lines": {"padj_threshold": 0.01},
            "highlight_genes": ["TP53"],
        },
    )
    base_dump = base.model_dump(mode="json")
    rejections = [
        ({"style.theme": "dark", "annotations.highlight_genes": ["EGFR"]}, None),
        ({"filters.display_only.max_padj": 0.05, "annotations.top_n_up": 3}, None),
        (
            {"style.theme": "dark", "annotations.highlight_genes": ["EGFR"]},
            "STYLE_UPDATE",
        ),
        ({"analysis_result_id": "res-2"}, "STYLE_UPDATE"),
        ({"chart_type": "pca"}, None),
        ({"data_ref.artifact_id": "art-2"}, None),
        ({"parameters.method": "welch"}, None),
        ({"style.highlight_genes": ["TP53"]}, None),
        ({"filters.display_only.max_padj": 1.5}, "DISPLAY_FILTER"),
        ({"annotations.reference_lines.padj_threshold": 2.0}, "ANNOTATION_UPDATE"),
        ({"annotations.top_n_up": True}, "ANNOTATION_UPDATE"),
        ({}, None),
        ({}, "STYLE_UPDATE"),
        ({"transforms.filter": {"min": 1}}, "PLOT_TRANSFORM"),
        ({"chart_type": "pca"}, "CHART_TYPE_CHANGE"),
        ({"style.theme": "dark"}, "CHART_TYPE_CHANGE"),
        ({"style.theme": "dark"}, "ANALYSIS_UPDATE"),
        ({"style.theme": "dark"}, "NOT_AN_OPERATION"),
        ({"style.unknown": 1}, "STYLE_UPDATE"),
        ({"annotations.unknown": 1}, None),
    ]
    for patch, operation in rejections:
        with pytest.raises(VisualizationPatchError):
            apply_patch(base, patch, operation=operation)
        assert base.model_dump(mode="json") == base_dump

    weird = base.model_copy(update={"chart_type": "not-a-chart"})
    assert weird.chart_type == "not-a-chart"
    with pytest.raises(VisualizationPatchError):
        apply_patch(weird, {"style.theme": "dark"})

    corrupt = base.model_copy(update={"annotations": {"top_n_up": True}})
    with pytest.raises(VisualizationPatchError):
        apply_patch(corrupt, {"style.theme": "dark"})

    with pytest.raises(VisualizationPatchError):
        apply_patch(
            base,
            ["style.theme"],  # type: ignore[arg-type]
            operation=None,
        )


# --- Task 3: VisualizationIntent schema and deterministic parser ---


def test_intent_schema_validates_version_exclusivity_clarification_control_args():
    style_intent = VisualizationIntent(
        operation="STYLE_UPDATE",
        patch={"style.up_color": "#D62728"},
        confidence=0.9,
        target_visualization_id="viz-1",
        raw_user_request="把上调基因改成红色",
        normalized_request="把上调基因改成红色",
    )
    assert style_intent.schema_version == VISUALIZATION_INTENT_SCHEMA_VERSION
    assert style_intent.operation is VisualizationOperation.STYLE_UPDATE
    assert style_intent.control is None
    assert style_intent.patch == {"style.up_color": "#D62728"}

    analysis_intent = VisualizationIntent(operation="ANALYSIS_UPDATE")
    assert analysis_intent.patch == {}
    assert analysis_intent.control is None
    assert VisualizationIntent(operation="NEW_ANALYSIS").patch == {}

    list_intent = VisualizationIntent(control="LIST_VERSIONS")
    assert list_intent.operation is None
    assert list_intent.patch == {}
    assert list_intent.control is VisualizationControl.LIST_VERSIONS

    clarification = VisualizationIntent(
        needs_clarification=True,
        clarification_question="你是想调整参考线还是过滤点？",
    )
    assert clarification.operation is None
    assert clarification.control is None
    assert clarification.patch == {}
    assert clarification.control_args == {}

    with pytest.raises(ValidationError):
        VisualizationIntent(
            operation="STYLE_UPDATE",
            control="LIST_VERSIONS",
            patch={"style.up_color": "#D62728"},
        )
    with pytest.raises(ValidationError):
        VisualizationIntent()
    with pytest.raises(ValidationError):
        VisualizationIntent(patch={"style.theme": "nature"})
    with pytest.raises(ValidationError):
        VisualizationIntent(needs_clarification=True)
    with pytest.raises(ValidationError):
        VisualizationIntent(
            needs_clarification=True, clarification_question="   "
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            needs_clarification=True,
            clarification_question="?",
            patch={"style.theme": "nature"},
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            operation="STYLE_UPDATE",
            needs_clarification=True,
            clarification_question="?",
            patch={"style.theme": "nature"},
        )

    # executable operations need a non-empty patch unless clarification-only
    with pytest.raises(ValidationError):
        VisualizationIntent(operation="STYLE_UPDATE")
    with pytest.raises(ValidationError):
        VisualizationIntent(operation="DISPLAY_FILTER")
    with pytest.raises(ValidationError):
        VisualizationIntent(operation="ANNOTATION_UPDATE")
    odd_clarification = VisualizationIntent(
        operation="STYLE_UPDATE",
        needs_clarification=True,
        clarification_question="?",
    )
    assert odd_clarification.patch == {}

    # analysis operations never carry a patch
    with pytest.raises(ValidationError):
        VisualizationIntent(
            operation="ANALYSIS_UPDATE",
            patch={"style.theme": "nature"},
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            operation="NEW_ANALYSIS",
            patch={"style.theme": "nature"},
        )

    # CHART_TYPE_CHANGE requires a valid target and an empty patch
    with pytest.raises(ValidationError):
        VisualizationIntent(operation="CHART_TYPE_CHANGE")
    with pytest.raises(ValidationError):
        VisualizationIntent(
            operation="CHART_TYPE_CHANGE", target_chart_type="neon"
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            operation="CHART_TYPE_CHANGE",
            target_chart_type="pca",
            patch={"style.theme": "nature"},
        )
    chart_change = VisualizationIntent(
        operation="CHART_TYPE_CHANGE", target_chart_type="pca"
    )
    assert chart_change.patch == {}

    # control intents
    with pytest.raises(ValidationError):
        VisualizationIntent(control="CREATE_VISUALIZATION")
    with pytest.raises(ValidationError):
        VisualizationIntent(
            control="CREATE_VISUALIZATION", target_chart_type="neon"
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            control="CREATE_VISUALIZATION",
            target_chart_type="volcano",
            patch={"style.theme": "nature"},
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            control="CREATE_VISUALIZATION",
            target_chart_type="volcano",
            control_args={"format": "svg"},
        )
    create_intent = VisualizationIntent(
        control="CREATE_VISUALIZATION", target_chart_type="volcano"
    )
    assert create_intent.operation is None

    previous = VisualizationIntent(
        control="RESTORE_VERSION", control_args={"previous": True}
    )
    assert previous.control_args == {"previous": True}
    by_number = VisualizationIntent(
        control="RESTORE_VERSION", control_args={"version_number": 2}
    )
    assert by_number.control_args == {"version_number": 2}
    by_id = VisualizationIntent(
        control="RESTORE_VERSION", control_args={"version_id": "vviz-abc123"}
    )
    assert by_id.control_args == {"version_id": "vviz-abc123"}
    for bad_args in (
        {},
        {"previous": False},
        {"previous": 1},
        {"previous": True, "version_number": 2},
        {"version_number": 0},
        {"version_number": -1},
        {"version_number": True},
        {"version_number": 1.0},
        {"version_id": ""},
        {"version_id": "   "},
        {"unknown": 1},
        {"format": "svg"},
    ):
        with pytest.raises(ValidationError):
            VisualizationIntent(
                control="RESTORE_VERSION", control_args=bad_args
            )

    # EXPORT defaults to svg and rejects bad/unknown formats
    assert VisualizationIntent(control="EXPORT").control_args == {
        "format": "svg"
    }
    assert VisualizationIntent(
        control="EXPORT", control_args={}
    ).control_args == {"format": "svg"}
    for fmt in ("svg", "png", "pdf", "tiff"):
        assert VisualizationIntent(
            control="EXPORT", control_args={"format": fmt}
        ).control_args == {"format": fmt}
    for bad_args in (
        {"format": "jpg"},
        {"format": "SVG"},
        {"format": "svg", "extra": 1},
        {"foo": "svg"},
        {},
    ):
        if bad_args == {}:
            continue
        with pytest.raises(ValidationError):
            VisualizationIntent(control="EXPORT", control_args=bad_args)
    with pytest.raises(ValidationError):
        VisualizationIntent(
            control="LIST_VERSIONS", control_args={"format": "svg"}
        )

    # control_args require control; control intents reject patches
    with pytest.raises(ValidationError):
        VisualizationIntent(
            operation="STYLE_UPDATE",
            patch={"style.theme": "nature"},
            control_args={"format": "svg"},
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            control="LIST_VERSIONS", patch={"style.theme": "nature"}
        )

    # confidence range/type
    for bad_confidence in (1.2, -0.1, True, "0.5", float("nan")):
        with pytest.raises(ValidationError):
            VisualizationIntent(
                needs_clarification=True,
                clarification_question="?",
                confidence=bad_confidence,
            )
    assert (
        VisualizationIntent(
            needs_clarification=True,
            clarification_question="?",
            confidence=0.0,
        ).confidence
        == 0.0
    )
    assert (
        VisualizationIntent(
            needs_clarification=True,
            clarification_question="?",
            confidence=1.0,
        ).confidence
        == 1.0
    )

    # schema version, extra fields, target ids/chart types
    with pytest.raises(ValidationError):
        VisualizationIntent(
            needs_clarification=True,
            clarification_question="?",
            schema_version="bioa.visualization_intent/v2",
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            needs_clarification=True,
            clarification_question="?",
            surprise=1,
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            needs_clarification=True,
            clarification_question="?",
            target_visualization_id="   ",
        )
    with pytest.raises(ValidationError):
        VisualizationIntent(
            needs_clarification=True,
            clarification_question="?",
            target_chart_type="neon",
        )


def test_color_style_parsing_examples():
    cases = [
        ("把上调基因改成红色。", {"style.up_color": "#D62728"}),
        ("把下调基因改成蓝色。", {"style.down_color": "#1F77B4"}),
        ("其他改成灰色。", {"style.neutral_color": "#9E9E9E"}),
        (
            "上调红色，下调蓝色，其他灰色",
            {
                "style.up_color": "#D62728",
                "style.down_color": "#1F77B4",
                "style.neutral_color": "#9E9E9E",
            },
        ),
        ("把上调基因改成 #123456", {"style.up_color": "#123456"}),
        ("把上调基因改成 #abc", {"style.up_color": "#abc"}),
        ("把上调基因改成绿色", {"style.up_color": "#2CA02C"}),
        ("把下调基因改成橙色", {"style.down_color": "#FF7F0E"}),
        ("把其他改成紫色", {"style.neutral_color": "#9467BD"}),
        ("把上调改成黄色", {"style.up_color": "#BCBD22"}),
        ("把下调改成黑色", {"style.down_color": "#000000"}),
        ("把其他改成白色", {"style.neutral_color": "#FFFFFF"}),
        ("upregulated red", {"style.up_color": "#D62728"}),
        ("downregulated blue", {"style.down_color": "#1F77B4"}),
        ("neutral grey", {"style.neutral_color": "#9E9E9E"}),
        ("not significant gray", {"style.neutral_color": "#9E9E9E"}),
    ]
    for text, expected_patch in cases:
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.operation is VisualizationOperation.STYLE_UPDATE, text
        assert intent.control is None, text
        assert intent.needs_clarification is False, text
        assert intent.patch == expected_patch, text
        assert intent.raw_user_request == text

    meta_intent = parse_visualization_intent(
        "把上调基因改成红色。",
        chart_type="volcano",
        target_visualization_id="viz-abc",
        confidence=0.75,
    )
    assert meta_intent.target_visualization_id == "viz-abc"
    assert meta_intent.confidence == 0.75
    assert meta_intent.raw_user_request == "把上调基因改成红色。"
    assert meta_intent.normalized_request


def test_style_theme_palette_relative_font_grid_parsing():
    nature = parse_visualization_intent("换个 nature 风格", chart_type="volcano")
    assert nature.operation is VisualizationOperation.STYLE_UPDATE
    assert nature.patch == {"style.theme": "nature", "style.palette": "npg"}

    lancet = parse_visualization_intent("lancet 风格", chart_type="volcano")
    assert lancet.patch == {"style.theme": "lancet", "style.palette": "lancet"}

    dark = parse_visualization_intent("换个 dark 主题", chart_type="volcano")
    assert dark.patch["style.theme"] == "dark"
    assert dark.patch["style.background"] == "dark"

    viridis = parse_visualization_intent("配色用 viridis", chart_type="volcano")
    assert viridis.patch == {"style.palette": "viridis"}

    for theme in STYLE_THEMES:
        intent = parse_visualization_intent(
            f"{theme} 风格", chart_type="volcano"
        )
        assert intent.operation is VisualizationOperation.STYLE_UPDATE, theme
        assert intent.patch.get("style.theme") == theme, theme
    for palette in STYLE_PALETTES:
        intent = parse_visualization_intent(
            f"{palette} 配色", chart_type="volcano"
        )
        assert intent.operation is VisualizationOperation.STYLE_UPDATE, palette
        assert intent.patch.get("style.palette") == palette, palette
        assert "style.theme" not in intent.patch, palette

    spec_font = _valid_spec(style={"font_size": 15})
    bigger = parse_visualization_intent(
        "字体大一点", chart_type="volcano", current_spec=spec_font
    )
    assert bigger.patch == {"style.font_size": 18}
    smaller = parse_visualization_intent(
        "字体小一点", chart_type="volcano", current_spec=spec_font
    )
    assert smaller.patch == {"style.font_size": 12}
    high = parse_visualization_intent(
        "字体大一点",
        chart_type="volcano",
        current_spec=_valid_spec(style={"font_size": 34}),
    )
    assert high.patch == {"style.font_size": 36}
    low = parse_visualization_intent(
        "字体小一点",
        chart_type="volcano",
        current_spec=_valid_spec(style={"font_size": 10}),
    )
    assert low.patch == {"style.font_size": 8}
    default_relative = parse_visualization_intent(
        "字体大一点", chart_type="volcano"
    )
    assert default_relative.patch == {"style.font_size": 18}
    font_size_word = parse_visualization_intent(
        "字号大一点", chart_type="volcano", current_spec=spec_font
    )
    assert font_size_word.patch == {"style.font_size": 18}
    absolute_font = parse_visualization_intent(
        "字体大小改成 20", chart_type="volcano"
    )
    assert absolute_font.patch == {"style.font_size": 20}

    assert parse_visualization_intent(
        "不要网格", chart_type="volcano"
    ).patch == {"style.show_grid": False}
    assert parse_visualization_intent(
        "去掉网格", chart_type="volcano"
    ).patch == {"style.show_grid": False}
    assert parse_visualization_intent(
        "显示网格", chart_type="volcano"
    ).patch == {"style.show_grid": True}
    assert parse_visualization_intent(
        "旋转标签", chart_type="volcano"
    ).patch == {"style.label_rotation": True}
    assert parse_visualization_intent(
        "不要旋转标签", chart_type="volcano"
    ).patch == {"style.label_rotation": False}

    assert parse_visualization_intent(
        "宽度改成 8", chart_type="volcano"
    ).patch == {"style.figure_width": 8}
    assert parse_visualization_intent(
        "高度设为 5.5", chart_type="volcano"
    ).patch == {"style.figure_height": 5.5}
    assert parse_visualization_intent(
        "宽一点",
        chart_type="volcano",
        current_spec=_valid_spec(style={"figure_width": 6.0}),
    ).patch == {"style.figure_width": 7}
    assert parse_visualization_intent(
        "DPI 设为 300", chart_type="volcano"
    ).patch == {"style.dpi": 300}
    assert parse_visualization_intent(
        "标签大一点",
        chart_type="volcano",
        current_spec=_valid_spec(style={"label_size": 3.0}),
    ).patch == {"style.label_size": 4}
    assert parse_visualization_intent(
        "透明背景", chart_type="volcano"
    ).patch == {"style.background": "transparent"}
    assert parse_visualization_intent(
        "字体改成 serif", chart_type="volcano"
    ).patch == {"style.font_family": "serif"}
    assert parse_visualization_intent(
        "标题改成差异表达分析", chart_type="volcano"
    ).patch == {"style.title": "差异表达分析"}

    unknown_theme = parse_visualization_intent(
        "换个 neon 风格", chart_type="volcano"
    )
    assert unknown_theme.needs_clarification is True
    assert unknown_theme.operation is None
    assert unknown_theme.control is None
    assert unknown_theme.patch == {}
    assert unknown_theme.clarification_question


def test_reference_line_vs_display_filter_vs_recalc():
    ref_padj = parse_visualization_intent(
        "把阈值线改到 0.01", chart_type="volcano"
    )
    assert ref_padj.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert ref_padj.patch == {
        "annotations.reference_lines.padj_threshold": 0.01
    }
    assert ref_padj.needs_clarification is False

    ref_logfc = parse_visualization_intent(
        "参考线 logFC 设成 2", chart_type="volcano"
    )
    assert ref_logfc.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert ref_logfc.patch == {
        "annotations.reference_lines.logfc_threshold": 2.0
    }

    for text in (
        "只显示 padj < 0.01 的点",
        "过滤掉 padj>0.01 的点",
    ):
        filtered = parse_visualization_intent(text, chart_type="volcano")
        assert filtered.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert filtered.patch == {
            "filters.display_only.max_padj": 0.01
        }, text

    filter_logfc = parse_visualization_intent(
        "只显示 |logFC| > 2 的点", chart_type="volcano"
    )
    assert filter_logfc.operation is VisualizationOperation.DISPLAY_FILTER
    assert filter_logfc.patch == {
        "filters.display_only.min_abs_logfc": 2.0
    }

    for text in (
        "用 FDR 0.01 重新计算差异分析",
        "把显著性阈值改为0.01并重新计算",
    ):
        recalc = parse_visualization_intent(text, chart_type="volcano")
        assert recalc.operation is VisualizationOperation.ANALYSIS_UPDATE, text
        assert recalc.patch == {}, text
        assert recalc.needs_clarification is False, text

    bare = parse_visualization_intent(
        "把显著性阈值改为 0.01", chart_type="volcano"
    )
    assert bare.needs_clarification is True
    assert bare.operation is None
    assert bare.control is None
    assert bare.patch == {}
    assert bare.clarification_question
    for cue in ("参考线", "过滤", "重新计算"):
        assert cue in bare.clarification_question

    # both padj and logfc in the same operation category
    both_ref = parse_visualization_intent(
        "把参考线 padj 改成 0.01，logFC 阈值改成 2", chart_type="volcano"
    )
    assert both_ref.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert both_ref.patch == {
        "annotations.reference_lines.padj_threshold": 0.01,
        "annotations.reference_lines.logfc_threshold": 2.0,
    }
    mixed_ref = parse_visualization_intent(
        "把阈值线改到 0.01，logFC 设成 2", chart_type="volcano"
    )
    assert mixed_ref.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert mixed_ref.patch == {
        "annotations.reference_lines.padj_threshold": 0.01,
        "annotations.reference_lines.logfc_threshold": 2.0,
    }
    both_filter = parse_visualization_intent(
        "只显示 padj < 0.05 且 |logFC| > 1 的点", chart_type="volcano"
    )
    assert both_filter.operation is VisualizationOperation.DISPLAY_FILTER
    assert both_filter.patch == {
        "filters.display_only.max_padj": 0.05,
        "filters.display_only.min_abs_logfc": 1.0,
    }
    reversed_both_filter = parse_visualization_intent(
        "只显示 |logFC| > 2 且 padj < 0.01 的点", chart_type="volcano"
    )
    assert reversed_both_filter.operation is VisualizationOperation.DISPLAY_FILTER
    assert reversed_both_filter.patch == {
        "filters.display_only.max_padj": 0.01,
        "filters.display_only.min_abs_logfc": 2.0,
    }

    # conflicting reference-line and filter cues -> clarification
    conflict = parse_visualization_intent(
        "把参考线改到 0.01 并且只显示 padj < 0.05 的点",
        chart_type="volcano",
    )
    assert conflict.needs_clarification is True
    assert conflict.operation is None
    assert conflict.control is None
    assert conflict.patch == {}
    assert conflict.clarification_question
    for cue in ("参考线", "过滤", "重新计算"):
        assert cue in conflict.clarification_question

    recalc_wins = parse_visualization_intent(
        "把阈值参考线改到 0.01 并重新计算", chart_type="volcano"
    )
    assert recalc_wins.operation is VisualizationOperation.ANALYSIS_UPDATE
    assert recalc_wins.patch == {}

    percent = parse_visualization_intent(
        "只看 padj < 1% 的点", chart_type="volcano"
    )
    assert percent.operation is VisualizationOperation.DISPLAY_FILTER
    assert percent.patch == {"filters.display_only.max_padj": 0.01}

    log2 = parse_visualization_intent(
        "只显示 log2FC > 1.5 的点", chart_type="volcano"
    )
    assert log2.operation is VisualizationOperation.DISPLAY_FILTER
    assert log2.patch == {"filters.display_only.min_abs_logfc": 1.5}

    bare_padj = parse_visualization_intent("padj < 0.05", chart_type="volcano")
    assert bare_padj.needs_clarification is True
    assert bare_padj.operation is None
    assert bare_padj.patch == {}


def test_highlight_and_top_n_annotation_parsing():
    highlight = parse_visualization_intent(
        "只标记 TP53、EGFR 和 MYC", chart_type="volcano"
    )
    assert highlight.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert highlight.patch == {
        "annotations.highlight_genes": ["TP53", "EGFR", "MYC"]
    }

    for text in ("取消标注", "清除高亮"):
        cleared = parse_visualization_intent(text, chart_type="volcano")
        assert cleared.operation is VisualizationOperation.ANNOTATION_UPDATE
        assert cleared.patch == {"annotations.highlight_genes": []}

    top_up = parse_visualization_intent(
        "标注 top 10 上调基因", chart_type="volcano"
    )
    assert top_up.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert top_up.patch == {"annotations.top_n_up": 10}
    top_down = parse_visualization_intent(
        "标注 top 5 下调基因", chart_type="volcano"
    )
    assert top_down.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert top_down.patch == {"annotations.top_n_down": 5}
    top_up_en = parse_visualization_intent(
        "label top 3 up genes", chart_type="volcano"
    )
    assert top_up_en.patch == {"annotations.top_n_up": 3}

    current = _valid_spec(annotations={"highlight_genes": ["TP53"]})
    additive = parse_visualization_intent(
        "同时标记 BRCA1", chart_type="volcano", current_spec=current
    )
    assert additive.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert additive.patch == {
        "annotations.highlight_genes": ["TP53", "BRCA1"]
    }
    assert current.annotations == {"highlight_genes": ["TP53"]}
    replace = parse_visualization_intent(
        "只标记 EGFR", chart_type="volcano", current_spec=current
    )
    assert replace.patch == {"annotations.highlight_genes": ["EGFR"]}
    additive_no_spec = parse_visualization_intent(
        "同时标记 BRCA1", chart_type="volcano"
    )
    assert additive_no_spec.patch == {
        "annotations.highlight_genes": ["BRCA1"]
    }
    clear_with_spec = parse_visualization_intent(
        "清除高亮", chart_type="volcano", current_spec=current
    )
    assert clear_with_spec.patch == {"annotations.highlight_genes": []}

    combined = parse_visualization_intent(
        "只标记 TP53，并标注 top 5 上调基因", chart_type="volcano"
    )
    assert combined.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert combined.patch == {
        "annotations.highlight_genes": ["TP53"],
        "annotations.top_n_up": 5,
    }

    mixed = parse_visualization_intent(
        "把上调基因改成红色并只标记 TP53", chart_type="volcano"
    )
    assert mixed.needs_clarification is True
    assert mixed.operation is None
    assert mixed.control is None
    assert mixed.patch == {}
    assert mixed.clarification_question


def test_control_intents_and_analysis_boundaries():
    history = parse_visualization_intent("查看图表历史", chart_type="volcano")
    assert history.control is VisualizationControl.LIST_VERSIONS
    assert history.operation is None
    assert history.patch == {}
    assert history.control_args == {}
    assert (
        parse_visualization_intent(
            "列出历史版本", chart_type="volcano"
        ).control
        is VisualizationControl.LIST_VERSIONS
    )

    for text in ("恢复到上一版", "撤销上一步"):
        restore = parse_visualization_intent(text, chart_type="volcano")
        assert restore.control is VisualizationControl.RESTORE_VERSION, text
        assert restore.operation is None
        assert restore.patch == {}
        assert restore.control_args == {"previous": True}

    by_number = parse_visualization_intent(
        "恢复到第2版", chart_type="volcano"
    )
    assert by_number.control is VisualizationControl.RESTORE_VERSION
    assert by_number.control_args == {"version_number": 2}

    by_id = parse_visualization_intent(
        "恢复到 vviz-abc123", chart_type="volcano"
    )
    assert by_id.control is VisualizationControl.RESTORE_VERSION
    assert by_id.control_args == {"version_id": "vviz-abc123"}

    export_default = parse_visualization_intent(
        "导出当前图表", chart_type="volcano"
    )
    assert export_default.control is VisualizationControl.EXPORT
    assert export_default.operation is None
    assert export_default.patch == {}
    assert export_default.control_args == {"format": "svg"}

    export_png = parse_visualization_intent(
        "导出当前图表为PNG", chart_type="volcano"
    )
    assert export_png.control is VisualizationControl.EXPORT
    assert export_png.control_args == {"format": "png"}
    export_pdf_en = parse_visualization_intent(
        "export chart as PDF", chart_type="volcano"
    )
    assert export_pdf_en.control is VisualizationControl.EXPORT
    assert export_pdf_en.control_args == {"format": "pdf"}

    create_volcano = parse_visualization_intent(
        "画火山图", chart_type="volcano"
    )
    assert create_volcano.control is VisualizationControl.CREATE_VISUALIZATION
    assert create_volcano.operation is None
    assert create_volcano.target_chart_type == "volcano"
    assert create_volcano.patch == {}

    create_dotplot = parse_visualization_intent(
        "画富集点图", chart_type="volcano"
    )
    assert (
        create_dotplot.control is VisualizationControl.CREATE_VISUALIZATION
    )
    assert create_dotplot.target_chart_type == "enrichment_dotplot"
    create_pca = parse_visualization_intent(
        "画 PCA 图", chart_type="volcano"
    )
    assert create_pca.control is VisualizationControl.CREATE_VISUALIZATION
    assert create_pca.target_chart_type == "pca"

    for text in ("做富集分析", "运行GSEA分析"):
        new_analysis = parse_visualization_intent(text, chart_type="volcano")
        assert new_analysis.operation is VisualizationOperation.NEW_ANALYSIS, text
        assert new_analysis.control is None, text
        assert new_analysis.patch == {}, text
        assert new_analysis.needs_clarification is False, text

    for text in (
        "换用 limma 重新分析",
        "改用 edger 重新跑",
        "换 contrast 重新分析",
    ):
        update = parse_visualization_intent(text, chart_type="volcano")
        assert update.operation is VisualizationOperation.ANALYSIS_UPDATE, text
        assert update.control is None, text
        assert update.patch == {}, text
        assert update.needs_clarification is False, text

    chart_change = parse_visualization_intent(
        "把火山图改成 PCA", chart_type="volcano"
    )
    assert chart_change.operation is VisualizationOperation.CHART_TYPE_CHANGE
    assert chart_change.control is None
    assert chart_change.target_chart_type == "pca"
    assert chart_change.patch == {}
    assert chart_change.needs_clarification is False
    assert (
        is_executable_operation(chart_change.operation, chart_type="volcano")
        is False
    )
    validated = validate_intent(chart_change, chart_type="volcano")
    assert validated.operation is VisualizationOperation.CHART_TYPE_CHANGE
    assert validated.target_chart_type == "pca"
    with pytest.raises(VisualizationPatchError):
        validate_intent(chart_change, chart_type="pca")

    same_target = parse_visualization_intent(
        "把火山图改成火山图", chart_type="volcano"
    )
    assert same_target.needs_clarification is True
    assert same_target.operation is None
    assert same_target.control is None
    assert same_target.patch == {}

    empty = parse_visualization_intent("   ", chart_type="volcano")
    assert empty.needs_clarification is True
    assert empty.operation is None
    assert empty.control is None
    assert empty.patch == {}
    assert empty.clarification_question


def test_parse_validates_against_chart_allowlist_and_apply_intent_sequence():
    valid = parse_visualization_intent(
        "把阈值线改到 0.01", chart_type="volcano"
    )
    assert valid.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert valid.patch == {
        "annotations.reference_lines.padj_threshold": 0.01
    }
    for text in (
        "把阈值线改到 0.01",
        "只显示 padj < 0.01 的点",
        "只标记 TP53",
    ):
        with pytest.raises(VisualizationPatchError):
            parse_visualization_intent(text, chart_type="pca")

    pca_spec = _valid_spec(chart_type="pca")
    pca_style = parse_visualization_intent(
        "把上调基因改成红色", chart_type="pca", current_spec=pca_spec
    )
    pca_applied = apply_intent(pca_spec, pca_style)
    assert pca_applied.chart_type == "pca"
    assert pca_applied.style.up_color == "#D62728"
    assert pca_spec.style.up_color is None

    base = _valid_spec()
    base_dump = base.model_dump(mode="json")
    style_intent = parse_visualization_intent(
        "把上调基因改成红色", chart_type=base.chart_type, current_spec=base
    )
    assert style_intent.operation is VisualizationOperation.STYLE_UPDATE
    assert style_intent.patch == {"style.up_color": "#D62728"}
    step1 = apply_intent(base, style_intent)
    assert isinstance(step1, VisualizationSpec)
    assert step1 is not base
    assert step1.style.up_color == "#D62728"
    assert base.model_dump(mode="json") == base_dump

    step1_dump = step1.model_dump(mode="json")
    ref_intent = parse_visualization_intent(
        "把阈值线改到 0.01",
        chart_type=base.chart_type,
        current_spec=step1,
    )
    assert ref_intent.operation is VisualizationOperation.ANNOTATION_UPDATE
    step2 = apply_intent(step1, ref_intent)
    assert step2.annotations["reference_lines"]["padj_threshold"] == 0.01
    assert step2.filters.display_only == {}
    assert step2.style.up_color == "#D62728"
    assert step1.model_dump(mode="json") == step1_dump

    step2_dump = step2.model_dump(mode="json")
    filter_intent = parse_visualization_intent(
        "只显示 padj < 0.01 的点",
        chart_type=base.chart_type,
        current_spec=step2,
    )
    assert filter_intent.operation is VisualizationOperation.DISPLAY_FILTER
    step3 = apply_intent(step2, filter_intent)
    assert step3.filters.display_only == {"max_padj": 0.01}
    assert step3.annotations["reference_lines"]["padj_threshold"] == 0.01
    assert step3.style.up_color == "#D62728"
    assert step2.model_dump(mode="json") == step2_dump
    assert base.model_dump(mode="json") == base_dump

    step3_dump = step3.model_dump(mode="json")
    logfc_filter = parse_visualization_intent(
        "只显示 |logFC| > 2 的点",
        chart_type=base.chart_type,
        current_spec=step3,
    )
    step4 = apply_intent(step3, logfc_filter)
    assert step4.filters.display_only == {
        "max_padj": 0.01,
        "min_abs_logfc": 2.0,
    }
    assert step4.annotations["reference_lines"]["padj_threshold"] == 0.01
    assert step3.model_dump(mode="json") == step3_dump

    for text in (
        "重新计算差异分析",
        "帮我把图弄好看点",
        "把显著性阈值改为 0.01",
        "导出当前图表",
        "把火山图改成 PCA",
        "做富集分析",
    ):
        non_executable = parse_visualization_intent(
            text, chart_type="volcano", current_spec=base
        )
        with pytest.raises(VisualizationPatchError):
            apply_intent(base, non_executable)
        assert base.model_dump(mode="json") == base_dump

    with pytest.raises(VisualizationPatchError):
        validate_intent(style_intent)
    with pytest.raises(VisualizationPatchError):
        validate_intent(valid, chart_type=None)

    raw_intent = VisualizationIntent(
        operation="ANNOTATION_UPDATE",
        patch={
            "annotations.highlight_genes": [" TP53 ", "EGFR", "TP53"]
        },
    )
    normalized = validate_intent(raw_intent, chart_type="volcano")
    assert normalized is not raw_intent
    assert normalized.patch == {
        "annotations.highlight_genes": ["TP53", "EGFR"]
    }
    assert raw_intent.patch["annotations.highlight_genes"] == [
        " TP53 ",
        "EGFR",
        "TP53",
    ]


# --- Task 4: parse -> validate_intent -> apply_intent integration & boundaries ---


def test_parse_validate_apply_highlight_intent_full_chain():
    base = _valid_spec(
        filters={"display_only": {"max_padj": 0.05}},
        annotations={
            "reference_lines": {"padj_threshold": 0.01, "logfc_threshold": 1.0},
            "highlight_genes": ["TP53"],
            "top_n_down": 2,
        },
        style={"theme": "classic", "up_color": "#000000"},
    )
    base_dump = base.model_dump(mode="json")

    highlight = parse_visualization_intent(
        "只标记 TP53、EGFR 和 MYC", chart_type=base.chart_type, current_spec=base
    )
    assert highlight.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert highlight.patch == {
        "annotations.highlight_genes": ["TP53", "EGFR", "MYC"]
    }
    assert (
        validate_intent(highlight, chart_type=base.chart_type).patch
        == highlight.patch
    )
    applied = apply_intent(base, highlight)
    assert isinstance(applied, VisualizationSpec)
    assert applied is not base
    assert applied.annotations["highlight_genes"] == ["TP53", "EGFR", "MYC"]
    assert applied.annotations["top_n_down"] == 2
    assert applied.annotations["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.0,
    }
    assert applied.filters == base.filters
    assert applied.style == base.style
    assert applied.visualization_id == base.visualization_id
    assert applied.analysis_result_id == base.analysis_result_id
    assert applied.chart_type == base.chart_type
    assert applied.data_ref == base.data_ref
    assert applied.created_at == base.created_at
    assert base.model_dump(mode="json") == base_dump

    applied_dump = applied.model_dump(mode="json")
    additive = parse_visualization_intent(
        "同时标记 BRCA1", chart_type=base.chart_type, current_spec=applied
    )
    assert additive.patch == {
        "annotations.highlight_genes": ["TP53", "EGFR", "MYC", "BRCA1"]
    }
    additive_spec = apply_intent(applied, additive)
    assert additive_spec.annotations["highlight_genes"] == [
        "TP53",
        "EGFR",
        "MYC",
        "BRCA1",
    ]
    assert additive_spec.annotations["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.0,
    }
    assert applied.model_dump(mode="json") == applied_dump

    combined = parse_visualization_intent(
        "只标记 TP53，并标注 top 5 上调基因",
        chart_type=base.chart_type,
        current_spec=additive_spec,
    )
    combined_spec = apply_intent(additive_spec, combined)
    assert combined_spec.annotations["highlight_genes"] == ["TP53"]
    assert combined_spec.annotations["top_n_up"] == 5
    assert combined_spec.annotations["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.0,
    }
    assert combined_spec.filters == base.filters
    assert combined_spec.style == base.style

    cleared = parse_visualization_intent(
        "清除高亮", chart_type=base.chart_type, current_spec=combined_spec
    )
    cleared_spec = apply_intent(combined_spec, cleared)
    assert cleared_spec.annotations["highlight_genes"] == []
    assert cleared_spec.annotations["reference_lines"] == {
        "padj_threshold": 0.01,
        "logfc_threshold": 1.0,
    }
    assert cleared_spec.filters == base.filters
    assert base.model_dump(mode="json") == base_dump


def test_clarification_and_mixed_intents_produce_no_patch_and_cannot_apply():
    base = _valid_spec()
    base_dump = base.model_dump(mode="json")
    ambiguous_requests = [
        "把显著性阈值改为 0.01",
        "把参考线改到 0.01 并且只显示 padj < 0.05 的点",
        "把上调基因改成红色并只标记 TP53",
        "换个 neon 风格",
        "帮我把图弄好看点",
        "   ",
    ]
    for text in ambiguous_requests:
        intent = parse_visualization_intent(
            text, chart_type=base.chart_type, current_spec=base
        )
        assert intent.needs_clarification is True, text
        assert intent.operation is None, text
        assert intent.control is None, text
        assert intent.patch == {}, text
        assert intent.clarification_question, text
        validated = validate_intent(intent, chart_type=base.chart_type)
        assert validated.needs_clarification is True, text
        assert validated.patch == {}, text
        with pytest.raises(VisualizationPatchError):
            apply_intent(base, intent)
        assert base.model_dump(mode="json") == base_dump

    odd_clarification = VisualizationIntent(
        operation="STYLE_UPDATE",
        needs_clarification=True,
        clarification_question="?",
    )
    assert validate_intent(
        odd_clarification, chart_type="volcano"
    ).operation is VisualizationOperation.STYLE_UPDATE
    with pytest.raises(VisualizationPatchError):
        apply_intent(base, odd_clarification)
    assert base.model_dump(mode="json") == base_dump

    for control in (
        VisualizationIntent(control="LIST_VERSIONS"),
        VisualizationIntent(control="EXPORT"),
        VisualizationIntent(
            control="RESTORE_VERSION", control_args={"previous": True}
        ),
        VisualizationIntent(
            control="CREATE_VISUALIZATION", target_chart_type="volcano"
        ),
        VisualizationIntent(operation="ANALYSIS_UPDATE"),
        VisualizationIntent(operation="NEW_ANALYSIS"),
        VisualizationIntent(
            operation="CHART_TYPE_CHANGE", target_chart_type="pca"
        ),
    ):
        with pytest.raises(VisualizationPatchError):
            apply_intent(base, control)
        assert base.model_dump(mode="json") == base_dump


@pytest.mark.parametrize(
    "intent",
    [
        VisualizationIntent(
            operation="STYLE_UPDATE",
            patch={"analysis_result_id": "res-2"},
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE",
            patch={"data_ref.artifact_id": "art-2"},
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE", patch={"chart_type": "pca"}
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE", patch={"parameters.method": "welch"}
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE", patch={"style.unknown": 1}
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE", patch={"style.highlight_genes": ["TP53"]}
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE", patch={"style.font_size": 201}
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE", patch={"style.up_color": "notacolor"}
        ),
        VisualizationIntent(
            operation="STYLE_UPDATE",
            patch={"style.theme": "dark", "filters.display_only.max_padj": 0.05},
        ),
        VisualizationIntent(
            operation="DISPLAY_FILTER",
            patch={"filters.display_only.max_padj": 1.5},
        ),
        VisualizationIntent(
            operation="DISPLAY_FILTER",
            patch={"filters.display_only.min_abs_logfc": -0.1},
        ),
        VisualizationIntent(
            operation="DISPLAY_FILTER",
            patch={"annotations.highlight_genes": ["TP53"]},
        ),
        VisualizationIntent(
            operation="ANNOTATION_UPDATE",
            patch={"annotations.reference_lines.padj_threshold": 2.0},
        ),
        VisualizationIntent(
            operation="ANNOTATION_UPDATE",
            patch={"annotations.reference_lines.logfc_threshold": -1},
        ),
        VisualizationIntent(
            operation="ANNOTATION_UPDATE", patch={"style.theme": "dark"}
        ),
        VisualizationIntent(
            operation="PLOT_TRANSFORM",
            patch={"transforms.filter": {"min": 1}},
        ),
    ],
)
def test_apply_intent_rejects_forbidden_out_of_range_and_operation_mismatch(
    intent,
):
    base = _valid_spec(
        filters={"display_only": {"max_padj": 0.05}},
        annotations={
            "reference_lines": {"padj_threshold": 0.01},
            "highlight_genes": ["TP53"],
        },
    )
    base_dump = base.model_dump(mode="json")
    with pytest.raises(VisualizationPatchError):
        validate_intent(intent, chart_type=base.chart_type)
    with pytest.raises(VisualizationPatchError):
        apply_intent(base, intent)
    assert base.model_dump(mode="json") == base_dump


def test_apply_intent_rejects_bad_input_types_without_mutation():
    base = _valid_spec()
    base_dump = base.model_dump(mode="json")
    style_intent = VisualizationIntent(
        operation="STYLE_UPDATE", patch={"style.theme": "dark"}
    )
    for bad_spec in (base.model_dump(mode="json"), None, "spec"):
        with pytest.raises(VisualizationPatchError):
            apply_intent(bad_spec, style_intent)  # type: ignore[arg-type]
    for bad_intent in (
        style_intent.model_dump(mode="json"),
        None,
        {"operation": "STYLE_UPDATE", "patch": {"style.theme": "dark"}},
    ):
        with pytest.raises(VisualizationPatchError):
            apply_intent(base, bad_intent)  # type: ignore[arg-type]
    with pytest.raises(VisualizationPatchError):
        validate_intent(base, chart_type="volcano")  # type: ignore[arg-type]
    with pytest.raises(VisualizationPatchError):
        validate_intent(style_intent, chart_type="not-a-chart")
    with pytest.raises(VisualizationPatchError):
        validate_intent(style_intent, chart_type=None)
    assert base.model_dump(mode="json") == base_dump


def test_wp0_style_spec_and_model_copy_annotations_remain_compatible():
    wp0_payload = {
        "schema_version": "bioa.visualization_spec/v1",
        "visualization_id": "viz-001",
        "analysis_result_id": "res-123",
        "chart_type": "volcano",
        "data_ref": {"artifact_id": "art-de", "content_hash": "sha256:deadbeef"},
        "encoding": {"x": "logFC", "y": "-log10(padj)", "label": "gene"},
        "filters": {"display_only": {"min_abs_logfc": 0.5, "max_padj": 0.05}},
        "transforms": [],
        "style": {"theme": "nature", "palette": "npg", "font_size": 14},
        "annotations": {
            "top_n_up": 10,
            "top_n_down": 10,
            "highlight_genes": ["TP53"],
        },
        "renderer": {"preferred": "ggplot2", "interactive": False},
    }
    wp0_snapshot = copy.deepcopy(wp0_payload)
    spec = validate_visualization_spec(wp0_payload)
    assert wp0_payload == wp0_snapshot

    # WP2-A persists specs as JSON and restores them from spec_json.
    restored = VisualizationSpec.model_validate(spec.model_dump(mode="json"))
    assert restored.visualization_id == "viz-001"
    assert restored.analysis_result_id == "res-123"
    assert restored.data_ref.content_hash == "sha256:deadbeef"
    assert restored.encoding == {
        "x": "logFC",
        "y": "-log10(padj)",
        "label": "gene",
    }
    assert restored.renderer.preferred == "ggplot2"

    color_intent = parse_visualization_intent(
        "把上调基因改成红色", chart_type=restored.chart_type, current_spec=restored
    )
    recolored = apply_intent(restored, color_intent)
    assert recolored.style.up_color == "#D62728"
    assert recolored.style.theme == "nature"
    assert recolored.style.palette == "npg"
    assert recolored.style.font_size == 14
    assert recolored.annotations == restored.annotations
    assert recolored.filters == restored.filters
    assert recolored.encoding == restored.encoding
    assert recolored.transforms == restored.transforms
    assert recolored.renderer == restored.renderer
    assert recolored.schema_version == "bioa.visualization_spec/v1"
    assert recolored.visualization_id == restored.visualization_id
    assert recolored.analysis_result_id == restored.analysis_result_id
    assert recolored.chart_type == restored.chart_type
    assert recolored.data_ref == restored.data_ref
    assert recolored.created_at == restored.created_at
    assert restored.model_dump(mode="json") == spec.model_dump(mode="json")

    copied = restored.model_copy(
        update={
            "annotations": {
                "top_n_up": 5,
                "reference_lines": {"padj_threshold": 0.01},
                "highlight_genes": ["EGFR"],
            }
        }
    )
    assert spec_issues(copied) == []
    assert validate_visualization_spec(copied) is copied
    assert restored.annotations["highlight_genes"] == ["TP53"]
    assert "reference_lines" not in restored.annotations
    assert copied.annotations["reference_lines"] == {"padj_threshold": 0.01}

    filter_intent = parse_visualization_intent(
        "只显示 padj < 0.01 的点",
        chart_type=copied.chart_type,
        current_spec=copied,
    )
    filtered = apply_intent(copied, filter_intent)
    assert filtered.filters.display_only == {
        "min_abs_logfc": 0.5,
        "max_padj": 0.01,
    }
    assert filtered.annotations == copied.annotations
    assert filtered.annotations["reference_lines"] == {"padj_threshold": 0.01}
    assert filtered.style == copied.style
    assert filtered.encoding == copied.encoding
    assert restored.annotations["highlight_genes"] == ["TP53"]

    ref_intent = parse_visualization_intent(
        "把阈值线改到 0.02",
        chart_type=filtered.chart_type,
        current_spec=filtered,
    )
    ref_applied = apply_intent(filtered, ref_intent)
    assert ref_applied.annotations["reference_lines"]["padj_threshold"] == 0.02
    assert ref_applied.filters.display_only == {
        "min_abs_logfc": 0.5,
        "max_padj": 0.01,
    }


# --- Final review fix-wave regression tests ---


def test_threshold_from_to_phrases_pick_new_value():
    cases = [
        (
            "把阈值线从 0.05 改成 0.01",
            VisualizationOperation.ANNOTATION_UPDATE,
            {"annotations.reference_lines.padj_threshold": 0.01},
        ),
        (
            "只显示 padj 从 0.05 改为 0.01 的点",
            VisualizationOperation.DISPLAY_FILTER,
            {"filters.display_only.max_padj": 0.01},
        ),
        (
            "参考线 logFC 从 2 改成 1.5",
            VisualizationOperation.ANNOTATION_UPDATE,
            {"annotations.reference_lines.logfc_threshold": 1.5},
        ),
        (
            "只显示 |logFC| 从 2 调到 1.5 的点",
            VisualizationOperation.DISPLAY_FILTER,
            {"filters.display_only.min_abs_logfc": 1.5},
        ),
    ]
    for text, operation, patch in cases:
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.operation is operation, text
        assert intent.needs_clarification is False, text
        assert intent.patch == patch, text


def test_title_payload_does_not_trigger_style_detection():
    cases = {
        "把标题改成 Cell": "Cell",
        "把标题改成 Nature": "Nature",
        "把标题改成 Dark": "Dark",
        "标题改成 Minimal": "Minimal",
    }
    for text, title in cases.items():
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.operation is VisualizationOperation.STYLE_UPDATE, text
        assert intent.patch == {"style.title": title}, text

    assert parse_visualization_intent(
        "换个 nature 风格", chart_type="volcano"
    ).patch == {"style.theme": "nature", "style.palette": "npg"}
    for text in ("cell 风格", "cell 主题"):
        assert parse_visualization_intent(text, chart_type="volcano").patch == {
            "style.theme": "cell"
        }, text
    assert parse_visualization_intent(
        "深色背景", chart_type="volcano"
    ).patch == {"style.theme": "dark", "style.background": "dark"}
    assert parse_visualization_intent(
        "viridis 配色", chart_type="volcano"
    ).patch == {"style.palette": "viridis"}
    assert parse_visualization_intent(
        "lancet 风格", chart_type="volcano"
    ).patch == {"style.theme": "lancet", "style.palette": "lancet"}


def test_control_selectors_require_restore_verb_and_do_not_preempt_list_export():
    list_versions = parse_visualization_intent(
        "查看版本 2", chart_type="volcano"
    )
    assert list_versions.control is VisualizationControl.LIST_VERSIONS
    assert list_versions.operation is None
    assert list_versions.control_args == {}

    exported = parse_visualization_intent("导出 v2 图表", chart_type="volcano")
    assert exported.control is VisualizationControl.EXPORT
    assert exported.operation is None
    assert exported.control_args == {"format": "svg"}

    for text in ("查看第2版", "版本 2"):
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.control is not VisualizationControl.RESTORE_VERSION, text
        assert intent.patch == {}, text
        assert "version_number" not in intent.control_args, text
        assert intent.control in (None, VisualizationControl.LIST_VERSIONS), text

    for text in ("撤销", "恢复到上一个版本", "上一个版本", "上一版"):
        restore = parse_visualization_intent(text, chart_type="volcano")
        assert restore.control is VisualizationControl.RESTORE_VERSION, text
        assert restore.control_args == {"previous": True}, text
        assert restore.patch == {}, text


def test_grid_and_rotation_negations_handle_both_word_orders():
    for text in (
        "不显示网格",
        "取消网格",
        "不要网格",
        "网格不显示",
        "网格不要显示",
        "no grid",
        "remove grid",
    ):
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.operation is VisualizationOperation.STYLE_UPDATE, text
        assert intent.patch.get("style.show_grid") is False, text

    for text in (
        "标签不旋转",
        "标签不要旋转",
        "不要旋转标签",
        "不旋转",
        "no rotation",
        "horizontal labels",
    ):
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.operation is VisualizationOperation.STYLE_UPDATE, text
        assert intent.patch.get("style.label_rotation") is False, text

    for text in ("显示网格", "旋转标签", "label_rotation true"):
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.operation is VisualizationOperation.STYLE_UPDATE, text
        if "网格" in text:
            assert intent.patch.get("style.show_grid") is True, text
        else:
            assert intent.patch.get("style.label_rotation") is True, text


def test_reference_lines_reject_non_finite_and_huge_int():
    for bad in (float("inf"), float("-inf"), float("nan"), 10**400, -(10**400)):
        with pytest.raises(ValidationError):
            ReferenceLines(padj_threshold=bad)
        with pytest.raises(ValidationError):
            ReferenceLines(logfc_threshold=bad)
        with pytest.raises(ValidationError):
            VisualizationAnnotations.model_validate(
                {"reference_lines": {"padj_threshold": bad}}
            )


def test_validate_intent_and_parse_metadata_errors_raise_patch_error():
    intent = VisualizationIntent(
        operation="STYLE_UPDATE",
        patch={"style.title": "ok"},
        confidence=0.5,
        target_visualization_id="viz-1",
    )
    for bad in (
        intent.model_copy(update={"confidence": 1.5}),
        intent.model_copy(update={"confidence": float("nan")}),
        intent.model_copy(update={"target_visualization_id": "   "}),
        intent.model_copy(
            update={"needs_clarification": True, "clarification_question": None}
        ),
    ):
        with pytest.raises(VisualizationPatchError):
            validate_intent(bad, chart_type="volcano")
        with pytest.raises(VisualizationPatchError):
            apply_intent(_valid_spec(), bad)

    for kwargs in (
        {"confidence": 1.5},
        {"confidence": float("nan")},
        {"target_visualization_id": "   "},
    ):
        with pytest.raises(VisualizationPatchError):
            parse_visualization_intent(
                "把标题改成测试", chart_type="volcano", **kwargs
            )


def test_spec_issues_rejects_bool_and_non_finite_display_only():
    for key in ("max_padj", "min_abs_logfc"):
        for bad in (
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            10**400,
        ):
            spec = _valid_spec(filters={"display_only": {key: bad}})
            assert spec_issues(spec), (key, bad)
            with pytest.raises(VisualizationSpecError):
                validate_visualization_spec(spec)
    assert (
        spec_issues(
            _valid_spec(
                filters={"display_only": {"max_padj": 0.05, "min_abs_logfc": 1}}
            )
        )
        == []
    )


def test_cancel_highlight_scientific_notation_and_shared_threshold_value():
    cleared = parse_visualization_intent("取消 highlight", chart_type="volcano")
    assert cleared.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert cleared.patch == {"annotations.highlight_genes": []}

    for text, value in (
        ("只显示 padj < 1e-5 的点", 1e-5),
        ("只显示 padj < 2.5e-3 的点", 2.5e-3),
    ):
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.patch == {"filters.display_only.max_padj": value}, text

    for text in (
        "把 padj 和 logFC 阈值都改成 0.05",
        "把参考线 padj 和 logFC 阈值都改成 0.05",
        "只显示 padj 和 logFC 阈值都改成 0.05 的点",
    ):
        shared = parse_visualization_intent(text, chart_type="volcano")
        assert shared.needs_clarification is True, text
        assert shared.operation is None, text
        assert shared.control is None, text
        assert shared.patch == {}, text
        assert shared.clarification_question, text

    separate = parse_visualization_intent(
        "把参考线 padj 改成 0.01，logFC 阈值改成 2", chart_type="volcano"
    )
    assert separate.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert separate.patch == {
        "annotations.reference_lines.padj_threshold": 0.01,
        "annotations.reference_lines.logfc_threshold": 2.0,
    }


# --- WP2-C2 Task 1: PCA spec/allowlist/intent extensions ---


def test_pca_annotations_and_filters_spec_validation():
    valid = _valid_spec(
        chart_type="pca",
        annotations={"highlight_samples": [" S1 ", "S2", "S1"], "show_labels": False},
        filters={"display_only": {"groups": ["Cancer", "Benign"]}},
    )
    assert spec_issues(valid) == []
    assert validate_visualization_spec(valid) is valid
    assert validate_visualization_spec(
        _valid_spec_payload(
            chart_type="pca",
            annotations={
                "highlight_samples": ["S1", "S2"],
                "show_labels": False,
            },
            filters={"display_only": {"groups": ["Cancer", "Benign"]}},
        )
    )

    annotations = VisualizationAnnotations.model_validate(
        {"highlight_samples": [" S1 ", "S2", "S1"], "show_labels": False}
    )
    assert annotations.highlight_samples == ["S1", "S2"]
    assert annotations.show_labels is False
    assert (
        VisualizationAnnotations.model_validate(
            {"highlight_samples": []}
        ).highlight_samples
        == []
    )
    assert VisualizationAnnotations.model_validate({}).show_labels is None
    assert (
        VisualizationAnnotations.model_validate(
            {"show_labels": True}
        ).show_labels
        is True
    )

    for bad_annotations in (
        {"highlight_samples": [""]},
        {"highlight_samples": ["S1", "   "]},
        {"highlight_samples": ["S1", 1]},
        {"highlight_samples": "S1"},
        {"show_labels": "false"},
        {"show_labels": "true"},
        {"show_labels": 1},
    ):
        with pytest.raises(ValidationError):
            VisualizationAnnotations.model_validate(bad_annotations)
        bad = _valid_spec(chart_type="pca", annotations=bad_annotations)
        assert spec_issues(bad), bad_annotations
        with pytest.raises(VisualizationSpecError):
            validate_visualization_spec(bad)

    for bad_groups in ("Cancer", [""], ["   "], [], [1], [True], ("Cancer",)):
        bad = _valid_spec(
            chart_type="pca",
            filters={"display_only": {"groups": bad_groups}},
        )
        assert spec_issues(bad), bad_groups
        with pytest.raises(VisualizationSpecError):
            validate_visualization_spec(bad)


def test_pca_patch_allowlist_and_validation():
    pca_paths = allowed_patch_paths("pca")
    volcano_paths = allowed_patch_paths("volcano")
    style_paths = {p for p in volcano_paths if p.startswith("style.")}
    assert pca_paths == style_paths | {
        "filters.display_only.groups",
        "annotations.highlight_samples",
        "annotations.show_labels",
    }
    assert "filters.display_only.max_padj" not in pca_paths
    assert "filters.display_only.min_abs_logfc" not in pca_paths
    assert "annotations.reference_lines.padj_threshold" not in pca_paths
    assert "annotations.reference_lines.logfc_threshold" not in pca_paths
    assert "annotations.highlight_genes" not in pca_paths
    assert "annotations.top_n_up" not in pca_paths
    assert "annotations.top_n_down" not in pca_paths

    raw_groups = ["Cancer", "Cancer", "Benign"]
    snapshot = list(raw_groups)
    assert validate_patch(
        "DISPLAY_FILTER",
        chart_type="pca",
        patch={"filters.display_only.groups": raw_groups},
    ) == {"filters.display_only.groups": ["Cancer", "Benign"]}
    assert raw_groups == snapshot

    assert validate_patch(
        "ANNOTATION_UPDATE",
        chart_type="pca",
        patch={
            "annotations.highlight_samples": [" S1 ", "S1", "S2"],
            "annotations.show_labels": False,
        },
    ) == {
        "annotations.highlight_samples": ["S1", "S2"],
        "annotations.show_labels": False,
    }
    assert validate_patch(
        "ANNOTATION_UPDATE",
        chart_type="pca",
        patch={"annotations.highlight_samples": []},
    ) == {"annotations.highlight_samples": []}
    assert validate_patch(
        "ANNOTATION_UPDATE",
        chart_type="pca",
        patch={"annotations.show_labels": True},
    ) == {"annotations.show_labels": True}

    for bad in (
        [],
        "Cancer",
        ["Cancer", ""],
        ["Cancer", "   "],
        ["Cancer", 1],
        ["Cancer", True],
        ("Cancer",),
        None,
    ):
        with pytest.raises(VisualizationPatchError):
            validate_patch(
                "DISPLAY_FILTER",
                chart_type="pca",
                patch={"filters.display_only.groups": bad},
            )
    for bad in ([""], ["S1", "  "], ["S1", 1], "S1", ("S1",)):
        with pytest.raises(VisualizationPatchError):
            validate_patch(
                "ANNOTATION_UPDATE",
                chart_type="pca",
                patch={"annotations.highlight_samples": bad},
            )
    for bad in ("false", "true", 1, 0):
        with pytest.raises(VisualizationPatchError):
            validate_patch(
                "ANNOTATION_UPDATE",
                chart_type="pca",
                patch={"annotations.show_labels": bad},
            )

    # volcano-only paths rejected on pca
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "DISPLAY_FILTER",
            chart_type="pca",
            patch={"filters.display_only.max_padj": 0.05},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "ANNOTATION_UPDATE",
            chart_type="pca",
            patch={"annotations.highlight_genes": ["TP53"]},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "ANNOTATION_UPDATE",
            chart_type="pca",
            patch={"annotations.reference_lines.padj_threshold": 0.01},
        )
    # pca-only paths rejected on volcano
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "DISPLAY_FILTER",
            chart_type="volcano",
            patch={"filters.display_only.groups": ["Cancer"]},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "ANNOTATION_UPDATE",
            chart_type="volcano",
            patch={"annotations.highlight_samples": ["S1"]},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "ANNOTATION_UPDATE",
            chart_type="volcano",
            patch={"annotations.show_labels": False},
        )
    # operation mismatch
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "ANNOTATION_UPDATE",
            chart_type="pca",
            patch={"filters.display_only.groups": ["Cancer"]},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "DISPLAY_FILTER",
            chart_type="pca",
            patch={"annotations.highlight_samples": ["S1"]},
        )
    with pytest.raises(VisualizationPatchError):
        validate_patch(
            "STYLE_UPDATE",
            chart_type="pca",
            patch={"filters.display_only.groups": ["Cancer"]},
        )

    spec = _valid_spec(chart_type="pca")
    filtered = apply_patch(
        spec,
        {"filters.display_only.groups": ["Cancer", "Cancer", "Benign"]},
        operation="DISPLAY_FILTER",
    )
    assert filtered.filters.display_only == {"groups": ["Cancer", "Benign"]}
    annotated = apply_patch(
        filtered,
        {
            "annotations.highlight_samples": ["S1", "S2"],
            "annotations.show_labels": False,
        },
        operation="ANNOTATION_UPDATE",
    )
    assert annotated.annotations == {
        "highlight_samples": ["S1", "S2"],
        "show_labels": False,
    }
    assert spec.filters.display_only == {}
    assert spec.annotations == {}


def test_pca_intent_parser_groups_highlight_labels():
    for text, expected in (
        ("只显示 Cancer 组的样本", ["Cancer"]),
        ("只保留 Cancer 和 Benign 组", ["Cancer", "Benign"]),
        ("只看 Cancer/DCIS 样本", ["Cancer", "DCIS"]),
    ):
        intent = parse_visualization_intent(text, chart_type="pca")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.needs_clarification is False, text
        assert intent.control is None, text
        assert intent.patch == {"filters.display_only.groups": expected}, text
        assert intent.raw_user_request == text

    for text, expected in (
        ("只标记样本 S1、S2", ["S1", "S2"]),
        ("高亮样本 S1 和 S2", ["S1", "S2"]),
    ):
        intent = parse_visualization_intent(text, chart_type="pca")
        assert intent.operation is VisualizationOperation.ANNOTATION_UPDATE, text
        assert intent.needs_clarification is False, text
        assert intent.patch == {"annotations.highlight_samples": expected}, text

    cleared = parse_visualization_intent("取消样本标注", chart_type="pca")
    assert cleared.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert cleared.needs_clarification is False
    assert cleared.patch == {"annotations.highlight_samples": []}

    for text in (
        "隐藏样本标签",
        "不显示样本名称",
        "隐藏样本名",
        "不显示样本名",
        "关闭样本名",
    ):
        hidden = parse_visualization_intent(text, chart_type="pca")
        assert hidden.operation is VisualizationOperation.ANNOTATION_UPDATE, text
        assert hidden.needs_clarification is False, text
        assert hidden.patch == {"annotations.show_labels": False}, text

    for text in ("显示样本标签", "显示样本名"):
        shown = parse_visualization_intent(text, chart_type="pca")
        assert shown.operation is VisualizationOperation.ANNOTATION_UPDATE, text
        assert shown.needs_clarification is False, text
        assert shown.patch == {"annotations.show_labels": True}, text

    # existing volcano parsing unchanged
    assert parse_visualization_intent(
        "把阈值线改到 0.01", chart_type="volcano"
    ).patch == {"annotations.reference_lines.padj_threshold": 0.01}
    assert parse_visualization_intent(
        "只标记 TP53", chart_type="volcano"
    ).patch == {"annotations.highlight_genes": ["TP53"]}
    assert parse_visualization_intent(
        "只显示 padj < 0.01 的点", chart_type="volcano"
    ).patch == {"filters.display_only.max_padj": 0.01}

    # volcano-only paths on pca are rejected by validate_intent
    with pytest.raises(VisualizationPatchError):
        parse_visualization_intent("把阈值线改到 0.01", chart_type="pca")
    with pytest.raises(VisualizationPatchError):
        parse_visualization_intent("只标记 TP53", chart_type="pca")

    # parse -> validate -> apply chain for pca
    spec = _valid_spec(chart_type="pca")
    groups_intent = parse_visualization_intent(
        "只显示 Cancer 组的样本", chart_type="pca"
    )
    filtered = apply_intent(spec, groups_intent)
    assert filtered.filters.display_only == {"groups": ["Cancer"]}
    highlight_intent = parse_visualization_intent(
        "只标记样本 S1、S2", chart_type="pca"
    )
    highlighted = apply_intent(filtered, highlight_intent)
    assert highlighted.annotations["highlight_samples"] == ["S1", "S2"]
    labels_intent = parse_visualization_intent("隐藏样本标签", chart_type="pca")
    hidden = apply_intent(highlighted, labels_intent)
    assert hidden.annotations["show_labels"] is False
    assert hidden.annotations["highlight_samples"] == ["S1", "S2"]
    assert spec.annotations == {}
    assert spec.filters.display_only == {}


def test_wp2d_conversational_phrases_parse_deterministically():
    """Required WP2-D conversational phrases (English + Chinese)."""
    up_en = parse_visualization_intent(
        "Change the upregulated genes to red.", chart_type="volcano"
    )
    assert up_en.operation is VisualizationOperation.STYLE_UPDATE
    assert up_en.patch == {"style.up_color": "#D62728"}
    up_cn = parse_visualization_intent("把上调基因改成红色", chart_type="volcano")
    assert up_cn.operation is VisualizationOperation.STYLE_UPDATE
    assert up_cn.patch == {"style.up_color": "#D62728"}

    highlight_en = parse_visualization_intent(
        "Highlight TP53 and EGFR.", chart_type="volcano"
    )
    assert highlight_en.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert highlight_en.patch == {"annotations.highlight_genes": ["TP53", "EGFR"]}
    highlight_cn = parse_visualization_intent("高亮 TP53 和 EGFR", chart_type="volcano")
    assert highlight_cn.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert highlight_cn.patch == {"annotations.highlight_genes": ["TP53", "EGFR"]}

    filter_en = parse_visualization_intent(
        "Show only genes with adjusted p-value below 0.01.", chart_type="volcano"
    )
    assert filter_en.operation is VisualizationOperation.DISPLAY_FILTER
    assert filter_en.patch == {"filters.display_only.max_padj": 0.01}
    filter_cn = parse_visualization_intent(
        "只显示 padj < 0.01 的基因", chart_type="volcano"
    )
    assert filter_cn.operation is VisualizationOperation.DISPLAY_FILTER
    assert filter_cn.patch == {"filters.display_only.max_padj": 0.01}

    ref_en = parse_visualization_intent(
        "Change the significance reference line to 0.01.", chart_type="volcano"
    )
    assert ref_en.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert ref_en.patch == {
        "annotations.reference_lines.padj_threshold": 0.01
    }
    ref_cn = parse_visualization_intent(
        "把显著性参考线改为 0.01", chart_type="volcano"
    )
    assert ref_cn.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert ref_cn.patch == {
        "annotations.reference_lines.padj_threshold": 0.01
    }

    top_en = parse_visualization_intent(
        "Label the top 10 upregulated genes.", chart_type="volcano"
    )
    assert top_en.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert top_en.patch == {"annotations.top_n_up": 10}
    top_cn = parse_visualization_intent("标记上调基因前 10 个", chart_type="volcano")
    assert top_cn.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert top_cn.patch == {"annotations.top_n_up": 10}

    for text in ("Restore the previous plot.", "恢复到上一版"):
        restore = parse_visualization_intent(text, chart_type="volcano")
        assert restore.control is VisualizationControl.RESTORE_VERSION, text
        assert restore.control_args == {"previous": True}, text

    for text in ("Export this figure as SVG.", "导出当前图表为 SVG"):
        export = parse_visualization_intent(text, chart_type="volcano")
        assert export.control is VisualizationControl.EXPORT, text
        assert export.control_args == {"format": "svg"}, text

    for text in ("导出 SVG", "export SVG"):
        export = parse_visualization_intent(text, chart_type="volcano")
        assert export.control is VisualizationControl.EXPORT, text
        assert export.control_args == {"format": "svg"}, text
    for text in ("导出 PNG", "export PDF"):
        export = parse_visualization_intent(text, chart_type="volcano")
        assert export.control is VisualizationControl.EXPORT, text
        assert export.control_args == {"format": "png" if "PNG" in text else "pdf"}, text

    for text in (
        "把显著性阈值改为0.01",
        "change the significance threshold to 0.01",
    ):
        bare = parse_visualization_intent(text, chart_type="volcano")
        assert bare.needs_clarification is True, text
        assert bare.operation is None, text
        assert bare.control is None, text
        assert bare.patch == {}, text
        assert bare.clarification_question, text


def test_enrichment_intent_parser_display_filters_and_highlights():
    # top-N display filter (Chinese and English variants).
    for text in ("显示前 10 个通路", "top 10 pathways"):
        intent = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.needs_clarification is False, text
        assert intent.control is None, text
        assert intent.patch == {"filters.display_only.top_n": 10}, text
    for text in ("只显示前 5 个通路", "show top 5 pathways"):
        intent = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.patch == {"filters.display_only.top_n": 5}, text

    # min gene count (Chinese and English variants).
    for text in (
        "至少 5 个基因",
        "基因数至少 5",
        "min gene count 5",
        "at least 5 genes",
    ):
        intent = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.needs_clarification is False, text
        assert intent.patch == {"filters.display_only.min_gene_count": 5}, text

    # padj display filter keeps mapping to max_padj.
    for text in ("只显示 padj < 0.01", "show only padj below 0.01"):
        intent = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.patch == {"filters.display_only.max_padj": 0.01}, text

    # padj + min gene count in one request merge into a single patch.
    for text in (
        "只显示 padj < 0.01 且至少 5 个基因",
        "至少 5 个基因，只显示 padj < 0.01",
    ):
        intent = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.needs_clarification is False, text
        assert intent.patch == {
            "filters.display_only.max_padj": 0.01,
            "filters.display_only.min_gene_count": 5,
        }, text
    merged = parse_visualization_intent(
        "显示前 10 个通路 且至少 5 个基因", chart_type="enrichment_dotplot"
    )
    assert merged.operation is VisualizationOperation.DISPLAY_FILTER
    assert merged.patch == {
        "filters.display_only.top_n": 10,
        "filters.display_only.min_gene_count": 5,
    }

    # Pathway highlight terms (replace list, normalized + deduplicated).
    for text, expected in (
        (
            "高亮通路 Pathway A、Pathway B",
            ["Pathway A", "Pathway B"],
        ),
        ("只标记通路 X 和 Y", ["X", "Y"]),
        (
            "highlight pathways Pathway A, Pathway B",
            ["Pathway A", "Pathway B"],
        ),
        ("highlight pathway Pathway A", ["Pathway A"]),
        ("高亮通路  Pathway A 、 Pathway A ", ["Pathway A"]),
    ):
        intent = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert intent.operation is VisualizationOperation.ANNOTATION_UPDATE, text
        assert intent.needs_clarification is False, text
        assert intent.patch == {"annotations.highlight_terms": expected}, text
    for text in ("取消通路高亮", "clear highlighted pathways"):
        cleared = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert cleared.operation is VisualizationOperation.ANNOTATION_UPDATE, text
        assert cleared.patch == {"annotations.highlight_terms": []}, text

    # Generic gene highlight (no pathway term cue) is not hijacked on enrichment.
    for text in ("highlight TP53", "高亮 TP53"):
        with pytest.raises(VisualizationPatchError):
            parse_visualization_intent(text, chart_type="enrichment_dotplot")


def test_enrichment_intent_validation_create_commands_and_no_regressions():
    for text, chart in (
        ("画 PCA 图", "pca"),
        ("生成 PCA 图", "pca"),
        ("plot PCA", "pca"),
        ("create a PCA plot", "pca"),
        ("画富集点图", "enrichment_dotplot"),
        ("生成富集点图", "enrichment_dotplot"),
        ("plot enrichment dotplot", "enrichment_dotplot"),
        ("create enrichment dotplot", "enrichment_dotplot"),
    ):
        intent = parse_visualization_intent(text, chart_type="volcano")
        assert intent.control is VisualizationControl.CREATE_VISUALIZATION, text
        assert intent.operation is None, text
        assert intent.target_chart_type == chart, text
        assert intent.patch == {}, text

    # Enrichment-only paths pass validation on enrichment and are rejected on
    # volcano/PCA by the operations allowlist.
    enrichment_intents = (
        VisualizationIntent(
            operation=VisualizationOperation.DISPLAY_FILTER,
            patch={"filters.display_only.top_n": 5},
        ),
        VisualizationIntent(
            operation=VisualizationOperation.DISPLAY_FILTER,
            patch={"filters.display_only.min_gene_count": 2},
        ),
        VisualizationIntent(
            operation=VisualizationOperation.ANNOTATION_UPDATE,
            patch={"annotations.highlight_terms": ["Pathway A"]},
        ),
    )
    for intent in enrichment_intents:
        validated = validate_intent(intent, chart_type="enrichment_dotplot")
        assert validated.patch == intent.patch
        for chart_type in ("volcano", "pca"):
            with pytest.raises(VisualizationPatchError):
                validate_intent(intent, chart_type=chart_type)

    # Existing volcano deterministic outputs are unchanged.
    volcano_filter = parse_visualization_intent(
        "只显示 padj < 0.01 的点", chart_type="volcano"
    )
    assert volcano_filter.operation is VisualizationOperation.DISPLAY_FILTER
    assert volcano_filter.patch == {"filters.display_only.max_padj": 0.01}
    volcano_ref = parse_visualization_intent(
        "把阈值线改到 0.01", chart_type="volcano"
    )
    assert volcano_ref.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert volcano_ref.patch == {
        "annotations.reference_lines.padj_threshold": 0.01
    }
    volcano_hl = parse_visualization_intent("只标记 TP53", chart_type="volcano")
    assert volcano_hl.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert volcano_hl.patch == {"annotations.highlight_genes": ["TP53"]}
    volcano_title = parse_visualization_intent(
        "把标题改成 火山标题", chart_type="volcano"
    )
    assert volcano_title.operation is VisualizationOperation.STYLE_UPDATE
    assert volcano_title.patch == {"style.title": "火山标题"}

    # Existing PCA deterministic outputs are unchanged.
    pca_groups = parse_visualization_intent(
        "只显示 Cancer 组的样本", chart_type="pca"
    )
    assert pca_groups.operation is VisualizationOperation.DISPLAY_FILTER
    assert pca_groups.patch == {"filters.display_only.groups": ["Cancer"]}
    pca_hl = parse_visualization_intent(
        "高亮样本 S1 和 S2", chart_type="pca"
    )
    assert pca_hl.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert pca_hl.patch == {
        "annotations.highlight_samples": ["S1", "S2"]
    }
    pca_labels = parse_visualization_intent("隐藏样本标签", chart_type="pca")
    assert pca_labels.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert pca_labels.patch == {"annotations.show_labels": False}
    pca_title = parse_visualization_intent(
        "把标题改成 PCA标题", chart_type="pca"
    )
    assert pca_title.operation is VisualizationOperation.STYLE_UPDATE
    assert pca_title.patch == {"style.title": "PCA标题"}


def test_enrichment_intent_top_n_padj_combination_and_style_boundaries():
    # top_n masking must not consume the display-filter cue when combined with
    # a padj threshold (EN/ZH).
    for text, expected in (
        (
            "只显示前 10 个通路 且 padj < 0.01",
            {
                "filters.display_only.top_n": 10,
                "filters.display_only.max_padj": 0.01,
            },
        ),
        (
            "show top 5 pathways and padj < 0.01",
            {
                "filters.display_only.top_n": 5,
                "filters.display_only.max_padj": 0.01,
            },
        ),
    ):
        intent = parse_visualization_intent(text, chart_type="enrichment_dotplot")
        assert intent.operation is VisualizationOperation.DISPLAY_FILTER, text
        assert intent.needs_clarification is False, text
        assert intent.patch == expected, text
    assert parse_visualization_intent(
        "只显示前 3 个通路", chart_type="enrichment_dotplot"
    ).patch == {"filters.display_only.top_n": 3}
    assert parse_visualization_intent(
        "show top 5 pathways", chart_type="enrichment_dotplot"
    ).patch == {"filters.display_only.top_n": 5}

    # Highlight term capture stops at style instructions; when a request mixes
    # highlight and style it returns one clarification with no partial patch.
    mixed = parse_visualization_intent(
        "高亮通路 Pathway A、Pathway B，把标题改成 X",
        chart_type="enrichment_dotplot",
    )
    assert mixed.needs_clarification is True
    assert mixed.operation is None
    assert mixed.control is None
    assert mixed.patch == {}
    assert mixed.clarification_question
    assert "样式" in mixed.clarification_question
    assert "标注" in mixed.clarification_question

    reversed_mixed = parse_visualization_intent(
        "把标题改成 富集标题，高亮通路 Pathway A",
        chart_type="enrichment_dotplot",
    )
    assert reversed_mixed.needs_clarification is True
    assert reversed_mixed.operation is None
    assert reversed_mixed.patch == {}

    # Highlight-like words inside a title value are a style update only.
    title = parse_visualization_intent(
        "把标题改成 高亮通路 2024", chart_type="enrichment_dotplot"
    )
    assert title.operation is VisualizationOperation.STYLE_UPDATE
    assert title.needs_clarification is False
    assert title.patch == {"style.title": "高亮通路 2024"}

    # Plain enrichment highlight still works without trailing style text.
    plain = parse_visualization_intent(
        "高亮通路 Pathway A、Pathway B", chart_type="enrichment_dotplot"
    )
    assert plain.operation is VisualizationOperation.ANNOTATION_UPDATE
    assert plain.patch == {
        "annotations.highlight_terms": ["Pathway A", "Pathway B"]
    }
