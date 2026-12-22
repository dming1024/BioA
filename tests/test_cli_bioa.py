import csv
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _write_fixtures(data_dir: Path) -> tuple[Path, Path]:
    data_dir.mkdir(parents=True, exist_ok=True)
    samples = [f"S{i}" for i in range(1, 9)]
    counts = data_dir / "counts.csv"
    with counts.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["gene", *samples])
        for i in range(1, 61):
            row = []
            for s in samples:
                v = 40 + (i * 13) % 40
                if s in {"S5", "S6", "S7", "S8"}:
                    if i == 1:
                        v *= 8
                    elif i == 2:
                        v = max(1, v // 6)
                row.append(int(v))
            w.writerow([f"g{i:02d}", *row])
    group = data_dir / "group.csv"
    with group.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["sample", "group"])
        for s in samples:
            w.writerow([s, "treated" if s in {"S5", "S6", "S7", "S8"} else "control"])
    return counts, group


def _env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "BIOA_ENV": "test",
            "BIOA_DATA_DIR": str(tmp_path / "bioa_data"),
            "BIOA_DATABASE_URL": f"sqlite:///{tmp_path}/bioa.db",
            "BIOA_ALLOWED_DATA_ROOTS": str(tmp_path),
            "BIOA_SKILLS_DIR": str(ROOT / "skills"),
            "BIOA_LLM_PROVIDER": "disabled",
            "BIOA_LLM_BASE_URL": "",
            "BIOA_LLM_MODEL": "",
            "BIOA_LLM_API_KEY": "",
        }
    )
    return env


def _run(tmp_path: Path, args: list[str], stdin: str | None = None, cwd: Path | None = None):
    return subprocess.run(
        [sys.executable, "-m", "bioa", *args],
        cwd=cwd or Path("/tmp"),
        env=_env(tmp_path),
        input=stdin,
        text=True,
        capture_output=True,
        timeout=180,
    )


def test_installed_console_script_exists():
    script = ROOT / ".venv" / "bin" / "BioA"
    assert script.is_file(), "uv pip install -e . should create the BioA console script"
    assert "bioa.cli" in script.read_text()


def test_one_shot_auto_project_propose_confirm_json(tmp_path):
    data_dir = tmp_path / "inputs"
    counts, group = _write_fixtures(data_dir)

    proposed = _run(
        tmp_path,
        [
            "--data-root",
            str(data_dir),
            "--no-llm",
            "-m",
            "比较 treated 和 control 做差异分析，用 edger",
            "--attach",
            f"counts={counts}",
            "--attach",
            f"group={group}",
            "--json",
        ],
    )
    assert proposed.returncode == 0, proposed.stderr
    payload = json.loads(proposed.stdout)
    assert payload["state"] == "awaiting_execution_approval"
    assert payload["proposal"]["skill"] == "differential_expression"
    assert payload["proposal"]["params"]["contrast"] == "treated_vs_control"

    confirmed = _run(tmp_path, ["--confirm", "--json"])
    assert confirmed.returncode == 0, confirmed.stderr
    result = json.loads(confirmed.stdout)
    assert result["state"] == "completed"
    assert result["execution"]["ok"] is True
    names = {a["artifact"] for a in result["artifacts"]}
    assert "de_result" in names
    assert all(Path(a["path"]).is_file() for a in result["artifacts"])


def test_positional_existing_directory_binds_data_root_and_lists_projects(tmp_path):
    # Non-TTY stdin -> classic mode with EOF, after binding the directory.
    data_dir = tmp_path / "inputs"
    _write_fixtures(data_dir)
    proc = _run(tmp_path, [str(data_dir)], stdin="")
    assert proc.returncode == 0, proc.stderr
    listed = _run(tmp_path, ["--list-projects"])
    assert listed.returncode == 0, listed.stderr
    assert "default" in listed.stdout
    with sqlite3.connect(tmp_path / "bioa.db") as con:
        row = con.execute("SELECT data_root FROM projects WHERE name='default'").fetchone()
    assert row is not None and row[0] == str(data_dir.resolve())


def test_classic_piped_commands_cancel(tmp_path):
    data_dir = tmp_path / "inputs"
    counts, group = _write_fixtures(data_dir)
    script = (
        f"/new demo {data_dir}\n"
        f"/attach counts={counts}\n"
        f"/attach group={group}\n"
        "比较 treated 和 control 做差异分析，用 edger\n"
        "/confirm\n"
        "/exit\n"
    )
    proc = _run(tmp_path, ["--classic"], stdin=script)
    assert proc.returncode == 0, proc.stderr
    assert "已创建并切换到项目" in proc.stdout
    assert "待确认分析方案" in proc.stdout
    assert "de_result" in proc.stdout
    assert "completed" in proc.stdout


def test_cli_unknown_project_use_and_doctor(tmp_path):
    doctor = _run(tmp_path, ["--doctor"])
    assert doctor.returncode == 0, doctor.stderr
    assert "技能库" in doctor.stdout
    assert "R 运行时" in doctor.stdout
    # Never print API keys in diagnostics.
    env_path = ROOT / ".env"
    if env_path.is_file():
        for line in env_path.read_text().splitlines():
            if line.startswith("BIOA_LLM_API_KEY=") and line.split("=", 1)[1]:
                assert line.split("=", 1)[1] not in doctor.stdout


def test_cli_project_reset_and_delete_commands(tmp_path):
    created = _run(tmp_path, ["--new", "junk"])
    assert created.returncode == 0, created.stderr
    assert "已创建项目" in created.stdout

    # Preview only (no --yes): project is kept.
    preview = _run(tmp_path, ["--reset-project", "junk"])
    assert preview.returncode == 0, preview.stderr
    assert "重置项目" in preview.stdout and "--yes" in preview.stdout
    listed = _run(tmp_path, ["--list-projects"])
    assert "junk" in listed.stdout

    reset = _run(tmp_path, ["--reset-project", "junk", "--yes"])
    assert reset.returncode == 0, reset.stderr
    assert "已重置项目" in reset.stdout
    listed = _run(tmp_path, ["--list-projects"])
    assert "junk" in listed.stdout

    delete_preview = _run(tmp_path, ["--delete-project", "junk"])
    assert delete_preview.returncode == 0, delete_preview.stderr
    assert "删除项目" in delete_preview.stdout and "--yes" in delete_preview.stdout
    assert "junk" in _run(tmp_path, ["--list-projects"]).stdout

    deleted = _run(tmp_path, ["--delete-project", "junk", "--yes"])
    assert deleted.returncode == 0, deleted.stderr
    assert "已删除项目" in deleted.stdout
    assert "junk" not in _run(tmp_path, ["--list-projects"]).stdout

    missing = _run(tmp_path, ["--delete-project", "junk", "--yes"])
    assert missing.returncode == 2
    assert "未找到项目" in missing.stderr

    # --yes/--purge-results require a cleanup flag.
    assert _run(tmp_path, ["--yes"]).returncode == 2
    assert _run(tmp_path, ["--purge-results"]).returncode == 2
