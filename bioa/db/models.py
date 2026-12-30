import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String,
    Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from bioa.db import enums
from bioa.db.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _viz_id() -> str:
    return "viz-" + uuid.uuid4().hex[:12]


def _viz_version_id() -> str:
    return "vviz-" + uuid.uuid4().hex[:12]


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    data_root: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)
    tasks: Mapped[list["Task"]] = relationship(back_populates="project")


class ProjectFile(Base):
    __tablename__ = "project_files"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    rel_path: Mapped[str] = mapped_column(String, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str | None] = mapped_column(String)
    file_format: Mapped[str | None] = mapped_column(String)
    role: Mapped[str] = mapped_column(String, default="input")
    read_only: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    analysis_type: Mapped[str | None] = mapped_column(String)
    state: Mapped[str] = mapped_column(String, default="created")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)
    __table_args__ = (
        CheckConstraint(f"state IN {enums.sql_in(enums.TASK_STATES)}", name="ck_task_state"),
    )
    project: Mapped["Project"] = relationship(back_populates="tasks")


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    role: Mapped[str] = mapped_column(String, default="user")
    message_type: Mapped[str] = mapped_column(String, default="text")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        CheckConstraint(f"role IN {enums.sql_in(enums.MESSAGE_ROLES)}", name="ck_msg_role"),
    )


class ScientificContext(Base):
    __tablename__ = "scientific_contexts"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    field_key: Mapped[str] = mapped_column(String, nullable=False)
    value_json: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String, default="missing")
    source: Mapped[str | None] = mapped_column(String)
    evidence_text: Mapped[str | None] = mapped_column(Text)
    is_required: Mapped[bool] = mapped_column(Boolean, default=False)
    invalidates_dependents: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)
    __table_args__ = (
        UniqueConstraint("task_id", "field_key", name="uq_ctx_task_field"),
        CheckConstraint(
            f"status IN {enums.sql_in(enums.CONTEXT_STATUSES)}", name="ck_ctx_status"
        ),
    )


class ContextRevision(Base):
    __tablename__ = "context_revisions"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    field_key: Mapped[str] = mapped_column(String, nullable=False)
    prev_value_json: Mapped[dict | None] = mapped_column(JSON)
    new_value_json: Mapped[dict | None] = mapped_column(JSON)
    prev_status: Mapped[str | None] = mapped_column(String)
    new_status: Mapped[str | None] = mapped_column(String)
    source: Mapped[str | None] = mapped_column(String)
    evidence_text: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class DataInspection(Base):
    __tablename__ = "data_inspections"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    file_id: Mapped[str | None] = mapped_column(ForeignKey("project_files.id"))
    inspector: Mapped[str] = mapped_column(String, nullable=False)
    input_sha256: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="ok")
    report_json: Mapped[dict | None] = mapped_column(JSON)
    missing_fields_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        CheckConstraint(
            f"status IN {enums.sql_in(enums.INSPECTION_STATUSES)}", name="ck_insp_status"
        ),
    )


class Skill(Base):
    __tablename__ = "skills"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[str] = mapped_column(String, default="0.0.1")
    category: Mapped[str | None] = mapped_column(String)
    path: Mapped[str | None] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(Text)
    knowledge_only: Mapped[bool] = mapped_column(Boolean, default=True)
    inputs_schema_json: Mapped[dict | None] = mapped_column(JSON)
    outputs_contract_json: Mapped[dict | None] = mapped_column(JSON)
    execution_status: Mapped[str] = mapped_column(String, default="draft")
    metadata_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)
    __table_args__ = (
        CheckConstraint(
            f"execution_status IN {enums.sql_in(enums.SKILL_STATUSES)}", name="ck_skill_status"
        ),
    )


class AnalysisPlan(Base):
    __tablename__ = "analysis_plans"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String, default="draft")
    objective: Mapped[str | None] = mapped_column(Text)
    input_refs_json: Mapped[dict | None] = mapped_column(JSON)
    design_json: Mapped[dict | None] = mapped_column(JSON)
    assumptions_json: Mapped[dict | None] = mapped_column(JSON)
    methods_json: Mapped[dict | None] = mapped_column(JSON)
    selected_skills_json: Mapped[dict | None] = mapped_column(JSON)
    software_versions_json: Mapped[dict | None] = mapped_column(JSON)
    qc_json: Mapped[dict | None] = mapped_column(JSON)
    expected_outputs_json: Mapped[dict | None] = mapped_column(JSON)
    limitations_json: Mapped[dict | None] = mapped_column(JSON)
    validation_criteria_json: Mapped[dict | None] = mapped_column(JSON)
    inference_type: Mapped[str] = mapped_column(String, default="confirmatory")
    plan_hash: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        CheckConstraint(f"status IN {enums.sql_in(enums.PLAN_STATUSES)}", name="ck_plan_status"),
        CheckConstraint(
            f"inference_type IN {enums.sql_in(enums.INFERENCE_TYPES)}",
            name="ck_plan_inference",
        ),
    )


