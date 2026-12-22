"""File-backed Artifact Store and result index (Roadmap Phase 4).

Layout under ``<workspaces>/<project_id>/results/``::

    index.json                 # lightweight list of results + artifacts
    results/<result_id>.json   # full AnalysisResult
    artifacts/<artifact_id>.json

Results can be loaded by Result ID, artifacts discovered across results, and
lineage followed via ``parent_result_id`` / ``upstream_result_ids``.  Replaying
or viewing a historical result never requires re-running statistics.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bioa.results.models import AnalysisResult, ArtifactRecord


class ArtifactStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.results_dir = self.root / "results"
        self.artifacts_dir = self.root / "artifacts"
        self.index_path = self.root / "index.json"
        self._lock = threading.Lock()

    def _read_index(self) -> dict[str, Any]:
        if not self.index_path.is_file():
            return {"schema_version": "bioa.result_index/v1", "results": [], "artifacts": {}}
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            data.setdefault("results", [])
            data.setdefault("artifacts", {})
            return data
        except (OSError, ValueError, json.JSONDecodeError):
            return {"schema_version": "bioa.result_index/v1", "results": [], "artifacts": {}}

    def _write_index(self, data: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.index_path)

    def save_result(self, result: AnalysisResult) -> Path:
        with self._lock:
            self.results_dir.mkdir(parents=True, exist_ok=True)
            self.artifacts_dir.mkdir(parents=True, exist_ok=True)
            for art in result.artifacts:
                if art.parent_result_id is None:
                    art.parent_result_id = result.result_id
                (self.artifacts_dir / f"{art.artifact_id}.json").write_text(
                    art.model_dump_json(indent=2) + "\n", encoding="utf-8"
                )
            path = result.save(self.results_dir / f"{result.result_id}.json")
            index = self._read_index()
            index["results"] = [r for r in index["results"] if r.get("result_id") != result.result_id]
            index["results"].append({
                "result_id": result.result_id,
                "skill_name": result.skill_name,
                "skill_version": result.skill_version,
                "status": result.status,
                "dataset_id": result.dataset_id,
                "run_id": result.run_id,
                "upstream_result_ids": result.upstream_result_ids,
                "artifact_ids": [a.artifact_id for a in result.artifacts],
                "created_at": result.created_at,
                "path": str(path),
            })
            for art in result.artifacts:
                index["artifacts"][art.artifact_id] = {
                    "artifact_id": art.artifact_id,
                    "name": art.name,
                    "artifact_type": art.artifact_type.value,
                    "file_path": art.file_path,
                    "parent_result_id": art.parent_result_id,
                    "checksum": art.checksum,
                    "created_at": art.created_at,
                }
            self._write_index(index)
            return path

    def load_result(self, result_id: str) -> AnalysisResult:
        path = self.results_dir / f"{result_id}.json"
        if not path.is_file():
            raise FileNotFoundError(f"result not found: {result_id}")
        return AnalysisResult.load(path)

    def load_result_by_run(self, run_id: str) -> AnalysisResult | None:
        index = self._read_index()
        for entry in reversed(index.get("results", [])):
            if entry.get("run_id") == run_id:
                return self.load_result(entry["result_id"])
        return None

    def list_results(
        self, *, skill_name: str | None = None, dataset_id: str | None = None
    ) -> list[dict[str, Any]]:
        index = self._read_index()
        results = list(index.get("results", []))
        if skill_name:
            results = [r for r in results if r.get("skill_name") == skill_name]
        if dataset_id:
            results = [r for r in results if r.get("dataset_id") == dataset_id]
        return results

    def get_artifact(self, artifact_id: str) -> ArtifactRecord | None:
        path = self.artifacts_dir / f"{artifact_id}.json"
        if path.is_file():
            return ArtifactRecord.model_validate_json(path.read_text(encoding="utf-8"))
        meta = self._read_index().get("artifacts", {}).get(artifact_id)
        if not meta:
            return None
        parent = meta.get("parent_result_id")
        if parent:
            try:
                result = self.load_result(parent)
                for art in result.artifacts:
                    if art.artifact_id == artifact_id:
                        return art
            except FileNotFoundError:
                pass
        return None

    def lineage(self, result_id: str) -> list[str]:
        """Return upstream result IDs reachable from ``result_id`` (BFS order)."""
        seen: list[str] = []
        queue = [result_id]
        while queue:
            rid = queue.pop(0)
            if rid in seen:
                continue
            seen.append(rid)
            try:
                result = self.load_result(rid)
            except FileNotFoundError:
                continue
            queue.extend(result.upstream_result_ids)
        return seen

    def verify_artifacts(self, result_id: str) -> dict[str, bool]:
        result = self.load_result(result_id)
        return {
            art.artifact_id: bool(art.checksum and Path(art.file_path).is_file()
                                  and _file_sha256(Path(art.file_path)) == art.checksum)
            for art in result.artifacts
        }


def _file_sha256(path: Path) -> str | None:
    import hashlib

    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
