"""Benchmark runner and metrics (Roadmap Phase 3.3–3.4).

Runs deterministic checks over each benchmark case (profiling, adapter
proposal, pre-analysis QC, rule routing/parameter extraction, output QC and
reproducibility).  Optionally executes the real R skill to check scientific
consistency against planted truth.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.agent.rules import rule_project_extraction
from bioa.benchmark.cases import CASES, CaseSpec, materialize_case
from bioa.data.adapter import DataAdapter, DataSemanticError
from bioa.data.profiler import DataProfiler
from bioa.skills.registry import discover
from bioa.validation.input_qc import run_input_qc
from bioa.validation.output_qc import run_output_qc

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


@dataclass
class CaseResult:
    name: str
    skill: str
    passed: bool = True
    checks: dict[str, bool] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)


@dataclass
class BenchmarkReport:
    cases: list[CaseResult] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.cases if c.passed)

    @property
    def total(self) -> int:
        return len(self.cases)

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark_version": "bioa.benchmark/v1",
            "total": self.total,
            "passed": self.passed,
            "metrics": self.metrics,
            "cases": [
                {
                    "name": c.name,
                    "skill": c.skill,
                    "passed": c.passed,
                    "checks": c.checks,
                    "failures": c.failures,
                    "details": c.details,
                }
                for c in self.cases
            ],
        }

    def summary_text(self) -> str:
        lines = [f"Benchmark: {self.passed}/{self.total} cases passed"]
        for key, value in self.metrics.items():
            if isinstance(value, float):
                lines.append(f"  {key}: {value:.1%}")
            else:
                lines.append(f"  {key}: {value}")
        for c in self.cases:
            status = "PASS" if c.passed else "FAIL"
            lines.append(f"  [{status}] {c.skill}/{c.name}")
            for f in c.failures:
                lines.append(f"      - {f}")
        return "\n".join(lines)


def _digest(obj: Any) -> str:
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _deterministic_bundle(case: CaseSpec, input_dir: Path, registry) -> dict[str, Any]:
    counts = input_dir / "counts.csv"
    group = input_dir / "group.csv"
    prof = DataProfiler().inspect(counts)
    adapter = DataAdapter()
    adapter_error = None
    proposal = None
    adapter_target = (case.expected.get("adapter") or {}).get("target_profile", "counts_matrix")
    adapter_source = group if adapter_target == "sample_metadata" else counts
    try:
        proposal = adapter.propose(adapter_source, adapter_target)
    except DataSemanticError as exc:
        adapter_error = str(exc)
    qc = run_input_qc(
        {"counts": counts, "group": group},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params=case.params,
        expression_scale=case.params.get("expression_type"),
    )
    extraction = rule_project_extraction(
        case.prompt, registry=registry, pending=None, last_skill=None, files=None
    )
    params = {p.key: p.value for p in extraction.params}
    qc_dict = qc.to_dict()
    qc_dict.pop("created_at", None)
    return {
        "profile": prof.model_dump(),
        "adapter_error": adapter_error,
        "proposal": proposal,
        "qc": qc_dict,
        "routing": {"skill": extraction.skill, "params": params},
    }


def run_case(
    case: CaseSpec,
    workdir: str | Path,
    *,
    registry=None,
    skills_dir: str | Path | None = None,
    run_skills: bool = False,
) -> CaseResult:
    registry = registry or discover(skills_dir or DEFAULT_SKILLS_DIR)
    workdir = Path(workdir)
    case_dir = materialize_case(case, workdir / "cases")
    input_dir = case_dir / "input"
    result = CaseResult(name=case.name, skill=case.skill)
    exp = case.expected

    bundle = _deterministic_bundle(case, input_dir, registry)
    bundle2 = _deterministic_bundle(case, input_dir, registry)
    reproducible = _digest(bundle) == _digest(bundle2)
    result.checks["reproducible"] = reproducible
    if not reproducible:
        result.failures.append("deterministic pipeline output differs between two runs")

    # 1. Input recognition
    prof = bundle["profile"]
    pexp = exp.get("profile") or {}
    profile_ok = True
    reasons: list[str] = []
    if "data_type" in pexp and prof.get("data_type") != pexp["data_type"]:
        profile_ok = False
        reasons.append(f"data_type={prof.get('data_type')} != {pexp['data_type']}")
    if "data_type_nonempty" in pexp and bool(prof.get("data_type")) != bool(pexp["data_type_nonempty"]):
        profile_ok = False
        reasons.append(f"data_type nonempty mismatch: {prof.get('data_type')}")
    if "orientation" in pexp and prof.get("orientation") != pexp["orientation"]:
        profile_ok = False
        reasons.append(f"orientation={prof.get('orientation')} != {pexp['orientation']}")
    if "scale_hint_source" in pexp and prof.get("expression_scale_hint") not in pexp["scale_hint_source"]:
        profile_ok = False
        reasons.append(f"scale_hint={prof.get('expression_scale_hint')} not in {pexp['scale_hint_source']}")
    if "duplicate_feature_ids_min" in pexp and (prof.get("duplicate_feature_ids") or 0) < pexp["duplicate_feature_ids_min"]:
        profile_ok = False
        reasons.append(f"duplicate_feature_ids={prof.get('duplicate_feature_ids')} < {pexp['duplicate_feature_ids_min']}")
    result.checks["input_recognition"] = profile_ok
    result.details["profile"] = {
        "data_type": prof.get("data_type"),
        "orientation": prof.get("orientation"),
        "expression_scale_hint": prof.get("expression_scale_hint"),
    }
    if not profile_ok:
        result.failures.extend(f"input_recognition: {r}" for r in reasons)

    # 2. Adapter proposal
    aexp = exp.get("adapter") or {}
    proposal = bundle["proposal"]
    adapter_ok = proposal is not None and bundle["adapter_error"] is None
    reasons = []
    if not adapter_ok:
        reasons.append(f"adapter proposal failed: {bundle['adapter_error']}")
    else:
        if "requires_confirmation" in aexp and proposal.get("requires_confirmation") != aexp["requires_confirmation"]:
            adapter_ok = False
            reasons.append(
                f"requires_confirmation={proposal.get('requires_confirmation')} != {aexp['requires_confirmation']}"
            )
        if "ops_include" in aexp:
            ops = [op.get("op") for op in proposal.get("operations") or []]
            missing_ops = [op for op in aexp["ops_include"] if op not in ops]
            if missing_ops:
                adapter_ok = False
                reasons.append(f"proposal ops missing {missing_ops} (got {ops})")
    result.checks["adapter"] = adapter_ok
    result.details["adapter"] = {
        "requires_confirmation": proposal.get("requires_confirmation") if proposal else None,
        "operations": [op.get("op") for op in (proposal or {}).get("operations") or []],
    }
    if not adapter_ok:
        result.failures.extend(f"adapter: {r}" for r in reasons)

    # 3. Pre-analysis QC / design interpretation
    qc = bundle["qc"]
    actual_blockers = {i["code"] for i in qc["issues"] if i["severity"] == "BLOCKER"}
    actual_warnings = {i["code"] for i in qc["issues"] if i["severity"] == "WARNING"}
    all_codes = {i["code"] for i in qc["issues"]}
    qc_ok = True
    reasons = []
    if "qc_blockers" in exp and actual_blockers != set(exp["qc_blockers"]):
        qc_ok = False
        reasons.append(f"QC blockers={sorted(actual_blockers)} != expected {sorted(exp['qc_blockers'])}")
    for code in exp.get("qc_warnings_include") or []:
        if code not in actual_warnings:
            qc_ok = False
            reasons.append(f"missing expected QC warning {code!r}")
    for code in exp.get("qc_codes_present") or []:
        if code not in all_codes:
            qc_ok = False
            reasons.append(f"missing expected QC code {code!r}")
    result.checks["design_qc"] = qc_ok
    result.details["qc"] = {"blockers": sorted(actual_blockers), "warnings": sorted(actual_warnings)}
    if not qc_ok:
        result.failures.extend(f"design_qc: {r}" for r in reasons)

    # 4. Skill routing
    routing = bundle["routing"]
    expected_skill = exp.get("expected_skill")
    routing_ok = True
    if expected_skill and routing["skill"] != expected_skill:
        routing_ok = False
        result.failures.append(f"routing: skill={routing['skill']} != {expected_skill}")
    result.checks["skill_routing"] = routing_ok

    # 5. Parameter extraction
    param_ok = True
    reasons = []
    ex_contrast = exp.get("expected_contrast")
    actual_contrast = routing["params"].get("contrast")
    if ex_contrast and _norm(str(actual_contrast or "")) != _norm(ex_contrast):
        param_ok = False
        reasons.append(f"contrast={actual_contrast!r} != {ex_contrast!r}")
    ex_method = exp.get("expected_method")
    actual_method = routing["params"].get("method")
    if ex_method and actual_method and _norm(str(actual_method)) != _norm(ex_method):
        param_ok = False
        reasons.append(f"method={actual_method!r} != {ex_method!r}")
    result.checks["parameter_extraction"] = param_ok
    result.details["routing"] = routing
    if not param_ok:
        result.failures.extend(f"parameter_extraction: {r}" for r in reasons)

    # 6. Output QC using expected outputs when present
    expected_dir = case_dir / "expected"
    de_result = expected_dir / "DE_result.csv"
    de_summary = expected_dir / "de_summary.json"
    if de_result.is_file() and de_summary.is_file():
        summary = json.loads(de_summary.read_text(encoding="utf-8"))
        out_qc = run_output_qc(
            {"de_result": de_result, "de_summary": de_summary},
            skill=case.skill,
            params=case.params,
            summary=summary,
        )
        want_ok = bool(exp.get("output_qc_ok", True))
        output_ok = out_qc.ok == want_ok
        result.checks["output_validation"] = output_ok
        result.details["output_qc"] = {"ok": out_qc.ok, "issues": [i.code for i in out_qc.issues]}
        if not output_ok:
            result.failures.append(f"output_validation: ok={out_qc.ok} expected {want_ok}: {out_qc.codes()}")
        result.checks["scientific_consistency"] = out_qc.ok and want_ok

    # 7. Optional real skill execution
    if run_skills and not exp.get("qc_blockers") and case.synthetic_summary is not None:
        _run_real_skill_check(case, input_dir, workdir, registry, result)

    result.passed = all(result.checks.values())
    return result


def _run_real_skill_check(
    case: CaseSpec,
    input_dir: Path,
    workdir: Path,
    registry,
    result: CaseResult,
) -> None:
    from bioa.execution.runner import run_skill
    from bioa.execution.workspace import TaskWorkspace
    from bioa.data.table_io import read_any_table

    contract = registry.get(case.skill)
    params = dict(case.params)
    ws = TaskWorkspace.create(workdir / "real_runs", "bench", case.name, run_id="bench")
    try:
        run = run_skill(
            contract,
            inputs={"counts": input_dir / "counts.csv", "group": input_dir / "group.csv"},
            params=params,
            workspace=ws,
        )
    except Exception as exc:
        result.checks["scientific_consistency"] = False
        result.failures.append(f"real_skill: execution error {exc}")
        return
    if not run.ok:
        result.checks["scientific_consistency"] = False
        result.failures.append(f"real_skill: exit={run.exit_code} {run.stderr[-300:]}")
        return
    de_path = ws.outputs / "DE_result.csv"
    header, rows = read_any_table(de_path)
    idx = {name.lower(): i for i, name in enumerate(header)}
    lfc_i = idx.get("logfc")
    padj_i = idx.get("padj")
    by_gene = {r[0]: r for r in rows}
    ok = True
    # planted up genes (G001..G006) positive and significant; down (G007..G010) negative
    for g in [f"G{i:03d}" for i in range(1, 7)]:
        row = by_gene.get(g)
        if not row or padj_i is None or lfc_i is None:
            ok = False
            break
        if not (float(row[padj_i]) < 0.05 and float(row[lfc_i]) > 0):
            ok = False
            break
    for g in [f"G{i:03d}" for i in range(7, 11)]:
        row = by_gene.get(g)
        if not row or padj_i is None or lfc_i is None:
            ok = False
            break
        if not (float(row[padj_i]) < 0.05 and float(row[lfc_i]) < 0):
            ok = False
            break
    result.checks["scientific_consistency"] = ok
    if not ok:
        result.failures.append("real_skill: planted differential genes not recovered with expected direction")


def run_all(
    workdir: str | Path,
    *,
    cases: list[CaseSpec] | None = None,
    skills_dir: str | Path | None = None,
    run_skills: bool = False,
) -> BenchmarkReport:
    registry = discover(skills_dir or DEFAULT_SKILLS_DIR)
    selected = cases if cases is not None else CASES
    results = [
        run_case(case, workdir, registry=registry, run_skills=run_skills)
        for case in selected
    ]
    report = BenchmarkReport(cases=results)

    def rate(check: str) -> float | None:
        subset = [r for r in results if check in r.checks]
        if not subset:
            return None
        return round(sum(1 for r in subset if r.checks[check]) / len(subset), 4)

    report.metrics = {
        "input_recognition_accuracy": rate("input_recognition"),
        "adapter_success_rate": rate("adapter"),
        "design_interpretation_accuracy": rate("design_qc"),
        "skill_routing_accuracy": rate("skill_routing"),
        "parameter_extraction_accuracy": rate("parameter_extraction"),
        "output_validation_rate": rate("output_validation"),
        "reproducibility": rate("reproducible"),
        "scientific_consistency": rate("scientific_consistency"),
        "overall_pass_rate": round(sum(1 for r in results if r.passed) / len(results), 4) if results else 0.0,
    }
    return report
