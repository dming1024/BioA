"""Skill contract: parse/validate ``skill.md`` (or legacy ``skill.yaml``).

A skill is a directory holding ``skill.md`` (YAML frontmatter + Markdown
instructions) plus a library entrypoint (e.g. ``lib/analysis.R``). The
frontmatter is the machine contract the executor uses to validate parameters
and outputs; the Markdown body is the agent-facing instructions loaded into
LLM planning/interpretation context. Legacy ``skill.yaml`` files are still
accepted (with empty instructions) for backward compatibility.

Core analysis code lives inside the skill library; the executor only supplies
thin, deterministic I/O glue around it.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

SUPPORTED_LANGUAGES = ("r", "python")
PARAM_TYPES = ("string", "number", "integer", "boolean", "object", "array")
OUTPUT_KINDS = ("table", "figure", "report", "log", "other")
_NA_TOKENS = {"", "na", "nan", "null", "none"}


class SkillContractError(ValueError):
    """Raised when a skill contract or a run against it is invalid."""


@dataclass(frozen=True)
class ParamSpec:
    key: str
    type: str
    required: bool
    default: Any
    enum: tuple[Any, ...] | None = None
    pattern: str | None = None
    description: str | None = None
    properties: dict[str, "ParamSpec"] = field(default_factory=dict)


@dataclass(frozen=True)
class InputSpec:
    key: str
    required: bool
    description: str | None = None
    format: str | None = None
    schema: dict[str, Any] = field(default_factory=dict)
    kind: str = "file"  # "file", "directory" or "path" (file or directory)
    inline: dict[str, Any] | None = None  # declarative conversational inline input support


INPUT_KINDS = ("file", "directory", "path")


@dataclass(frozen=True)
class OutputSpec:
    artifact: str
    kind: str
    path: str
    schema: dict[str, Any] = field(default_factory=dict)
    required: bool = True
    multiple: bool = False


@dataclass(frozen=True)
class Entrypoint:
    file: str
    call: str


@dataclass(frozen=True)
class HandoffSpec:
    """Declarative follow-up skill wiring declared in ``skill.md``.

    ``when_outputs`` lists upstream artifacts that must exist; ``inputs`` maps
    the downstream skill's input keys to upstream artifact names.  Missing
    upstream artifacts may be resolved from existing project artifacts by the
    orchestrator using the downstream input profile.
    """

    skill: str
    when_outputs: tuple[str, ...] = ()
    inputs: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EnvironmentSpec:
    profile: str = "bioa-base"
    r_version: str | None = ">=4.3"
    auto_create: bool = True
    r_packages: tuple[str, ...] = ()
    conda_packages: tuple[str, ...] = ()
    python_packages: tuple[str, ...] = ()


@dataclass(frozen=True)
class SkillContract:
    name: str
    version: str
    language: str
    description: str
    entrypoint: Entrypoint
    params: dict[str, ParamSpec]
    inputs: dict[str, InputSpec]
    outputs: tuple[OutputSpec, ...]
    dependencies: dict[str, Any]
    validation: dict[str, Any]
    path: Path
    triggers: tuple[str, ...] = ()
    instructions: str = ""
    timeout_hint: int | None = None
    handoff: tuple[HandoffSpec, ...] = ()
    environment: EnvironmentSpec | None = None
    preconditions: dict[str, Any] = field(default_factory=dict)
    scientific_constraints: tuple[str, ...] = ()
    species: str | None = None
    tier: str | None = None

    @property
    def dir(self) -> Path:
        return self.path.parent


@dataclass(frozen=True)
class ArtifactInfo:
    artifact: str
    kind: str
    path: str
    size_bytes: int
    sha256: str


def _require_mapping(data: Any, what: str) -> dict:
    if not isinstance(data, dict):
        raise SkillContractError(f"{what} must be a mapping")
    return data


SKILL_DOC_NAMES = ("skill.md", "SKILL.md")
LEGACY_CONTRACT_NAMES = ("skill.yaml", "skill.yml")


def find_contract_file(skill_dir: str | Path) -> Path | None:
    """Return the contract file for a skill directory (``skill.md`` preferred)."""
    root = Path(skill_dir)
    for name in (*SKILL_DOC_NAMES, *LEGACY_CONTRACT_NAMES):
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def _parse_markdown_contract(text: str, path: Path) -> tuple[Any, str]:
    """Split ``---`` YAML frontmatter from the Markdown instruction body."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillContractError(
            f"{path.name} must start with YAML frontmatter delimited by '---'"
        )
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        raise SkillContractError(f"{path.name} frontmatter is missing closing '---'")
    frontmatter = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :]).strip()
    try:
        data = yaml.safe_load(frontmatter)
    except yaml.YAMLError as exc:  # pragma: no cover - defensive
        raise SkillContractError(f"invalid YAML frontmatter in {path}: {exc}") from exc
    return data, body


