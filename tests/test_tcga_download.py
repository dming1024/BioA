"""Tests for the tcga_download skill (local GDC API fixture, no external network)."""

from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from bioa.agent.rules import classify_intent, detect_skill, rule_extract_project
from bioa.core.config import Settings
from bioa.execution.runner import run_skill
from bioa.execution.workspace import TaskWorkspace
from bioa.services import create_project, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
GENES = [f"g{i:02d}" for i in range(1, 61)]
BASE = {g: 40 + (i * 17) % 50 for i, g in enumerate(GENES)}
TUMOR_BARCODES = [f"TCGA-AA-{1000 + i}-01A" for i in range(3)]
NORMAL_BARCODES = [f"TCGA-AA-{2000 + i}-11A" for i in range(3)]


def _gdc_star_content(tumor: bool, sample_idx: int) -> bytes:
    lines = [
        "# gene model = GENCODE test fixture",
        "gene_id\tgene_name\tgene_type\tunstranded\tstranded_first\tstranded_second",
        "N_unmapped\t\t\t100\t100\t100",
        "N_multimapping\t\t\t25\t25\t25",
    ]
    for idx, gene in enumerate(GENES):
        value = BASE[gene] + sample_idx
        if tumor and gene == "g01":
            value *= 8
        if tumor and gene == "g02":
            value = max(1, value // 8)
        lines.append(
            f"ENSG{idx:05d}\tSYM_{gene}\tprotein_coding\t{value}\t{value}\t{value}"
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


def _fixture_files() -> list[dict]:
    files: list[dict] = []
    entries = [
        (TUMOR_BARCODES[0], "TCGA-AA-1000", "Primary Tumor", True, 1),
        (TUMOR_BARCODES[1], "TCGA-AA-1001", "Primary Tumor", True, 2),
        (TUMOR_BARCODES[2], "TCGA-AA-1002", "Primary Tumor", True, 3),
        (NORMAL_BARCODES[0], "TCGA-AA-2000", "Solid Tissue Normal", False, 4),
        (NORMAL_BARCODES[1], "TCGA-AA-2001", "Solid Tissue Normal", False, 5),
        (NORMAL_BARCODES[2], "TCGA-AA-2002", "Solid Tissue Normal", False, 6),
    ]
    for i, (barcode, patient, stype, tumor, sample_idx) in enumerate(entries, start=1):
        content = _gdc_star_content(tumor, sample_idx)
        files.append(
            {
                "project": "TCGA-TEST",
                "workflow": "STAR - Counts",
                "file_id": f"file-{i:04d}",
                "file_name": f"uuid-{i:04d}.rna_seq.augmented_star_gene_counts.tsv",
                "patient": patient,
                "barcode": barcode,
                "sample_type": stype,
                "content": content,
                "md5sum": hashlib.md5(content).hexdigest(),
            }
        )
    # Other workflow and project rows should be filtered out by the API query.
    other_content = _gdc_star_content(True, 9)
    files.append(
        {
            "project": "TCGA-TEST",
            "workflow": "HTSeq - Counts",
            "file_id": "file-htseq",
            "file_name": "uuid-htseq.htseq_counts.tsv",
            "patient": "TCGA-AA-9000",
            "barcode": "TCGA-AA-9000-01A",
            "sample_type": "Primary Tumor",
            "content": other_content,
            "md5sum": hashlib.md5(other_content).hexdigest(),
        }
    )
    files.append(
        {
            "project": "TCGA-OTHER",
            "workflow": "STAR - Counts",
            "file_id": "file-other-project",
            "file_name": "uuid-other.rna_seq.augmented_star_gene_counts.tsv",
            "patient": "TCGA-XX-0001",
            "barcode": "TCGA-XX-0001-01A",
            "sample_type": "Primary Tumor",
            "content": other_content,
            "md5sum": hashlib.md5(other_content).hexdigest(),
        }
    )
    return files


def _filter_values(filters: dict, field: str) -> list[str]:
    values: list[str] = []
    if not isinstance(filters, dict):
        return values
    for item in filters.get("content") or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if (
            isinstance(content, dict)
            and content.get("field") == field
            and isinstance(content.get("value"), list)
        ):
            values.extend(str(v) for v in content["value"])
    return values


@contextmanager
def _serve_gdc(fixture: list[dict]):
    projects = {
        "TCGA-TEST": {
            "project_id": "TCGA-TEST",
            "name": "Test Adenocarcinoma",
            "primary_site": ["Lung"],
            "program": {"name": "TCGA"},
        }
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path.startswith("/projects/"):
                pid = unquote(parsed.path[len("/projects/") :])
                data = projects.get(pid)
                if data is None:
                    self._send(404, json.dumps({"error": "not found"}).encode())
                    return
                self._send(200, json.dumps({"data": data, "warnings": {}}).encode())
                return
            if parsed.path == "/files":
                qs = parse_qs(parsed.query)
                filters = json.loads(qs.get("filters", ["{}"])[0])
                want_projects = _filter_values(filters, "cases.project.project_id")
                want_workflows = _filter_values(filters, "analysis.workflow_type")
                selected = [
                    item
                    for item in fixture
                    if (not want_projects or item["project"] in want_projects)
                    and (not want_workflows or item["workflow"] in want_workflows)
                ]
                start = int(qs.get("from", ["0"])[0])
                size = int(qs.get("size", ["100"])[0])
                page = selected[start : start + size]
                hits = [
                    {
                        "id": item["file_id"],
                        "file_id": item["file_id"],
                        "file_name": item["file_name"],
                        "md5sum": item["md5sum"],
                        "file_size": len(item["content"]),
                        "data_type": "Gene Expression Quantification",
                        "analysis": {"workflow_type": item["workflow"]},
                        "cases": [
                            {
                                "submitter_id": item["patient"],
                                "samples": [
                                    {
                                        "submitter_id": item["barcode"],
                                        "sample_type": item["sample_type"],
                                    }
                                ],
                            }
                        ],
                    }
                    for item in page
                ]
                body = {
                    "data": {
                        "hits": hits,
                        "pagination": {
                            "count": len(hits),
                            "total": len(selected),
                            "size": size,
                            "from": start,
                        },
                    },
                    "warnings": {},
                }
                self._send(200, json.dumps(body).encode())
                return
            if parsed.path.startswith("/data/"):
                fid = unquote(parsed.path[len("/data/") :])
                match = next((f for f in fixture if f["file_id"] == fid), None)
                if match is None:
                    self._send(404, b"not found", "text/plain")
                    return
                self._send(
                    200, match["content"], "text/tab-separated-values"
                )
                return
            self._send(404, b"not found", "text/plain")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_tcga(tmp_path: Path, base_url: str, params: dict, run_id: str = "t"):
    contract = discover(SKILLS_DIR).get("tcga_download")
    ws = TaskWorkspace.create(tmp_path / "workspaces", "p", run_id)
    result = run_skill(
        contract,
        inputs={},
        params={"base_url": base_url, **params},
        workspace=ws,
        timeout=60,
    )
    return result, ws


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


def test_contract_routing_and_rule_extraction():
    registry = discover(SKILLS_DIR)
    contract = registry.get("tcga_download")
    assert contract.params["project"].required is True
    assert contract.timeout_hint == 3600
    outputs = {o.artifact: o for o in contract.outputs}
    assert outputs["expression_files"].multiple is True
    assert outputs["download_manifest"].kind == "report"
    assert contract.handoff and contract.handoff[0].skill == "expression_import"
    assert contract.handoff[0].inputs["source"] == "expression_files"

    assert detect_skill("下载 TCGA-LUAD 的表达数据", registry) == "tcga_download"
    assert detect_skill("帮我下载TCGA-BRCA数据", registry) == "tcga_download"
    assert detect_skill("导入 TCGA-LUAD 表达矩阵", registry) == "expression_import"
    assert detect_skill("下载 GSE10072 的 GEO 数据", registry) == "geo_download"

    intent, skill = classify_intent(
        "能帮我下载 TCGA-LUAD 的表达数据吗？",
        registry=registry,
        pending=None,
        last_skill=None,
    )
    assert (intent, skill) == ("run_analysis", "tcga_download")
    intent, _ = classify_intent(
        "如何下载 TCGA-LUAD 的表达数据？",
        registry=registry,
        pending=None,
        last_skill=None,
    )
    assert intent == "question"

    def params_of(text: str) -> dict:
        _, params, _ = rule_extract_project(text, contract, [])
        return {p.key: p.value for p in params}

    p = params_of(
        "下载 TCGA-LUAD 的表达数据，用 STAR counts，只要肿瘤样本，"
        "最多 10 个文件，base_url=http://127.0.0.1:9000"
    )
    assert p["project"] == "TCGA-LUAD"
    assert p["workflow"] == "STAR - Counts"
    assert p["sample_types"] == "Primary Tumor"
    assert p["max_files"] == 10
    assert p["base_url"] == "http://127.0.0.1:9000"

    p = params_of("下载 tcga-brca 的 FPKM-UQ 数据，单文件上限 100")
    assert p["project"] == "TCGA-BRCA"
    assert p["workflow"] == "HTSeq - FPKM-UQ"
    assert p["max_file_mb"] == 100.0

    p = params_of("下载 TCGA-STAD 表达数据，sample_types=Solid Tissue Normal")
    assert p["sample_types"] == "Solid Tissue Normal"


def test_tcga_download_skill_and_expression_import(tmp_path):
    fixture = _fixture_files()
    with _serve_gdc(fixture) as base_url:
        result, ws = _run_tcga(
            tmp_path, base_url, {"project": "TCGA-TEST"}, run_id="all"
        )
        assert result.ok, result.stderr
        artifacts = {a.artifact for a in result.artifacts}
        assert "sample_metadata" in artifacts
        assert "download_manifest" in artifacts
        expr_artifacts = {
            a.artifact for a in result.artifacts if a.artifact.startswith("expression_files:")
        }
        assert len(expr_artifacts) == 6
        manifest = json.loads(
            (ws.outputs / "download_manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["project"] == "TCGA-TEST"
        assert manifest["project_name"] == "Test Adenocarcinoma"
        assert manifest["workflow"] == "STAR - Counts"
        assert manifest["total_files_reported"] == 6
        assert manifest["downloaded_count"] == 6
        assert manifest["warnings"] == []
        assert manifest["skipped"] == []
        assert manifest["downloaded_by_sample_type"] == {
            "Primary Tumor": 3,
            "Solid Tissue Normal": 3,
        }
        assert manifest["total_bytes"] == sum(
            len(item["content"]) for item in fixture if item["project"] == "TCGA-TEST"
            and item["workflow"] == "STAR - Counts"
        )
        downloaded_barcodes = {
            entry["sample_barcode"] for entry in manifest["files"]
        }
        assert downloaded_barcodes == set(TUMOR_BARCODES + NORMAL_BARCODES)
        for barcode in downloaded_barcodes:
            assert (ws.outputs / "expression_files" / f"{barcode}.tsv").is_file()

        import csv

        with (ws.outputs / "sample_metadata.csv").open() as fh:
            reader = csv.DictReader(fh)
            assert reader.fieldnames == [
                "file_id",
                "original_file_name",
                "sample_barcode",
                "patient_barcode",
                "sample_type",
                "sample_type_group",
                "path",
            ]
            metadata_rows = list(reader)
        assert len(metadata_rows) == 6
        assert {row["sample_type_group"] for row in metadata_rows} == {
            "Tumor", "Normal"
        }

        # The downloaded per-sample directory feeds expression_import directly.
        importer = discover(SKILLS_DIR).get("expression_import")
        ws2 = TaskWorkspace.create(tmp_path / "workspaces", "p", "import", run_id="i")
        imp = run_skill(
            importer,
            inputs={"source": ws.outputs / "expression_files"},
            params={"duplicate_gene_policy": "sum"},
            workspace=ws2,
            timeout=60,
        )
        assert imp.ok, imp.stderr
        summary = json.loads((ws2.outputs / "import_summary.json").read_text())
        assert summary["n_features"] == 60
        assert summary["n_samples"] == 6
        assert summary["group"]["source"] == "tcga_barcode"
        assert summary["group"]["groups"] == {"Normal": 3, "Tumor": 3}


def test_tcga_download_sample_type_limit_and_total_cap(tmp_path):
    fixture = _fixture_files()
    file_bytes = len(_gdc_star_content(True, 1))
    with _serve_gdc(fixture) as base_url:
        res, ws = _run_tcga(
            tmp_path,
            base_url,
            {"project": "TCGA-TEST", "sample_types": "Primary Tumor"},
            run_id="tumor_only",
        )
        assert res.ok, res.stderr
        manifest = json.loads((ws.outputs / "download_manifest.json").read_text())
        assert manifest["downloaded_count"] == 3
        assert manifest["matched_files"] == 3
        assert manifest["downloaded_by_sample_type"] == {"Primary Tumor": 3}

        res, ws = _run_tcga(
            tmp_path,
            base_url,
            {"project": "TCGA-TEST", "max_files": 2},
            run_id="max2",
        )
        assert res.ok, res.stderr
        manifest = json.loads((ws.outputs / "download_manifest.json").read_text())
        assert manifest["downloaded_count"] == 2
        assert any("max_files=2" in w for w in manifest["warnings"])

        res, ws = _run_tcga(
            tmp_path,
            base_url,
            {
                "project": "TCGA-TEST",
                "max_total_mb": (2 * file_bytes + 10) / (1024 ** 2),
            },
            run_id="totalcap",
        )
        assert res.ok, res.stderr
        manifest = json.loads((ws.outputs / "download_manifest.json").read_text())
        assert 1 <= manifest["downloaded_count"] < 6
        assert any("max_total_mb" in w for w in manifest["warnings"])
        assert any("max_total_mb" in str(item.get("reason", "")) for item in manifest["skipped"])


def test_tcga_download_service_handoff_to_import_and_de(tmp_path):
    fixture = _fixture_files()
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("tcga_flow", str(tmp_path))
    with _serve_gdc(fixture) as base_url:
        turn = send_message(
            project.id,
            content=f"下载 TCGA-TEST 的表达数据，base_url={base_url}",
            settings=settings,
        )
        assert turn.state == "awaiting_execution_approval", turn.assistant
        assert turn.skill == "tcga_download"
        assert turn.proposal["params"]["project"] == "TCGA-TEST"
        assert turn.proposal["params"]["base_url"] == base_url

        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.state == "completed", turn.assistant
        assert turn.execution_ok is True
        assert turn.execution["summary"]["downloaded_count"] == 6
        assert "下一步可以直接续接 expression_import" in turn.assistant

        # Handoff created a pending expression_import task with the directory.
        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.state == "completed", turn.assistant
        assert turn.skill == "expression_import"
        assert turn.execution_ok is True
        summary = turn.execution["summary"]
        assert summary["n_features"] == 60
        assert summary["n_samples"] == 6
        assert summary["group"]["groups"] == {"Normal": 3, "Tumor": 3}
        assert "下一步可以直接续接 differential_expression" in turn.assistant

        turn = send_message(
            project.id, content="比较 Tumor 和 Normal 做差异分析", settings=settings
        )
        assert turn.skill == "differential_expression"
        assert turn.state == "awaiting_execution_approval", turn.assistant
        assert turn.proposal["params"]["contrast"] == "Tumor_vs_Normal"

        turn = send_message(project.id, content="确认", settings=settings)
        assert turn.state == "completed", turn.assistant
        assert turn.execution_ok is True
        de_summary = turn.execution["summary"]
        assert de_summary["n_tested"] == 60
        assert de_summary["n_significant"] >= 2


def test_tcga_download_progress_and_resume_cache(tmp_path):
    fixture = _fixture_files()
    with _serve_gdc(fixture) as base_url:
        first, ws = _run_tcga(
            tmp_path, base_url, {"project": "TCGA-TEST", "workers": 3}, run_id="first"
        )
        assert first.ok, first.stderr
        assert "[tcga_download] 待下载 6 个样本文件" in first.stderr
        assert "[tcga_download] 下载进度 6/6 (100%)" in first.stderr
        manifest = json.loads((ws.outputs / "download_manifest.json").read_text())
        assert manifest["reused_count"] == 0
        assert manifest["params"]["workers"] == 3

        # A second run for the same project reuses valid cached files from the
        # previous run archive instead of downloading them again.
        second, ws2 = _run_tcga(
            tmp_path, base_url, {"project": "TCGA-TEST", "workers": 3}, run_id="second"
        )
        assert second.ok, second.stderr
        manifest2 = json.loads((ws2.outputs / "download_manifest.json").read_text())
        assert manifest2["downloaded_count"] == 6
        assert manifest2["reused_count"] == 6
        assert manifest2["total_bytes"] == manifest["total_bytes"]
        assert "复用缓存 6" in second.stderr
        for barcode in TUMOR_BARCODES + NORMAL_BARCODES:
            assert (ws2.outputs / "expression_files" / f"{barcode}.tsv").is_file()
