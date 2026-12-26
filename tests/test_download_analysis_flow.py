"""Regression tests for download → preprocessing → differential analysis flows.

Covers the user-facing failures:
* GEO download must chain to series-matrix extraction and DE with inferred
  grouping/contrast (GSE319331-style metadata-only series matrix + suppl counts).
* A DE request over already-downloaded GEO files must derive the group table
  from the series matrix instead of asking for a group file path.
* TCGA "tumor 和 normal" wording must set sample_types, and long downloads must
  report progress and resume from cached partial files.
"""

from __future__ import annotations

import csv
import gzip
import json
import threading
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bioa.agent.interview import is_affirmative
from bioa.agent.rules import rule_extract_project
from bioa.core.config import Settings
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

GSMS = [f"GSM{200 + i}" for i in range(6)]
TITLES = ["S1", "S2", "S3", "S4", "S5", "S6"]
GROUPS = ["Cancer"] * 3 + ["Benign"] * 2 + ["Surveillance"] * 1


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return


@contextmanager
def _serve(directory: Path):
    handler = partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _series_matrix_text() -> str:
    def row(prefix: str, values: list[str]) -> str:
        return prefix + "\t" + "\t".join(f'"{v}"' for v in values)

    lines = [
        '!Series_title\t"Metadata-only GEO fixture"',
        row("!Sample_geo_accession", GSMS),
        row("!Sample_title", TITLES),
        row("!Sample_source_name_ch1", ["nasal brushing"] * len(TITLES)),
        row(
            "!Sample_characteristics_ch1",
            [f"tissue: Nasal brushing" for _ in TITLES],
        ),
        row(
            "!Sample_characteristics_ch1",
            [f"cancer status: {g}" for g in GROUPS],
        ),
        row("!Sample_characteristics_ch1", [f"Sex: Male" for _ in TITLES]),
        "!series_matrix_table_begin",
        row("ID_REF", GSMS),
        "!series_matrix_table_end",
    ]
    return "\n".join(lines) + "\n"


