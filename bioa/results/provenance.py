"""Provenance assembly for AnalysisResult (Roadmap Phase 4.4)."""

from __future__ import annotations

import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def build_provenance(
    *,
    skill_name: str,
    skill_version: str,
    contract_path: str | None = None,
    contract_sha256: str | None = None,
    params: dict[str, Any] | None = None,
    input_hashes: dict[str, str] | None = None,
    input_paths: dict[str, str] | None = None,
    output_hashes: dict[str, str] | None = None,
    output_paths: dict[str, str] | None = None,
    r_version: str | None = None,
    environment: dict[str, Any] | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    adaptation_records: list[dict[str, Any]] | None = None,
    upstream_result_ids: list[str] | None = None,
    dataset_id: str | None = None,
    random_seed: int = 1,
    started_at: str | None = None,
    finished_at: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    env = {}
    if isinstance(environment, dict):
        env = {k: v for k, v in environment.items() if k not in ("env", "extra_env")}
    prov: dict[str, Any] = {
        "provenance_version": "bioa.provenance/v1",
        "skill": skill_name,
        "skill_version": skill_version,
        "contract_path": contract_path,
        "contract_sha256": contract_sha256,
        "parameters": dict(params or {}),
        "input_hashes": dict(input_hashes or {}),
        "input_paths": dict(input_paths or {}),
        "output_hashes": dict(output_hashes or {}),
        "output_paths": dict(output_paths or {}),
        "software": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "r": r_version,
            "environment": env,
        },
        "random_seed": random_seed,
        "llm": {
            "provider": llm_provider,
            "model": llm_model,
            "note": "LLM provider/model is planning/interpretation metadata only; statistical results come from fixed skill code",
        },
        "input_adaptation": list(adaptation_records or []),
        "upstream_result_ids": list(upstream_result_ids or []),
        "dataset_id": dataset_id,
        "started_at": started_at,
        "finished_at": finished_at or datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        prov.update(extra)
    return prov
