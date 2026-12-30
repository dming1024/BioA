"""Unified Skill execution interface and lifecycle (Roadmap Phase 2).

Every skill is a declarative contract (``skill.md``) executed by fixed code.
This module defines:

* ``LifecycleStage`` — DISCOVERED → REGISTERED → CONTRACT_VALIDATED →
  INPUT_VALIDATED → READY → RUNNING → OUTPUT_VALIDATION → COMPLETED | FAILED;
* ``SkillResult`` — unified result object (status / outputs / metrics /
  warnings / errors / provenance);
* ``BaseSkill`` — abstract execution interface
  (``validate_inputs``, ``validate_parameters``, ``execute``,
  ``validate_outputs``, ``get_result``);
* ``DeclarativeSkill`` — adapter that runs an existing R skill contract via
  the thin runner, so legacy skills satisfy the interface without rewriting.

Skills do not depend on the TUI or LLM to run.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from bioa.core.errors import diagnose_failure
from bioa.validation.verdict import build_verdict
from bioa.skills.contract import (
    SkillContract,
    SkillContractError,
    validate_params,
)

SUCCESS = "SUCCESS"
PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
FAILED = "FAILED"
INVALID_RESULT = "INVALID_RESULT"


class SkillStatus(str, Enum):
    SUCCESS = SUCCESS
    PARTIAL_SUCCESS = PARTIAL_SUCCESS
    FAILED = FAILED
    INVALID_RESULT = INVALID_RESULT


class LifecycleStage(str, Enum):
    DISCOVERED = "DISCOVERED"
    REGISTERED = "REGISTERED"
    CONTRACT_VALIDATED = "CONTRACT_VALIDATED"
    INPUT_VALIDATED = "INPUT_VALIDATED"
    READY = "READY"
    RUNNING = "RUNNING"
    OUTPUT_VALIDATION = "OUTPUT_VALIDATION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class SkillResult(BaseModel):
    status: SkillStatus = SkillStatus.FAILED
    skill_name: str = ""
    skill_version: str = ""
    outputs: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    provenance: dict[str, Any] = Field(default_factory=dict)
    run_id: str | None = None
    exit_code: int | None = None
    run_workspace: str | None = None
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    # Execution details preserved from the runner so the shared execution
    # service can persist a single canonical result/artifact/provenance
    # lineage without re-running or bypassing the executor.
    stdout: str = ""
    stderr: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    resolved_inputs: dict[str, str] = Field(default_factory=dict)
    input_hashes: dict[str, str] = Field(default_factory=dict)
    script_path: str | None = None
    duration_s: float | None = None
    lifecycle: list[dict[str, Any]] = Field(default_factory=list)
    constraint_verdict: dict[str, Any] = Field(default_factory=dict)
    failure_guidance: dict[str, Any] = Field(default_factory=dict)


@dataclass
class SkillContext:
    inputs: dict[str, Path]
    params: dict[str, Any]
    workspace: Any  # TaskWorkspace
    rscript: str | None = None
    extra_env: dict[str, str] | None = None
    timeout: float | None = None
    environment: dict[str, Any] | None = None
    dataset_id: str | None = None
    upstream_result_ids: list[str] = field(default_factory=list)
    llm_provider: str | None = None
    llm_model: str | None = None
    preflight_checked: bool = False


def contract_hash(contract: SkillContract) -> str:
    """Legacy contract hash: bare SHA-256 hex of ``skill.md`` bytes (unchanged)."""
    try:
        return hashlib.sha256(contract.path.read_bytes()).hexdigest()
    except OSError:
        return hashlib.sha256(
            json.dumps({"name": contract.name, "version": contract.version}).encode()
        ).hexdigest()


def entrypoint_hash(contract: SkillContract) -> str:
    """SHA-256 of the declared entrypoint file, in ``sha256:<hex>`` format."""
    entry = contract.dir / contract.entrypoint.file
    try:
        digest = hashlib.sha256(entry.read_bytes()).hexdigest()
    except OSError:
        digest = hashlib.sha256(
            f"missing-entrypoint:{contract.entrypoint.file}".encode("utf-8")
        ).hexdigest()
    return f"sha256:{digest}"


_PACKAGE_HASH_INCLUDE_ROOTS: tuple[str, ...] = ("lib", "resources")
_PACKAGE_HASH_EXCLUDED_DIRS = frozenset(
    {"__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
_PACKAGE_HASH_EXCLUDED_SUFFIXES = (
    ".pyc", ".pyo", ".tmp", ".swp", ".swo", ".bak", "~",
)


def _package_hash_path_excluded(rel_parts: tuple[str, ...], name: str) -> bool:
    if any(part in _PACKAGE_HASH_EXCLUDED_DIRS for part in rel_parts):
        return True
    if name.startswith("."):
        return True
    return name.endswith(_PACKAGE_HASH_EXCLUDED_SUFFIXES)


def package_hash(contract: SkillContract) -> str:
    """Deterministic SHA-256 over contract + executable/library/resources files.

    Inclusion rules (all paths relative to the Skill package directory):

    * the ``skill.md`` contract file;
    * the declared entrypoint file;
    * every regular file recursively under ``lib/`` and ``resources/``
      (static resources that can affect scientific output, e.g. GMT gene sets).

    Exclusion rules:

    * top-level trees other than the contract/entrypoint/``lib``/``resources``
      are excluded by allow-list, including ``validation/`` (reports, fixtures,
      expected results), ``tests/``, ``fixtures/``, ``expected/`` and generated
      output directories such as ``outputs/``;
    * within included roots, cache directories (``__pycache__``, ``.git``,
      ``.pytest_cache``, ``.mypy_cache``, ``.ruff_cache``), hidden files
      (leading ``.``), and temporary/compiled files (``.pyc``, ``.pyo``,
      ``.tmp``, ``.swp``, ``.swo``, ``.bak``, ``~``) are skipped.

    Returns ``sha256:<hex>``.  Changing a Skill implementation or one of its
    static resources therefore invalidates existing validation reports.
    """
    digest = hashlib.sha256()
    files: dict[str, Path] = {}
    try:
        files[contract.path.relative_to(contract.dir).as_posix()] = contract.path
    except ValueError:
        files[contract.path.name] = contract.path
    entry = contract.dir / contract.entrypoint.file
    try:
        files[entry.relative_to(contract.dir).as_posix()] = entry
    except ValueError:
        pass
    for root_name in _PACKAGE_HASH_INCLUDE_ROOTS:
        root_dir = contract.dir / root_name
        if not root_dir.is_dir():
            continue
        for path in sorted(p for p in root_dir.rglob("*") if p.is_file()):
            try:
                rel_path = path.relative_to(contract.dir)
            except ValueError:
                continue
            if _package_hash_path_excluded(rel_path.parts, path.name):
                continue
            files[rel_path.as_posix()] = path
    for rel in sorted(files):
        path = files[rel]
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        try:
            file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            file_digest = "missing"
        digest.update(file_digest.encode("ascii"))
        digest.update(b"\n")
    return f"sha256:{digest.hexdigest()}"


def validate_contract(contract: SkillContract) -> list[str]:
    """Validate contract-level requirements; returns list of blocking errors."""
    errors: list[str] = []
    if not contract.name or not contract.name.replace("_", "").isalnum():
        errors.append(f"invalid skill name: {contract.name!r}")
    if not contract.version:
        errors.append("skill version is required")
    if not contract.outputs:
        errors.append("skill must declare at least one output")
    if not contract.entrypoint.file or not contract.entrypoint.call:
        errors.append("entrypoint file/call required")
    for key, spec in contract.inputs.items():
        if spec.required and not spec.format and contract.name not in {"geo_download", "tcga_download"}:
            # non-blocking: informational only, reported via warnings elsewhere
            pass
    return errors


def check_scientific_constraints(
    contract: SkillContract,
    *,
    params: dict[str, Any],
    inputs: dict[str, Path],
) -> tuple[list[str], list[str]]:
    """Deterministic scientific-constraint checks.

    Returns ``(blockers, warnings)``.  Rules are keyed by skill name and never
    written by an LLM.  Unknown constraints are not invented: a skill with no
    registered rules simply returns empty lists (plus its declared
    ``scientific_constraints`` are carried in provenance by the executor).
    """
    blockers: list[str] = []
    warnings: list[str] = []
    name = contract.name
    if name == "differential_expression":
        expression_type = str(params.get("expression_type") or "counts").lower()
        method = str(params.get("method") or "auto").lower()
        inference = str(params.get("inference_type") or "").lower()
        if expression_type != "counts":
            if method in {"deseq2", "edger"}:
                message = (
                    f"expression_type={expression_type} 与 method={method} 不匹配："
                    "DESeq2/edgeR 以原始 counts 为前提，结果应视为探索性"
                )
                # Resolved params carry inference_type (default confirmatory);
                # raw unresolved calls without it remain a warning for
                # backward-compatible unit usage.
                if inference and inference != "exploratory":
                    blockers.append(
                        message
                        + f"；当前 inference_type={inference}，非 counts + {method} "
                        "必须显式确认 exploratory 覆盖"
                    )
                else:
                    warnings.append(message)
            else:
                warnings.append(
                    f"expression_type={expression_type}：非 counts 数据应按适用方法"
                    "（如 limma-trend）解释为探索性结果"
                )
        contrast = str(params.get("contrast") or "").strip()
        contrasts = params.get("contrasts")
        contrast_list: list[str] = []
        if isinstance(contrasts, str):
            raw = contrasts.strip()
            if raw.startswith("["):
                try:
                    loaded = json.loads(raw)
                    if isinstance(loaded, list):
                        contrast_list = [str(x).strip() for x in loaded if str(x).strip()]
                except json.JSONDecodeError:
                    contrast_list = []
            else:
                contrast_list = [x.strip() for x in raw.replace(";", ",").split(",") if x.strip()]
        elif isinstance(contrasts, (list, tuple)):
            contrast_list = [str(x).strip() for x in contrasts if str(x).strip()]
        all_contrasts = ([contrast] if contrast else []) + [
            c for c in contrast_list if c and c != contrast
        ]
        if not all_contrasts:
            blockers.append("contrast 必须为 A_vs_B 形式")
        else:
            for item in all_contrasts:
                parts = item.split("_vs_", 1)
                if "_vs_" not in item or not parts[0].strip() or not parts[1].strip():
                    blockers.append(f"contrast 必须为 A_vs_B 形式：{item!r}")
                    break
    elif name == "survival_analysis":
        time_col = params.get("time_col")
        event_col = params.get("event_col")
        if time_col is not None and str(time_col).strip() == "":
            blockers.append("生存时间列不能为空")
        if event_col is not None and str(event_col).strip() == "":
            blockers.append("事件状态列不能为空")
    elif name == "batch_correction":
        batch_field = params.get("batch_field")
        if batch_field is not None and str(batch_field).strip() == "":
            pass  # auto-detection allowed when omitted/empty
    elif name == "gsea_prerank":
        metric = str(params.get("ranking_metric") or "signed_logp").lower()
        if metric not in {"signed_logp", "logfc"}:
            blockers.append(f"ranking_metric 必须为 signed_logp 或 logfc：{metric!r}")
    return blockers, warnings


_TABLE_SUFFIXES = {".csv", ".tsv", ".txt", ".tab"}
_METADATA_KEYS = {
    "group", "metadata", "col_data", "coldata", "samples", "sample_metadata",
    "clinical", "sample_group_table", "design",
}


def evaluate_preconditions(
    contract: SkillContract,
    *,
    declared_inputs: dict[str, Path],
    params: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Check declarative ``preconditions`` from the contract.

    Supports numeric sample/row/gene thresholds by cheaply inspecting tabular
    inputs, ``require_valid_contrast`` and ``allowed_scales``.  Unknown
    precondition keys are ignored (forward-compatible).
    """
    blockers: list[str] = []
    warnings: list[str] = []
    pre = contract.preconditions or {}
    if not pre:
        return blockers, warnings
    params = params or {}
    if pre.get("require_valid_contrast"):
        contrast = str(params.get("contrast") or "").strip()
        contrasts = params.get("contrasts")
        has_multi = isinstance(contrasts, (list, tuple)) and any(
            str(x).strip() for x in contrasts
        )
        if not contrast and not has_multi:
            blockers.append("precondition require_valid_contrast: 缺少 contrast (A_vs_B)")
        elif contrast:
            parts = contrast.split("_vs_", 1)
            if "_vs_" not in contrast or not parts[0].strip() or not parts[1].strip():
                blockers.append(
                    f"precondition require_valid_contrast: contrast 必须为 A_vs_B 形式：{contrast!r}"
                )
    req_any = pre.get("require_any_input")
    if isinstance(req_any, (list, tuple)) and req_any:
        if not any(str(k) in declared_inputs for k in req_any):
            blockers.append(
                f"precondition require_any_input: 至少需要以下输入之一 {list(req_any)}"
            )
    if "allowed_scales" in pre:
        allowed = [str(x).lower() for x in (pre.get("allowed_scales") or [])]
        scale = params.get("expression_type")
        if scale is not None and allowed and str(scale).lower() not in allowed:
            blockers.append(
                f"precondition allowed_scales: expression_type={scale!r} 不在允许范围 {allowed}"
            )
    min_samples = pre.get("min_samples")
    min_rows = pre.get("min_rows")
    min_genes = pre.get("min_genes")
    if min_samples is None and min_rows is None and min_genes is None:
        return blockers, warnings
    try:
        from bioa.execution.adapters import read_table_sample
    except Exception:  # pragma: no cover
        return blockers, warnings
    for key, path in declared_inputs.items():
        p = Path(path)
        if not p.is_file() or p.suffix.lower() not in _TABLE_SUFFIXES:
            continue
        try:
            header, rows, truncated = read_table_sample(p, max_rows=5000)
        except Exception:
            continue
        row_count = max(len(rows), 5000 if truncated else 0)
        fmt = str(getattr(contract.inputs.get(key), "format", "") or "").lower()
        is_metadata = (
            key.lower() in _METADATA_KEYS
            or "metadata" in fmt
            or "group" in fmt
        ) and "counts_matrix" not in fmt and "expression_matrix" not in fmt
        is_matrix = "counts_matrix" in fmt or "expression_matrix" in fmt
        if min_rows is not None and row_count < int(min_rows):
            blockers.append(f"input {key!r} has {row_count} rows (< min_rows={min_rows})")
        if min_samples is not None and is_metadata and row_count < int(min_samples):
            blockers.append(
                f"input {key!r} has {row_count} samples (< min_samples={min_samples})"
            )
        if min_genes is not None and is_matrix and row_count < int(min_genes):
            blockers.append(
                f"input {key!r} has {row_count} genes (< min_genes={min_genes})"
            )
    return blockers, warnings


