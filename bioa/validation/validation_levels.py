"""Skill validation maturity levels (BioA 2.0 WP1).

The levels form an evidence hierarchy.  Passing lower-level tests never
automatically promotes a Skill: a validation report must explicitly record
evidence at the claimed level (and, for L4, a human expert review).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ValidationLevel(str, Enum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"
    L4 = "L4"


@dataclass(frozen=True)
class ValidationLevelDefinition:
    level: ValidationLevel
    name: str
    label: str
    description: str
    minimum_evidence: str


LEVEL_ORDER: tuple[ValidationLevel, ...] = (
    ValidationLevel.L0,
    ValidationLevel.L1,
    ValidationLevel.L2,
    ValidationLevel.L3,
    ValidationLevel.L4,
)

VALIDATION_LEVELS: dict[ValidationLevel, ValidationLevelDefinition] = {
    ValidationLevel.L0: ValidationLevelDefinition(
        level=ValidationLevel.L0,
        name="Prototype",
        label="Experimental",
        description="Basic structure and interface are identifiable; contract parses.",
        minimum_evidence="Skill contract parses and declares entrypoint/inputs/outputs.",
    ),
    ValidationLevel.L1: ValidationLevelDefinition(
        level=ValidationLevel.L1,
        name="Functional",
        label="Functional",
        description="Execution and output behavior are verified.",
        minimum_evidence=(
            "Discovery/loading, required input handling, successful execution, "
            "output artifact integrity, error handling, provenance and required "
            "output schema checks pass."
        ),
    ),
    ValidationLevel.L2: ValidationLevelDefinition(
        level=ValidationLevel.L2,
        name="Statistical Known-Answer",
        label="Statistically validated",
        description=(
            "Statistical outputs match independently established expected results "
            "on a deterministic known-answer dataset."
        ),
        minimum_evidence=(
            "L1 evidence plus known-answer statistical assertions (estimates, "
            "significance, directions, adjusted p-values) with explicit tolerances."
        ),
    ),
    ValidationLevel.L3: ValidationLevelDefinition(
        level=ValidationLevel.L3,
        name="Independent Real Dataset",
        label="Dataset validated",
        description="Validation on an independent real-world dataset.",
        minimum_evidence=(
            "L2 evidence plus documented independent real dataset, provenance and "
            "expected behavior."
        ),
    ),
    ValidationLevel.L4: ValidationLevelDefinition(
        level=ValidationLevel.L4,
        name="Expert Reviewed",
        label="Expert reviewed",
        description="Explicit domain-expert review with documented approval.",
        minimum_evidence=(
            "L3 evidence plus explicit domain-expert review, documented approval "
            "and limitations; never assigned automatically."
        ),
    ),
}


def parse_level(value: str | ValidationLevel) -> ValidationLevel:
    if isinstance(value, ValidationLevel):
        return value
    text = str(value or "").strip().upper()
    try:
        return ValidationLevel(text)
    except ValueError as exc:
        allowed = [item.value for item in LEVEL_ORDER]
        raise ValueError(f"invalid validation level {value!r}; expected one of {allowed}") from exc


def level_rank(level: str | ValidationLevel) -> int:
    return LEVEL_ORDER.index(parse_level(level))


def level_definition(level: str | ValidationLevel) -> ValidationLevelDefinition:
    return VALIDATION_LEVELS[parse_level(level)]


def level_at_least(level: str | ValidationLevel, required: str | ValidationLevel) -> bool:
    return level_rank(level) >= level_rank(required)


def levels_up_to(level: str | ValidationLevel) -> tuple[ValidationLevel, ...]:
    return LEVEL_ORDER[: level_rank(level) + 1]


class ValidationStatus(str, Enum):
    """Effective validation status reported for a Skill / report."""

    VALID = "VALID"
    STALE = "STALE"
    FAILED = "FAILED"
    NOT_VALIDATED = "NOT_VALIDATED"
