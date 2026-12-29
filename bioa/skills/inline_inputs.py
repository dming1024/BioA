"""Declarative conversational (inline) input capabilities.

Skills can declare that an input accepts values pasted directly in chat via
``inputs.properties.<key>.inline`` in ``skill.md``::

    gene_list:
      type: file
      format: profile:gene_list
      inline:
        kind: identifier_list
        column: gene
        keywords: [基因名称, 基因列表, gene list]
        request_patterns: ['...']
        labels: [基因列表, gene names]
        direct_answer: "可以。..."
        hint: "请直接粘贴..."

The agent layer uses this metadata generically: request detection, parsing,
materializing a deterministic input file, and asking for a missing input are
all driven by the contract rather than hardcoded per skill.
"""

from __future__ import annotations

import csv
import hashlib
import re
from pathlib import Path
from typing import Any, Callable

from bioa.skills.contract import InputSpec, SkillContract

IdentifierParser = Callable[[str, dict[str, Any] | None], list[str] | None]

_DEFAULT_IDENTIFIER_RE = re.compile(
    r"^(?:ENS[A-Z]*G[0-9]{6,}(?:\.[0-9]+)?|[A-Za-z][A-Za-z0-9_.-]{0,24})$"
)
_DEFAULT_LABELS = (
    "基因列表", "基因名单", "基因名称", "基因名", "基因",
    "gene list", "gene names", "gene symbols", "gene symbols", "genes", "symbols",
)
_DEFAULT_STOPWORDS = frozenset(
    {
        "go", "bp", "cc", "mf", "kegg", "reactome", "hallmark", "msigdb",
        "ora", "gsea", "all", "up", "down", "demo", "csv", "tsv", "txt",
        "xlsx", "gene", "genes", "symbol", "symbols", "gene_id", "geneid",
        "gene_symbol", "genesymbol", "entrez", "entrezid", "ensembl",
        "and", "or", "the", "list", "name", "names",
        "enrich", "enrichment", "analysis", "pathway", "pathways", "p",
        "fc", "vs", "de", "deg", "na", "nan", "null",
    }
)
_DEFAULT_TRAILING_CUE_RE = re.compile(
    r"(?:做|进行|跑|用|请|帮我|分析|富集|enrich|ora|go|pathway|通路|基因集|"
    r"分析|聚类|差异|differential|plot|画图|visualize|run|analyze)",
    re.IGNORECASE,
)


def _label_regex(labels: list[str] | tuple[str, ...]) -> re.Pattern[str]:
    clean = sorted({str(label).strip() for label in labels if str(label).strip()}, key=len, reverse=True)
    if not clean:
        clean = list(_DEFAULT_LABELS)
    escaped = [re.escape(label) for label in clean]
    body = "|".join(escaped)
    return re.compile(
        r"^\s*(?:(?:我的|这些|以下|本次|我提供的|提供的)\s*)?"
        rf"(?:{body})"
        r"\s*(?:如下|是|为|有|包括|共\s*\d+\s*个)?\s*[:：=]?\s*",
        re.IGNORECASE,
    )


