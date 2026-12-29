"""System-level invariants: bounded scheduling, cancellation, resource guard,
and robustness/security boundaries of the deterministic input layer."""

from __future__ import annotations

import csv
import threading
import time
from pathlib import Path

import pytest

from bioa.core.config import Settings
from bioa.execution.preflight import profile_input
from bioa.services import (
    TurnResult,
    cancel_job,
    clear_jobs,
    create_project,
    get_job,
    init_runtime,
    list_jobs,
    start_background_turn,
    wait_for_job,
)
from bioa.skills.contract import InputSpec

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _settings(tmp_path: Path, **overrides) -> Settings:
    data = dict(
        env="test",
        allowed_data_roots="",
        data_dir=str(tmp_path / "bioa_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )
    data.update(overrides)
    return Settings(**data)


def _turn(project_id: str, **overrides) -> TurnResult:
    base = dict(
        project_id=project_id,
        state="completed",
        intent="run_analysis",
        action="confirm",
        skill="test_skill",
        task_id="task-1",
        assistant="done",
        message_type="result",
    )
    base.update(overrides)
    return TurnResult(**base)  # type: ignore[arg-type]


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_bounded_queue_serializes_jobs_and_cancels_queued(tmp_path):
    settings = _settings(tmp_path, max_concurrent_jobs=1)
    init_runtime(settings)
    (tmp_path / "data").mkdir(exist_ok=True)
    project = create_project("queue_proj", str(tmp_path / "data"))
    release_first = threading.Event()
    first_started = threading.Event()
    invoked: list[str] = []
    cancelled_ran = threading.Event()

    def slow_send(project_id, *, content=None, action="confirm", progress=None,
                  cancel_event=None, **kwargs):
        invoked.append(str(content))
        if content == "first":
            first_started.set()
            release_first.wait(5)
            return _turn(project_id)
        cancelled_ran.set()
        return _turn(project_id)

    first = start_background_turn(
        project.id, content="first", action="message", settings=settings,
        label="first", send_fn=slow_send,
    )
    try:
        assert first_started.wait(2)
        assert first.status == "running"

        second = start_background_turn(
            project.id, content="second", action="message", settings=settings,
            label="second", send_fn=slow_send,
        )
        third = start_background_turn(
            project.id, content="third", action="message", settings=settings,
            label="third", send_fn=slow_send,
        )
        assert second.status == "queued"
        assert second.queue_position == 1
        assert third.status == "queued"
        assert third.queue_position == 2
        active = list_jobs(project.id, active_only=True)
        assert {j.job_id for j in active} == {first.job_id, second.job_id, third.job_id}

        # Cancel the queued second job: it must never execute.
        assert cancel_job(second.job_id) is True
        cancelled = get_job(second.job_id)
        assert cancelled is not None
        assert cancelled.status == "cancelled"
        assert cancelled.finished is True
        assert not cancelled_ran.is_set()
        assert get_job(third.job_id).queue_position == 1

        release_first.set()
        done_first = wait_for_job(first.job_id, timeout=5)
        assert done_first is not None and done_first.status == "completed"
        done_third = wait_for_job(third.job_id, timeout=5)
        assert done_third is not None and done_third.status == "completed"
        assert invoked == ["first", "third"]
        assert cancel_job(third.job_id) is False
    finally:
        release_first.set()
        clear_jobs(project.id)


def test_concurrency_cap_limits_simultaneous_workers(tmp_path):
    settings = _settings(tmp_path, max_concurrent_jobs=2)
    init_runtime(settings)
    (tmp_path / "data2").mkdir(exist_ok=True)
    project = create_project("concurrency_proj", str(tmp_path / "data2"))
    lock = threading.Lock()
    current = 0
    peak = 0
    release = threading.Event()

    def blocking_send(project_id, *, content=None, progress=None, cancel_event=None, **kwargs):
        nonlocal current, peak
        with lock:
            current += 1
            peak = max(peak, current)
        release.wait(5)
        with lock:
            current -= 1
        return _turn(project_id)

    jobs = [
        start_background_turn(
            project.id, content=f"job-{i}", action="message", settings=settings,
            label=f"job-{i}", send_fn=blocking_send,
        )
        for i in range(5)
    ]
    try:
        assert _wait_until(lambda: sum(1 for j in list_jobs(project.id) if j.status == "running") == 2)
        statuses = {j.job_id: j.status for j in list_jobs(project.id)}
        assert sum(1 for s in statuses.values() if s == "running") == 2
        assert sum(1 for s in statuses.values() if s == "queued") == 3
        release.set()
        for job in jobs:
            done = wait_for_job(job.job_id, timeout=5)
            assert done is not None and done.status == "completed"
        assert peak <= 2
    finally:
        release.set()
        clear_jobs(project.id)


def test_memory_admission_guard_rejects_before_starting(tmp_path, monkeypatch):
    settings = _settings(tmp_path, min_free_memory_mb=4096)
    init_runtime(settings)
    (tmp_path / "data3").mkdir(exist_ok=True)
    project = create_project("memory_proj", str(tmp_path / "data3"))
    monkeypatch.setattr(
        "bioa.jobs.system_resources",
        lambda: {"cpu_count": 4, "available_memory_mb": 128.0},
    )
    called = threading.Event()

    def fake_send(project_id, **kwargs):
        called.set()
        return _turn(project_id)

    with pytest.raises(RuntimeError, match="可用内存不足"):
        start_background_turn(
            project.id, content="heavy", action="message", settings=settings,
            label="heavy", send_fn=fake_send,
        )
    assert not called.is_set()
    assert list_jobs(project.id) == []


# --- deterministic input-layer robustness / security boundaries ------------


def _spec(profile: str) -> InputSpec:
    return InputSpec(key="x", required=True, kind="file", format=f"profile:{profile}")


def test_empty_corrupted_and_non_utf8_inputs_fail_locally(tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    report = profile_input(empty, _spec("counts_matrix"))
    assert report["status"] == "blocked"
    assert any(i["severity"] == "block" for i in report["issues"])

    corrupt = tmp_path / "corrupt.csv"
    corrupt.write_bytes(b"\x00\x01\x02\xff\xfe\x00garbage")
    report2 = profile_input(corrupt, _spec("counts_matrix"))
    assert report2["status"] in ("blocked", "adaptable")
    # Must never raise / crash; every non-ok report carries actionable issues.
    assert report2["issues"]

    gbk = tmp_path / "gbk.csv"
    gbk.write_bytes("gene,S1,S2\n基因A,1,2\n基因B,3,4\n".encode("gbk"))
    report3 = profile_input(gbk, _spec("counts_matrix"))
    assert report3["status"] in ("ok", "adaptable")
    assert "non_utf8_encoding" in {
        str(i.get("code")) for i in report3.get("issues") or []
    }


def test_malicious_filename_is_parsed_not_executed(tmp_path):
    marker = tmp_path / "pwned"
    evil = tmp_path / "evil; touch pwned.csv"
    with evil.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["gene_id", "S1", "S2"])
        w.writerow(["ENSG00000000001", 1, 2])
        w.writerow(["ENSG00000000002", 3, 4])
    report = profile_input(evil, _spec("counts_matrix"))
    assert report["status"] == "ok"
    assert not marker.exists()


def test_failure_guidance_blocks_downstream_and_is_serializable():
    from bioa.core.errors import diagnose_failure

    guidance = diagnose_failure(
        errors=["missing column 'gene_id'"], stage="preflight"
    ).to_dict()
    assert guidance["blocks_downstream"] is True
    assert guidance["action"] == "adapt_input"
    assert set(
        ("code", "stage", "action", "user_message", "suggestion")
    ) <= set(guidance)
