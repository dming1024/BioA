"""Structured visualization intent and deterministic natural-language parser.

WP2-B Task 3.  A :class:`VisualizationIntent` is the validated, versioned
request shape produced either by the deterministic parser below or (later) by
an optional LLM.  The parser never calls an LLM or the agent/UI layers and
keeps three threshold meanings strictly separate:

* reference lines (``ANNOTATION_UPDATE`` -> ``annotations.reference_lines.*``):
  move visual threshold guides; never hides points;
* display filters (``DISPLAY_FILTER`` -> ``filters.display_only.*``): hide
  points from the current chart only;
* scientific recalculation (``ANALYSIS_UPDATE`` / ``NEW_ANALYSIS``): never
  produces a spec patch.

Bare/ambiguous threshold sentences (e.g. "把显著性阈值改为 0.01") must return a
clarification-only intent instead of silently picking one of the three.
"""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from bioa.presentation.style import STYLE_PALETTES, STYLE_THEMES, StyleSpec
from bioa.visualization.errors import VisualizationPatchError
from bioa.visualization.models import SUPPORTED_CHART_TYPES, VisualizationSpec
from bioa.visualization.operations import (
    ANALYSIS_OPERATIONS,
    EXECUTABLE_OPERATIONS,
    VisualizationControl,
    VisualizationOperation,
    apply_patch,
    is_executable_operation,
    validate_patch,
)

__all__ = [
    "VISUALIZATION_INTENT_SCHEMA_VERSION",
    "VisualizationIntent",
    "apply_intent",
    "parse_visualization_intent",
    "validate_intent",
]

VISUALIZATION_INTENT_SCHEMA_VERSION = "bioa.visualization_intent/v1"

_EXPORT_FORMATS: frozenset[str] = frozenset({"svg", "png", "pdf", "tiff"})
_RESTORE_SELECTORS: frozenset[str] = frozenset(
    {"previous", "version_number", "version_id"}
)


