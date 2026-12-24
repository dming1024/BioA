"""Host-side execution runner for R skills.

The runner writes only *thin, deterministic I/O glue*: it resolves inputs and
parameters, copies inputs into the run workspace, and invokes the skill's
library entrypoint (e.g. ``run_de(inputs, params, output_dir)``). The core
statistical analysis lives in the skill library, never in generated code.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bioa.execution.r_runtime import reason_r_missing_message
from bioa.execution.workspace import TaskWorkspace, sha256_file
from bioa.skills.contract import (
    ArtifactInfo,
    SkillContract,
    SkillContractError,
    path_matches_input_spec,
    validate_outputs,
    validate_params,
)


class ExecutionError(RuntimeError):
    """Raised for execution-level failures (timeouts, missing interpreter)."""


@dataclass
class RunResult:
    skill: str
    exit_code: int
    stdout: str
    stderr: str
    params: dict[str, Any]
    inputs: dict[str, str]
    input_hashes: dict[str, str]
    artifacts: list[ArtifactInfo]
    workspace: Path
    script_path: Path
    duration_s: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _r_str(value: str) -> str:
    # JSON string literals are valid R string literals for our controlled paths.
    return json.dumps(value, ensure_ascii=False)


def _glue_source(contract: SkillContract) -> str:
    return (
        "# RDA executor glue (auto-generated, deterministic).\n"
        "# Core analysis is implemented in the skill library entrypoint below.\n"
        'workspace <- Sys.getenv("BIOA_WORKSPACE")\n'
        'skill_dir <- Sys.getenv("BIOA_SKILL_DIR")\n'
        'spec <- jsonlite::fromJSON(file.path(workspace, "scripts", "run_spec.json"),\n'
        "                           simplifyVector = FALSE)\n"
        'output_dir <- file.path(workspace, "outputs")\n'
        "dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)\n"
        f"shared_plot <- {_r_str(str(Path(__file__).resolve().parent / 'plot_style.R'))}\n"
        "if (file.exists(shared_plot)) source(shared_plot)\n"
        "bioa_seed <- suppressWarnings(as.integer(Sys.getenv('BIOA_RANDOM_SEED', '1')))\n"
        "if (is.finite(bioa_seed)) set.seed(bioa_seed)\n"
        f"source(file.path(skill_dir, {_r_str(contract.entrypoint.file)}))\n"
        f"fn <- get({_r_str(contract.entrypoint.call)})\n"
        "res <- fn(inputs = spec$inputs, params = spec$params, output_dir = output_dir)\n"
        "if (exists('bioa_finalize_outputs', mode = 'function')) {\n"
        "  bioa_finalize_outputs(output_dir, spec$params, res)\n"
        "}\n"
        f'cat("\\n[RDA] skill completed: " , {_r_str(contract.name)}, "\\n")\n'
    )


def _sha256_tree(root: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _resolve_inputs(
    contract: SkillContract,
    inputs: dict[str, Path],
    workspace: TaskWorkspace,
) -> tuple[dict[str, str], dict[str, str]]:
    unknown = set(inputs) - set(contract.inputs)
    if unknown:
        raise SkillContractError(f"unknown input(s): {sorted(unknown)}")
    missing = [key for key, spec in contract.inputs.items()
               if spec.required and key not in inputs]
    if missing:
        raise SkillContractError(f"missing required input(s): {missing}")

    resolved: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for key, src in inputs.items():
        src = Path(src)
        spec = contract.inputs[key]
        if not path_matches_input_spec(spec, src):
            expected = "directory" if spec.kind == "directory" else "file"
            raise SkillContractError(
                f"input {key!r} {expected} not found: {src}"
            )
        if src.is_dir():
            dest = workspace.inputs / key
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest)
            for copied in dest.rglob("*"):
                if copied.is_file():
                    try:
                        copied.chmod(0o444)
                    except OSError:
                        pass
            resolved[key] = dest.relative_to(workspace.root).as_posix()
            hashes[key] = _sha256_tree(dest)
            continue
        dest_name = f"{key}{src.suffix}"
        dest = workspace.inputs / dest_name
        shutil.copyfile(src, dest)
        try:
            dest.chmod(0o444)  # copied inputs are read-only for the skill
        except OSError:
            pass
        resolved[key] = (workspace.inputs / dest_name).relative_to(workspace.root).as_posix()
        hashes[key] = sha256_file(dest)
    return resolved, hashes


def run_skill(
    contract: SkillContract,
    *,
    inputs: dict[str, Path],
    params: dict[str, Any],
    workspace: TaskWorkspace,
    rscript: str | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: float = 600.0,
) -> RunResult:
    if contract.language != "r":
        raise SkillContractError(
            f"this runner executes R skills only; {contract.name!r} is {contract.language!r}"
        )

    rscript = rscript or "Rscript"
    resolved_params = validate_params(contract, params)
    # Universal (SkillExecutor/runner/direct API) safety guards:
    # 1) batch-corrected log-expression artifacts are forbidden as count/DE input.
    from bioa.execution.preflight import semantics_issues_for_inputs

    sem_issues = semantics_issues_for_inputs(contract, inputs)
    if sem_issues:
        raise SkillContractError(
            "pre-execution matrix semantics rejection: "
            + "; ".join(str(i.get("message") or i.get("code")) for i in sem_issues)
        )
    from bioa.validation.gene_set_qc import gene_set_preflight_issues

    gs_blockers, _gs_warnings = gene_set_preflight_issues(contract, inputs)
    if gs_blockers:
        raise SkillContractError(
            "pre-execution gene-set QC blocked: " + "; ".join(gs_blockers)
        )
    from bioa.execution.preflight import ranked_input_blockers

    ranked_blockers = ranked_input_blockers(contract, inputs)
    if ranked_blockers:
        raise SkillContractError(
            "pre-execution ranked-list QC blocked: " + "; ".join(ranked_blockers)
        )
    # 2) Design-aware DE validation (rank/estimability/replicate/longitudinal/technical).
    if contract.name == "differential_expression":
        from bioa.validation.design_qc import analyze_design_from_path

        group_key = "group" if "group" in contract.inputs else next(
            (k for k, spec in contract.inputs.items()
             if (spec.format or "").endswith(("sample_group_table", "sample_metadata"))),
            None,
        )
        group_path = inputs.get(group_key) if group_key else None
        if group_path is not None and Path(group_path).is_file():
            design_res = analyze_design_from_path(group_path, resolved_params)
            blockers = [
                i for i in design_res.get("issues") or []
                if i.get("severity") == "BLOCKER"
            ]
            if blockers:
                raise SkillContractError(
                    "pre-execution design QC blocked: "
                    + "; ".join(f"[{b.get('code')}] {b.get('message')}" for b in blockers)
                )
    resolved_inputs, input_hashes = _resolve_inputs(contract, inputs, workspace)

    workspace_root = workspace.root.resolve()
    scripts_dir = workspace.scripts.resolve()
    spec_path = scripts_dir / "run_spec.json"
    spec_path.write_text(
        json.dumps({"inputs": resolved_inputs, "params": resolved_params},
                   ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )

    script_path = scripts_dir / "run.R"
    script_path.write_text(_glue_source(contract), encoding="utf-8")

    env = {
        **_base_env(),
        **(extra_env or {}),
        "BIOA_WORKSPACE": str(workspace_root),
        "BIOA_SKILL_DIR": str(contract.dir.resolve()),
    }

    started = time.monotonic()
    from bioa.agent.progress import emit_progress

    emit_progress(
        "r",
        f"R 脚本计算中：{contract.name}",
        detail=f"Rscript · 超时上限 {timeout:.0f}s",
    )
    try:
        proc = subprocess.run(
            [rscript, str(script_path)],
            cwd=workspace_root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ExecutionError(
            f"R interpreter not found: {rscript}\n{reason_r_missing_message()}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        _write_log(workspace, contract, "", f"timed out after {timeout}s", None)
        raise ExecutionError(
            f"skill {contract.name!r} timed out after {timeout}s"
        ) from exc
    duration = time.monotonic() - started
    _write_log(workspace, contract, proc.stdout, proc.stderr, proc.returncode)
    emit_progress(
        "r",
        f"R 脚本完成：{contract.name}",
        detail=f"退出码 {proc.returncode} · 耗时 {duration:.1f}s",
    )

    artifacts: list[ArtifactInfo] = []
    if proc.returncode == 0:
        artifacts = validate_outputs(contract, workspace.root)

    return RunResult(
        skill=contract.name,
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        params=resolved_params,
        inputs=resolved_inputs,
        input_hashes=input_hashes,
        artifacts=artifacts,
        workspace=workspace_root,
        script_path=script_path,
        duration_s=duration,
    )


def _base_env() -> dict[str, str]:
    import os
    from pathlib import Path as _Path

    env = dict(os.environ)
    env.setdefault("BIOA_RANDOM_SEED", "1")
    # Deterministic, warning-free locale for reproducible R output.  Keep
    # LC_CTYPE UTF-8 when available so R can read/write UTF-8 data (e.g.
    # Chinese sample group names); numeric/time/collation stay C for
    # deterministic output.
    has_c_utf8 = (
        _Path("/usr/lib/locale/C.utf8").exists()
        or _Path("/usr/lib/locale/C.UTF-8").exists()
    )
    utf8_locale = "C.UTF-8" if has_c_utf8 else "C"
    env.pop("LC_ALL", None)
    env["LANG"] = utf8_locale
    env["LC_CTYPE"] = utf8_locale
    env["LC_NUMERIC"] = "C"
    env["LC_TIME"] = "C"
    env["LC_COLLATE"] = "C"
    return env


def _write_log(
    workspace: TaskWorkspace,
    contract: SkillContract,
    stdout: str,
    stderr: str,
    exit_code: int | None,
) -> None:
    lines = [
        f"# skill: {contract.name} {contract.version}",
        f"# entrypoint: {contract.entrypoint.file}:{contract.entrypoint.call}",
        f"# exit_code: {exit_code}",
        "## stdout",
        stdout.rstrip("\n"),
        "## stderr",
        stderr.rstrip("\n"),
        "",
    ]
    (workspace.logs / "run.log").write_text("\n".join(lines), encoding="utf-8")