def load_contract(path: str | Path) -> SkillContract:
    path = Path(path)
    if path.is_dir():
        found = find_contract_file(path)
        if found is None:
            raise SkillContractError(f"no skill.md found in {path}")
        path = found
    if not path.is_file():
        raise SkillContractError(f"skill contract not found: {path}")
    what = path.name
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".md", ".markdown"):
        data, instructions = _parse_markdown_contract(text, path)
    else:
        instructions = ""
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:  # pragma: no cover - defensive
            raise SkillContractError(f"invalid YAML in {path}: {exc}") from exc
    data = _require_mapping(data, what)

    for key in ("name", "version", "language", "entrypoint", "params", "inputs", "outputs"):
        if key not in data:
            raise SkillContractError(f"{what} missing required key: {key}")

    language = str(data["language"]).lower()
    if language not in SUPPORTED_LANGUAGES:
        raise SkillContractError(
            f"unsupported language {data['language']!r}; expected one of {SUPPORTED_LANGUAGES}"
        )

    ep_raw = _require_mapping(data["entrypoint"], "entrypoint")
    if not ep_raw.get("file") or not ep_raw.get("call"):
        raise SkillContractError("entrypoint requires 'file' and 'call'")
    entry_file = str(ep_raw["file"])
    entry_path = (path.parent / entry_file).resolve()
    if not entry_path.is_file():
        raise SkillContractError(f"entrypoint file not found: {entry_file}")
    entrypoint = Entrypoint(file=entry_file, call=str(ep_raw["call"]))

    params = _parse_params(data["params"])
    inputs = _parse_inputs(data["inputs"])
    outputs = _parse_outputs(data["outputs"])
    triggers = _parse_triggers(data.get("triggers"), what)
    handoff = _parse_handoff(data.get("handoff"), what)
    environment = _parse_environment(data.get("environment"), what)
    preconditions = _parse_preconditions(data.get("preconditions"), what)
    scientific_constraints = _parse_scientific_constraints(
        data.get("scientific_constraints"), what
    )

    timeout_hint = data.get("timeout_hint")
    if timeout_hint is not None:
        if isinstance(timeout_hint, bool) or not isinstance(timeout_hint, (int, float)) or timeout_hint <= 0:
            raise SkillContractError(
                f"{what} timeout_hint must be a positive number of seconds"
            )
        timeout_hint = int(timeout_hint)

    return SkillContract(
        name=str(data["name"]),
        version=str(data["version"]),
        language=language,
        description=str(data.get("description") or ""),
        entrypoint=entrypoint,
        params=params,
        inputs=inputs,
        outputs=outputs,
        dependencies=dict(data.get("dependencies") or {}),
        validation=dict(data.get("validation") or {}),
        path=path.resolve(),
        triggers=triggers,
        instructions=instructions,
        timeout_hint=timeout_hint,
        handoff=handoff,
        environment=environment,
        preconditions=preconditions,
        scientific_constraints=scientific_constraints,
        species=str(data["species"]) if data.get("species") else None,
        tier=str(data["tier"]) if data.get("tier") else None,
    )


