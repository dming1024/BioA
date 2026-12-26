"""Regression tests for unified user-driven data subset selection.

Covers sample-ID inclusion/exclusion, ranges, combined group+sample filters,
counts-only skills, and end-to-end PCA execution on the selected subset.
"""

from __future__ import annotations

import csv
from pathlib import Path

from bioa.core.config import Settings
from bioa.data.selection import (
    build_sample_selection,
    parse_sample_selection_text,
)
from bioa.execution.preflight import prepare_input_adaptation
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

SAMPLES = [f"ST-{i}" for i in range(1, 16)]
GROUPS = ["Cancer"] * 10 + ["Benign"] * 4 + ["Surveillance"] * 1
GROUPS_MAP = {
    "Cancer": SAMPLES[:10],
    "Benign": SAMPLES[10:14],
    "Surveillance": SAMPLES[14:],
}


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


def _write_counts(path: Path, samples: list[str], n_genes: int = 24) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["gene", *samples])
        for idx in range(1, n_genes + 1):
            writer.writerow(
                [f"g{idx:02d}", *[str(100 + idx * 3 + j) for j in range(len(samples))]]
            )


def _write_group(path: Path, rows: list[tuple[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        writer.writerows(rows)


def test_parse_sample_selection_lists_ranges_and_exclusions():
    included = parse_sample_selection_text(
        "只使用样本 ST-1, ST-2, ST-5 做 PCA", SAMPLES
    )
    assert included is not None
    assert included["keep_samples"] == ["ST-1", "ST-2", "ST-5"]

    ranged = parse_sample_selection_text("使用 ST-1 到 ST-5 做PCA", SAMPLES)
    assert ranged is not None
    assert ranged["keep_samples"] == [f"ST-{i}" for i in range(1, 6)]

    excluded = parse_sample_selection_text("剔除样本 ST-15，然后PCA", SAMPLES)
    assert excluded is not None
    assert excluded["excluded_samples"] == ["ST-15"]
    assert "ST-15" not in excluded["keep_samples"]
    assert len(excluded["keep_samples"]) == 14

    english = parse_sample_selection_text("only use samples ST-1 to ST-4", SAMPLES)
    assert english is not None
    assert english["keep_samples"] == ["ST-1", "ST-2", "ST-3", "ST-4"]

    # Ordinary prose/questions must not trigger sample filtering.
    assert parse_sample_selection_text("基于样本表达进行PCA质控图绘制吧，使用logTPM", SAMPLES) is None
    assert parse_sample_selection_text("为什么 ST-1 异常", SAMPLES) is None


def test_build_sample_selection_combines_group_and_sample_constraints():
    selection = build_sample_selection(
        "只保留 Cancer 和 Benign 组并排除 ST-15",
        available_groups=list(GROUPS_MAP),
        available_samples=SAMPLES,
        groups=GROUPS_MAP,
    )
    assert selection is not None
    assert selection["keep_groups"] == ["Cancer", "Benign"]
    assert selection["excluded_groups"] == ["Surveillance"]
    assert "ST-15" not in selection["keep_samples"]
    assert selection["explicit_sample_filter"] is True

    single_group = build_sample_selection(
        "只使用 Cancer 组并排除 ST-9",
        available_groups=list(GROUPS_MAP),
        available_samples=SAMPLES,
        groups=GROUPS_MAP,
    )
    assert single_group is not None
    assert single_group["keep_groups"] == ["Cancer"]
    assert single_group["keep_samples"] == [
        "ST-1", "ST-2", "ST-3", "ST-4", "ST-5", "ST-6", "ST-7", "ST-8", "ST-10"
    ]


def test_prepare_adaptation_filters_explicit_sample_ids(tmp_path):
    contract = discover(SKILLS_DIR).get("explore_data")
    counts = tmp_path / "counts.csv"
    group = tmp_path / "group.csv"
    _write_counts(counts, SAMPLES)
    _write_group(group, list(zip(SAMPLES, GROUPS)))
    selection = {
        "schema": "bioa.sample_selection/v1",
        "keep_samples": ["ST-1", "ST-2", "ST-5"],
        "excluded_samples": [],
        "explicit_sample_filter": True,
    }
    out = prepare_input_adaptation(
        contract,
        {"counts": counts, "group": group},
        tmp_path / "normalized",
        enforce_method_safety=False,
        sample_selection=selection,
    )
    assert out["status"] == "adapted", out.get("question")
    records = {rec["input"]: rec for rec in out["records"]}
    group_lines = Path(records["group"]["output"]).read_text(encoding="utf-8").splitlines()
    assert group_lines == ["sample,group", "ST-1,Cancer", "ST-2,Cancer", "ST-5,Cancer"]
    counts_header = Path(records["counts"]["output"]).read_text(encoding="utf-8").splitlines()[0]
    assert counts_header == "gene,ST-1,ST-2,ST-5"
    assert out["selection"]["keep_samples"] == ["ST-1", "ST-2", "ST-5"]
    assert out["selection"]["n_samples_selected"] == 3


def test_counts_only_skill_supports_sample_selection(tmp_path):
    contract = discover(SKILLS_DIR).get("normalize_expression")
    counts = tmp_path / "counts.csv"
    _write_counts(counts, SAMPLES)
    selection = {
        "schema": "bioa.sample_selection/v1",
        "keep_samples": ["ST-1", "ST-2", "ST-3"],
        "excluded_samples": [],
        "explicit_sample_filter": True,
    }
    out = prepare_input_adaptation(
        contract,
        {"counts": counts},
        tmp_path / "normalized",
        enforce_method_safety=False,
        sample_selection=selection,
    )
    assert out["status"] == "adapted", out.get("question")
    assert out["records"][0]["input"] == "counts"
    header = Path(out["records"][0]["output"]).read_text(encoding="utf-8").splitlines()[0]
    assert header == "gene,ST-1,ST-2,ST-3"


def test_chat_sample_subset_pca_runs_on_selected_samples(tmp_path):
    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "project_data"
    data_dir.mkdir()
    fixture_samples = [f"ST-{i}" for i in range(1, 7)]
    fixture_groups = ["Cancer"] * 3 + ["Benign"] * 3
    _write_counts(data_dir / "counts.csv", fixture_samples)
    _write_group(data_dir / "group.csv", list(zip(fixture_samples, fixture_groups)))
    project = create_project("sample_subset", str(data_dir))

    turn = send_message(
        project.id,
        content="只使用样本 ST-1, ST-2, ST-4, ST-5 做PCA质控绘图",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal is not None
    selection = turn.proposal["sample_selection"]
    assert selection["keep_samples"] == ["ST-1", "ST-2", "ST-4", "ST-5"]
    assert selection["explicit_sample_filter"] is True
    group_path = Path(turn.proposal["inputs"]["group"])
    counts_path = Path(turn.proposal["inputs"]["counts"])
    assert len(group_path.read_text(encoding="utf-8").splitlines()) == 5  # header + 4
    assert counts_path.read_text(encoding="utf-8").splitlines()[0] == (
        "gene,ST-1,ST-2,ST-4,ST-5"
    )

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    summary = turn.execution["summary"]
    assert summary["n_samples"] == 4
    assert summary["groups"] == {"Benign": 2, "Cancer": 2}
