import re
from pathlib import Path

import pytest

from bioa.agent.llm import ToolCall, ToolResponse
from bioa.agent.planner import plan_with_llm
from bioa.agent.rules import rule_project_extraction
from bioa.core.config import Settings
from bioa.execution import r_packages as rp
from bioa.services import create_project, history, init_runtime, send_message
from bioa.skills.registry import discover

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


class ScriptedProvider:
    def __init__(self, tool_responses):
        self.tool_responses = list(tool_responses)
        self.requests = []

    def complete_with_tools(self, system, user, tools, tool_choice="auto"):
        self.requests.append({"system": system, "user": user, "tools": tools})
        return self.tool_responses.pop(0)

    def complete_json(self, system, user):
        raise AssertionError("JSON planner should not be called")


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=str(tmp_path / "bioa_data"),
        database_url=f"sqlite:///{tmp_path}/bioa.db",
        skills_dir=str(SKILLS_DIR),
        allowed_data_roots=str(tmp_path),
        llm_provider="disabled",
        llm_base_url="",
        llm_model="",
        llm_api_key="",
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("帮我安装 R 包 pROC", ["pROC"]),
        ("安装pROC和ggplot2", ["pROC", "ggplot2"]),
        ("请安装 Bioconductor 包 WGCNA、limma", ["WGCNA", "limma"]),
        ("install R package pROC for ROC analysis", ["pROC"]),
        ("install.packages(c('pROC','ggplot2'))", ["pROC", "ggplot2"]),
        ("BiocManager::install('org.Hs.eg.db')", ["org.Hs.eg.db"]),
        ("安装R包pROC用于ROC分析", ["pROC"]),
        ("把 pROC 装上", ["pROC"]),
        ("缺少 WGCNA 包帮我装上", ["WGCNA"]),
        ("安装 R 包", []),
        ("今天天气怎么样", None),
        ("安装 python 包 pandas", None),
        ("比较 treated 和 control 做差异分析", None),
    ],
)
def test_detect_r_package_request(text, expected):
    assert rp.detect_r_package_request(text) == expected


def test_normalize_package_names_from_tool_argument():
    assert rp.normalize_package_names("pROC, ggplot2 and limma") == [
        "pROC",
        "ggplot2",
        "limma",
    ]
    assert rp.normalize_package_names(["pROC", "github:owner/repo"]) == [
        "pROC",
        "owner/repo",
    ]


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("Error in library(pROC) : there is no package called ‘pROC’", ["pROC"]),
        ("Error: package 'limma' is not installed", ["limma"]),
        ("Error: edgeR package is required", ["edgeR"]),
        ("缺少 R 包 ggplot2。", ["ggplot2"]),
        ('Error in requireNamespace("WGCNA", quietly = TRUE)', ["WGCNA"]),
        ("file not found: /tmp/x.csv", []),
    ],
)
def test_extract_missing_r_packages(output, expected):
    assert rp.extract_missing_r_packages(output) == expected


def _fake_runtime(monkeypatch, *, installed=None, cran_result=None, bioc_result=None):
    """Monkeypatch _run_r with a stateful fake R session."""
    state = set(installed or [])
    calls = []

    def fake_run_r(rscript, expr, *, timeout):
        pkg_names = re.findall(r'"([A-Za-z][A-Za-z0-9._]*)"', expr)
        if "requireNamespace(p, quietly = TRUE)" in expr:
            lines = []
            for name in pkg_names[:1] if len(pkg_names) == 1 else pkg_names:
                pass
            match = re.search(r"pkgs <- c\(([^)]*)\)", expr)
            pkgs = re.findall(r'"([^"]+)"', match.group(1)) if match else []
            for pkg in pkgs:
                ok = pkg in state
                lines.append(f"{pkg}\t{1 if ok else 0}\t{'1.2.3' if ok else ''}")
            return 0, "\n".join(lines) + "\n", ""
        target_match = re.search(
            r'(?:install\.packages|BiocManager::install|install_github|'
            r'remotes::install_github)\(\s*"([^"]+)"',
            expr,
        )
        target = target_match.group(1) if target_match else "?"
        if "BiocManager::install" in expr:
            strategy = "bioconductor"
        elif "install_github" in expr:
            strategy = "github"
        else:
            strategy = "cran"
        calls.append({"strategy": strategy, "package": target, "expr": expr})
        result = cran_result if strategy == "cran" else bioc_result
        if callable(result):
            code, out, err, should_install = result(strategy, target, len(calls))
        elif result is not None:
            code, out, err, should_install = result
        else:
            code, out, err, should_install = 0, "OK", "", True
        if should_install:
            state.add(target.split("/")[-1])
        return code, out, err

    monkeypatch.setattr(rp, "_run_r", fake_run_r)
    return state, calls


