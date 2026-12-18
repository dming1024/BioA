from pathlib import Path

import pytest

from bioa.skills.contract import SkillContractError
from bioa.skills.registry import SkillRegistry, discover

MINIMAL = """
name: {name}
version: 0.1.0
language: r
entrypoint: {{file: lib/analysis.R, call: run_x}}
inputs: {{required: [], properties: {{}}}}
params: {{required: [], properties: {{}}}}
outputs:
  - {{artifact: out, kind: figure, path: outputs/out.png}}
"""


def _make_skill(root: Path, dirname: str, name: str) -> None:
    d = root / dirname
    (d / "lib").mkdir(parents=True)
    (d / "lib" / "analysis.R").write_text("run_x <- function(...) NULL\n")
    (d / "skill.yaml").write_text(MINIMAL.format(name=name))


def test_discover_loads_all_skills(tmp_path):
    _make_skill(tmp_path, "alpha", "alpha")
    _make_skill(tmp_path, "beta", "beta")
    reg = discover(tmp_path)
    assert isinstance(reg, SkillRegistry)
    assert reg.names() == ["alpha", "beta"]
    assert reg.get("alpha").name == "alpha"


def test_discover_rejects_duplicate_names(tmp_path):
    _make_skill(tmp_path, "alpha", "dup")
    _make_skill(tmp_path, "beta", "dup")
    with pytest.raises(SkillContractError, match="duplicate"):
        discover(tmp_path)


def test_discover_skips_dirs_without_contract(tmp_path):
    _make_skill(tmp_path, "alpha", "alpha")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "readme.md").write_text("hi")
    reg = discover(tmp_path)
    assert reg.names() == ["alpha"]


def test_registry_get_unknown(tmp_path):
    _make_skill(tmp_path, "alpha", "alpha")
    reg = discover(tmp_path)
    with pytest.raises(SkillContractError, match="unknown skill"):
        reg.get("missing")


def test_discover_missing_dir(tmp_path):
    with pytest.raises(SkillContractError, match="not found"):
        discover(tmp_path / "nope")