def _parse_preconditions(raw: Any, what: str = "skill contract") -> dict[str, Any]:
    """Parse optional declarative ``preconditions`` block."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SkillContractError(f"{what} preconditions must be a mapping")
    parsed: dict[str, Any] = {}
    for key, value in raw.items():
        if key in ("min_samples", "min_rows", "min_genes", "min_events"):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise SkillContractError(f"{what} preconditions.{key} must be a non-negative integer")
            parsed[key] = value
        elif key == "require_valid_contrast":
            parsed[key] = bool(value)
        elif key == "require_confirmed_design":
            parsed[key] = bool(value)
        elif key == "allowed_scales":
            parsed[key] = _str_list(value, f"{what} preconditions.allowed_scales")
        else:
            parsed[key] = value
    return parsed


def _parse_scientific_constraints(raw: Any, what: str = "skill contract") -> tuple[str, ...]:
    """Parse optional ``scientific_constraints`` (list of strings or mapping)."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, dict):
        items: list[str] = []
        for key, value in raw.items():
            if isinstance(value, (list, tuple)):
                items.extend(f"{key}: {v}" for v in value)
            else:
                items.append(f"{key}: {value}")
        return tuple(items)
    if isinstance(raw, list):
        return tuple(str(item) for item in raw)
    raise SkillContractError(f"{what} scientific_constraints must be a list, string or mapping")