class ApprovalRecord(Base):
    __tablename__ = "approval_records"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(ForeignKey("analysis_plans.id"))
    approval_type: Mapped[str] = mapped_column(String, nullable=False)
    plan_version: Mapped[int | None] = mapped_column(Integer)
    script_hash: Mapped[str | None] = mapped_column(String)
    input_hashes_json: Mapped[dict | None] = mapped_column(JSON)
    image_ref: Mapped[str | None] = mapped_column(String)
    image_digest: Mapped[str | None] = mapped_column(String)
    approved_by: Mapped[str | None] = mapped_column(String)
    decision: Mapped[str] = mapped_column(String, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        CheckConstraint(
            f"approval_type IN {enums.sql_in(enums.APPROVAL_TYPES)}", name="ck_appr_type"
        ),
        CheckConstraint(f"decision IN {enums.sql_in(enums.DECISIONS)}", name="ck_appr_decision"),
    )


class Execution(Base):
    __tablename__ = "executions"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    plan_id: Mapped[str] = mapped_column(ForeignKey("analysis_plans.id"), nullable=False)
    approval_id: Mapped[str] = mapped_column(ForeignKey("approval_records.id"), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String, default="prepared")
    image_ref: Mapped[str | None] = mapped_column(String)
    image_digest: Mapped[str | None] = mapped_column(String)
    script_hash: Mapped[str | None] = mapped_column(String)
    input_hashes_json: Mapped[dict | None] = mapped_column(JSON)
    params_json: Mapped[dict | None] = mapped_column(JSON)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        CheckConstraint(
            f"status IN {enums.sql_in(enums.EXECUTION_STATUSES)}", name="ck_exec_status"
        ),
    )


class ExecutionLog(Base):
    __tablename__ = "execution_logs"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    execution_id: Mapped[str] = mapped_column(ForeignKey("executions.id"), nullable=False)
    stream: Mapped[str] = mapped_column(String, default="system")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Artifact(Base):
    __tablename__ = "artifacts"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    execution_id: Mapped[str | None] = mapped_column(ForeignKey("executions.id"))
    kind: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    inference_type: Mapped[str | None] = mapped_column(String)
    meta_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        CheckConstraint(f"kind IN {enums.sql_in(enums.ARTIFACT_KINDS)}", name="ck_art_kind"),
        CheckConstraint(
            "inference_type IS NULL OR inference_type IN "
            f"{enums.sql_in(enums.INFERENCE_TYPES)}",
            name="ck_art_inference",
        ),
    )


class ProvenanceRecord(Base):
    __tablename__ = "provenance_records"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    execution_id: Mapped[str | None] = mapped_column(ForeignKey("executions.id"))
    record_type: Mapped[str] = mapped_column(String, nullable=False)
    payload_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ProjectContext(Base):
    """Project-level durable memory shared across tasks (continuous analysis).

    Keys are namespaced, e.g. ``input:counts``, ``param:contrast``,
    ``last_summary``, ``latest_artifact:de_result``, ``pending_task_id``.
    ``value_json`` is always ``{"value": <json-serialisable>}``.
    """

    __tablename__ = "project_contexts"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), nullable=False)
    field_key: Mapped[str] = mapped_column(String, nullable=False)
    value_json: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String, default="missing")
    source: Mapped[str | None] = mapped_column(String)
    evidence_text: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)
    __table_args__ = (
        UniqueConstraint("project_id", "field_key", name="uq_pctx_project_field"),
        CheckConstraint(
            f"status IN {enums.sql_in(enums.CONTEXT_STATUSES)}", name="ck_pctx_status"
        ),
    )


class ProjectContextRevision(Base):
    __tablename__ = "project_context_revisions"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), nullable=False)
    field_key: Mapped[str] = mapped_column(String, nullable=False)
    prev_value_json: Mapped[dict | None] = mapped_column(JSON)
    new_value_json: Mapped[dict | None] = mapped_column(JSON)
    prev_status: Mapped[str | None] = mapped_column(String)
    new_status: Mapped[str | None] = mapped_column(String)
    source: Mapped[str | None] = mapped_column(String)
    evidence_text: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ProjectMessage(Base):
    """Project-scoped conversation history (spans tasks)."""

    __tablename__ = "project_messages"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("tasks.id"))
    role: Mapped[str] = mapped_column(String, default="user")
    message_type: Mapped[str] = mapped_column(String, default="text")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        CheckConstraint(f"role IN {enums.sql_in(enums.MESSAGE_ROLES)}", name="ck_pmsg_role"),
    )


class Visualization(Base):
    __tablename__ = "visualizations"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_viz_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), nullable=False)
    analysis_result_id: Mapped[str] = mapped_column(String, nullable=False)
    chart_type: Mapped[str] = mapped_column(String, nullable=False)
    current_version_id: Mapped[str | None] = mapped_column(String)
    current_version_number: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class VisualizationVersion(Base):
    __tablename__ = "visualization_versions"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_viz_version_id)
    visualization_id: Mapped[str] = mapped_column(ForeignKey("visualizations.id"), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_version_id: Mapped[str | None] = mapped_column(String)
    operation: Mapped[str] = mapped_column(String, nullable=False)
    user_request: Mapped[str | None] = mapped_column(Text)
    spec_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    renderer_metadata_json: Mapped[dict | None] = mapped_column(JSON)
    output_artifact_refs_json: Mapped[list | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    __table_args__ = (
        UniqueConstraint("visualization_id", "version_number", name="uq_viz_version_number"),
    )
