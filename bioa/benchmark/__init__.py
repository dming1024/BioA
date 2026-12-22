"""Benchmark framework (Roadmap Phase 3.3–3.4)."""

from bioa.benchmark.cases import CASES, CASES_BY_NAME, CaseSpec, materialize_case
from bioa.benchmark.runner import BenchmarkReport, CaseResult, run_all, run_case

__all__ = [
    "BenchmarkReport",
    "CASES",
    "CaseResult",
    "CASES_BY_NAME",
    "CaseSpec",
    "materialize_case",
    "run_all",
    "run_case",
]