def _parse_handoff(raw: Any, what: str = "skill contract") -> tuple[HandoffSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SkillContractError(f"{what} handoff must be a list")
    specs: list[HandoffSpec] = []
    for item in raw:
        item = _require_mapping(item, f"{what} handoff[]")
        skill = item.get("skill")
        if not isinstance(skill, str) or not skill.strip():
            raise SkillContractError(f"{what} handoff entry requires a non-empty 'skill'")
        when = item.get("when_outputs") or []
        if isinstance(when, str):
            when = [when]
        if not isinstance(when, list) or not all(
            isinstance(x, str) and x.strip() for x in when
        ):
            raise SkillContractError(
                f"{what} handoff.when_outputs must be a list of artifact names"
            )
        inputs_raw = item.get("inputs") or {}
        if not isinstance(inputs_raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in inputs_raw.items()
        ):
            raise SkillContractError(
                f"{what} handoff.inputs must map input keys to artifact names"
            )
        inputs = {
            k.strip(): v.strip() for k, v in inputs_raw.items() if k.strip() and v.strip()
        }
        if not inputs:
            inputs = {name: name for name in when}
        specs.append(
            HandoffSpec(
                skill=skill.strip(),
                when_outputs=tuple(x.strip() for x in when),
                inputs=inputs,
            )
        )
    return tuple(specs)


_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")


def _str_list(value: Any, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
        isinstance(x, str) and x.strip() for x in value
    ):
        raise SkillContractError(f"{what} must be a list of non-empty strings")
    return tuple(x.strip() for x in value)


def _parse_environment(raw: Any, what: str = "skill contract") -> EnvironmentSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SkillContractError(f"{what} environment must be a mapping")
    # Accept both `profile` (preferred) and legacy-style `name`.
    profile = str(raw.get("profile") or raw.get("name") or "bioa-base").strip()
    if not _PROFILE_RE.match(profile):
        raise SkillContractError(
            f"{what} environment.profile must match {_PROFILE_RE.pattern}: {profile!r}"
        )
    r_version = raw.get("r_version")
    if r_version is not None and not isinstance(r_version, str):
        raise SkillContractError(f"{what} environment.r_version must be a string")
    auto_create = raw.get("auto_create", True)
    if not isinstance(auto_create, bool):
        raise SkillContractError(f"{what} environment.auto_create must be a boolean")
    return EnvironmentSpec(
        profile=profile,
        r_version=r_version.strip() if isinstance(r_version, str) and r_version.strip() else None,
        auto_create=auto_create,
        r_packages=_str_list(raw.get("r_packages"), f"{what} environment.r_packages"),
        conda_packages=_str_list(raw.get("conda_packages"), f"{what} environment.conda_packages"),
        python_packages=_str_list(raw.get("python_packages"), f"{what} environment.python_packages"),
    )


def _parse_triggers(raw: Any, what: str = "skill contract") -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise SkillContractError(f"{what} triggers must be a list of non-empty strings")
    return tuple(x.strip() for x in raw)


def _parse_param_spec(
    key: str,
    raw: Any,
    *,
    required: bool,
    where: str,
) -> ParamSpec:
    spec = _require_mapping(raw, f"{where}.{key}")
    ptype = str(spec.get("type", ""))
    if ptype not in PARAM_TYPES:
        raise SkillContractError(
            f"param {key!r} has unsupported type {ptype!r}; expected {PARAM_TYPES}"
        )
    default = spec.get("default")
    if default is not None:
        _check_type(key, ptype, default)
    enum = spec.get("enum")
    if enum is not None and not isinstance(enum, list):
        raise SkillContractError(f"param {key!r} enum must be a list")
    nested: dict[str, ParamSpec] = {}
    if ptype == "object":
        raw_props = spec.get("properties")
        if not isinstance(raw_props, dict) or not raw_props:
            raise SkillContractError(
                f"object param {key!r} requires a non-empty 'properties' mapping"
            )
        nested_required = set(spec.get("required") or [])
        unknown_req = nested_required - set(raw_props)
        if unknown_req:
            raise SkillContractError(
                f"param {key!r} required references unknown keys: {sorted(unknown_req)}"
            )
        for sub_key, sub_spec in raw_props.items():
            nested[sub_key] = _parse_param_spec(
                sub_key,
                sub_spec,
                required=sub_key in nested_required,
                where=f"{where}.{key}.properties",
            )
    elif spec.get("properties") is not None:
        raise SkillContractError(
            f"param {key!r} only object params may declare nested properties"
        )
    return ParamSpec(
        key=key,
        type=ptype,
        required=required,
        default=default,
        enum=tuple(enum) if enum else None,
        pattern=spec.get("pattern"),
        description=spec.get("description"),
        properties=nested,
    )


def _parse_params(raw: Any) -> dict[str, ParamSpec]:
    raw = _require_mapping(raw, "params")
    properties = _require_mapping(raw.get("properties") or {}, "params.properties")
    required = set(raw.get("required") or [])
    unknown = required - set(properties)
    if unknown:
        raise SkillContractError(f"params.required references unknown keys: {sorted(unknown)}")

    specs: dict[str, ParamSpec] = {}
    for key, spec in properties.items():
        specs[key] = _parse_param_spec(
            key, spec, required=key in required, where="params.properties"
        )
    return specs


def _parse_inputs(raw: Any) -> dict[str, InputSpec]:
    raw = _require_mapping(raw, "inputs")
    properties = _require_mapping(raw.get("properties") or {}, "inputs.properties")
    required = set(raw.get("required") or [])
    unknown = required - set(properties)
    if unknown:
        raise SkillContractError(f"inputs.required references unknown keys: {sorted(unknown)}")
    parsed: dict[str, InputSpec] = {}
    for key, spec in properties.items():
        if not isinstance(spec, dict):
            parsed[key] = InputSpec(key=key, required=key in required)
            continue
        fmt = spec.get("format")
        if fmt is not None and not isinstance(fmt, str):
            raise SkillContractError(f"input {key!r} format must be a string")
        schema = spec.get("schema") or spec.get("profile") or {}
        if not isinstance(schema, dict):
            raise SkillContractError(f"input {key!r} schema must be a mapping")
        kind = str(spec.get("type", "file") or "file").strip().lower()
        if kind in ("dir", "folder"):
            kind = "directory"
        if kind not in INPUT_KINDS:
            raise SkillContractError(
                f"input {key!r} has unsupported type {kind!r}; expected {INPUT_KINDS}"
            )
        inline_raw = spec.get("inline")
        inline: dict[str, Any] | None = None
        if inline_raw is not None:
            if not isinstance(inline_raw, dict):
                raise SkillContractError(f"input {key!r} inline must be a mapping")
            inline = dict(inline_raw)
            inline_kind = inline.get("kind")
            if not isinstance(inline_kind, str) or not inline_kind.strip():
                raise SkillContractError(
                    f"input {key!r} inline requires a non-empty 'kind'"
                )
            inline["kind"] = inline_kind.strip()
            for list_key in ("keywords", "labels", "request_patterns"):
                if inline.get(list_key) is None:
                    continue
                inline[list_key] = list(
                    _str_list(
                        inline.get(list_key),
                        f"input {key!r} inline.{list_key}",
                    )
                )
            for text_key in ("direct_answer", "hint", "column"):
                if text_key in inline and not isinstance(inline[text_key], str):
                    raise SkillContractError(
                        f"input {key!r} inline.{text_key} must be a string"
                    )
        parsed[key] = InputSpec(
            key=key,
            required=key in required,
            description=spec.get("description"),
            format=fmt.strip() if isinstance(fmt, str) and fmt.strip() else None,
            schema=dict(schema),
            kind=kind,
            inline=inline,
        )
    return parsed


def path_matches_input_spec(spec: InputSpec, path: str | Path) -> bool:
    """True when ``path`` satisfies the input's declared file/directory kind."""
    p = Path(path)
    if spec.kind == "directory":
        return p.is_dir()
    if spec.kind == "path":
        return p.is_file() or p.is_dir()
    return p.is_file()


def _parse_outputs(raw: Any) -> tuple[OutputSpec, ...]:
    if not isinstance(raw, list) or not raw:
        raise SkillContractError("outputs must be a non-empty list")
    specs: list[OutputSpec] = []
    seen: set[str] = set()
    for item in raw:
        item = _require_mapping(item, "outputs[]")
        for key in ("artifact", "kind", "path"):
            if not item.get(key):
                raise SkillContractError(f"output missing required key: {key}")
        kind = str(item["kind"])
        if kind not in OUTPUT_KINDS:
            raise SkillContractError(f"output kind {kind!r} not in {OUTPUT_KINDS}")
        artifact = str(item["artifact"])
        if artifact in seen:
            raise SkillContractError(f"duplicate output artifact: {artifact}")
        seen.add(artifact)
        _check_relative_path(str(item["path"]))
        required = item.get("required", True)
        if not isinstance(required, bool):
            raise SkillContractError(
                f"output {artifact!r} required must be a boolean"
            )
        multiple = item.get("multiple", False)
        if not isinstance(multiple, bool):
            raise SkillContractError(
                f"output {artifact!r} multiple must be a boolean"
            )
        specs.append(
            OutputSpec(
                artifact=artifact,
                kind=kind,
                path=str(item["path"]),
                schema=dict(item.get("schema") or {}),
                required=required,
                multiple=multiple,
            )
        )
    return tuple(specs)


def _check_relative_path(rel: str) -> None:
    p = PurePosixPath(rel)
    if p.is_absolute() or re.match(r"^[A-Za-z]:", rel):
        raise SkillContractError(f"output path must be relative, got absolute: {rel}")
    if ".." in p.parts:
        raise SkillContractError(f"output path must not escape workspace: {rel}")


def _check_type(key: str, ptype: str, value: Any) -> None:
    ok = {
        "string": isinstance(value, str),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "object": isinstance(value, dict),
        "array": isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes)),
    }[ptype]
    if ptype == "array" and ok:
        if not all(isinstance(v, (str, int, float, bool)) for v in value):
            ok = False
    if not ok:
        raise SkillContractError(f"param {key!r} expected {ptype}, got {type(value).__name__}")


