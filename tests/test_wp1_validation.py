"""WP1 Scientific Validation Framework tests."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from bioa.cli import main
from bioa.core.config import Settings
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.base import (
    SkillStatus,
    contract_hash,
    entrypoint_hash,
    package_hash,
    validate_contract,
)
from bioa.skills.contract import load_contract
from bioa.skills.executor import SkillExecutor
from bioa.skills.registry import discover
from bioa.validation.hash_verification import (
    compute_skill_hashes,
    is_report_stale,
    verify_report_hashes,
)
from bioa.validation.skill_suites import (
    WAVE_A_L1_SPECS,
    SuiteTestResult,
    ValidationExecutionResult,
    run_validation_suite,
)
from bioa.validation.skill_validator import (
    build_validation_report,
    validate_all_skills,
    validate_skill,
    validate_skill_report,
)
from bioa.validation.validation_levels import (
    LEVEL_ORDER,
    ValidationLevel,
    ValidationStatus,
    level_at_least,
    level_definition,
    level_rank,
    parse_level,
)
from bioa.validation.validation_report import (
    VALIDATION_REPORT_SCHEMA_VERSION,
    ValidationReportError,
    load_validation_report,
    parse_validation_report_data,
    validation_report_path,
    write_validation_report,
)

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


@pytest.fixture(scope="module")
def registry():
    return discover(SKILLS_DIR)


def _make_temp_skill(tmp_path: Path, name: str = "mini_skill"):
    skill_dir = tmp_path / "skills" / name
    (skill_dir / "lib").mkdir(parents=True)
    (skill_dir / "lib" / "analysis.R").write_text(
        "run_mini <- function(inputs, params, output_dir) {\n"
        "  png(file.path(output_dir, 'out.png'))\n"
        "  plot(1:3)\n"
        "  dev.off()\n"
        "  invisible(NULL)\n"
        "}\n",
        encoding="utf-8",
    )
    (skill_dir / "skill.md").write_text(
        f"---\n"
        f"name: {name}\n"
        f"version: 0.1.0\n"
        f"language: r\n"
        f"description: temporary validation test skill\n"
        f"entrypoint:\n"
        f"  file: lib/analysis.R\n"
        f"  call: run_mini\n"
        f"inputs:\n"
        f"  properties: {{}}\n"
        f"params:\n"
        f"  properties: {{}}\n"
        f"outputs:\n"
        f"  - artifact: out\n"
        f"    kind: figure\n"
        f"    path: outputs/out.png\n"
        f"---\n\n# {name}\n",
        encoding="utf-8",
    )
    contract = load_contract(skill_dir)
    return skill_dir, contract


def _report_dict(contract, *, level: str = "L0", **overrides):
    hashes = compute_skill_hashes(contract)
    data = {
        "schema_version": VALIDATION_REPORT_SCHEMA_VERSION,
        "skill_name": contract.name,
        "skill_version": contract.version,
        "validation_level": level,
        "validation_status": "validated",
        "validated_at": "2026-12-30T00:00:00Z",
        "contract_hash": hashes["contract_hash"],
        "entrypoint_hash": hashes["entrypoint_hash"],
        "package_hash": hashes["package_hash"],
        "test_suite": [
            {
                "id": "contract",
                "status": "pass",
                "level": "L0",
                "description": "contract parses",
            }
        ],
        "datasets": [],
        "expected_results": {},
        "observed_results": {},
        "tolerances": {},
        "environment": {"python_version": "3.13.13", "r_version": "4.5.3"},
        "reviewer": {"type": "automated", "name": "BioA validation suite"},
        "notes": "test report",
    }
    data.update(overrides)
    return data


def _l2_report_dict(contract):
    data = _report_dict(contract, level="L2")
    data.update(
        {
            "test_suite": [
                {"id": "contract", "status": "pass", "level": "L0"},
                {"id": "functional", "status": "pass", "level": "L1"},
                {"id": "statistical", "status": "pass", "level": "L2"},
            ],
            "datasets": [
                {
                    "id": "fixture",
                    "path": "validation/fixtures/input/counts.csv",
                    "sha256": "sha256:" + "a" * 64,
                    "provenance": "synthetic known-answer dataset",
                }
            ],
            "expected_results": {"n_tested": 10},
            "observed_results": {"n_tested": 10},
            "tolerances": {"logFC_abs": 0.1},
        }
    )
    return data


def _l4_report_dict(contract):
    data = _l2_report_dict(contract)
    data.update(
        {
            "validation_level": "L4",
            "test_suite": [
                {"id": "contract", "status": "pass", "level": "L0"},
                {"id": "functional", "status": "pass", "level": "L1"},
                {"id": "statistical", "status": "pass", "level": "L2"},
                {"id": "external", "status": "pass", "level": "L3"},
                {"id": "expert", "status": "pass", "level": "L4"},
            ],
            "reviewer": {
                "type": "domain_expert",
                "name": "Dr. Test Reviewer",
                "reviewed_at": "2026-12-30T00:00:00Z",
                "notes": "reviewed known limitations",
            },
        }
    )
    return data


# 1. Validation level definitions
def test_validation_level_definitions():
    assert [level.value for level in LEVEL_ORDER] == ["L0", "L1", "L2", "L3", "L4"]
    for level in LEVEL_ORDER:
        info = level_definition(level)
        assert info.level == level
        assert info.name and info.label and info.description
        assert info.minimum_evidence
    assert parse_level("l2") == ValidationLevel.L2
    assert parse_level(ValidationLevel.L3) == ValidationLevel.L3
    assert level_rank("L0") == 0 and level_rank("L4") == 4
    assert level_at_least("L2", "L1")
    assert not level_at_least("L1", "L2")
    assert {s.value for s in ValidationStatus} == {
        "VALID",
        "STALE",
        "FAILED",
        "NOT_VALIDATED",
    }
    with pytest.raises(ValueError):
        parse_level("L9")


# 2. Validation report schema
def test_validation_report_schema_valid_roundtrip(tmp_path):
    _, contract = _make_temp_skill(tmp_path)
    report = parse_validation_report_data(_report_dict(contract))
    assert report.schema_version == VALIDATION_REPORT_SCHEMA_VERSION
    assert report.validation_level == ValidationLevel.L0
    path = tmp_path / "validation" / "validation_report.yaml"
    write_validation_report(path, report)
    loaded = load_validation_report(path)
    assert loaded.skill_name == contract.name
    assert loaded.package_hash == compute_skill_hashes(contract)["package_hash"]
    # A bare (legacy-format) contract_hash is accepted by the report schema.
    bare = _report_dict(contract, contract_hash=contract_hash(contract))
    assert parse_validation_report_data(bare).contract_hash == contract_hash(contract)
    # L2 and L4 schema-valid examples (L4 explicitly expert-reviewed).
    assert parse_validation_report_data(_l2_report_dict(contract)).validation_level == ValidationLevel.L2
    l4 = parse_validation_report_data(_l4_report_dict(contract))
    assert l4.validation_level == ValidationLevel.L4
    assert l4.reviewer.type == "domain_expert"


# 3. Invalid reports
@pytest.mark.parametrize(
    "mutation, message",
    [
        (lambda d: {k: v for k, v in d.items() if k != "skill_name"}, "skill_name"),
        (lambda d: {**d, "schema_version": "bioa.skill_validation/v0"}, "schema_version"),
        (lambda d: {**d, "validation_level": "L9"}, "validation_level"),
        (lambda d: {**d, "entrypoint_hash": "bad"}, "entrypoint_hash"),
        (lambda d: {**d, "package_hash": "sha256:123"}, "package_hash"),
        (lambda d: {**d, "unexpected_field": True}, "unexpected_field"),
        (lambda d: {**d, "validated_at": "not-a-timestamp"}, "validated_at"),
        (
            lambda d: {
                **d,
                "test_suite": [{"id": "contract", "status": "pass", "level": "L0"},
                               {"id": "functional", "status": "fail", "level": "L1"}],
            },
            "failing tests",
        ),
    ],
)
def test_invalid_reports_rejected(tmp_path, mutation, message):
    _, contract = _make_temp_skill(tmp_path)
    data = mutation(_report_dict(contract))
    with pytest.raises(ValidationReportError) as excinfo:
        parse_validation_report_data(data)
    assert message in str(excinfo.value)


def test_invalid_reports_level_promotion_and_l4_reviewer_rules(tmp_path):
    _, contract = _make_temp_skill(tmp_path)
    # L1 claim with only an L0 test must be rejected (no automatic promotion).
    l1_missing = _report_dict(
        contract,
        level="L1",
        test_suite=[{"id": "contract", "status": "pass", "level": "L0"}],
    )
    with pytest.raises(ValidationReportError) as excinfo:
        parse_validation_report_data(l1_missing)
    assert "passing test record at level L1" in str(excinfo.value)

    # L2 claim that skips L1 evidence must be rejected.
    skip_l1 = _l2_report_dict(contract)
    skip_l1["test_suite"] = [
        {"id": "contract", "status": "pass", "level": "L0"},
        {"id": "statistical", "status": "pass", "level": "L2"},
    ]
    with pytest.raises(ValidationReportError) as excinfo:
        parse_validation_report_data(skip_l1)
    assert "level L1" in str(excinfo.value)

    # L2 claim without expected results/tolerances/dataset provenance rejected.
    no_expected = _l2_report_dict(contract)
    no_expected["expected_results"] = {}
    with pytest.raises(ValidationReportError):
        parse_validation_report_data(no_expected)
    no_provenance = _l2_report_dict(contract)
    no_provenance["datasets"] = [{"id": "fixture", "sha256": "sha256:" + "a" * 64}]
    with pytest.raises(ValidationReportError):
        parse_validation_report_data(no_provenance)

    # L4 must never be assigned by an automated reviewer.
    auto_l4 = _l4_report_dict(contract)
    auto_l4["reviewer"] = {"type": "automated", "name": "BioA validation suite"}
    with pytest.raises(ValidationReportError) as excinfo:
        parse_validation_report_data(auto_l4)
    assert "domain-expert" in str(excinfo.value)


# 4. Hash matching
def test_skill_hash_verification_matches_report(tmp_path):
    _, contract = _make_temp_skill(tmp_path)
    hashes = compute_skill_hashes(contract)
    # Existing hash helper semantics are preserved.
    assert hashes["contract_hash"] == "sha256:" + contract_hash(contract)
    assert contract_hash(contract) == hashlib.sha256(
        (contract.dir / "skill.md").read_bytes()
    ).hexdigest()
    assert hashes["entrypoint_hash"] == entrypoint_hash(contract)
    assert hashes["package_hash"] == package_hash(contract)
    assert hashes["entrypoint_hash"].startswith("sha256:")
    assert hashes["package_hash"].startswith("sha256:")

    report = parse_validation_report_data(_report_dict(contract))
    verification = verify_report_hashes(contract, report)
    assert verification.ok and not verification.mismatches
    assert not is_report_stale(contract, report)


# 5. Hash mismatch and stale detection
def test_hash_mismatch_marks_report_stale(tmp_path):
    skill_dir, contract = _make_temp_skill(tmp_path)
    report = parse_validation_report_data(_report_dict(contract))
    report_path = validation_report_path(contract)
    write_validation_report(report_path, report)
    assert validate_skill_report(contract).status == ValidationStatus.VALID

    # Changing the entrypoint changes both entrypoint_hash and package_hash.
    entry = skill_dir / "lib" / "analysis.R"
    entry.write_text(entry.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    stale = validate_skill_report(contract)
    assert stale.status == ValidationStatus.STALE
    assert not stale.ok
    mismatched = {m["field"] for m in stale.hash_checks["mismatches"]}
    assert {"entrypoint_hash", "package_hash"} <= mismatched
    assert any("stale" in issue for issue in stale.issues)
    assert is_report_stale(contract, report)

    # Changing the contract changes contract_hash and package_hash.
    skill_md = skill_dir / "skill.md"
    skill_md.write_text(skill_md.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    contract2 = load_contract(skill_dir)
    stale2 = validate_skill_report(contract2)
    assert stale2.status == ValidationStatus.STALE
    mismatched2 = {m["field"] for m in stale2.hash_checks["mismatches"]}
    assert {"contract_hash", "package_hash"} <= mismatched2

    # Report version identity mismatch is also stale, never VALID.
    data = _report_dict(contract)
    data["skill_version"] = "9.9.9"
    identity_stale = parse_validation_report_data(data)
    result = validate_skill_report(contract, report_path=_write_temp_report(tmp_path, data))
    assert result.status == ValidationStatus.STALE
    assert identity_stale.skill_version == "9.9.9"


def _write_temp_report(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "validation" / "validation_report.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


# 6. Missing report behavior
def test_missing_report_is_not_validated(tmp_path):
    _, contract = _make_temp_skill(tmp_path)
    result = validate_skill_report(contract)
    assert result.status == ValidationStatus.NOT_VALIDATED
    assert not result.ok
    assert "no validation report" in result.issues[0]
    assert result.validation_level is None


def test_only_wave_a_and_de_have_validation_reports(registry):
    results = validate_all_skills(skills_dir=SKILLS_DIR)
    assert len(results) == 27
    by_name = {r.skill_name: r for r in results}
    validated = {name for name, r in by_name.items() if r.status == ValidationStatus.VALID}
    assert validated == {
        "differential_expression",
        "explore_data",
        "normalize_expression",
        "deg_heatmap",
        "enrichment_analysis",
        "gsea_prerank",
    }
    assert by_name["differential_expression"].validation_level == "L2"
    for name in WAVE_A_L1_SPECS:
        assert by_name[name].validation_level == "L1"
    not_validated = [
        name for name, r in by_name.items() if r.status == ValidationStatus.NOT_VALIDATED
    ]
    assert len(not_validated) == 21
    assert all(
        by_name[name].validation_level is None for name in not_validated
    )
    # No report claims L3/L4.
    for result in results:
        assert result.validation_level not in {"L3", "L4"}


# 7. CLI behavior
def test_cli_validate_skill_static_statuses(capsys):
    code = main(["--validate-skill", "differential_expression", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "VALID"
    assert payload["validation_level"] == "L2"
    assert payload["ok"] is True
    assert payload["hash_checks"]["ok"] is True
    assert payload["issues"] == []

    code = main(["--validate-skill", "explore_data"])
    assert code == 0
    text = capsys.readouterr().out
    assert "VALID" in text
    assert "L1" in text
    assert "L2" not in text

    code = main(["--validate-skill", "batch_correction", "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "NOT_VALIDATED"
    assert payload["ok"] is False

    code = main(["--validate-skill", "no_such_skill", "--json"])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "FAILED"
    assert payload["skill_found"] is False


def test_cli_validate_skill_minimum_level(capsys):
    code = main(["--validate-skill", "differential_expression", "--level", "L2", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "VALID"
    assert payload["required_level"] == "L2"

    code = main(["--validate-skill", "explore_data", "--level", "L2", "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "FAILED"
    assert payload["ok"] is False
    assert any("below required L2" in issue for issue in payload["issues"])

    code = main(["--validate-skill", "explore_data", "--level", "L9", "--json"])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "invalid validation level" in payload["error"]


def test_cli_validate_skill_execute_and_report_option(capsys):
    code = main(["--validate-skill", "explore_data", "--validate-skill-execute", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "VALID"
    assert payload["execution"]["performed"] is True
    assert payload["execution"]["passed"] is True
    assert any(
        test["id"] == "l1_functional_execution" and test["status"] == "pass"
        for test in payload["execution"]["tests"]
    )

    code = main(["--validate-skill", "explore_data", "--write-validation-report"])
    assert code == 2
    assert "--validate-skill-execute" in capsys.readouterr().out


def test_cli_reports_stale_skill_as_not_successful(tmp_path, monkeypatch, capsys):
    skill_dir, _ = _make_temp_skill(tmp_path)
    contract = load_contract(skill_dir)
    write_validation_report(validation_report_path(contract), parse_validation_report_data(_report_dict(contract)))
    settings = Settings(
        skills_dir=str(tmp_path / "skills"),
        community_skills_dir=str(tmp_path / "no_community"),
        data_dir=str(tmp_path / "data"),
    )
    monkeypatch.setattr("bioa.cli.get_settings", lambda: settings)

    code = main(["--validate-skill", "mini_skill", "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "VALID"

    entry = skill_dir / "lib" / "analysis.R"
    entry.write_text(entry.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    code = main(["--validate-skill", "mini_skill", "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "STALE"
    assert payload["ok"] is False
    assert payload["hash_checks"]["ok"] is False


# 8. Differential expression known-answer validation
def test_differential_expression_l2_known_answer_validation(registry):
    contract = registry.get("differential_expression")
    result = run_validation_suite(contract)
    assert result.passed, result.errors
    assert result.validation_level == ValidationLevel.L2
    tests = {test.id: test for test in result.tests}
    assert tests["contract"].status == "pass" and tests["contract"].level == ValidationLevel.L0
    assert tests["l1_functional_execution"].status == "pass"
    assert tests["l1_provenance"].status == "pass"
    assert tests["l1_required_inputs_and_error_handling"].status == "pass"
    assert tests["l2_statistical_known_answer"].status == "pass"
    assert tests["l2_reproducibility"].status == "pass"
    assert tests["l2_volcano_renderer_input"].status == "pass"
    assert tests["l2_volcano_renderer_input"].level == ValidationLevel.L2
    assert tests["l2_method_integrity"].status == "pass"
    assert tests["l2_method_integrity"].level == ValidationLevel.L2
    assert all(c["passed"] for c in tests["l2_statistical_known_answer"].checks)
    statistical_names = {c["name"] for c in tests["l2_statistical_known_answer"].checks}
    assert {
        "log2_fold_change_and_direction",
        "pvalue_and_padj_bounds",
        "padj_matches_independent_bh",
        "significant_gene_set",
        "significant_direction_counts",
        "summary_consistent_with_table",
        "required_output_fields",
    } <= statistical_names
    renderer_names = {c["name"] for c in tests["l2_volcano_renderer_input"].checks}
    assert {
        "volcano_required_fields",
        "volcano_point_count",
        "volcano_renderer_input_correspondence",
    } <= renderer_names
    method_names = {c["name"] for c in tests["l2_method_integrity"].checks}
    assert {
        "unsupported_method_rejected",
        "explicit_method_preserved",
    } <= method_names

    observed = result.observed_results
    assert observed["n_tested"] == 20
    assert observed["summary"]["n_significant"] == 10
    assert observed["summary"]["n_up"] == 5
    assert observed["summary"]["n_down"] == 5
    assert observed["summary"]["n_filtered"] == 1
    table = observed["de_result"]
    for gene in ("GUP1", "GUP2", "GUP3", "GUP4", "GUP5"):
        assert table[gene]["logFC"] == pytest.approx(2.0, abs=0.10)
        assert table[gene]["padj"] < 1e-5
    for gene in ("GDOWN1", "GDOWN2", "GDOWN3", "GDOWN4", "GDOWN5"):
        assert table[gene]["logFC"] == pytest.approx(-2.0, abs=0.10)
        assert table[gene]["padj"] < 1e-5
    for gene in [f"GNUL{i:02d}" for i in range(1, 11)]:
        assert abs(table[gene]["logFC"]) <= 0.05
        assert table[gene]["pvalue"] >= 0.5
        assert table[gene]["padj"] >= 0.5
    assert "GLOW1" not in table
    # Dataset + expected-result provenance recorded in the execution result.
    roles = {d.get("role") for d in result.datasets}
    assert {"input", "expected_results"} <= roles
    for dataset in result.datasets:
        assert dataset["sha256"].startswith("sha256:")
        assert dataset.get("provenance")

    report = load_validation_report(validation_report_path(contract))
    assert report.validation_level == ValidationLevel.L2
    assert report.validation_status == "validated"
    assert report.expected_results["n_tested"] == 20
    assert report.observed_results["n_tested"] == 20
    assert report.tolerances["logFC_abs"] == pytest.approx(0.10)
    assert report.tolerances["bh_absolute_tol"] == 0.0
    assert report.tolerances["bh_relative_tol"] == pytest.approx(1e-6)
    assert "L3" in (report.notes or "") and "L4" in (report.notes or "")


# 9. Wave A L1 functional validation
@pytest.mark.parametrize("skill_name", sorted(WAVE_A_L1_SPECS))
def test_wave_a_l1_functional_validation(registry, skill_name):
    contract = registry.get(skill_name)
    result = run_validation_suite(contract)
    assert result.passed, result.errors
    assert result.validation_level == ValidationLevel.L1
    tests = {test.id: test for test in result.tests}
    assert tests["contract"].status == "pass"
    assert tests["l1_functional_execution"].status == "pass"
    assert tests["l1_provenance"].status == "pass"
    assert tests["l1_error_handling"].status == "pass"
    assert all(test.level in {ValidationLevel.L0, ValidationLevel.L1} for test in result.tests)
    assert "L1 functional validation only" in result.notes
    assert "does not prove statistical correctness" in result.notes

    report = load_validation_report(validation_report_path(contract))
    assert report.validation_level == ValidationLevel.L1
    assert report.validation_status == "validated"
    assert report.skill_name == skill_name
    assert not is_report_stale(contract, report)


def test_pca_capabilities_validated_through_existing_skills(registry):
    # There is no standalone PCA Skill; do not create a duplicate.
    assert "pca" not in registry.names()
    explore_report = load_validation_report(validation_report_path(registry.get("explore_data")))
    assert "pca" in explore_report.observed_results["artifacts"]
    assert "PCA capability" in (explore_report.notes or "")
    normalize_report = load_validation_report(
        validation_report_path(registry.get("normalize_expression"))
    )
    assert "normalized_pca" in normalize_report.observed_results["artifacts"]
    assert "PCA capability" in (normalize_report.notes or "")


# Failing scientific tests must never promote a Skill
def test_failing_scientific_test_blocks_promotion(tmp_path):
    skill_dir, contract = _make_temp_skill(tmp_path)
    fixture = skill_dir / "validation" / "fixtures" / "input" / "fixture.csv"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text("gene,logFC\nG1,1.0\n", encoding="utf-8")
    failing_data = _l2_report_dict(contract)
    failing_data["validation_status"] = "validated"
    failing_data["test_suite"][-1]["status"] = "fail"
    with pytest.raises(ValidationReportError) as excinfo:
        parse_validation_report_data(failing_data)
    assert "failing tests" in str(excinfo.value)

    execution = ValidationExecutionResult(
        skill_name=contract.name,
        validation_level=ValidationLevel.L2,
        passed=False,
        tests=[
            SuiteTestResult(
                id="contract", level=ValidationLevel.L0, status="pass",
                description="contract", checks=[{"name": "ok", "passed": True, "detail": ""}],
            ),
            SuiteTestResult(
                id="functional", level=ValidationLevel.L1, status="pass",
                description="functional", checks=[{"name": "ok", "passed": True, "detail": ""}],
            ),
            SuiteTestResult(
                id="statistical", level=ValidationLevel.L2, status="fail",
                description="statistical",
                checks=[{"name": "significant_gene_set", "passed": False, "detail": "mismatch"}],
            ),
        ],
        datasets=[
            {
                "id": "fixture",
                "path": "validation/fixtures/input/fixture.csv",
                "sha256": "sha256:" + hashlib.sha256(fixture.read_bytes()).hexdigest(),
                "provenance": "synthetic fixture",
            }
        ],
        expected_results={"n_tested": 20},
        observed_results={"n_tested": 20},
        tolerances={"logFC_abs": 0.1},
        environment={"python_version": "3.13.13"},
        notes="failed suite",
        errors=["statistical: significant_gene_set: mismatch"],
    )
    report = build_validation_report(contract, execution)
    assert report.validation_status == "failed"
    path = validation_report_path(contract)
    write_validation_report(path, report)
    validated = validate_skill_report(contract)
    assert validated.status == ValidationStatus.FAILED
    assert not validated.ok


# 10. Backward compatibility with existing Skill flows
def test_existing_skill_catalog_and_contracts_unaffected(registry, tmp_path):
    assert len(registry) == 27
    for name in registry.names():
        contract = registry.get(name)
        assert validate_contract(contract) == []
        assert len(contract_hash(contract)) == 64
        assert entrypoint_hash(contract).startswith("sha256:")
        assert package_hash(contract).startswith("sha256:")
    # Validation metadata is optional: skills without a report still load and
    # execute through the regular SkillExecutor path.
    de = tmp_path / "DE_result.csv"
    with de.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", "logFC", "pvalue", "padj"])
        writer.writerow(["g01", 3.0, 0.0001, 0.001])
        writer.writerow(["g02", -2.5, 0.0005, 0.004])
        writer.writerow(["g03", 0.2, 0.8, 0.9])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "compat")
    result = SkillExecutor().run(
        registry.get("visualize_de"),
        inputs={"de_result": de},
        params={"top_n": 2, "lfc_cutoff": 1.0, "padj_cutoff": 0.05},
        workspace=ws,
    )
    assert result.status == SkillStatus.SUCCESS
    assert {a["artifact"] for a in result.artifacts} == {
        "top_genes",
        "viz_summary",
        "top_genes_bar",
    }
    assert result.provenance["skill"] == "visualize_de"


# 11. Dataset and expected-results hash verification
def _dataset_report_skill(tmp_path: Path):
    skill_dir, contract = _make_temp_skill(tmp_path, "dataset_skill")
    fixture = skill_dir / "validation" / "fixtures" / "input" / "counts.csv"
    expected = skill_dir / "validation" / "expected" / "expected_results.yaml"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    expected.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text("gene,ctrl_1,trt_1\nG1,10,20\n", encoding="utf-8")
    expected.write_text("schema_version: bioa.validation_expected/v1\nexpected_results:\n  n: 1\n", encoding="utf-8")
    datasets = [
        {
            "id": "counts",
            "path": "validation/fixtures/input/counts.csv",
            "sha256": "sha256:" + hashlib.sha256(fixture.read_bytes()).hexdigest(),
            "provenance": "synthetic test fixture",
            "role": "input",
        },
        {
            "id": "expected_results",
            "path": "validation/expected/expected_results.yaml",
            "sha256": "sha256:" + hashlib.sha256(expected.read_bytes()).hexdigest(),
            "provenance": "synthetic expected results",
            "role": "expected_results",
        },
    ]
    data = _report_dict(contract, datasets=datasets)
    write_validation_report(
        validation_report_path(contract), parse_validation_report_data(data)
    )
    return skill_dir, contract, fixture, expected, data


def test_static_validation_accepts_unchanged_datasets(tmp_path):
    _, contract, _, _, _ = _dataset_report_skill(tmp_path)
    result = validate_skill_report(contract)
    assert result.status == ValidationStatus.VALID
    assert result.hash_checks["datasets"]["ok"] is True
    assert result.hash_checks["datasets"]["checked"]


def test_modified_fixture_marks_report_stale(tmp_path):
    _, contract, fixture, _, _ = _dataset_report_skill(tmp_path)
    fixture.write_text(fixture.read_text(encoding="utf-8") + "\nG2,30,40\n", encoding="utf-8")
    result = validate_skill_report(contract)
    assert result.status == ValidationStatus.STALE
    assert not result.ok
    assert result.hash_checks["datasets"]["ok"] is False
    assert any("counts" in issue and "hash" in issue.lower() for issue in result.issues)
    assert any("stale" in issue.lower() for issue in result.issues)


def test_modified_expected_results_marks_report_stale(tmp_path):
    _, contract, _, expected, _ = _dataset_report_skill(tmp_path)
    expected.write_text(expected.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    result = validate_skill_report(contract)
    assert result.status == ValidationStatus.STALE
    assert not result.ok
    assert result.hash_checks["datasets"]["ok"] is False
    assert any("expected_results" in issue for issue in result.issues)


def test_missing_dataset_marks_report_stale_not_valid(tmp_path):
    _, contract, fixture, _, _ = _dataset_report_skill(tmp_path)
    fixture.unlink()
    result = validate_skill_report(contract)
    assert result.status == ValidationStatus.STALE
    assert not result.ok
    assert result.hash_checks["datasets"]["ok"] is False
    assert any("missing" in issue.lower() and "counts" in issue for issue in result.issues)


def test_incorrect_recorded_dataset_hash_marks_report_stale(tmp_path):
    skill_dir, contract, fixture, expected, data = _dataset_report_skill(tmp_path)
    bad = json.loads(json.dumps(data))
    bad["datasets"][0]["sha256"] = "sha256:" + "0" * 64
    write_validation_report(
        validation_report_path(contract), parse_validation_report_data(bad)
    )
    result = validate_skill_report(contract)
    assert result.status == ValidationStatus.STALE
    assert not result.ok
    assert result.hash_checks["datasets"]["ok"] is False
    assert any("counts" in issue and "hash" in issue.lower() for issue in result.issues)


def test_dataset_without_recorded_hash_is_not_treated_as_valid(tmp_path):
    skill_dir, contract, fixture, expected, data = _dataset_report_skill(tmp_path)
    no_hash = json.loads(json.dumps(data))
    no_hash["datasets"] = [dict(no_hash["datasets"][0], sha256=None)]
    report = parse_validation_report_data(
        {**no_hash, "datasets": [
            {"id": "counts", "path": "validation/fixtures/input/counts.csv", "provenance": "synthetic test fixture", "role": "input"}
        ]}
    )
    write_validation_report(validation_report_path(contract), report)
    result = validate_skill_report(contract)
    assert result.status == ValidationStatus.STALE
    assert not result.ok
    assert result.hash_checks["datasets"]["ok"] is False
    assert any("sha256" in issue or "hash" in issue.lower() for issue in result.issues)


def test_resource_change_invalidates_validation_report(tmp_path):
    skill_dir, contract = _make_temp_skill(tmp_path, "resource_skill")
    resources = skill_dir / "resources"
    resources.mkdir(parents=True, exist_ok=True)
    gmt = resources / "pathways.gmt"
    gmt.write_text("pathA\tG1\tG2\n", encoding="utf-8")
    data = _report_dict(contract)
    write_validation_report(
        validation_report_path(contract), parse_validation_report_data(data)
    )
    valid = validate_skill_report(contract)
    assert valid.status == ValidationStatus.VALID

    gmt.write_text("pathA\tG1\tG2\tG3\n", encoding="utf-8")
    stale = validate_skill_report(contract)
    assert stale.status == ValidationStatus.STALE
    assert not stale.ok
    fields = {m["field"] for m in stale.hash_checks["mismatches"]}
    assert fields == {"package_hash"}
    assert any("package_hash" in issue and "stale" in issue for issue in stale.issues)