def test_install_falls_back_to_bioconductor_and_verifies(monkeypatch):
    _state, calls = _fake_runtime(
        monkeypatch,
        cran_result=(
            0,
            "Warning: package 'pROC' is not available for this version of R",
            "",
            False,
        ),
        bioc_result=(0, "installed", "", True),
    )
    report = rp.install_r_packages(["pROC"], rscript="/fake/Rscript")
    assert report.ok
    assert report.installed == ["pROC"]
    assert [c["strategy"] for c in calls] == ["cran", "bioconductor"]
    text = rp.format_install_report(report)
    assert "pROC" in text and "安装成功" in text


def test_install_retries_cran_mirrors_on_network_failure(monkeypatch):
    _state, calls = _fake_runtime(
        monkeypatch,
        cran_result=lambda strategy, target, n: (
            (1, "", "cannot open URL 'https://cloud.r-project.org'", False)
            if n == 1
            else (0, "OK", "", True)
        ),
    )
    report = rp.install_r_packages(["limma"], rscript="/fake/Rscript")
    assert report.ok
    assert [c["strategy"] for c in calls] == ["cran", "cran"]
    assert "cloud.r-project.org" not in calls[1]["expr"]
    assert calls[1]["expr"] != calls[0]["expr"]


def test_install_stops_on_obvious_environment_conflict(monkeypatch):
    _state, calls = _fake_runtime(
        monkeypatch,
        cran_result=(
            1,
            "",
            "fatal error: curl/curl.h: No such file or directory",
            False,
        ),
    )
    report = rp.install_r_packages(["pROC"], rscript="/fake/Rscript")
    assert not report.ok
    assert report.failed == ["pROC"]
    assert "pROC" in report.conflicts
    assert "环境冲突" not in report.conflicts["pROC"]
    assert len(calls) == 1  # stops instead of looping over other sources
    text = rp.format_install_report(report)
    assert "明显冲突" in text


def test_install_skips_already_installed_and_invalid_names(monkeypatch):
    _state, calls = _fake_runtime(monkeypatch, installed={"jsonlite"})
    report = rp.install_r_packages(["jsonlite"], rscript="/fake/Rscript")
    assert report.ok
    assert report.already_present == ["jsonlite"]
    assert report.versions["jsonlite"] == "1.2.3"
    assert calls == []

    report = rp.install_r_packages(["bad name!"], rscript="/fake/Rscript")
    assert not report.ok
    assert report.error and "无效" in report.error


def test_install_requires_rscript(monkeypatch):
    monkeypatch.setattr(rp, "rscript_path", lambda: None)
    report = rp.install_r_packages(["pROC"])
    assert not report.ok
    assert report.failed == ["pROC"]
    assert "Rscript" in (report.error or "")


def test_llm_tool_install_r_package():
    provider = ScriptedProvider(
        [
            ToolResponse(
                tool_calls=[
                    ToolCall(
                        name="install_r_package",
                        arguments={"packages": "pROC, limma"},
                    )
                ]
            )
        ]
    )
    extraction = plan_with_llm(
        "帮我安装 pROC 和 limma",
        action="message",
        attachments={},
        pending=None,
        registry=discover(SKILLS_DIR),
        memory={},
        files=[],
        artifacts={},
        recent_messages=[],
        provider=provider,
        last_skill=None,
    )
    assert extraction.intent == "install_r_package"
    assert extraction.install_packages == ["pROC", "limma"]
    tool_names = {
        tool["function"]["name"] for tool in provider.requests[0]["tools"]
    }
    assert "install_r_package" in tool_names


def test_rule_project_extraction_routes_package_install():
    extraction = rule_project_extraction(
        "帮我安装 R 包 pROC",
        registry=discover(SKILLS_DIR),
        pending=None,
        last_skill=None,
        files=[],
    )
    assert extraction.intent == "install_r_package"
    assert extraction.install_packages == ["pROC"]