def check_param_value(spec: ParamSpec, value: Any) -> None:
    """Validate a single value against a param spec (type/enum/pattern/object)."""
    _check_type(spec.key, spec.type, value)
    if spec.enum is not None and value not in spec.enum:
        raise SkillContractError(
            f"param {spec.key!r}={value!r} not in allowed values {list(spec.enum)}"
        )
    if spec.pattern is not None and not re.fullmatch(spec.pattern, str(value)):
        raise SkillContractError(
            f"param {spec.key!r}={value!r} does not match pattern {spec.pattern!r}"
        )
    if spec.type == "object" and isinstance(value, dict):
        unknown = set(value) - set(spec.properties)
        if unknown:
            raise SkillContractError(
                f"param {spec.key!r} has unknown key(s): {sorted(unknown)}"
            )
        for sub_key, sub_value in value.items():
            check_param_value(spec.properties[sub_key], sub_value)


def normalize_param_value(spec: ParamSpec, value: Any) -> Any:
    """Validate + recursively fill defaults for object params."""
    check_param_value(spec, value)
    if spec.type != "object" or not isinstance(value, dict):
        return value
    resolved: dict[str, Any] = {}
    for sub_key, sub_spec in spec.properties.items():
        if sub_key in value:
            resolved[sub_key] = normalize_param_value(sub_spec, value[sub_key])
        elif sub_spec.default is not None:
            resolved[sub_key] = normalize_param_value(sub_spec, sub_spec.default)
        elif sub_spec.required:
            raise SkillContractError(
                f"param {spec.key!r} missing required key {sub_key!r}"
            )
    return resolved


