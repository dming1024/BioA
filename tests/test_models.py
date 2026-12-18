from sqlalchemy import create_engine, inspect

import bioa.db.models  # noqa: F401  register all tables
from bioa.db.base import Base

EXPECTED_TABLES = {
    "projects", "project_files", "tasks", "conversation_messages",
    "scientific_contexts", "context_revisions", "data_inspections", "skills",
    "analysis_plans", "approval_records", "executions", "execution_logs",
    "artifacts", "provenance_records",
}


def test_all_tables_created():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    names = set(inspect(engine).get_table_names())
    assert EXPECTED_TABLES.issubset(names)


def test_scientific_context_contract_columns():
    cols = {c.name for c in Base.metadata.tables["scientific_contexts"].columns}
    assert {
        "value_json", "status", "source", "evidence_text",
        "is_required", "invalidates_dependents", "version",
    } <= cols


def test_approval_binding_columns():
    cols = {c.name for c in Base.metadata.tables["approval_records"].columns}
    assert {
        "plan_version", "script_hash", "input_hashes_json",
        "image_digest", "decision",
    } <= cols


def test_artifact_inference_type():
    cols = {c.name for c in Base.metadata.tables["artifacts"].columns}
    assert "inference_type" in cols
