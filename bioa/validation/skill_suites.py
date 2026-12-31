"""Executable validation suites for BioA Skills (WP1).

* Wave A L1 suites verify discovery/loading, required input handling, successful
  execution, output artifact integrity, error handling, provenance and required
  output schema.  L1 does **not** claim statistical correctness.
* ``differential_expression`` additionally runs an L2 statistical known-answer
  validation against independently derived expectations stored in
  ``skills/differential_expression/validation/expected/expected_results.yaml``.

The suites never modify Skill algorithms or fixtures; they execute the Skill
through the normal ``SkillExecutor`` path in a temporary workspace.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import platform
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from bioa.execution.r_runtime import detect_r_version
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.base import contract_hash, validate_contract
from bioa.skills.contract import SkillContract
from bioa.skills.executor import SkillExecutor
from bioa.validation.validation_levels import ValidationLevel
from bioa.validation.validation_report import (
    expected_dir,
    fixtures_dir,
)

EXPECTED_SCHEMA_VERSION = "bioa.validation_expected/v1"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class ValidationSuiteError(ValueError):
    """Raised when a Skill has no executable validation suite."""


@dataclass
class SuiteTestResult:
    id: str
    level: ValidationLevel | None
    status: str  # pass | fail | skipped
    description: str
    checks: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    duration_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "status": self.status,
            "level": self.level.value if self.level is not None else None,
            "description": self.description,
        }
        if self.checks:
            data["checks"] = self.checks
        if self.details:
            data["details"] = self.details
        if self.duration_s is not None:
            data["duration_s"] = round(self.duration_s, 3)
        return data


@dataclass
class ValidationExecutionResult:
    skill_name: str
    validation_level: ValidationLevel
    passed: bool
    tests: list[SuiteTestResult] = field(default_factory=list)
    datasets: list[dict[str, Any]] = field(default_factory=list)
    expected_results: dict[str, Any] = field(default_factory=dict)
    observed_results: dict[str, Any] = field(default_factory=dict)
    tolerances: dict[str, Any] = field(default_factory=dict)
    environment: dict[str, Any] = field(default_factory=dict)
    notes: str = ""
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_name": self.skill_name,
            "validation_level": self.validation_level.value,
            "passed": self.passed,
            "tests": [t.to_dict() for t in self.tests],
            "datasets": self.datasets,
            "expected_results": self.expected_results,
            "observed_results": self.observed_results,
            "tolerances": self.tolerances,
            "environment": self.environment,
            "notes": self.notes,
            "errors": list(self.errors),
        }


def _check(name: str, passed: bool, detail: str = "") -> dict[str, Any]:
    return {"name": name, "passed": bool(passed), "detail": detail}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _input_fixture_path(contract: SkillContract, filename: str) -> Path:
    return fixtures_dir(contract) / "input" / filename


def _load_expected(contract: SkillContract) -> dict[str, Any]:
    path = expected_dir(contract) / "expected_results.yaml"
    if not path.is_file():
        raise ValidationSuiteError(f"expected results file not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValidationSuiteError(f"expected results must be a mapping: {path}")
    if data.get("schema_version") != EXPECTED_SCHEMA_VERSION:
        raise ValidationSuiteError(
            f"expected results schema_version must be {EXPECTED_SCHEMA_VERSION!r}"
        )
    if not isinstance(data.get("expected_results"), dict):
        raise ValidationSuiteError("expected results file requires expected_results mapping")
    return data


def _dataset_records(
    contract: SkillContract,
    files: dict[str, Path],
    *,
    provenance: str,
    expected_provenance: str | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    contract_dir = contract.dir.resolve()
    for key, path in files.items():
        resolved = Path(path).resolve()
        try:
            rel = resolved.relative_to(contract_dir).as_posix()
        except ValueError:
            rel = str(resolved)
        records.append(
            {
                "id": key,
                "description": f"checked-in deterministic validation fixture input: {resolved.name}",
                "path": rel,
                "sha256": f"sha256:{_sha256_file(resolved)}",
                "provenance": provenance,
                "role": "input",
            }
        )
    expected_path = expected_dir(contract) / "expected_results.yaml"
    if expected_path.is_file():
        records.append(
            {
                "id": "expected_results",
                "description": "independently derived expected results and tolerances",
                "path": expected_path.resolve().relative_to(contract_dir).as_posix(),
                "sha256": f"sha256:{_sha256_file(expected_path)}",
                "provenance": expected_provenance
                or "expected invariants derived from the synthetic fixture design, not from Skill output",
                "role": "expected_results",
            }
        )
    return records


def _environment(contract: SkillContract) -> dict[str, Any]:
    env: dict[str, Any] = {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "r_version": detect_r_version(None),
    }
    if contract.environment is not None:
        env["profile"] = contract.environment.profile
    return env


def _run_skill(
    contract: SkillContract,
    inputs: dict[str, Path],
    params: dict[str, Any],
    work_root: Path,
    run_id: str,
):
    workspace = TaskWorkspace.create(
        work_root, "wp1_validation", contract.name, run_id=run_id
    )
    executor = SkillExecutor()
    result = executor.run(
        contract,
        inputs=inputs,
        params=params,
        workspace=workspace,
    )
    return result, workspace


def _read_table(path: Path) -> tuple[list[str], list[list[str]]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        rows = [row for row in reader if row and any(cell.strip() for cell in row)]
    return header, rows


def _is_number(value: str) -> bool:
    text = str(value).strip()
    if text.lower() in {"", "na", "nan", "null", "none"}:
        return True
    try:
        float(text)
    except ValueError:
        return False
    return True


def _check_output_artifacts(
    contract: SkillContract,
    workspace: TaskWorkspace,
    result,
    expected: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    expected = expected or {}
    artifacts = {str(a.get("artifact")): a for a in result.artifacts}
    checks.append(
        _check(
            "execution_success",
            getattr(result.status, "value", str(result.status)) == "SUCCESS",
            f"status={getattr(result.status, 'value', result.status)} exit_code={result.exit_code}",
        )
    )
    if getattr(result.status, "value", str(result.status)) != "SUCCESS":
        checks.append(
            _check(
                "execution_errors",
                False,
                "; ".join(result.errors or [])[-800:] or (result.stderr or "")[-800:],
            )
        )
        return checks
    if result.warnings:
        checks.append(_check("warnings_recorded", True, "; ".join(result.warnings)[:400]))

    for out in contract.outputs:
        if not out.required and not out.multiple:
            continue
        if out.multiple:
            present = [
                name for name in artifacts
                if name == out.artifact or name.startswith(f"{out.artifact}:")
            ]
            if out.required:
                checks.append(
                    _check(
                        f"artifact_present:{out.artifact}",
                        bool(present),
                        f"artifacts={present}",
                    )
                )
            continue
        entry = artifacts.get(out.artifact)
        checks.append(
            _check(
                f"artifact_present:{out.artifact}",
                entry is not None,
                f"declared path={out.path}",
            )
        )
        path = workspace.root / out.path
        exists = path.is_file()
        size = path.stat().st_size if exists else 0
        checks.append(
            _check(
                f"artifact_nonempty:{out.artifact}",
                exists and size > 0,
                f"path={out.path} size={size}",
            )
        )
        if not exists:
            continue
        if out.kind == "table":
            try:
                header, rows = _read_table(path)
                missing_cols = [c for c in (out.schema.get("columns") or []) if c not in header]
                checks.append(
                    _check(
                        f"table_columns:{out.artifact}",
                        not missing_cols,
                        f"header={header} missing={missing_cols}",
                    )
                )
                bad_types: list[str] = []
                for col, typ in (out.schema.get("types") or {}).items():
                    if typ == "number" and col in header:
                        idx = header.index(col)
                        for lineno, row in enumerate(rows, start=2):
                            if idx < len(row) and not _is_number(row[idx]):
                                bad_types.append(f"{col}@{lineno}={row[idx]!r}")
                                break
                checks.append(
                    _check(
                        f"table_types:{out.artifact}",
                        not bad_types,
                        "; ".join(bad_types) if bad_types else f"rows={len(rows)}",
                    )
                )
            except Exception as exc:  # pragma: no cover - defensive
                checks.append(
                    _check(f"table_columns:{out.artifact}", False, f"{type(exc).__name__}: {exc}")
                )
        elif out.kind == "report" and path.suffix.lower() == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                missing = [k for k in (out.schema.get("required_keys") or []) if k not in data]
                checks.append(
                    _check(
                        f"json_required_keys:{out.artifact}",
                        isinstance(data, dict) and not missing,
                        f"missing={missing}",
                    )
                )
            except Exception as exc:
                checks.append(
                    _check(f"json_required_keys:{out.artifact}", False, f"{type(exc).__name__}: {exc}")
                )
        elif out.kind == "figure":
            raw = path.read_bytes()
            ok = len(raw) > 0
            if path.suffix.lower() == ".png":
                ok = raw.startswith(_PNG_MAGIC) and len(raw) > 1000
            checks.append(
                _check(
                    f"figure_integrity:{out.artifact}",
                    ok,
                    f"path={out.path} size={len(raw)}",
                )
            )

    for rel, columns in (expected.get("table_columns") or {}).items():
        path = workspace.root / rel
        try:
            header, _ = _read_table(path)
            missing = [c for c in columns if c not in header]
            checks.append(
                _check(f"expected_columns:{rel}", not missing, f"missing={missing}")
            )
        except Exception as exc:
            checks.append(_check(f"expected_columns:{rel}", False, f"{type(exc).__name__}: {exc}"))
    for rel, columns in (expected.get("table_columns_include") or {}).items():
        path = workspace.root / rel
        try:
            header, _ = _read_table(path)
            missing = [c for c in columns if c not in header]
            checks.append(
                _check(f"expected_columns:{rel}", not missing, f"missing={missing}")
            )
        except Exception as exc:
            checks.append(_check(f"expected_columns:{rel}", False, f"{type(exc).__name__}: {exc}"))
    for rel, expected_rows in (expected.get("table_row_counts") or {}).items():
        path = workspace.root / rel
        try:
            _, rows = _read_table(path)
            checks.append(
                _check(
                    f"expected_row_count:{rel}",
                    len(rows) == int(expected_rows),
                    f"observed={len(rows)} expected={expected_rows}",
                )
            )
        except Exception as exc:
            checks.append(_check(f"expected_row_count:{rel}", False, f"{type(exc).__name__}: {exc}"))
    for rel in expected.get("figure_files") or []:
        path = workspace.root / rel
        try:
            raw = path.read_bytes()
            ok = raw.startswith(_PNG_MAGIC) and len(raw) > 1000
        except OSError:
            ok = False
            raw = b""
        checks.append(
            _check(f"expected_figure:{rel}", ok, f"size={len(raw)}")
        )

    summary_file = expected.get("summary_file")
    if summary_file:
        path = workspace.root / summary_file
        try:
            summary = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            checks.append(
                _check("summary_readable", False, f"{summary_file}: {type(exc).__name__}: {exc}")
            )
        else:
            invariant_checks = _summary_invariant_checks(
                summary, expected.get("summary_invariants") or {}
            )
            checks.extend(invariant_checks)
    return checks


def _values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return actual is expected if isinstance(expected, bool) else actual == expected
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return math.isclose(float(actual), float(expected), rel_tol=1e-9, abs_tol=1e-9)
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return set(actual) == set(expected) and all(
            _values_equal(actual[k], expected[k]) for k in expected
        )
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        return all(_values_equal(a, e) for a, e in zip(actual, expected))
    return actual == expected


def _summary_invariant_checks(
    summary: dict[str, Any], invariants: dict[str, Any]
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for key, expected in invariants.items():
        actual = summary.get(key)
        checks.append(
            _check(
                f"summary_invariant:{key}",
                _values_equal(actual, expected),
                f"observed={actual!r} expected={expected!r}",
            )
        )
    return checks


def _provenance_checks(
    contract: SkillContract,
    result,
    inputs: dict[str, Path],
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    prov = result.provenance or {}
    checks: list[dict[str, Any]] = []
    checks.append(_check("provenance_present", bool(prov), f"keys={sorted(prov)[:12]}"))
    checks.append(
        _check(
            "provenance_version",
            prov.get("provenance_version") == "bioa.skill_provenance/v1",
            str(prov.get("provenance_version")),
        )
    )
    checks.append(
        _check(
            "provenance_skill_identity",
            prov.get("skill") == contract.name and prov.get("skill_version") == contract.version,
            f"skill={prov.get('skill')!r} version={prov.get('skill_version')!r}",
        )
    )
    checks.append(
        _check(
            "provenance_contract_hash",
            prov.get("contract_sha256") == contract_hash(contract),
            f"recorded={prov.get('contract_sha256')}",
        )
    )
    prov_params = prov.get("params") or {}
    param_mismatches = [
        f"{k}: {prov_params.get(k)!r} != {v!r}"
        for k, v in params.items()
        if prov_params.get(k) != v
    ]
    checks.append(
        _check(
            "provenance_params",
            not param_mismatches,
            "; ".join(param_mismatches) if param_mismatches else f"resolved={sorted(prov_params)}",
        )
    )
    input_hashes = prov.get("input_hashes") or {}
    checks.append(
        _check(
            "provenance_input_hashes",
            set(inputs).issubset(set(input_hashes)) and all(input_hashes.get(k) for k in inputs),
            f"input_hashes={sorted(input_hashes)}",
        )
    )
    output_hashes = prov.get("output_hashes") or {}
    checks.append(
        _check(
            "provenance_output_hashes",
            bool(output_hashes) and all(
                str(a.get("artifact")) in output_hashes for a in result.artifacts
            ),
            f"output_hashes={sorted(output_hashes)}",
        )
    )
    runtime = prov.get("runtime") or {}
    checks.append(
        _check(
            "provenance_runtime",
            isinstance(runtime, dict) and bool(runtime.get("python")),
            f"runtime={runtime}",
        )
    )
    checks.append(
        _check(
            "provenance_timestamps",
            bool(prov.get("started_at")) and bool(prov.get("finished_at")),
            f"started_at={prov.get('started_at')} finished_at={prov.get('finished_at')}",
        )
    )
    lifecycle = prov.get("lifecycle") or []
    stages = [str(step.get("stage")) for step in lifecycle if isinstance(step, dict)]
    checks.append(
        _check(
            "provenance_lifecycle_completed",
            "COMPLETED" in stages,
            f"stages={stages}",
        )
    )
    return checks


def _error_handling_checks(
    contract: SkillContract,
    valid_inputs: dict[str, Path],
    valid_params: dict[str, Any],
    work_root: Path,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    required_keys = [k for k, spec in contract.inputs.items() if spec.required]
    if required_keys:
        bad_inputs = dict(valid_inputs)
        bad_inputs.pop(required_keys[0], None)
        res, ws = _run_skill(
            contract, bad_inputs, valid_params, work_root, "err_missing_input"
        )
        err_text = " ".join(res.errors or [])
        checks.append(
            _check(
                "missing_required_input_rejected",
                getattr(res.status, "value", "") == "FAILED"
                and "missing required input" in err_text
                and not res.artifacts,
                f"status={getattr(res.status, 'value', '')} errors={err_text[:240]}",
            )
        )
        checks.append(
            _check(
                "missing_input_did_not_emit_outputs",
                not any(p.is_file() for p in ws.outputs.rglob("*")),
                f"outputs={[str(p) for p in ws.outputs.rglob('*') if p.is_file()]}",
            )
        )
    else:
        res, ws = _run_skill(contract, {}, valid_params, work_root, "err_no_inputs")
        err_text = " ".join(res.errors or [])
        checks.append(
            _check(
                "precondition_blocks_missing_input",
                getattr(res.status, "value", "") == "FAILED"
                and bool(err_text)
                and not res.artifacts,
                f"status={getattr(res.status, 'value', '')} errors={err_text[:240]}",
            )
        )
    bad_params = dict(valid_params)
    bad_params["__bioa_unknown_param__"] = 1
    res_bad, _ = _run_skill(
        contract, valid_inputs, bad_params, work_root, "err_bad_param"
    )
    err_text = " ".join(res_bad.errors or [])
    checks.append(
        _check(
            "invalid_parameter_rejected",
            getattr(res_bad.status, "value", "") == "FAILED"
            and "unknown param" in err_text,
            f"status={getattr(res_bad.status, 'value', '')} errors={err_text[:240]}",
        )
    )
    return checks


def _contract_checks(contract: SkillContract) -> list[dict[str, Any]]:
    errors = validate_contract(contract)
    entry = contract.dir / contract.entrypoint.file
    return [
        _check("contract_valid", not errors, "; ".join(errors) or "ok"),
        _check(
            "entrypoint_exists",
            entry.is_file(),
            f"{contract.entrypoint.file} (exists={entry.is_file()})",
        ),
        _check("declared_outputs", bool(contract.outputs), f"n={len(contract.outputs)}"),
        _check("declared_inputs", bool(contract.inputs), f"keys={sorted(contract.inputs)}"),
    ]


def _test_status(checks: list[dict[str, Any]]) -> str:
    return "pass" if checks and all(c["passed"] for c in checks) else "fail"


# ---------------------------------------------------------------------------
# Wave A L1 suites
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WaveAL1Spec:
    skill_name: str
    fixtures: dict[str, str]
    params: dict[str, Any]
    notes: str


WAVE_A_L1_SPECS: dict[str, WaveAL1Spec] = {
    "explore_data": WaveAL1Spec(
        skill_name="explore_data",
        fixtures={"counts": "counts.csv", "group": "group.csv"},
        params={"top_variable_genes": 30},
        notes=(
            "L1 functional validation only: verifies execution, outputs, error "
            "handling and provenance; it does not prove statistical correctness. "
            "PCA capability is validated through the explore_data 'pca' output "
            "(there is no standalone PCA Skill in the repository)."
        ),
    ),
    "normalize_expression": WaveAL1Spec(
        skill_name="normalize_expression",
        fixtures={"counts": "counts.csv", "group": "group.csv"},
        params={"method": "tmm_log2cpm", "min_count": 10, "min_samples": 1},
        notes=(
            "L1 functional validation only: verifies execution, outputs, error "
            "handling and provenance; it does not prove statistical correctness. "
            "PCA capability is validated through the normalize_expression "
            "'normalized_pca' output (no standalone PCA Skill exists)."
        ),
    ),
    "deg_heatmap": WaveAL1Spec(
        skill_name="deg_heatmap",
        fixtures={
            "counts": "counts.csv",
            "group": "group.csv",
            "de_result": "DE_result.csv",
        },
        params={
            "top_n": 6,
            "lfc_cutoff": 1.0,
            "padj_cutoff": 0.05,
            "scale": "zscore",
        },
        notes=(
            "L1 functional validation only: verifies execution, outputs, error "
            "handling and provenance; it does not prove statistical correctness."
        ),
    ),
    "enrichment_analysis": WaveAL1Spec(
        skill_name="enrichment_analysis",
        fixtures={"de_result": "DE_result.csv", "gene_sets": "gene_sets.gmt"},
        params={
            "direction": "up",
            "padj_cutoff": 0.05,
            "lfc_cutoff": 1.0,
            "min_gene_set_size": 2,
        },
        notes=(
            "L1 functional validation only: verifies execution, outputs, error "
            "handling and provenance; it does not prove statistical correctness."
        ),
    ),
    "gsea_prerank": WaveAL1Spec(
        skill_name="gsea_prerank",
        fixtures={"de_result": "DE_result.csv", "gene_sets": "gene_sets.gmt"},
        params={"ranking_metric": "signed_logp", "min_gene_set_size": 2},
        notes=(
            "L1 functional validation only: verifies execution, outputs, error "
            "handling and provenance; it does not prove statistical correctness."
        ),
    ),
}


def _suite_wave_a_l1(contract: SkillContract, work_root: Path) -> ValidationExecutionResult:
    try:
        spec = WAVE_A_L1_SPECS[contract.name]
    except KeyError as exc:
        raise ValidationSuiteError(f"no L1 suite configured for {contract.name!r}") from exc
    expected_doc = _load_expected(contract)
    expected_results = expected_doc["expected_results"]
    tolerances = expected_doc.get("tolerances") or {}

    inputs = {
        key: _input_fixture_path(contract, filename)
        for key, filename in spec.fixtures.items()
    }
    datasets = _dataset_records(
        contract,
        inputs,
        provenance=(
            "checked-in deterministic synthetic L1 fixture (not an independent "
            "real-world dataset; expected invariants derived from fixture design)"
        ),
    )

    tests: list[SuiteTestResult] = []
    contract_checks = _contract_checks(contract)
    tests.append(
        SuiteTestResult(
            id="contract",
            level=ValidationLevel.L0,
            status=_test_status(contract_checks),
            description="Skill contract parses and exposes entrypoint/inputs/outputs",
            checks=contract_checks,
        )
    )

    started = time.monotonic()
    try:
        result, workspace = _run_skill(
            contract, inputs, spec.params, work_root, "l1_functional"
        )
    except Exception as exc:
        result, workspace = None, None
        execution_checks = [
            _check("execution_started", False, f"{type(exc).__name__}: {exc}")
        ]
        provenance_checks = [_check("provenance_generated", False, str(exc))]
        error_checks = [
            _check(
                "error_handling_skipped",
                False,
                f"execution could not start: {type(exc).__name__}: {exc}",
            )
        ]
    else:
        execution_checks = _check_output_artifacts(
            contract, workspace, result, expected_results
        )
        provenance_checks = _provenance_checks(
            contract, result, inputs, spec.params
        )
        error_checks = _error_handling_checks(
            contract, inputs, spec.params, work_root
        )
    duration = round(time.monotonic() - started, 3)

    tests.append(
        SuiteTestResult(
            id="l1_functional_execution",
            level=ValidationLevel.L1,
            status=_test_status(execution_checks),
            description=(
                "Required inputs accepted; Skill executes successfully; declared "
                "outputs exist with basic integrity; required output schema and "
                "fixture-derived functional invariants hold"
            ),
            checks=execution_checks,
            duration_s=duration,
        )
    )
    tests.append(
        SuiteTestResult(
            id="l1_provenance",
            level=ValidationLevel.L1,
            status=_test_status(provenance_checks),
            description="Execution emits complete, hash-bound provenance",
            checks=provenance_checks,
        )
    )
    tests.append(
        SuiteTestResult(
            id="l1_error_handling",
            level=ValidationLevel.L1,
            status=_test_status(error_checks),
            description="Missing/blocked inputs and invalid parameters fail cleanly before analysis",
            checks=error_checks,
        )
    )

    observed: dict[str, Any] = {}
    if workspace is not None and result is not None:
        observed = {
            "status": getattr(result.status, "value", str(result.status)),
            "artifacts": sorted(
                str(a.get("artifact")) for a in result.artifacts
            ),
            "summary_file": expected_results.get("summary_file"),
        }
        summary_rel = expected_results.get("summary_file")
        if summary_rel and (workspace.root / summary_rel).is_file():
            try:
                summary = json.loads(
                    (workspace.root / summary_rel).read_text(encoding="utf-8")
                )
            except Exception:
                summary = {}
            observed["summary_values"] = {
                key: summary.get(key)
                for key in (expected_results.get("summary_invariants") or {})
            }
        observed["outputs"] = {
            str(a.get("artifact")): {"path": a.get("path"), "size_bytes": a.get("size_bytes")}
            for a in result.artifacts
        }
        observed["validation_level_label"] = "Functional (L1)"
    else:
        observed = {"status": "EXECUTION_ERROR"}

    passed = all(t.status == "pass" for t in tests)
    errors = [
        f"{test.id}: " + "; ".join(
            f"{c['name']}: {c['detail']}" for c in test.checks if not c["passed"]
        )
        for test in tests
        if test.status != "pass"
    ]
    return ValidationExecutionResult(
        skill_name=contract.name,
        validation_level=ValidationLevel.L1,
        passed=passed,
        tests=tests,
        datasets=datasets,
        expected_results={
            "fixture_id": expected_doc.get("fixture_id"),
            "description": expected_doc.get("description"),
            **expected_results,
        },
        observed_results=observed,
        tolerances=tolerances,
        environment=_environment(contract),
        notes=spec.notes,
        errors=errors,
    )


# ---------------------------------------------------------------------------
# Differential expression L2 known-answer suite
# ---------------------------------------------------------------------------


def _benjamini_hochberg(pvalues: list[float]) -> list[float]:
    n = len(pvalues)
    indexed = sorted(enumerate(pvalues), key=lambda item: item[1])
    adjusted = [1.0] * n
    running_min = 1.0
    for rank in range(n, 0, -1):
        idx, p = indexed[rank - 1]
        value = min(running_min, p * n / rank)
        running_min = value
        adjusted[idx] = min(1.0, value)
    return adjusted


def _volcano_renderer_checks(
    de_path: Path,
    observed_table: dict[str, dict[str, Any]],
    params: dict[str, Any],
    expected_results: dict[str, Any],
) -> list[dict[str, Any]]:
    """Check the Python volcano renderer receives data matching DE_result.csv."""
    checks: list[dict[str, Any]] = []
    try:
        header, rows = _read_table(de_path)
    except Exception as exc:
        return [
            _check("volcano_required_fields", False, f"{type(exc).__name__}: {exc}"),
            _check("volcano_point_count", False, "result table unreadable"),
            _check("volcano_renderer_input_correspondence", False, "result table unreadable"),
        ]
    required = ("gene", "logFC", "pvalue", "padj")
    lower_header = {name.lower() for name in header}
    missing = [name for name in required if name.lower() not in lower_header]
    checks.append(
        _check(
            "volcano_required_fields",
            not missing,
            f"header={header} missing={missing}",
        )
    )
    if missing:
        checks.append(_check("volcano_point_count", False, "required fields missing"))
        checks.append(_check("volcano_renderer_input_correspondence", False, "required fields missing"))
        return checks

    finite_points: list[tuple[str, float, float]] = []
    for gene, rec in observed_table.items():
        try:
            lfc = float(rec["logFC"])
            padj = float(rec["padj"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(lfc) and math.isfinite(padj):
            finite_points.append((gene, lfc, padj))
    expected_n_tested = int(expected_results["n_tested"])
    point_count_ok = (
        len(finite_points) == len(observed_table) == len(rows) == expected_n_tested
    )
    checks.append(
        _check(
            "volcano_point_count",
            point_count_ok,
            f"finite_points={len(finite_points)} table_rows={len(observed_table)} "
            f"csv_rows={len(rows)} expected={expected_n_tested}",
        )
    )

    padj_cut = float(params.get("padj_cutoff", 0.05))
    lfc_cut = float(params.get("lfc_cutoff", 1.0))
    y_cut = -math.log10(max(padj_cut, 1e-300))
    exp_up = exp_down = exp_ns = 0
    for _gene, lfc, padj in finite_points:
        yval = -math.log10(max(padj, 1e-300))
        sig = yval >= y_cut and abs(lfc) >= lfc_cut
        if sig and lfc > 0:
            exp_up += 1
        elif sig and lfc < 0:
            exp_down += 1
        else:
            exp_ns += 1

    try:
        from bioa.presentation.renderer_registry import default_registry

        fig = default_registry().render(
            "volcano",
            de_path,
            style=None,
            params={"padj_cutoff": padj_cut, "lfc_cutoff": lfc_cut},
        )
        meta = fig.metadata or {}
    except Exception as exc:
        checks.append(
            _check(
                "volcano_renderer_input_correspondence",
                False,
                f"renderer failed: {type(exc).__name__}: {exc}",
            )
        )
        return checks
    problems: list[str] = []
    if meta.get("renderer") != "volcano":
        problems.append(f"renderer={meta.get('renderer')!r}")
    source_path = meta.get("source_path")
    if not source_path or Path(str(source_path)).resolve() != de_path.resolve():
        problems.append(f"source_path={source_path!r}")
    expected_meta = {
        "n_points": len(finite_points),
        "n_up": exp_up,
        "n_down": exp_down,
        "n_not_significant": exp_ns,
        "padj_cutoff": padj_cut,
        "lfc_cutoff": lfc_cut,
    }
    for key, expected_value in expected_meta.items():
        actual = meta.get(key)
        if key in ("n_points", "n_up", "n_down", "n_not_significant"):
            try:
                actual_cmp = int(actual)
            except (TypeError, ValueError):
                actual_cmp = None
            expected_cmp = expected_value
        else:
            try:
                actual_cmp = float(actual)
            except (TypeError, ValueError):
                actual_cmp = None
            expected_cmp = expected_value
        if actual_cmp != expected_cmp:
            problems.append(f"{key}: renderer={actual!r} table={expected_value!r}")
    checks.append(
        _check(
            "volcano_renderer_input_correspondence",
            not problems,
            "; ".join(problems)
            or (
                f"source=DE_result.csv n_points={len(finite_points)} "
                f"n_up={exp_up} n_down={exp_down} n_ns={exp_ns}"
            ),
        )
    )
    return checks


def _de_method_integrity_checks(
    contract: SkillContract,
    inputs: dict[str, Path],
    params: dict[str, Any],
    work_root: Path,
    expected_results: dict[str, Any],
) -> list[dict[str, Any]]:
    """Explicitly reject unsupported methods and preserve requested methods."""
    checks: list[dict[str, Any]] = []
    bad_params = dict(params)
    bad_params["method"] = "unsupported_method_xyz"
    res_bad, ws_bad = _run_skill(
        contract, inputs, bad_params, work_root, "l2_unsupported_method"
    )
    err_text = " ".join(res_bad.errors or [])
    bad_outputs = (
        [str(p) for p in ws_bad.outputs.rglob("*") if p.is_file()]
        if ws_bad.outputs.exists()
        else []
    )
    rejected = (
        getattr(res_bad.status, "value", str(res_bad.status)) == "FAILED"
        and "method" in err_text.lower()
        and ("allowed values" in err_text or "not in" in err_text)
        and not res_bad.artifacts
        and not bad_outputs
    )
    checks.append(
        _check(
            "unsupported_method_rejected",
            rejected,
            f"status={getattr(res_bad.status, 'value', res_bad.status)} "
            f"errors={err_text[:240]} artifacts={res_bad.artifacts} outputs={bad_outputs}",
        )
    )

    alt_params = dict(params)
    alt_params["method"] = "edger"
    try:
        res_alt, ws_alt = _run_skill(
            contract, inputs, alt_params, work_root, "l2_method_edger"
        )
    except Exception as exc:
        checks.append(
            _check(
                "explicit_method_preserved",
                False,
                f"execution error: {type(exc).__name__}: {exc}",
            )
        )
        return checks
    status = getattr(res_alt.status, "value", str(res_alt.status))
    ok = status == "SUCCESS"
    detail = f"status={status}"
    if ok:
        try:
            summary = json.loads(
                (ws_alt.outputs / "de_summary.json").read_text(encoding="utf-8")
            )
            _, alt_rows = _read_table(ws_alt.outputs / "DE_result.csv")
            ok = (
                summary.get("method") == "edger"
                and summary.get("requested_method") == "edger"
                and len(alt_rows) == int(expected_results["n_tested"])
            )
            detail = (
                f"method={summary.get('method')!r} "
                f"requested_method={summary.get('requested_method')!r} "
                f"rows={len(alt_rows)}"
            )
        except Exception as exc:
            ok = False
            detail = f"{type(exc).__name__}: {exc}"
    else:
        detail += " errors=" + ("; ".join(res_alt.errors or [])[-240:])
    checks.append(_check("explicit_method_preserved", ok, detail))
    return checks


def _suite_differential_expression(
    contract: SkillContract, work_root: Path
) -> ValidationExecutionResult:
    expected_doc = _load_expected(contract)
    expected_results = expected_doc["expected_results"]
    tolerances = expected_doc.get("tolerances") or {}
    params = dict(expected_doc.get("params") or {})
    if not params:
        raise ValidationSuiteError("expected results file requires params for DE suite")

    inputs = {
        "counts": _input_fixture_path(contract, "counts.csv"),
        "group": _input_fixture_path(contract, "group.csv"),
    }
    datasets = _dataset_records(
        contract,
        inputs,
        provenance=str(expected_doc.get("dataset_provenance") or ""),
        expected_provenance=(
            "Expected statistical results derived analytically from the synthetic "
            "known-answer construction (planted +2 / -2 / 0 log2 fold changes, "
            "balanced libraries); never copied from Skill execution output."
        ),
    )

    tests: list[SuiteTestResult] = []
    contract_checks = _contract_checks(contract)
    tests.append(
        SuiteTestResult(
            id="contract",
            level=ValidationLevel.L0,
            status=_test_status(contract_checks),
            description="Skill contract parses and exposes entrypoint/inputs/outputs",
            checks=contract_checks,
        )
    )

    error_checks = _error_handling_checks(contract, inputs, params, work_root)
    tests.append(
        SuiteTestResult(
            id="l1_required_inputs_and_error_handling",
            level=ValidationLevel.L1,
            status=_test_status(error_checks),
            description="Missing required inputs and invalid parameters fail cleanly",
            checks=error_checks,
        )
    )

    started = time.monotonic()
    result, workspace = _run_skill(contract, inputs, params, work_root, "l2_run_1")
    duration_run1 = round(time.monotonic() - started, 3)

    execution_checks = _check_output_artifacts(contract, workspace, result)
    tests.append(
        SuiteTestResult(
            id="l1_functional_execution",
            level=ValidationLevel.L1,
            status=_test_status(execution_checks),
            description=(
                "Required inputs accepted; Skill executes successfully; declared "
                "outputs exist with basic integrity and required output schema"
            ),
            checks=execution_checks,
            duration_s=duration_run1,
        )
    )

    provenance_checks = _provenance_checks(contract, result, inputs, params)
    tests.append(
        SuiteTestResult(
            id="l1_provenance",
            level=ValidationLevel.L1,
            status=_test_status(provenance_checks),
            description="Execution emits complete, hash-bound provenance",
            checks=provenance_checks,
        )
    )

    statistical_checks: list[dict[str, Any]] = []
    observed_table: dict[str, dict[str, Any]] = {}
    observed_summary: dict[str, Any] = {}
    if getattr(result.status, "value", "") == "SUCCESS":
        de_path = workspace.outputs / "DE_result.csv"
        summary_path = workspace.outputs / "de_summary.json"
        try:
            header, rows = _read_table(de_path)
            observed_summary = json.loads(summary_path.read_text(encoding="utf-8"))
            columns = list(contract.outputs[0].schema.get("columns") or [])
            missing_cols = [c for c in columns if c not in header]
            statistical_checks.append(
                _check(
                    "required_output_fields",
                    not missing_cols,
                    f"header={header} missing={missing_cols}",
                )
            )
            for row in rows:
                rec = dict(zip(header, row))
                gene = rec.get("gene")
                if not gene:
                    continue
                observed_table[gene] = {
                    "logFC": float(rec["logFC"]),
                    "pvalue": float(rec["pvalue"]) if rec.get("pvalue") not in ("", None) else None,
                    "padj": float(rec["padj"]) if rec.get("padj") not in ("", None) else None,
                }
        except Exception as exc:
            statistical_checks.append(
                _check(
                    "result_table_readable",
                    False,
                    f"{type(exc).__name__}: {exc}",
                )
            )
        else:
            up_genes = list(expected_results["up_genes"])
            down_genes = list(expected_results["down_genes"])
            null_genes = list(expected_results["null_genes"])
            filtered_genes = list(expected_results.get("filtered_genes") or [])
            expected_genes = set(up_genes) | set(down_genes) | set(null_genes)
            observed_genes = set(observed_table)
            statistical_checks.append(
                _check(
                    "tested_gene_set",
                    observed_genes == expected_genes,
                    f"missing={sorted(expected_genes - observed_genes)} "
                    f"unexpected={sorted(observed_genes - expected_genes)}",
                )
            )
            statistical_checks.append(
                _check(
                    "filtered_gene_excluded",
                    all(g not in observed_table for g in filtered_genes),
                    f"filtered={filtered_genes}",
                )
            )
            statistical_checks.append(
                _check(
                    "no_duplicate_genes",
                    len(rows) == len(observed_table),
                    f"rows={len(rows)} unique_genes={len(observed_table)}",
                )
            )
            statistical_checks.append(
                _check(
                    "n_tested_matches_expected",
                    len(rows) == int(expected_results["n_tested"]),
                    f"observed={len(rows)} expected={expected_results['n_tested']}",
                )
            )

            lfc_tol = float(tolerances["logFC_abs"])
            null_tol = float(tolerances["null_logFC_abs"])
            targets = expected_results["log2_fold_change_targets"]
            lfc_failures: list[str] = []
            for gene in up_genes:
                obs = observed_table[gene]["logFC"]
                if not (obs > 0 and abs(obs - float(targets["up"])) <= lfc_tol):
                    lfc_failures.append(f"{gene}:{obs:.4f} (expected +{targets['up']} +/- {lfc_tol})")
            for gene in down_genes:
                obs = observed_table[gene]["logFC"]
                if not (obs < 0 and abs(obs - float(targets["down"])) <= lfc_tol):
                    lfc_failures.append(f"{gene}:{obs:.4f} (expected {targets['down']} +/- {lfc_tol})")
            for gene in null_genes:
                obs = observed_table[gene]["logFC"]
                if abs(obs - float(targets["null"])) > null_tol:
                    lfc_failures.append(f"{gene}:{obs:.6g} (expected 0 +/- {null_tol})")
            statistical_checks.append(
                _check(
                    "log2_fold_change_and_direction",
                    not lfc_failures,
                    "; ".join(lfc_failures[:6]) if lfc_failures else "all genes within tolerance",
                )
            )

            de_p_max = float(tolerances["de_pvalue_max"])
            de_padj_max = float(tolerances["de_padj_max"])
            null_p_min = float(tolerances["null_pvalue_min"])
            null_padj_min = float(tolerances["null_padj_min"])
            p_failures: list[str] = []
            below_failures: list[str] = []
            for gene in up_genes + down_genes:
                rec = observed_table[gene]
                p, padj = rec["pvalue"], rec["padj"]
                if p is None or padj is None or not (0.0 <= p <= de_p_max):
                    p_failures.append(f"{gene}: p={p!r} max={de_p_max}")
                if padj is None or not (0.0 <= padj <= de_padj_max):
                    p_failures.append(f"{gene}: padj={padj!r} max={de_padj_max}")
            for gene in null_genes:
                rec = observed_table[gene]
                p, padj = rec["pvalue"], rec["padj"]
                if p is None or not (null_p_min <= p <= 1.0):
                    p_failures.append(f"{gene}: p={p!r} min={null_p_min}")
                if padj is None or not (null_padj_min <= padj <= 1.0):
                    p_failures.append(f"{gene}: padj={padj!r} min={null_padj_min}")
            statistical_checks.append(
                _check(
                    "pvalue_and_padj_bounds",
                    not p_failures,
                    "; ".join(p_failures[:6]) if p_failures else "all bounds satisfied",
                )
            )

            # Independent BH recomputation from the observed p-value column.
            ordered_genes = [g for g in observed_table]
            pvalues = [float(observed_table[g]["pvalue"]) for g in ordered_genes]
            recomputed = _benjamini_hochberg(pvalues)
            rel_tol = float(tolerances.get("bh_relative_tol", 1e-6))
            abs_tol = float(tolerances.get("bh_absolute_tol", 1e-300))
            bh_failures: list[str] = []
            max_rel_diff = 0.0
            for gene, bh_value in zip(ordered_genes, recomputed):
                obs_padj = observed_table[gene]["padj"]
                if obs_padj is None or not math.isclose(
                    obs_padj, bh_value, rel_tol=rel_tol, abs_tol=abs_tol
                ):
                    bh_failures.append(f"{gene}: observed={obs_padj!r} recomputed={bh_value!r}")
                if bh_value > 0 and obs_padj is not None:
                    max_rel_diff = max(
                        max_rel_diff, abs(obs_padj - bh_value) / abs(bh_value)
                    )
            statistical_checks.append(
                _check(
                    "padj_matches_independent_bh",
                    not bh_failures and len(recomputed) == len(observed_table),
                    "; ".join(bh_failures[:6])
                    or f"max_relative_difference={max_rel_diff:.3g}",
                )
            )

            padj_cut = float(params.get("padj_cutoff", 0.05))
            lfc_cut = float(params.get("lfc_cutoff", 1.0))
            significant = {
                gene
                for gene, rec in observed_table.items()
                if rec["padj"] is not None
                and math.isfinite(rec["padj"])
                and rec["padj"] < padj_cut
                and abs(rec["logFC"]) > lfc_cut
            }
            expected_sig = set(up_genes) | set(down_genes)
            significant_up = {
                g for g in significant if observed_table[g]["logFC"] > 0
            }
            significant_down = {
                g for g in significant if observed_table[g]["logFC"] < 0
            }
            statistical_checks.append(
                _check(
                    "significant_gene_set",
                    significant == expected_sig,
                    f"missing={sorted(expected_sig - significant)} "
                    f"unexpected={sorted(significant - expected_sig)}",
                )
            )
            statistical_checks.append(
                _check(
                    "significant_direction_counts",
                    significant_up == set(up_genes)
                    and significant_down == set(down_genes)
                    and len(up_genes) == int(expected_results["n_up"])
                    and len(down_genes) == int(expected_results["n_down"]),
                    f"up={len(significant_up)} down={len(significant_down)} "
                    f"expected up={expected_results['n_up']} down={expected_results['n_down']}",
                )
            )

            # Summary must agree with the result table and declared invariants.
            summary_failures: list[str] = []
            expected_summary = {
                "method": expected_results.get("method", "limma"),
                "contrast": expected_results.get("contrast", "treated_vs_control"),
                "expression_type": expected_results.get("expression_type", "counts"),
                "inference_type": expected_results.get("inference_type", "confirmatory"),
                "n_tested": len(rows),
                "n_significant": len(significant),
                "n_up": len(significant_up),
                "n_down": len(significant_down),
                "n_filtered": int(expected_results.get("n_filtered", 0)),
                "padj_cutoff": padj_cut,
                "lfc_cutoff": lfc_cut,
                "fdr_method": "BH",
                "fdr_scope": "within_contrast_bh",
            }
            for key, expected_val in expected_summary.items():
                if not _values_equal(observed_summary.get(key), expected_val):
                    summary_failures.append(
                        f"{key}: observed={observed_summary.get(key)!r} expected={expected_val!r}"
                    )
            for key in ("treatment", "control"):
                if not observed_summary.get(key):
                    summary_failures.append(f"{key} missing")
            statistical_checks.append(
                _check(
                    "summary_consistent_with_table",
                    not summary_failures,
                    "; ".join(summary_failures) or "all summary fields agree",
                )
            )
            png_ok = False
            png_path = workspace.outputs / "volcano.png"
            if png_path.is_file():
                raw = png_path.read_bytes()
                png_ok = raw.startswith(_PNG_MAGIC) and len(raw) > 1000
            statistical_checks.append(
                _check(
                    "volcano_figure_present",
                    png_ok,
                    f"path={png_path} size={png_path.stat().st_size if png_path.is_file() else 0}",
                )
            )
    else:
        statistical_checks.append(
            _check(
                "execution_success_required",
                False,
                "; ".join(result.errors or [])[-600:] or (result.stderr or "")[-600:],
            )
        )

    tests.append(
        SuiteTestResult(
            id="l2_statistical_known_answer",
            level=ValidationLevel.L2,
            status=_test_status(statistical_checks),
            description=(
                "Known-answer statistical validation: log2 fold changes, "
                "direction, p-value/padj bounds, independent BH adjustment, "
                "significant gene set, summary consistency and output structure"
            ),
            checks=statistical_checks,
        )
    )

    if getattr(result.status, "value", "") == "SUCCESS":
        renderer_checks = _volcano_renderer_checks(
            workspace.outputs / "DE_result.csv",
            observed_table,
            params,
            expected_results,
        )
        method_checks = _de_method_integrity_checks(
            contract, inputs, params, work_root, expected_results
        )
    else:
        renderer_checks = [
            _check("volcano_required_fields", False, "first run failed"),
            _check("volcano_point_count", False, "first run failed"),
            _check("volcano_renderer_input_correspondence", False, "first run failed"),
        ]
        method_checks = [
            _check("unsupported_method_rejected", False, "first run failed"),
            _check("explicit_method_preserved", False, "first run failed"),
        ]
    tests.append(
        SuiteTestResult(
            id="l2_volcano_renderer_input",
            level=ValidationLevel.L2,
            status=_test_status(renderer_checks),
            description=(
                "Volcano renderer input: required plot fields (gene, logFC, "
                "pvalue, padj), point count equals result table rows, and "
                "renderer up/down/NS counts correspond to DE_result.csv"
            ),
            checks=renderer_checks,
        )
    )
    tests.append(
        SuiteTestResult(
            id="l2_method_integrity",
            level=ValidationLevel.L2,
            status=_test_status(method_checks),
            description=(
                "Statistical method integrity: unsupported method requests are "
                "explicitly rejected without outputs, and an explicitly "
                "requested supported method is preserved (no silent substitution)"
            ),
            checks=method_checks,
        )
    )

    # Deterministic reproducibility: second independent run must be byte-identical.
    repro_checks: list[dict[str, Any]] = []
    if getattr(result.status, "value", "") == "SUCCESS":
        try:
            result2, workspace2 = _run_skill(
                contract, inputs, params, work_root, "l2_run_2"
            )
        except Exception as exc:
            repro_checks.append(
                _check("second_run_started", False, f"{type(exc).__name__}: {exc}")
            )
        else:
            ok2 = getattr(result2.status, "value", "") == "SUCCESS"
            repro_checks.append(
                _check(
                    "second_run_success",
                    ok2,
                    f"status={getattr(result2.status, 'value', '')}",
                )
            )
            if ok2:
                for rel in ("outputs/DE_result.csv", "outputs/de_summary.json"):
                    first = workspace.root / rel
                    second = workspace2.root / rel
                    same = (
                        first.is_file()
                        and second.is_file()
                        and first.read_bytes() == second.read_bytes()
                    )
                    repro_checks.append(
                        _check(
                            f"byte_identical:{rel}",
                            same,
                            f"first={first.stat().st_size if first.is_file() else None} "
                            f"second={second.stat().st_size if second.is_file() else None}",
                        )
                    )
    else:
        repro_checks.append(
            _check("first_run_success_required", False, "first run failed")
        )
    tests.append(
        SuiteTestResult(
            id="l2_reproducibility",
            level=ValidationLevel.L2,
            status=_test_status(repro_checks),
            description="Fixed-seed deterministic re-run produces byte-identical statistical outputs",
            checks=repro_checks,
        )
    )

    observed = {
        "status": getattr(result.status, "value", str(result.status)),
        "artifacts": sorted(str(a.get("artifact")) for a in result.artifacts),
        "n_tested": len(observed_table),
        "de_result": {
            gene: {
                "logFC": rec["logFC"],
                "pvalue": rec["pvalue"],
                "padj": rec["padj"],
            }
            for gene, rec in observed_table.items()
        },
        "summary": {
            key: observed_summary.get(key)
            for key in (
                "method",
                "contrast",
                "treatment",
                "control",
                "expression_type",
                "inference_type",
                "n_tested",
                "n_significant",
                "n_up",
                "n_down",
                "n_filtered",
                "padj_cutoff",
                "lfc_cutoff",
            )
        },
        "validation_level_label": "Statistically validated (L2)",
    }

    passed = all(t.status == "pass" for t in tests)
    errors = [
        f"{test.id}: " + "; ".join(
            f"{c['name']}: {c['detail']}" for c in test.checks if not c["passed"]
        )
        for test in tests
        if test.status != "pass"
    ]
    return ValidationExecutionResult(
        skill_name=contract.name,
        validation_level=ValidationLevel.L2,
        passed=passed,
        tests=tests,
        datasets=datasets,
        expected_results={
            "fixture_id": expected_doc.get("fixture_id"),
            "description": expected_doc.get("description"),
            **expected_results,
        },
        observed_results=observed,
        tolerances=tolerances,
        environment=_environment(contract),
        notes=(
            "L2 statistical known-answer validation on a deterministic synthetic "
            "counts dataset with independently derived expectations. No L3 "
            "independent real-world dataset validation and no L4 domain-expert "
            "review has been performed; the report must not be read as L3/L4."
        ),
        errors=errors,
    )


SUITE_RUNNERS: dict[str, Callable[[SkillContract, Path], ValidationExecutionResult]] = {
    "differential_expression": _suite_differential_expression,
    **{name: _suite_wave_a_l1 for name in WAVE_A_L1_SPECS},
}


def has_validation_suite(skill_name: str) -> bool:
    return skill_name in SUITE_RUNNERS


def suite_skills() -> list[str]:
    return sorted(SUITE_RUNNERS)


def run_validation_suite(
    contract: SkillContract,
    *,
    work_root: str | Path | None = None,
) -> ValidationExecutionResult:
    runner = SUITE_RUNNERS.get(contract.name)
    if runner is None:
        raise ValidationSuiteError(
            f"no executable validation suite for skill {contract.name!r}; "
            f"available: {suite_skills()}"
        )
    if work_root is None:
        with tempfile.TemporaryDirectory(prefix="bioa_validation_") as tmp:
            return runner(contract, Path(tmp))
    root = Path(work_root)
    root.mkdir(parents=True, exist_ok=True)
    return runner(contract, root)
