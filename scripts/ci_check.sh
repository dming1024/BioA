#!/usr/bin/env bash
# Local/CI regression gate for BioA.
# Usage: scripts/ci_check.sh [pytest args...]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${PYTHON:-$ROOT/.venv/bin/python}"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

echo "[1/3] Skill capability contract audit"
"$PY" -m bioa --audit-skills

echo "[2/3] Contract / capability / verdict regression tests"
"$PY" -m pytest -q \
  tests/test_skills_contract.py \
  tests/test_skill_engine.py \
  tests/test_skill_capability_engineering.py \
  tests/test_skill_capability_matrix.py \
  tests/test_capability_resolution_and_verdict.py \
  tests/test_gene_list_enrichment.py "$@"

echo "[3/3] Full test suite"
"$PY" -m pytest -q "$@"
