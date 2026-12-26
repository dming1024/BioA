"""System-engineering property tests for universal subset selection.

Property (BioA invariant):

* For *any* skill whose inputs carry a sample / group dimension (declared
  matrix profiles, sample/group metadata profiles, or generic sample-level /
  long-format tables), natural-language subset requests are parsed and applied
  deterministically by BioA **before** the certified skill is proposed.
* A valid subset must be honoured (normalized copies -> proactive skill
  proposal); only when the selected subset cannot satisfy the skill's declared
  input requirements / pre-QC gate does BioA stop and explain why (with the
  active filter and concrete relaxation suggestions).
"""

from __future__ import annotations

import csv
from dataclasses import replace
from pathlib import Path

import pytest

from bioa.core.config import Settings
from bioa.data.group_table import (
    parse_group_selection_text,
    wants_group_subset,
)
from bioa.data.preprocessing import (
    apply_sample_selection,
    build_selection_scope,
    inspect_input_roles,
    resolve_input_profile,
    subset_requirement_blockers,
)
from bioa.data.selection import build_sample_selection
from bioa.execution.preflight import prepare_input_adaptation
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        skills_dir=str(SKILLS_DIR),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


def _write_all(tmp_path: Path) -> dict[str, Path]:
    samples = ["S1", "S2", "S3", "S4"]
    paths: dict[str, Path] = {}
    counts = tmp_path / "counts.csv"
    _write_csv(
        counts,
        ["gene", *samples],
        [[f"g{i:02d}", *[str(80 + i * 3 + j) for j in range(4)]] for i in range(1, 13)],
    )
    expr = tmp_path / "expression.csv"
    _write_csv(
        expr,
        ["gene", *samples],
        [[f"g{i:02d}", *[str(5 + i * 0.1 + j) for j in range(4)]] for i in range(1, 13)],
    )
    group = tmp_path / "group.csv"
    _write_csv(
        group,
        ["sample", "group"],
        [[s, "A" if idx < 2 else "B"] for idx, s in enumerate(samples)],
    )
    meta = tmp_path / "metadata.csv"
    _write_csv(
        meta,
        ["sample", "batch", "group"],
        [[s, "b1", "A" if idx < 2 else "B"] for idx, s in enumerate(samples)],
    )
    clinical = tmp_path / "clinical.csv"
    _write_csv(
        clinical,
        ["sample", "group", "time", "event"],
        [
            [s, "A" if idx < 2 else "B", str(10 + idx), str(idx % 2)]
            for idx, s in enumerate(samples)
        ],
    )
    roc = tmp_path / "roc.csv"
    _write_csv(
        roc,
        ["sample", "outcome", "score"],
        [[s, "1" if idx < 2 else "0", str(1 + idx)] for idx, s in enumerate(samples)],
    )
    maf = tmp_path / "maf.tsv"
    _write_csv(
        maf,
        [
            "Hugo_Symbol",
            "Tumor_Sample_Barcode",
            "Variant_Classification",
            "Reference_Allele",
            "Tumor_Seq_Allele2",
            "Chromosome",
            "Start_Position",
            "End_Position",
        ],
        [
            ["TP53", s, "Missense_Mutation", "A", "G", "1", "100", "100"]
            for s in samples
        ],
    )
    drug = tmp_path / "drug.csv"
    _write_csv(
        drug,
        ["cell_line_name", "drug_name", "response"],
        [[s, "D1", str(0.5 + idx)] for idx, s in enumerate(samples)],
    )
    de = tmp_path / "de.csv"
    _write_csv(
        de,
        ["gene", "logFC", "pvalue", "padj"],
        [[f"g{i:02d}", "1.0", "0.01", "0.05"] for i in range(1, 13)],
    )
    ranked = tmp_path / "ranked.tsv"
    _write_csv(
        ranked,
        ["rank", "gene_id", "rank_metric"],
        [[str(i), f"g{i:02d}", str(10 - i)] for i in range(1, 9)],
    )
    gmt = tmp_path / "sets.gmt"
    gmt.write_text("SET1\tdesc\tg01\tg02\tg03\n", encoding="utf-8")
    paths.update(
        counts=counts,
        expression=expr,
        group=group,
        metadata=meta,
        clinical=clinical,
        roc=roc,
        maf=maf,
        drug=drug,
        de=de,
        ranked=ranked,
        gmt=gmt,
    )
    return paths


