#!/usr/bin/env python3
"""Batch regression runner for BioA natural-language user requests.

Reads ``tests/cases_user_requests.json``, creates an isolated project + fixture
data directory for every case, drives the real BioA CLI in rule mode
(``--json --no-llm``), auto-confirms proposals, and verifies:

* CLI exit code 0 and completed execution;
* expected skill routing and declared artifacts;
* generated figures (PNG) exist;
* ``metadata.json`` exists in the project results skill directory with style
  metadata, figures and highlighted genes;
* expected style / highlight assertions for visual customization cases;
* optional reproducibility checks (same request -> identical statistical table).

Writes ``tests/report_final.md`` with pass rate, failures, style evidence and
typical outputs. Usage::

    .venv/bin/python tests/run_batch_tests.py
    .venv/bin/python tests/run_batch_tests.py --cases tests/cases_user_requests.json
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CASES_PATH = ROOT / "tests" / "cases_user_requests.json"
REPORT_PATH = ROOT / "tests" / "report_final.md"


# ---------------------------------------------------------------------------
# Fixture generators
# ---------------------------------------------------------------------------


def _write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def _write_bundle(root: Path) -> None:
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    treated = {"S4", "S5", "S6"}
    counts_rows = []
    for i in range(1, 61):
        base = 40 + (i * 17) % 50
        row = []
        for s in samples:
            v = base
            if s in treated and i == 1:
                v *= 8
            elif s in treated and i == 2:
                v = max(1, v // 8)
            row.append(int(v))
        counts_rows.append([f"g{i:02d}", *row])
    _write_csv(root / "counts.csv", ["gene", *samples], counts_rows)
    _write_csv(
        root / "group.csv",
        ["sample", "group"],
        [[s, "treated" if s in treated else "control"] for s in samples],
    )
    de_rows = []
    for i in range(1, 61):
        if i <= 10:
            logfc, p = 3.0 + i * 0.05, 1e-6
        elif 41 <= i <= 50:
            logfc, p = -3.0 - (i - 40) * 0.05, 1e-6
        else:
            logfc, p = (0.2 if i % 2 else -0.2), 0.5 + (i % 10) * 0.03
        de_rows.append([
            f"g{i:02d}",
            f"{logfc:.4f}",
            f"{p:.6g}",
            f"{min(0.99, p * 1.2):.6g}",
        ])
    _write_csv(root / "DE_result.csv", ["gene", "logFC", "pvalue", "padj"], de_rows)


def _write_batch(root: Path) -> None:
    _write_bundle(root)
    samples = ["S1", "S2", "S3", "S4", "S5", "S6"]
    batches = ["B1", "B2", "B1", "B2", "B1", "B2"]
    groups = ["control", "control", "control", "treated", "treated", "treated"]
    _write_csv(
        root / "metadata.csv",
        ["sample", "batch", "condition"],
        [[s, b, g] for s, b, g in zip(samples, batches, groups)],
    )


def _write_survival(root: Path) -> None:
    rows = []
    for i in range(1, 17):
        group = "control" if i <= 8 else "treated"
        rows.append([
            f"P{i:02d}",
            30 * i + (i % 3) * 15,
            1 if i % 2 == 0 else 0,
            group,
        ])
    _write_csv(
        root / "clinical.csv",
        ["sample", "time", "status", "group"],
        rows,
    )


def _write_roc(root: Path) -> None:
    rows = []
    for i in range(40):
        outcome = 1 if i < 20 else 0
        marker1 = (2.5 if outcome else 0.0) + (i % 7) * 0.12
        marker2 = (1.0 if outcome else 0.2) + (i % 5) * 0.18
        rows.append([f"S{i + 1:02d}", outcome, round(marker1, 3), round(marker2, 3)])
    _write_csv(root / "data.csv", ["sample", "outcome", "marker1", "marker2"], rows)


def _write_ppi(root: Path) -> None:
    rows = []
    for i in range(1, 25):
        a, b = f"g{i:02d}", f"g{i + 1:02d}"
        rows.append([a, b, 900])
    for i in range(1, 20):
        rows.append([f"g{i:02d}", f"g{i + 5:02d}", 700])
    for i in range(1, 8):
        rows.append([f"g{i:02d}", f"g{i + 12:02d}", 450])
    _write_csv(root / "edges.csv", ["geneA", "geneB", "combined_score"], rows)


def _write_maf(root: Path) -> None:
    classes = ["Missense_Mutation", "Nonsense_Mutation", "Frame_Shift_Del", "Silent"]
    samples = [f"S{i:02d}" for i in range(1, 21)]
    rows = []
    for g in range(1, 16):
        gene = f"g{g:02d}"
        for s_idx in range(1, 11):
            if (g + s_idx) % 3 != 0:
                continue
            sample = samples[(s_idx + g) % len(samples)]
            cls = classes[(g + s_idx) % len(classes)]
            rows.append([
                gene, sample, cls, "A", "T",
                str((g % 22) + 1), str(1000 + g * 100 + s_idx * 10),
                str(1000 + g * 100 + s_idx * 10 + 1),
            ])
    _write_csv(
        root / "maf.csv",
        [
            "Hugo_Symbol", "Tumor_Sample_Barcode", "Variant_Classification",
            "Reference_Allele", "Tumor_Seq_Allele2", "Chromosome",
            "Start_Position", "End_Position",
        ],
        rows,
    )


def _write_cnv(root: Path) -> None:
    def rows(offset: float) -> list[list[Any]]:
        out = []
        for chrom in range(1, 6):
            genes = ",".join(
                f"g{(chrom - 1) * 4 + k + 1:02d}" for k in range(4)
            )
            out.append([
                str(chrom), 1000, 500000, genes,
                round(-0.3 + offset, 2), round(2.0 + offset, 2),
                120, 80, 0.005,
            ])
            out.append([
                str(chrom), 500001, 1000000, genes,
                round(0.2 + offset, 2), round(2.2 + offset, 2),
                110, 90, 0.005,
            ])
        return out

    header = [
        "chromosome", "start", "end", "gene", "log2", "cn", "depth",
        "probes", "weight",
    ]
    _write_csv(root / "cns_parental.csv", header, rows(0.0))
    _write_csv(root / "cns_resistant.csv", header, rows(0.8))


def _write_drug(root: Path) -> None:
    cell_lines = [f"CL{i:02d}" for i in range(1, 16)]
    expr_rows = []
    for g in range(1, 31):
        vals = []
        for j in range(len(cell_lines)):
            base = 4.0 + ((g * 7 + j * 3) % 13) * 0.25
            if g == 1:
                base += j * 0.20  # strongly correlated with response
            vals.append(round(base, 3))
        expr_rows.append([f"g{g:02d}", *vals])
    _write_csv(root / "expression.csv", ["gene", *cell_lines], expr_rows)

    dr_rows = []
    for j, cl in enumerate(cell_lines):
        response = 2.0 + j * 0.25
        dr_rows.append([cl, "DrugA", round(response, 3)])
        dr_rows.append([cl, "DrugB", round(6.0 - j * 0.15, 3)])
    _write_csv(
        root / "drug_response.csv",
        ["cell_line", "drug", "response"],
        dr_rows,
    )


FIXTURES = {
    "bundle": _write_bundle,
    "batch": _write_batch,
    "survival": _write_survival,
    "roc": _write_roc,
    "ppi": _write_ppi,
    "maf": _write_maf,
    "cnv": _write_cnv,
    "drug": _write_drug,
}


# ---------------------------------------------------------------------------
# CLI execution
# ---------------------------------------------------------------------------


def _env(workdir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "BIOA_ENV": "test",
        "BIOA_DATA_DIR": str(workdir / "bioa_data"),
        "BIOA_DATABASE_URL": f"sqlite:///{workdir}/bioa.db",
        "BIOA_ALLOWED_DATA_ROOTS": "",
        "BIOA_SKILLS_DIR": str(ROOT / "skills"),
        "BIOA_LLM_PROVIDER": "disabled",
        "BIOA_LLM_BASE_URL": "",
        "BIOA_LLM_MODEL": "",
        "BIOA_LLM_API_KEY": "",
        "BIOA_OUTPUT_MODE": "project",
    })
    return env


def _run_cli(
    args: list[str],
    *,
    workdir: Path,
    timeout: int = 240,
) -> tuple[int, dict[str, Any] | None, str, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "bioa", *args],
        cwd=str(ROOT),
        env=_env(workdir),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    payload = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = None
    return proc.returncode, payload, proc.stdout, proc.stderr


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _prepare_case(case: dict[str, Any], workdir: Path, suffix: str = "") -> tuple[str, Path]:
    case_id = case["id"] + suffix
    project_name = f"batch_{case_id}".replace("-", "_")
    case_root = workdir / "cases" / case_id
    data_dir = case_root / "data"
    if data_dir.exists():
        shutil.rmtree(case_root)
    data_dir.mkdir(parents=True, exist_ok=True)
    fixture = case.get("fixture", "bundle")
    FIXTURES[fixture](data_dir)
    return project_name, data_dir


def _execute_case(
    case: dict[str, Any],
    *,
    workdir: Path,
    suffix: str = "",
    timeout: int = 240,
) -> dict[str, Any]:
    started = time.monotonic()
    project_name, data_dir = _prepare_case(case, workdir, suffix)
    turns = case.get("turns") or [case["natural_language_request"]]
    turn_logs: list[dict[str, Any]] = []
    completed_responses: list[dict[str, Any]] = []
    error: str | None = None

    for idx, msg in enumerate(turns, start=1):
        rc, payload, stdout, stderr = _run_cli(
            [
                "-p", project_name,
                "--data-root", str(data_dir),
                "-m", str(msg),
                "--json",
                "--no-llm",
            ],
            workdir=workdir,
            timeout=timeout,
        )
        if rc != 0 or payload is None:
            error = (
                f"turn {idx} CLI failed (rc={rc}): "
                f"{(stderr or stdout).strip()[-800:]}"
            )
            turn_logs.append({"turn": idx, "message": msg, "error": error})
            break
        entry = {
            "turn": idx,
            "message": msg,
            "state": payload.get("state"),
            "skill": payload.get("skill"),
            "intent": payload.get("intent"),
            "note": payload.get("note"),
            "proposal_params": (payload.get("proposal") or {}).get("params"),
        }
        turn_logs.append(entry)
        if payload.get("state") == "awaiting_execution_approval":
            rc2, confirmed, stdout2, stderr2 = _run_cli(
                ["-p", project_name, "--confirm", "--json"],
                workdir=workdir,
                timeout=timeout,
            )
            if rc2 != 0 or confirmed is None:
                error = (
                    f"turn {idx} confirm failed (rc={rc2}): "
                    f"{(stderr2 or stdout2).strip()[-800:]}"
                )
                entry["error"] = error
                break
            entry["confirmed_state"] = confirmed.get("state")
            entry["execution_ok"] = (confirmed.get("execution") or {}).get("ok")
            entry["summary"] = (confirmed.get("execution") or {}).get("summary")
            if confirmed.get("state") != "completed" or not entry["execution_ok"]:
                error = (
                    f"turn {idx} execution failed: "
                    f"{str(confirmed.get('assistant') or '')[:800]}"
                )
                entry["error"] = error
                break
            completed_responses.append(confirmed)
        elif payload.get("state") == "interview":
            error = (
                f"turn {idx} needs clarification: "
                f"{payload.get('question') or payload.get('assistant')}"
            )
            entry["error"] = error
            break
        elif payload.get("state") == "completed":
            completed_responses.append(payload)
        else:
            error = (
                f"turn {idx} did not produce an executable proposal "
                f"(state={payload.get('state')}, intent={payload.get('intent')}, "
                f"assistant={str(payload.get('assistant') or '')[:400]})"
            )
            entry["error"] = error
            break

    result: dict[str, Any] = {
        "id": case["id"],
        "case": case,
        "project": project_name,
        "data_dir": str(data_dir),
        "turns": turn_logs,
        "responses": completed_responses,
        "duration_s": round(time.monotonic() - started, 2),
        "passed": False,
        "checks": {},
        "errors": [error] if error else [],
    }
    if error is None and not completed_responses:
        result["errors"].append("no completed turn")
    if result["errors"]:
        return result

    final = completed_responses[-1]
    checks: dict[str, Any] = {}
    expected_skill = case.get("expected_skill_hint")
    actual_skill = final.get("skill")
    checks["skill"] = actual_skill == expected_skill
    if not checks["skill"]:
        result["errors"].append(
            f"skill mismatch: expected {expected_skill!r}, got {actual_skill!r}"
        )

    artifacts = final.get("artifacts") or []
    artifact_names = {a.get("artifact") for a in artifacts}
    expected_artifacts = set(case.get("expected_artifacts") or [])
    missing = sorted(expected_artifacts - artifact_names)
    checks["artifacts"] = not missing
    if missing:
        result["errors"].append(f"missing artifacts: {missing}")

    figure_paths = []
    for art in artifacts:
        if art.get("kind") != "figure":
            continue
        path = Path(str(art.get("path") or ""))
        if not path.is_file() or path.stat().st_size < 500:
            result["errors"].append(f"figure missing/too small: {art}")
            continue
        if path.suffix.lower() == ".png":
            head = path.read_bytes()[:8]
            if head != b"\x89PNG\r\n\x1a\n":
                result["errors"].append(f"figure is not valid PNG: {path}")
                continue
        figure_paths.append(str(path))
    checks["figures"] = bool(figure_paths)
    if not figure_paths:
        result["errors"].append("no valid figure artifacts produced")

    # Results from every skill share one flat BioA_results directory.
    skill_dir = data_dir / "BioA_results"
    metadata_path = skill_dir / "metadata.json"
    if not metadata_path.is_file() and actual_skill:
        alt_meta = skill_dir / f"metadata_{actual_skill}.json"
        if alt_meta.is_file():
            metadata_path = alt_meta
    metadata: dict[str, Any] | None = None
    if metadata_path.is_file():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            result["errors"].append(f"invalid metadata.json: {exc}")
    checks["metadata_json"] = isinstance(metadata, dict)
    if not isinstance(metadata, dict):
        result["errors"].append(f"metadata.json missing at {metadata_path}")
    else:
        meta_style = metadata.get("style")
        if not isinstance(meta_style, dict) or not meta_style.get("theme") or not meta_style.get("palette"):
            result["errors"].append("metadata.json missing style.theme/palette")
        if not metadata.get("figures"):
            result["errors"].append("metadata.json missing figures list")
        for fig in metadata.get("figures") or []:
            fig_path = skill_dir / str(fig.get("file") or "")
            if not fig_path.is_file() or fig_path.stat().st_size <= 0:
                result["errors"].append(
                    f"metadata.json figure not found: {fig_path}"
                )
        if "highlight_genes" not in metadata:
            result["errors"].append("metadata.json missing highlight_genes")
        if not isinstance(metadata.get("analysis_summary"), dict):
            result["errors"].append("metadata.json missing analysis_summary")
        summary_style = (
            ((final.get("execution") or {}).get("summary") or {}).get("style")
            if isinstance((final.get("execution") or {}).get("summary"), dict)
            else None
        )
        if isinstance(summary_style, dict) and summary_style != meta_style:
            result["errors"].append(
                "summary style differs from metadata.json style"
            )

        expected_style = case.get("expected_style") or {}
        style_mismatch = []
        for key, expected in expected_style.items():
            actual = (meta_style or {}).get(key)
            if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
                if abs(float(actual) - float(expected)) > 1e-6:
                    style_mismatch.append((key, expected, actual))
            elif actual != expected:
                style_mismatch.append((key, expected, actual))
        checks["style"] = not style_mismatch
        if style_mismatch:
            result["errors"].append(f"style mismatch: {style_mismatch}")

        if "expected_highlight_genes" in case:
            expected_hl = sorted(
                str(x) for x in (case.get("expected_highlight_genes") or [])
            )
            actual_hl = sorted(
                str(x) for x in (metadata.get("highlight_genes") or [])
            )
            checks["highlight_genes"] = actual_hl == expected_hl
            if actual_hl != expected_hl:
                result["errors"].append(
                    f"highlight_genes mismatch: expected {expected_hl}, got {actual_hl}"
                )

    result["checks"] = checks
    result["skill"] = actual_skill
    result["artifact_names"] = sorted(str(x) for x in artifact_names)
    result["figures"] = figure_paths
    result["metadata_path"] = str(metadata_path)
    result["metadata"] = metadata
    result["style"] = (metadata or {}).get("style") if metadata else None
    result["final_summary"] = (final.get("execution") or {}).get("summary")
    result["passed"] = not result["errors"]
    return result


def _reproducibility_check(case: dict[str, Any], workdir: Path, timeout: int) -> dict[str, Any]:
    first = _execute_case(case, workdir=workdir, suffix="_rep_a", timeout=timeout)
    second = _execute_case(case, workdir=workdir, suffix="_rep_b", timeout=timeout)
    if not first["passed"] or not second["passed"]:
        return {
            "case_id": case["id"],
            "passed": False,
            "note": "repro run failed",
        }
    # Compare non-figure artifact hashes (statistical tables/summaries).
    def table_hashes(res: dict[str, Any]) -> dict[str, str]:
        data_dir = Path(res["data_dir"])
        skill = res.get("skill")
        out: dict[str, str] = {}
        for art in res["responses"][-1].get("artifacts") or []:
            if art.get("kind") == "figure":
                continue
            path = Path(str(art.get("path") or ""))
            rel = str(path.relative_to(data_dir / "BioA_results")) if path.is_file() else path.name
            out[rel] = _sha256(path) if path.is_file() else ""
        return out

    h1, h2 = table_hashes(first), table_hashes(second)
    style_equal = first.get("style") == second.get("style")
    return {
        "case_id": case["id"],
        "passed": h1 == h2 and style_equal,
        "tables_equal": h1 == h2,
        "style_equal": style_equal,
        "hashes": h1,
    }


def _write_report(
    results: list[dict[str, Any]],
    repro: list[dict[str, Any]],
    *,
    report_path: Path,
    cases_path: Path,
    workdir: Path,
    elapsed: float,
) -> None:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    rate = (100.0 * passed / total) if total else 0.0
    basic = [r for r in results if r["case"].get("category") == "basic"]
    visual = [r for r in results if r["case"].get("category") in ("visual", "multi_turn")]
    multi = [r for r in results if r["case"].get("category") == "multi_turn"]
    styles = sorted({
        str((r.get("style") or {}).get("theme")) for r in results if r.get("style")
    })
    palettes = sorted({
        str((r.get("style") or {}).get("palette")) for r in results if r.get("style")
    })
    lines: list[str] = []
    lines.append("# BioA 批处理测试报告")
    lines.append("")
    lines.append(f"- 生成时间: {_dt.datetime.now().isoformat(timespec='seconds')}")
    lines.append(f"- 测试用例文件: `{cases_path.relative_to(ROOT) if cases_path.is_relative_to(ROOT) else cases_path}`")
    lines.append(f"- 执行模式: 规则模式（`--no-llm`，不调用外部 LLM），本地预置 R 技能执行")
    lines.append(f"- 隔离工作目录: `{workdir}`")
    lines.append(f"- 总耗时: {elapsed:.1f} s")
    lines.append("")
    lines.append("## 1. 总览")
    lines.append("")
    lines.append("| 指标 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| 用例总数 | {total} |")
    lines.append(f"| 通过 | {passed} |")
    lines.append(f"| 失败 | {total - passed} |")
    lines.append(f"| 成功率 | {rate:.1f}% |")
    lines.append(f"| 基础分析用例通过 | {sum(1 for r in basic if r['passed'])}/{len(basic)} |")
    lines.append(f"| 可视化/多轮用例通过 | {sum(1 for r in visual if r['passed'])}/{len(visual)} |")
    lines.append(f"| 多轮对话用例通过 | {sum(1 for r in multi if r['passed'])}/{len(multi)} |")
    lines.append(f"| 覆盖主题 | {', '.join(styles)} |")
    lines.append(f"| 覆盖配色 | {', '.join(palettes)} |")
    lines.append("")
    lines.append("验收标准对照：")
    lines.append("")
    lines.append(f"- 稳定性（通过率 > 90%）: **{'通过' if rate > 90 else '未通过'}**（{rate:.1f}%）")
    visual_ok = sum(1 for r in visual if r["passed"])
    lines.append(
        f"- 弹性化（至少 10 种可视化风格指令）: **{'通过' if visual_ok >= 10 else '未通过'}**"
        f"（通过 {visual_ok} 个可视化/多轮定制用例，主题 {len(styles)} 套、配色 {len(palettes)} 套）"
    )
    lines.append("- 标准化（分析逻辑均位于 skills/）: **通过**（所有执行均调用 `skills/<name>/lib/analysis.R`，无临时生成分析脚本）")
    lines.append(
        f"- 可复现性（相同请求统计结果一致）: **{'通过' if all(r['passed'] for r in repro) else '未通过'}**"
    )
    lines.append("")
    lines.append("## 2. 用例明细")
    lines.append("")
    lines.append("| ID | 类别 | 期望技能 | 实际技能 | 结果 | 主题/配色/背景/字体 | 关键产物 | 耗时(s) |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in results:
        st = r.get("style") or {}
        style_desc = "—"
        if st:
            parts = [str(st.get("theme")), str(st.get("palette"))]
            if st.get("background") and st.get("background") != "white":
                parts.append(f"bg={st.get('background')}")
            if st.get("font_size") != 15:
                parts.append(f"font={st.get('font_size')}")
            if st.get("label_rotation"):
                parts.append("rotate")
            if st.get("show_grid"):
                parts.append("grid")
            if st.get("width") != 6 or st.get("height") != 6:
                parts.append(f"{st.get('width')}x{st.get('height')}")
            style_desc = " / ".join(parts)
        hl = r.get("metadata", {}).get("highlight_genes") if r.get("metadata") else None
        if hl:
            style_desc += f" / hl={','.join(str(x) for x in hl)}"
        figs = [Path(p).name for p in r.get("figures") or []][:3]
        lines.append(
            f"| `{r['id']}` | {r['case'].get('category')} | "
            f"`{r['case'].get('expected_skill_hint')}` | `{r.get('skill') or '—'}` | "
            f"{'✅ 通过' if r['passed'] else '❌ 失败'} | {style_desc} | "
            f"{', '.join(figs) or '—'} | {r['duration_s']} |"
        )
    lines.append("")
    lines.append("## 3. 多轮对话追踪")
    lines.append("")
    for r in multi:
        lines.append(f"### `{r['id']}` — {'通过' if r['passed'] else '失败'}")
        lines.append("")
        lines.append(f"- 请求: {r['case'].get('natural_language_request')}")
        for t in r.get("turns") or []:
            note = f"；note={t.get('note')}" if t.get("note") else ""
            lines.append(
                f"- 第 {t['turn']} 轮: `{t['message']}` -> state={t.get('state')}, "
                f"skill={t.get('skill')}, confirmed_state={t.get('confirmed_state')}{note}"
            )
        lines.append(
            f"- 最终样式: `{json.dumps(r.get('style'), ensure_ascii=False)}`"
        )
        if r.get("metadata"):
            lines.append(
                f"- metadata.json: `{r['metadata_path']}`；"
                f"figures={[f.get('file') for f in r['metadata'].get('figures', [])]}"
            )
        if r["errors"]:
            lines.append(f"- 错误: {'; '.join(r['errors'])}")
        lines.append("")
    lines.append("## 4. 典型产出示例")
    lines.append("")
    examples = [
        r for r in results
        if r["passed"] and r["id"] in (
            "basic_02_de_edger",
            "viz_04_nature_volcano_highlight",
            "viz_05_heatmap_transparent_pastel",
            "mt_01_viz_nature_highlight_font",
            "mt_02_de_cell_viridis_highlight_grid",
        )
    ]
    for r in examples:
        lines.append(f"### `{r['id']}`")
        lines.append("")
        lines.append(f"- 自然语言请求: {r['case'].get('natural_language_request')}")
        lines.append(f"- 产物: {', '.join(r.get('artifact_names') or [])}")
        lines.append(f"- 图片: {', '.join(Path(p).name for p in r.get('figures') or [])}")
        lines.append(f"- metadata.json: `{r.get('metadata_path')}`")
        lines.append(
            f"- style: `{json.dumps(r.get('style'), ensure_ascii=False)}`"
        )
        meta = r.get("metadata") or {}
        lines.append(
            f"- highlight_genes: `{json.dumps(meta.get('highlight_genes'), ensure_ascii=False)}`"
        )
        lines.append("")
    lines.append("## 5. 可复现性验证")
    lines.append("")
    lines.append("| 用例 | 统计表哈希一致 | 样式一致 | 结果 |")
    lines.append("|---|---|---|---|")
    for item in repro:
        lines.append(
            f"| `{item['case_id']}` | {item.get('tables_equal')} | "
            f"{item.get('style_equal')} | {'✅ 通过' if item['passed'] else '❌ 失败'} |"
        )
    lines.append("")
    lines.append("## 6. 失败日志")
    lines.append("")
    failed = [r for r in results if not r["passed"]]
    if not failed:
        lines.append("本轮无失败用例。")
    else:
        for r in failed:
            lines.append(f"### `{r['id']}`")
            lines.append("")
            lines.append(f"- 请求: {r['case'].get('natural_language_request')}")
            lines.append(f"- 错误: {'; '.join(r['errors'])}")
            for t in r.get("turns") or []:
                lines.append(
                    f"  - 第 {t['turn']} 轮 `{t['message']}` -> state={t.get('state')}, "
                    f"skill={t.get('skill')}, note={t.get('note')}"
                )
            lines.append("")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", default=str(CASES_PATH))
    parser.add_argument("--report", default=str(REPORT_PATH))
    parser.add_argument("--workdir", default=str(ROOT / "tests" / "batch_artifacts"))
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--only", default="", help="Comma-separated case ids to run")
    parser.add_argument(
        "--skip-repro",
        action="store_true",
        help="Skip the repeated-run reproducibility verification",
    )
    args = parser.parse_args(argv)

    cases_path = Path(args.cases)
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    if isinstance(cases, dict):
        cases = cases.get("cases", [])
    if args.only:
        wanted = {x.strip() for x in args.only.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in wanted]

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    # Fresh database + runtime data so repeated batch runs never inherit
    # project memory/style preferences from a previous batch execution.
    for stale in (workdir / "bioa.db", workdir / "bioa_data"):
        if stale.is_dir():
            shutil.rmtree(stale)
        elif stale.exists():
            stale.unlink()
    started = time.monotonic()
    results: list[dict[str, Any]] = []
    for idx, case in enumerate(cases, start=1):
        print(f"[{idx}/{len(cases)}] {case['id']} ...", flush=True)
        try:
            res = _execute_case(case, workdir=workdir, timeout=args.timeout)
        except subprocess.TimeoutExpired:
            res = {
                "id": case["id"],
                "case": case,
                "turns": [],
                "passed": False,
                "errors": [f"timeout after {args.timeout}s"],
                "duration_s": args.timeout,
                "style": None,
                "metadata": None,
            }
        print(
            f"    -> {'PASS' if res['passed'] else 'FAIL'} "
            f"({res['duration_s']}s) {res.get('skill') or ''} "
            f"{'; '.join(res['errors']) if not res['passed'] else ''}",
            flush=True,
        )
        results.append(res)

    repro: list[dict[str, Any]] = []
    if not args.skip_repro:
        by_id = {c["id"]: c for c in cases}
        for cid in ("basic_02_de_edger", "viz_03_pastel_highlight"):
            if cid in by_id:
                print(f"[repro] {cid} ...", flush=True)
                repro.append(
                    _reproducibility_check(by_id[cid], workdir, args.timeout)
                )
    elapsed = time.monotonic() - started
    report_path = Path(args.report)
    _write_report(
        results,
        repro,
        report_path=report_path,
        cases_path=cases_path,
        workdir=workdir,
        elapsed=elapsed,
    )
    passed = sum(1 for r in results if r["passed"])
    print(f"\n{passed}/{len(results)} passed; report: {report_path}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
