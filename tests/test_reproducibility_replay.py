"""M4 reproducibility: run_manifest.json and BioA --replay."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from pathlib import Path

from bioa.core.config import Settings
from bioa.execution.replay import replay_run
from bioa.services import create_project, init_runtime, send_message

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _write_data(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    samples = ["S1", "S2", "S3", "S4"]
    with (root / "counts.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 31):
            w.writerow([f"g{i:02d}", *[20 + i + j for j in range(4)]])
    with (root / "group.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples[:2]:
            w.writerow([s, "control"])
        for s in samples[2:]:
            w.writerow([s, "treated"])


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=str(tmp_path / "bioa_data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(SKILLS_DIR),
        community_skills_dir=str(tmp_path / "community_skills"),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def test_run_manifest_and_replay_reproduce_artifact_hashes(tmp_path):
    data_dir = tmp_path / "project"
    _write_data(data_dir)
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("repro", str(data_dir))

    turn = send_message(project.id, content="先做数据质控探索", settings=settings)
    assert turn.state == "awaiting_execution_approval"
    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    run_id = turn.execution["run_id"]

    manifest_path = (
        data_dir
        / "BioA_results"
        / "explore_data"
        / f"run_manifest_{run_id}.json"
    )
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == "bioa.run_manifest/v1"
    assert manifest["run_id"] == run_id
    assert manifest["skill"] == "explore_data"
    assert manifest["skill_version"]
    assert manifest["random_seed"] == 1
    assert manifest["runtime"]["python"]
    assert manifest["runtime"]["r"]
    assert manifest["environment"]["backend"] == "legacy"
    assert manifest["environment"]["profile"] == "bioa-base"
    assert manifest["params"]["style"]["theme"] == "classic"
    assert set(manifest["inputs"]) == {"counts", "group"}
    assert all(meta["sha256"] for meta in manifest["inputs"].values())
    assert {a["artifact"] for a in manifest["artifacts"]} == {
        "sample_qc", "qc_summary", "pca"
    }
    # Archived input copies are read-only for skill scripts.
    run_ws = Path(manifest["run_workspace"])
    for meta in manifest["inputs"].values():
        copied = run_ws / meta["workspace_path"]
        assert copied.is_file()
        assert (copied.stat().st_mode & 0o222) == 0

    # Mutate the original project data; replay must use archived run inputs.
    with (data_dir / "counts.csv").open("a", newline="") as fh:
        csv.writer(fh).writerow(["g99", 999, 999, 999, 999])

    report = replay_run(run_id, settings)
    assert report["ok"] is True
    assert report["source_run_id"] == run_id
    assert report["replay_run_id"] != run_id
    assert report["artifact_hashes_match"] is True, report["mismatched_artifacts"]
    assert set(report["matched_artifacts"]) == {"sample_qc", "qc_summary", "pca"}
    assert Path(report["manifest_path"]).is_file()


def test_cli_exposes_replay_and_init_flags():
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", "--help"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert "--replay" in proc.stdout
