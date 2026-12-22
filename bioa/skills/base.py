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


def contract_hash(contract: SkillContract) -> str:
    try:
        return hashlib.sha256(contract.path.read_bytes()).hexdigest()
    except OSError:
        return hashlib.sha256(
            json.dumps({"name": contract.name, "version": contract.version}).encode()
        ).hexdigest()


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
        if expression_type != "counts":
            if method in {"deseq2", "edger"}:
                warnings.append(
                    f"expression_type={expression_type} 与 method={method} 不匹配："
                    "DESeq2/edgeR 以原始 counts 为前提，结果应视为探索性"
                )
            else:
                warnings.append(
                    f"expression_type={expression_type}：非 counts 数据应按适用方法"
                    "（如 limma-trend）解释为探索性结果"
                )
        contrast = str(params.get("contrast") or "")
        if not contrast or "_vs_" not in contrast:
            blockers.append("contrast 必须为 A_vs_B 形式")
    elif name == "survival_analysis":
        time_col = params.get("time_col")
        event_col = params.get("event_col")
        if time_col is not None and str(time_col).strip() == "":
            blockers.append("生存时间列不能为空")
        if event_col is not None and str(event_col).strip() == "":
            blockers.append("事件状态列不能为空")
    return blockers, warnings


def evaluate_preconditions(
    contract: SkillContract,
    *,
    declared_inputs: dict[str, Path],
) -> tuple[list[str], list[str]]:
    """Check declarative ``preconditions`` from the contract.

    Currently supports numeric sample/row thresholds by cheaply inspecting
    tabular inputs; unknown precondition keys are ignored (forward-compatible).
    """
    blockers: list[str] = []
    warnings: list[str] = []
    pre = contract.preconditions or {}
    if not pre:
        return blockers, warnings
    min_samples = pre.get("min_samples")
    min_rows = pre.get("min_rows")
    if min_samples is None and min_rows is None:
        return blockers, warnings
    try:
        from bioa.execution.adapters import read_table_sample
    except Exception:  # pragma: no cover
        return blockers, warnings
    for key, path in declared_inputs.items():
        if not Path(path).is_file() or Path(path).suffix.lower() in (".xlsx", ".xls"):
            continue
        try:
            header, rows, _ = read_table_sample(path, max_rows=200)
        except Exception:
            continue
        if min_rows is not None and len(rows) < int(min_rows):
            blockers.append(f"input {key!r} has {len(rows)} rows (< min_rows={min_rows})")
        if min_samples is not None and contract.inputs.get(key) and "metadata" in str(
            getattr(contract.inputs.get(key), "format", "") or ""
        ):
            if len(rows) < int(min_samples):
                blockers.append(f"input {key!r} has {len(rows)} samples (< min_samples={min_samples})")
        elif min_samples is not None and contract.inputs.get(key) and "group" in str(
            getattr(contract.inputs.get(key), "format", "") or ""
        ):
            if len(rows) < int(min_samples):
                blockers.append(f"input {key!r} has {len(rows)} samples (< min_samples={min_samples})")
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
        blockers, warnings = evaluate_preconditions(self.contract, declared_inputs=context.inputs)
        errors.extend(blockers)
        return errors

    def validate_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]:
        return validate_params(self.contract, parameters)

    # -- execution ---------------------------------------------------------
    def execute(self, context: SkillContext) -> SkillResult:
        from bioa.execution.runner import RunResult, run_skill

        started = time.monotonic()
        resolved_params = self.validate_parameters(context.params)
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
            self._result = SkillResult(
                status=SkillStatus.INVALID_RESULT,
                skill_name=self.contract.name,
                skill_version=self.contract.version,
                errors=[str(exc)],
                provenance=self._provenance(context, resolved_params, started, None),
            )
            return self._result
        except Exception as exc:  # execution-level failure (timeout, missing R)
            self._result = SkillResult(
                status=SkillStatus.FAILED,
                skill_name=self.contract.name,
                skill_version=self.contract.version,
                errors=[str(exc)],
                provenance=self._provenance(context, resolved_params, started, None),
            )
            return self._result

        blockers, warnings = check_scientific_constraints(
            self.contract, params=resolved_params, inputs=context.inputs
        )
        errors: list[str] = []
        if run_result.exit_code != 0:
            errors.append((run_result.stderr or run_result.stdout or "skill failed").strip()[-4000:])
            status = SkillStatus.FAILED
        else:
            status = SkillStatus.SUCCESS
        if run_result.exit_code == 0 and warnings:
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
            warnings=list(warnings),
            errors=errors,
            exit_code=run_result.exit_code,
            run_workspace=str(run_result.workspace),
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
        self._result = self.validate_outputs(result)
        return self._result

    def validate_outputs(self, result: SkillResult) -> SkillResult:
        if result.status != SkillStatus.SUCCESS:
            return result
        declared = {o.artifact for o in self.contract.outputs if o.required}
        produced = {a.get("artifact") for a in result.artifacts}
        missing = sorted(declared - produced)
        if missing:
            result.errors = list(result.errors) + [
                f"required output artifact(s) missing: {missing}"
            ]
            result.status = SkillStatus.INVALID_RESULT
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