def test_service_installs_r_package_without_requiring_data_root(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("pkg_flow")
    called = {}

    def fake_install(packages, **kwargs):
        called["packages"] = list(packages)
        return rp.PackageInstallReport(
            requested=list(packages),
            installed=list(packages),
            versions={name: "1.2.3" for name in packages},
        )

    monkeypatch.setattr("bioa.agent.project_chat.install_r_packages", fake_install)
    turn = send_message(
        project.id, content="帮我安装 R 包 pROC，顺便装 ggplot2", settings=settings
    )
    assert turn.intent == "install_r_package"
    assert turn.message_type == "text"
    assert called["packages"] == ["pROC", "ggplot2"]
    assert "pROC" in turn.assistant and "安装成功" in turn.assistant
    assert turn.missing_fields == []

    entries = history(project.id)
    assert entries[-1].role == "agent"
    assert entries[-1].payload["intent"] == "install_r_package"

    ask = send_message(project.id, content="安装 R 包", settings=settings)
    assert ask.missing_fields == ["packages"]
    assert "哪些 R 包" in ask.assistant


def test_service_reports_install_conflict(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    init_runtime(settings)
    project = create_project("pkg_conflict")

    def fake_install(packages, **kwargs):
        return rp.PackageInstallReport(
            requested=list(packages),
            failed=list(packages),
            reasons={"DESeq2": "R 版本不满足包的要求：requires R version 4.6"},
            conflicts={"DESeq2": "R 版本不满足包的要求：requires R version 4.6"},
        )

    monkeypatch.setattr("bioa.agent.project_chat.install_r_packages", fake_install)
    turn = send_message(project.id, content="安装 R 包 DESeq2", settings=settings)
    assert turn.intent == "install_r_package"
    assert turn.message_type == "error"
    assert "明显冲突" in turn.assistant
    assert "R 版本不满足" in turn.assistant


def _fake_outcome(ok: bool, *, stderr: str = "", stdout: str = ""):
    from types import SimpleNamespace

    return SimpleNamespace(
        result=SimpleNamespace(ok=ok, exit_code=0 if ok else 1, stderr=stderr, stdout=stdout)
    )


def test_execute_auto_installs_missing_package_and_retries():
    from bioa.agent.project_chat import _execute_with_r_package_install

    outcomes = iter(
        [
            _fake_outcome(
                False,
                stderr="Error in library(pROC) : there is no package called ‘pROC’",
            ),
            _fake_outcome(True),
        ]
    )
    executed = []
    installed = []

    def execute():
        executed.append(1)
        return next(outcomes)

    def install(packages):
        installed.append(list(packages))
        return rp.PackageInstallReport(
            requested=list(packages), installed=list(packages)
        )

    outcome, reports = _execute_with_r_package_install(execute, install=install)
    assert outcome.result.ok
    assert len(executed) == 2
    assert installed == [["pROC"]]
    assert len(reports) == 1


def test_execute_stops_retrying_when_package_install_conflicts():
    from bioa.agent.project_chat import _execute_with_r_package_install

    outcomes = iter(
        [
            _fake_outcome(
                False,
                stderr="Error in library(DESeq2) : there is no package called ‘DESeq2’",
            ),
            _fake_outcome(True),
        ]
    )
    executed = []

    def execute():
        executed.append(1)
        return next(outcomes)

    def install(packages):
        return rp.PackageInstallReport(
            requested=list(packages),
            failed=list(packages),
            reasons={"DESeq2": "R 版本不满足包的要求"},
            conflicts={"DESeq2": "R 版本不满足包的要求"},
        )

    outcome, reports = _execute_with_r_package_install(execute, install=install)
    assert not outcome.result.ok
    assert len(executed) == 1
    assert len(reports) == 1


def test_execute_does_not_install_for_unrelated_errors():
    from bioa.agent.project_chat import _execute_with_r_package_install

    executed = []
    installed = []

    def execute():
        executed.append(1)
        return _fake_outcome(False, stderr="file not found: counts.csv")

    def install(packages):
        installed.append(packages)
        return rp.PackageInstallReport(requested=list(packages))

    outcome, reports = _execute_with_r_package_install(execute, install=install)
    assert not outcome.result.ok
    assert executed == [1]
    assert installed == []
    assert reports == []
