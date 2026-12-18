from pathlib import Path

import pytest

from bioa.agent.planner import skill_catalog
from bioa.agent.rules import detect_skill
from bioa.skills.contract import (
    SkillContractError,
    find_contract_file,
    load_contract,
)
from bioa.skills.registry import discover

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"

FRONTMATTER = """---
name: demo_md_skill
version: 0.2.0
language: r
description: demo skill described in markdown frontmatter
triggers:
  - 演示
  - demo
entrypoint:
  file: lib/analysis.R
  call: run_demo
inputs:
  required: [counts]
  properties:
    counts:
      type: file
      description: matrix
params:
  required: [contrast]
  properties:
    contrast:
      type: string
      pattern: '^[A-Za-z0-9_.-]+_vs_[A-Za-z0-9_.-]+$'
outputs:
  - artifact: result
    kind: report
    path: outputs/result.json
    schema:
      required_keys: [n]
---

# Demo Skill

当用户说“演示”时使用本技能。

## 必须澄清的问题

- contrast 方向。
"""


def _make_md_skill(root: Path, dirname: str, name: str = "demo_md_skill") -> Path:
    d = root / dirname
    (d / "lib").mkdir(parents=True)
    (d / "lib" / "analysis.R").write_text("run_demo <- function(...) NULL\n")
    text = FRONTMATTER
    if name != "demo_md_skill":
        text = text.replace("name: demo_md_skill", f"name: {name}")
    (d / "skill.md").write_text(text, encoding="utf-8")
    return d


def test_load_contract_from_skill_md_parses_frontmatter_and_body(tmp_path):
    d = _make_md_skill(tmp_path, "demo")
    c = load_contract(d / "skill.md")
    assert c.name == "demo_md_skill"
    assert c.version == "0.2.0"
    assert c.entrypoint.call == "run_demo"
    assert c.triggers == ("演示", "demo")
    assert "演示" in c.instructions
    assert c.instructions.startswith("# Demo Skill")


def test_load_contract_from_directory_prefers_skill_md(tmp_path):
    d = _make_md_skill(tmp_path, "demo")
    (d / "skill.yaml").write_text("name: should_not_load\n", encoding="utf-8")
    assert find_contract_file(d) == d / "skill.md"
    c = load_contract(d)
    assert c.name == "demo_md_skill"


def test_skill_md_without_frontmatter_is_rejected(tmp_path):
    d = tmp_path / "bad"
    (d / "lib").mkdir(parents=True)
    (d / "lib" / "analysis.R").write_text("run_x <- function(...) NULL\n")
    (d / "skill.md").write_text("# No frontmatter\n")
    with pytest.raises(SkillContractError, match="frontmatter"):
        load_contract(d / "skill.md")


def test_skill_md_with_unclosed_frontmatter_is_rejected(tmp_path):
    d = tmp_path / "bad2"
    (d / "lib").mkdir(parents=True)
    (d / "lib" / "analysis.R").write_text("run_x <- function(...) NULL\n")
    (d / "skill.md").write_text("---\nname: x\nversion: 0.1.0\n")
    with pytest.raises(SkillContractError, match="closing"):
        load_contract(d / "skill.md")


def test_registry_discovers_skill_md_and_legacy_yaml(tmp_path):
    _make_md_skill(tmp_path, "one", "one")
    legacy = tmp_path / "two"
    (legacy / "lib").mkdir(parents=True)
    (legacy / "lib" / "analysis.R").write_text("run_x <- function(...) NULL\n")
    (legacy / "skill.yaml").write_text(
        "\n".join(
            [
                "name: two",
                "version: 0.1.0",
                "language: r",
                "entrypoint: {file: lib/analysis.R, call: run_x}",
                "inputs: {required: [], properties: {}}",
                "params: {required: [], properties: {}}",
                "outputs:",
                "  - {artifact: out, kind: report, path: outputs/out.json}",
            ]
        )
        + "\n"
    )
    reg = discover(tmp_path)
    assert reg.names() == ["one", "two"]
    assert reg.get("one").instructions.startswith("# Demo Skill")
    assert reg.get("two").instructions == ""


def test_builtin_skills_use_skill_md_with_instructions():
    for skill_dir in sorted(SKILLS_DIR.iterdir()):
        if not skill_dir.is_dir():
            continue
        assert (skill_dir / "skill.md").is_file(), skill_dir
        assert not (skill_dir / "skill.yaml").exists(), skill_dir
        contract = load_contract(skill_dir)
        assert contract.instructions.strip(), contract.name
        assert contract.triggers, contract.name


def test_planner_catalog_includes_skill_md_instructions():
    reg = discover(SKILLS_DIR)
    catalog = {item["name"]: item for item in skill_catalog(reg)}
    assert "differential_expression" in catalog
    assert "结果解读" in catalog["differential_expression"]["instructions"]


def test_detect_skill_uses_frontmatter_triggers(tmp_path):
    _make_md_skill(tmp_path, "demo")
    reg = discover(tmp_path)
    assert detect_skill("请演示一下这个流程", reg) == "demo_md_skill"
    assert detect_skill("做个差异分析", reg) is None
