"""Unified error taxonomy (Roadmap section 11.3).

Every error carries: error code, user-facing message, technical details,
recovery suggestion and retry policy.  Retries are never unconditional.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    DATA_ERROR = "DATA_ERROR"
    SCHEMA_ERROR = "SCHEMA_ERROR"
    ADAPTER_ERROR = "ADAPTER_ERROR"
    SKILL_NOT_FOUND = "SKILL_NOT_FOUND"
    PARAMETER_ERROR = "PARAMETER_ERROR"
    ENVIRONMENT_ERROR = "ENVIRONMENT_ERROR"
    EXECUTION_ERROR = "EXECUTION_ERROR"
    OUTPUT_ERROR = "OUTPUT_ERROR"
    SCIENTIFIC_QC_ERROR = "SCIENTIFIC_QC_ERROR"
    LLM_ERROR = "LLM_ERROR"
    STORAGE_ERROR = "STORAGE_ERROR"


_RECOVERY: dict[ErrorCode, tuple[str, bool]] = {
    ErrorCode.DATA_ERROR: ("检查数据文件是否存在、非空且格式正确后重试。", False),
    ErrorCode.SCHEMA_ERROR: ("检查输入/输出的字段与类型是否符合契约。", False),
    ErrorCode.ADAPTER_ERROR: ("确认列映射与数据语义后重新生成适配方案。", False),
    ErrorCode.SKILL_NOT_FOUND: ("从已注册技能中选择，或检查技能是否已安装。", False),
    ErrorCode.PARAMETER_ERROR: ("检查参数类型、取值范围与枚举选项后重试。", False),
    ErrorCode.ENVIRONMENT_ERROR: ("运行 `BioA --doctor` 检查环境，或创建对应 profile 环境。", True),
    ErrorCode.EXECUTION_ERROR: ("查看运行日志；环境/超时类错误可在修复后重试。", False),
    ErrorCode.OUTPUT_ERROR: ("检查技能是否生成声明的输出文件及其 Schema。", False),
    ErrorCode.SCIENTIFIC_QC_ERROR: ("根据 QC 提示修正实验设计、尺度或数据质量问题。", False),
    ErrorCode.LLM_ERROR: ("检查 LLM 配置/网络；可切换为规则模式（--no-llm）重试。", True),
    ErrorCode.STORAGE_ERROR: ("检查磁盘空间与写入权限后重试。", True),
}


@dataclass
class BioAError(Exception):
    code: ErrorCode
    user_message: str
    technical_details: str = ""
    recovery_suggestion: str | None = None
    retryable: bool = False
    max_retries: int = 0
    context: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.code, ErrorCode):
            self.code = ErrorCode(self.code)
        if self.recovery_suggestion is None:
            self.recovery_suggestion = _RECOVERY[self.code][0]
        Exception.__init__(self, self.user_message)

    @property
    def retry_policy(self) -> dict[str, Any]:
        return {
            "retryable": self.retryable,
            "max_retries": self.max_retries if self.retryable else 0,
            "backoff": "exponential" if self.retryable else "none",
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "user_message": self.user_message,
            "technical_details": self.technical_details,
            "recovery_suggestion": self.recovery_suggestion,
            "retry_policy": self.retry_policy,
            "context": self.context,
        }


class RecoveryAction(str, Enum):
    """Deterministic next action attached to every failed execution."""

    ASK_WORKDIR = "ask_workdir"
    UPLOAD_OR_FIX_INPUT = "upload_or_fix_input"
    ADAPT_INPUT = "adapt_input"
    INSTALL_ENVIRONMENT = "install_environment"
    CLARIFY_PARAMETER = "clarify_parameter"
    FIX_OUTPUT = "fix_output"
    RETRY_PRESERVE_PARTIAL = "retry_preserve_partial"
    CHECK_LOGS = "check_logs"


@dataclass(frozen=True)
class FailureGuidance:
    """One actionable next step derived from a failure.

    ``blocks_downstream`` is always true for failed/invalid results: a broken
    output must never trigger handoff or multi-skill continuation.
    """

    code: str
    stage: str
    action: str
    user_message: str
    suggestion: str
    retryable: bool = False
    max_retries: int = 0
    preserve_partial_artifacts: bool = False
    blocks_downstream: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "stage": self.stage,
            "action": self.action,
            "user_message": self.user_message,
            "suggestion": self.suggestion,
            "retryable": self.retryable,
            "max_retries": self.max_retries,
            "preserve_partial_artifacts": self.preserve_partial_artifacts,
            "blocks_downstream": self.blocks_downstream,
        }


# Ordered, deterministic recovery rules.  Each entry:
# (regex, ErrorCode, RecoveryAction, user_message, suggestion, retryable,
#  max_retries, preserve_partial_artifacts)
_RECOVERY_RULES: list[tuple[Any, ErrorCode, RecoveryAction, str, str, bool, int, bool]] = []


def _rule(
    pattern: str,
    code: ErrorCode,
    action: RecoveryAction,
    user_message: str,
    suggestion: str,
    *,
    retryable: bool = False,
    max_retries: int = 0,
    preserve_partial: bool = False,
) -> None:
    import re

    _RECOVERY_RULES.append(
        (
            re.compile(pattern, re.IGNORECASE),
            code,
            action,
            user_message,
            suggestion,
            retryable,
            max_retries,
            preserve_partial,
        )
    )


# Path allow-list / working-directory problems.
_rule(
    r"(path .*not allowed|not allowed.*path|outside.*(allowed|workspace)|permission denied|"
    r"路径.*(不在|不允许)|工作目录.*(不允许|无效))",
    ErrorCode.DATA_ERROR,
    RecoveryAction.ASK_WORKDIR,
    "输入文件路径不在允许的工作目录内",
    "请把输入文件放到当前项目工作目录，或选择/切换允许的工作目录后重试。",
)
# Timeout / cancellation: keep partial artifacts, allow one retry.
_rule(
    r"(timed? ?out|timeout|超时|cancel+ed|取消|interrupted)",
    ErrorCode.EXECUTION_ERROR,
    RecoveryAction.RETRY_PRESERVE_PARTIAL,
    "分析执行超时或被取消",
    "已产生的中间产物会保留；请缩小输入规模/检查资源后重试。",
    retryable=True,
    max_retries=1,
    preserve_partial=True,
)
# Environment / R runtime / missing packages.
_rule(
    r"(rscript|r runtime|r 运行时|r语言|r 语言|package .*not (found|installed)|"
    r"there is no package|缺少.*r?包|未安装.*(包|依赖)|environment.*not found)",
    ErrorCode.ENVIRONMENT_ERROR,
    RecoveryAction.INSTALL_ENVIRONMENT,
    "运行环境或 R 依赖缺失",
    "请运行 `BioA --install-r`（或 `BioA --install-r-packages`）安装所需环境后重试，"
    "并用 `BioA --doctor` 检查。",
    retryable=True,
    max_retries=1,
)
# Declared output missing / corrupt.
_rule(
    r"(required output|output artifact.*missing|output.*schema|输出.*(缺失|校验|无效)|"
    r"invalid result|jsondecode|json.*(损坏|corrupt))",
    ErrorCode.OUTPUT_ERROR,
    RecoveryAction.FIX_OUTPUT,
    "技能输出缺失或未通过校验",
    "请查看运行日志确认技能是否生成了声明的输出文件；修正后重新执行，"
    "本次结果不会触发下游任务。",
    preserve_partial=True,
)
# Parameter conflicts / invalid values.
_rule(
    r"(invalid parameter|parameter .*invalid|参数.*(无效|错误|冲突|不匹配|越界)|"
    r"must be (one of|between|positive)|out of range|需显式确认|incompatible.*method)",
    ErrorCode.PARAMETER_ERROR,
    RecoveryAction.CLARIFY_PARAMETER,
    "参数取值冲突或无效",
    "请回到参数澄清步骤修改对应参数（或确认探索性覆盖）后重新生成计划。",
)
# Input format / column / profile mismatches: adapt before running.
_rule(
    r"(missing column|unknown column|unsupported (format|extension)|format mismatch|"
    r"profile|sample_name_mismatch|sample_name_partial_mismatch|样本(名|列名).*(不匹配|不一致)|"
    r"缺少列|格式不(匹配|支持|正确)|无法识别.*(列|格式)|表头|column mapping)",
    ErrorCode.DATA_ERROR,
    RecoveryAction.ADAPT_INPUT,
    "输入数据格式与技能契约不匹配",
    "可先使用数据适配/列映射把输入转换为技能要求的格式（或提供正确表头的文件）后重试。",
)
# Missing required input file.
_rule(
    r"(file not found|path not found|missing required input|no such file|"
    r"require_any_input|至少需要以下输入之一|requires at least one|"
    r"文件不存在|路径不存在|缺少.*输入|缺失.*文件)",
    ErrorCode.DATA_ERROR,
    RecoveryAction.UPLOAD_OR_FIX_INPUT,
    "缺少所需的输入文件",
    "请上传或指定正确的输入文件路径后重试。",
)
# Scientific / QC blockers.
_rule(
    r"(qc|scientific|constraint|blocker|contract|schema|零重叠|设计|不可识别|scale|尺度|"
    r"expression_type|method|不匹配)",
    ErrorCode.SCIENTIFIC_QC_ERROR,
    RecoveryAction.CLARIFY_PARAMETER,
    "科学质控或契约校验未通过",
    "请根据质控提示修正数据、实验设计、输入尺度或参数后重新生成计划。",
)
# LLM failures.
_rule(
    r"(llm|api key|rate limit|模型调用|网络)",
    ErrorCode.LLM_ERROR,
    RecoveryAction.CHECK_LOGS,
    "LLM 调用失败",
    "请检查 LLM 配置与网络，或切换到规则模式（`--no-llm`）重试。",
    retryable=True,
    max_retries=2,
)


def diagnose_failure(
    exc: BaseException | None = None,
    *,
    errors: Any = None,
    stage: str = "execution",
    error_code: ErrorCode | str | None = None,
) -> FailureGuidance:
    """Map a failure to a fixed, actionable ``FailureGuidance``.

    Rules are deterministic and ordered; this function never calls an LLM.
    """
    parts: list[str] = []
    if exc is not None:
        parts.append(type(exc).__name__)
        parts.append(str(exc))
    if isinstance(errors, str):
        parts.append(errors)
    elif errors:
        parts.extend(str(e) for e in errors)
    text = "\n".join(p for p in parts if p)
    for pattern, code, action, message, suggestion, retryable, max_retries, preserve in _RECOVERY_RULES:
        if pattern.search(text):
            selected = code
            if error_code is not None:
                try:
                    selected = ErrorCode(str(error_code))
                except ValueError:
                    selected = code
            return FailureGuidance(
                code=selected.value,
                stage=stage,
                action=action.value,
                user_message=message,
                suggestion=suggestion,
                retryable=retryable,
                max_retries=max_retries if retryable else 0,
                preserve_partial_artifacts=preserve,
            )
    selected = ErrorCode.EXECUTION_ERROR
    if error_code is not None:
        try:
            selected = ErrorCode(str(error_code))
        except ValueError:
            pass
    return FailureGuidance(
        code=selected.value,
        stage=stage,
        action=RecoveryAction.CHECK_LOGS.value,
        user_message="执行失败",
        suggestion="请查看运行日志定位原因；修复后重新执行。",
    )


def classify_error(exc: BaseException) -> BioAError:
    """Map common low-level exceptions to the unified taxonomy."""
    if isinstance(exc, BioAError):
        return exc
    name = type(exc).__name__
    text = str(exc)
    if "Adapter" in name or "adaptation" in text.lower():
        return BioAError(ErrorCode.ADAPTER_ERROR, "数据适配失败", technical_details=text)
    if "SkillContractError" in name or "unknown skill" in text or "skill" in text.lower() and "not found" in text.lower():
        return BioAError(ErrorCode.SCHEMA_ERROR, "技能契约或选择无效", technical_details=text)
    if isinstance(exc, FileNotFoundError):
        return BioAError(ErrorCode.DATA_ERROR, "所需文件不存在", technical_details=text)
    if isinstance(exc, (TimeoutError,)) or "timed out" in text.lower():
        err = BioAError(ErrorCode.EXECUTION_ERROR, "分析执行超时", technical_details=text, retryable=True, max_retries=1)
        return err
    if isinstance(exc, (ConnectionError, OSError)) and "llm" in text.lower():
        return BioAError(ErrorCode.LLM_ERROR, "LLM 调用失败", technical_details=text, retryable=True, max_retries=2)
    return BioAError(ErrorCode.EXECUTION_ERROR, "执行失败", technical_details=text)
