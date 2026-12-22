"""Replay a historical BioA skill run from its run manifest / provenance.

The archived run workspace contains immutable copies of all inputs; replay
prefers those copies (verifying their SHA-256 hashes) so reproducing a run is
insensitive to later edits of the original project data directory.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy import select

from bioa.core.config import Settings, get_settings
from bioa.db import base as db_base
from bioa.db.models import Project, ProvenanceRecord, Task
from bioa.execution.env_manager import EnvManager
from bioa.execution.r_packages import rscript_path
from bioa.execution.service import execute_and_record
from bioa.execution.workspace import resolve_project_output_root, sha256_file
from bioa.skills.registry import discover


def _sha256_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _hash_matches(path: Path, expected: str | None) -> bool:
    if not expected:
        return path.exists()
    if path.is_dir():
        return _sha256_tree(path) == expected
    return path.is_file() and sha256_file(path) == expected


def find_run_record(db, run_id: str):
    rows = list(
        db.execute(
            select(ProvenanceRecord).where(
                ProvenanceRecord.record_type == "skill_run"
            )
        ).scalars()
    )
    for record in rows:
        payload = record.payload_json or {}
        if str(payload.get("run_id")) == run_id:
            return record, payload
    return None, None


def replay_run(
    run_id: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Re-execute a recorded run with its archived inputs and parameters."""
    cfg = settings or get_settings()
    with db_base.SessionLocal() as db:
        record, payload = find_run_record(db, run_id)
        if record is None or payload is None:
            raise ValueError(f"未找到 run_id={run_id!r} 的运行记录")
        task = db.get(Task, record.task_id)
        if task is None:
            raise ValueError(f"run_id={run_id!r} 对应的任务不存在")
        project = db.get(Project, task.project_id)
        if project is None:
            raise ValueError(f"run_id={run_id!r} 对应的项目不存在")
        skill = str(payload.get("skill") or "")
        registry = discover(
            cfg.skills_dir,
            extra_dirs=[cfg.community_skills_dir]
            if getattr(cfg, "community_skills_dir", "") else [],
        )
        contract = registry.get(skill)

        manifest_path = payload.get("manifest_path")
        manifest: dict[str, Any] = {}
        if manifest_path and Path(manifest_path).is_file():
            try:
                manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                manifest = {}
        if not manifest:
            fallback = Path(str(payload.get("run_workspace") or "")) / "run_manifest.json"
            if fallback.is_file():
                try:
                    manifest = json.loads(fallback.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    manifest = {}

        run_workspace = Path(str(payload.get("run_workspace") or ""))
        manifest_inputs = manifest.get("inputs") if isinstance(manifest.get("inputs"), dict) else {}
        input_hashes = payload.get("input_hashes") or manifest.get("input_hashes") or {}
        input_paths: dict[str, Path] = {}
        missing: list[str] = []
        for key, rel in (payload.get("inputs") or {}).items():
            expected = input_hashes.get(key)
            candidates: list[Path] = []
            if run_workspace:
                candidates.append(run_workspace / str(rel))
            meta = manifest_inputs.get(key) if isinstance(manifest_inputs.get(key), dict) else {}
            if meta.get("original_path"):
                candidates.append(Path(str(meta["original_path"])))
            found = next((p for p in candidates if _hash_matches(p, expected)), None)
            if found is None:
                missing.append(key)
            else:
                input_paths[key] = found
        if missing:
            raise ValueError(
                f"replay 输入不可用或哈希不一致：{', '.join(missing)}"
            )

        params = dict(payload.get("params") or manifest.get("params") or {})
        original_env = (
            manifest.get("environment")
            if isinstance(manifest.get("environment"), dict)
            else {}
        )
        env_manager = EnvManager(cfg)
        legacy_r = rscript_path()
        env_res = env_manager.resolve(contract, legacy_rscript=legacy_r)
        want_mamba = (
            original_env.get("backend") == "mamba"
            or getattr(cfg, "analysis_env_backend", "auto") == "mamba"
        )
        if env_res.needs_create and want_mamba:
            env_res = env_manager.ensure_env(
                contract, legacy_rscript=legacy_r
            )
        if (
            want_mamba
            and original_env.get("backend") == "mamba"
            and not env_res.available
        ):
            raise ValueError(
                f"复现所需分析环境 profile={original_env.get('profile')!r} 不可用："
                f"{env_res.reason}"
            )
        replay_task = Task(
            project_id=project.id,
            title=f"replay {run_id} ({skill})",
            analysis_type=contract.name,
            state="executing",
        )
        db.add(replay_task)
        db.flush()
        output_root = resolve_project_output_root(
            project.data_root,
            mode=cfg.output_mode,
            dirname=cfg.results_dirname,
            create=True,
        )
        outcome = execute_and_record(
            db,
            replay_task,
            contract,
            input_paths,
            params,
            cfg.data_dir,
            confirmed_by=f"replay:{run_id}",
            project_output_root=output_root,
            environment=env_res.to_dict(include_env=True),
        )
        replay_task.state = "completed" if outcome.result.ok else "failed"

        original_artifacts = manifest.get("artifacts") or []
        original_by_name = {
            str(a.get("artifact")): str(a.get("sha256") or "")
            for a in original_artifacts
            if isinstance(a, dict)
        }
        new_by_name = {
            a.artifact: a.sha256 for a in outcome.result.artifacts
        }
        matched: dict[str, str] = {}
        mismatched: dict[str, dict[str, str]] = {}
        for name, sha in original_by_name.items():
            new_sha = new_by_name.get(name, "")
            if new_sha and new_sha == sha:
                matched[name] = new_sha
            else:
                mismatched[name] = {"original": sha, "replay": new_sha}
        for name, sha in new_by_name.items():
            if name not in original_by_name:
                mismatched[name] = {"original": "", "replay": sha}

        db.commit()
        return {
            "ok": bool(outcome.result.ok),
            "source_run_id": run_id,
            "replay_run_id": outcome.run_id,
            "skill": contract.name,
            "skill_version": contract.version,
            "params": outcome.result.params,
            "exit_code": outcome.result.exit_code,
            "artifact_hashes_match": not mismatched,
            "matched_artifacts": sorted(matched),
            "mismatched_artifacts": mismatched,
            "artifacts": [
                {
                    "artifact": a.artifact,
                    "kind": a.kind,
                    "path": str((outcome.workspace / a.path).resolve()),
                    "sha256": a.sha256,
                }
                for a in outcome.result.artifacts
            ],
            "manifest_path": str(
                outcome.workspace
                / contract.name
                / f"run_manifest_{outcome.run_id}.json"
            ),
            "replay_task_id": replay_task.id,
            "environment": env_res.to_dict(),
        }
