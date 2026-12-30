"""Deterministic, evidence-backed practical data understanding (Beta WP3).

``DataUnderstandingResult`` is a structured, JSON-serializable view of what
the profiler and metadata tables actually observed for one dataset.  Every
field keeps its epistemic status: inferred values are never upgraded to
confirmed facts, uncertain expression scales are flagged for confirmation,
and group-column choices keep their ranking/margin evidence.

No LLM, R, network or source-file mutation is involved.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from bioa.data.dataset_spec import DatasetFile, DatasetSpec, FieldStatus
from bioa.data.interview import DataInterviewer
from bioa.data.profiler import DataProfiler, ProfileResult
from bioa.data.table_io import detect_format

SCHEMA_VERSION = "bioa.data_understanding/v1"
_MATRIX_ORIENTATIONS = ("features_x_samples", "samples_x_features")
_CONFIRMED_STATUSES = {FieldStatus.USER_CONFIRMED, FieldStatus.USER_PROVIDED}
_GROUP_AMBIGUITY_MARGIN = 2.0


class Confidence(BaseModel):
    score: float | None = None
    level: Literal["HIGH", "MEDIUM", "LOW"] = "LOW"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class FileUnderstanding(BaseModel):
    file_id: str
    path: str
    role: str | None = None
    file_type: str | None = None
    format: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    dimensions: dict[str, Any] = Field(default_factory=dict)
    header: list[str] = Field(default_factory=list)
    column_profiles: list[dict[str, Any]] = Field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class DataUnderstandingResult(BaseModel):
    schema_version: str = SCHEMA_VERSION
    dataset_id: str
    files: list[FileUnderstanding] = Field(default_factory=list)
    observations: list[str] = Field(default_factory=list)
    column_profiles: list[dict[str, Any]] = Field(default_factory=list)

    inferred_data_type: str | None = None
    data_type_confidence: Confidence = Field(default_factory=Confidence)
    candidate_profiles: list[dict[str, Any]] = Field(default_factory=list)

    inferred_expression_type: str | None = None
    expression_type_confidence: Confidence = Field(default_factory=Confidence)

    candidate_gene_column: str | None = None
    gene_column_confidence: Confidence = Field(default_factory=Confidence)
    candidate_sample_columns: list[str] = Field(default_factory=list)
    sample_columns_confidence: Confidence = Field(default_factory=Confidence)

    candidate_group_column: str | None = None
    candidate_group_columns: list[dict[str, Any]] = Field(default_factory=list)
    group_column_confidence: Confidence = Field(default_factory=Confidence)

    fields: dict[str, dict[str, Any]] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    required_user_confirmations: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @model_validator(mode="after")
    def _check_schema_version(self) -> "DataUnderstandingResult":
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"unsupported data understanding schema_version {self.schema_version!r}; "
                f"expected {SCHEMA_VERSION!r}"
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DataUnderstandingResult":
        if not isinstance(data, dict):
            raise ValueError("data understanding payload must be a JSON object")
        version = data.get("schema_version", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"unsupported data understanding schema_version {version!r}; "
                f"expected {SCHEMA_VERSION!r}"
            )
        return cls.model_validate(data)

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return target

    @classmethod
    def loads(cls, text: str) -> "DataUnderstandingResult":
        return cls.from_dict(json.loads(text))

    @classmethod
    def load(cls, path: str | Path) -> "DataUnderstandingResult":
        return cls.loads(Path(path).read_text(encoding="utf-8"))


# ----------------------------------------------------------------- helpers
def _level_from_score(score: float | None) -> str:
    if score is None:
        return "LOW"
    if score >= 0.8:
        return "HIGH"
    if score >= 0.5:
        return "MEDIUM"
    return "LOW"


def _fmt_num(value: Any) -> str:
    try:
        return f"{float(value):.6g}"
    except (TypeError, ValueError):
        return str(value)


def _resolve_path(path: Any) -> str | None:
    if not path:
        return None
    text = str(path)
    if text == "<memory>":
        return None
    try:
        return str(Path(text).resolve())
    except OSError:
        return text


def _file_id(role: str | None, sha256: str | None, path: str) -> str:
    key = f"{role or ''}:{sha256}" if sha256 else f"{role or ''}:{path}"
    return "file-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _file_format(dataset_file: DatasetFile) -> str | None:
    path = Path(dataset_file.path)
    suffix = path.suffix.lower().lstrip(".")
    if dataset_file.format and dataset_file.format.lower() not in {"gz"}:
        return dataset_file.format.lower()
    if suffix == "gz":
        return detect_format(path)
    if dataset_file.format:
        return dataset_file.format.lower()
    return detect_format(path) if suffix else None


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in list(value)[:50]]
    return str(value)


def _summarize_value(field: str, value: Any) -> Any:
    if value is None:
        return None
    if field == "experimental_design" and isinstance(value, dict):
        groups = value.get("groups") or {}
        group_counts: dict[str, Any] = {}
        if isinstance(groups, dict):
            for name, members in groups.items():
                group_counts[str(name)] = (
                    len(members) if isinstance(members, list) else members
                )
        summary: dict[str, Any] = {
            "groups": group_counts,
            "n_samples": value.get(
                "n_samples",
                sum(v for v in group_counts.values() if isinstance(v, int)),
            ),
            "sample_column": value.get("sample_column"),
            "group_column": value.get("group_column"),
            "batch_column": value.get("batch_column"),
            "pairing_column": value.get("pairing_column"),
            "technical_replicate_column": value.get("technical_replicate_column"),
            "biological_unit_column": value.get("biological_unit_column"),
            "timepoint_column": value.get("timepoint_column"),
            "source_file": value.get("source_file"),
        }
        return {k: v for k, v in summary.items() if v is not None or k == "groups"}
    if field == "sample_metadata" and isinstance(value, dict):
        summary = {}
        for key, item in value.items():
            if key == "samples" and isinstance(item, list):
                summary["n_samples"] = len(item)
                summary["sample_preview"] = [str(s) for s in item[:10]]
            else:
                summary[key] = _json_safe(item)
        return summary
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in list(value)[:50]]
    return str(value)


def _field_confidence(status: FieldStatus, record: Any) -> Confidence:
    if status in _CONFIRMED_STATUSES:
        score = float(record.confidence) if record is not None and record.confidence else 1.0
        return Confidence(
            score=round(min(1.0, score), 3),
            level="HIGH",
            reason=f"field status={status.value}",
        )
    if status == FieldStatus.SYSTEM_INFERRED:
        score = float(record.confidence) if record is not None else 0.5
        return Confidence(
            score=round(score, 3),
            level=_level_from_score(score),
            reason=f"field status={status.value} (inferred; not confirmed)",
        )
    return Confidence(score=0.0, level="LOW", reason=f"field status={status.value}")


# ----------------------------------------------------------- assessments
def _assess_data_type(
    profile_result: ProfileResult, spec: DatasetSpec
) -> tuple[str | None, Confidence]:
    candidates = list(profile_result.candidate_profiles or [])
    top = candidates[0] if candidates else None
    inferred = profile_result.data_type
    if not inferred and spec is not None and spec.data_type not in (None, "", "unknown"):
        inferred = spec.data_type
    if top is None:
        if inferred:
            rec = spec.fields.get("data_type") if spec is not None else None
            score = float(rec.confidence) if rec is not None else 0.4
            return inferred, Confidence(
                score=round(score, 3),
                level=_level_from_score(score),
                reason="from DatasetSpec; profiler produced no scored candidates",
            )
        return None, Confidence(
            score=None, level="LOW", reason="no data type candidate matched"
        )
    name = str(top.get("name"))
    score = float(top.get("score") or 0.0)
    margin: float | None = None
    if len(candidates) > 1:
        margin = round(score - float(candidates[1].get("score") or 0.0), 3)
    reasons = [str(r) for r in (top.get("reasons") or [])]
    hint = profile_result.expression_scale_hint
    if name == "counts_matrix":
        if (
            hint == "counts_like"
            and profile_result.all_integer
            and not profile_result.has_negative
        ):
            return name, Confidence(
                score=0.9,
                level="HIGH",
                reason="matrix layout with all non-negative integers and large range",
            )
        if hint in {"integer_ambiguous", None, "unknown"}:
            return name, Confidence(
                score=0.65,
                level="MEDIUM",
                reason="matrix layout matches counts profile, but numeric range is not decisive for raw counts",
            )
        return name, Confidence(
            score=0.7,
            level="MEDIUM",
            reason="matrix layout matches counts profile",
        )
    if name in {"expression_matrix", "expression_source"}:
        if score >= 4.0 and (margin is None or margin >= 1.0):
            return name, Confidence(
                score=round(min(0.95, 0.6 + score / 20.0), 3),
                level="HIGH",
                reason="gene × sample numeric matrix layout with clear profile lead",
            )
        if score >= 2.5:
            return name, Confidence(
                score=0.65,
                level="MEDIUM",
                reason="numeric matrix layout matched expression profile",
            )
        return name, Confidence(
            score=0.4, level="LOW", reason="weak expression matrix match"
        )
    reason = f"profile {name} scored {score}"
    if reasons:
        reason += f": {', '.join(reasons)}"
    if score >= 4.0 and (margin is None or margin >= 1.0):
        return name, Confidence(score=0.85, level="HIGH", reason=reason)
    if score >= 2.5:
        return name, Confidence(score=0.65, level="MEDIUM", reason=reason)
    return name, Confidence(
        score=max(0.1, round(min(score / 10.0, 0.4), 3)),
        level="LOW",
        reason=reason + " (weak)",
    )


def _assess_expression(
    profile_result: ProfileResult, spec: DatasetSpec
) -> tuple[str | None, Confidence]:
    hint = profile_result.expression_scale_hint
    evidence = profile_result.scale_evidence or {}
    status = spec.field_status("expression_scale")
    scale = spec.expression_scale
    record = spec.fields.get("expression_scale")
    vmin = evidence.get("min", profile_result.numeric_min)
    vmax = evidence.get("max", profile_result.numeric_max)

    if status in _CONFIRMED_STATUSES and scale:
        return scale, Confidence(
            score=1.0,
            level="HIGH",
            reason=f"expression scale confirmed by user ({status.value})",
        )

    if (
        hint == "counts_like"
        and profile_result.all_integer
        and not profile_result.has_negative
        and vmin is not None
        and vmin >= 0
        and vmax is not None
        and vmax >= 50
    ):
        return "counts", Confidence(
            score=0.85,
            level="HIGH",
            reason=(
                "all observed values are non-negative integers with a large range "
                "(counts-like); label remains inferred and requires confirmation"
            ),
        )

    if hint == "integer_ambiguous":
        if scale in {"tpm", "fpkm"}:
            return scale, Confidence(
                score=0.45,
                level="LOW",
                reason=(
                    f"small-range integer values with inferred {scale} hint are "
                    "ambiguous; confirmation required"
                ),
            )
        if scale == "counts":
            return "counts", Confidence(
                score=0.35,
                level="LOW",
                reason=(
                    "non-negative integers with a small range are ambiguous between "
                    "raw counts and other integer-scaled expression; confirmation required"
                ),
            )
        return None, Confidence(
            score=0.25,
            level="LOW",
            reason=(
                "non-negative integers with a small range are ambiguous between raw "
                "counts and other integer-scaled expression; confirmation required"
            ),
        )

    if hint == "log_or_normalized":
        if scale and scale != "counts":
            return scale, Confidence(
                score=0.25,
                level="LOW",
                reason=(
                    "matrix contains negative values consistent with log-transformed or "
                    "normalized expression; scale uncertain; confirmation required"
                ),
            )
        return "other", Confidence(
            score=0.25,
            level="LOW",
            reason=(
                "matrix contains negative values consistent with log-transformed or "
                "normalized expression; cannot be treated as raw counts; confirmation required"
            ),
        )

    if hint == "log_like":
        value = scale if scale in {"logcpm", "other"} else "logcpm"
        return value, Confidence(
            score=0.5,
            level="MEDIUM",
            reason="small-range decimal values suggest log-transformed expression; confirmation required",
        )

    if hint == "continuous_nonnegative":
        if scale in {"tpm", "fpkm"}:
            return scale, Confidence(
                score=0.55,
                level="MEDIUM",
                reason=(
                    f"non-negative continuous values with {scale} filename/column hint; "
                    "confirmation required"
                ),
            )
        if scale == "logcpm":
            return "logcpm", Confidence(
                score=0.45,
                level="LOW",
                reason="non-negative continuous values with logcpm hint; confirmation required",
            )
        if scale == "counts":
            return "counts", Confidence(
                score=0.35,
                level="LOW",
                reason="inferred counts label conflicts with non-integer values; confirmation required",
            )
        return "other", Confidence(
            score=0.35,
            level="LOW",
            reason=(
                "non-negative continuous values; TPM/FPKM/other scale cannot be "
                "determined from values alone; confirmation required"
            ),
        )

    # No decisive numeric hint (unknown / missing / no numeric values).
    if scale and scale != "counts":
        raw_conf = float(record.confidence) if record is not None else 0.4
        capped = min(raw_conf, 0.6)
        level = _level_from_score(capped)
        if level == "HIGH":
            level = "MEDIUM"
        reason = (
            record.evidence
            if record is not None and record.evidence
            else f"scale inferred from parameters ({scale})"
        )
        return scale, Confidence(
            score=round(capped, 3),
            level=level,
            reason=f"{reason}; confirmation required",
        )
    if scale == "counts":
        return "counts", Confidence(
            score=0.3,
            level="LOW",
            reason="counts label inferred without decisive numeric evidence; confirmation required",
        )
    return None, Confidence(
        score=0.0,
        level="LOW",
        reason="insufficient evidence to infer expression scale; confirmation required",
    )


def _assess_gene_sample(
    profile_result: ProfileResult,
) -> tuple[
    str | None, Confidence, list[str], Confidence
]:
    orientation = profile_result.orientation
    feature_col = profile_result.feature_column
    sample_cols = list(profile_result.sample_columns or [])
    id_type = profile_result.gene_id_type or "unknown"
    if orientation == "features_x_samples":
        if feature_col:
            if id_type in {"ensembl", "entrez", "symbol"}:
                gene_conf = Confidence(
                    score=0.9,
                    level="HIGH",
                    reason=f"feature column {feature_col!r} detected with {id_type} identifiers",
                )
            else:
                gene_conf = Confidence(
                    score=0.6,
                    level="MEDIUM",
                    reason=f"feature column {feature_col!r} detected by matrix layout; identifier type unknown",
                )
        else:
            gene_conf = Confidence(
                score=0.0, level="LOW", reason="no feature column detected"
            )
        if sample_cols:
            sample_conf = Confidence(
                score=0.9,
                level="HIGH",
                reason=f"{len(sample_cols)} sample columns detected in features × samples layout",
            )
        else:
            sample_conf = Confidence(
                score=0.0, level="LOW", reason="no sample columns detected"
            )
        return feature_col, gene_conf, sample_cols, sample_conf
    if orientation == "samples_x_features":
        gene_conf = Confidence(
            score=0.3,
            level="LOW",
            reason="transposed layout: gene identifiers are column headers, not a single column",
        )
        if sample_cols:
            sample_conf = Confidence(
                score=0.6,
                level="MEDIUM",
                reason=f"{len(sample_cols)} sample rows detected in samples × features layout",
            )
        else:
            sample_conf = Confidence(
                score=0.0, level="LOW", reason="no sample rows detected"
            )
        return None, gene_conf, sample_cols, sample_conf
    gene_col = feature_col
    if gene_col is None and profile_result.data_type == "gene_list" and profile_result.header:
        gene_col = profile_result.header[0]
    if gene_col:
        gene_conf = Confidence(
            score=0.6,
            level="MEDIUM",
            reason=f"identifier column {gene_col!r} detected",
        )
    else:
        gene_conf = Confidence(
            score=0.0, level="LOW", reason="not a matrix/gene-list layout"
        )
    sample_conf = Confidence(
        score=0.0, level="LOW", reason="no sample columns detected"
    )
    return gene_col, gene_conf, [], sample_conf


def _normalize_rankings(
    raw: list[Any] | None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for item in raw or []:
        if isinstance(item, dict):
            col = item.get("column") or item.get("name") or item.get("col")
            if not col:
                continue
            raw_evidence = item.get("evidence")
            if isinstance(raw_evidence, list):
                evidence = [str(e) for e in raw_evidence]
            elif raw_evidence:
                evidence = [str(raw_evidence)]
            else:
                evidence = []
            margin = item.get("margin")
            entries.append({
                "column": str(col),
                "score": float(item.get("score", 0.0) or 0.0),
                "margin": float(margin) if margin is not None else None,
                "evidence": evidence,
            })
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            first, second = item[0], item[1]
            if isinstance(first, (int, float)) and isinstance(second, str):
                entries.append({
                    "column": second,
                    "score": float(first),
                    "margin": None,
                    "evidence": [],
                })
            elif isinstance(second, (int, float)) and isinstance(first, str):
                entries.append({
                    "column": first,
                    "score": float(second),
                    "margin": None,
                    "evidence": [],
                })
    indexed = list(enumerate(entries))
    indexed.sort(key=lambda pair: (-pair[1]["score"], pair[0]))
    return [entry for _, entry in indexed]


def _group_distinct_count(parsed_group: dict[str, Any] | None) -> int | None:
    if parsed_group is None:
        return None
    groups = parsed_group.get("groups")
    if isinstance(groups, dict) and groups:
        return len(groups)
    selected = parsed_group.get("group_column")
    for profile in parsed_group.get("column_profiles") or []:
        if isinstance(profile, dict) and profile.get("name") == selected:
            n_unique = profile.get("n_unique")
            if isinstance(n_unique, int):
                return n_unique
    return None


def _assess_group_columns(
    parsed_group: dict[str, Any] | None,
    group_rankings: list[Any] | None,
) -> tuple[str | None, list[dict[str, Any]], Confidence, bool, bool]:
    raw_rankings = group_rankings
    if raw_rankings is None and parsed_group is not None:
        raw_rankings = (
            parsed_group.get("group_rankings")
            or parsed_group.get("group_column_rankings")
        )
    entries = _normalize_rankings(raw_rankings)
    selected = None
    if parsed_group is not None:
        selected = parsed_group.get("group_column")
    if not entries and selected:
        entries.append({
            "column": str(selected),
            "score": 0.0,
            "margin": None,
            "evidence": ["selected from parsed metadata table (no ranking scores)"],
        })
    elif selected and all(e["column"] != selected for e in entries):
        entries.insert(0, {
            "column": str(selected),
            "score": 0.0,
            "margin": None,
            "evidence": ["selected from parsed metadata table (no ranking scores)"],
        })
    if selected is None and entries:
        selected = entries[0]["column"]

    ranked: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries):
        margin = entry["margin"]
        if margin is None and idx + 1 < len(entries):
            margin = round(entry["score"] - entries[idx + 1]["score"], 3)
        evidence = [f"score={round(entry['score'], 3)}"]
        if margin is not None:
            evidence.append(f"margin_to_next={round(margin, 3)}")
        evidence.extend(entry["evidence"])
        ranked.append({
            "column": entry["column"],
            "rank": idx + 1,
            "score": round(entry["score"], 3),
            "margin": round(margin, 3) if margin is not None else None,
            "selected": entry["column"] == selected,
            "evidence": evidence,
        })

    ambiguous = False
    if not ranked:
        confidence = Confidence(
            score=0.0, level="LOW", reason="no group/metadata candidates detected"
        )
    elif len(ranked) == 1:
        top_score = ranked[0]["score"]
        if top_score >= 8.0:
            confidence = Confidence(
                score=0.9,
                level="HIGH",
                reason=f"single candidate column {ranked[0]['column']!r} scored {top_score}",
            )
        elif top_score > 0.0:
            confidence = Confidence(
                score=0.6,
                level="MEDIUM",
                reason=f"single candidate column {ranked[0]['column']!r} scored {top_score}",
            )
        else:
            confidence = Confidence(
                score=0.5,
                level="MEDIUM",
                reason=f"group column {ranked[0]['column']!r} parsed without ranking scores",
            )
    else:
        top_score = ranked[0]["score"]
        second_score = ranked[1]["score"]
        margin = round(top_score - second_score, 3)
        if margin < _GROUP_AMBIGUITY_MARGIN:
            ambiguous = True
            if margin < 1.0:
                level, score = "LOW", 0.35
            else:
                level, score = "MEDIUM", 0.55
            confidence = Confidence(
                score=score,
                level=level,
                reason=(
                    f"ambiguous group column: {ranked[0]['column']!r} ({top_score}) vs "
                    f"runner-up {ranked[1]['column']!r} ({second_score}); margin {margin} "
                    f"(< {_GROUP_AMBIGUITY_MARGIN}); confirmation required"
                ),
            )
        else:
            if top_score >= 8.0:
                confidence = Confidence(
                    score=0.9,
                    level="HIGH",
                    reason=(
                        f"clear group column {ranked[0]['column']!r} scored {top_score} "
                        f"(margin {margin} over runner-up {ranked[1]['column']!r})"
                    ),
                )
            else:
                confidence = Confidence(
                    score=0.65,
                    level="MEDIUM",
                    reason=(
                        f"group column {ranked[0]['column']!r} scored {top_score} "
                        f"(margin {margin} over runner-up {ranked[1]['column']!r})"
                    ),
                )
    single_level = False
    distinct = _group_distinct_count(parsed_group)
    if distinct is not None and distinct < 2 and selected is not None:
        single_level = True
        base_reason = confidence.reason
        confidence = Confidence(
            score=0.25,
            level="LOW",
            reason=(
                f"group column {selected!r} has only {distinct} distinct level(s); "
                "cannot define experimental groups; confirmation required"
                + (f" (scoring: {base_reason})" if base_reason else "")
            ),
        )
    return selected, ranked, confidence, ambiguous, single_level


def _required_confirmations(
    spec: DatasetSpec,
    profile_result: ProfileResult,
    expression_confidence: Confidence,
    group_ambiguous: bool,
    group_single_level: bool = False,
) -> list[str]:
    required = list(spec.requires_confirmation())
    matrix = profile_result.orientation in _MATRIX_ORIENTATIONS
    if matrix:
        status = spec.field_status("expression_scale")
        if status not in _CONFIRMED_STATUSES and "expression_scale" not in required:
            required.append("expression_scale")
        if (
            expression_confidence.level == "LOW"
            and status not in _CONFIRMED_STATUSES
            and "expression_scale" not in required
        ):
            required.append("expression_scale")
    design = spec.experimental_design
    if not (isinstance(design, dict) and design.get("groups")):
        if (
            spec.field_status("experimental_design") == FieldStatus.UNDETERMINED
            and "experimental_design" not in required
        ):
            required.append("experimental_design")
    if group_single_level:
        for key in ("group_column", "experimental_design"):
            if key not in required:
                required.append(key)
    elif group_ambiguous and "group_column" not in required:
        required.append("group_column")
    return list(dict.fromkeys(required))


def _build_fields_view(
    spec: DatasetSpec, required_confirmations: list[str]
) -> dict[str, dict[str, Any]]:
    field_keys = list(spec.fields.keys())
    for key in (
        "experimental_design",
        "expression_scale",
        "data_type",
        "feature_id",
        "sample_metadata",
        "assay_type",
    ):
        if key not in field_keys:
            field_keys.append(key)
    view: dict[str, dict[str, Any]] = {}
    for field in field_keys:
        record = spec.fields.get(field)
        status = spec.field_status(field)
        value = record.value if record is not None else getattr(spec, field, None)
        confidence = _field_confidence(status, record)
        evidence: list[dict[str, Any]] = []
        if record is not None:
            evidence.append({
                "type": "field_record",
                "description": record.evidence or f"source={record.source}",
                "source": record.source,
                "strength": confidence.level,
            })
        view[field] = {
            "value": _summarize_value(field, value),
            "status": status.value,
            "source": record.source if record is not None else "default",
            "confidence": confidence.to_dict(),
            "evidence": evidence,
            "requires_confirmation": field in required_confirmations,
        }
    return view


def _build_observations(
    profile_result: ProfileResult,
    parsed_group: dict[str, Any] | None,
    gene_col: str | None,
) -> list[str]:
    observations: list[str] = []
    orientation = profile_result.orientation
    if orientation == "features_x_samples":
        n_features = profile_result.n_rows
        n_samples = len(profile_result.sample_columns or [])
        observations.append(
            f"orientation={orientation}; n_features={n_features}; n_samples={n_samples}; "
            f"n_cols={profile_result.n_cols}; observed_rows={profile_result.n_rows}; "
            f"truncated={profile_result.truncated}"
        )
        if gene_col:
            observations.append(
                f"candidate_gene_column={gene_col}; gene_id_type={profile_result.gene_id_type}"
            )
    elif orientation == "samples_x_features":
        n_features = max(0, profile_result.n_cols - 1)
        n_samples = profile_result.n_rows
        observations.append(
            f"orientation={orientation}; n_features={n_features}; n_samples={n_samples}; "
            f"n_cols={profile_result.n_cols}; observed_rows={profile_result.n_rows}; "
            f"truncated={profile_result.truncated}"
        )
    else:
        observations.append(
            f"orientation={orientation}; n_cols={profile_result.n_cols}; "
            f"observed_rows={profile_result.n_rows}; truncated={profile_result.truncated}"
        )
    if profile_result.numeric_min is not None and profile_result.numeric_max is not None:
        observations.append(
            f"numeric_range=[{_fmt_num(profile_result.numeric_min)}, "
            f"{_fmt_num(profile_result.numeric_max)}]; all_integer={profile_result.all_integer}; "
            f"has_negative={profile_result.has_negative}; integer_ratio={profile_result.integer_ratio}"
        )
    observations.append(
        f"missing_cells={profile_result.missing_cells}; missing_ratio={profile_result.missing_ratio}; "
        f"duplicate_rows={profile_result.duplicate_rows}; "
        f"duplicate_feature_ids={profile_result.duplicate_feature_ids}"
    )
    if profile_result.truncated:
        observations.append(
            f"dimensions are based on {profile_result.n_rows} observed/sampled rows "
            "(profiling was truncated); total row count is not exact"
        )
    if parsed_group is not None:
        groups = parsed_group.get("groups") or {}
        source_name = (
            Path(str(parsed_group.get("source_file"))).name
            if parsed_group.get("source_file")
            else None
        )
        n_samples = parsed_group.get(
            "n_samples", len(parsed_group.get("samples") or [])
        )
        observations.append(
            f"group_table: n_samples={n_samples}; n_groups={len(groups)}; "
            f"sample_column={parsed_group.get('sample_column')}; "
            f"group_column={parsed_group.get('group_column')}; source={source_name}"
        )
    return observations


def _build_evidence(
    profile_result: ProfileResult,
    spec: DatasetSpec,
    parsed_group: dict[str, Any] | None,
    ranked_groups: list[dict[str, Any]],
    expression_confidence: Confidence,
    group_confidence: Confidence,
    warnings: list[str],
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    scale_evidence = profile_result.scale_evidence or {}
    if scale_evidence:
        parts: list[str] = []
        if profile_result.expression_scale_hint:
            parts.append(f"hint={profile_result.expression_scale_hint}")
        if "min" in scale_evidence and "max" in scale_evidence:
            parts.append(
                f"range=[{_fmt_num(scale_evidence['min'])}, {_fmt_num(scale_evidence['max'])}]"
            )
        if "integer_ratio" in scale_evidence:
            parts.append(f"integer_ratio={scale_evidence['integer_ratio']}")
        if scale_evidence.get("has_negative"):
            parts.append("has_negative=True")
        reason = scale_evidence.get("reason")
        description = "; ".join(parts)
        if reason:
            description = f"{description}; {reason}" if description else str(reason)
        evidence.append({
            "type": "scale_evidence",
            "description": description,
            "source": "profiler.scale_evidence",
            "strength": expression_confidence.level,
        })
    for idx, candidate in enumerate((profile_result.candidate_profiles or [])[:3]):
        reasons = candidate.get("reasons") or []
        description = (
            f"profile {candidate.get('name')} score={candidate.get('score')}"
        )
        if reasons:
            description += f": {', '.join(str(r) for r in reasons)}"
        evidence.append({
            "type": "profile_candidate",
            "description": description,
            "source": "profiler.candidate_profiles",
            "strength": "top" if idx == 0 else "supporting",
        })
    if profile_result.orientation in _MATRIX_ORIENTATIONS:
        source_cols = profile_result.sample_columns or []
        evidence.append({
            "type": "matrix_orientation",
            "description": (
                f"orientation={profile_result.orientation}; "
                f"feature_column={profile_result.feature_column}; "
                f"sample_columns={len(source_cols)}; gene_id_type={profile_result.gene_id_type}"
            ),
            "source": "profiler",
            "strength": "supporting",
        })
    if profile_result.missing_cells:
        evidence.append({
            "type": "missing_values",
            "description": (
                f"missing_cells={profile_result.missing_cells}; "
                f"missing_ratio={profile_result.missing_ratio}"
            ),
            "source": "profiler",
            "strength": "warning",
        })
    if profile_result.duplicate_feature_ids:
        evidence.append({
            "type": "duplicate_feature_ids",
            "description": f"duplicate_feature_ids={profile_result.duplicate_feature_ids}",
            "source": "profiler",
            "strength": "warning",
        })
    if profile_result.duplicate_rows:
        evidence.append({
            "type": "duplicate_rows",
            "description": f"duplicate_rows={profile_result.duplicate_rows}",
            "source": "profiler",
            "strength": "warning",
        })
    if parsed_group is not None:
        groups = parsed_group.get("groups") or {}
        source_name = (
            Path(str(parsed_group.get("source_file"))).name
            if parsed_group.get("source_file")
            else None
        )
        evidence.append({
            "type": "group_table",
            "description": (
                f"parsed {len(parsed_group.get('samples') or [])} samples across "
                f"{len(groups)} groups from {source_name or 'metadata table'} using "
                f"sample column {parsed_group.get('sample_column')!r} and "
                f"group column {parsed_group.get('group_column')!r}"
            ),
            "source": "parsed_group",
            "strength": group_confidence.level,
        })
    for candidate in ranked_groups[:3]:
        description = f"column {candidate['column']!r} score={candidate['score']}"
        if candidate.get("margin") is not None:
            description += f", margin={candidate['margin']}"
        if candidate.get("selected"):
            description += " (selected)"
        evidence.append({
            "type": "group_ranking",
            "description": description,
            "source": "group_table.rank_group_columns",
            "strength": group_confidence.level if candidate.get("selected") else "supporting",
        })
    for warning in warnings:
        evidence.append({
            "type": "warning",
            "description": warning,
            "source": "profiler.warnings",
            "strength": "warning",
        })
    return evidence


# --------------------------------------------------------------- builder
def _build_files(
    *,
    files: list[DatasetFile],
    profile_result: ProfileResult,
    parsed_group: dict[str, Any] | None,
) -> list[FileUnderstanding]:
    profile_path = _resolve_path(profile_result.path)
    group_path = _resolve_path(parsed_group.get("source_file")) if parsed_group else None
    resolved = [_resolve_path(f.path) for f in files]
    profile_match: set[int] = set()
    if profile_path:
        profile_match = {i for i, p in enumerate(resolved) if p == profile_path}
    if not profile_match and files:
        for i, dataset_file in enumerate(files):
            role = (dataset_file.role or "").lower()
            if any(token in role for token in ("matrix", "count", "expression")):
                profile_match = {i}
                break
        if not profile_match and profile_result.path in ("", "<memory>"):
            profile_match = {0}
    group_match: set[int] = set()
    if group_path:
        group_match = {i for i, p in enumerate(resolved) if p == group_path}
    if parsed_group is not None and not group_match:
        for i, dataset_file in enumerate(files):
            if i in profile_match:
                continue
            role = (dataset_file.role or "").lower()
            if any(token in role for token in ("group", "metadata")):
                group_match = {i}
                break

    result: list[FileUnderstanding] = []
    for idx, dataset_file in enumerate(files):
        fmt = _file_format(dataset_file)
        header: list[str] = []
        column_profiles: list[dict[str, Any]] = []
        if idx in profile_match:
            dimensions = {
                "n_rows": profile_result.n_rows,
                "n_cols": profile_result.n_cols,
                "truncated": profile_result.truncated,
                "n_rows_sampled": profile_result.n_rows_sampled,
                "exact": not profile_result.truncated,
                "observed": True,
            }
            header = list(profile_result.header or [])
            column_profiles = [dict(c) for c in (profile_result.column_profiles or [])]
        elif idx in group_match and parsed_group is not None:
            header = list(
                parsed_group.get("columns") or parsed_group.get("header") or []
            )
            n_rows = parsed_group.get("n_rows", len(parsed_group.get("samples") or []))
            truncated = bool(parsed_group.get("truncated", False))
            dimensions = {
                "n_rows": int(n_rows or 0),
                "n_cols": len(header),
                "truncated": truncated,
                "n_rows_sampled": int(n_rows or 0),
                "exact": not truncated,
                "observed": True,
            }
            column_profiles = [
                dict(c) for c in (parsed_group.get("column_profiles") or [])
            ]
        else:
            # This input file was supplied but not inspected (e.g. optional
            # gene_annotation).  Report unknown dimensions honestly instead
            # of claiming a 0 x 0 empty table.
            dimensions = {
                "n_rows": None,
                "n_cols": None,
                "truncated": None,
                "n_rows_sampled": None,
                "exact": None,
                "observed": False,
            }
        result.append(FileUnderstanding(
            file_id=_file_id(dataset_file.role, dataset_file.sha256, dataset_file.path),
            path=dataset_file.path,
            role=dataset_file.role,
            file_type=fmt,
            format=fmt,
            sha256=dataset_file.sha256,
            size_bytes=dataset_file.size_bytes,
            dimensions=dimensions,
            header=header,
            column_profiles=column_profiles,
        ))
    return result


def build_data_understanding(
    *,
    dataset_id: str,
    files: list[DatasetFile],
    profile_result: ProfileResult,
    spec: DatasetSpec,
    parsed_group: dict[str, Any] | None = None,
    group_rankings: list[dict[str, Any]] | None = None,
    created_at: str | None = None,
) -> DataUnderstandingResult:
    """Build a deterministic, evidence-backed understanding result."""
    dataset_files = [
        f if isinstance(f, DatasetFile) else DatasetFile.model_validate(f)
        for f in (files or [])
    ]

    inferred_data_type, data_type_confidence = _assess_data_type(profile_result, spec)
    inferred_expression, expression_confidence = _assess_expression(
        profile_result, spec
    )
    gene_col, gene_conf, sample_cols, sample_conf = _assess_gene_sample(
        profile_result
    )
    (
        selected_group,
        ranked_groups,
        group_conf,
        group_ambiguous,
        group_single_level,
    ) = _assess_group_columns(parsed_group, group_rankings)
    required = _required_confirmations(
        spec,
        profile_result,
        expression_confidence,
        group_ambiguous,
        group_single_level,
    )

    warnings: list[str] = []
    for warning in list(profile_result.warnings or []) + list(spec.warnings or []):
        if warning and warning not in warnings:
            warnings.append(warning)
    if group_single_level:
        distinct = _group_distinct_count(parsed_group)
        single_level_warning = (
            f"分组列 {selected_group!r} 仅有一个取值（{distinct} 个分组），"
            "无法构成实验分组对比，需要用户确认分组列与实验设计"
        )
        if single_level_warning not in warnings:
            warnings.append(single_level_warning)
    if group_ambiguous and len(ranked_groups) >= 2:
        ambiguity_warning = (
            f"分组列候选接近：{ranked_groups[0]['column']!r} 与 "
            f"{ranked_groups[1]['column']!r} 分数差 {ranked_groups[0]['score'] - ranked_groups[1]['score']:.3f}，"
            "需要用户确认分组列"
        )
        if ambiguity_warning not in warnings:
            warnings.append(ambiguity_warning)
    if (
        profile_result.orientation in _MATRIX_ORIENTATIONS
        and expression_confidence.level == "LOW"
        and spec.field_status("expression_scale") not in _CONFIRMED_STATUSES
    ):
        scale_warning = (
            "表达尺度证据不足或存在歧义（"
            f"{profile_result.expression_scale_hint or 'unknown'}），需要用户确认"
        )
        if scale_warning not in warnings:
            warnings.append(scale_warning)

    file_models = _build_files(
        files=dataset_files,
        profile_result=profile_result,
        parsed_group=parsed_group,
    )
    observations = _build_observations(
        profile_result, parsed_group, gene_col
    )
    evidence = _build_evidence(
        profile_result,
        spec,
        parsed_group,
        ranked_groups,
        expression_confidence,
        group_conf,
        warnings,
    )
    fields_view = _build_fields_view(spec, required)
    candidate_profiles = [dict(c) for c in (profile_result.candidate_profiles or [])]
    column_profiles = [dict(c) for c in (profile_result.column_profiles or [])]

    return DataUnderstandingResult(
        schema_version=SCHEMA_VERSION,
        dataset_id=dataset_id,
        files=file_models,
        observations=observations,
        column_profiles=column_profiles,
        inferred_data_type=inferred_data_type,
        data_type_confidence=data_type_confidence,
        candidate_profiles=candidate_profiles,
        inferred_expression_type=inferred_expression,
        expression_type_confidence=expression_confidence,
        candidate_gene_column=gene_col,
        gene_column_confidence=gene_conf,
        candidate_sample_columns=sample_cols,
        sample_columns_confidence=sample_conf,
        candidate_group_column=selected_group,
        candidate_group_columns=ranked_groups,
        group_column_confidence=group_conf,
        fields=fields_view,
        evidence=evidence,
        warnings=warnings,
        required_user_confirmations=required,
        created_at=created_at or datetime.now(timezone.utc).isoformat(),
    )


def inspect_file_understanding(
    path: str | Path,
    *,
    role: str | None = None,
    dataset_id: str | None = None,
    max_rows: int = 200,
    sample_hints: list[str] | None = None,
    created_at: str | None = None,
) -> DataUnderstandingResult:
    """Profile a single file and build a standalone understanding result."""
    source = Path(path)
    dataset_file = DatasetFile.from_path(source, role=role)
    profile_result = DataProfiler(
        max_rows=max_rows, sample_hints=list(sample_hints or [])
    ).inspect(source)
    if dataset_id is None:
        key = dataset_file.sha256 or str(source.resolve())
        dataset_id = "ds-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    spec = DatasetSpec(dataset_id=dataset_id)
    spec.files = [dataset_file]
    interviewer = DataInterviewer(
        spec,
        target_profile=profile_result.data_type,
        design_required=False,
        confirm_inferred_scale=False,
    )
    interviewer.apply_profile_result(profile_result)
    return build_data_understanding(
        dataset_id=dataset_id,
        files=[dataset_file],
        profile_result=profile_result,
        spec=spec,
        created_at=created_at,
    )


__all__ = [
    "Confidence",
    "FileUnderstanding",
    "DataUnderstandingResult",
    "SCHEMA_VERSION",
    "build_data_understanding",
    "inspect_file_understanding",
]
