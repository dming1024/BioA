"""Deterministic failure-diagnosis guidance and its attachment to results."""

from __future__ import annotations

from pathlib import Path

import pytest

from bioa.core.errors import (
    ErrorCode,
    RecoveryAction,
    diagnose_failure,
)
from bioa.execution.workspace import TaskWorkspace
from bioa.skills.base import SkillStatus
from bioa.skills.contract import load_contract
from bioa.skills.executor import SkillExecutor


@pytest.mark.parametrize(
    ("errors", "expected_code", "expected_action", "retryable", "preserve"),
    [
        (
            ["path /tmp/x not allowed by workspace roots"],
            "DATA_ERROR",
            RecoveryAction.ASK_WORKDIR.value,
            False,
            False,
        ),
        (
            ["there is no package called 'clusterProfiler'"],
            "ENVIRONMENT_ERROR",
            RecoveryAction.INSTALL_ENVIRONMENT.value,
            True,
            False,
        ),
        (
            ["required output artifact(s) missing: ['enrichment_table']"],
            "OUTPUT_ERROR",
            RecoveryAction.FIX_OUTPUT.value,
            False,
            True,
        ),
        (
            ["invalid parameter padj_cutoff: must be between 0 and 1"],
            "PARAMETER_ERROR",
            RecoveryAction.CLARIFY_PARAMETER.value,
            False,
            False,
        ),
        (
            ["analysis timed out after 600s"],
            "EXECUTION_ERROR",
            RecoveryAction.RETRY_PRESERVE_PARTIAL.value,
            True,
            True,
        ),
        (
            ["missing column 'gene_id' in expression matrix"],
            "DATA_ERROR",
            RecoveryAction.ADAPT_INPUT.value,
            False,
            False,
        ),
        (
            ["input 'de_result' file not found: /tmp/de.csv"],
            "DATA_ERROR",
            RecoveryAction.UPLOAD_OR_FIX_INPUT.value,
            False,
            False,
        ),
        (
            ["precondition require_any_input: 至少需要以下输入之一 ['a', 'b']"],
            "DATA_ERROR",
            RecoveryAction.UPLOAD_OR_FIX_INPUT.value,
            False,
            False,
        ),
        (
            ["expression_type=log2 与 method=deseq2 不匹配"],
            "SCIENTIFIC_QC_ERROR",
            RecoveryAction.CLARIFY_PARAMETER.value,
            False,
            False,
        ),
        (
            ["something exploded"],
            "EXECUTION_ERROR",
            RecoveryAction.CHECK_LOGS.value,
            False,
            False,
        ),
    ],
)
def test_diagnose_failure_is_deterministic_and_actionable(
    errors, expected_code, expected_action, retryable, preserve
):
    guidance = diagnose_failure(errors=errors, stage="preflight")
    data = guidance.to_dict()
    assert data["code"] == expected_code
    assert data["action"] == expected_action
    assert data["stage"] == "preflight"
    assert data["retryable"] is retryable
    assert data["preserve_partial_artifacts"] is preserve
    assert data["blocks_downstream"] is True
    assert data["user_message"] and data["suggestion"]
    if retryable:
        assert data["max_retries"] >= 1
    else:
        assert data["max_retries"] == 0


def test_diagnose_failure_from_exception_and_explicit_code():
    guidance = diagnose_failure(TimeoutError("rscript timed out"), stage="execution")
    assert guidance.action == RecoveryAction.RETRY_PRESERVE_PARTIAL.value
    assert guidance.retryable is True

    explicit = diagnose_failure(
        errors=["output artifact missing: table"],
        error_code=ErrorCode.OUTPUT_ERROR,
    )
    assert explicit.code == "OUTPUT_ERROR"
    assert explicit.action == RecoveryAction.FIX_OUTPUT.value
    assert explicit.blocks_downstream is True


def _empty_input_skill(tmp_path: Path):
    skill_dir = tmp_path / "guidance_skill"
    (skill_dir / "lib").mkdir(parents=True)
    (skill_dir / "skill.md").write_text(
        """---
name: guidance_skill
version: 1.0.0
language: r
description: test
triggers: [test]
entrypoint: {file: lib/analysis.R, call: run_x}
inputs:
  required: []
  properties:
    a: {type: file, format: profile:generic_table}
    b: {type: file, format: profile:generic_table}
params:
  required: []
  properties: {}
outputs:
  - {artifact: out, kind: report, path: outputs/out.json}
preconditions:
  require_any_input: [a, b]
---
# test
""",
        encoding="utf-8",
    )
    (skill_dir / "lib" / "analysis.R").write_text("run_x <- function(...) NULL\n")
    return load_contract(skill_dir)


def test_executor_failure_attaches_recovery_guidance(tmp_path):
    contract = _empty_input_skill(tmp_path)
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "t")
    result = SkillExecutor().run(contract, inputs={}, params={}, workspace=ws)
    assert result.status == SkillStatus.FAILED
    assert result.failure_guidance
    assert result.failure_guidance["action"] == RecoveryAction.UPLOAD_OR_FIX_INPUT.value
    assert result.failure_guidance["blocks_downstream"] is True
    assert result.failure_guidance["suggestion"]
    assert result.provenance["failure_guidance"] == result.failure_guidance
    assert result.constraint_verdict["decision"] == "block"


def test_invalid_result_guidance_marks_partial_artifacts_and_blocks_downstream(tmp_path):
    contract = _empty_input_skill(tmp_path)
    # Produce a valid result object then strip artifacts to trigger
    # output validation failure without executing R.
    from bioa.skills.base import DeclarativeSkill, SkillResult, SkillResult as SR

    skill = DeclarativeSkill(contract)
    result = SR(
        status=SkillStatus.SUCCESS,
        skill_name=contract.name,
        skill_version=contract.version,
        artifacts=[],
    )
    result = skill.validate_outputs(result)
    assert result.status == SkillStatus.INVALID_RESULT
    guidance = result.failure_guidance
    assert guidance["action"] == RecoveryAction.FIX_OUTPUT.value
    assert guidance["preserve_partial_artifacts"] is True
    assert guidance["blocks_downstream"] is True
    assert result.provenance["failure_guidance"] == guidance
