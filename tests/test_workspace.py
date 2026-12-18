import hashlib

import pytest

from bioa.execution.workspace import TaskWorkspace, sha256_file


def test_workspace_layout_created(tmp_path):
    ws = TaskWorkspace.create(tmp_path, "proj-1", "task-1")
    assert ws.root == tmp_path / "proj-1" / "_runs" / "task-1"
    assert ws.project_root == tmp_path / "proj-1"
    for sub in ("inputs", "_resolved", "scripts", "logs", "outputs"):
        assert (ws.root / sub).is_dir()
    assert ws.inputs == ws.root / "inputs"
    assert ws.outputs == ws.root / "outputs"


def test_workspace_run_id_replaces_task_directory(tmp_path):
    ws = TaskWorkspace.create(tmp_path, "proj-1", "task-1", run_id="run-42")
    assert ws.root == tmp_path / "proj-1" / "_runs" / "run-42"


def test_workspace_rejects_traversal(tmp_path):
    with pytest.raises(ValueError):
        TaskWorkspace.create(tmp_path, "../evil", "task")
    with pytest.raises(ValueError):
        TaskWorkspace.create(tmp_path, "proj", "a/b")


def test_sha256_file(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"hello")
    assert sha256_file(p) == hashlib.sha256(b"hello").hexdigest()
