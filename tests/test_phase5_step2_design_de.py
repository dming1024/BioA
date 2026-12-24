"""Phase 5 Step 2 regression tests: design-aware differential expression.

Fixtures are small synthetic matrices with independently known effects; no
test branches on dataset IDs or hardcodes per-dataset expected DEG lists.
"""
from __future__ import annotations

import csv
import json
import math
import random
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import bioa.db.models  # noqa: F401
from bioa.agent.dataset_flow import parse_group_table
from bioa.core.config import Settings
from bioa.db.base import Base
from bioa.db.models import Project, Task
from bioa.execution.preflight import prepare_input_adaptation, semantics_issues_for_inputs
from bioa.execution.runner import SkillContractError, run_skill
from bioa.execution.service import execute_and_record
from bioa.execution.workspace import TaskWorkspace
from bioa.results import ArtifactStore
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover
from bioa.validation.design_qc import analyze_design_from_path, detect_unsupported_design_text
from bioa.validation.input_qc import run_input_qc

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
GENES = [f"G{i:03d}" for i in range(1, 61)]


def _write_design_fixture(
    tmp_path: Path,
    samples: list[dict[str, str]],
    *,
    effects: dict[str, float] | None = None,
    base_groups: tuple[str, str] = ("ctrl", "trt"),
    seed: int = 7,
    n_genes: int = 60,
) -> tuple[Path, Path]:
    """Create counts + metadata with condition effect applied only to trt.

    ``samples`` entries have keys ``sample``, ``group`` plus metadata columns.
    Genes 1..15 up in trt (2.2x), 16..30 down (0.45x), rest null.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    extra_cols = []
    for s in samples:
        for k in s:
            if k not in {"sample", "group"} and k not in extra_cols:
                extra_cols.append(k)
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *[s["sample"] for s in samples]])
        rng = random.Random(seed)
        for gi, g in enumerate(GENES[:n_genes], start=1):
            base = rng.randint(120, 500)
            vals = []
            for s in samples:
                mult = 1.0
                if effects is None:
                    mult = 2.2 if (s["group"] == base_groups[1] and gi <= 15) else (
                        0.45 if (s["group"] == base_groups[1] and 16 <= gi <= 30) else 1.0
                    )
                else:
                    mult = effects.get(str(gi), 1.0) if s["group"] == base_groups[1] else 1.0
                vals.append(max(1, int(base * mult + rng.randint(-4, 4))))
            w.writerow([g, *vals])
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group", *extra_cols])
        for s in samples:
            w.writerow([s["sample"], s["group"], *[s.get(c, "") for c in extra_cols]])
    return counts, group


def _new_db_task(project_id: str = "proj-step2", task_id: str = "task-step2"):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add_all([Project(id=project_id, name="p"), Task(id=task_id, project_id=project_id, title="de")])
    db.commit()
    return db, db.get(Task, task_id)


def _bh(pvals: list[float]) -> list[float]:
    n = len(pvals)
    order = sorted(range(n), key=lambda i: pvals[i])
    adj = [1.0] * n
    prev = 1.0
    for rank in range(n, 0, -1):
        idx = order[rank - 1]
        val = min(prev, pvals[idx] * n / rank)
        adj[idx] = val
        prev = val
    return adj


# ---------------------------------------------------------------------------
# Paired / repeated measures / technical replicates
# ---------------------------------------------------------------------------

def test_paired_design_uses_subject_fixed_effect_and_blocks_incomplete_pairing(tmp_path):
    samples = []
    for subj in range(1, 5):
        samples += [
            {"sample": f"S{subj}_C", "group": "ctrl", "subject_id": f"P{subj}"},
            {"sample": f"S{subj}_T", "group": "trt", "subject_id": f"P{subj}"},
        ]
    # subject-level blocks: ctrl/trt values mostly monotone by subject
    counts, group = _write_design_fixture(tmp_path, samples, seed=13)
    # add a strong subject effect (same multiplicative shift in both conditions)
    rows = list(csv.reader(counts.open()))
    header = rows[0]
    for ri, row in enumerate(rows[1:], start=1):
        vals = [int(x) for x in row[1:]]
        # each subject pair: both samples scale equally -> cancels in paired contrast
        factors = {"S1": 1.0, "S2": 1.7, "S3": 2.4, "S4": 3.0}
        for j, col in enumerate(header[1:]):
            vals[j] = max(1, int(vals[j] * factors[col.split("_")[0]]))
        row[1:] = [str(v) for v in vals]
    with counts.open("w", newline="") as fh:
        csv.writer(fh).writerows(rows)

    reg = discover(SKILLS_DIR)
    de = reg.get("differential_expression")
    ws = TaskWorkspace.create(tmp_path / "ws_paired", "p", "paired")
    res = run_skill(
        de,
        inputs={"counts": counts, "group": group},
        params={"contrast": "trt_vs_ctrl", "method": "edger", "expression_type": "counts"},
        workspace=ws,
    )
    assert res.ok, res.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert summary["design_kind"] == "paired"
    assert summary["formula"] == "~subject + condition"
    assert summary["paired"] is True
    assert summary["subject_column"] == "subject_id"
    assert summary["biological_n_by_group"] == {"ctrl": 4, "trt": 4}
    assert summary["log2fc_direction"] == "logFC > 0 means trt up relative to ctrl"
    assert summary["reference_level"] == "ctrl"
    assert summary["numerator"] == "trt" and summary["denominator"] == "ctrl"
    assert summary["fdr_scope"] == "within_contrast_bh" and summary["fdr_method"] == "BH"
    assert summary["n_tested"] == 60
    result_rows = list(csv.DictReader((ws.outputs / "DE_result.csv").open()))
    by_gene = {r["gene"]: r for r in result_rows}
    # independently expected direction: G001..G015 up, G016..G030 down
    up_fc = [float(by_gene[f"G{i:03d}"]["logFC"]) for i in range(1, 16)]
    down_fc = [float(by_gene[f"G{i:03d}"]["logFC"]) for i in range(16, 31)]
    assert sum(up_fc) / len(up_fc) > 0.5
    assert sum(down_fc) / len(down_fc) < -0.5

    # incomplete pairing: subject P4 missing trt condition -> BLOCK before DE
    group_text = group.read_text().splitlines()
    incomplete = tmp_path / "group_incomplete.csv"
    incomplete.write_text(
        "\n".join([ln for ln in group_text if not ln.startswith("S4_T,")]) + "\n",
        encoding="utf-8",
    )
    analysis = analyze_design_from_path(incomplete, {"contrast": "trt_vs_ctrl", "subject_column": "subject_id"})
    codes = {i["code"] for i in analysis["issues"]}
    assert analysis["ok"] is False and "incomplete_pairing" in codes
    with pytest.raises(SkillContractError) as ei:
        run_skill(
            de,
            inputs={"counts": counts, "group": incomplete},
            params={"contrast": "trt_vs_ctrl", "method": "edger", "expression_type": "counts"},
            workspace=TaskWorkspace.create(tmp_path / "ws_incomplete", "p", "incomplete"),
        )
    assert "incomplete_pairing" in str(ei.value)

    # repeated observation in same condition without technical label -> blocked
    bad = tmp_path / "group_repeated.csv"
    bad.write_text(group_text[0] + "\n" + "\n".join(group_text[1:] + ["S1_extra,ctrl,P1"]) + "\n", encoding="utf-8")
    analysis_bad = analyze_design_from_path(bad, {"contrast": "trt_vs_ctrl", "subject_column": "subject_id"})
    assert "unsupported_repeated_measures" in {i["code"] for i in analysis_bad["issues"]}


def test_technical_replicates_are_not_counted_as_biological_and_block_direct_de(tmp_path):
    samples = [
        {"sample": "C1_t1", "group": "ctrl", "biological_sample_id": "C1", "technical_replicate_id": "t1"},
        {"sample": "C1_t2", "group": "ctrl", "biological_sample_id": "C1", "technical_replicate_id": "t2"},
        {"sample": "C2_t1", "group": "ctrl", "biological_sample_id": "C2", "technical_replicate_id": "t1"},
        {"sample": "T1_t1", "group": "trt", "biological_sample_id": "T1", "technical_replicate_id": "t1"},
        {"sample": "T1_t2", "group": "trt", "biological_sample_id": "T1", "technical_replicate_id": "t2"},
        {"sample": "T2_t1", "group": "trt", "biological_sample_id": "T2", "technical_replicate_id": "t1"},
    ]
    counts, group = _write_design_fixture(tmp_path, samples, seed=21)
    analysis = analyze_design_from_path(group, {"contrast": "trt_vs_ctrl"})
    blockers = {i["code"]: i for i in analysis["issues"] if i["severity"] == "BLOCKER"}
    assert "technical_replicates_unsupported" in blockers
    tech = blockers["technical_replicates_unsupported"]
    assert tech["details"]["biological_n_by_group"] == {"ctrl": 2, "trt": 2}
    de = discover(SKILLS_DIR).get("differential_expression")
    with pytest.raises(SkillContractError) as ei:
        run_skill(
            de,
            inputs={"counts": counts, "group": group},
            params={"contrast": "trt_vs_ctrl", "method": "edger", "expression_type": "counts"},
            workspace=TaskWorkspace.create(tmp_path / "ws_tech", "p", "tech"),
        )
    assert "technical_replicates_unsupported" in str(ei.value)


# ---------------------------------------------------------------------------
# Batch covariate / confounding
# ---------------------------------------------------------------------------

def test_batch_covariate_unbalanced_crossed_allowed_warning_and_condition_last(tmp_path):
    # 3 ctrl b1, 2 ctrl b2, 2 trt b1, 3 trt b2: crossed, unbalanced, full rank
    samples = (
        [{"sample": f"C{i}", "group": "ctrl", "batch": "b1" if i <= 3 else "b2"} for i in range(1, 6)]
        + [{"sample": f"T{i}", "group": "trt", "batch": "b1" if i <= 2 else "b2"} for i in range(1, 6)]
    )
    counts, group = _write_design_fixture(tmp_path, samples, seed=11)
    # inject batch effect (1.35x in b2) to ensure model handles covariate
    rows = list(csv.reader(counts.open()))
    header = rows[0]
    sample_batch = {s["sample"]: s["batch"] for s in samples}
    for row in rows[1:]:
        for j, col in enumerate(header[1:], start=1):
            if sample_batch[col] == "b2":
                row[j] = str(max(1, int(int(row[j]) * 1.35)))
    with counts.open("w", newline="") as fh:
        csv.writer(fh).writerows(rows)

    analysis = analyze_design_from_path(
        group,
        {"contrast": "trt_vs_ctrl", "batch_column": "batch", "method": "edger"},
    )
    assert analysis["ok"] is True
    design = analysis["design"]
    assert design["formula"] == "~ batch + condition"
    assert design["batch_condition_table"] == {"b1": {"ctrl": 3, "trt": 2}, "b2": {"ctrl": 2, "trt": 3}}
    warn_codes = {i["code"] for i in analysis["issues"] if i["severity"] == "WARNING"}
    assert "batch_condition_unbalanced" in warn_codes
    # condition must be last design column
    assert design["design_columns"][-1].startswith("condition")

    ws = TaskWorkspace.create(tmp_path / "ws_batch", "p", "batch")
    res = run_skill(
        discover(SKILLS_DIR).get("differential_expression"),
        inputs={"counts": counts, "group": group},
        params={
            "contrast": "trt_vs_ctrl",
            "method": "edger",
            "expression_type": "counts",
            "batch_column": "batch",
        },
        workspace=ws,
    )
    assert res.ok, res.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert summary["design_kind"] == "batch_covariate"
    assert summary["formula"] == "~batch + condition"
    assert summary["design_columns"][-1] == "conditiontrt"
    assert summary["batch_column"] == "batch"
    assert summary["batch_condition_table"] == {"b1": {"ctrl": 3, "trt": 2}, "b2": {"ctrl": 2, "trt": 3}}
    assert any("unbalanced" in w for w in summary["warnings"])

    # single-level batch: no batch term, INFO in design QC and no blocking
    single = [dict(s, batch="b1") for s in samples]
    _, group_single = _write_design_fixture(tmp_path / "single", single, seed=11)
    single_analysis = analyze_design_from_path(group_single, {"contrast": "trt_vs_ctrl", "batch_column": "batch"})
    assert single_analysis["ok"] is True
    assert single_analysis["design"]["formula"] == "~ condition"
    assert single_analysis["design"]["batch_column"] is None


def test_fully_confounded_batch_blocks_even_with_exploratory_override(tmp_path):
    samples = (
        [{"sample": f"C{i}", "group": "ctrl", "batch": "b1"} for i in range(1, 7)]
        + [{"sample": f"T{i}", "group": "trt", "batch": "b2"} for i in range(1, 7)]
    )
    counts, group = _write_design_fixture(tmp_path, samples, seed=5)
    params = {"contrast": "trt_vs_ctrl", "method": "limma", "expression_type": "counts"}
    report = run_input_qc(
        {"counts": counts, "group": group},
        target_profiles={"counts": "counts_matrix", "group": "sample_metadata"},
        params=params,
        skill_name="differential_expression",
    )
    blockers = report.codes("BLOCKER")
    assert "batch_confounded" in blockers
    assert "design_rank_deficient" in blockers

    analysis = analyze_design_from_path(group, {**params, "inference_type": "exploratory"})
    assert analysis["ok"] is False
    assert "design_rank_deficient" in {i["code"] for i in analysis["issues"]}

    de = discover(SKILLS_DIR).get("differential_expression")
    with pytest.raises(SkillContractError) as ei:
        run_skill(
            de,
            inputs={"counts": counts, "group": group},
            params={**params, "inference_type": "exploratory"},
            workspace=TaskWorkspace.create(tmp_path / "ws_conf", "p", "conf"),
        )
    assert "design_rank_deficient" in str(ei.value) or "batch_confounded" in str(ei.value)

    # Service / direct API guard also blocks without running R.
    db, task = _new_db_task()
    from bioa.execution.service import ExecutionError

    with pytest.raises(ExecutionError):
        execute_and_record(
            db,
            task,
            de,
            {"counts": counts, "group": group},
            params,
            tmp_path / "data_conf",
        )


# ---------------------------------------------------------------------------
# Low power thresholds / technical replicate / unsupported designs
# ---------------------------------------------------------------------------

def test_low_power_thresholds_n1_block_n2_warning_n5_limitation(tmp_path):
    for n, expected_blocker, expected_warning in [
        (1, "insufficient_biological_replicates_n1", None),
        (2, None, "low_biological_replicates_n2"),
    ]:
        samples = (
            [{"sample": f"C{i}", "group": "ctrl"} for i in range(1, n + 1)]
            + [{"sample": f"T{i}", "group": "trt"} for i in range(1, n + 1)]
        )
        counts, group = _write_design_fixture(tmp_path / f"n{n}", samples, seed=31 + n)
        analysis = analyze_design_from_path(group, {"contrast": "trt_vs_ctrl", "method": "edger"})
        codes = {i["code"]: i["severity"] for i in analysis["issues"]}
        if expected_blocker:
            assert codes.get(expected_blocker) == "BLOCKER"
            assert "zero_residual_df" in codes
        if expected_warning:
            assert codes.get(expected_warning) == "WARNING"
            assert analysis["ok"] is True
        if n == 2:
            ws = TaskWorkspace.create(tmp_path / "ws_n2", "p", "n2")
            res = run_skill(
                discover(SKILLS_DIR).get("differential_expression"),
                inputs={"counts": counts, "group": group},
                params={"contrast": "trt_vs_ctrl", "method": "limma", "expression_type": "counts"},
                workspace=ws,
            )
            assert res.ok, res.stderr
            summary = json.loads((ws.outputs / "de_summary.json").read_text())
            assert any("n=2" in w for w in summary["warnings"])
            assert summary["biological_n_by_group"] == {"ctrl": 2, "trt": 2}

    # n=5 per group: no low-power warning, but explicit limitation that n>=3
    # does not guarantee sufficient power
    samples5 = (
        [{"sample": f"C{i}", "group": "ctrl"} for i in range(1, 6)]
        + [{"sample": f"T{i}", "group": "trt"} for i in range(1, 6)]
    )
    counts5, group5 = _write_design_fixture(tmp_path / "n5", samples5, seed=41)
    ws5 = TaskWorkspace.create(tmp_path / "ws_n5", "p", "n5")
    res5 = run_skill(
        discover(SKILLS_DIR).get("differential_expression"),
        inputs={"counts": counts5, "group": group5},
        params={"contrast": "trt_vs_ctrl", "method": "edger", "expression_type": "counts"},
        workspace=ws5,
    )
    assert res5.ok, res5.stderr
    summary5 = json.loads((ws5.outputs / "de_summary.json").read_text())
    assert not any("low biological replication" in w for w in summary5["warnings"])
    assert any("does not guarantee sufficient statistical power" in x for x in summary5["limitations"])
    assert summary5["dispersion_fit"]["type"] == "default"


def test_unsupported_interaction_time_series_and_longitudinal_are_blocked(tmp_path):
    msg = detect_unsupported_design_text("请做 condition 和 batch 的 interaction 差异分析")
    assert msg and "interaction" in msg.lower()
    assert detect_unsupported_design_text("做 time-series 纵向差异分析") is not None
    assert detect_unsupported_design_text("普通两组差异分析，对比 treated_vs_control") is None

    samples = []
    for subj in range(1, 4):
        for cond in ("ctrl", "trt"):
            samples.append({"sample": f"S{subj}_{cond}", "group": cond, "timepoint": "day0" if cond == "ctrl" else "day7"})
    counts, group = _write_design_fixture(tmp_path, samples, seed=9)
    analysis = analyze_design_from_path(group, {"contrast": "trt_vs_ctrl"})
    blockers = {i["code"] for i in analysis["issues"] if i["severity"] == "BLOCKER"}
    assert "unsupported_longitudinal_design" in blockers

    # Chat must clarify/block and never silently downgrade to simple DE.
    data_dir = tmp_path / "proj_data"
    data_dir.mkdir()
    _write_design_fixture(data_dir, samples, seed=9)
    settings = Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "chat_data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/chat.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
        output_mode="project",
    )
    init_runtime(settings)
    project = create_project("unsupported_design", str(data_dir))
    turn = send_message(
        project.id,
        content="请对 treated 和 control 的 interaction 和 time-series 设计做差异分析",
        settings=settings,
    )
    assert turn.state == "interview", turn.assistant
    assert "unsupported" in (turn.note or "").lower() or "不支持" in (turn.assistant or "")
    assert turn.proposal is None


# ---------------------------------------------------------------------------
# Multi-contrast single fit / per-contrast result IDs / metadata / FDR scope
# ---------------------------------------------------------------------------

def test_multi_contrast_single_fit_independent_result_ids_metadata_and_within_contrast_fdr(tmp_path):
    samples = (
        [{"sample": f"C{i}", "group": "ctrl", "batch": "b1" if i <= 3 else "b2"} for i in range(1, 6)]
        + [{"sample": f"T{i}", "group": "trt", "batch": "b1" if i <= 2 else "b2"} for i in range(1, 6)]
    )
    counts, group = _write_design_fixture(tmp_path, samples, seed=17)
    db, task = _new_db_task()
    contract = discover(SKILLS_DIR).get("differential_expression")
    outcome = execute_and_record(
        db,
        task,
        contract,
        {"counts": counts, "group": group},
        {
            "contrast": "trt_vs_ctrl",
            "contrasts": ["trt_vs_ctrl", "ctrl_vs_trt"],
            "method": "edger",
            "expression_type": "counts",
            "batch_column": "batch",
        },
        tmp_path / "data_multi",
    )
    assert outcome.result.ok, outcome.result.stderr
    assert outcome.qc_errors == []
    assert len(outcome.contrast_result_ids) == 2
    assert len(set(outcome.contrast_result_ids)) == 2
    assert outcome.result_id == outcome.contrast_result_ids[0]

    store = ArtifactStore(tmp_path / "data_multi" / "workspaces" / "proj-step2")
    r1 = store.load_result(outcome.contrast_result_ids[0])
    r2 = store.load_result(outcome.contrast_result_ids[1])
    assert r1.result_id != r2.result_id
    for r in (r1, r2):
        assert r.status == "SUCCESS"
        for key in ("numerator", "denominator", "reference_level", "log2fc_direction", "fdr_scope", "fdr_method"):
            assert r.parameters.get(key), (key, r.parameters)
        assert r.parameters["fdr_scope"] == "within_contrast_bh"
        assert r.parameters["fdr_method"] == "BH"
        assert r.provenance["contrast_metadata"]["numerator"] == r.parameters["numerator"]
        assert r.provenance["contrast_metadata"]["denominator"] == r.parameters["denominator"]
        assert {a.name.split(":")[0] for a in r.artifacts} == {"de_contrast_bundle"}
        assert any("multi_contrast_manifest" not in a.file_path for a in r.artifacts)
    assert r1.parameters["numerator"] == "trt" and r1.parameters["denominator"] == "ctrl"
    assert r1.parameters["reference_level"] == "ctrl"
    assert r1.parameters["model_reference_level"] == "ctrl"
    assert r2.parameters["numerator"] == "ctrl" and r2.parameters["denominator"] == "trt"
    assert r2.parameters["reference_level"] == "trt"
    assert r2.parameters["model_reference_level"] == "ctrl"
    assert "trt up relative to ctrl" in r1.parameters["log2fc_direction"]
    assert "ctrl up relative to trt" in r2.parameters["log2fc_direction"]

    # Each contrast's BH adjustment is computed within that contrast only.
    csv1 = Path([a for a in r1.artifacts if a.name.endswith("DE_result.csv")][0].file_path)
    csv2 = Path([a for a in r2.artifacts if a.name.endswith("DE_result.csv")][0].file_path)
    rows1 = list(csv.DictReader(csv1.open()))
    rows2 = list(csv.DictReader(csv2.open()))
    assert [r["gene"] for r in rows1] == [r["gene"] for r in rows2]
    for rows in (rows1, rows2):
        pvals = [float(r["pvalue"]) for r in rows]
        adj_expected = _bh(pvals)
        for r, exp in zip(rows, adj_expected):
            assert float(r["padj"]) == pytest.approx(exp, rel=1e-6, abs=1e-12)
    by1 = {r["gene"]: r for r in rows1}
    by2 = {r["gene"]: r for r in rows2}
    for g in ("G001", "G020", "G050"):
        if by1[g]["logFC"] and by2[g]["logFC"]:
            assert float(by1[g]["logFC"]) == pytest.approx(-float(by2[g]["logFC"]), abs=1e-6)

    # manifest is stored as de_contrast_bundle artifact with primary run; locate it
    manifests = list((Path(outcome.workspace) / "outputs").rglob("multi_contrast_manifest.json"))
    assert manifests, "multi-contrast manifest missing"
    manifest = json.loads(manifests[0].read_text())
    assert manifest["manifest_version"] == "bioa.de_contrasts/v1"
    assert manifest["fdr_scope"] == "within_contrast_bh"
    assert manifest["fdr_method"] == "BH"
    assert len(manifest["contrasts"]) == 2
    assert "is_multi_contrast" in outcome.summary and outcome.summary["is_multi_contrast"] is True


# ---------------------------------------------------------------------------
# Duplicate gene IDs / gene symbol distinction / annotation-gated policy
# ---------------------------------------------------------------------------

def test_duplicate_gene_id_strict_block_and_annotated_policy_preserves_symbols(tmp_path):
    samples = (
        [{"sample": f"C{i}", "group": "ctrl"} for i in range(1, 4)]
        + [{"sample": f"T{i}", "group": "trt"} for i in range(1, 4)]
    )
    counts, group = _write_design_fixture(tmp_path, samples, seed=19, n_genes=20)
    rows = list(csv.reader(counts.open()))
    dup_row = list(rows[1])
    dup_row[0] = "G001"
    for j in range(1, len(dup_row)):
        dup_row[j] = str(int(dup_row[j]) + 7)
    rows.append(dup_row)
    with counts.open("w", newline="") as fh:
        csv.writer(fh).writerows(rows)

    # Same gene_symbol but distinct gene_id must remain separate records.
    anno = tmp_path / "gene_annotation.csv"
    with anno.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene_id", "feature_id", "start", "end", "gene_symbol"])
        for i in range(1, 21):
            w.writerow([f"G{i:03d}", f"F{i:03d}", i * 1000 + 1, i * 1000 + 100, f"SYM{i % 4}"])
        w.writerow(["G001", "F001_b", 1150, 1250, "SYM1"])

    de = discover(SKILLS_DIR).get("differential_expression")
    # Default strict block: preflight and direct skill both refuse.
    out = prepare_input_adaptation(
        de,
        {"counts": counts, "group": group, "gene_annotation": anno},
        tmp_path / "norm_default",
        params={"contrast": "trt_vs_ctrl"},
    )
    assert out["status"] == "blocked"
    assert "duplicate" in (out["question"] or "").lower() or "重复" in (out["question"] or "")
    res_dup = run_skill(
        de,
        inputs={"counts": counts, "group": group},
        params={"contrast": "trt_vs_ctrl", "method": "limma", "expression_type": "counts"},
        workspace=TaskWorkspace.create(tmp_path / "ws_dup0", "p", "dup0"),
    )
    assert not res_dup.ok
    assert "duplicate gene IDs detected" in res_dup.stderr

    # Explicit policy without annotation is rejected.
    out_no_anno = prepare_input_adaptation(
        de,
        {"counts": counts, "group": group},
        tmp_path / "norm_no_anno",
        params={"contrast": "trt_vs_ctrl", "duplicate_gene_policy": "sum"},
    )
    assert out_no_anno["status"] == "blocked"

    # Overlapping features in annotation rejected.
    bad_anno = tmp_path / "bad_annotation.csv"
    bad_anno.write_text(
        "gene_id,feature_id,start,end\n"
        + "".join(f"G{i:03d},F{i:03d},{i*1000+1},{i*1000+100}\n" for i in range(1, 21))
        + "G001,F001_b,1050,1150\n",
        encoding="utf-8",
    )
    out_bad = prepare_input_adaptation(
        de,
        {"counts": counts, "group": group, "gene_annotation": bad_anno},
        tmp_path / "norm_bad",
        params={"contrast": "trt_vs_ctrl", "duplicate_gene_policy": "sum"},
    )
    assert out_bad["status"] == "blocked"
    assert "overlap" in (out_bad["question"] or "").lower() or "重叠" in (out_bad["question"] or "")

    # Explicit policy + valid annotation -> auditable aggregation; same symbol
    # different gene_id records stay separate.
    adapted = prepare_input_adaptation(
        de,
        {"counts": counts, "group": group, "gene_annotation": anno},
        tmp_path / "norm_sum",
        params={"contrast": "trt_vs_ctrl", "duplicate_gene_policy": "sum"},
    )
    assert adapted["status"] == "adapted", adapted
    ops = [op["op"] for rec in adapted["records"] for op in rec["ops"]]
    assert "dedupe_first_column_sum" in ops
    adapted_counts = Path(adapted["paths"]["counts"])
    adapted_genes = [r[0] for r in list(csv.reader(adapted_counts.open()))[1:]]
    assert len(adapted_genes) == len(set(adapted_genes)) == 20
    assert "G001" in adapted_genes and "G002" in adapted_genes
    ws = TaskWorkspace.create(tmp_path / "ws_dup_sum", "p", "dup_sum")
    res = run_skill(
        de,
        inputs={"counts": adapted_counts, "group": group},
        params={"contrast": "trt_vs_ctrl", "method": "limma", "expression_type": "counts"},
        workspace=ws,
    )
    assert res.ok, res.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert summary["n_tested"] == 20
    out_genes = [r["gene"] for r in csv.DictReader((ws.outputs / "DE_result.csv").open())]
    assert set(out_genes) == {f"G{i:03d}" for i in range(1, 21)}

    # Direct API with raw duplicated counts + annotation + policy aggregates
    # inside R as well (cross-layer enforcement).
    ws_r = TaskWorkspace.create(tmp_path / "ws_dup_r", "p", "dup_r")
    res_r = run_skill(
        de,
        inputs={"counts": counts, "group": group, "gene_annotation": anno},
        params={
            "contrast": "trt_vs_ctrl",
            "method": "limma",
            "expression_type": "counts",
            "duplicate_gene_policy": "sum",
        },
        workspace=ws_r,
    )
    assert res_r.ok, res_r.stderr
    assert "aggregated 1 duplicated gene ID row(s)" in res_r.stderr
    rows_r = list(csv.DictReader((ws_r.outputs / "DE_result.csv").open()))
    assert len(rows_r) == 20


# ---------------------------------------------------------------------------
# batch_correction semantics: exploratory/visualization only; never DE input
# ---------------------------------------------------------------------------

def test_batch_correction_artifacts_forbidden_as_de_input_across_layers(tmp_path):
    samples = [f"S{i}" for i in range(1, 9)]
    batch = ["B1", "B1", "B2", "B2", "B1", "B1", "B2", "B2"]
    groups = ["control"] * 4 + ["treated"] * 4
    counts = tmp_path / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 51):
            w.writerow([f"g{i:02d}", *[100 + i + (j % 4) * 3 for j in range(8)]])
    meta = tmp_path / "colData.csv"
    with meta.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample_id", "batch", "condition"])
        for s, b, g in zip(samples, batch, groups):
            w.writerow([s, b, g])
    group = tmp_path / "group.csv"
    group.write_text(
        "sample,group\n" + "".join(f"{s},{g}\n" for s, g in zip(samples, groups)),
        encoding="utf-8",
    )

    reg = discover(SKILLS_DIR)
    bc = reg.get("batch_correction")
    de = reg.get("differential_expression")
    db, task = _new_db_task(project_id="proj-bc", task_id="task-bc")
    outcome = execute_and_record(
        db,
        task,
        bc,
        {"counts": counts, "metadata": meta},
        {"min_count": 10, "min_samples": 1},
        tmp_path / "data_bc",
    )
    assert outcome.result.ok, outcome.result.stderr
    assert outcome.summary["matrix_semantics"] == "log_expression_batch_adjusted"
    assert outcome.summary["count_based_de_allowed"] is False
    assert outcome.summary["allowed_uses"] == ["exploratory_analysis", "visualization"]

    from bioa.db.models import Artifact as ArtifactRow

    art_rows = db.query(ArtifactRow).filter(ArtifactRow.task_id == task.id).all()
    cm = [a for a in art_rows if a.kind == "table"][0]
    meta_json = cm.meta_json if isinstance(cm.meta_json, dict) else json.loads(cm.meta_json or "{}")
    assert meta_json["matrix_semantics"] == "log_expression_batch_adjusted"
    assert meta_json["count_based_de_allowed"] is False
    corrected_path = Path(cm.path)
    assert corrected_path.is_file()
    sidecar = corrected_path.with_name(corrected_path.stem + ".metadata.json")
    assert sidecar.is_file()
    side = json.loads(sidecar.read_text())
    assert side["matrix_semantics"] == "log_expression_batch_adjusted"
    assert side["count_based_de_allowed"] is False
    assert "raw_counts" in side["forbidden_uses"]

    from bioa.results import ArtifactStore

    stored = ArtifactStore(tmp_path / "data_bc" / "workspaces" / "proj-bc").load_result(outcome.result_id)
    assert stored.provenance["matrix_semantics"] == "log_expression_batch_adjusted"
    assert stored.provenance["count_based_de_allowed"] is False
    assert stored.provenance["matrix_semantics_source"] == "artifact_metadata"
    assert any(
        a.metadata.get("matrix_semantics") == "log_expression_batch_adjusted"
        for a in stored.artifacts
    )

    # Service layer: even exploratory/logcpm DE cannot consume corrected matrix.
    db.add(Task(id="task-de", project_id="proj-bc", title="de"))
    db.commit()
    task_de = db.get(Task, "task-de")
    from bioa.execution.service import ExecutionError

    with pytest.raises(ExecutionError) as ei:
        execute_and_record(
            db,
            task_de,
            de,
            {"counts": corrected_path, "group": group},
            {
                "contrast": "treated_vs_control",
                "method": "limma",
                "expression_type": "logcpm",
                "inference_type": "exploratory",
            },
            tmp_path / "data_bc",
        )
    assert "batch_corrected_matrix_forbidden" in str(ei.value)

    # Runner / direct API layer.
    with pytest.raises(SkillContractError) as ei2:
        run_skill(
            de,
            inputs={"counts": corrected_path, "group": group},
            params={
                "contrast": "treated_vs_control",
                "method": "limma",
                "expression_type": "logcpm",
                "inference_type": "exploratory",
            },
            workspace=TaskWorkspace.create(tmp_path / "ws_sem", "p", "sem"),
        )
    assert "matrix semantics" in str(ei2.value).lower() or "batch_corrected" in str(ei2.value)
    assert semantics_issues_for_inputs(de, {"counts": corrected_path})

    # Chat preflight layer.
    prep = prepare_input_adaptation(
        de,
        {"counts": corrected_path, "group": group},
        tmp_path / "norm_sem",
        params={"contrast": "treated_vs_control", "method": "limma", "expression_type": "logcpm"},
    )
    assert prep["status"] == "blocked"
    assert "log_expression_batch_adjusted" in (prep["question"] or "") or "batch_corrected" in (prep["question"] or "")


# ---------------------------------------------------------------------------
# Metadata classification & parsing helpers
# ---------------------------------------------------------------------------

def test_subject_batch_technical_timepoint_metadata_parsed(tmp_path):
    group = tmp_path / "meta.csv"
    group.write_text(
        "sample,group,patient_id,batch,technical_replicate_id,biological_sample_id,timepoint\n"
        "S1,ctrl,P1,b1,t1,C1,day0\n",
        encoding="utf-8",
    )
    parsed = parse_group_table(group)
    assert parsed is not None
    assert parsed["batch_column"] == "batch"
    assert parsed["pairing_column"] == "patient_id" or parsed["biological_unit_column"] or parsed["technical_replicate_column"] == "technical_replicate_id"
    assert parsed["technical_replicate_column"] == "technical_replicate_id"
    assert parsed["biological_unit_column"] == "biological_sample_id"
    assert parsed["timepoint_column"] == "timepoint"


def test_contrasts_only_and_service_duplicate_annotation_paths(tmp_path):
    # contrasts-only: primary contrast derived from first list entry
    samples = (
        [{"sample": f"C{i}", "group": "ctrl", "batch": "b1" if i <= 3 else "b2"} for i in range(1, 6)]
        + [{"sample": f"T{i}", "group": "trt", "batch": "b1" if i <= 2 else "b2"} for i in range(1, 6)]
    )
    counts, group = _write_design_fixture(tmp_path / "multi", samples, seed=23)
    db, task = _new_db_task(project_id="proj-conly", task_id="task-conly")
    de = discover(SKILLS_DIR).get("differential_expression")
    outcome = execute_and_record(
        db, task, de,
        {"counts": counts, "group": group},
        {"contrasts": ["trt_vs_ctrl", "ctrl_vs_trt"], "method": "edger", "expression_type": "counts"},
        tmp_path / "data_conly",
    )
    assert outcome.result.ok, outcome.result.stderr
    assert outcome.summary["is_multi_contrast"] is True
    assert len(outcome.contrast_result_ids) == 2
    assert outcome.contrast_result_ids[0] == outcome.result_id
    assert outcome.summary["contrast"] == "trt_vs_ctrl"

    # service direct path with raw duplicate gene IDs + explicit annotation + policy
    dup_samples = (
        [{"sample": f"C{i}", "group": "ctrl"} for i in range(1, 4)]
        + [{"sample": f"T{i}", "group": "trt"} for i in range(1, 4)]
    )
    dup_counts, dup_group = _write_design_fixture(tmp_path / "dupsvc", dup_samples, seed=29, n_genes=20)
    rows = list(csv.reader(dup_counts.open()))
    extra = list(rows[1]); extra[0] = "G001"
    for j in range(1, len(extra)):
        extra[j] = str(int(extra[j]) + 5)
    rows.append(extra)
    with dup_counts.open("w", newline="") as fh:
        csv.writer(fh).writerows(rows)
    anno = tmp_path / "dupsvc" / "annotation.csv"
    with anno.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene_id", "feature_id", "start", "end"])
        for i in range(1, 21):
            w.writerow([f"G{i:03d}", f"F{i:03d}", i * 1000 + 1, i * 1000 + 100])
        w.writerow(["G001", "F001_b", 1150, 1250])
    db2, task2 = _new_db_task(project_id="proj-dupsvc", task_id="task-dupsvc")
    outcome2 = execute_and_record(
        db2, task2, de,
        {"counts": dup_counts, "group": dup_group, "gene_annotation": anno},
        {
            "contrast": "trt_vs_ctrl",
            "method": "limma",
            "expression_type": "counts",
            "duplicate_gene_policy": "sum",
        },
        tmp_path / "data_dupsvc",
    )
    assert outcome2.result.ok, outcome2.result.stderr
    assert outcome2.summary["n_tested"] == 20


def test_deseq2_dispersion_fallback_is_reported_separately(tmp_path):
    samples = (
        [{"sample": f"C{i}", "group": "ctrl", "batch": "b1" if i <= 3 else "b2"} for i in range(1, 6)]
        + [{"sample": f"T{i}", "group": "trt", "batch": "b1" if i <= 2 else "b2"} for i in range(1, 6)]
    )
    counts, group = _write_design_fixture(tmp_path / "deseq2", samples, seed=13)
    ws = TaskWorkspace.create(tmp_path / "ws_deseq2", "p", "deseq2")
    res = run_skill(
        discover(SKILLS_DIR).get("differential_expression"),
        inputs={"counts": counts, "group": group},
        params={
            "contrast": "trt_vs_ctrl",
            "method": "deseq2",
            "expression_type": "counts",
            "batch_column": "batch",
        },
        workspace=ws,
    )
    if not res.ok and "not installed" in (res.stderr + res.stdout):
        pytest.skip("DESeq2 R package not installed")
    assert res.ok, res.stderr
    summary = json.loads((ws.outputs / "de_summary.json").read_text())
    assert isinstance(summary["dispersion_fit"], dict)
    assert summary["dispersion_fit"]["type"] in {"default", "gene_wise_fallback"}
    if summary["dispersion_fit"]["type"] == "gene_wise_fallback":
        assert summary["dispersion_fit"]["reason"]
        assert any("dispersion-fit fallback" in w and "separate" in w for w in summary["warnings"])
    # low-power diagnostics remain distinct from dispersion-fit fallback
    assert not any("n=2" in w for w in summary["warnings"])