def _synthetic_inputs(contract, paths: dict[str, Path]) -> dict[str, Path]:
    inputs: dict[str, Path] = {}
    for key, spec in contract.inputs.items():
        profile = resolve_input_profile(spec)
        k = key.lower()
        if profile == "counts_matrix":
            inputs[key] = paths["counts"]
        elif profile == "expression_matrix":
            inputs[key] = paths["expression"]
        elif profile in ("sample_group_table", "sample_metadata"):
            inputs[key] = paths["group"]
        elif profile == "expression_source":
            inputs[key] = paths["expression"]
        elif profile == "de_result_table":
            inputs[key] = paths["de"]
        elif profile == "ranked_gene_list":
            inputs[key] = paths["ranked"]
        elif profile == "gmt":
            inputs[key] = paths["gmt"]
        elif profile in (None, "generic_table", "table"):
            if "drug" in k:
                inputs[key] = paths["drug"]
            elif "maf" in k or k == "mutations":
                inputs[key] = paths["maf"]
            elif "clinical" in k:
                inputs[key] = paths["clinical"]
            elif k == "data":
                inputs[key] = paths["roc"]
            elif any(t in k for t in ("metadata", "traits", "group", "annotation")):
                inputs[key] = paths["metadata"]
            elif "expression" in k or "methylation" in k or "counts" in k:
                inputs[key] = paths["expression"]
    return inputs


def test_every_declared_matrix_or_sample_input_has_preprocessing_role(tmp_path):
    registry = discover(SKILLS_DIR)
    paths = _write_all(tmp_path)
    covered = 0
    for name in registry.names():
        contract = registry.get(name)
        inputs = _synthetic_inputs(contract, paths)
        roles = inspect_input_roles(contract, inputs)
        by_key = {r.key: r for r in roles}
        for key, spec in contract.inputs.items():
            if key not in inputs:
                continue
            prof = resolve_input_profile(spec)
            role = by_key[key]
            if prof in ("counts_matrix", "expression_matrix"):
                assert role.kind == "matrix", (name, key, role)
                assert role.sample_names, (name, key)
                covered += 1
            elif prof in ("sample_group_table", "sample_metadata"):
                assert role.kind in ("group_table", "sample_table"), (name, key, role)
                assert role.sample_names, (name, key)
                covered += 1
        if any(r.kind in ("matrix", "group_table", "sample_table") for r in roles):
            scope = build_selection_scope(contract, inputs)
            assert scope["available_groups"] or scope["available_samples"], (name, scope)
    assert covered >= 12