def preflight_blockers(
    contract: SkillContract,
    *,
    params: dict[str, Any],
    inputs: dict[str, Path],
) -> tuple[list[str], list[str]]:
    """Deterministic pre-execution gate shared by SkillExecutor/all callers.

    Combines declared preconditions, scientific-constraint rules, matrix
    semantics and (for differential expression) design identifiability checks.
    Returning blockers guarantees the R entrypoint is never started.
    """
    blockers: list[str] = []
    warnings: list[str] = []
    pre_b, pre_w = evaluate_preconditions(
        contract, declared_inputs=inputs, params=params
    )
    blockers.extend(pre_b)
    warnings.extend(pre_w)
    con_b, con_w = check_scientific_constraints(
        contract, params=params, inputs=inputs
    )
    blockers.extend(con_b)
    warnings.extend(con_w)
    try:
        from bioa.execution.preflight import semantics_issues_for_inputs

        for issue in semantics_issues_for_inputs(contract, inputs) or []:
            msg = str(issue.get("message") or issue.get("code") or "matrix semantics")
            blockers.append(f"[{issue.get('code', 'semantics')}] {msg}")
    except Exception as exc:  # observable, never silently ignored
        warnings.append(f"semantics preflight unavailable: {type(exc).__name__}: {exc}")
    try:
        from bioa.validation.gene_set_qc import gene_set_preflight_issues

        gs_blockers, gs_warnings = gene_set_preflight_issues(contract, inputs)
        blockers.extend(gs_blockers)
        warnings.extend(gs_warnings)
    except Exception as exc:
        warnings.append(f"gene_set preflight unavailable: {type(exc).__name__}: {exc}")
    try:
        from bioa.execution.preflight import ranked_input_blockers

        blockers.extend(ranked_input_blockers(contract, inputs))
    except Exception as exc:
        warnings.append(f"ranked input preflight unavailable: {type(exc).__name__}: {exc}")
    if contract.name == "differential_expression":
        try:
            from bioa.validation.design_qc import analyze_design_from_path

            group_key = "group" if "group" in contract.inputs else next(
                (
                    k for k, spec in contract.inputs.items()
                    if (spec.format or "").endswith(
                        ("sample_group_table", "sample_metadata")
                    )
                ),
                None,
            )
            group_path = inputs.get(group_key) if group_key else None
            if group_path is not None and Path(group_path).is_file():
                design_res = analyze_design_from_path(group_path, params)
                for issue in design_res.get("issues") or []:
                    if issue.get("severity") == "BLOCKER":
                        blockers.append(
                            f"[{issue.get('code')}] {issue.get('message')}"
                        )
        except Exception as exc:
            warnings.append(f"design preflight unavailable: {type(exc).__name__}: {exc}")
    # De-duplicate while preserving deterministic order.
    blockers = list(dict.fromkeys(blockers))
    warnings = list(dict.fromkeys(warnings))
    return blockers, warnings


