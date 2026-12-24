"""Interactive data clarification (Roadmap Phase 1.5).

Deterministic Clarification engine on top of ``DatasetSpec``:

* asks only necessary questions, one key question at a time;
* never re-asks confirmed fields;
* offers sensible suggestions but does not silently decide experimental
  design or expression scale;
* records the confirmed answer back into ``DatasetSpec``.

The agent/TUI can render each ``ClarificationQuestion`` directly; the legacy
``agent/interview.py`` handles missing skill inputs separately.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from bioa.data.dataset_spec import DatasetSpec, FieldStatus
from bioa.data.profiler import ProfileResult

_SCALE_OPTIONS = [
    {"value": "counts", "label": "原始测序 counts（整数，DESeq2/edgeR 适用）"},
    {"value": "tpm", "label": "TPM"},
    {"value": "fpkm", "label": "FPKM"},
    {"value": "logcpm", "label": "log2-CPM / 已 log 转换表达"},
    {"value": "other", "label": "其他/不确定"},
]


class ClarificationQuestion(BaseModel):
    id: str
    field: str
    question: str
    options: list[dict[str, Any]] = Field(default_factory=list)
    reason: str | None = None
    blocking: bool = True


class DataInterviewer:
    def __init__(
        self,
        spec: DatasetSpec,
        *,
        target_profile: str | None = None,
        design_required: bool = True,
        confirm_inferred_scale: bool = True,
    ):
        self.spec = spec
        self.target_profile = target_profile
        self.design_required = design_required
        # When False, a high-confidence profiler-inferred scale (e.g. counts_like)
        # is not asked again; only undetermined/ambiguous scales are clarified.
        self.confirm_inferred_scale = confirm_inferred_scale
        self._asked: list[str] = []
        self.answers: dict[str, Any] = {}

    # -- inference from profiler ------------------------------------------
    def apply_profile_result(self, result: ProfileResult) -> None:
        """Record profiler observations as inferred (unconfirmed) fields."""
        if result.data_type and self.spec.data_type in ("unknown", ""):
            self.spec.set_inferred("data_type", result.data_type, source="profiler",
                                   evidence=f"candidates={result.candidate_profiles[:2]}", confidence=0.7)
        if result.orientation in ("features_x_samples", "samples_x_features"):
            if result.sample_columns:
                self.spec.set_inferred(
                    "sample_metadata",
                    {"samples": [s for s in result.sample_columns][:200], "n_samples": len(result.sample_columns)},
                    source="profiler", evidence="sample columns detected", confidence=0.8,
                )
            if result.feature_column:
                self.spec.set_inferred(
                    "feature_id",
                    {"column": result.feature_column, "id_type": result.gene_id_type,
                     "n_features": result.n_rows_sampled, "duplicate_ids": result.duplicate_feature_ids},
                    source="profiler", evidence="feature column detected", confidence=0.8,
                )
            hint = result.expression_scale_hint
            scale = {
                "counts_like": "counts",
                "log_like": "logcpm",
                # Continuous non-negative values cannot distinguish TPM vs FPKM;
                # do not assert TPM from values alone (dataset_flow may refine
                # from filename/column hints).
                "continuous_nonnegative": "other",
            }.get(hint or "")
            if scale:
                # Inferred only; never auto-confirmed.
                self.spec.set_inferred(
                    "expression_scale", scale, source="profiler",
                    evidence=f"{hint}: {result.scale_evidence.get('reason', '')}",
                    confidence=0.6 if hint == "counts_like" else 0.4,
                )
            else:
                self.spec.mark_undetermined("expression_scale", evidence=f"hint={hint}")
            self.spec.quality_report = {
                "candidate_profiles": result.candidate_profiles,
                "missing_ratio": result.missing_ratio,
                "duplicate_feature_ids": result.duplicate_feature_ids,
                "duplicate_rows": result.duplicate_rows,
                "scale_evidence": result.scale_evidence,
                "gene_id_type": result.gene_id_type,
                "warnings": list(result.warnings),
            }
        self.spec.warnings = list(result.warnings)

    # -- questions ---------------------------------------------------------
    def next_question(self) -> ClarificationQuestion | None:
        spec = self.spec
        # 1. experimental design (group assignment) for matrix-like data
        if self.design_required and self._is_expression_dataset() and not self._has_design():
            if spec.field_status("experimental_design") != FieldStatus.USER_PROVIDED:
                return self._q(
                    "experimental_design",
                    "请确认实验分组：哪些样本属于处理组，哪些属于对照组？（例如：Drug_1 到 Drug_6 是处理组，其余是对照组）",
                    options=[], reason="分组关系属于关键实验设计信息，不能仅由系统推断",
                )
        # 2. expression scale
        if self._is_expression_dataset():
            status = spec.field_status("expression_scale")
            scale_asks = status == FieldStatus.UNDETERMINED or (
                status == FieldStatus.SYSTEM_INFERRED and self.confirm_inferred_scale
            )
            if status != FieldStatus.USER_PROVIDED and status != FieldStatus.USER_CONFIRMED and scale_asks:
                evidence = ""
                rec = spec.fields.get("expression_scale")
                if rec and rec.evidence:
                    evidence = f"（系统观察到：{rec.evidence}，仅供参考）"
                return self._q(
                    "expression_scale",
                    f"这些表达数据是原始测序 counts，还是 TPM/FPKM 等其他尺度？{evidence}",
                    options=_SCALE_OPTIONS,
                    reason="不同表达尺度适用的统计方法不同",
                )
        # 3. method compatibility (only once, and only after scale is confirmed)
        if (
            self._is_expression_dataset()
            and spec.expression_scale not in (None, "counts", "other")
            and spec.is_confirmed("expression_scale")
            and not self.spec.source_information.get("method_compatibility")
        ):
            method = str(self.spec.source_information.get("requested_method") or "").lower()
            if method in {"deseq2", "edger"}:
                return self._q(
                    "method_compatibility",
                    f"你选择的 {method} 需要原始 counts，但当前数据为 {spec.expression_scale}。"
                    "TPM/FPKM 不适合直接作为 DESeq2/edgeR 的原始计数输入。"
                    "建议使用适合非 counts 表达数据的方法（如 limma-trend）。是否继续？",
                    options=[
                        {"value": "switch_to_limma", "label": "改用 limma（推荐）"},
                        {"value": "continue_exploratory", "label": "仍按原方法执行，并明确标注为探索性"},
                        {"value": "change_scale", "label": "我之前选错了尺度，需要修改"},
                    ],
                    reason="方法适用性检查",
                )
        return None

    def answer(self, question_id: str, value: Any) -> str | None:
        """Record an answer; returns an optional follow-up message."""
        self.answers[question_id] = value
        if question_id == "experimental_design":
            design = value if isinstance(value, dict) else self._parse_design(str(value))
            self.spec.set_user_provided("experimental_design", design, evidence="user clarification")
            return None
        if question_id == "expression_scale":
            scale = str(value).strip().lower()
            if scale not in {"counts", "tpm", "fpkm", "logcpm", "other"}:
                return f"无法识别表达尺度 {value!r}；可选：counts / tpm / fpkm / logcpm / other"
            self.spec.confirm("expression_scale", scale, evidence="user clarification")
            if scale in {"tpm", "fpkm", "logcpm", "other"}:
                return (
                    f"明白。{scale} 不适合直接作为 DESeq2/edgeR 的原始计数输入。"
                    "我建议使用适合非 counts 表达数据的分析方法（如 limma-trend）。是否继续？"
                )
            return None
        if question_id == "method_compatibility":
            action = str(value).strip()
            if action == "switch_to_limma":
                self.spec.source_information["requested_method"] = "limma"
                self.spec.source_information["method_compatibility"] = "switched_to_limma"
                return "已改用 limma。"
            if action == "continue_exploratory":
                self.spec.source_information["requested_method_confirmed"] = True
                self.spec.source_information["method_compatibility"] = "exploratory_confirmed"
                self.spec.source_information["inference_type"] = "exploratory"
                return "将以原方法执行，并将结果明确标注为探索性（exploratory）。"
            if action == "change_scale":
                self.spec.mark_undetermined("expression_scale", evidence="user requested correction")
                return "请重新指定表达尺度。"
            return "请选择：switch_to_limma / continue_exploratory / change_scale"
        return None

    # -- helpers -----------------------------------------------------------
    def _is_expression_dataset(self) -> bool:
        data_type = (self.spec.data_type or "").lower()
        if "matrix" in data_type or data_type in {"expression", "counts", "expression_source"}:
            return True
        return self.spec.field_status("sample_metadata") != FieldStatus.UNDETERMINED and bool(
            self.spec.sample_metadata.get("samples")
        )

    def _has_design(self) -> bool:
        design = self.spec.experimental_design
        return bool(isinstance(design, dict) and design.get("groups"))

    def _q(self, field: str, question: str, *, options: list[dict[str, Any]], reason: str) -> ClarificationQuestion:
        qid = field
        self._asked.append(qid)
        return ClarificationQuestion(id=qid, field=field, question=question, options=options, reason=reason)

    @staticmethod
    def _parse_design(text: str) -> dict[str, Any]:
        """Parse simple group statements into a structured design dict.

        Supported forms: ``A=treated: s1,s2; control: s3,s4`` or
        ``s1,s2=treated; s3,s4=control`` or ``treated: s1 s2; control: s3 s4``.
        Unparseable free text is preserved verbatim with a warning.
        """
        groups: dict[str, list[str]] = {}
        for chunk in [c.strip() for c in text.replace("；", ";").split(";") if c.strip()]:
            if "=" in chunk and ":" not in chunk.split("=", 1)[0]:
                samples_part, group = chunk.split("=", 1)
                samples = [s.strip() for s in samples_part.replace("，", ",").split(",") if s.strip()]
                groups.setdefault(group.strip(), []).extend(samples)
            elif ":" in chunk or "：" in chunk:
                group, samples_part = chunk.replace("：", ":").split(":", 1)
                samples = [s.strip() for s in samples_part.replace("，", ",").replace(" ", ",").split(",") if s.strip()]
                groups.setdefault(group.strip(), []).extend(samples)
        if not groups:
            return {"groups": {}, "raw": text, "parsed": False}
        return {"groups": groups, "raw": text, "parsed": True}
