"""WP2-B Task 1-2: annotation schema, operation taxonomy, patch allowlist."""

from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from bioa.presentation.style import STYLE_PALETTES, STYLE_THEMES, StyleSpec
from bioa.visualization import (
    ANALYSIS_OPERATIONS,
    COMPATIBLE_CHART_CONVERSIONS,
    EXECUTABLE_OPERATIONS,
    ReferenceLines,
    VisualizationAnnotations,
    VisualizationControl,
    VisualizationDataRef,
    VisualizationOperation,
    VisualizationPatchError,
    VisualizationSpec,
    VisualizationSpecError,
    VisualizationValidationError,
    allowed_patch_paths,
    apply_patch,
    is_executable_operation,
    spec_issues,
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