def test_generic_and_long_tables_support_subset_selection(tmp_path):
    registry = discover(SKILLS_DIR)
    base = tmp_path
    paths = _write_all(base)
    samples = ["S1", "S2", "S3", "S4"]

    # Generic clinical table (group + rows) -> group subset.
    survival = registry.get("survival_analysis")
    out = prepare_input_adaptation(
        survival,
        {"clinical": paths["clinical"]},
        base / "norm_survival",
        sample_selection={"keep_groups": ["A"]},
        enforce_method_safety=False,
    )
    assert out["status"] == "adapted", out.get("question")
    lines = Path(out["paths"]["clinical"]).read_text(encoding="utf-8").splitlines()
    assert lines == ["sample,group,time,event", "S1,A,10,0", "S2,A,11,1"]

    # Generic sample-only table (ROC) -> explicit sample subset.
    roc = registry.get("roc_analysis")
    out = prepare_input_adaptation(
        roc,
        {"data": paths["roc"]},
        base / "norm_roc",
        sample_selection={
            "keep_samples": ["S1", "S2"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert out["status"] == "adapted", out.get("question")
    assert Path(out["paths"]["data"]).read_text(encoding="utf-8").splitlines() == [
        "sample,outcome,score",
        "S1,1,1",
        "S2,1,2",
    ]

    # Long-format MAF table: sample column anywhere (Tumor_Sample_Barcode).
    maf = registry.get("maf_mutation_landscape")
    roles = {r.key: r for r in inspect_input_roles(maf, {"maf": paths["maf"]})}
    assert roles["maf"].kind == "sample_table"
    assert roles["maf"].sample_column == "Tumor_Sample_Barcode"
    out = prepare_input_adaptation(
        maf,
        {"maf": paths["maf"]},
        base / "norm_maf",
        sample_selection={
            "keep_samples": ["S1", "S3"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert out["status"] == "adapted", out.get("question")
    maf_rows = Path(out["paths"]["maf"]).read_text(encoding="utf-8").splitlines()
    assert {line.split(",")[1] for line in maf_rows[1:]} == {"S1", "S3"}

    # Drug-response: expression matrix columns + long table rows both filtered.
    drug = registry.get("drug_response_correlation")
    out = prepare_input_adaptation(
        drug,
        {"expression": paths["expression"], "drug_response": paths["drug"]},
        base / "norm_drug",
        sample_selection={
            "keep_samples": ["S1", "S2"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert out["status"] == "adapted", out.get("question")
    assert Path(out["paths"]["expression"]).read_text(encoding="utf-8").splitlines()[0] == (
        "gene,S1,S2"
    )
    drug_rows = Path(out["paths"]["drug_response"]).read_text(encoding="utf-8").splitlines()
    assert {line.split(",")[0] for line in drug_rows[1:]} == {"S1", "S2"}

    # Group-only table (no sample ID column): direct group row filtering.
    group_only = base / "clinical_group_only.csv"
    _write_csv(
        group_only,
        ["group", "time", "event"],
        [["A", "5", "1"], ["A", "6", "0"], ["B", "7", "1"], ["B", "8", "0"]],
    )
    scope = build_selection_scope(survival, {"clinical": group_only})
    assert scope["available_groups"] == ["A", "B"]
    mapping, records, info = apply_sample_selection(
        survival,
        {"clinical": group_only},
        base / "norm_group_only",
        {"keep_groups": ["A"]},
    )
    assert info is not None and info["keep_groups"] == ["A"]
    assert Path(mapping["clinical"]).read_text(encoding="utf-8").splitlines() == [
        "group,time,event",
        "A,5,1",
        "A,6,0",
    ]
    assert len(samples) == 4


def test_selection_parser_handles_broad_phrasing_without_false_positives():
    groups = ["Cancer", "Benign", "Surveillance"]
    expectations = {
        "只分析 Cancer 组的数据做PCA": ["Cancer"],
        "Cancer 组的数据做PCA": ["Cancer"],
        "只看 Cancer 组": ["Cancer"],
        "指定 Cancer 组": ["Cancer"],
        "Cancer 和 Benign 组的数据做PCA": ["Cancer", "Benign"],
        "分析 Cancer 和 Benign 两组数据": ["Cancer", "Benign"],
        "除了 Surveillance 其余都分析": ["Cancer", "Benign"],
        "Cancer group only": ["Cancer"],
    }
    for text, expected in expectations.items():
        parsed = parse_group_selection_text(text, groups)
        assert parsed is not None, text
        assert parsed["keep_groups"] == expected, (text, parsed)

    # Questions / ordinary contrast wording stay non-selection.
    assert parse_group_selection_text("Cancer 组有几个样本", groups) is None
    assert parse_group_selection_text("比较 Cancer 和 Benign 做差异分析", groups) is None
    assert wants_group_subset("只分析其中两个分组") is True

    combined = build_sample_selection(
        "只分析 Cancer 组的样本 ST-1 和 ST-2",
        available_groups=groups,
        available_samples=["ST-1", "ST-2", "ST-3"],
        groups={"Cancer": ["ST-1", "ST-2", "ST-3"], "Benign": []},
    )
    assert combined is not None
    assert combined["keep_groups"] == ["Cancer"]
    assert combined["keep_samples"] == ["ST-1", "ST-2"]


def test_valid_subsets_pass_but_impossible_subsets_return_reminder(tmp_path):
    registry = discover(SKILLS_DIR)
    paths = _write_all(tmp_path)
    samples = ["S1", "S2", "S3", "S4"]

    # Valid group subset (two samples, two groups) must be honoured.
    explore = registry.get("explore_data")
    ok = prepare_input_adaptation(
        explore,
        {"counts": paths["counts"], "group": paths["group"]},
        tmp_path / "ok_pca",
        sample_selection={
            "keep_samples": ["S1", "S2", "S3", "S4"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert ok["status"] in ("ok", "adapted"), ok.get("question")

    # Selecting only 1 sample violates explore_data preconditions (>=2 samples/rows).
    blocked = prepare_input_adaptation(
        explore,
        {"counts": paths["counts"], "group": paths["group"]},
        tmp_path / "bad_pca",
        sample_selection={
            "keep_samples": ["S1"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert blocked["status"] == "blocked"
    q = blocked.get("question") or ""
    assert "所选数据子集不满足技能 explore_data 的输入要求" in q
    assert "当前筛选" in q and "S1" in q
    assert "min_samples" in q or "至少 2 个样本" in q or "min_rows" in q
    assert "放宽筛选条件" in q

    # Counts-only skill (no group table): matrix sample count still enforced.
    normalize = registry.get("normalize_expression")
    n_blocked = prepare_input_adaptation(
        normalize,
        {"counts": paths["counts"]},
        tmp_path / "bad_normalize",
        sample_selection={
            "keep_samples": ["S1"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert n_blocked["status"] == "blocked"
    assert "筛选后仅保留 1 个样本" in (n_blocked.get("question") or "")
    assert "放宽筛选条件" in (n_blocked.get("question") or "")

    # Survival analysis min_rows=2: selecting one row must remind.
    survival = registry.get("survival_analysis")
    s_blocked = prepare_input_adaptation(
        survival,
        {"clinical": paths["clinical"]},
        tmp_path / "bad_survival",
        sample_selection={
            "keep_samples": ["S1"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert s_blocked["status"] == "blocked"
    assert "min_rows=2" in (s_blocked.get("question") or "")
    assert "放宽筛选条件" in (s_blocked.get("question") or "")

    # min_events precondition supplement.
    survival_events = replace(
        survival,
        preconditions={**survival.preconditions, "min_events": 3},
    )
    event_blockers = subset_requirement_blockers(
        survival_events, {"clinical": paths["clinical"]}, params={}
    )
    assert any("事件" in item and "min_events" not in item for item in event_blockers)
    assert any("3 个事件" in item for item in event_blockers)

    # DE subset with 1 replicate/group passes preconditions shape but fails QC;
    # the reminder must carry the active filter and relaxation hint.
    de_counts = tmp_path / "de_counts.csv"
    _write_csv(
        de_counts,
        ["gene", "D1", "D2", "D3", "D4"],
        [[f"g{i:02d}", "90", "95", "100", "105"] for i in range(1, 21)],
    )
    de_group = tmp_path / "de_group.csv"
    _write_csv(
        de_group,
        ["sample", "group"],
        [["D1", "X"], ["D2", "X"], ["D3", "Y"], ["D4", "Y"]],
    )
    de = registry.get("differential_expression")
    de_blocked = prepare_input_adaptation(
        de,
        {"counts": de_counts, "group": de_group},
        tmp_path / "bad_de",
        params={"contrast": "X_vs_Y"},
        sample_selection={
            "keep_samples": ["D1", "D3"],
            "explicit_sample_filter": True,
        },
        enforce_method_safety=False,
    )
    assert de_blocked["status"] == "blocked"
    dq = de_blocked.get("question") or ""
    assert "当前样本筛选" in dq and "D1" in dq
    assert "insufficient_replicates" in dq or "生物学重复" in dq
    assert "放宽筛选" in dq
    assert len(samples) == 4


def test_valid_subset_in_chat_proactively_builds_skill_proposal_for_de(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "dataset"
    data_dir.mkdir()
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    groups = ["A", "A", "B", "B", "C", "C"]
    _write_csv(
        data_dir / "counts.csv",
        ["gene", *samples],
        [
            [f"g{i:02d}", *[str(80 + i * 3 + j) for j in range(6)]]
            for i in range(1, 21)
        ],
    )
    _write_csv(
        data_dir / "group.csv",
        ["sample", "group"],
        [[s, g] for s, g in zip(samples, groups)],
    )
    project = create_project("universal_de", str(data_dir))
    turn = send_message(
        project.id,
        content="只保留 A 和 B 组做差异分析，比较 A 和 B",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "differential_expression"
    assert turn.proposal is not None
    assert turn.proposal["sample_selection"]["keep_groups"] == ["A", "B"]
    assert turn.proposal["sample_selection"]["preprocessing_stage"] == "subset_selection"
    counts_path = Path(turn.proposal["inputs"]["counts"])
    group_path = Path(turn.proposal["inputs"]["group"])
    assert counts_path.read_text(encoding="utf-8").splitlines()[0] == "gene,S1,S2,S3,S4"
    assert "C" not in group_path.read_text(encoding="utf-8")


def test_impossible_chat_subset_explains_selection_and_suggestion(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "dataset"
    data_dir.mkdir()
    samples = ["S1", "S2", "S3", "S4"]
    _write_csv(
        data_dir / "counts.csv",
        ["gene", *samples],
        [[f"g{i:02d}", *[str(80 + i + j) for j in range(4)]] for i in range(1, 13)],
    )
    _write_csv(
        data_dir / "group.csv",
        ["sample", "group"],
        [[s, "A" if idx < 2 else "B"] for idx, s in enumerate(samples)],
    )
    project = create_project("universal_bad", str(data_dir))
    turn = send_message(
        project.id,
        content="只使用样本 S1 做 PCA 质控",
        settings=settings,
    )
    assert turn.proposal is None
    assert "所选数据子集不满足技能 explore_data 的输入要求" in turn.assistant
    assert "当前筛选" in turn.assistant and "S1" in turn.assistant
    assert "放宽筛选条件" in turn.assistant
