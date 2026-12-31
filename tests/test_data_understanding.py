"""Tests for WP3 practical data understanding (Beta B2).

Covers the deterministic ``DataUnderstandingResult`` builder, profiler column
profiles, confidence mapping for expression scale/data type, group-column
ranking evidence, and ``dataset_flow`` persistence.  No R/LLM/network calls.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest

from bioa.agent.dataset_flow import build_dataset_flow, parse_group_table
from bioa.data import DataInterviewer, DataProfiler, DatasetSpec, FieldStatus
from bioa.data.dataset_spec import DatasetFile
from bioa.data.group_table import rank_group_columns
from bioa.data.table_io import read_any_table
from bioa.data.understanding import (
    SCHEMA_VERSION,
    DataUnderstandingResult,
    build_data_understanding,
    inspect_file_understanding,
)
from bioa.data.profiler import profile_columns
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

COUNTS_HEADER = ["gene", "S1", "S2", "S3", "S4"]
COUNTS_ROWS = [
    ["TP53", "100", "120", "5", "8"],
    ["EGFR", "50", "60", "200", "210"],
    ["MYC", "300", "310", "80", "90"],
    ["ACTB", "1000", "1100", "950", "980"],
]


def _write(path: Path, header: list[str], rows: list[list[str]], *, delimiter: str = ",") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter=delimiter)
        w.writerow(header)
        w.writerows(rows)
    return path


def _spec_for_matrix(profile, *, design: dict | None = None) -> DatasetSpec:
    spec = DatasetSpec(dataset_id="ds-test")
    interviewer = DataInterviewer(spec, target_profile=profile.data_type, design_required=False)
    interviewer.apply_profile_result(profile)
    if design is not None:
        spec.set_user_provided("experimental_design", design, evidence="test design")
    return spec


def _build(profile, spec, *, files=None, parsed_group=None, group_rankings=None):
    if files is None:
        files = spec.files
    return build_data_understanding(
        dataset_id=spec.dataset_id,
        files=files,
        profile_result=profile,
        spec=spec,
        parsed_group=parsed_group,
        group_rankings=group_rankings,
        created_at="2026-12-31T00:00:00+00:00",
    )


# ----------------------------------------------------------------- profiler
def test_profiler_emits_per_column_profiles_with_stats_and_missing(tmp_path):
    counts = _write(
        tmp_path / "counts.csv",
        COUNTS_HEADER,
        [
            ["TP53", "100", "120", "5", ""],
            ["EGFR", "50", "60", "200", "210"],
            ["MYC", "300", "310", "80", "90"],
            ["ACTB", "1000", "", "950", "980"],
        ],
    )
    res = DataProfiler().inspect(counts)
    by_name = {c["name"]: c for c in res.column_profiles}
    assert list(by_name) == COUNTS_HEADER
    gene = by_name["gene"]
    assert gene["index"] == 0
    assert gene["dtype"] in {"text", "categorical"}
    assert gene["n_non_null"] == 4 and gene["n_missing"] == 0
    assert gene["n_unique"] == 4
    s1 = by_name["S1"]
    assert s1["dtype"] == "integer"
    assert s1["numeric_ratio"] == 1.0
    assert s1["min"] == 50.0 and s1["max"] == 1000.0
    assert s1["all_integer"] is True
    assert s1["n_missing"] == 0 and s1["n_non_null"] == 4
    s2 = by_name["S2"]
    assert s2["n_missing"] == 1 and s2["n_non_null"] == 3
    assert s2["missing_ratio"] == pytest.approx(0.25)
    assert s2["n_unique"] == 3
    assert s2["min"] == 60.0 and s2["max"] == 310.0
    assert s2["sample_values"]
    # shared helper matches profiler output
    header, rows = read_any_table(counts)
    assert profile_columns(header, rows) == res.column_profiles


# ------------------------------------------------------------- understanding
def test_understanding_schema_roundtrip_deterministic_and_files_stable(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    before = counts.read_bytes()
    profile = DataProfiler().inspect(counts)
    spec = _spec_for_matrix(profile, design={"groups": {"treated": ["S1", "S2"], "control": ["S3", "S4"]}})
    spec.files = [DatasetFile.from_path(counts, role="counts_matrix")]

    first = _build(profile, spec)
    second = _build(profile, spec)
    assert first.schema_version == SCHEMA_VERSION == "bioa.data_understanding/v1"
    assert first.to_dict() == second.to_dict()
    assert first.model_dump() == second.model_dump()

    # Roundtrip through to_dict/from_dict and save/load.
    payload = first.to_dict()
    assert payload["schema_version"] == "bioa.data_understanding/v1"
    restored = DataUnderstandingResult.from_dict(payload)
    assert restored.to_dict() == payload
    saved = first.save(tmp_path / "under.json")
    assert DataUnderstandingResult.load(saved).to_dict() == payload
    assert DataUnderstandingResult.loads(saved.read_text(encoding="utf-8")).to_dict() == payload

    # Unknown schema version is rejected.
    bad = dict(payload, schema_version="bioa.data_understanding/v999")
    with pytest.raises(ValueError):
        DataUnderstandingResult.from_dict(bad)

    # File entry carries stable id + integrity metadata.
    assert len(first.files) == 1
    f = first.files[0].to_dict() if hasattr(first.files[0], "to_dict") else first.files[0]
    assert f["role"] == "counts_matrix"
    assert f["path"] == str(counts.resolve())
    assert f["sha256"] == hashlib.sha256(before).hexdigest()
    assert f["size_bytes"] == len(before)
    assert f["file_type"] == "csv"
    assert f["dimensions"]["n_rows"] == 4
    assert f["dimensions"]["n_cols"] == 5
    assert f["dimensions"]["truncated"] is False
    assert f["header"] == COUNTS_HEADER
    assert f["column_profiles"]
    # file_id is deterministic across builds
    assert f["file_id"] == _build(profile, spec).files[0].file_id
    # source bytes untouched
    assert counts.read_bytes() == before


def test_counts_matrix_understanding_high_confidence_columns_and_no_false_confirmed(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    profile = DataProfiler().inspect(counts)
    spec = _spec_for_matrix(profile, design={"groups": {"treated": ["S1", "S2"], "control": ["S3", "S4"]}})
    spec.files = [DatasetFile.from_path(counts, role="counts_matrix")]

    result = _build(profile, spec)
    assert result.inferred_data_type == "counts_matrix"
    assert result.data_type_confidence.level == "HIGH"
    assert result.candidate_profiles and result.candidate_profiles[0]["name"] == "counts_matrix"
    assert result.inferred_expression_type == "counts"
    assert result.expression_type_confidence.level == "HIGH"
    assert result.expression_type_confidence.score is not None
    # Inferred, never silently confirmed.
    assert spec.field_status("expression_scale") == FieldStatus.SYSTEM_INFERRED
    assert result.fields["expression_scale"]["status"] == "system_inferred"
    assert result.fields["expression_scale"]["requires_confirmation"] is True
    assert "expression_scale" in result.required_user_confirmations
    assert "experimental_design" not in result.required_user_confirmations

    assert result.candidate_gene_column == "gene"
    assert result.gene_column_confidence.level in {"HIGH", "MEDIUM"}
    assert result.candidate_sample_columns == ["S1", "S2", "S3", "S4"]
    assert result.sample_columns_confidence.level in {"HIGH", "MEDIUM"}

    by_name = {c["name"]: c for c in result.column_profiles}
    assert by_name["S1"]["dtype"] == "integer"
    assert by_name["S1"]["min"] == 50.0 and by_name["S1"]["max"] == 1000.0
    assert by_name["S1"]["all_integer"] is True
    assert by_name["S1"]["n_unique"] == 4
    assert by_name["S1"]["n_missing"] == 0
    assert result.observations
    joined = "\n".join(result.observations)
    assert "features_x_samples" in joined
    assert "numeric_range" in joined
    assert "missing" in joined
    assert result.evidence
    assert any(e["type"] == "scale_evidence" for e in result.evidence)


def test_integer_ambiguous_and_negative_and_continuous_hints_are_never_conclusive(tmp_path):
    # Small integers -> integer_ambiguous -> LOW + required confirmation.
    amb = _write(
        tmp_path / "amb.csv", COUNTS_HEADER,
        [["TP53", "1", "2", "3", "4"], ["EGFR", "2", "1", "4", "3"],
         ["MYC", "1", "3", "2", "4"], ["ACTB", "4", "2", "1", "3"]],
    )
    profile = DataProfiler().inspect(amb)
    assert profile.expression_scale_hint == "integer_ambiguous"
    spec = _spec_for_matrix(profile)
    res = _build(profile, spec)
    assert res.expression_type_confidence.level == "LOW"
    assert not (res.inferred_expression_type == "counts" and res.expression_type_confidence.level != "LOW")
    assert "expression_scale" in res.required_user_confirmations
    assert spec.field_status("expression_scale") == FieldStatus.UNDETERMINED

    # Negative values -> log_or_normalized -> LOW.
    neg = _write(
        tmp_path / "neg.csv", COUNTS_HEADER,
        [["TP53", "-1.5", "2.1", "0.4", "0.6"], ["EGFR", "2.5", "-3.1", "2.4", "1.6"],
         ["MYC", "1.5", "0.1", "-0.4", "2.2"], ["ACTB", "0.5", "1.2", "0.4", "0.8"]],
    )
    neg_profile = DataProfiler().inspect(neg)
    assert neg_profile.expression_scale_hint == "log_or_normalized"
    neg_spec = _spec_for_matrix(neg_profile)
    neg_res = _build(neg_profile, neg_spec)
    assert neg_res.expression_type_confidence.level == "LOW"
    assert neg_res.inferred_expression_type != "counts"
    assert "expression_scale" in neg_res.required_user_confirmations

    # Continuous non-negative with TPM filename/column hint -> MEDIUM (inferred only).
    tpm = _write(
        tmp_path / "expression_tpm.csv", COUNTS_HEADER,
        [["TP53", "12.5", "13.1", "0.4", "0.6"], ["EGFR", "2.5", "3.1", "20.4", "21.6"],
         ["MYC", "30.1", "31.2", "8.4", "9.1"], ["ACTB", "100.5", "110.2", "95.4", "98.1"]],
    )
    tpm_profile = DataProfiler().inspect(tpm)
    assert tpm_profile.expression_scale_hint in {"continuous_nonnegative", "log_like"}
    tpm_spec = _spec_for_matrix(tpm_profile)
    tpm_spec.set_inferred("expression_scale", "tpm", source="profiler",
                          evidence="continuous_nonnegative values with filename/column hint=tpm", confidence=0.5)
    tpm_res = _build(tpm_profile, tpm_spec)
    assert tpm_res.inferred_expression_type == "tpm"
    assert tpm_res.expression_type_confidence.level in {"MEDIUM", "LOW"}
    assert "expression_scale" in tpm_res.required_user_confirmations
    assert tpm_res.fields["expression_scale"]["status"] == "system_inferred"

    # Continuous non-negative without any scale hint -> LOW, not counts.
    cont = _write(
        tmp_path / "values.csv", COUNTS_HEADER,
        [["TP53", "120.5", "340.2", "200.1", "210.9"], ["EGFR", "80.1", "22.9", "400.5", "390.1"],
         ["MYC", "900.2", "1000.1", "800.5", "810.4"], ["ACTB", "150.1", "180.2", "190.5", "200.9"]],
    )
    cont_profile = DataProfiler().inspect(cont)
    cont_spec = _spec_for_matrix(cont_profile)
    cont_spec.set_inferred("expression_scale", "other", source="profiler",
                           evidence="continuous non-negative values; TPM/FPKM scale must be confirmed",
                           confidence=0.4)
    cont_res = _build(cont_profile, cont_spec)
    assert cont_res.inferred_expression_type != "counts"
    assert cont_res.expression_type_confidence.level == "LOW"
    assert "expression_scale" in cont_res.required_user_confirmations

    # Confirmed scale is the only path to HIGH for non-counts evidence.
    cont_spec.confirm("expression_scale", "tpm", evidence="user confirmed")
    confirmed = _build(cont_profile, cont_spec)
    assert confirmed.inferred_expression_type == "tpm"
    assert confirmed.expression_type_confidence.level == "HIGH"
    assert "expression_scale" not in confirmed.required_user_confirmations


def test_group_table_rankings_clear_high_and_ambiguous_low_with_confirmation(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    profile = DataProfiler().inspect(counts)

    clear_meta = _write(
        tmp_path / "clear_meta.csv",
        ["sample", "condition"],
        [["S1", "control"], ["S2", "control"], ["S3", "treated"], ["S4", "treated"]],
    )
    parsed = parse_group_table(clear_meta)
    assert parsed is not None and parsed["group_column"] == "condition"
    assert parsed.get("group_rankings")
    spec = _spec_for_matrix(profile, design={"groups": parsed["groups"]})
    spec.files = [
        DatasetFile.from_path(counts, role="counts_matrix"),
        DatasetFile.from_path(clear_meta, role="sample_metadata"),
    ]
    res = _build(profile, spec, parsed_group=parsed)
    assert res.candidate_group_column == "condition"
    assert res.candidate_group_columns
    top = res.candidate_group_columns[0]
    assert top["column"] == "condition"
    assert top["score"] > 0
    assert top["evidence"]
    assert top["selected"] is True
    assert res.group_column_confidence.level == "HIGH"
    assert "group_column" not in res.required_user_confirmations
    assert any(e["type"] in {"group_table", "group_ranking"} for e in res.evidence)
    # Group file is represented with header + profiles.
    group_file = next(f for f in res.files if f.role == "sample_metadata")
    assert group_file.header == ["sample", "condition"]
    assert group_file.column_profiles

    # Two equally plausible group columns -> ambiguous.
    amb_meta = _write(
        tmp_path / "ambiguous_meta.csv",
        ["sample", "group", "condition"],
        [["S1", "control", "control"], ["S2", "control", "control"],
         ["S3", "treated", "treated"], ["S4", "treated", "treated"]],
    )
    parsed_amb = parse_group_table(amb_meta)
    assert parsed_amb is not None
    assert len(parsed_amb.get("group_rankings") or []) >= 2
    spec_amb = _spec_for_matrix(profile, design={"groups": parsed_amb["groups"]})
    spec_amb.files = [
        DatasetFile.from_path(counts, role="counts_matrix"),
        DatasetFile.from_path(amb_meta, role="sample_metadata"),
    ]
    res_amb = _build(profile, spec_amb, parsed_group=parsed_amb)
    assert res_amb.candidate_group_column == parsed_amb["group_column"]
    assert len(res_amb.candidate_group_columns) >= 2
    assert all("score" in c and "margin" in c and "evidence" in c for c in res_amb.candidate_group_columns)
    assert res_amb.group_column_confidence.level in {"LOW", "MEDIUM"}
    assert "group_column" in res_amb.required_user_confirmations
    # Existing DatasetSpec behavior/status is preserved (still user_provided).
    assert spec_amb.field_status("experimental_design") == FieldStatus.USER_PROVIDED
    assert spec_amb.experimental_design["groups"] == parsed_amb["groups"]
    # Explicit group_rankings override is honored.
    explicit = [{"column": "group", "score": 21.0}, {"column": "condition", "score": 20.5}]
    res_explicit = _build(profile, spec_amb, parsed_group=parsed_amb, group_rankings=explicit)
    assert res_explicit.candidate_group_columns[0]["column"] == "group"
    assert res_explicit.candidate_group_columns[0]["margin"] == pytest.approx(0.5)
    assert res_explicit.group_column_confidence.level == "LOW"
    assert "group_column" in res_explicit.required_user_confirmations


def test_missing_experimental_design_requires_confirmation_and_parsed_group_evidence(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    profile = DataProfiler().inspect(counts)
    spec = _spec_for_matrix(profile)
    res = _build(profile, spec)
    assert "experimental_design" in res.required_user_confirmations
    assert res.fields["experimental_design"]["status"] == "undetermined"
    assert res.fields["experimental_design"]["requires_confirmation"] is True
    assert res.candidate_group_column is None
    assert res.group_column_confidence.level == "LOW"

    meta = _write(
        tmp_path / "meta.csv", ["sample", "condition"],
        [["S1", "control"], ["S2", "control"], ["S3", "treated"], ["S4", "treated"]],
    )
    parsed = parse_group_table(meta)
    spec2 = _spec_for_matrix(profile, design={
        "groups": parsed["groups"],
        "n_samples": len(parsed["samples"]),
        "sample_column": parsed["sample_column"],
        "group_column": parsed["group_column"],
        "source_file": parsed["source_file"],
    })
    spec2.files = [DatasetFile.from_path(counts, role="counts_matrix"),
                   DatasetFile.from_path(meta, role="sample_metadata")]
    res2 = _build(profile, spec2, parsed_group=parsed)
    assert "experimental_design" not in res2.required_user_confirmations
    assert any(e["type"] == "group_table" for e in res2.evidence)
    assert any("group_table" in o for o in res2.observations)
    # fields view keeps values JSON-safe (groups summarized as counts).
    design_summary = res2.fields["experimental_design"]["value"]
    assert design_summary["groups"] == {"control": 2, "treated": 2}
    assert res2.fields["experimental_design"]["status"] == "user_provided"
    assert res2.fields["experimental_design"]["requires_confirmation"] is False
    assert res2.fields["experimental_design"]["evidence"]


def test_inspect_file_understanding_standalone(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    res = inspect_file_understanding(counts, role="counts_matrix")
    assert res.schema_version == SCHEMA_VERSION
    assert len(res.files) == 1
    assert res.files[0].sha256 == hashlib.sha256(counts.read_bytes()).hexdigest()
    assert res.inferred_data_type == "counts_matrix"
    assert res.column_profiles
    assert res.candidate_gene_column == "gene"


# ------------------------------------------------------------- dataset_flow
def test_dataset_flow_persists_understanding_and_keeps_existing_behavior(tmp_path):
    contract = discover(SKILLS_DIR).get("differential_expression")
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    meta = _write(
        tmp_path / "meta.csv", ["sample", "condition"],
        [["S1", "control"], ["S2", "control"], ["S3", "treated"], ["S4", "treated"]],
    )
    counts_before = counts.read_bytes()
    meta_before = meta.read_bytes()

    flow = build_dataset_flow(
        {"counts": counts, "group": meta},
        contract=contract,
        param_values={"expression_type": "counts"},
        param_statuses={"expression_type": "user_confirmed"},
        save_dir=tmp_path / "out",
        allow_questions=False,
    )
    assert flow is not None
    assert flow.understanding is not None
    understanding = flow.understanding
    assert understanding.schema_version == SCHEMA_VERSION
    assert understanding.dataset_id == flow.spec.dataset_id
    assert understanding.candidate_group_column == "condition"
    assert understanding.inferred_data_type == "counts_matrix"
    assert understanding.inferred_expression_type == "counts"
    assert understanding.expression_type_confidence.level == "HIGH"
    # User-confirmed scale is preserved.
    assert flow.spec.field_status("expression_scale") == FieldStatus.USER_CONFIRMED
    assert flow.question is None
    assert flow.saved_path and Path(flow.saved_path).is_file()

    # Existing spec file remains valid and unchanged in format.
    saved_spec = DatasetSpec.loads(Path(flow.saved_path).read_text(encoding="utf-8"))
    assert saved_spec.dataset_id == flow.spec.dataset_id
    assert saved_spec.expression_scale == "counts"
    assert saved_spec.experimental_design["groups"] == {"control": ["S1", "S2"], "treated": ["S3", "S4"]}

    # Understanding persisted alongside the spec and source bytes untouched.
    under_path = Path(flow.saved_path).parent / f"{flow.spec.dataset_id}.understanding.json"
    assert under_path.is_file()
    loaded = DataUnderstandingResult.load(under_path)
    assert loaded.to_dict() == understanding.to_dict()
    assert counts.read_bytes() == counts_before
    assert meta.read_bytes() == meta_before
    # Existing returned fields/notes preserved + understanding path exposed.
    assert flow.target_profile == "counts_matrix"
    assert flow.matrix_input == "counts" and flow.group_input == "group"
    assert any("dataset_spec" in n for n in flow.notes)
    assert any("understanding" in n for n in flow.notes)


def test_uninspected_extra_file_dimensions_are_unknown_not_zero(tmp_path):
    contract = discover(SKILLS_DIR).get("differential_expression")
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    ann = _write(
        tmp_path / "gene_annotation.tsv",
        ["gene_id", "description"],
        [["TP53", "tumor protein p53"], ["EGFR", "epidermal growth factor receptor"]],
        delimiter="\t",
    )
    flow = build_dataset_flow(
        {"counts": counts, "gene_annotation": ann},
        contract=contract,
        param_values={"expression_type": "counts"},
        param_statuses={"expression_type": "user_confirmed"},
        allow_questions=False,
    )
    assert flow is not None and flow.understanding is not None
    by_path = {f.path: f for f in flow.understanding.files}
    ann_uf = by_path[str(ann.resolve())]
    assert ann_uf.dimensions["n_rows"] is None
    assert ann_uf.dimensions["n_cols"] is None
    assert ann_uf.dimensions["truncated"] is None
    assert ann_uf.dimensions["n_rows_sampled"] is None
    assert ann_uf.dimensions["exact"] is None
    assert ann_uf.dimensions["observed"] is False
    assert ann_uf.header == []
    # The profiled matrix still reports observed exact dimensions.
    counts_uf = by_path[str(counts.resolve())]
    assert counts_uf.dimensions["n_rows"] == 4
    assert counts_uf.dimensions["n_cols"] == 5
    assert counts_uf.dimensions["observed"] is True


def test_single_level_group_table_downgrades_confidence_and_requires_confirmation(tmp_path):
    contract = discover(SKILLS_DIR).get("differential_expression")
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    meta = _write(
        tmp_path / "single_level_meta.csv",
        ["sample", "condition"],
        [["S1", "control"], ["S2", "control"], ["S3", "control"], ["S4", "control"]],
    )
    parsed = parse_group_table(meta)
    assert parsed is not None
    assert parsed["group_column"] == "condition"
    assert list(parsed["groups"]) == ["control"]

    flow = build_dataset_flow(
        {"counts": counts, "group": meta},
        contract=contract,
        param_values={"expression_type": "counts"},
        param_statuses={"expression_type": "user_confirmed"},
        allow_questions=False,
    )
    assert flow is not None and flow.understanding is not None
    u = flow.understanding
    assert u.candidate_group_column == "condition"
    assert u.group_column_confidence.level in {"LOW", "MEDIUM"}
    assert u.group_column_confidence.level != "HIGH"
    assert u.group_column_confidence.score is not None
    assert u.group_column_confidence.score < 0.5
    assert any(
        "仅有一个取值" in w or "single" in w.lower()
        for w in u.warnings
    )
    assert "group_column" in u.required_user_confirmations
    assert "experimental_design" in u.required_user_confirmations
    # DatasetSpec status/behavior remains unchanged.
    assert flow.spec.field_status("experimental_design") == FieldStatus.USER_PROVIDED
    assert flow.spec.experimental_design["groups"] == {
        "control": ["S1", "S2", "S3", "S4"]
    }
    assert u.fields["experimental_design"]["status"] == "user_provided"
    assert u.fields["experimental_design"]["requires_confirmation"] is True


def test_dataset_flow_records_diagnostic_when_understanding_build_fails(tmp_path, monkeypatch):
    contract = discover(SKILLS_DIR).get("differential_expression")
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    meta = _write(
        tmp_path / "meta.csv", ["sample", "condition"],
        [["S1", "control"], ["S2", "control"], ["S3", "treated"], ["S4", "treated"]],
    )

    def boom_build(**kwargs):
        raise RuntimeError("boom build")

    monkeypatch.setattr("bioa.agent.dataset_flow.build_data_understanding", boom_build)
    flow = build_dataset_flow(
        {"counts": counts, "group": meta},
        contract=contract,
        param_values={"expression_type": "counts"},
        param_statuses={"expression_type": "user_confirmed"},
        save_dir=tmp_path / "out",
        allow_questions=False,
    )
    assert flow is not None
    assert flow.understanding is None
    assert flow.understanding_path is None
    assert flow.question is None
    assert flow.saved_path and Path(flow.saved_path).is_file()
    assert any(
        "data_understanding build failed" in n and "boom build" in n
        for n in flow.notes
    )
    assert any(
        "data_understanding build failed" in w and "boom build" in w
        for w in flow.spec.warnings
    )
    saved = DatasetSpec.loads(Path(flow.saved_path).read_text(encoding="utf-8"))
    assert saved.dataset_id == flow.spec.dataset_id
    assert any("boom build" in w for w in saved.warnings)


def test_dataset_flow_records_diagnostic_when_understanding_save_fails(tmp_path, monkeypatch):
    contract = discover(SKILLS_DIR).get("differential_expression")
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    meta = _write(
        tmp_path / "meta.csv", ["sample", "condition"],
        [["S1", "control"], ["S2", "control"], ["S3", "treated"], ["S4", "treated"]],
    )

    def boom_save(self, path):
        raise RuntimeError("boom save")

    monkeypatch.setattr(DataUnderstandingResult, "save", boom_save)
    flow = build_dataset_flow(
        {"counts": counts, "group": meta},
        contract=contract,
        param_values={"expression_type": "counts"},
        param_statuses={"expression_type": "user_confirmed"},
        save_dir=tmp_path / "out",
        allow_questions=False,
    )
    assert flow is not None
    assert flow.understanding is not None
    assert flow.understanding_path is None
    assert flow.saved_path and Path(flow.saved_path).is_file()
    under_path = (
        Path(flow.saved_path).parent
        / f"{flow.spec.dataset_id}.understanding.json"
    )
    assert not under_path.exists()
    assert any(
        "data_understanding save failed" in n and "boom save" in n
        for n in flow.notes
    )
    assert any(
        "data_understanding save failed" in w and "boom save" in w
        for w in flow.spec.warnings
    )
    saved = DatasetSpec.loads(Path(flow.saved_path).read_text(encoding="utf-8"))
    assert "understanding_path" not in saved.source_information
    assert any("boom save" in w for w in saved.warnings)