def _write_counts(path: Path) -> None:
    """Write a GSE319331-style counts file: empty first header cell, RSEM-like floats."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        writer.writerow(["", *TITLES])
        for idx in range(1, 61):
            row: list[str] = [f"ENSG{idx:011d}.1"]
            for col, group in enumerate(GROUPS):
                base = 20.0 + idx * 0.5 + col * 0.25
                if idx in (1, 2) and group == "Cancer":
                    base *= 4
                if idx == 3 and group == "Benign":
                    base *= 4
                row.append(f"{base:.2f}")
            writer.writerow(row)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        allowed_data_roots=str(tmp_path),
        data_dir=str(tmp_path / "bioa_data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(SKILLS_DIR),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


def test_geo_download_chains_to_extract_and_de(tmp_path):
    tree = tmp_path / "site"
    series_dir = tree / "geo" / "series" / "GSE319nnn" / "GSE319331"
    (series_dir / "matrix").mkdir(parents=True)
    with gzip.open(
        series_dir / "matrix" / "GSE319331_series_matrix.txt.gz",
        "wt",
        encoding="utf-8",
    ) as fh:
        fh.write(_series_matrix_text())
    _write_counts(series_dir / "suppl" / "GSE319331_counts.tsv.gz")

    settings = _settings(tmp_path)
    init_runtime(settings)
    data_dir = tmp_path / "data_root"
    data_dir.mkdir()
    project = create_project("geo_chain", str(data_dir))

    with _serve(tree) as server_root:
        base_url = f"{server_root}/geo/series"
        turn = send_message(
            project.id,
            content=(
                "帮我下载这个GEO数据并进行差异表达分析，"
                f"数据集ID：GSE319331，base_url={base_url}"
            ),
            settings=settings,
        )
        assert turn.state == "awaiting_execution_approval", turn.assistant
        assert turn.skill == "geo_download"

        # Confirm download -> handoff proposes extraction with counts and an
        # inferred grouping field.
        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.state == "completed", turn.assistant
        assert turn.execution_ok is True
        assert "下一步可以直接续接 geo_series_matrix_extract" in turn.assistant
        assert "cancer status" in turn.assistant
        assert "expression_source=counts" in turn.assistant

        # Confirm extraction -> handoff proposes DE with an inferred contrast.
        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.skill == "geo_series_matrix_extract"
        assert turn.state == "completed", turn.assistant
        assert turn.execution_ok is True
        assert "下一步可以直接续接 differential_expression" in turn.assistant
        assert "Cancer_vs_Benign" in turn.assistant

        # "确认" confirms the inferred contrast, then shows the DE proposal.
        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.skill == "differential_expression"
        assert turn.state == "awaiting_execution_approval", turn.assistant
        assert turn.proposal["params"]["contrast"] == "Cancer_vs_Benign"
        assert turn.proposal["params"]["expression_type"] == "other"

        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.state == "completed", turn.assistant
        assert turn.execution_ok is True
        summary = turn.execution["summary"]
        assert summary["contrast"] == "Cancer_vs_Benign"
        assert summary["method"] == "limma"
        assert summary["n_tested"] == 60
        assert "de_result" in {a["artifact"] for a in turn.artifacts}


def test_direct_de_from_downloaded_geo_files_derives_group_and_contrast(tmp_path):
    data_dir = tmp_path / "BioA_results"
    (data_dir / "supplementary").mkdir(parents=True)
    with gzip.open(
        data_dir / "series_matrix.txt.gz", "wt", encoding="utf-8"
    ) as fh:
        fh.write(_series_matrix_text())
    _write_counts(data_dir / "supplementary" / "GSE319331_counts.tsv.gz")

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("geo_direct_de", str(data_dir))

    turn = send_message(
        project.id,
        content=f"数据在{data_dir}，请你查阅，然后开始差异比较分析",
        settings=settings,
    )
    # Group table is derived from the series matrix; only the contrast needs
    # a quick confirmation instead of asking for a group file path.
    assert turn.skill == "differential_expression"
    assert turn.state == "interview", turn.assistant
    assert turn.missing_fields == ["contrast"]
    assert "Cancer_vs_Benign" in turn.assistant
    assert "group" not in turn.missing_fields

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.proposal["params"]["contrast"] == "Cancer_vs_Benign"
    assert Path(turn.proposal["inputs"]["group"]).is_file()

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    assert turn.execution["summary"]["contrast"] == "Cancer_vs_Benign"
    assert turn.execution["summary"]["n_tested"] == 60


def test_continue_phrases_are_affirmative():
    assert is_affirmative("请继续")
    assert is_affirmative("继续执行")
    assert is_affirmative("确认")


def test_geo_counts_with_blank_corner_header_is_not_transposed(tmp_path):
    """GSE319331-style counts: empty corner cell + ST-n sample titles + Ensembl rows."""
    from bioa.data.profiler import DataProfiler
    from bioa.execution.preflight import profile_contract_inputs

    counts = tmp_path / "GSE319331_counts.tsv.gz"
    samples = [f"ST-{i}" for i in range(1, 16)]
    with gzip.open(counts, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        writer.writerow(["", *samples])
        for idx in range(1, 201):
            row = [f"ENSG{idx:011d}.1"]
            row += [f"{1000 + idx * 3.25 + col:.2f}" for col in range(len(samples))]
            writer.writerow(row)

    contract = discover(SKILLS_DIR).get("geo_series_matrix_extract")
    report = profile_contract_inputs(contract, {"counts": counts})
    res = report["inputs"]["counts"]
    assert res["observed"]["orientation"] == "standard"
    assert res["observed"]["sample_names"][:3] == ["ST-1", "ST-2", "ST-3"]
    assert not any(op["op"] == "transpose_table" for op in res["plan"])

    prof = DataProfiler().inspect(counts)
    assert prof.orientation == "features_x_samples"
    assert prof.gene_id_type == "ensembl"
    assert prof.sample_columns[:3] == ["ST-1", "ST-2", "ST-3"]


def test_direct_extract_infers_group_field_and_expression_source(tmp_path):
    data_dir = tmp_path / "geo_root"
    data_dir.mkdir()
    with gzip.open(data_dir / "series_matrix.txt.gz", "wt", encoding="utf-8") as fh:
        fh.write(_series_matrix_text())
    _write_counts(data_dir / "supplementary" / "GSE319331_counts.tsv.gz")

    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("geo_extract_infer", str(data_dir))
    turn = send_message(
        project.id,
        content="解析 GSE319331 的 series matrix 并做差异分析",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "geo_series_matrix_extract"
    assert turn.proposal["params"]["group_field"] == "cancer status"
    assert turn.proposal["params"]["expression_source"] == "counts"


def test_tcga_bare_tumor_normal_sets_sample_types():
    registry = discover(SKILLS_DIR)
    contract = registry.get("tcga_download")
    _, params, _ = rule_extract_project(
        "请下载TCGA-ESCA的基因表达数据把，包括tumor 和 normal",
        contract,
        [],
    )
    values = {p.key: p.value for p in params}
    assert values["project"] == "TCGA-ESCA"
    assert values["sample_types"] == "Primary Tumor,Solid Tissue Normal"
    assert contract.params["workers"].default == 8