class BaseSkill(ABC):
    """Abstract skill interface (Phase 2.3)."""

    contract: SkillContract

    @abstractmethod
    def validate_inputs(self, context: SkillContext) -> list[str]:
        """Return blocking input errors (empty if valid)."""

    @abstractmethod
    def validate_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]:
        """Validate/normalize parameters, raising on invalid values."""

    @abstractmethod
    def execute(self, context: SkillContext) -> SkillResult:
        """Run the fixed analysis code and return a SkillResult."""

    @abstractmethod
    def validate_outputs(self, result: SkillResult) -> SkillResult:
        """Validate declared outputs; may downgrade status to INVALID_RESULT."""

    def get_result(self) -> SkillResult | None:
        return getattr(self, "_result", None)


class DeclarativeSkill(BaseSkill):
    """BaseSkill adapter for a fixed-code declarative skill (R scripts)."""

    def __init__(self, contract: SkillContract):
        self.contract = contract
        self._result: SkillResult | None = None

    # -- validation --------------------------------------------------------
    def validate_inputs(self, context: SkillContext) -> list[str]:
        errors: list[str] = []
        unknown = set(context.inputs) - set(self.contract.inputs)
        if unknown:
            errors.append(f"unknown input(s): {sorted(unknown)}")
        missing = [
            key for key, spec in self.contract.inputs.items()
            if spec.required and key not in context.inputs
        ]
        if missing:
            errors.append(f"missing required input(s): {missing}")
        for key, path in context.inputs.items():
            spec = self.contract.inputs.get(key)
            if spec is None:
                continue
            p = Path(path)
            if spec.kind == "directory" and not p.is_dir():
                errors.append(f"input {key!r} directory not found: {p}")
            elif spec.kind == "file" and not p.is_file():
                errors.append(f"input {key!r} file not found: {p}")
            elif spec.kind == "path" and not p.exists():
                errors.append(f"input {key!r} path not found: {p}")
        try:
            resolved = self.validate_parameters(context.params)
        except SkillContractError:
            resolved = dict(context.params)
        blockers, warnings = evaluate_preconditions(
            self.contract, declared_inputs=context.inputs, params=resolved
        )
        errors.extend(blockers)
        return errors

    def validate_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]:
        return validate_params(self.contract, parameters)

    # -- execution ---------------------------------------------------------
    def execute(self, context: SkillContext) -> SkillResult:
        from bioa.execution.runner import RunResult, run_skill

        started = time.monotonic()
        resolved_params = self.validate_parameters(context.params)
        constraint_blockers: list[str] = []
        constraint_warnings: list[str] = []
        if not context.preflight_checked:
            constraint_blockers, constraint_warnings = preflight_blockers(
                self.contract, params=resolved_params, inputs=context.inputs
            )
        if constraint_blockers:
            verdict = build_verdict(
                blockers=constraint_blockers,
                warnings=constraint_warnings,
                declared_constraints=self.contract.scientific_constraints,
                preconditions=self.contract.preconditions,
                stage="preflight",
            ).to_dict()
            guidance = diagnose_failure(
                errors=constraint_blockers, stage="preflight"
            ).to_dict()
            self._result = SkillResult(
                status=SkillStatus.FAILED,
                skill_name=self.contract.name,
                skill_version=self.contract.version,
                errors=list(constraint_blockers),
                warnings=list(constraint_warnings),
                params=resolved_params,
                constraint_verdict=verdict,
                failure_guidance=guidance,
                provenance={
                    **self._provenance(context, resolved_params, started, None),
                    "constraint_verdict": verdict,
                    "scientific_constraints": list(self.contract.scientific_constraints),
                    "failure_guidance": guidance,
                },
            )
            return self._result
        timeout = (
            context.timeout
            if context.timeout is not None
            else (float(self.contract.timeout_hint) if self.contract.timeout_hint else 600.0)
        )
        try:
            run_result: RunResult = run_skill(
                self.contract,
                inputs=context.inputs,
                params=resolved_params,
                workspace=context.workspace,
                rscript=context.rscript,
                extra_env=context.extra_env,
                timeout=timeout,
            )
        except SkillContractError as exc:
            # Contract/output validation failed after execution (e.g. missing
            # declared artifact) -> INVALID_RESULT, not a crash.
            guidance = diagnose_failure(
                exc, stage="output_validation"
            ).to_dict()
            self._result = SkillResult(
                status=SkillStatus.INVALID_RESULT,
                skill_name=self.contract.name,
                skill_version=self.contract.version,
                errors=[str(exc)],
                params=resolved_params,
                failure_guidance=guidance,
                provenance={
                    **self._provenance(context, resolved_params, started, None),
                    "failure_guidance": guidance,
                },
            )
            return self._result
        except Exception as exc:  # execution-level failure (timeout, missing R)
            guidance = diagnose_failure(exc, stage="execution").to_dict()
            self._result = SkillResult(
                status=SkillStatus.FAILED,
                skill_name=self.contract.name,
                skill_version=self.contract.version,
                errors=[str(exc)],
                params=resolved_params,
                failure_guidance=guidance,
                provenance={
                    **self._provenance(context, resolved_params, started, None),
                    "failure_guidance": guidance,
                },
            )
            return self._result

        blockers, warnings = check_scientific_constraints(
            self.contract, params=resolved_params, inputs=context.inputs
        )
        warnings = list(dict.fromkeys(list(constraint_warnings) + list(warnings)))
        verdict = build_verdict(
            blockers=blockers,
            warnings=warnings,
            declared_constraints=self.contract.scientific_constraints,
            preconditions=self.contract.preconditions,
            stage="post_analysis",
        ).to_dict()
        errors: list[str] = []
        if run_result.exit_code != 0:
            errors.append((run_result.stderr or run_result.stdout or "skill failed").strip()[-4000:])
            status = SkillStatus.FAILED
        else:
            status = SkillStatus.SUCCESS

        outputs = {
            "artifacts": [a.artifact for a in run_result.artifacts],
            "workspace": str(run_result.workspace),
        }
        result = SkillResult(
            status=status,
            skill_name=self.contract.name,
            skill_version=self.contract.version,
            outputs=outputs,
            metrics={
                "duration_s": round(run_result.duration_s, 4),
                "n_artifacts": len(run_result.artifacts),
            },
            warnings=warnings,
            errors=errors,
            exit_code=run_result.exit_code,
            run_workspace=str(run_result.workspace),
            params=dict(run_result.params),
            resolved_inputs=dict(run_result.inputs),
            input_hashes=dict(run_result.input_hashes),
            script_path=str(run_result.script_path),
            duration_s=round(run_result.duration_s, 4),
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            constraint_verdict=verdict,
            artifacts=[
                {
                    "artifact": a.artifact,
                    "kind": a.kind,
                    "path": a.path,
                    "size_bytes": a.size_bytes,
                    "sha256": a.sha256,
                }
                for a in run_result.artifacts
            ],
            provenance=self._provenance(context, resolved_params, started, run_result),
        )
        result.provenance["scientific_constraints"] = list(self.contract.scientific_constraints)
        result.provenance["constraint_verdict"] = verdict
        self._result = self.validate_outputs(result)
        return self._result

    def validate_outputs(self, result: SkillResult) -> SkillResult:
        if result.status != SkillStatus.SUCCESS:
            return result
        produced = {str(a.get("artifact")) for a in result.artifacts}
        missing: list[str] = []
        for out in self.contract.outputs:
            if not out.required:
                continue
            if out.multiple:
                if not any(
                    name == out.artifact or name.startswith(f"{out.artifact}:")
                    for name in produced
                ):
                    missing.append(out.artifact)
            elif out.artifact not in produced:
                missing.append(out.artifact)
        missing = sorted(set(missing))
        if missing:
            result.errors = list(result.errors) + [
                f"required output artifact(s) missing: {missing}"
            ]
            result.status = SkillStatus.INVALID_RESULT
            guidance = diagnose_failure(
                errors=result.errors, stage="output_validation"
            ).to_dict()
            result.failure_guidance = guidance
            result.provenance["failure_guidance"] = guidance
        return result

    @staticmethod
    def _r_version(context: SkillContext) -> str | None:
        try:
            from bioa.execution.r_runtime import detect_r_version

            return detect_r_version(context.rscript)
        except Exception:
            return None

    # -- provenance --------------------------------------------------------
    def _provenance(
        self,
        context: SkillContext,
        params: dict[str, Any],
        started: float,
        run_result: Any,
    ) -> dict[str, Any]:
        try:
            seed = int(os.environ.get("BIOA_RANDOM_SEED", "1"))
        except ValueError:
            seed = 1
        inputs: dict[str, Any] = {}
        if run_result is not None:
            for key, rel in run_result.inputs.items():
                inputs[key] = {
                    "workspace_path": rel,
                    "original_path": str(context.inputs.get(key, "")),
                    "sha256": run_result.input_hashes.get(key),
                }
        else:
            for key, path in context.inputs.items():
                inputs[key] = {"original_path": str(path)}
        env = {}
        if isinstance(context.environment, dict):
            env = {k: v for k, v in context.environment.items() if k not in ("env", "extra_env")}
        return {
            "provenance_version": "bioa.skill_provenance/v1",
            "skill": self.contract.name,
            "skill_version": self.contract.version,
            "contract_path": str(self.contract.path),
            "contract_sha256": contract_hash(self.contract),
            "entrypoint": {
                "language": self.contract.language,
                "file": self.contract.entrypoint.file,
                "call": self.contract.entrypoint.call,
            },
            "params": params,
            "inputs": inputs,
            "input_hashes": (run_result.input_hashes if run_result is not None else {}),
            "output_hashes": (
                {a.artifact: a.sha256 for a in run_result.artifacts}
                if run_result is not None else {}
            ),
            "output_files": (
                {a.artifact: a.path for a in run_result.artifacts}
                if run_result is not None else {}
            ),
            "runtime": {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "r": self._r_version(context),
            },
            "environment": env,
            "random_seed": seed,
            "started_at": datetime.fromtimestamp(time.time() - (time.monotonic() - started), tz=timezone.utc).isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "duration_s": round(time.monotonic() - started, 4),
            "dataset_id": context.dataset_id,
            "upstream_result_ids": list(context.upstream_result_ids),
            "llm_provider": context.llm_provider,
            "llm_model": context.llm_model,
        }
