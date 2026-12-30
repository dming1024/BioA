"""Bind validation reports to exact Skill package contents (BioA 2.0 WP1).

Contract hashing helpers live in :mod:`bioa.skills.base` and keep their WP0
semantics:

* ``contract_hash()`` — legacy bare SHA-256 hex of ``skill.md`` bytes;
* ``entrypoint_hash()`` — ``sha256:<hex>`` of the declared entrypoint file;
* ``package_hash()`` — ``sha256:<hex>`` over ``skill.md`` + entrypoint + ``lib``.

This module only compares those values against a validation report; it does
not redefine the hashing algorithms.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.skills.base import contract_hash, entrypoint_hash, package_hash
from bioa.skills.contract import SkillContract


def _normalize_digest(value: str) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:") :]
    return text


def prefixed_contract_hash(contract: SkillContract) -> str:
    """Legacy ``contract_hash()`` value in ``sha256:<hex>`` report format."""
    return f"sha256:{contract_hash(contract)}"


def compute_skill_hashes(contract: SkillContract) -> dict[str, str]:
    """Return current hashes in the canonical validation-report format."""
    return {
        "contract_hash": prefixed_contract_hash(contract),
        "entrypoint_hash": entrypoint_hash(contract),
        "package_hash": package_hash(contract),
    }


@dataclass(frozen=True)
class HashMismatch:
    field: str
    recorded: str
    actual: str

    def to_dict(self) -> dict[str, str]:
        return {
            "field": self.field,
            "recorded": self.recorded,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class HashVerificationResult:
    ok: bool
    actual: dict[str, str]
    recorded: dict[str, str]
    mismatches: tuple[HashMismatch, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "actual": dict(self.actual),
            "recorded": dict(self.recorded),
            "mismatches": [m.to_dict() for m in self.mismatches],
        }


def verify_report_hashes(contract: SkillContract, report: Any) -> HashVerificationResult:
    """Compare a report's recorded hashes with the current Skill package.

    ``report`` may be a :class:`bioa.validation.validation_report.SkillValidationReport`
    or any mapping with the hash fields.
    """
    if isinstance(report, dict):
        recorded = {
            key: str(report.get(key) or "")
            for key in ("contract_hash", "entrypoint_hash", "package_hash")
        }
    else:
        recorded = {
            "contract_hash": str(getattr(report, "contract_hash", "") or ""),
            "entrypoint_hash": str(getattr(report, "entrypoint_hash", "") or ""),
            "package_hash": str(getattr(report, "package_hash", "") or ""),
        }
    actual = compute_skill_hashes(contract)
    mismatches: list[HashMismatch] = []
    for key in ("contract_hash", "entrypoint_hash", "package_hash"):
        if _normalize_digest(recorded[key]) != _normalize_digest(actual[key]):
            mismatches.append(
                HashMismatch(field=key, recorded=recorded[key], actual=actual[key])
            )
    return HashVerificationResult(
        ok=not mismatches,
        actual=actual,
        recorded=recorded,
        mismatches=tuple(mismatches),
    )


def is_report_stale(contract: SkillContract, report: Any) -> bool:
    """True when recorded hashes no longer match the current Skill package."""
    return not verify_report_hashes(contract, report).ok


@dataclass(frozen=True)
class DatasetCheck:
    dataset_id: str
    path: str
    recorded: str
    actual: str | None
    ok: bool
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.dataset_id,
            "path": self.path,
            "recorded": self.recorded,
            "actual": self.actual,
            "ok": self.ok,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DatasetVerificationResult:
    ok: bool
    checked: tuple[DatasetCheck, ...] = field(default_factory=tuple)
    issues: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked": [item.to_dict() for item in self.checked],
            "issues": list(self.issues),
        }


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_report_datasets(contract: SkillContract, report: Any) -> DatasetVerificationResult:
    """Verify SHA-256 hashes of every dataset/expected-result file in a report.

    Paths are resolved relative to the Skill package directory (``contract.dir``).
    Missing paths, missing recorded hashes, missing files, and any hash mismatch
    are reported as stale evidence (never silently treated as valid).
    """
    datasets = _get_field(report, "datasets", []) or []
    root = Path(contract.dir)
    checks: list[DatasetCheck] = []
    issues: list[str] = []
    for index, dataset in enumerate(datasets):
        dataset_id = str(_get_field(dataset, "id", "") or f"#{index}")
        raw_path = str(_get_field(dataset, "path", "") or "").strip()
        recorded = str(_get_field(dataset, "sha256", "") or "").strip()
        actual: str | None = None
        reason: str | None = None
        ok = False
        if not raw_path:
            reason = "no dataset path recorded; cannot verify"
        elif not recorded:
            reason = "no recorded sha256; cannot verify"
        else:
            path = Path(raw_path)
            if not path.is_absolute():
                path = root / path
            path = path.resolve()
            if not path.is_file():
                reason = f"file missing: {raw_path}"
            else:
                actual = f"sha256:{_sha256_file(path)}"
                if _normalize_digest(recorded) != _normalize_digest(actual):
                    reason = f"hash mismatch: recorded={recorded} actual={actual}"
                else:
                    ok = True
        checks.append(
            DatasetCheck(
                dataset_id=dataset_id,
                path=raw_path,
                recorded=recorded,
                actual=actual,
                ok=ok,
                reason=reason,
            )
        )
        if not ok:
            issues.append(
                f"dataset {dataset_id!r} ({raw_path or 'no path'}): {reason} (stale evidence)"
            )
    return DatasetVerificationResult(
        ok=not issues,
        checked=tuple(checks),
        issues=tuple(issues),
    )


def is_report_datasets_stale(contract: SkillContract, report: Any) -> bool:
    """True when any bound dataset/expected-results hash cannot be verified."""
    return not verify_report_datasets(contract, report).ok
