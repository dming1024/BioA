"""File-backed Artifact Store and result index (Roadmap Phase 4).

Layout under ``<workspaces>/<project_id>/results/``::

    index.json                 # lightweight list of results + artifacts
    results/<result_id>.json   # full AnalysisResult
    artifacts/<artifact_id>.json

Results can be loaded by Result ID, artifacts discovered across results, and
lineage followed via ``parent_result_id`` / ``upstream_result_ids``.  Replaying
or viewing a historical result never requires re-running statistics.

Atomicity rules for :meth:`ArtifactStore.save_result`:

* all writes for one store root are serialized by a process-local lock and an
  inter-process advisory lock on ``<root>/.artifact_store.lock`` (``fcntl`` on
  POSIX; on platforms without ``fcntl`` the thread lock still applies but no
  cross-process guarantee is claimed);
* the result file is published with :meth:`AnalysisResult.save`, which uses a
  unique temporary file plus atomic exclusive publication, so concurrent saves
  of the same ``result_id`` have exactly one winner;
* artifact files and ``index.json`` are written via unique temporary files and
  atomic rename;
* if an exception occurs part-way through a save, newly published result and
  artifact files are rolled back (and overwritten artifact files restored) so a
  failed save does not leave a half-committed result/index entry.

The operations across result, artifact and index files are still multiple
filesystem operations: exception rollback is best-effort, not a crash-atomic
transaction across files.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:  # POSIX advisory locking; absent on native Windows.
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]

from bioa.results.models import (
    AnalysisResult,
    ArtifactRecord,
    ResultImmutabilityError,
)

_ROOT_LOCKS: dict[str, threading.Lock] = {}
_ROOT_LOCKS_GUARD = threading.Lock()
_LOCK_FILENAME = ".artifact_store.lock"


def _thread_lock_for(root: Path) -> threading.Lock:
    key = str(root.resolve())
    with _ROOT_LOCKS_GUARD:
        lock = _ROOT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ROOT_LOCKS[key] = lock
        return lock


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` via a unique temp file + atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        tmp.replace(path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


class ArtifactStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.results_dir = self.root / "results"
        self.artifacts_dir = self.root / "artifacts"
        self.index_path = self.root / "index.json"
        self.lock_path = self.root / _LOCK_FILENAME
        # Kept for callers/tests that reference the store's thread lock; it is
        # shared by all ArtifactStore instances pointing at the same root.
        self._lock = _thread_lock_for(self.root)

    @contextmanager
    def _store_lock(self) -> Iterator[None]:
        """Serialize store mutations across threads and processes."""
        self.root.mkdir(parents=True, exist_ok=True)
        with _thread_lock_for(self.root):
            if fcntl is None:  # pragma: no cover - platform dependent
                yield
                return
            with open(self.lock_path, "a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:  # pragma: no cover - defensive
                        pass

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
        _atomic_write_text(
            self.index_path,
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        )

    def save_result(self, result: AnalysisResult) -> Path:
        """Persist a new AnalysisResult once (write-once after success).

        Results are immutable scientific records. Re-saving an existing
        ``result_id`` raises :class:`ResultImmutabilityError` without touching
        the stored result, artifacts or index.  The complete check/publish/
        artifact/index sequence runs under a thread + cross-process lock.
        """
        with self._store_lock():
            result_path = self.results_dir / f"{result.result_id}.json"
            index = self._read_index()
            existing_index_entry = any(
                str(entry.get("result_id")) == result.result_id
                for entry in index.get("results", [])
                if isinstance(entry, dict)
            )
            if result_path.exists() or existing_index_entry:
                location = str(result_path) if result_path.exists() else str(self.index_path)
                raise ResultImmutabilityError(
                    f"AnalysisResult {result.result_id!r} is already persisted "
                    f"({location}); persisted results are immutable. Use a new "
                    "result ID or record an explicit administrative correction."
                )
            self.results_dir.mkdir(parents=True, exist_ok=True)
            self.artifacts_dir.mkdir(parents=True, exist_ok=True)
            # Prepare artifact payloads before touching disk so serialization
            # errors cannot leave partial state.
            artifact_entries: list[tuple[Path, str]] = []
            for art in result.artifacts:
                if art.parent_result_id is None:
                    art.parent_result_id = result.result_id
                artifact_entries.append(
                    (
                        self.artifacts_dir / f"{art.artifact_id}.json",
                        art.model_dump_json(indent=2) + "\n",
                    )
                )

            published_result = False
            artifact_backups: dict[Path, bytes | None] = {}
            written_artifacts: list[Path] = []
            try:
                path = result.save(result_path)
                published_result = True
                for art_path, payload in artifact_entries:
                    artifact_backups[art_path] = (
                        art_path.read_bytes() if art_path.is_file() else None
                    )
                    _atomic_write_text(art_path, payload)
                    written_artifacts.append(art_path)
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
            except BaseException:
                # Best-effort exception rollback (not crash transactionality):
                # restore overwritten artifact files / remove new ones, then
                # remove the newly published result so result/index stay
                # consistent for the caller.
                for art_path in reversed(written_artifacts):
                    backup = artifact_backups.get(art_path)
                    try:
                        if backup is None:
                            art_path.unlink(missing_ok=True)
                        else:
                            _atomic_write_bytes(art_path, backup)
                    except OSError:
                        pass
                if published_result:
                    try:
                        result_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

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