class VisualizationIntent(BaseModel):
    """Versioned structured visualization request (writes no science state)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = VISUALIZATION_INTENT_SCHEMA_VERSION
    operation: VisualizationOperation | None = None
    control: VisualizationControl | None = None
    target_visualization_id: str | None = None
    target_chart_type: str | None = None
    patch: dict[str, Any] = Field(default_factory=dict)
    control_args: dict[str, Any] = Field(default_factory=dict)
    confidence: float | None = None
    needs_clarification: bool = False
    clarification_question: str | None = None
    raw_user_request: str | None = None
    normalized_request: str | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def _schema_version(cls, value: Any) -> str:
        if not isinstance(value, str) or value != VISUALIZATION_INTENT_SCHEMA_VERSION:
            raise ValueError(
                f"schema_version must be {VISUALIZATION_INTENT_SCHEMA_VERSION!r}"
            )
        return value

    @field_validator("patch", "control_args", mode="before")
    @classmethod
    def _mapping_with_string_keys(cls, value: Any, info: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError(f"{info.field_name} must be a dictionary")
        for key in value:
            if not isinstance(key, str) or not key.strip():
                raise ValueError(
                    f"{info.field_name} keys must be non-empty strings"
                )
        return value

    @field_validator("target_visualization_id", mode="before")
    @classmethod
    def _target_visualization_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("target_visualization_id must be a string or None")
        stripped = value.strip()
        if not stripped:
            raise ValueError("target_visualization_id must not be empty")
        return stripped

    @field_validator("target_chart_type", mode="before")
    @classmethod
    def _target_chart_type(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("target_chart_type must be a string or None")
        stripped = value.strip()
        if stripped not in SUPPORTED_CHART_TYPES:
            raise ValueError(
                f"target_chart_type must be one of {SUPPORTED_CHART_TYPES}"
            )
        return stripped

    @field_validator("confidence", mode="before")
    @classmethod
    def _confidence(cls, value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("confidence must be a number or None")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("confidence must be finite")
        if not 0.0 <= number <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        return number

    @field_validator("clarification_question", mode="before")
    @classmethod
    def _clarification_question(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("clarification_question must be a string or None")
        if not value.strip():
            raise ValueError("clarification_question must not be empty")
        return value

    @model_validator(mode="after")
    def _validate_consistency(self) -> "VisualizationIntent":
        if self.operation is not None and self.control is not None:
            raise ValueError("operation and control are mutually exclusive")
        if self.needs_clarification:
            if not self.clarification_question or not self.clarification_question.strip():
                raise ValueError(
                    "needs_clarification requires a non-empty clarification_question"
                )
            if self.patch:
                raise ValueError("clarification intent must not include a patch")
        if self.operation is None and self.control is None:
            if not self.needs_clarification:
                raise ValueError(
                    "intent must set operation or control, or be clarification-only"
                )

        if self.operation is not None:
            op = self.operation
            if op in ANALYSIS_OPERATIONS:
                if self.patch:
                    raise ValueError(
                        f"operation {op.value} must not include a patch"
                    )
            elif op in EXECUTABLE_OPERATIONS:
                if not self.needs_clarification and not self.patch:
                    raise ValueError(
                        f"operation {op.value} requires a non-empty patch"
                    )
            elif op is VisualizationOperation.CHART_TYPE_CHANGE:
                if not self.target_chart_type:
                    raise ValueError(
                        "CHART_TYPE_CHANGE requires target_chart_type"
                    )
                if self.patch:
                    raise ValueError(
                        "CHART_TYPE_CHANGE must not include a patch"
                    )

        if self.control is not None:
            if self.patch:
                raise ValueError("control intent must not include a patch")
            ctrl = self.control
            args = dict(self.control_args)
            if ctrl is VisualizationControl.CREATE_VISUALIZATION:
                if not self.target_chart_type:
                    raise ValueError(
                        "CREATE_VISUALIZATION requires target_chart_type"
                    )
                if args:
                    raise ValueError(
                        "CREATE_VISUALIZATION does not accept control_args"
                    )
            elif ctrl is VisualizationControl.LIST_VERSIONS:
                if args:
                    raise ValueError(
                        "LIST_VERSIONS does not accept control_args"
                    )
            elif ctrl is VisualizationControl.RESTORE_VERSION:
                keys = set(args)
                if not keys or not keys <= _RESTORE_SELECTORS:
                    raise ValueError(
                        "RESTORE_VERSION control_args must be one of "
                        "previous, version_number, version_id"
                    )
                if len(keys) != 1:
                    raise ValueError(
                        "RESTORE_VERSION control_args accepts exactly one selector"
                    )
                if "previous" in args:
                    if args["previous"] is not True:
                        raise ValueError(
                            "RESTORE_VERSION previous must be True"
                        )
                elif "version_number" in args:
                    number = args["version_number"]
                    if (
                        isinstance(number, bool)
                        or not isinstance(number, int)
                        or number < 1
                    ):
                        raise ValueError(
                            "RESTORE_VERSION version_number must be an int >= 1"
                        )
                else:
                    version_id = args["version_id"]
                    if not isinstance(version_id, str) or not version_id.strip():
                        raise ValueError(
                            "RESTORE_VERSION version_id must be a non-empty string"
                        )
                    if version_id != version_id.strip():
                        self.control_args = {"version_id": version_id.strip()}
            elif ctrl is VisualizationControl.EXPORT:
                if not args:
                    self.control_args = {"format": "svg"}
                else:
                    if set(args) != {"format"}:
                        raise ValueError(
                            "EXPORT control_args only accepts {'format': ...}"
                        )
                    fmt = args["format"]
                    if not isinstance(fmt, str) or fmt not in _EXPORT_FORMATS:
                        raise ValueError(
                            f"EXPORT format must be one of {sorted(_EXPORT_FORMATS)}"
                        )
        elif self.control_args:
            raise ValueError("control_args requires control")
        return self


def validate_intent(
    intent: VisualizationIntent,
    *,
    chart_type: str | None = None,
) -> VisualizationIntent:
    """Validate ``intent`` (including chart allowlist for executable patches).

    Executable operations require ``chart_type`` and are validated through
    :func:`validate_patch`; the returned intent carries the normalized patch.
    ``CHART_TYPE_CHANGE`` is not an in-place patch in the MVP but remains a
    valid intent for WP2-D routing; its target must be valid and differ from
    the current chart type.
    """
    if not isinstance(intent, VisualizationIntent):
        raise VisualizationPatchError(
            f"intent must be a VisualizationIntent, got {type(intent).__name__}"
        )
    try:
        validated = VisualizationIntent.model_validate(
            intent.model_dump(mode="python")
        )
    except ValidationError as exc:
        raise VisualizationPatchError(
            f"invalid visualization intent: {exc}"
        ) from exc
    op = validated.operation
    if op in EXECUTABLE_OPERATIONS:
        if validated.needs_clarification:
            return validated
        if chart_type is None:
            raise VisualizationPatchError(
                f"chart_type is required to validate operation {op.value}"
            )
        normalized = validate_patch(
            op, chart_type=chart_type, patch=validated.patch
        )
        return validated.model_copy(update={"patch": normalized})
    if op is VisualizationOperation.CHART_TYPE_CHANGE:
        if chart_type is not None:
            if (
                not isinstance(chart_type, str)
                or chart_type not in SUPPORTED_CHART_TYPES
            ):
                raise VisualizationPatchError(
                    f"unsupported chart_type {chart_type!r}; "
                    f"must be one of {SUPPORTED_CHART_TYPES}"
                )
            if validated.target_chart_type == chart_type:
                raise VisualizationPatchError(
                    "target_chart_type must differ from the current chart_type"
                )
        return intent if validated == intent else validated
    # ANALYSIS_UPDATE / NEW_ANALYSIS / control intents / clarification-only.
    return intent if validated == intent else validated


def apply_intent(
    spec: VisualizationSpec,
    intent: VisualizationIntent,
) -> VisualizationSpec:
    """Apply a validated executable intent to ``spec``; the old spec is untouched."""
    if not isinstance(spec, VisualizationSpec):
        raise VisualizationPatchError(
            f"spec must be a VisualizationSpec, got {type(spec).__name__}"
        )
    if not isinstance(intent, VisualizationIntent):
        raise VisualizationPatchError(
            f"intent must be a VisualizationIntent, got {type(intent).__name__}"
        )
    validated = validate_intent(intent, chart_type=spec.chart_type)
    op = validated.operation
    if (
        validated.needs_clarification
        or validated.control is not None
        or op is None
        or op not in EXECUTABLE_OPERATIONS
        or not is_executable_operation(op, chart_type=spec.chart_type)
    ):
        label = op.value if isinstance(op, VisualizationOperation) else op
        raise VisualizationPatchError(
            f"intent operation {label!r} is not executable as an in-place patch"
        )
    return apply_patch(spec, validated.patch, operation=op)


# ---------------------------------------------------------------------------
# Deterministic parser
# ---------------------------------------------------------------------------

_CLARIFICATION_THRESHOLD = (
    "你是想调整图表阈值参考线、过滤当前显示的点，还是重新计算差异分析？"
    "（前两者只更新图表，不改分析结果）"
)
_CLARIFICATION_UNKNOWN = (
    "请说明想调整图表样式/阈值参考线/显示过滤/标注，还是重新进行分析？"
)
_CLARIFICATION_MIXED = "你是想调整图表样式还是基因标注？请每次只描述其中一类修改。"


def _intent_with_meta(meta: dict[str, Any], **kwargs: Any) -> VisualizationIntent:
    try:
        return VisualizationIntent(**kwargs, **meta)
    except ValidationError as exc:
        raise VisualizationPatchError(
            f"invalid visualization intent metadata: {exc}"
        ) from exc


# --- control intents -------------------------------------------------------

_LIST_VERSIONS_RE = re.compile(
    r"(?:查看|列出|显示|list|show)[^。！？!?\n]{0,12}?"
    r"(?:历史|版本|versions?|history)",
    re.IGNORECASE,
)
_RESTORE_PREVIOUS_RE = re.compile(
    r"(?:恢复(?:到)?|还原(?:到)?|回到)\s*(?:上)?一(?:个)?版(?:本)?|"
    r"上一(?:个)?版(?:本)?|"
    r"撤销\s*(?:上一步|上一次|上一个版本|上一版)|"
    r"撤销\s*(?=$|[。.!！?？])|"
    r"(?<![a-z])undo(?![a-z])|"
    r"restore\s+(?:the\s+)?(?:previous|last)(?:\s+version)?",
    re.IGNORECASE,
)
_RESTORE_VERSION_ID_RE = re.compile(
    r"(?:恢复(?:到)?|还原(?:到)?|回到|restore(?:\s+to)?)\s*"
    r"(vviz-[0-9a-fA-F]+)",
    re.IGNORECASE,
)
_RESTORE_VERSION_NUMBER_RE = re.compile(
    r"(?:恢复(?:到)?|还原(?:到)?|回到)\s*"
    r"(?:第\s*(\d+)\s*版(?:本)?|版本\s*(\d+)|v(\d+)(?![0-9a-z]))|"
    r"(?<![a-z])restore(?![a-z])(?:\s+to)?\s*"
    r"(?:version\s+)?v?(\d+)(?![0-9a-z])",
    re.IGNORECASE,
)
_EXPORT_VERB_RE = re.compile(r"导出|(?<![a-z])export(?![a-z])", re.IGNORECASE)
_EXPORT_CUE_RE = re.compile(
    r"图表|chart|plot|figure|当前|current|图片|图像", re.IGNORECASE
)
_EXPORT_FORMAT_RE = re.compile(
    r"(?<![a-z])(png|pdf|tiff|tif|svg)(?![a-z])", re.IGNORECASE
)
_CREATE_VERB_RE = re.compile(
    r"画|绘制|生成|展示|创建|"
    r"(?<![a-z])plot(?![a-z])|(?<![a-z])draw(?![a-z])|(?<![a-z])create(?![a-z])",
    re.IGNORECASE,
)
_CREATE_EXCLUDE_RE = re.compile(
    r"分析|重新|(?<![a-z])run(?![a-z])|analy", re.IGNORECASE
)
_CHART_TARGET_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        "enrichment_dotplot",
        r"富集点图|点图|dot\s*plot|enrichment\s+dot(?:\s*plot)?",
    ),
    ("volcano", r"火山|(?<![a-z])volcano(?![a-z])"),
    ("pca", r"(?<![a-z])pca(?![a-z])|主成分"),
)


def _parse_control_intent(
    raw: str, lowered: str, meta: dict[str, Any]
) -> VisualizationIntent | None:
    version_id_match = _RESTORE_VERSION_ID_RE.search(raw)
    if version_id_match is not None:
        return _intent_with_meta(
            meta,
            control=VisualizationControl.RESTORE_VERSION,
            control_args={"version_id": version_id_match.group(1)},
        )
    if _RESTORE_PREVIOUS_RE.search(raw):
        return _intent_with_meta(
            meta,
            control=VisualizationControl.RESTORE_VERSION,
            control_args={"previous": True},
        )
    if _LIST_VERSIONS_RE.search(raw):
        return _intent_with_meta(
            meta, control=VisualizationControl.LIST_VERSIONS
        )
    if _EXPORT_VERB_RE.search(raw) and (
        _EXPORT_CUE_RE.search(raw) or _EXPORT_FORMAT_RE.search(raw)
    ):
        fmt = "svg"
        fmt_match = _EXPORT_FORMAT_RE.search(raw)
        if fmt_match is not None:
            token = fmt_match.group(1).lower()
            fmt = "tiff" if token == "tif" else token
        return _intent_with_meta(
            meta,
            control=VisualizationControl.EXPORT,
            control_args={"format": fmt},
        )
    version_number_match = _RESTORE_VERSION_NUMBER_RE.search(raw)
    if version_number_match is not None:
        number = next(
            int(group)
            for group in version_number_match.groups()
            if group is not None
        )
        return _intent_with_meta(
            meta,
            control=VisualizationControl.RESTORE_VERSION,
            control_args={"version_number": number},
        )
    if _CREATE_VERB_RE.search(raw) and not _CREATE_EXCLUDE_RE.search(lowered):
        for chart_type, pattern in _CHART_TARGET_PATTERNS:
            if re.search(pattern, lowered, re.IGNORECASE):
                return _intent_with_meta(
                    meta,
                    control=VisualizationControl.CREATE_VISUALIZATION,
                    target_chart_type=chart_type,
                )
    return None


# --- analysis / new analysis / chart type change ---------------------------

_ANALYSIS_UPDATE_RE = re.compile(
    r"重新计算|重新分析|重新跑|重跑|重新做|重新选|重新定义|重定义|"
    r"换.{0,20}方法|改用\s*(?:deseq2|edger|limma)(?![a-z])|"
    r"换.{0,20}contrast|改.{0,20}对比|换.{0,20}对比|"
    r"用\s*(?:fdr|padj).{0,30}重新|"
    r"(?<![a-z])recalculat(?:e|ed|ing)?(?![a-z])|"
    r"(?<![a-z])re-?run(?![a-z])|"
    r"(?<![a-z])redo\s+.*analysis|"
    r"(?<![a-z])change\s+method|"
    r"(?<![a-z])change\s+contrast",
    re.IGNORECASE,
)
_NEW_ANALYSIS_RE = re.compile(
    r"(?:做|运行|(?<![a-z])run(?![a-z])|perform)\s*(?:一个|一下|个)?\s*"
    r"(?:富集分析|enrichment\s+analysis|gsea(?:\s*分析)?|"
    r"pca\s*(?:分析|analysis)|主成分分析|降维分析)",
    re.IGNORECASE,
)
_CHART_KEYWORD_SOURCE = (
    r"火山图|(?<![a-z])volcano(?![a-z])|"
    r"(?<![a-z])pca(?![a-z])|主成分(?:分析)?|"
    r"富集点图|(?<![a-z])enrichment(?![a-z])(?:\s+dot\s*plot)?"
)
_CHART_CHANGE_RE = re.compile(
    rf"(?:把|将)?\s*({_CHART_KEYWORD_SOURCE}).*?"
    r"(?:改成|改为|换成|切换成|变成|"
    r"(?<![a-z])switch\s+to(?![a-z])|(?<![a-z])convert\s+to(?![a-z]))"
    rf"\s*({_CHART_KEYWORD_SOURCE})",
    re.IGNORECASE,
)


def _chart_type_from_keyword(token: str) -> str | None:
    low = token.lower()
    if "volcano" in low or "火山" in low:
        return "volcano"
    if "pca" in low or "主成分" in low:
        return "pca"
    if "enrichment" in low or "富集" in low:
        return "enrichment_dotplot"
    return None


def _match_chart_type_change(lowered: str) -> str | None:
    for match in _CHART_CHANGE_RE.finditer(lowered):
        source = _chart_type_from_keyword(match.group(1))
        target = _chart_type_from_keyword(match.group(2))
        if source and target and source != target:
            return target
    return None


# --- threshold classification (reference lines vs filters vs recalc) -------

_THRESHOLD_KEYWORD_RE = re.compile(
    r"padj|p[_\s.-]?adj|adjusted\s+p(?:[\s-]*values?)?|fdr|"
    r"q[\s_-]*(?:value|值)|显著性|阈值|threshold|"
    r"cutoff|cut-off|log\s*2?\s*[-_]?\s*fc|fold\s*change|倍数|"
    r"参考线|虚线|reference\s*lines?|threshold\s*lines?",
    re.IGNORECASE,
)
_PADJ_CUE_RE = re.compile(
    r"(?<![a-z])(?:padj|p[_\s.-]?adj|adjusted\s+p(?:[\s-]*value)?|"
    r"adj\.?\s*p(?:[\s-]*value)?|fdr|q[\s_-]*(?:value|值))(?![a-z])"
    r"|q值|显著性(?:阈值|水平)?",
    re.IGNORECASE,
)
_LOGFC_CUE_RE = re.compile(
    r"(?<![a-z])(?:log\s*2?\s*[-_]?\s*fc|fold\s*change|fc)(?![a-z])"
    r"|倍数(?:阈值|变化)?",
    re.IGNORECASE,
)
_REFERENCE_LINE_CUE_RE = re.compile(
    r"阈值线|参考线|虚线|参考阈值|标出线|"
    r"reference\s*lines?|threshold\s*lines?|"
    r"画[^。；;\n]{0,15}线|线.{0,8}(?:改|移|调|设)",
    re.IGNORECASE,
)
_DISPLAY_FILTER_CUE_RE = re.compile(
    r"只显示|只看|仅显示|隐藏|过滤|筛选掉|筛选|"
    r"去掉[^。；;\n]*?点|不显示|保留[^。；;\n]*?点|排除[^。；;\n]*?点|"
    r"show\s+only|only\s+show|hide|"
    r"filter(?:\s+out)?\s+(?:points|data)|filter\s+out",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])-?(?:\d+(?:\.\d+)?|\.\d+)"
    r"(?:[eE][+-]?\d+)?(?![A-Za-z0-9_])"
)
_PERCENT_AFTER_RE = re.compile(r"\s*%")
_FROM_PREFIX_RE = re.compile(
    r"(?:从|(?<![a-z])from(?![a-z]))\s*$", re.IGNORECASE
)
_CHANGE_PREFIX_RE = re.compile(
    r"(?:改成|改为|调成|调到|设为|设成|调整到|调整成|修改为|修改成|"
    r"换为|换成|变更为|变成|到|为|(?<![a-z])to(?![a-z]))\s*$",
    re.IGNORECASE,
)


def _number_rank(lowered: str, num_start: int) -> int:
    prefix = lowered[max(0, num_start - 16) : num_start]
    if _FROM_PREFIX_RE.search(prefix):
        return 2
    if _CHANGE_PREFIX_RE.search(prefix):
        return 0
    return 1


def _find_numbers(text: str) -> list[tuple[float, int, int]]:
    numbers: list[tuple[float, int, int]] = []
    for match in _NUMBER_RE.finditer(text):
        try:
            value = float(match.group(0))
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        if _PERCENT_AFTER_RE.match(text, match.end()):
            value = value / 100.0
        numbers.append((value, match.start(), match.end()))
    return numbers


def _cue_distance(
    number_start: int, number_end: int, cue_start: int, cue_end: int
) -> int:
    if number_end <= cue_start:
        return cue_start - number_end
    if cue_end <= number_start:
        return number_start - cue_end
    return 0


def _generic_threshold_key(lowered: str, value: float) -> str:
    if re.search(r"显著性", lowered):
        return "padj"
    if re.search(r"倍数|fold\s*change|log\s*2?\s*[-_]?\s*fc", lowered):
        return "logfc"
    if 0.0 <= value <= 1.0:
        return "padj"
    return "logfc"


def _clause_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    clause_start = start
    while clause_start > 0 and text[clause_start - 1] not in "，,。；;\n":
        clause_start -= 1
    clause_end = end
    while clause_end < len(text) and text[clause_end] not in "，,。；;\n":
        clause_end += 1
    return clause_start, clause_end


def _nearest_cue(
    num_start: int,
    num_end: int,
    pool: list[tuple[str, int, int]],
) -> tuple[str | None, int | None]:
    kind: str | None = None
    distance: int | None = None
    for cue_kind, cue_start, cue_end in pool:
        current_distance = _cue_distance(
            num_start, num_end, cue_start, cue_end
        )
        if distance is None or current_distance < distance:
            distance = current_distance
            kind = cue_kind
    return kind, distance


def _preferred_number(
    lowered: str, numbers: list[tuple[float, int, int]]
) -> float:
    # Prefer the target of a change phrase over an old value after 从/from;
    # ties keep the first occurrence.
    best = min(
        numbers, key=lambda item: _number_rank(lowered, item[1])
    )
    return best[0]


def _extract_threshold_values(lowered: str) -> dict[str, float]:
    numbers = _find_numbers(lowered)
    if not numbers:
        return {}
    padj_cues = [(m.start(), m.end()) for m in _PADJ_CUE_RE.finditer(lowered)]
    logfc_cues = [(m.start(), m.end()) for m in _LOGFC_CUE_RE.finditer(lowered)]
    if not padj_cues and not logfc_cues:
        value = _preferred_number(lowered, numbers)
        return {_generic_threshold_key(lowered, value): value}

    cues = [("padj", start, end) for start, end in padj_cues]
    cues.extend(("logfc", start, end) for start, end in logfc_cues)
    best: dict[str, tuple[int, int, float]] = {}
    for value, num_start, num_end in numbers:
        rank = _number_rank(lowered, num_start)
        clause_start, clause_end = _clause_bounds(lowered, num_start, num_end)
        clause_cues = [
            cue
            for cue in cues
            if cue[1] >= clause_start and cue[2] <= clause_end
        ]
        if not clause_cues:
            clause_text = lowered[clause_start:clause_end]
            generic_key = _generic_threshold_key(clause_text, value)
            current_generic = best.get(generic_key)
            if current_generic is None or (rank, 0) < (
                current_generic[0],
                current_generic[1],
            ):
                best[generic_key] = (rank, 0, value)
            continue
        # Prefer the cue that precedes the number (the usual phrasing
        # "padj < 0.05", "logFC > 2"); fall back to a following cue.
        preceding = [cue for cue in clause_cues if cue[2] <= num_start]
        following = [cue for cue in clause_cues if cue[1] >= num_end]
        nearest_kind, nearest_distance = _nearest_cue(
            num_start, num_end, preceding
        )
        if nearest_kind is None or (
            nearest_distance is not None and nearest_distance > 30
        ):
            follow_kind, follow_distance = _nearest_cue(
                num_start, num_end, following
            )
            if follow_kind is not None and (
                nearest_kind is None
                or (
                    follow_distance is not None
                    and nearest_distance is not None
                    and follow_distance < nearest_distance
                )
            ):
                nearest_kind, nearest_distance = follow_kind, follow_distance
        if nearest_kind is None or nearest_distance is None:
            nearest_kind, nearest_distance = _nearest_cue(
                num_start, num_end, clause_cues
            )
        if (
            nearest_kind is None
            or nearest_distance is None
            or nearest_distance > 30
        ):
            continue
        current = best.get(nearest_kind)
        candidate = (rank, nearest_distance, value)
        if current is None or candidate[:2] < current[:2]:
            best[nearest_kind] = candidate
    if best:
        return {kind: value for kind, (_rank, _distance, value) in best.items()}

    # Explicit cue present but no number within the proximity window.
    value = _preferred_number(lowered, numbers)
    if padj_cues and not logfc_cues:
        return {"padj": value}
    if logfc_cues and not padj_cues:
        return {"logfc": value}
    return {_generic_threshold_key(lowered, value): value}


def _parse_threshold_intent(
    lowered: str,
    meta: dict[str, Any],
    *,
    display_filter_hint: bool = False,
) -> VisualizationIntent | None:
    if not _THRESHOLD_KEYWORD_RE.search(lowered):
        return None
    if not _find_numbers(lowered):
        return None
    if _ANALYSIS_UPDATE_RE.search(lowered):
        return _intent_with_meta(
            meta,
            operation=VisualizationOperation.ANALYSIS_UPDATE,
            patch={},
        )
    reference = bool(_REFERENCE_LINE_CUE_RE.search(lowered))
    display_filter = (
        bool(_DISPLAY_FILTER_CUE_RE.search(lowered)) or display_filter_hint
    )
    if reference and display_filter:
        return _intent_with_meta(
            meta,
            needs_clarification=True,
            clarification_question=_CLARIFICATION_THRESHOLD,
        )
    if not reference and not display_filter:
        return _intent_with_meta(
            meta,
            needs_clarification=True,
            clarification_question=_CLARIFICATION_THRESHOLD,
        )
    values = _extract_threshold_values(lowered)
    if not values:
        return _intent_with_meta(
            meta,
            needs_clarification=True,
            clarification_question=_CLARIFICATION_THRESHOLD,
        )
    if (
        _PADJ_CUE_RE.search(lowered)
        and _LOGFC_CUE_RE.search(lowered)
        and len(values) < 2
    ):
        # e.g. "把 padj 和 logFC 阈值都改成 0.05": one shared value for two
        # keys must not silently drop one key.
        return _intent_with_meta(
            meta,
            needs_clarification=True,
            clarification_question=_CLARIFICATION_THRESHOLD,
        )
    if reference:
        patch: dict[str, Any] = {}
        if "padj" in values:
            patch["annotations.reference_lines.padj_threshold"] = float(
                values["padj"]
            )
        if "logfc" in values:
            patch["annotations.reference_lines.logfc_threshold"] = float(
                values["logfc"]
            )
        return _intent_with_meta(
            meta,
            operation=VisualizationOperation.ANNOTATION_UPDATE,
            patch=patch,
        )
    patch = {}
    if "padj" in values:
        patch["filters.display_only.max_padj"] = float(values["padj"])
    if "logfc" in values:
        patch["filters.display_only.min_abs_logfc"] = float(values["logfc"])
    return _intent_with_meta(
        meta,
        operation=VisualizationOperation.DISPLAY_FILTER,
        patch=patch,
    )


# --- style updates ---------------------------------------------------------

_THEME_ALIASES: dict[str, str] = {
    "nature": r"自然(?:风格|主题)?",
    "lancet": r"柳叶刀",
    "cell": r"cellpress|cell\s*press",
    "dark": r"深色(?:主题|风格|模式)|暗色(?:主题|风格)|暗黑|"
    r"深色背景|暗色背景|黑色背景",
    "nejm": r"新英格兰",
    "jama": r"美国医学会",
    "aaas": r"science\s*(?:风格|主题|style)",
    "jco": r"临床肿瘤",
    "minimal": r"简约|简洁|极简",
    "classic": r"经典",
}
_PALETTE_ALIASES: dict[str, str] = {
    "okabe_ito": r"色盲友好|colorblind",
    "viridis": r"翠绿紫|蓝绿紫",
    "custom_blue_red": r"custom[_\s-]*blue[_\s-]*red|blue[_\s-]*red|蓝红|红蓝",
    "set1": r"分类鲜明|标准分类色",
    "pastel": r"马卡龙|粉彩|柔和配色|糖果色",
    "heat": r"暖色|热力配色|红黄渐变",
}
_THEME_TO_PALETTE: dict[str, str] = {
    "nature": "npg",
    "lancet": "lancet",
    "nejm": "nejm",
    "jama": "jama",
    "aaas": "aaas",
    "jco": "jco",
}

_COLOR_NAME_MAP: dict[str, str] = {
    "red": "#D62728",
    "红": "#D62728",
    "红色": "#D62728",
    "blue": "#1F77B4",
    "蓝": "#1F77B4",
    "蓝色": "#1F77B4",
    "gray": "#9E9E9E",
    "grey": "#9E9E9E",
    "灰": "#9E9E9E",
    "灰色": "#9E9E9E",
    "green": "#2CA02C",
    "绿": "#2CA02C",
    "绿色": "#2CA02C",
    "orange": "#FF7F0E",
    "橙": "#FF7F0E",
    "橙色": "#FF7F0E",
    "purple": "#9467BD",
    "紫": "#9467BD",
    "紫色": "#9467BD",
    "yellow": "#BCBD22",
    "黄": "#BCBD22",
    "黄色": "#BCBD22",
    "black": "#000000",
    "黑": "#000000",
    "黑色": "#000000",
    "white": "#FFFFFF",
    "白": "#FFFFFF",
    "白色": "#FFFFFF",
}
_COLOR_TOKEN_RE = re.compile(
    r"#[0-9a-fA-F]{6}(?![0-9a-fA-F])|#[0-9a-fA-F]{3}(?![0-9a-fA-F])|"
    r"红色|红|蓝色|蓝|灰色|灰|绿色|绿|橙色|橙|紫色|紫|黄色|黄|黑色|黑|白色|白|"
    r"(?<![a-z])(?:red|blue|gray|grey|green|orange|purple|yellow|black|white)(?![a-z])",
    re.IGNORECASE,
)
_ROLE_COLOR_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        "style.up_color",
        r"(?:上调(?:基因)?|"
        r"(?<![a-z])(?:upregulated|up-?regulated|up)(?![a-z]))",
    ),
    (
        "style.down_color",
        r"(?:下调(?:基因)?|"
        r"(?<![a-z])(?:downregulated|down-?regulated|down)(?![a-z]))",
    ),
    (
        "style.neutral_color",
        r"(?:其他(?:基因)?|其余(?:基因)?|非显著|不显著|"
        r"(?<![a-z])(?:neutral|not\s+significant|non-?significant|ns)(?![a-z]))",
    ),
)


_TITLE_RE = re.compile(
    r"(?:标题|(?<![a-z])title(?![a-z]))\s*"
    r"(?:改成|改为|设为|设置为|换成|为|[:：=])\s*([^，,;；。\n]+)",
    re.IGNORECASE,
)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _vocab_pattern(name: str) -> str:
    body = r"[_\s-]*".join(re.escape(part) for part in name.split("_"))
    return rf"(?<![a-z0-9_]){body}(?![a-z0-9_])"


def _detect_theme(lowered: str) -> str | None:
    for name in STYLE_THEMES:
        if re.search(_vocab_pattern(name), lowered):
            return name
        alias = _THEME_ALIASES.get(name)
        if alias and re.search(alias, lowered):
            return name
    return None


def _detect_palette(
    lowered: str, theme: str | None, palette_cue: bool
) -> str | None:
    for name in STYLE_PALETTES:
        alias = _PALETTE_ALIASES.get(name)
        name_match = bool(re.search(_vocab_pattern(name), lowered))
        alias_match = bool(alias and re.search(alias, lowered))
        if not (name_match or alias_match):
            continue
        if name_match and not alias_match and not palette_cue:
            continue
        return name
    return None


def _resolve_color(token: str) -> str:
    if token.startswith("#"):
        return token
    return _COLOR_NAME_MAP[token.lower()]


def _extract_role_colors(raw: str) -> dict[str, str]:
    patch: dict[str, str] = {}
    for path, role_pattern in _ROLE_COLOR_PATTERNS:
        role_re = re.compile(role_pattern, re.IGNORECASE)
        for role_match in role_re.finditer(raw):
            tail = raw[role_match.end() :]
            clause = re.split(r"[，,。；;\n]", tail, maxsplit=1)[0]
            color_match = _COLOR_TOKEN_RE.search(clause)
            if color_match is not None:
                patch[path] = _resolve_color(color_match.group(0))
                break
    return patch


def _extract_style_patch(
    raw: str,
    lowered: str,
    current_spec: VisualizationSpec | None,
) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    base_style = (
        current_spec.style
        if isinstance(current_spec, VisualizationSpec)
        else StyleSpec()
    )

    # Extract the title first and mask its span so title text such as
    # "Cell", "Nature", "Dark" or "Minimal" never triggers style detection.
    title_match = _TITLE_RE.search(raw)
    title_value: str | None = None
    masked_raw = raw
    if title_match is not None:
        candidate = title_match.group(1).strip().strip("\"'“”‘’「」")
        if candidate:
            title_value = candidate
        masked_raw = (
            raw[: title_match.start()]
            + " " * (title_match.end() - title_match.start())
            + raw[title_match.end() :]
        )
    masked_lowered = masked_raw.lower()
    lowered = masked_lowered

    # --- theme / palette -------------------------------------------------
    theme = _detect_theme(lowered)
    palette_cue = bool(
        re.search(
            r"配色|色板|颜色|palette|colou?r|色系|色调", lowered, re.IGNORECASE
        )
    )
    palette = _detect_palette(lowered, theme, palette_cue)
    theme_cue = bool(
        re.search(
            r"风格|样式|主题|style|theme|杂志|期刊|背景|模式",
            lowered,
            re.IGNORECASE,
        )
    )
    if theme is not None and theme_cue:
        patch["style.theme"] = theme
        if theme == "dark":
            patch["style.background"] = "dark"
        if palette is None and theme in _THEME_TO_PALETTE:
            patch["style.palette"] = _THEME_TO_PALETTE[theme]
    if palette is not None:
        patch["style.palette"] = palette

    # --- background ------------------------------------------------------
    if re.search(
        r"透明(?:背景|底)?|背景透明|transparent|"
        r"background\s*(?:=|is|:)?\s*transparent|"
        r"背景\s*(?:改成|改为|设为|调成|换成|为|是|[:：])?\s*透明",
        lowered,
    ):
        patch["style.background"] = "transparent"
    elif re.search(
        r"(?:白色|白底)背景?|白底|white\s+background|"
        r"background\s*(?:=|is|:)?\s*white|"
        r"背景\s*(?:改成|改为|设为|调成|换成|为|是|[:：])?\s*白色",
        lowered,
    ):
        patch["style.background"] = "white"
    elif re.search(
        r"(?:深色|暗色|黑色|暗黑)背景|"
        r"background\s*(?:=|is|:)?\s*dark|dark\s+background|"
        r"背景\s*(?:改成|改为|设为|调成|换成|为|是|[:：])?\s*(?:深色|暗色|黑色|暗黑)",
        lowered,
    ):
        patch["style.background"] = "dark"
        patch.setdefault("style.theme", "dark")

    # --- font family -----------------------------------------------------
    if re.search(
        r"sans[\s-]*serif|无衬线|非衬线|(?<![a-z])sans(?![a-z])", lowered
    ):
        patch["style.font_family"] = "sans"
    elif re.search(r"serif|衬线", lowered):
        patch["style.font_family"] = "serif"

    # --- font size -------------------------------------------------------
    m = re.search(
        r"(?:字体(?:大小|尺寸)?|字号|font[\s_-]*size|base[\s_-]*size|font)"
        r"[^\d\n]{0,12}(\d{1,2}(?:\.\d+)?)",
        lowered,
    )
    if not m:
        m = re.search(
            r"(\d{1,2}(?:\.\d+)?)\s*(?:pt|px|号)\s*(?:字体|字号)?", lowered
        )
    if m:
        patch["style.font_size"] = int(
            round(_clamp(float(m.group(1)), 8, 36))
        )
    else:
        inc = bool(
            re.search(
                r"(?:字体|字号).{0,4}(?:大一点|大点|大一些|调大|增大|放大|大字|偏大)|"
                r"(?:字体|字号).{0,4}太小|"
                r"font.{0,12}(?:too small|bigger|larger|increase)|"
                r"(?:调大|增大|放大)\s*(?:字体|字号)|larger font|bigger font",
                lowered,
            )
        )
        dec = bool(
            re.search(
                r"(?:字体|字号).{0,4}(?:小一点|小点|小一些|调小|减小|缩小|偏小)|"
                r"(?:字体|字号).{0,4}太大|"
                r"font.{0,12}(?:too large|smaller|decrease)|"
                r"(?:调小|减小|缩小)\s*(?:字体|字号)|smaller font",
                lowered,
            )
        )
        if inc and not dec:
            patch["style.font_size"] = int(
                round(_clamp(float(base_style.font_size) + 3, 8, 36))
            )
        elif dec and not inc:
            patch["style.font_size"] = int(
                round(_clamp(float(base_style.font_size) - 3, 8, 36))
            )

    # --- label size ------------------------------------------------------
    m = re.search(
        r"(?:label[\s_-]*size|标签字号|标注字号|标签大小|标注大小)"
        r"[^\d\n]{0,12}(\d+(?:\.\d+)?)",
        lowered,
    )
    if m:
        patch["style.label_size"] = round(
            _clamp(float(m.group(1)), 1, 12), 2
        )
    else:
        if re.search(
            r"(?:标签|标注|label).{0,4}(?:大|调大|增大|放大|大一点|大点)",
            lowered,
        ):
            patch["style.label_size"] = round(
                _clamp(float(base_style.label_size) + 1, 1, 12), 2
            )
        elif re.search(
            r"(?:标签|标注|label).{0,4}(?:小|调小|缩小|小一点|小点)",
            lowered,
        ):
            patch["style.label_size"] = round(
                _clamp(float(base_style.label_size) - 1, 1, 12), 2
            )

    # --- label rotation --------------------------------------------------
    if re.search(
        r"(?:不要|不用|取消|去掉|关闭)\s*(?:旋转|倾斜)|"
        r"不(?:要|用)?\s*(?:旋转|倾斜)|"
        r"(?:标签|标注).{0,3}不(?:要|用)?\s*(?:旋转|倾斜)|"
        r"(?:no|without)\s+rotat|horizontal\s+labels",
        lowered,
    ):
        patch["style.label_rotation"] = False
    elif re.search(
        r"旋转|倾斜|斜着|横过来|rotat(?:e|ion)|label_rotation", lowered
    ):
        patch["style.label_rotation"] = True

    # --- grid ------------------------------------------------------------
    if re.search(
        r"(?:不要|不用|不显示|不|取消|去掉|关闭|隐藏|无|移除)"
        r"\s*(?:显示)?\s*网格|"
        r"网格\s*(?:不(?:显示|要|用)|取消|去掉|关闭|隐藏|移除)|"
        r"(?:网格|grid).{0,2}不(?:显示|要|用)|"
        r"(?:no|without|remove)\s+grid|grid\s*off",
        lowered,
    ):
        patch["style.show_grid"] = False
    elif re.search(r"网格|grid", lowered):
        patch["style.show_grid"] = True

    # --- figure size / dpi ----------------------------------------------
    m = re.search(
        r"(?:宽度?|图宽|图片宽|figure\s*width|width)\s*"
        r"(?:=|为|改成|改为|设为|调到|调成|:)?\s*(\d+(?:\.\d+)?)",
        lowered,
    )
    if m:
        patch["style.figure_width"] = round(
            _clamp(float(m.group(1)), 2, 30), 2
        )
    elif re.search(r"(?:调宽|宽一点|宽一些|加宽|wider)", lowered):
        patch["style.figure_width"] = round(
            _clamp(float(base_style.figure_width) + 1, 2, 30), 2
        )
    m = re.search(
        r"(?:高度?|图高|图片高|figure\s*height|height)\s*"
        r"(?:=|为|改成|改为|设为|调到|调成|:)?\s*(\d+(?:\.\d+)?)",
        lowered,
    )
    if m:
        patch["style.figure_height"] = round(
            _clamp(float(m.group(1)), 2, 30), 2
        )
    elif re.search(r"(?:调高|高一点|高一些|加高|taller)", lowered):
        patch["style.figure_height"] = round(
            _clamp(float(base_style.figure_height) + 1, 2, 30), 2
        )
    m = re.search(
        r"(?:dpi|分辨率)\s*(?:=|为|改成|设为|调到|调成|:)?\s*(\d{2,4})",
        lowered,
    )
    if m:
        patch["style.dpi"] = int(
            round(_clamp(float(m.group(1)), 72, 1200))
        )

    # --- title -----------------------------------------------------------
    if title_value:
        patch["style.title"] = title_value

    # --- clutter ---------------------------------------------------------
    if re.search(
        r"太乱|很乱|混乱|太挤|拥挤|重叠|看不清|太复杂|花哨|"
        r"cluttered|messy|too\s+busy|overlap",
        lowered,
    ):
        patch["style.show_grid"] = False
        patch["style.label_rotation"] = True

    # --- role colors -----------------------------------------------------
    patch.update(_extract_role_colors(masked_raw))
    return patch


# --- annotation highlights -------------------------------------------------

_CLEAR_HIGHLIGHT_RE = re.compile(
    r"(?:取消|去掉|不要|清除|移除|停止)\s*(?:标注|标记|高亮|标出|highlight)|"
    r"unhighlight|clear\s+highlights?|no\s+highlights?",
    re.IGNORECASE,
)
_ANNOTATION_CUE_RE = re.compile(
    r"标注|标出|标记|高亮|label|highlight", re.IGNORECASE
)
_TOP_N_UP_RE = re.compile(
    r"top\s*(\d+)\s*(?:个\s*)?"
    r"(?:上调|(?<![a-z])(?:upregulated|up)(?![a-z]))|"
    r"上调(?:基因)?\s*(?:前|top)\s*(\d+)\s*(?:个)?",
    re.IGNORECASE,
)
_TOP_N_DOWN_RE = re.compile(
    r"top\s*(\d+)\s*(?:个\s*)?"
    r"(?:下调|(?<![a-z])(?:downregulated|down)(?![a-z]))|"
    r"下调(?:基因)?\s*(?:前|top)\s*(\d+)\s*(?:个)?",
    re.IGNORECASE,
)
_HIGHLIGHT_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "the", "gene", "genes", "plot", "figure", "chart",
        "style", "theme", "palette", "color", "colour", "label", "labels",
        "highlight", "mark", "annotate", "with", "using", "use", "to", "in",
        "on", "top", "vs", "nature", "lancet", "nejm", "jama", "aaas", "jco",
        "minimal", "classic", "npg", "okabe", "grid", "font", "fontsize",
        "size", "width", "height", "dpi", "rotate", "rotation", "true",
        "false", "p", "q", "fdr", "padj", "pvalue", "value", "values",
        "threshold", "cutoff", "red", "blue", "green", "yellow", "background",
        "transparent", "serif", "sans", "cell", "dark", "heat", "set1",
        "pastel", "viridis", "only", "just", "add",
    }
)
_GENE_TOKEN = r"[A-Za-z][A-Za-z0-9_.-]*"
_GENE_SEP = r"(?:\s*(?:[,，、/]|和|与|及|\band\b)\s*)"
_GENE_LIST = rf"({_GENE_TOKEN}(?:{_GENE_SEP}{_GENE_TOKEN})*)"
_HIGHLIGHT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"(?:把|将|给)\s*{_GENE_LIST}\s*(?:也|都)?\s*"
        r"(?:标出(?:来)?|标注(?:出|上|来)?|标记|高亮|标一下|点上)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:标出(?:来)?|标注(?:出|上|来)?|标记|高亮|highlight|label|"
        rf"annotate|mark|加上|添加|(?<![a-z])add(?![a-z]))"
        rf"\s*(?:一下)?\s*(?:基因|genes?)?\s*{_GENE_LIST}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_GENE_LIST}\s*(?:标出(?:来)?|标注(?:出|上)?|标记|高亮)",
        re.IGNORECASE,
    ),
)


def _extract_highlight_genes(raw: str) -> list[str] | None:
    tokens: list[str] = []
    for pattern in _HIGHLIGHT_PATTERNS:
        for match in pattern.finditer(raw):
            chunk = match.group(1)
            for token in re.split(
                r"\s*(?:[,，、/]|和|与|及|\band\b)\s*",
                chunk,
                flags=re.IGNORECASE,
            ):
                token = token.strip(" .;:，。；：")
                if not token:
                    continue
                if token.lower() in _HIGHLIGHT_STOPWORDS:
                    continue
                if len(token) < 2:
                    continue
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", token):
                    continue
                if token not in tokens:
                    tokens.append(token)
        if tokens:
            break
    return tokens or None


def _top_n_number(match: re.Match[str]) -> int:
    for group in match.groups():
        if group is not None:
            return int(group)
    raise VisualizationPatchError("top-n label phrase is missing a count")


def _extract_annotation_patch(
    raw: str,
    lowered: str,
    current_spec: VisualizationSpec | None,
) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if _CLEAR_HIGHLIGHT_RE.search(raw):
        patch["annotations.highlight_genes"] = []
        return patch

    if _ANNOTATION_CUE_RE.search(lowered):
        up_match = _TOP_N_UP_RE.search(lowered)
        if up_match is not None:
            patch["annotations.top_n_up"] = _top_n_number(up_match)
        down_match = _TOP_N_DOWN_RE.search(lowered)
        if down_match is not None:
            patch["annotations.top_n_down"] = _top_n_number(down_match)

    genes = _extract_highlight_genes(raw)
    if genes is not None:
        additive = bool(
            re.search(
                r"也|还|同时|加上|以及|外加|(?<![a-z])add(?![a-z])",
                lowered,
            )
        ) and not re.search(r"只\s*(?:标记|标注|标出|高亮)", lowered)
        if additive:
            existing: list[str] = []
            if isinstance(current_spec, VisualizationSpec) and isinstance(
                current_spec.annotations, dict
            ):
                raw_existing = current_spec.annotations.get("highlight_genes")
                if isinstance(raw_existing, (list, tuple)):
                    for token in raw_existing:
                        if isinstance(token, str):
                            cleaned = token.strip()
                            if cleaned and cleaned not in existing:
                                existing.append(cleaned)
            merged = list(existing)
            for gene in genes:
                if gene not in merged:
                    merged.append(gene)
            patch["annotations.highlight_genes"] = merged
        else:
            patch["annotations.highlight_genes"] = list(genes)
    return patch


# --- PCA deterministic patterns (WP2-C2) -----------------------------------

_PCA_GROUP_CUE_SOURCE = (
    r"只显示|仅显示|只看|只保留|仅保留|"
    r"筛选(?:出|掉)?|过滤(?:出|掉)?|"
    r"(?<![a-z])show\s+only(?![a-z])|"
    r"(?<![a-z])only\s+show(?![a-z])|"
    r"(?<![a-z])filter\s+to(?![a-z])"
)
_PCA_GROUP_CUE_RE = re.compile(_PCA_GROUP_CUE_SOURCE, re.IGNORECASE)
_PCA_GROUP_TRAILER_RE = re.compile(
    r"(?:\s*(?:的\s*)?(?:分组|组|样本|"
    r"(?<![a-z])groups?(?![a-z])|(?<![a-z])samples?(?![a-z])))+"
    r"\s*(?:的\s*)?(?:样本|(?<![a-z])samples?(?![a-z]))?\s*$",
    re.IGNORECASE,
)
_PCA_TOKEN_SPLIT_RE = re.compile(
    r"\s*(?:[,，、/;；]|和|与|及|\band\b)\s*", re.IGNORECASE
)
_PCA_GROUP_TOKEN_RE = re.compile(
    r"[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]*"
)
_PCA_GROUP_STOPWORDS: frozenset[str] = frozenset(
    {
        "组", "分组", "样本", "样本组", "点", "标签", "样本标签", "的",
        "sample", "samples", "group", "groups", "the", "only", "and",
    }
)
_PCA_SAMPLE_TOKEN = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_PCA_SAMPLE_SEP = r"(?:\s*(?:[,，、/;；]|和|与|及|\band\b)\s*)"
_PCA_SAMPLE_LIST = (
    rf"({_PCA_SAMPLE_TOKEN}(?:{_PCA_SAMPLE_SEP}{_PCA_SAMPLE_TOKEN})*)"
)
_PCA_SAMPLE_CUE = r"(?:样本|(?<![a-z])samples?(?![a-z]))"
_PCA_HIGHLIGHT_VERB = (
    r"(?:只标记|仅标记|标记|标注|高亮|标出|"
    r"(?<![a-z])highlight(?![a-z])|(?<![a-z])label(?![a-z])|"
    r"(?<![a-z])mark(?![a-z]))"
)
_PCA_HIGHLIGHT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"{_PCA_HIGHLIGHT_VERB}\s*(?:一下)?\s*{_PCA_SAMPLE_CUE}\s*"
        rf"{_PCA_SAMPLE_LIST}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_PCA_HIGHLIGHT_VERB}\s*(?:一下)?\s*{_PCA_SAMPLE_LIST}\s*"
        rf"{_PCA_SAMPLE_CUE}",
        re.IGNORECASE,
    ),
)
_PCA_CLEAR_HIGHLIGHT_RE = re.compile(
    r"(?:取消|去掉|不要|清除|移除|停止|关闭)\s*(?:样本\s*)?"
    r"(?:标注|标记|高亮|标出|highlight)|"
    r"(?<![a-z])unhighlight(?![a-z])|"
    r"(?<![a-z])clear\s+(?:sample\s+)?highlights?(?![a-z])|"
    r"(?<![a-z])no\s+sample\s+highlights?(?![a-z])",
    re.IGNORECASE,
)
_PCA_HIDE_LABELS_RE = re.compile(
    r"(?:隐藏掉?|不显示|不要显示|别显示|关闭|去掉|取消|hide)\s*"
    r"(?:样本\s*|samples?\s+)?"
    r"(?:标签|名称|名|样本标签|样本名称|样本名|labels?|sample\s+labels?)|"
    r"(?:样本\s*)?(?:标签|名称|名)\s*(?:隐藏|不显示|不要显示|关闭|去掉)|"
    r"(?<![a-z])(?:do\s+not|don't|dont)\s+show\s+"
    r"(?:sample\s+)?labels?(?![a-z])|"
    r"(?<![a-z])no\s+sample\s+labels?(?![a-z])",
    re.IGNORECASE,
)
_PCA_SHOW_LABELS_RE = re.compile(
    r"(?:显示|展示|开启|打开|(?<![a-z])show(?![a-z])|"
    r"(?<![a-z])display(?![a-z]))\s*"
    r"(?:样本\s*|samples?\s+)?"
    r"(?:标签|名称|名|样本标签|样本名称|样本名|labels?|sample\s+labels?)",
    re.IGNORECASE,
)


def _extract_pca_groups(raw: str) -> list[str] | None:
    cue_match = _PCA_GROUP_CUE_RE.search(raw)
    if cue_match is None:
        return None
    tail = re.split(
        r"[。！？!?\n]", raw[cue_match.end() :], maxsplit=1
    )[0]
    trailer = _PCA_GROUP_TRAILER_RE.search(tail)
    if trailer is None:
        return None
    chunk = tail[: trailer.start()]
    tokens: list[str] = []
    for raw_token in _PCA_TOKEN_SPLIT_RE.split(chunk):
        token = raw_token.strip().strip("\"'“”‘’")
        if token.endswith("组") and len(token) > 1:
            token = token[:-1].strip()
        if not token or token in tokens:
            continue
        tokens.append(token)
    if not tokens:
        return None
    for token in tokens:
        if not _PCA_GROUP_TOKEN_RE.fullmatch(token):
            return None
        if token.lower() in _PCA_GROUP_STOPWORDS:
            return None
        if any(ch in token for ch in "<>=点"):
            return None
        if _THRESHOLD_KEYWORD_RE.search(token):
            return None
        if _NUMBER_RE.fullmatch(token):
            return None
    return tokens


def _extract_pca_highlight_samples(raw: str) -> list[str]:
    tokens: list[str] = []
    for pattern in _PCA_HIGHLIGHT_PATTERNS:
        for match in pattern.finditer(raw):
            for raw_token in _PCA_TOKEN_SPLIT_RE.split(match.group(1)):
                token = raw_token.strip(" .;:，。；：")
                if not token or token in tokens:
                    continue
                tokens.append(token)
        if tokens:
            break
    return tokens


def _extract_pca_annotation_patch(raw: str) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if _PCA_CLEAR_HIGHLIGHT_RE.search(raw):
        patch["annotations.highlight_samples"] = []
    else:
        samples = _extract_pca_highlight_samples(raw)
        if samples:
            patch["annotations.highlight_samples"] = samples
    if _PCA_HIDE_LABELS_RE.search(raw):
        patch["annotations.show_labels"] = False
    elif _PCA_SHOW_LABELS_RE.search(raw):
        patch["annotations.show_labels"] = True
    return patch


def _parse_pca_intent(
    raw: str,
    meta: dict[str, Any],
) -> VisualizationIntent | None:
    groups = _extract_pca_groups(raw)
    annotation_patch = _extract_pca_annotation_patch(raw)
    if not groups and not annotation_patch:
        return None
    if groups and annotation_patch:
        return _intent_with_meta(
            meta,
            needs_clarification=True,
            clarification_question=_CLARIFICATION_MIXED,
        )
    if groups:
        return _intent_with_meta(
            meta,
            operation=VisualizationOperation.DISPLAY_FILTER,
            patch={"filters.display_only.groups": groups},
        )
    return _intent_with_meta(
        meta,
        operation=VisualizationOperation.ANNOTATION_UPDATE,
        patch=annotation_patch,
    )


# --- enrichment deterministic patterns (WP2-D) -----------------------------

_ENRICHMENT_TOP_N_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"前\s*(\d+)\s*个?\s*(?:通路|pathways?|terms?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![a-z])top\s*(\d+)\s*(?:个\s*)?(?:通路|pathways?|terms?)",
        re.IGNORECASE,
    ),
)
_ENRICHMENT_MIN_GENE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"至少\s*(\d+)\s*个?\s*基因", re.IGNORECASE),
    re.compile(
        r"基因(?:数|数量|数目)?\s*(?:至少|不少于|不低于|>=|≥)\s*(\d+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![a-z])at\s+least\s+(\d+)\s+genes?(?![a-z])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![a-z])min(?:imum)?(?:_|\s+)gene(?:_|\s+)count\s*"
        r"(?:>=|≥|of|=|:)?\s*(\d+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![a-z])min(?:imum)?\s+(\d+)\s+genes?(?![a-z])",
        re.IGNORECASE,
    ),
)
_ENRICHMENT_CLEAR_HIGHLIGHT_RE = re.compile(
    r"(?:取消|去掉|清除|移除|停止|关闭|不要)\s*(?:所有\s*)?"
    r"(?:通路\s*(?:的)?\s*)?(?:高亮|标注|标记|标出|highlight)"
    r"\s*(?:通路|pathways?|terms?)?|"
    r"(?:取消|去掉|清除|移除|停止|关闭|不要)\s*(?:所有\s*)?"
    r"(?:高亮|标注|标记|标出)\s*(?:通路|pathways?|terms?)|"
    r"(?<![a-z])unhighlight(?![a-z])"
    r"(?:\s+(?:the\s+)?(?:highlighted\s+)?(?:pathways?|terms?))?|"
    r"(?<![a-z])(?:clear|remove|reset)(?![a-z])\s+"
    r"(?:the\s+)?(?:highlighted\s+|pathway\s+|term\s+)*"
    r"(?:highlights?|pathways?|terms?)"
    r"(?:\s+(?:highlights?|pathways?|terms?))?",
    re.IGNORECASE,
)
_ENRICHMENT_HIGHLIGHT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:只标记|仅标记|只高亮|仅高亮|只标注|仅标注|高亮|标记|标注|标出|"
        r"(?<![a-z])highlight(?![a-z])|(?<![a-z])mark(?![a-z])|"
        r"(?<![a-z])label(?![a-z])|(?<![a-z])annotate(?![a-z]))"
        r"\s*(?:一下)?\s*(?:通路|pathways?|terms?)"
        r"\s*(?:[:：]|为|是|of|named|with)?\s*"
        r"([^\n。！？!?]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:把|将)\s*(?:通路|pathways?|terms?)\s+"
        r"([^\n。！？!?]+?)\s*"
        r"(?:高亮|标注|标记|标出|(?<![a-z])highlight(?![a-z]))(?:\s*一下)?",
        re.IGNORECASE,
    ),
)
_ENRICHMENT_TERM_SPLIT_RE = re.compile(
    r"\s*(?:[,，、;；]|和|与|及|\band\b)\s*", re.IGNORECASE
)
_ENRICHMENT_TERM_STOP_RE = re.compile(
    r"(?:[，,;；。！？!?\n]\s*)?(?:把|将|标题|"
    r"(?<![a-z])title(?![a-z])|改成|改为|换成|换为|换(?:个|成|为)?|"
    r"设为|设置|颜色|配色|样式|主题|字体|字号|网格|旋转|标签|"
    r"显示前|只显示|仅显示|padj|至少|"
    r"(?<![a-z])(?:style|theme|palette)(?![a-z])|"
    r"(?<![a-z])at\s+least(?![a-z])|(?<![a-z])min\s+gene(?![a-z])|"
    r"(?<![a-z])show\s+top(?![a-z])|(?<![a-z])top\s*\d+)",
    re.IGNORECASE,
)
_ENRICHMENT_STYLE_VALUE_PREFIX_RE = re.compile(
    r"(?:标题|(?<![a-z])title(?![a-z])|改成|改为|换成|换为|设为|设置|"
    r"颜色|配色|样式|主题|字体|字号)\s*(?:[:：=为]|to\s+)?\s*$",
    re.IGNORECASE,
)


def _extract_enrichment_display_patch(
    lowered: str,
) -> tuple[dict[str, Any], str]:
    patch: dict[str, Any] = {}
    spans: list[tuple[int, int]] = []
    for patterns, path in (
        (_ENRICHMENT_TOP_N_PATTERNS, "filters.display_only.top_n"),
        (_ENRICHMENT_MIN_GENE_PATTERNS, "filters.display_only.min_gene_count"),
    ):
        for pattern in patterns:
            match = pattern.search(lowered)
            if match is None:
                continue
            patch[path] = int(match.group(1))
            spans.append((match.start(), match.end()))
            break
    if not spans:
        return patch, lowered
    masked = list(lowered)
    for start, end in spans:
        for index in range(start, end):
            masked[index] = " "
    return patch, "".join(masked)


def _mask_enrichment_title_spans(raw: str) -> str:
    masked = list(raw)
    for match in _TITLE_RE.finditer(raw):
        for index in range(match.start(), match.end()):
            masked[index] = " "
    return "".join(masked)


def _trim_enrichment_terms_chunk(raw_chunk: str) -> str:
    stop = _ENRICHMENT_TERM_STOP_RE.search(raw_chunk)
    if stop is not None:
        return raw_chunk[: stop.start()]
    return raw_chunk


def _enrichment_match_is_style_value(raw: str, match_start: int) -> bool:
    prefix = raw[:match_start]
    clause = re.split(r"[，,。；;\n]", prefix)[-1]
    return bool(_ENRICHMENT_STYLE_VALUE_PREFIX_RE.search(clause))


def _normalize_enrichment_terms(raw_chunk: str) -> list[str]:
    terms: list[str] = []
    for token in _ENRICHMENT_TERM_SPLIT_RE.split(raw_chunk):
        cleaned = token.strip().strip("\"'“”‘’ .;:，。；：")
        if not cleaned or cleaned in terms:
            continue
        terms.append(cleaned)
    return terms


def _extract_enrichment_annotation_patch(raw: str) -> dict[str, Any]:
    masked_raw = _mask_enrichment_title_spans(raw)
    if _ENRICHMENT_CLEAR_HIGHLIGHT_RE.search(masked_raw):
        return {"annotations.highlight_terms": []}
    for pattern in _ENRICHMENT_HIGHLIGHT_PATTERNS:
        for match in pattern.finditer(masked_raw):
            if _enrichment_match_is_style_value(raw, match.start()):
                continue
            chunk = _trim_enrichment_terms_chunk(match.group(1))
            terms = _normalize_enrichment_terms(chunk)
            if terms:
                return {"annotations.highlight_terms": terms}
    return {}


def _finish_enrichment_intent(
    raw: str,
    meta: dict[str, Any],
    *,
    threshold_intent: VisualizationIntent | None,
    display_patch: dict[str, Any],
    style_patch: dict[str, Any],
) -> VisualizationIntent | None:
    annotation_patch = _extract_enrichment_annotation_patch(raw)
    style_present = bool(style_patch)
    if threshold_intent is not None:
        if threshold_intent.needs_clarification:
            return threshold_intent
        if threshold_intent.operation is VisualizationOperation.DISPLAY_FILTER:
            if annotation_patch or style_present:
                return _intent_with_meta(
                    meta,
                    needs_clarification=True,
                    clarification_question=_CLARIFICATION_MIXED,
                )
            patch = dict(threshold_intent.patch or {})
            patch.update(display_patch)
            if patch == dict(threshold_intent.patch or {}):
                return threshold_intent
            return _intent_with_meta(
                meta,
                operation=VisualizationOperation.DISPLAY_FILTER,
                patch=patch,
            )
        if threshold_intent.operation is VisualizationOperation.ANNOTATION_UPDATE:
            if display_patch or annotation_patch or style_present:
                return _intent_with_meta(
                    meta,
                    needs_clarification=True,
                    clarification_question=_CLARIFICATION_MIXED,
                )
        return threshold_intent
    active = [bool(display_patch), bool(annotation_patch), style_present]
    if sum(active) > 1:
        return _intent_with_meta(
            meta,
            needs_clarification=True,
            clarification_question=_CLARIFICATION_MIXED,
        )
    if display_patch:
        return _intent_with_meta(
            meta,
            operation=VisualizationOperation.DISPLAY_FILTER,
            patch=display_patch,
        )
    if annotation_patch:
        return _intent_with_meta(
            meta,
            operation=VisualizationOperation.ANNOTATION_UPDATE,
            patch=annotation_patch,
        )
    return None


# --- public parser ---------------------------------------------------------


def parse_visualization_intent(
    text: str,
    *,
    chart_type: str,
    current_spec: VisualizationSpec | None = None,
    target_visualization_id: str | None = None,
    confidence: float | None = None,
) -> VisualizationIntent:
    """Parse a natural-language visualization request deterministically.

    Priority: control intents -> analysis/new-analysis/chart-type change ->
    threshold classification (reference line vs display filter vs recalc vs
    clarification) -> style -> annotation -> clarification.
    """
    raw = text if isinstance(text, str) else str(text or "")
    normalized = " ".join(raw.split())
    lowered = raw.lower()
    meta: dict[str, Any] = {
        "raw_user_request": raw,
        "normalized_request": normalized,
        "target_visualization_id": target_visualization_id,
        "confidence": confidence,
    }

    control_intent = _parse_control_intent(raw, lowered, meta)
    if control_intent is not None:
        return validate_intent(control_intent, chart_type=chart_type)

    if _ANALYSIS_UPDATE_RE.search(lowered):
        return validate_intent(
            _intent_with_meta(
                meta,
                operation=VisualizationOperation.ANALYSIS_UPDATE,
                patch={},
            ),
            chart_type=chart_type,
        )
    if _NEW_ANALYSIS_RE.search(lowered):
        return validate_intent(
            _intent_with_meta(
                meta,
                operation=VisualizationOperation.NEW_ANALYSIS,
                patch={},
            ),
            chart_type=chart_type,
        )
    chart_change_target = _match_chart_type_change(lowered)
    if chart_change_target is not None:
        return validate_intent(
            _intent_with_meta(
                meta,
                operation=VisualizationOperation.CHART_TYPE_CHANGE,
                target_chart_type=chart_change_target,
                patch={},
            ),
            chart_type=chart_type,
        )

    threshold_lowered = lowered
    enrichment_display: dict[str, Any] = {}
    if chart_type == "enrichment_dotplot":
        enrichment_display, threshold_lowered = _extract_enrichment_display_patch(
            lowered
        )
    threshold_intent = _parse_threshold_intent(
        threshold_lowered,
        meta,
        display_filter_hint=bool(enrichment_display),
    )
    if chart_type == "enrichment_dotplot":
        enrichment_intent = _finish_enrichment_intent(
            raw,
            meta,
            threshold_intent=threshold_intent,
            display_patch=enrichment_display,
            style_patch=_extract_style_patch(raw, lowered, current_spec),
        )
        if enrichment_intent is not None:
            return validate_intent(enrichment_intent, chart_type=chart_type)
    if threshold_intent is not None:
        return validate_intent(threshold_intent, chart_type=chart_type)

    if chart_type == "pca":
        pca_intent = _parse_pca_intent(raw, meta)
        if pca_intent is not None:
            return validate_intent(pca_intent, chart_type=chart_type)

    style_patch = _extract_style_patch(raw, lowered, current_spec)
    annotation_patch = _extract_annotation_patch(raw, lowered, current_spec)
    if style_patch and annotation_patch:
        return validate_intent(
            _intent_with_meta(
                meta,
                needs_clarification=True,
                clarification_question=_CLARIFICATION_MIXED,
            ),
            chart_type=chart_type,
        )
    if style_patch:
        return validate_intent(
            _intent_with_meta(
                meta,
                operation=VisualizationOperation.STYLE_UPDATE,
                patch=style_patch,
            ),
            chart_type=chart_type,
        )
    if annotation_patch:
        return validate_intent(
            _intent_with_meta(
                meta,
                operation=VisualizationOperation.ANNOTATION_UPDATE,
                patch=annotation_patch,
            ),
            chart_type=chart_type,
        )
    return validate_intent(
        _intent_with_meta(
            meta,
            needs_clarification=True,
            clarification_question=_CLARIFICATION_UNKNOWN,
        ),
        chart_type=chart_type,
    )
