"""Tests for Phase 1: data standardization & adapter engine."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from bioa.data import (
    DataAdapter,
    DataInterviewer,
    DataProfiler,
    DataSemanticError,
    DatasetSpec,
    FieldStatus,
    get_profile,
    list_profiles,
    validate_dataset_spec,
)
from bioa.data.table_io import read_any_table


def _write(path: Path, header: list[str], rows: list[list[str]], delimiter: str = ",") -> Path:
    path.write_text(
        "\n".join([delimiter.join(header)] + [delimiter.join(r) for r in rows]) + "\n",
        encoding="utf-8",
    )
    return path


def _write_xlsx(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    """Create a minimal valid .xlsx using only zipfile + XML strings."""
    all_rows = [header] + rows
    sheet_rows = []
    for r_idx, row in enumerate(all_rows, start=1):
        cells = []
        for c_idx, value in enumerate(row):
            col = chr(ord("A") + c_idx)
            cells.append(f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{value}</t></is></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return path


COUNTS_HEADER = ["gene", "S1", "S2", "S3", "S4"]
COUNTS_ROWS = [
    ["TP53", "100", "120", "5", "8"],
    ["EGFR", "50", "60", "200", "210"],
    ["MYC", "300", "310", "80", "90"],
    ["ACTB", "1000", "1100", "950", "980"],
]


# ---------------------------------------------------------------- profiles
def test_standard_profiles_registered_and_aliases():
    names = {p.name for p in list_profiles()}
    required = {
        "counts_matrix", "expression_matrix", "sample_metadata", "de_result",
        "gene_list", "survival_data", "clinical_table", "enrichment_result",
    }
    assert required <= names
    # legacy aliases resolve to the canonical profile
    assert get_profile("sample_group_table").name == "sample_metadata"
    assert get_profile("de_result_table").name == "de_result"
    assert get_profile("profile:counts_matrix").name == "counts_matrix"
    with pytest.raises(KeyError):
        get_profile("no_such_profile")


# ------------------------------------------------------------- dataset spec
def test_dataset_spec_tracks_epistemic_status_and_roundtrips(tmp_path):
    spec = DatasetSpec()
    spec.set_inferred("expression_scale", "counts", confidence=0.6)
    assert spec.field_status("expression_scale") == FieldStatus.SYSTEM_INFERRED
    assert "expression_scale" in spec.requires_confirmation()
    spec.confirm("expression_scale", "counts")
    assert spec.is_confirmed("expression_scale")
    assert "expression_scale" not in spec.requires_confirmation()

    spec.set_user_provided("experimental_design", {"groups": {"Drug": ["S1", "S2"], "Ctrl": ["S3", "S4"]}})
    spec.set_inferred("data_type", "counts_matrix")
    path = spec.save(tmp_path / "spec.json")
    loaded = DatasetSpec.loads(path.read_text(encoding="utf-8"))
    assert loaded.expression_scale == "counts"
    assert loaded.experimental_design["groups"]["Drug"] == ["S1", "S2"]
    assert loaded.field_status("expression_scale") == FieldStatus.USER_CONFIRMED
    assert loaded.field_status("experimental_design") == FieldStatus.USER_PROVIDED


def test_dataset_spec_rejects_unknown_status_and_scale():
    spec = DatasetSpec()
    with pytest.raises(KeyError):
        spec.set_inferred("not_a_field", 1)
    with pytest.raises(ValueError):
        DatasetSpec(expression_scale="bogus")


# ----------------------------------------------------------------- profiler
def test_profiler_detects_counts_matrix_and_scale_evidence(tmp_path):
    path = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    result = DataProfiler().inspect(path)
    assert result.orientation == "features_x_samples"
    assert result.feature_column == "gene"
    assert result.sample_columns == ["S1", "S2", "S3", "S4"]
    assert result.all_integer is True
    assert result.has_negative is False
    assert result.expression_scale_hint == "counts_like"
    assert result.data_type == "counts_matrix"
    assert result.gene_id_type == "symbol"


def test_profiler_detects_non_count_and_negative_matrices(tmp_path):
    tpm = _write(
        tmp_path / "tpm.csv", COUNTS_HEADER,
        [["TP53", "12.5", "13.1", "0.4", "0.6"], ["EGFR", "2.5", "3.1", "20.4", "21.6"],
         ["MYC", "30.1", "31.2", "8.4", "9.1"], ["ACTB", "100.5", "110.2", "95.4", "98.1"]],
    )
    res = DataProfiler().inspect(tpm)
    assert res.expression_scale_hint == "log_like" or res.expression_scale_hint == "continuous_nonnegative"
    assert res.all_integer is False
    neg = _write(
        tmp_path / "log.csv", COUNTS_HEADER,
        [["TP53", "-1.5", "2.1", "0.4", "0.6"], ["EGFR", "2.5", "-3.1", "2.4", "1.6"]],
    )
    res2 = DataProfiler().inspect(neg)
    assert res2.has_negative is True
    assert res2.expression_scale_hint == "log_or_normalized"


def test_profiler_detects_transposed_and_duplicate_and_missing(tmp_path):
    transposed = _write(
        tmp_path / "t.tsv",
        ["sample", "TP53", "EGFR", "MYC"],
        [["S1", "100", "50", "300"], ["S2", "120", "60", "310"], ["S3", "5", "200", "80"]],
        delimiter="\t",
    )
    res = DataProfiler().inspect(transposed)
    assert res.orientation == "samples_x_features"
    assert res.format == "tsv"

    dup = _write(
        tmp_path / "dup.csv", COUNTS_HEADER,
        [["TP53", "100", "120", "5", "8"], ["TP53", "10", "20", "1", "2"], ["EGFR", "50", "", "200", "210"]],
    )
    res2 = DataProfiler().inspect(dup)
    assert res2.duplicate_feature_ids == 1
    assert res2.missing_cells == 1
    assert any(i["code"] == "duplicate_feature_ids" for i in res2.issues)


def test_profiler_gene_id_types(tmp_path):
    ens = _write(tmp_path / "ens.csv", COUNTS_HEADER, [["ENSG00000141510", "1", "2", "3", "4"]])
    assert DataProfiler().inspect(ens).gene_id_type == "ensembl"
    ent = _write(tmp_path / "ent.csv", COUNTS_HEADER, [["7157", "1", "2", "3", "4"]])
    assert DataProfiler().inspect(ent).gene_id_type == "entrez"


def test_profiler_tables_de_metadata_survival_gene_list(tmp_path):
    de = _write(tmp_path / "de.csv", ["gene", "log2FC", "p-value", "FDR"],
                [["TP53", "1.5", "0.001", "0.01"], ["EGFR", "-2.0", "0.0001", "0.002"]])
    res = DataProfiler().inspect(de)
    assert res.orientation == "table"
    assert res.data_type == "de_result"
    names = [c["name"] for c in res.candidate_profiles]
    assert names[0] == "de_result"

    meta = _write(tmp_path / "meta.csv", ["sample", "condition"],
                  [["S1", "drug"], ["S2", "drug"], ["S3", "control"], ["S4", "control"]])
    res2 = DataProfiler().inspect(meta)
    assert [c["name"] for c in res2.candidate_profiles][0] == "sample_metadata"

    surv = _write(tmp_path / "surv.csv", ["sample", "OS.time", "OS.status"],
                  [["S1", "10", "1"], ["S2", "20", "0"], ["S3", "15", "1"]])
    res3 = DataProfiler().inspect(surv)
    assert "survival_data" == res3.data_type

    gl = _write(tmp_path / "genes.csv", ["symbol"], [["TP53"], ["EGFR"], ["MYC"]])
    res4 = DataProfiler().inspect(gl)
    assert res4.data_type == "gene_list"


# ------------------------------------------------------------------ adapter
@pytest.mark.parametrize("fmt", ["csv", "tsv", "xlsx"])
def test_adapter_csv_tsv_xlsx_materialize_same_standard_input(tmp_path, fmt):
    if fmt == "csv":
        src = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    elif fmt == "tsv":
        src = _write(tmp_path / "counts.tsv", COUNTS_HEADER, COUNTS_ROWS, delimiter="\t")
    else:
        src = _write_xlsx(tmp_path / "counts.xlsx", COUNTS_HEADER, COUNTS_ROWS)
    before = src.read_bytes()
    # Header present -> CSV/TSV no ops; XLSX read to canonical CSV output.
    if fmt == "xlsx":
        header, rows = read_any_table(src)
        assert header == COUNTS_HEADER and rows[0][0] == "TP53"
    adapter = DataAdapter()
    proposal = adapter.propose(src, "counts_matrix")
    assert proposal["target_profile"] == "counts_matrix"
    assert proposal["requires_confirmation"] is False, proposal["confirmation_reasons"]
    transformed = adapter.transform(src, proposal)
    report = adapter.validate(transformed, "counts_matrix")
    assert report["ok"] is True, report["issues"]
    out = adapter.materialize(transformed, tmp_path / "out")
    assert Path(out["output_path"]).is_file()
    std_header, std_rows = read_any_table(out["output_path"])
    assert std_header == COUNTS_HEADER
    assert std_rows == COUNTS_ROWS
    record = json.loads(Path(out["record_path"]).read_text(encoding="utf-8"))
    assert record["target_profile"] == "counts_matrix"
    assert record["confirmed"] is True
    assert record["source_sha256"]
    assert src.read_bytes() == before  # original untouched


def test_adapter_transposes_renames_and_dedupes(tmp_path):
    src = _write(
        tmp_path / "messy.csv",
        ["SampleID", "GeneName", "TP53", "EGFR"],
        [["S1", "a", "100", "50"], ["S2", "b", "120", "60"], ["S3", "c", "5", "200"]],
    )
    # This resembles samples×features with an extra metadata column. Build a
    # clean transposed example instead.
    transposed = _write(
        tmp_path / "transposed.csv",
        ["sample", "TP53", "EGFR", "MYC"],
        [["S1", "100", "50", "300"], ["S2", "120", "60", "310"], ["S3", "5", "200", "80"]],
    )
    adapter = DataAdapter()
    proposal = adapter.propose(transposed, "counts_matrix")
    assert any(op["op"] == "transpose_table" for op in proposal["operations"])
    out = adapter.materialize(adapter.transform(transposed, proposal), tmp_path / "o1")
    header, rows = read_any_table(out["output_path"])
    assert header == ["gene", "S1", "S2", "S3"]
    assert rows[0] == ["TP53", "100", "120", "5"]

    dup = _write(
        tmp_path / "dup.csv", COUNTS_HEADER,
        [["TP53", "100", "120", "5", "8"], ["TP53", "10", "20", "1", "2"], ["EGFR", "50", "60", "200", "210"]],
    )
    proposal2 = adapter.propose(dup, "counts_matrix")
    assert any(op["op"] == "dedupe_first_column_sum" for op in proposal2["operations"])
    transformed = adapter.transform(dup, proposal2)
    assert any(row[0] == "TP53" and row[1] == "110" for row in transformed["rows"])
    assert len({row[0] for row in transformed["rows"]}) == len(transformed["rows"])


def test_adapter_never_changes_expression_scale_and_requires_confirmation(tmp_path):
    tpm = _write(
        tmp_path / "tpm.csv", COUNTS_HEADER,
        [["TP53", "12.5", "13.1", "0.4", "0.6"], ["EGFR", "2.5", "3.1", "20.4", "21.6"]],
    )
    adapter = DataAdapter()
    proposal = adapter.propose(tpm, "counts_matrix")
    assert proposal["requires_confirmation"] is True
    assert proposal["scale_semantics"]["scale_changed"] is False
    # No operation may change numeric values
    for op in proposal["operations"]:
        assert op["op"] not in {"log_transform", "scale_values", "round_values"}
    with pytest.raises(DataSemanticError):
        adapter.transform(tpm, proposal)
    proposal["confirmed"] = True  # explicit confirmation still does not alter values
    transformed = adapter.transform(tpm, proposal)
    assert transformed["rows"][0][1] == "12.5"
    report = adapter.validate(transformed, "counts_matrix")
    assert report["ok"] is False
    assert any(i["code"] == "non_count_values" for i in report["issues"])

    # Explicit user-declared non-counts scale targeting counts profile is flagged
    proposal2 = adapter.propose(tpm, "counts_matrix", confirmed_scale="tpm")
    assert proposal2["requires_confirmation"] is True


def test_adapter_table_profile_renames_alias_columns(tmp_path):
    meta = _write(tmp_path / "meta.csv", ["SampleID", "Treatment"],
                  [["S1", "drug"], ["S2", "drug"], ["S3", "control"], ["S4", "control"]])
    adapter = DataAdapter()
    proposal = adapter.propose(meta, "sample_metadata")
    assert proposal["requires_confirmation"] is False, proposal["confirmation_reasons"]
    transformed = adapter.transform(meta, proposal)
    assert transformed["header"] == ["sample", "group"]
    report = adapter.validate(transformed, "sample_metadata")
    assert report["ok"] is True, report["issues"]

    missing = _write(tmp_path / "bad_meta.csv", ["foo", "bar"], [["1", "2"], ["3", "4"]])
    proposal_bad = adapter.propose(missing, "sample_metadata")
    assert proposal_bad["requires_confirmation"] is True


def test_validate_dataset_spec_blocks_unconfirmed_critical_fields(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    spec = DatasetSpec()
    from bioa.data.dataset_spec import DatasetFile

    spec.files = [DatasetFile.from_path(counts, role="counts")]
    spec.set_inferred("data_type", "counts_matrix")
    spec.set_inferred("expression_scale", "counts")
    report = validate_dataset_spec(spec, "counts_matrix")
    assert report.ok is False
    assert any(i.code == "expression_scale_unconfirmed" for i in report.issues)
    spec.confirm("expression_scale", "counts")
    report2 = validate_dataset_spec(spec, "counts_matrix")
    assert report2.ok is True, report2.issues


# ---------------------------------------------------------------- interview
def test_interviewer_asks_scale_then_method_compatibility_one_at_a_time(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    result = DataProfiler().inspect(counts)
    spec = DatasetSpec()
    interviewer = DataInterviewer(spec, target_profile="counts_matrix")
    interviewer.apply_profile_result(result)
    # Profiler hints are inferred, not confirmed
    assert spec.field_status("expression_scale") == FieldStatus.SYSTEM_INFERRED
    q1 = interviewer.next_question()
    assert q1 is not None
    assert q1.field == "experimental_design"
    interviewer.answer(q1.id, "S1,S2=drug; S3,S4=control")
    assert spec.experimental_design["groups"] == {"drug": ["S1", "S2"], "control": ["S3", "S4"]}
    assert spec.field_status("experimental_design") == FieldStatus.USER_PROVIDED
    q2 = interviewer.next_question()
    assert q2 is not None and q2.field == "expression_scale"
    msg = interviewer.answer(q2.id, "tpm")
    assert "不适合" in msg and "limma" in msg
    assert spec.expression_scale == "tpm"
    assert spec.field_status("expression_scale") == FieldStatus.USER_CONFIRMED
    # User may not be asked again once answered
    assert interviewer.next_question() is None


def test_interviewer_method_compatibility_question_and_answers(tmp_path):
    counts = _write(tmp_path / "counts.csv", COUNTS_HEADER, COUNTS_ROWS)
    spec = DatasetSpec()
    interviewer = DataInterviewer(spec, target_profile="counts_matrix")
    interviewer.apply_profile_result(DataProfiler().inspect(counts))
    interviewer.answer("experimental_design", "drug: S1 S2; control: S3 S4")
    interviewer.answer("expression_scale", "tpm")
    spec.source_information["requested_method"] = "deseq2"
    q = interviewer.next_question()
    assert q is not None and q.id == "method_compatibility"
    assert any(o["value"] == "switch_to_limma" for o in q.options)
    interviewer.answer("method_compatibility", "switch_to_limma")
    assert spec.source_information["requested_method"] == "limma"
    assert interviewer.next_question() is None