def parse_identifier_list(
    content: str | None, inline: dict[str, Any] | None = None
) -> list[str] | None:
    """Parse a pasted identifier list (comma/space/newline separated).

    Conservative by design: normal prose, parameter-only messages
    (e.g. ``用GO BP``), file paths and single tokens are rejected.
    """
    inline = inline or {}
    text = (content or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if text.startswith(("/", "~")) or any(
        suffix in lowered for suffix in (".csv", ".tsv", ".txt", ".xlsx", ".gmt")
    ):
        return None
    labels = inline.get("labels") or _DEFAULT_LABELS
    label_re = _label_regex(labels)
    if label_re.match(text):
        text = label_re.sub("", text, count=1).strip()
    if not text:
        return None
    if re.search(r"[一-鿿]", text):
        # Allow a trailing Chinese instruction after the identifier list
        # (e.g. "TP53, BRCA1 做富集分析"), but not Chinese prose inside tokens.
        match = re.search(r"[一-鿿]", text)
        idx = match.start() if match else -1
        prefix = text[:idx].rstrip(" \t\r\n,，;；、")
        suffix = text[idx:]
        if prefix and _DEFAULT_TRAILING_CUE_RE.search(suffix):
            text = prefix
        else:
            return None
    token_re = _DEFAULT_IDENTIFIER_RE
    pattern = inline.get("token_pattern")
    if isinstance(pattern, str) and pattern.strip():
        try:
            token_re = re.compile(pattern)
        except re.error:
            token_re = _DEFAULT_IDENTIFIER_RE
    stopwords = set(_DEFAULT_STOPWORDS)
    for extra in inline.get("stopwords") or []:
        stopwords.add(str(extra).lower())
    content_tokens = re.split(r"[\s,，;；、|/]+", text)
    genes: list[str] = []
    seen: set[str] = set()
    for raw in content_tokens:
        tok = (raw or "").strip().strip("\"'“”‘’()（）[]【】{}")
        tok = tok.rstrip(".。")
        if not tok:
            continue
        low = tok.lower()
        if low in stopwords:
            return None
        if not token_re.match(tok):
            if len(genes) >= 2 and _DEFAULT_TRAILING_CUE_RE.search(tok):
                break
            return None
        if len(tok) < 2:
            return None
        key = tok.upper() if tok.upper().startswith("ENS") else tok
        if key not in seen:
            seen.add(key)
            genes.append(tok)
    if len(genes) < 2:
        return None
    return genes


PARSERS: dict[str, IdentifierParser] = {
    "identifier_list": parse_identifier_list,
    "gene_list": parse_identifier_list,
}


def parser_kinds() -> tuple[str, ...]:
    return tuple(sorted(PARSERS))


def alternative_groups(contract: SkillContract) -> list[list[str]]:
    """Normalize ``preconditions.require_any_input`` into a list of key groups.

    Contract syntax is normally a flat list of alternatives
    (``require_any_input: [de_result, gene_list]``); nested lists are accepted
    for future multi-group declarations.
    """
    raw = (contract.preconditions or {}).get("require_any_input")
    if not isinstance(raw, (list, tuple)) or not raw:
        return []
    if all(isinstance(item, str) for item in raw):
        return [[str(item) for item in raw]]
    groups: list[list[str]] = []
    for item in raw:
        if isinstance(item, str):
            groups.append([item])
        elif isinstance(item, (list, tuple)):
            groups.append([str(key) for key in item])
    return groups


def inline_inputs(
    contract: SkillContract,
) -> list[tuple[str, InputSpec, dict[str, Any]]]:
    """Return declared inline-capable inputs as ``(key, spec, inline_raw)``."""
    items: list[tuple[str, InputSpec, dict[str, Any]]] = []
    for key, spec in contract.inputs.items():
        if isinstance(spec.inline, dict) and spec.inline.get("kind"):
            items.append((key, spec, spec.inline))
    return items


def inline_request_matches(content: str | None, inline: dict[str, Any]) -> bool:
    """True when the message asks about providing this inline input."""
    text = (content or "").strip()
    if not text:
        return False
    for pattern in inline.get("request_patterns") or []:
        try:
            if re.search(str(pattern), text, re.IGNORECASE):
                return True
        except re.error:
            continue
    keywords = [str(k) for k in (inline.get("keywords") or []) if str(k).strip()]
    lowered = text.lower()
    if any(keyword.lower() in lowered for keyword in keywords):
        # Keyword + a capability/analysis cue (avoid matching plain mentions).
        if re.search(
            r"只有|仅有|只提供|只给|没有|可以做|能做|可以分析|能不能|只用|只需|"
            r"only|just|without|\bcan\b",
            lowered,
        ):
            return True
    return False


def find_inline_capability_request(
    content: str | None, registry: Any
) -> list[tuple[str, str, dict[str, Any]]]:
    """Find ``(skill, input_key, inline_spec)`` matching a capability request."""
    matches: list[tuple[str, str, dict[str, Any]]] = []
    if registry is None:
        return matches
    for name in registry.names():
        try:
            contract = registry.get(name)
        except Exception:
            continue
        for key, _spec, inline in inline_inputs(contract):
            if inline_request_matches(content, inline):
                matches.append((name, key, inline))
    return matches


def parse_inline_input(
    kind: str, content: str | None, inline: dict[str, Any] | None = None
) -> list[str] | None:
    parser = PARSERS.get(str(kind or "").strip())
    if parser is None:
        return None
    return parser(content, inline)


def find_inline_payloads(
    content: str | None, contract: SkillContract
) -> list[tuple[str, InputSpec, dict[str, Any], list[str]]]:
    """Parse pasted inline values for every inline-capable input of a contract."""
    payloads: list[tuple[str, InputSpec, dict[str, Any], list[str]]] = []
    for key, spec, inline in inline_inputs(contract):
        values = parse_inline_input(str(inline.get("kind")), content, inline)
        if values:
            payloads.append((key, spec, inline, values))
    return payloads


def tokens_look_structured(values: list[str]) -> bool:
    """Heuristic that pasted tokens look like identifiers (for contextless routing)."""
    if len(values) < 2:
        return False
    with_digit = sum(
        1 for t in values if re.search(r"\d", t) or t.upper().startswith("ENS")
    )
    uppercase = sum(
        1 for t in values if t.upper() == t and any(c.isalpha() for c in t)
    )
    return with_digit >= 1 or uppercase >= max(2, int(0.8 * len(values)))


def inline_mentions(content: str | None, inline: dict[str, Any]) -> bool:
    text = (content or "").lower()
    return any(
        str(keyword).lower() in text
        for keyword in (inline.get("keywords") or [])
        if str(keyword).strip()
    )


def _column_name(input_key: str, spec: InputSpec, inline: dict[str, Any]) -> str:
    raw = inline.get("column")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    fmt = (spec.format or "").strip()
    profile_name = fmt.split(":", 1)[1].strip() if fmt.startswith("profile:") else fmt
    if profile_name:
        try:
            from bioa.data.profiles import get_profile

            profile = get_profile(profile_name)
            required = (profile.schema or {}).get("required_columns") or []
            if required:
                return str(required[0])
        except Exception:
            pass
    return input_key


def materialize_inline_input(
    *,
    data_dir: str | Path,
    project_id: str,
    input_key: str,
    spec: InputSpec,
    inline: dict[str, Any],
    values: list[str],
) -> Path:
    """Write pasted values to a deterministic project-owned input file."""
    target_dir = (Path(data_dir) / "workspaces" / project_id / "inputs").resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(
        ("\n".join([input_key, *values])).encode("utf-8")
    ).hexdigest()[:12]
    path = target_dir / f"{input_key}_{digest}.csv"
    if not path.exists():
        column = _column_name(input_key, spec, inline)
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow([column])
            for value in values:
                writer.writerow([value])
    return path


def inline_missing_question(
    contract: SkillContract, missing_groups: list[list[str]]
) -> str | None:
    """Build a generic clarification prompt from inline input metadata."""
    for group in missing_groups:
        inline_specs = []
        for key in group:
            spec = contract.inputs.get(key)
            if spec is not None and isinstance(spec.inline, dict):
                inline_specs.append(spec.inline)
        if not inline_specs:
            continue
        for inline in inline_specs:
            parts = [
                str(inline.get("direct_answer") or "").strip(),
                str(inline.get("hint") or "").strip(),
            ]
            text = " ".join(part for part in parts if part)
            if text:
                return text
    return None
