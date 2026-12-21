import csv
import json
from pathlib import Path

from bioa.core.config import Settings
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

COUNTS_HEADER = [
    "gene",
    "S1- DCIS fibroblast",
    "S2- DCIS fibroblast",
    "S3-DCIS fibroblast",
    "S4- IDC fibroblast",
    "S5- IDC fibroblast",
    "S6-IDC fibroblast",
]
TITLES = [
    "S1- DCIS fibroblast",
    "S2- DCIS fibroblast",
    "S3-DCIS fibroblast",
    "S4- IDC fibroblast",
    "S5- IDC fibroblast",
    "S6-IDC fibroblast",
]
STAGES = ["DCIS", "DCIS", "DCIS", "IDC", "IDC", "IDC"]


def _write_counts(path: Path) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(COUNTS_HEADER)
        for i in range(1, 21):
            writer.writerow([f"g{i:02d}", *[str(10 + i) for _ in range(6)]])


def test_metadata_group_table_aligns_to_counts(tmp_path):
    registry = discover(SKILLS_DIR)
    counts = tmp_path / "counts.csv"
    _write_counts(counts)
    meta = tmp_path / "metadata.csv"
    with meta.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["patient", "title", "stage", "age"])
        for idx, (title, stage) in enumerate(zip(TITLES, STAGES), start=1):
            # Titles differ in whitespace from counts columns; normalization aligns them.
            writer.writerow([f"P{idx}", title.replace("-", "- "), stage, str(40 + idx)])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "meta")
    result = run_skill(
        registry.get("metadata_group_table"),
        inputs={"metadata": meta, "counts": counts},
        params={"group_field": "stage"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    assert {a.artifact for a in result.artifacts} == {"group", "group_summary"}
    summary = json.loads((ws.outputs / "group_summary.json").read_text())
    assert summary["sample_column"] == "title"
    assert summary["group_field"] == "stage"
    assert summary["n_samples"] == 6
    assert summary["groups"] == {"DCIS": 3, "IDC": 3}
    assert summary["alignment"]["n_matched"] == 6
    with (ws.outputs / "group_table.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["sample"] for r in rows] == COUNTS_HEADER[1:]
    assert [r["group"] for r in rows] == STAGES


def test_metadata_group_table_key_value_cells_and_auto_group(tmp_path):
    registry = discover(SKILLS_DIR)
    meta = tmp_path / "samples.tsv"
    with meta.open("w", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(["sample_id", "characteristics"])
        for idx, title in enumerate(TITLES):
            kind = "DCIS fibroblast" if idx < 3 else "IDC fibroblast"
            writer.writerow([f"X{idx + 1}", f"cell subtype: {kind}"])
    ws = TaskWorkspace.create(tmp_path / "ws", "p", "meta_kv")
    result = run_skill(
        registry.get("metadata_group_table"),
        inputs={"metadata": meta},
        params={"group_field": "cell_subtype"},
        workspace=ws,
    )
    assert result.ok, result.stderr
    summary = json.loads((ws.outputs / "group_summary.json").read_text())
    assert summary["sample_column"] == "sample_id"
    assert summary["group_field"] == "cell_subtype"
    assert summary["groups"] == {"DCIS fibroblast": 3, "IDC fibroblast": 3}

    # Direct group column auto-detection when group_field is omitted.
    meta2 = tmp_path / "direct.csv"
    with meta2.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "condition"])
        for idx in range(6):
            writer.writerow([f"S{idx + 1}", "treated" if idx < 3 else "control"])
    ws2 = TaskWorkspace.create(tmp_path / "ws2", "p", "meta_auto")
    result2 = run_skill(
        registry.get("metadata_group_table"),
        inputs={"metadata": meta2},
        params={},
        workspace=ws2,
    )
    assert result2.ok, result2.stderr
    summary2 = json.loads((ws2.outputs / "group_summary.json").read_text())
    assert summary2["group_field"] == "condition"
    assert summary2["groups"] == {"treated": 3, "control": 3}


def test_metadata_group_skill_service_handoff(tmp_path):
    data_dir = tmp_path / "data_root"
    data_dir.mkdir()
    _write_counts(data_dir / "counts.csv")
    meta = data_dir / "metadata.csv"
    with meta.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "stage"])
        for idx, title in enumerate(TITLES):
            writer.writerow([title, STAGES[idx]])
    settings = Settings(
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
    init_runtime(settings)
    project = create_project("meta_flow", str(data_dir))
    turn = send_message(
        project.id,
        content="根据 metadata.csv 生成分组表，分组字段用 stage",
        settings=settings,
    )
    assert turn.state == "awaiting_execution_approval", turn.assistant
    assert turn.skill == "metadata_group_table"
    assert turn.proposal["params"]["group_field"] == "stage"
    assert Path(turn.proposal["inputs"]["metadata"]).name == "metadata.csv"

    turn = send_message(project.id, content="确认", settings=settings)
    assert turn.state == "completed", turn.assistant
    assert turn.execution_ok is True
    group_path = next(a["path"] for a in turn.artifacts if a["artifact"] == "group")
    with Path(group_path).open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["sample"] for r in rows] == COUNTS_HEADER[1:]
    # Handoff prepared DE using counts discovered in data_root.
    assert "下一步可以直接续接 differential_expression" in turn.assistant
    assert "counts.csv" in turn.assistant
    assert "contrast" in turn.assistant