def validate_params(contract: SkillContract, supplied: dict[str, Any]) -> dict[str, Any]:
    """Merge supplied params with defaults, rejecting unknown/invalid values."""
    if not isinstance(supplied, dict):
        raise SkillContractError("params must be a mapping")
    unknown = set(supplied) - set(contract.params)
    if unknown:
        raise SkillContractError(f"unknown param(s): {sorted(unknown)}")
    supplied = dict(supplied)
    # Multi-contrast contracts declare scalar `contrast` as the primary and
    # optional `contrasts` list. Allow contrasts-only callers by deriving the
    # primary contrast from the first list entry (order preserved).
    if "contrast" in contract.params and "contrasts" in contract.params:
        if not str(supplied.get("contrast") or "").strip() and supplied.get("contrasts"):
            raw_c = supplied.get("contrasts")
            first = None
            if isinstance(raw_c, str):
                txt = raw_c.strip()
                if txt.startswith("["):
                    try:
                        loaded = json.loads(txt)
                        if isinstance(loaded, list) and loaded:
                            first = str(loaded[0]).strip()
                    except json.JSONDecodeError:
                        first = None
                else:
                    parts = [x.strip() for x in re.split(r"[,;，；]+", txt) if x.strip()]
                    if parts:
                        first = parts[0]
            elif isinstance(raw_c, (list, tuple)) and raw_c:
                first = str(raw_c[0]).strip()
            if first:
                supplied["contrast"] = first

    resolved: dict[str, Any] = {}
    missing: list[str] = []
    for key, spec in contract.params.items():
        if key in supplied:
            value = supplied[key]
            if value is None and not spec.required:
                resolved[key] = None
            else:
                resolved[key] = normalize_param_value(spec, value)
        elif spec.default is not None:
            resolved[key] = normalize_param_value(spec, spec.default)
        elif spec.required:
            missing.append(key)
        else:
            resolved[key] = None
    if missing:
        raise SkillContractError(f"missing required param(s): {missing}")
    return resolved


