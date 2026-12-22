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
