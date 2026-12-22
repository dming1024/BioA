#!/usr/bin/env python3
"""Materialize built-in benchmark fixtures under ``benchmarks/``."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bioa.benchmark.cases import CASES, materialize_case  # noqa: E402


def main() -> int:
    root = ROOT / "benchmarks"
    for case in CASES:
        path = materialize_case(case, root)
        print(f"materialized {case.skill}/{case.name} -> {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