def validate_outputs(contract: SkillContract, workspace: str | Path) -> list[ArtifactInfo]:
    """Verify every declared output exists and conforms; return artifact records."""
    workspace = Path(workspace)
    errors: list[str] = []
    infos: list[ArtifactInfo] = []
    ws_root = workspace.resolve()
    for out in contract.outputs:
        path = (ws_root / out.path).resolve()
        if ws_root not in path.parents and path != ws_root:
            errors.append(f"{out.artifact}: path escapes workspace: {out.path}")
            continue
        if out.multiple:
            if not path.exists():
                if out.required:
                    errors.append(f"{out.artifact}: missing output directory {out.path}")
                continue
            if not path.is_dir():
                errors.append(f"{out.artifact}: expected output directory at {out.path}")
                continue
            found = sorted(p for p in path.rglob("*") if p.is_file())
            if not found:
                if out.required:
                    errors.append(f"{out.artifact}: output directory is empty: {out.path}")
                continue
            for file_path in found:
                rel_all = file_path.resolve().relative_to(ws_root).as_posix()
                rel_in = file_path.relative_to(path).as_posix()
                size = file_path.stat().st_size
                if size == 0:
                    errors.append(f"{out.artifact}: output file is empty: {rel_all}")
                    continue
                infos.append(
                    ArtifactInfo(
                        artifact=f"{out.artifact}:{rel_in}",
                        kind=out.kind,
                        path=rel_all,
                        size_bytes=size,
                        sha256=_sha256(file_path),
                    )
                )
            continue
        if not path.is_file():
            if not out.required:
                continue
            errors.append(f"{out.artifact}: missing output file {out.path}")
            continue
        size = path.stat().st_size
        if size == 0:
            errors.append(f"{out.artifact}: output file is empty: {out.path}")
            continue
        try:
            if out.kind == "table":
                _validate_table(out, path)
            elif out.kind == "report" and path.suffix.lower() == ".json":
                _validate_json_report(out, path)
        except SkillContractError as exc:
            errors.append(str(exc))
            continue
        infos.append(
            ArtifactInfo(
                artifact=out.artifact,
                kind=out.kind,
                path=out.path,
                size_bytes=size,
                sha256=_sha256(path),
            )
        )
    if errors:
        raise SkillContractError("output contract violation:\n  - " + "\n  - ".join(errors))
    return infos


def _validate_table(out: OutputSpec, path: Path) -> None:
    columns = list(out.schema.get("columns") or [])
    types = dict(out.schema.get("types") or {})
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        try:
            header = next(reader)
        except StopIteration:
            raise SkillContractError(f"{out.artifact}: table is empty")
        missing = [c for c in columns if c not in header]
        if missing:
            raise SkillContractError(
                f"{out.artifact}: missing column(s) {missing}; header={header}"
            )
        idx = {name: header.index(name) for name in types}
        for lineno, row in enumerate(reader, start=2):
            if not row or all(not cell.strip() for cell in row):
                continue
            for name, expected in types.items():
                pos = idx[name]
                if pos >= len(row):
                    raise SkillContractError(
                        f"{out.artifact}: row {lineno} missing value for column {name!r}"
                    )
                value = row[pos].strip()
                if expected == "number":
                    if value.lower() in _NA_TOKENS:
                        continue
                    try:
                        float(value)
                    except ValueError:
                        raise SkillContractError(
                            f"{out.artifact}: column {name!r} row {lineno} "
                            f"is not numeric: {value!r}"
                        )


def _validate_json_report(out: OutputSpec, path: Path) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SkillContractError(f"{out.artifact}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillContractError(f"{out.artifact}: JSON report must be an object")
    missing = [k for k in (out.schema.get("required_keys") or []) if k not in data]
    if missing:
        raise SkillContractError(f"{out.artifact}: missing key(s) {missing}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
