"""Skill discovery: load every ``<dir>/skill.md`` (or legacy ``skill.yaml``)."""

from __future__ import annotations

from pathlib import Path

from bioa.skills.contract import (
    SkillContract,
    SkillContractError,
    find_contract_file,
    load_contract,
)


class SkillRegistry:
    def __init__(self, skills: dict[str, SkillContract]):
        self._skills = dict(skills)

    def names(self) -> list[str]:
        return sorted(self._skills)

    def get(self, name: str) -> SkillContract:
        try:
            return self._skills[name]
        except KeyError:
            raise SkillContractError(
                f"unknown skill {name!r}; available: {self.names()}"
            ) from None

    def __contains__(self, name: object) -> bool:
        return name in self._skills

    def __len__(self) -> int:
        return len(self._skills)


def discover(skills_dir: str | Path) -> SkillRegistry:
    root = Path(skills_dir)
    if not root.is_dir():
        raise SkillContractError(f"skills directory not found: {root}")

    found: dict[str, SkillContract] = {}
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        contract_file = find_contract_file(child)
        if contract_file is None:
            continue
        contract = load_contract(contract_file)
        if contract.name in found:
            raise SkillContractError(
                f"duplicate skill name {contract.name!r}: "
                f"{found[contract.name].dir} and {contract.dir}"
            )
        found[contract.name] = contract
    return SkillRegistry(found)
