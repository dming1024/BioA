"""Tests for the geo_download skill (local HTTP fixture, no external network)."""

from __future__ import annotations

import gzip
import json
import threading
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from bioa.agent.rules import classify_intent, detect_skill, rule_extract_project
from bioa.core.config import Settings
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]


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


def _series_matrix_bytes(prefix: str = "GSM") -> bytes:
    samples = [f"{prefix}{i}" for i in range(1, 5)]
    lines = [
        '!Series_title\t"Demo series"',
        "!Sample_geo_accession\t" + "\t".join(f'"{s}"' for s in samples),
        "!Sample_title\t" + "\t".join(f'"sample_{i}"' for i in range(1, 5)),
        "!Sample_source_name_ch1\t" + "\t".join('"tissue"' for _ in samples),
        "!Sample_characteristics_ch1\t"
        + "\t".join(
            ['"group: control"', '"group: control"', '"group: treated"', '"group: treated"']
        ),
        "!series_matrix_table_begin",
        '"ID_REF"\t' + "\t".join(f'"{s}"' for s in samples),
    ]
    for i in range(1, 31):
        base = 10 + (i % 7)
        vals = [base, base + 2, base * 8, base * 8 + 3]
        lines.append(f'"p{i:02d}"\t' + "\t".join(str(v) for v in vals))
    lines.append("!series_matrix_table_end")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _write_gz(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb") as fh:
        fh.write(data)


def _build_geo_tree(root: Path) -> Path:
    """Create a fake GEO HTTP tree under ``root`` and return base_url."""
    # GSE12345 -> GSE12nnn : single matrix + supplementary files + soft
    base1 = root / "geo" / "series" / "GSE12nnn" / "GSE12345"
    _write_gz(base1 / "matrix" / "GSE12345_series_matrix.txt.gz", _series_matrix_bytes())
    supp1 = base1 / "suppl"
    supp1.mkdir(parents=True, exist_ok=True)
    _write_gz(supp1 / "GSE12345_counts.csv.gz", b"gene,GSM1,GSM2,GSM3,GSM4\np01,10,12,80,83\n")
    _write_gz(supp1 / "GSE12345_tpm.csv.gz", b"gene,GSM1,GSM2,GSM3,GSM4\np01,1.0,1.2,8.0,8.3\n")
    (supp1 / "GSE12345_RAW.tar").write_bytes(b"0" * (200 * 1024))
    (supp1 / "filelist.txt").write_text("#Archive/File\tName\n", encoding="utf-8")
    _write_gz(base1 / "soft" / "GSE12345_family.soft.gz", b"^SERIES = GSE12345\n")

    # GSE12346 -> GSE12nnn : two platform matrices, soft, no suppl directory
    base2 = root / "geo" / "series" / "GSE12nnn" / "GSE12346"
    _write_gz(
        base2 / "matrix" / "GSE12346-GPL1_series_matrix.txt.gz",
        _series_matrix_bytes("GPL1GSM"),
    )
    _write_gz(
        base2 / "matrix" / "GSE12346-GPL2_series_matrix.txt.gz",
        _series_matrix_bytes("GPL2GSM"),
    )
    _write_gz(base2 / "soft" / "GSE12346_family.soft.gz", b"^SERIES = GSE12346\n")


def _run_geo(tmp_path: Path, base_url: str, params: dict, run_id: str = "t"):
    contract = discover(ROOT / "skills").get("geo_download")
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", run_id)
    merged = {"base_url": base_url, **params}
    result = run_skill(contract, inputs={}, params=merged, workspace=ws, timeout=60)
    return result, ws


def _manifest(ws: TaskWorkspace) -> dict:
    return json.loads((ws.outputs / "download_manifest.json").read_text(encoding="utf-8"))


def test_contract_loads_with_timeout_and_multiple_outputs():
    contract = discover(ROOT / "skills").get("geo_download")
    assert contract.timeout_hint == 1800
    assert contract.params["accession"].required is True
    outputs = {o.artifact: o for o in contract.outputs}
    assert outputs["series_matrix"].required is True
    assert outputs["supplementary"].multiple is True
    assert outputs["supplementary"].required is False
    assert outputs["download_manifest"].kind == "report"


def test_rule_routing_and_param_extraction_for_geo_download():
    registry = discover(ROOT / "skills")
    contract = registry.get("geo_download")

    assert detect_skill("下载 GSE10072 的 GEO 数据", registry) == "geo_download"
    assert detect_skill("帮我下载 GSE50 的 series matrix", registry) == "geo_download"
    assert detect_skill("拆分从 GEO 下载的 GSE50", registry) == "geo_series_matrix_extract"
    assert detect_skill("解析 GSE50 的 series matrix", registry) == "geo_series_matrix_extract"

    intent, skill = classify_intent(
        "能帮我下载 GSE50 吗？", registry=registry, pending=None, last_skill=None
    )
    assert (intent, skill) == ("run_analysis", "geo_download")
    intent, _ = classify_intent(
        "如何下载 GSE50？", registry=registry, pending=None, last_skill=None
    )
    assert intent == "question"

    def params_of(text: str) -> dict:
        _, params, _ = rule_extract_project(text, contract, [])
        return {p.key: p.value for p in params}

    assert params_of("下载 GSE 10072 的数据")["accession"] == "GSE10072"
    p = params_of("下载 GSE10072，只要 series matrix，不要补充文件")
    assert p["supplementary"] == "none"
    p = params_of("下载 GSE10072 的 RAW.tar 原始文件")
    assert p["supplementary"] == "raw"
    p = params_of("下载 GSE10072，全部补充文件也下载")
    assert p["supplementary"] == "all"
    p = params_of("下载 GSE10072 并下载 SOFT 元数据，单文件上限 1000")
    assert p["include_soft"] is True and p["max_file_mb"] == 1000.0
    p = params_of("下载 GSE10072，base_url=http://127.0.0.1:9000/geo/series")
    assert p["base_url"] == "http://127.0.0.1:9000/geo/series"


def test_download_processed_default_and_downstream_extract(tmp_path):
    tree = tmp_path / "site"
    _build_geo_tree(tree)
    with _serve(tree) as server_root:
        base_url = f"{server_root}/geo/series"
        result, ws = _run_geo(
            tmp_path,
            base_url,
            {"accession": "GSE12345", "include_soft": True},
            run_id="default",
        )
        assert result.ok, result.stderr
        names = {a.artifact for a in result.artifacts}
        assert names == {
            "series_matrix",
            "supplementary:GSE12345_counts.csv.gz",
            "supplementary:GSE12345_tpm.csv.gz",
            "soft_metadata",
            "download_manifest",
        }
        assert (ws.outputs / "supplementary" / "GSE12345_counts.csv.gz").is_file()
        assert not (ws.outputs / "supplementary" / "GSE12345_RAW.tar").exists()
        assert not (ws.outputs / "supplementary" / "filelist.txt").exists()
        assert not (ws.outputs / "series_matrix_files").exists()

        manifest = _manifest(ws)
        assert manifest["accession"] == "GSE12345"
        assert manifest["geo_bucket"] == "GSE12nnn"
        assert manifest["series_matrix"]["original_name"] == "GSE12345_series_matrix.txt.gz"
        assert manifest["series_matrix"]["n_matrix_files"] == 1
        assert manifest["supplementary"]["scope"] == "processed"
        assert manifest["supplementary"]["requested_count"] == 2
        assert manifest["supplementary"]["downloaded_count"] == 2
        assert manifest["soft"]["downloaded"] is True
        assert manifest["skipped"] == []
        assert manifest["warnings"] == []
        assert manifest["total_bytes"] > 0

        # The downloaded series_matrix feeds geo_series_matrix_extract unchanged.
        extract = discover(ROOT / "skills").get("geo_series_matrix_extract")
        ws2 = TaskWorkspace.create(tmp_path / "workspaces", "p", "extract", run_id="e")
        r2 = run_skill(
            extract,
            inputs={"series_matrix": ws.outputs / "series_matrix.txt.gz"},
            params={"group_field": "group"},
            workspace=ws2,
            timeout=60,
        )
        assert r2.ok, r2.stderr
        assert {"counts", "group", "extract_summary"} <= {a.artifact for a in r2.artifacts}


def test_supplementary_scopes_pattern_and_size_cap(tmp_path):
    tree = tmp_path / "site"
    _build_geo_tree(tree)
    with _serve(tree) as server_root:
        base_url = f"{server_root}/geo/series"
        # scope=none -> no supplementary at all
        res, ws = _run_geo(
            tmp_path, base_url, {"accession": "GSE12345", "supplementary": "none"}, "none"
        )
        assert res.ok, res.stderr
        assert not (ws.outputs / "supplementary").exists()
        assert not any(a.artifact.startswith("supplementary:") for a in res.artifacts)
        assert _manifest(ws)["supplementary"]["downloaded_count"] == 0

        # scope=raw -> only *_RAW.tar
        res, ws = _run_geo(
            tmp_path, base_url, {"accession": "GSE12345", "supplementary": "raw"}, "raw"
        )
        assert res.ok, res.stderr
        assert {a.artifact for a in res.artifacts if a.artifact.startswith("supplementary:")} == {
            "supplementary:GSE12345_RAW.tar"
        }

        # pattern filter
        res, ws = _run_geo(
            tmp_path,
            base_url,
            {
                "accession": "GSE12345",
                "supplementary": "all",
                "supplementary_pattern": "tpm",
            },
            "pattern",
        )
        assert res.ok, res.stderr
        assert {a.artifact for a in res.artifacts if a.artifact.startswith("supplementary:")} == {
            "supplementary:GSE12345_tpm.csv.gz"
        }

        # size cap: RAW.tar (200KB) is skipped, tiny processed files still downloaded
        res, ws = _run_geo(
            tmp_path,
            base_url,
            {"accession": "GSE12345", "supplementary": "all", "max_file_mb": 0.05},
            "cap",
        )
        assert res.ok, res.stderr
        names = {a.artifact for a in res.artifacts if a.artifact.startswith("supplementary:")}
        assert names == {
            "supplementary:GSE12345_counts.csv.gz",
            "supplementary:GSE12345_tpm.csv.gz",
        }
        manifest = _manifest(ws)
        assert manifest["supplementary"]["requested_count"] == 3
        assert manifest["supplementary"]["downloaded_count"] == 2
        assert [s["name"] for s in manifest["skipped"]] == ["GSE12345_RAW.tar"]
        assert any("max_file_mb" in w for w in manifest["warnings"])

        # primary series matrix over the cap -> explicit failure with hint
        res, _ = _run_geo(
            tmp_path,
            base_url,
            {"accession": "GSE12345", "supplementary": "none", "max_file_mb": 0.0001},
            "cap_primary",
        )
        assert not res.ok
        assert "max_file_mb" in res.stderr


def test_multi_platform_matrix_and_missing_suppl(tmp_path):
    tree = tmp_path / "site"
    _build_geo_tree(tree)
    with _serve(tree) as server_root:
        base_url = f"{server_root}/geo/series"
        res, ws = _run_geo(
            tmp_path,
            base_url,
            {"accession": "GSE12346", "include_soft": False},
            "multi",
        )
        assert res.ok, res.stderr
        names = {a.artifact for a in res.artifacts}
        assert "series_matrix" in names
        assert "series_matrices:GSE12346-GPL1_series_matrix.txt.gz" in names
        assert "series_matrices:GSE12346-GPL2_series_matrix.txt.gz" in names
        assert "soft_metadata" not in names
        manifest = _manifest(ws)
        assert manifest["series_matrix"]["n_matrix_files"] == 2
        assert manifest["series_matrix"]["original_name"] == "GSE12346-GPL1_series_matrix.txt.gz"
        assert manifest["soft"]["requested"] is False
        assert manifest["soft"]["downloaded"] is False
        assert any("no supplementary" in w for w in manifest["warnings"])
        # Primary copy matches the first platform matrix, both are valid gzip series matrices.
        assert (ws.outputs / "series_matrix.txt.gz").is_file()
        assert (ws.outputs / "series_matrix_files" / "GSE12346-GPL2_series_matrix.txt.gz").is_file()


def test_missing_accession_returns_clear_error(tmp_path):
    tree = tmp_path / "site"
    _build_geo_tree(tree)
    with _serve(tree) as server_root:
        base_url = f"{server_root}/geo/series"
        res, _ = _run_geo(tmp_path, base_url, {"accession": "GSE999999"}, "missing")
        assert not res.ok
        assert "GSE999999" in res.stderr
        assert "not found" in res.stderr or "404" in res.stderr

        from bioa.skills.contract import SkillContractError

        with pytest.raises(SkillContractError, match="accession"):
            _run_geo(tmp_path, base_url, {"accession": "not-a-gse"}, "bad")


def test_service_conversation_download_then_split(tmp_path):
    tree = tmp_path / "site"
    _build_geo_tree(tree)
    settings = Settings(
        env="test",
        data_dir=str(tmp_path / "data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(ROOT / "skills"),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )
    init_runtime(settings)
    project = create_project("geo_flow")
    with _serve(tree) as server_root:
        base_url = f"{server_root}/geo/series"
        turn = send_message(
            project.id,
            content=f"帮我下载 GSE12345 的 GEO 数据，base_url={base_url}",
            settings=settings,
        )
        assert turn.state == "awaiting_execution_approval", turn.assistant
        assert turn.skill == "geo_download"
        assert turn.proposal["params"]["accession"] == "GSE12345"
        assert turn.proposal["params"]["base_url"] == base_url
        assert "supplementary" in turn.proposal["defaults_applied"]

        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.state == "completed", turn.assistant
        assert turn.execution_ok is True
        names = {a["artifact"] for a in turn.artifacts}
        assert {
            "series_matrix",
            "supplementary:GSE12345_counts.csv.gz",
            "download_manifest",
        } <= names
        assert "GEO 数据下载完成" in turn.assistant

        downloaded = next(a["path"] for a in turn.artifacts if a["artifact"] == "series_matrix")

        # Follow-up: split the downloaded series matrix (artifact inherited as input).
        turn = send_message(
            project.id,
            content="把下载的 series_matrix 拆分为表达矩阵，group_field=group",
            settings=settings,
        )
        assert turn.state == "awaiting_execution_approval", turn.assistant
        assert turn.skill == "geo_series_matrix_extract"
        assert turn.proposal["inputs"]["series_matrix"] == downloaded
        assert turn.proposal["params"]["group_field"] == "group"

        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.state == "completed", turn.assistant
        assert {"counts", "group"} <= {a["artifact"] for a in turn.artifacts}
