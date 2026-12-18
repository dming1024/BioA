from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import bioa.db.models  # noqa: F401
from bioa.agent.context import (
    build_proposal,
    compute_readiness,
    get_context_map,
    required_keys,
    upsert_field,
)
from bioa.db.base import Base
from bioa.db.models import ContextRevision, Task
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


@pytest.fixture(scope="module")
def contract():
    return discover(SKILLS_DIR).get("differential_expression")


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    session = Session()
    task = Task(project_id="p", title="t")
    session.add(task)
    session.commit()
    yield session, task.id
    session.close()


def _write_data(tmp_path: Path) -> tuple[Path, Path]:
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    counts.write_text("gene,S1\ng01,5\n", encoding="utf-8")
    group.write_text("sample,group\nS1,control\n", encoding="utf-8")
    return counts, group


def test_insert_writes_version_1_and_revision(db):
    session, task_id = db
    row = upsert_field(
        session, task_id=task_id, key="contrast", value="a_vs_b",
        status="user_confirmed", source="user_text", evidence="said so",
        is_required=True,
    )
    revisions = list(session.execute(select(ContextRevision)).scalars())
    assert row.version == 1
    assert len(revisions) == 1
    assert revisions[0].new_value_json == {"value": "a_vs_b"}
    assert revisions[0].prev_value_json is None


def test_no_change_does_not_bump_version_or_revision(db):
    session, task_id = db
    upsert_field(
        session, task_id=task_id, key="contrast", value="a_vs_b",
        status="user_confirmed", source="user_text", evidence=None,
        is_required=True,
    )
    row = upsert_field(
        session, task_id=task_id, key="contrast", value="a_vs_b",
        status="user_confirmed", source="user_text", evidence=None,
        is_required=True,
    )
    assert row.version == 1
    assert len(list(session.execute(select(ContextRevision)).scalars())) == 1


def test_value_change_bumps_version_and_writes_revision(db):
    session, task_id = db
    upsert_field(
        session, task_id=task_id, key="contrast", value="a_vs_b",
        status="user_confirmed", source="user_text", evidence=None,
        is_required=True,
    )
    row = upsert_field(
        session, task_id=task_id, key="contrast", value="c_vs_d",
        status="user_confirmed", source="user_text", evidence=None,
        is_required=True,
    )
    revisions = list(session.execute(select(ContextRevision)).scalars())
    assert row.version == 2
    assert len(revisions) == 2
    assert revisions[-1].prev_value_json == {"value": "a_vs_b"}
    assert revisions[-1].new_value_json == {"value": "c_vs_d"}


def test_required_keys_from_contract(contract):
    assert set(required_keys(contract)) == {"counts", "group", "contrast"}


def test_readiness_missing_inputs_then_ready(contract, tmp_path, db):
    session, task_id = db
    readiness = compute_readiness(contract, get_context_map(session, task_id), [str(tmp_path)])
    assert readiness.missing_inputs == ["counts", "group"]
    assert readiness.ready is False

    counts, group = _write_data(tmp_path)
    for key, path in (("counts", counts), ("group", group)):
        upsert_field(
            session, task_id=task_id, key=key, value=str(path),
            status="file_verified", source="attachment", evidence=None,
            is_required=True,
        )
    upsert_field(
        session, task_id=task_id, key="contrast", value="treated_vs_control",
        status="user_confirmed", source="user_text", evidence=None,
        is_required=True,
    )
    readiness = compute_readiness(contract, get_context_map(session, task_id), [str(tmp_path)])
    assert readiness.ready is True
    assert readiness.inputs["counts"] == str(counts.resolve())
    assert readiness.params["contrast"] == "treated_vs_control"
    assert "method" in readiness.defaults_applied


def test_inferred_required_blocks_and_optional_omitted(contract, tmp_path, db):
    session, task_id = db
    counts, group = _write_data(tmp_path)
    for key, path in (("counts", counts), ("group", group)):
        upsert_field(
            session, task_id=task_id, key=key, value=str(path),
            status="file_verified", source="attachment", evidence=None,
            is_required=True,
        )
    upsert_field(
        session, task_id=task_id, key="contrast", value="treated_vs_control",
        status="agent_inferred", source="llm", evidence="guess",
        is_required=True,
    )
    upsert_field(
        session, task_id=task_id, key="method", value="edger",
        status="agent_inferred", source="llm", evidence="guess",
        is_required=False,
    )
    readiness = compute_readiness(contract, get_context_map(session, task_id), [str(tmp_path)])
    assert readiness.ready is False
    assert readiness.inferred_required == ["contrast"]
    assert readiness.inferred_values["contrast"] == "treated_vs_control"
    assert readiness.missing_inputs == [] and readiness.missing_params == []

    proposal_source = dict(readiness.params)
    assert "method" not in proposal_source


def test_unallowed_path_is_not_ready(contract, tmp_path, db):
    session, task_id = db
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    counts, group = _write_data(tmp_path)  # outside allowed/
    for key, path in (("counts", counts), ("group", group)):
        upsert_field(
            session, task_id=task_id, key=key, value=str(path),
            status="file_verified", source="attachment", evidence=None,
            is_required=True,
        )
    upsert_field(
        session, task_id=task_id, key="contrast", value="treated_vs_control",
        status="user_confirmed", source="user_text", evidence=None,
        is_required=True,
    )
    readiness = compute_readiness(contract, get_context_map(session, task_id), [str(allowed)])
    assert readiness.ready is False
    assert set(readiness.missing_inputs) == {"counts", "group"}


def test_build_proposal_shape(contract, tmp_path, db):
    session, task_id = db
    counts, group = _write_data(tmp_path)
    for key, path in (("counts", counts), ("group", group)):
        upsert_field(
            session, task_id=task_id, key=key, value=str(path),
            status="file_verified", source="attachment", evidence=None,
            is_required=True,
        )
    upsert_field(
        session, task_id=task_id, key="contrast", value="treated_vs_control",
        status="user_confirmed", source="user_text", evidence=None,
        is_required=True,
    )
    readiness = compute_readiness(contract, get_context_map(session, task_id), [str(tmp_path)])
    proposal = build_proposal(contract, readiness)
    assert proposal["skill"] == "differential_expression"
    assert set(proposal["inputs"]) == {"counts", "group"}
    assert proposal["params"] == {"contrast": "treated_vs_control"}
    assert "method" in proposal["defaults_applied"]
