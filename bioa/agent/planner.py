"""LLM-backed intent understanding and parameter extraction for project chat.

Primary path: native OpenAI-compatible tool/function calling. Each skill's
``skill.md`` frontmatter is converted into a function schema automatically
(``app.agent.tooling``), plus built-in ``answer_question`` and
``cancel_pending_analysis`` tools. Arguments returned by the model are validated
against the deterministic skill contract and grounded (explicit vs inferred).

Fallbacks (each explicitly noted, never silent):
1. legacy strict-JSON planning via ``complete_json`` for providers/models that
   do not support tool calling;
2. deterministic rule planning via ``app.agent.rules`` when the LLM is disabled
   or both LLM paths fail.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from bioa.agent.extract import FieldPatch
from bioa.agent.context_compression import compact_memory, compress_recent_messages
from bioa.agent.grounding import sanitize_answer, validate_grounded_answer
from bioa.agent.llm import LLMError, LLMProvider
from bioa.agent.style import has_style_cue
from bioa.agent.rules import (
    ProjectExtraction,
    detect_skill,
    is_informational_question,
    ordered_contrast_from_text,
    rule_extract_project,
    rule_project_extraction,
    strip_fence,
)
from bioa.agent.tooling import (
    ANSWER_QUESTION_TOOL,
    CANCEL_PENDING_TOOL,
    DEFAULT_TOOL_TOP_K,
    INSTALL_R_PACKAGE_TOOL,
    TOOL_SYSTEM_PROMPT,
    build_tool_definitions,
)
from bioa.execution.discovery import find_mentioned_file
from bioa.execution.file_preview import preview_file
from bioa.execution.preflight import profile_input, resolve_profile
from bioa.execution.r_packages import (
    detect_r_package_request,
    normalize_package_names,
)
from bioa.skills.contract import (
    SkillContract,
    SkillContractError,
    check_param_value,
    path_matches_input_spec,
)
from bioa.skills.inline_inputs import find_inline_capability_request
from bioa.skills.registry import SkillRegistry

_ALLOWED_INTENTS = {
    "run_analysis", "next_step", "modify_analysis", "question", "cancel",
    "install_r_package", "unclear",
}
_ALLOWED_STATUSES = ("user_confirmed", "agent_inferred")
_PLAN_ERRORS = (
    LLMError,
    ValueError,
    TypeError,
    AttributeError,
    json.JSONDecodeError,
    NotImplementedError,
)

SYSTEM_PROMPT = (
    "You are the planning component of a conversational scientific data-analysis "
    "agent. Interpret the user's request using the project memory, recent "
    "conversation, discovered local files, upstream artifacts and available "
    "skills. Reply with STRICT JSON only (no prose, no fences) matching:\n"
    '{"intent": "run_analysis"|"next_step"|"modify_analysis"|"question"|"cancel"|"install_r_package"|"unclear", '
    '"skill": <string|null>, '
    '"r_packages": [<string>], '
    '"inputs": [{"key": <string>, "value": <string>, "status": "user_confirmed"|"agent_inferred", "evidence": <string>}], '
    '"params": [{"key": <string>, "value": <any>, "status": "user_confirmed"|"agent_inferred", "evidence": <string>}], '
    '"answer": <string|null>}\n'
    "Rules:\n"
    "- If the user asks to install one or more R packages (e.g. '安装 R 包 pROC'), "
    "use intent 'install_r_package', put the package names in 'r_packages', and "
    "leave skill null.\n"
    "- Use only skill names and input/param keys present in the skills catalog.\n"
    "- Each skill includes an 'instructions' field from its skill.md; follow its "
    "trigger, clarification and parameter guidance when planning.\n"
    "- For inputs, value must be an absolute path, a filename/relative path from the "
    "discovered files, or an artifact reference 'latest:<artifact_name>' when an "
    "upstream artifact satisfies that input (e.g. de_result from a previous step). "
    "Discovered files can have arbitrary names: use each file's name and column "
    "headers to map it to the right input semantically rather than relying only on "
    "filename keywords. If the user explicitly names a file, use exactly that "
    "file for the matching input and do not substitute another file.\n"
    "- Mark status 'user_confirmed' only for values the user explicitly stated in "
    "this or earlier turns; use 'agent_inferred' for inferred values.\n"
    "- For questions, put the answer in 'answer' based only on memory/results/file "
    "previews; never invent numbers or results that are not present in the provided "
    "context. Use artifact_previews (e.g. top rows of de_result) to answer questions "
    "like '哪些基因显著上调/下调'; if no result exists yet, say so and suggest the "
    "skill to run. Do NOT choose an analysis skill just to answer an informational "
    "question about existing results; conversely, requests like '看看数据质量' or "
    "'帮我看看数据质量怎么样' ARE requests to run QC and should choose explore_data.\n"
    "- If the user asks to view/inspect/show a file (its columns, rows, sample groups, "
    "contents), use intent 'question' and answer from the file preview in "
    "discovered_files; do NOT propose an analysis skill unless the user also asks to "
    "run an analysis.\n"
    "- If the user is continuing a previous analysis (e.g. enrichment of the previous "
    "DE result, rerun with another method/threshold), prefer next_step/modify_analysis "
    "and reuse memory/artifacts.\n"
    "- If a skill input declares inline/pasted input support (see the skill "
    "instructions), accept that simpler input directly instead of requiring an "
    "upstream artifact; never silently reuse an older artifact when the user says "
    "they only have the simpler input. For example, gene-list-only ORA uses "
    "enrichment_analysis input 'gene_list' rather than an earlier de_result.\n"
    "- For visualization style requests (theme/style/palette/font/label rotation/"
    "grid/figure size/highlight genes), choose the plotting skill that produced "
    "the figure (or the last figure-producing skill) and set only the changed "
    "`style` sub-fields and/or `highlight_genes`; analysis inputs/params are "
    "inherited automatically.\n"
    "- If the user asks for a figure/result already present in artifact_previews "
    "(e.g. volcano from a completed differential_expression), answer with its path "
    "and do not rerun an analysis skill unless parameters/method should change.\n"
    "- Answer in the same language as the user's message."
)


def _incompatible_input_reason(
    contract: SkillContract, key: str, path: str | Path
) -> str | None:
    """Return why ``path`` cannot serve as ``key`` for this skill, or None.

    Only *blocked* profile results are rejected here; adaptable files are left
    for the pre-flight adaptation pipeline.
    """
    spec = contract.inputs.get(key)
    if spec is None or resolve_profile(spec) is None:
        return None
    if not Path(path).exists():
        return None
    if not path_matches_input_spec(spec, path):
        if spec.kind == "directory":
            return "expected a directory of expression files"
        if spec.kind == "file":
            return "expected a file"
    try:
        profile = profile_input(path, spec)
    except Exception:
        return None
    if profile.get("status") != "blocked":
        # Schema-level role mismatch: a differential-expression result table
        # must never be accepted as a raw counts/expression matrix.
        target_profile = resolve_profile(spec)
        observed = profile.get("observed") or {}
        obs_cols = {
            str(c).strip().lower()
            for c in (observed.get("columns") or profile.get("sample_names") or [])
        }
        de_markers = {"logfc", "log2foldchange", "pvalue", "padj", "fdr"}
        if (
            target_profile in ("counts_matrix", "expression_matrix")
            and len(obs_cols & de_markers) >= 2
        ):
            return "table looks like a differential-expression result (logFC/pvalue/padj), not a counts matrix"
        return None
    # Data-quality defects (missing values, duplicate samples, blank groups)
    # belong to the chosen input file and should be reported against that exact
    # file by input validation; they must not trigger substituting another
    # file from the same directory.
    tolerated = {
        "missing_expression_values", "duplicate_gene_ids", "empty_gene_id",
        "empty_sample_id", "empty_sample_name", "duplicate_sample_ids",
        "blank_group_rows", "missing_sample_column", "missing_group_column",
    }
    messages = [
        str(issue.get("message"))
        for issue in profile.get("issues") or []
        if issue.get("severity") == "block"
        and str(issue.get("code")) not in tolerated
    ]
    return "; ".join(messages[:2]) if messages else None


def _prefer_user_named_file(
    contract: SkillContract,
    key: str,
    candidate_path: str | None,
    content: str | None,
    files: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Prefer a file explicitly named by the user over an LLM substitute.

    When the user names an existing discovered file in the message but the
    LLM maps the input to a different file in the same directory, resolve the
    ambiguity deterministically if exactly one mentioned file is compatible
    with the input slot.
    """
    if not candidate_path or not content or not files:
        return None
    chosen_name = Path(str(candidate_path)).name.lower()
    content_low = content.lower()
    if chosen_name in content_low:
        return None
    matches: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in files:
        name = str(item.get("name") or Path(str(item.get("path", ""))).name)
        if not name or name.lower() not in content_low:
            continue
        path = str(item.get("path") or "")
        if not path or Path(path).name.lower() == chosen_name:
            continue
        if path in seen:
            continue
        spec = contract.inputs.get(key)
        if spec is None:
            continue
        reason = _incompatible_input_reason(contract, key, path)
        if reason:
            continue
        prof = profile_input(path, spec)
        blocked_codes = {
            str(issue.get("code"))
            for issue in prof.get("issues") or []
            if issue.get("severity") == "block"
        }
        # Data-quality defects (e.g. a missing expression value) still identify
        # the right file; structural mismatches mean it belongs to another slot.
        structural = {
            "non_numeric_values", "no_sample_columns", "not_matrix",
            "missing_sample_group_columns", "missing_sample_column",
            "missing_group_column", "empty_file", "read_error", "invalid_metadata",
        }
        if blocked_codes & structural:
            continue
        seen.add(path)
        matches.append(item)
    if len(matches) == 1:
        return matches[0]
    return None


def skill_catalog(
    registry: SkillRegistry,
    *,
    include_instructions: bool = True,
    instructions_max_chars: int | None = None,
) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for name in registry.names():
        contract = registry.get(name)
        item: dict[str, Any] = {
            "name": contract.name,
            "version": contract.version,
            "description": contract.description,
            "inputs": [
                {
                    "key": key,
                    "required": spec.required,
                    "description": spec.description,
                }
                for key, spec in contract.inputs.items()
            ],
            "params": [
                {
                    "key": key,
                    "type": spec.type,
                    "required": spec.required,
                    "default": spec.default,
                    "enum": list(spec.enum) if spec.enum else None,
                    "description": spec.description,
                    **(
                        {
                            "properties": {
                                sub_key: {
                                    "type": sub.type,
                                    "default": sub.default,
                                    "enum": list(sub.enum) if sub.enum else None,
                                    "description": sub.description,
                                }
                                for sub_key, sub in spec.properties.items()
                            }
                        }
                        if spec.properties
                        else {}
                    ),
                }
                for key, spec in contract.params.items()
            ],
            "outputs": [
                {"artifact": out.artifact, "kind": out.kind}
                for out in contract.outputs
            ],
        }
        if include_instructions:
            limit = instructions_max_chars or 6000
            item["instructions"] = contract.instructions[:limit]
        catalog.append(item)
    return catalog


def _compact_skill_catalog(
    registry: SkillRegistry, *, include_instructions: bool
) -> list[dict[str, Any]]:
    """Token-efficient skill catalog for the planning prompt.

    Native tool schemas already carry full parameter schemas; the payload
    catalog only needs names/descriptions and short parameter summaries.
    """
    items: list[dict[str, Any]] = []
    for name in registry.names():
        contract = registry.get(name)
        item: dict[str, Any] = {
            "name": contract.name,
            "description": contract.description.strip()[:500],
            "inputs": [
                {
                    "key": key,
                    "required": spec.required,
                    "format": spec.format,
                    "description": (spec.description or "")[:180],
                }
                for key, spec in contract.inputs.items()
            ],
            "params": [
                {
                    "key": key,
                    "type": spec.type,
                    "required": spec.required,
                    "default": spec.default,
                    "enum": list(spec.enum) if spec.enum else None,
                    "description": (spec.description or "")[:140],
                }
                for key, spec in contract.params.items()
            ],
            "outputs": [o.artifact for o in contract.outputs],
        }
        if include_instructions:
            item["instructions"] = contract.instructions[:1200]
        items.append(item)
    return items


def _artifact_grounds_input(
    value: str, key: str, artifacts: dict[str, dict[str, Any]]
) -> str | None:
    """Return matched artifact label when ``value`` refers to a project artifact."""
    if value.startswith(("latest:", "artifact:")):
        return value
    if not artifacts:
        return None
    name = Path(value).name.lower()
    for artifact_name, entry in artifacts.items():
        path = str(entry.get("path") or "")
        if not path:
            continue
        if value == path or Path(path).name.lower() == name:
            return artifact_name
    if key in artifacts and value in (key, f"latest:{key}"):
        return key
    return None


_ARTIFACT_ALIAS_GROUPS = (
    ("gsea", ("gsea", "预排序", "prerank")),
    ("enrichment", ("富集", "enrich", "通路", "pathway", "go ") ),
    ("de", ("差异", "基因", "上调", "下调", "显著", "火山", "volcano", "de_result")),
    ("cluster", ("聚类", "cluster", "相关", "correlation", "离群", "outlier", "热图", "heatmap")),
    ("qc", ("质控", "qc", "质量", "离群", "outlier", "pca")),
    ("viz", ("top", "条形图", "画图", "可视化", "plot", "图")),
)


def _artifact_relevance(name: str, content: str | None) -> int:
    text = (content or "").lower()
    if not text:
        return 0
    lname = name.lower()
    score = 0
    for group, keywords in _ARTIFACT_ALIAS_GROUPS:
        if not any(kw in text for kw in keywords):
            continue
        if group == "gsea" and lname.startswith("gsea"):
            score += 10
        elif group == "enrichment" and lname.startswith("enrichment"):
            score += 8
        elif group == "de" and (lname.startswith("de_") or lname == "volcano"):
            score += 8
        elif group == "cluster" and ("cluster" in lname or "correlation" in lname):
            score += 8
        elif group == "qc" and (lname.startswith("qc") or lname == "sample_qc" or lname == "pca"):
            score += 6
        elif group == "viz" and (lname.startswith("top_genes") or lname == "volcano"):
            score += 6
    return score


def _artifact_preview_entries(
    memory: dict[str, Any],
    content: str | None = None,
    *,
    max_artifacts: int = 10,
    max_rows: int = 10,
) -> list[dict[str, Any]]:
    """Bounded previews of the latest project artifacts for question answering."""
    candidates: list[dict[str, Any]] = []
    for key, value in memory.items():
        if key.startswith("latest_artifact:") and isinstance(value, dict):
            candidates.append(value)
    last = memory.get("last_artifacts")
    if isinstance(last, dict):
        for value in last.values():
            if isinstance(value, dict):
                candidates.append(value)
    # Drop duplicates and normalized input artifacts (not analysis results).
    unique: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in candidates:
        name = item.get("artifact")
        if not isinstance(name, str) or not name or name in seen_names:
            continue
        if name.startswith("normalized:"):
            continue
        seen_names.add(name)
        unique.append(item)
    unique.sort(key=lambda item: -_artifact_relevance(str(item.get("artifact")), content))
    entries: list[dict[str, Any]] = []
    for item in unique[:max_artifacts]:
        name = str(item.get("artifact"))
        path = item.get("path")
        if not isinstance(path, str) or not Path(path).is_file():
            continue
        entry: dict[str, Any] = {
            "artifact": name,
            "kind": item.get("kind"),
            "path": path,
        }
        try:
            pv = preview_file(path, max_rows=max_rows, max_cols=10)
            for field in (
                "columns", "n_columns", "n_rows", "preview_rows",
                "column_stats", "preview_lines", "note",
            ):
                if field in pv and pv.get(field) not in (None, []):
                    entry[field] = pv[field]
        except Exception:
            pass
        entries.append(entry)
    return entries


def _discovered_file_entries(
    files: list[dict[str, Any]],
    content: str | None,
    *,
    max_previews: int = 6,
) -> list[dict[str, Any]]:
    """Build discovered-file entries; attach bounded previews to key files."""
    text = (content or "").lower()
    referenced = [f for f in files if f.get("name", "").lower() in text]
    chosen: list[dict[str, Any]] = list(referenced[:max_previews])
    for f in files:
        if len(chosen) >= max_previews:
            break
        if f not in chosen:
            chosen.append(f)
    chosen_paths = {f.get("path") for f in chosen}
    entries: list[dict[str, Any]] = []
    for f in files:
        entry: dict[str, Any] = {
            "rel_path": f["rel_path"],
            "name": f["name"],
            "role": f["role"],
            "suffix": f["suffix"],
            "columns": f.get("columns", []),
        }
        if f.get("path") in chosen_paths:
            try:
                pv = preview_file(f["path"], max_rows=3, max_cols=8)
                entry["preview"] = {
                    key: pv.get(key)
                    for key in (
                        "kind", "columns", "n_columns", "n_rows",
                        "preview_rows", "column_stats", "note",
                    )
                    if key in pv and pv.get(key) not in (None, [])
                }
            except Exception:
                pass
        entries.append(entry)
    return entries


def _visual_metadata(memory: dict[str, Any]) -> dict[str, Any]:
    """Compact per-skill visualization metadata for multi-turn style refinement."""
    out: dict[str, Any] = {}
    for skill in sorted(
        {key.split(":", 1)[1] for key in memory if key.startswith("summary:")}
    ):
        summary = memory.get(f"summary:{skill}")
        if not isinstance(summary, dict):
            continue
        entry: dict[str, Any] = {}
        if isinstance(summary.get("style"), dict):
            entry["style"] = summary["style"]
        if isinstance(summary.get("figures"), list):
            entry["figures"] = summary["figures"]
        if summary.get("highlight_genes"):
            entry["highlight_genes"] = summary["highlight_genes"]
        for key in ("top_genes", "top_gene", "n_significant", "n_plotted",
                    "padj_min", "top_n"):
            if summary.get(key) is not None:
                entry[key] = summary[key]
        if entry:
            out[skill] = entry
    return out


def build_llm_payload(
    *,
    content: str | None,
    action: str,
    attachments: dict[str, str],
    pending: dict[str, Any] | None,
    registry: SkillRegistry,
    memory: dict[str, Any],
    files: list[dict[str, Any]],
    recent_messages: list[dict[str, str]],
    include_instructions: bool = True,
) -> str:
    compact_recent, conversation_digest = compress_recent_messages(recent_messages)
    payload: dict[str, Any] = {
        "user_message": content or "",
        "action": action,
        "attachments": attachments,
        "pending_proposal": pending,
        "project_memory": compact_memory(memory),
        "visual_metadata": _visual_metadata(memory),
        "artifact_previews": _artifact_preview_entries(memory, content),
        "discovered_files": _discovered_file_entries(files, content),
        "recent_messages": compact_recent,
    }
    if conversation_digest:
        payload["conversation_digest"] = conversation_digest
    if include_instructions:
        # Legacy JSON planning receives no native tool schemas, so include a
        # compact skill catalog; native tool planning passes schemas via the
        # API ``tools`` field instead.
        payload["skills"] = _compact_skill_catalog(
            registry, include_instructions=True
        )
    return json.dumps(payload, ensure_ascii=False, default=str)


def _normalise_items(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [
            {"key": k, "value": v, "status": "user_confirmed"}
            for k, v in raw.items()
        ]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _normalise_input_value(
    value: str, key: str, artifacts: dict[str, dict[str, Any]]
) -> str:
    stripped = value.strip()
    if stripped.startswith(("artifact:", "latest:")):
        return stripped
    if stripped in artifacts and (stripped == key or key == "de_result"):
        return f"latest:{stripped}"
    return stripped


def _token_in_text(token: str, text: str) -> bool:
    token = token.strip().lower()
    if not token:
        return False
    if re.fullmatch(r"[a-z0-9_.+/-]+", token):
        pattern = rf"(?<![a-z0-9_]){re.escape(token)}(?![a-z0-9_])"
        return re.search(pattern, text) is not None
    return token in text


def _value_in_text(value: Any, content: str | None) -> bool:
    text = (content or "").lower()
    if not text:
        return False
    if isinstance(value, bool):
        token = "true" if value else "false"
        return _token_in_text(token, text) or _token_in_text(str(value), text)
    if isinstance(value, (int, float)):
        shown = str(value)
        compact = shown.rstrip("0").rstrip(".") if "." in shown else shown
        return _token_in_text(shown, text) or (
            bool(compact) and _token_in_text(compact, text)
        )
    shown = str(value).strip().lower()
    if not shown:
        return False
    if _token_in_text(shown, text):
        return True
    if "_vs_" in shown:
        parts = [p for p in shown.split("_vs_") if p]
        return bool(parts) and all(_token_in_text(part, text) for part in parts)
    return False


def _ground_param_status(value: Any, content: str | None) -> str:
    return "user_confirmed" if _value_in_text(value, content) else "agent_inferred"


def _ground_input_status(
    key: str,
    raw_value: str,
    content: str | None,
    attachments: dict[str, str],
) -> str:
    if key in attachments:
        return "user_confirmed"
    text = (content or "")
    lowered = text.lower()
    if raw_value in text or Path(raw_value).name in text:
        return "user_confirmed"
    if raw_value.startswith(("latest:", "artifact:")):
        ref = raw_value.split(":", 1)[1].strip().lower()
        if ref and ref in lowered:
            return "user_confirmed"
        if any(
            token in lowered
            for token in (
                "结果", "result", "上一步", "上一个", "上次", "上面",
                "刚才", "之前", "继续", "previous", "last", "latest",
            )
        ):
            return "user_confirmed"
    return "agent_inferred"


def _contrast_tokens(value: str) -> tuple[str, str] | None:
    if not isinstance(value, str) or "_vs_" not in value:
        return None
    left, right = value.split("_vs_", 1)
    norm = lambda text: re.sub(r"[\s_./-]+", "", text.strip().lower())
    return norm(left), norm(right)


def _apply_ordered_contrast(
    value: Any,
    contract: SkillContract,
    content: str | None,
    notes: list[str],
) -> tuple[Any, str | None]:
    """Correct an LLM contrast whose order contradicts the user's wording."""
    if "contrast" not in contract.params or not content:
        return value, None
    ordered = ordered_contrast_from_text(content)
    if ordered is None:
        return value, None
    rule_value, evidence = ordered
    spec = contract.params["contrast"]
    try:
        check_param_value(spec, rule_value)
    except SkillContractError:
        return value, None
    llm_parts = _contrast_tokens(str(value))
    rule_parts = _contrast_tokens(rule_value)
    if (
        llm_parts is not None
        and rule_parts is not None
        and llm_parts != rule_parts
        and set(llm_parts) == set(rule_parts)
    ):
        notes.append(
            f"corrected contrast order from user wording: {value!r} -> {rule_value!r}"
        )
        return rule_value, f"ordered contrast in user message: {evidence}"
    return value, None


_DIRECT_QUESTION_PROMPT = (
    "You answer the user's question about the project. Use ONLY the provided "
    "project_memory, artifact_previews, discovered_files previews, "
    "recent_messages and pending_proposal. Never invent numbers, gene names, "
    "pathways or results that are not present in the provided context. If the "
    "preview only shows a subset, say so and point to the artifact path. "
    "If no relevant analysis result exists yet, say so and suggest which skill "
    "to run instead of inventing values. "
    "Answer in the same language as the user's question, concisely."
)


def _answer_question_directly(provider: Any, payload: str) -> str | None:
    if provider is None or not callable(getattr(provider, "complete_with_tools", None)):
        return None
    try:
        from bioa.agent.tooling import builtin_tool_schemas

        tools = [
            t for t in builtin_tool_schemas()
            if t["function"]["name"] == ANSWER_QUESTION_TOOL
        ]
        if not tools:
            return None
        response = provider.complete_with_tools(
            _DIRECT_QUESTION_PROMPT, payload, tools, tool_choice="auto"
        )
    except Exception:
        return None
    for call in response.tool_calls or []:
        if call.name == ANSWER_QUESTION_TOOL:
            answer = call.arguments.get("answer")
            if isinstance(answer, str) and answer.strip():
                return answer.strip()
        else:
            # A non-answer tool call is not a valid answer; ignore it.
            continue
    content = (response.content or "").strip()
    return content or None


def high_confidence_rule_skill(
    content: str | None, registry: SkillRegistry
) -> tuple[str | None, str | None]:
    """Return a deterministic high-confidence rule skill and its evidence.

    Deterministic rules are authoritative when they carry unambiguous signals:
    an explicit skill name, an explicit contrast specification, an explicit
    DE method keyword, or a specific deterministic skill trigger (excluding
    pure style-refinement requests).
    """
    text = content or ""
    if not text.strip():
        return None, None
    lowered = text.lower()
    for name in sorted(registry.names(), key=len, reverse=True):
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text):
            return name, f"explicit skill name {name!r}"
    if "differential_expression" in registry:
        try:
            from bioa.agent.rules import _CN_CONTRAST_RE, _CONTRAST_RE

            if (
                _CONTRAST_RE.search(text)
                or _CN_CONTRAST_RE.search(text)
                or ordered_contrast_from_text(text)
            ):
                return "differential_expression", "explicit contrast specification"
        except Exception:
            pass
        if re.search(
            r"(?<![A-Za-z0-9])(deseq2|edger|limma)(?![A-Za-z0-9])", lowered
        ) and not (has_style_cue(text) and "differential" not in lowered and "差异" not in text):
            return "differential_expression", "explicit DE method keyword"
    if has_style_cue(text):
        # Style-only refinements rely on pending/last skill context, not a new
        # keyword-based route.
        explicit_style = any(
            k in lowered for k in ("比较", "对比", "compare", "差异", "differential")
        )
        if not explicit_style:
            return None, None
    try:
        detected = detect_skill(text, registry)
    except Exception:
        detected = None
    if detected and not is_informational_question(text, registry=registry):
        return detected, "deterministic skill trigger"
    return None, None


def _reconcile_rule_conflict(
    *,
    content: str | None,
    skill_name: str | None,
    inputs: list[FieldPatch],
    params: list[FieldPatch],
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    notes: list[str],
    explicit: str | None,
    pending_skill: str | None = None,
) -> tuple[str | None, list[FieldPatch], list[FieldPatch]]:
    if explicit is not None or not skill_name:
        return skill_name, inputs, params
    if skill_name == "visualize_de" and skill_name in registry:
        # Preserve deterministic presentation cues (literal title, plot type,
        # explicit label count) even when the LLM omitted them as tool args.
        rule_contract = registry.get(skill_name)
        _ri, r_params, _rn = rule_extract_project(content, rule_contract, files)
        have = {p.key for p in params}
        for patch in r_params:
            if patch.key in ("title", "plot_type", "top_n") and patch.key not in have:
                params.append(patch)
    rule_skill, reason = high_confidence_rule_skill(content, registry)
    if not rule_skill or rule_skill == skill_name or rule_skill not in registry:
        return skill_name, inputs, params
    if (
        pending_skill
        and skill_name == pending_skill
        and reason == "deterministic skill trigger"
    ):
        # User is modifying/continuing the pending skill; a generic keyword
        # must not hijack the selected tool.
        return skill_name, inputs, params
    if (
        rule_skill == "enrichment_analysis"
        and reason == "deterministic skill trigger"
        and skill_name == "differential_expression"
    ):
        low = (content or "").lower()
        mentions_rna = bool(re.search(r"\brna\b|rna[- ]?seq|转录组|测序|表达", low))
        mentions_existing_de = bool(re.search(
            r"差异结果|差异表达结果|de_result|结果表|差异基因表|deg\b|已做差异|做完差异|已有差异",
            low,
        ))
        if mentions_rna and not mentions_existing_de:
            # A generic "通路/pathway" word in an upstream RNA request must not
            # override the LLM's workflow-entry choice (e.g. differential
            # expression first, enrichment after DE exists).
            notes.append(
                "kept LLM tool 'differential_expression' over generic enrichment "
                "trigger (no existing DE result mentioned)"
            )
            return skill_name, inputs, params
    rule_contract = registry.get(rule_skill)
    r_inputs, r_params, r_notes = rule_extract_project(
        content, rule_contract, files
    )
    notes.append(
        f"reconciled LLM tool {skill_name!r} with high-confidence deterministic rule "
        f"{rule_skill!r} ({reason})"
    )
    notes.extend(r_notes)
    return rule_skill, list(r_inputs), list(r_params)


def _sanitize_answer_with_note(
    answer: str,
    payload: str,
    *,
    content: str | None,
    memory: dict[str, Any],
    notes: list[str],
) -> str:
    sanitized, grounded, violations = sanitize_answer(
        answer, payload, content=content, memory=memory
    )
    if not grounded:
        notes.append(
            "grounded answer validation replaced ungrounded claims: "
            + "; ".join(violations[:6])
        )
    return sanitized


def _plan_with_tools(
    content: str | None,
    *,
    action: str,
    attachments: dict[str, str],
    pending: dict[str, Any] | None,
    registry: SkillRegistry,
    memory: dict[str, Any],
    files: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
    recent_messages: list[dict[str, str]],
    provider: LLMProvider,
    explicit_skill: str | None,
) -> ProjectExtraction:
    explicit = explicit_skill if explicit_skill in registry else None
    # Keep handoff successors / pending skill / explicitly named skills in
    # the native tool shortlist so multi-turn "继续" flows do not call a
    # registered skill that was omitted by the top-k retriever.
    extra_skills: set[str] = set()
    if pending and pending.get("skill") in registry:
        extra_skills.add(str(pending["skill"]))
    last_skill = memory.get("last_skill") if isinstance(memory, dict) else None
    if isinstance(last_skill, str) and last_skill in registry:
        for handoff in getattr(registry.get(last_skill), "handoff", ()) or ():
            target = getattr(handoff, "skill", None)
            if target in registry:
                extra_skills.add(target)
    lowered_content = (content or "").lower()
    for name in registry.names():
        if name.lower() in lowered_content:
            extra_skills.add(name)
    tools = build_tool_definitions(
        registry,
        explicit_skill=explicit,
        query=content,
        top_k=DEFAULT_TOOL_TOP_K,
        include_skills=extra_skills,
    )
    payload = build_llm_payload(
        content=content,
        action=action,
        attachments=attachments,
        pending=pending,
        registry=registry,
        memory=memory,
        files=files,
        recent_messages=recent_messages,
        include_instructions=False,
    )
    offered_names = {
        str(t.get("function", {}).get("name"))
        for t in tools
        if isinstance(t, dict)
    }
    response = provider.complete_with_tools(
        TOOL_SYSTEM_PROMPT, payload, tools, tool_choice="auto"
    )
    calls = list(response.tool_calls or [])
    notes: list[str] = []
    if not calls:
        text = (response.content or "").strip()
        if text:
            safe_text = _sanitize_answer_with_note(
                text, payload, content=content, memory=memory, notes=notes
            )
            return ProjectExtraction(
                intent="question",
                skill=pending["skill"] if pending else None,
                answer=safe_text,
                degraded=not validate_grounded_answer(text, payload)[0],
                note="; ".join(
                    ["LLM answered without a tool call", *notes]
                ),
                llm_intent=True,
            )
        raise LLMError("LLM returned no tool call and no content")
    if len(calls) > 1:
        extras = [
            c
            for c in calls[1:]
            if c.name in offered_names and c.name in registry
        ]
        if extras:
            notes.append(
                f"multiple analysis tool calls detected: {', '.join(c.name for c in calls[:1] + extras)}"
            )
        else:
            notes.append(f"ignored {len(calls) - 1} extra tool call(s)")
    extra_extractions: list[ProjectExtraction] = []
    if len(calls) > 1:
        for extra_call in calls[1:]:
            if extra_call.name not in offered_names or extra_call.name not in registry:
                continue
            extra_ex = rule_project_extraction(
                content,
                registry=registry,
                pending=None,
                last_skill=None,
                files=files,
                explicit_skill=extra_call.name,
            )
            extra_ex.intent = "run_analysis"
            extra_extractions.append(extra_ex)
    call = calls[0]

    if call.name == ANSWER_QUESTION_TOOL:
        inline_matches = find_inline_capability_request(content, registry)
        if inline_matches:
            matched_skill = inline_matches[0][0]
            notes.append(
                f"inline-input capability request routed to {matched_skill} instead of "
                "answer_question"
            )
            return ProjectExtraction(
                intent="run_analysis",
                skill=matched_skill,
                degraded=False,
                note="; ".join(notes),
                llm_intent=True,
            )
        answer = call.arguments.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            answer = (response.content or "").strip() or None
        if not answer:
            raise ValueError("answer_question tool call missing 'answer'")
        was_grounded = validate_grounded_answer(answer.strip(), payload)[0]
        safe_answer = _sanitize_answer_with_note(
            answer.strip(), payload, content=content, memory=memory, notes=notes
        )
        return ProjectExtraction(
            intent="question",
            skill=pending["skill"] if pending else None,
            answer=safe_answer,
            degraded=not was_grounded,
            note="; ".join(notes) if notes else None,
            llm_intent=True,
        )

    if call.name == CANCEL_PENDING_TOOL:
        return ProjectExtraction(
            intent="cancel",
            skill=pending["skill"] if pending else None,
            degraded=False,
            note="; ".join(notes) if notes else None,
            llm_intent=True,
        )

    if call.name == INSTALL_R_PACKAGE_TOOL:
        raw_packages = (
            call.arguments.get("packages")
            or call.arguments.get("package")
            or call.arguments.get("names")
        )
        packages = normalize_package_names(raw_packages)
        if not packages:
            detected = detect_r_package_request(content)
            packages = list(detected or [])
        if not packages:
            raise ValueError(
                "install_r_package tool call missing valid 'packages'"
            )
        return ProjectExtraction(
            intent="install_r_package",
            skill=None,
            install_packages=packages,
            degraded=False,
            note="; ".join(notes) if notes else None,
            llm_intent=True,
        )

    has_project_results = bool(artifacts) or any(
        key.startswith(("latest_artifact:", "summary:", "last_summary"))
        for key in memory
    )
    if (
        explicit is None
        and has_project_results
        and is_informational_question(content, registry=registry)
        and call.name in registry
    ):
        # The model misrouted a pure informational question into a skill tool;
        # answer it from the provided previews instead of proposing an analysis.
        answer = _answer_question_directly(provider, payload)
        if answer is None:
            from bioa.agent.interpret import deterministic_answer

            answer = deterministic_answer(content, memory, project_name="项目")
        notes.append(
            f"LLM called skill tool {call.name!r} for an informational question; "
            "answered directly instead"
        )
        safe_answer = _sanitize_answer_with_note(
            answer, payload, content=content, memory=memory, notes=notes
        )
        return ProjectExtraction(
            intent="question",
            skill=pending["skill"] if pending else None,
            answer=safe_answer,
            degraded=False,
            note="; ".join(notes),
            llm_intent=True,
        )

    if call.name not in offered_names:
        if explicit is not None:
            notes.append(
                f"model called unoffered tool {call.name!r}; used explicit skill {explicit!r}"
            )
            skill_name = explicit
        elif call.name in registry:
            raise ValueError(
                f"model called unoffered tool {call.name!r}; offered={sorted(offered_names)}"
            )
        else:
            raise ValueError(f"unknown tool call {call.name!r}")
    elif explicit is not None and call.name != explicit:
        notes.append(f"used explicit skill {explicit!r} instead of {call.name!r}")
        skill_name = explicit
    else:
        skill_name = call.name

    contract = registry.get(skill_name)
    args = call.arguments if isinstance(call.arguments, dict) else {}
    known = set(contract.inputs) | set(contract.params)
    for extra in sorted(set(args) - known):
        notes.append(f"dropped unknown argument {extra!r}")

    inputs: list[FieldPatch] = []
    for key in contract.inputs:
        if key not in args:
            continue
        raw = args[key]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        if not isinstance(raw, str):
            notes.append(f"dropped input {key!r}: value must be a string path")
            continue
        value = _normalise_input_value(raw.strip(), key, artifacts)
        status = _ground_input_status(key, raw.strip(), content, attachments)
        evidence = (
            "explicit in user message"
            if status == "user_confirmed"
            else "inferred from LLM tool call"
        )
        token = raw.strip()
        found = None
        if files and not value.startswith(("latest:", "artifact:")):
            found = next(
                (
                    item
                    for item in files
                    if token in (item["path"], item["rel_path"], item["name"])
                ),
                None,
            )
            if found is None:
                found = find_mentioned_file(files, token)
        candidate_path = found["path"] if found is not None else (
            None if value.startswith(("latest:", "artifact:")) else value
        )
        preferred = _prefer_user_named_file(
            contract, key, candidate_path, content, files
        )
        if preferred is not None:
            found = preferred
            candidate_path = preferred["path"]
            token = preferred["name"]
            value = preferred.get("rel_path") or preferred["name"]
            notes.append(
                f"preferred user-named file {preferred['name']!r} for input {key!r}"
            )
        if candidate_path:
            reason = _incompatible_input_reason(contract, key, candidate_path)
            if reason:
                notes.append(
                    f"dropped input {key!r}: file {Path(str(candidate_path)).name} "
                    f"is incompatible ({reason})"
                )
                continue
        if status == "agent_inferred" and found is not None:
            # The user already confirmed the project data directory; an
            # LLM mapping to one of its discovered files is grounded.
            status = "user_confirmed"
            evidence = f"matched discovered project file: {found['rel_path']}"
        if status == "agent_inferred":
            artifact_label = _artifact_grounds_input(value, key, artifacts)
            if artifact_label is not None:
                # Referencing an existing project artifact (e.g. latest
                # de_result from a previous step) inherits trusted provenance,
                # so no extra confirmation is needed.
                status = "user_confirmed"
                evidence = f"matched project artifact: {artifact_label}"
        inputs.append(FieldPatch(key, value, status, "llm_tool", evidence))

    params: list[FieldPatch] = []
    rule_values: dict[str, Any] | None = None
    for key, spec in contract.params.items():
        if key not in args or args[key] is None:
            continue
        value = args[key]
        try:
            check_param_value(spec, value)
        except SkillContractError:
            notes.append(f"dropped param {key!r}: invalid value {value!r}")
            continue
        ordered_evidence = None
        if key == "contrast":
            value, ordered_evidence = _apply_ordered_contrast(
                value, contract, content, notes
            )
        status = _ground_param_status(value, content)
        if key == "style" and isinstance(value, dict) and has_style_cue(content):
            status = "user_confirmed"
        if key == "highlight_genes" and isinstance(value, str) and value.strip():
            if value.strip().lower() in (content or "").lower():
                status = "user_confirmed"
        if key == "contrasts" and isinstance(value, list) and value:
            if all(_value_in_text(v, content) for v in value):
                status = "user_confirmed"
        if ordered_evidence is not None:
            status = "user_confirmed"
        evidence = (
            ordered_evidence
            if ordered_evidence is not None
            else (
                "explicit in user message"
                if status == "user_confirmed"
                else "inferred from LLM tool call"
            )
        )
        if status == "agent_inferred":
            if rule_values is None:
                r_inputs, r_params, _ = rule_extract_project(content, contract, files)
                rule_values = {
                    patch.key: patch.value for patch in (*r_inputs, *r_params)
                }
            if key in rule_values and str(rule_values[key]).lower() == str(value).lower():
                status = "user_confirmed"
                evidence = f"confirmed by rule extraction: {key}={value}"
        params.append(FieldPatch(key, value, status, "llm_tool", evidence))

    skill_name, inputs, params = _reconcile_rule_conflict(
        content=content,
        skill_name=skill_name,
        inputs=inputs,
        params=params,
        registry=registry,
        files=files,
        notes=notes,
        explicit=explicit,
        pending_skill=(pending.get("skill") if pending else None),
    )
    intent = (
        "modify_analysis"
        if pending and pending.get("skill") == skill_name
        else "run_analysis"
    )
    return ProjectExtraction(
        intent=intent,
        skill=skill_name,
        inputs=inputs,
        params=params,
        answer=None,
        degraded=False,
        note="; ".join(notes) if notes else None,
        llm_intent=True,
        additional=extra_extractions,
    )


def _plan_with_json(
    content: str | None,
    *,
    action: str,
    attachments: dict[str, str],
    pending: dict[str, Any] | None,
    registry: SkillRegistry,
    memory: dict[str, Any],
    files: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
    recent_messages: list[dict[str, str]],
    provider: LLMProvider,
    explicit_skill: str | None,
) -> ProjectExtraction:
    payload = build_llm_payload(
        content=content,
        action=action,
        attachments=attachments,
        pending=pending,
        registry=registry,
        memory=memory,
        files=files,
        recent_messages=recent_messages,
    )
    raw = provider.complete_json(SYSTEM_PROMPT, payload)
    data = json.loads(strip_fence(raw))
    if not isinstance(data, dict):
        raise ValueError("planning JSON must be an object")

    notes: list[str] = []
    intent = data.get("intent")
    if intent not in _ALLOWED_INTENTS:
        if intent is not None:
            notes.append(f"dropped unknown intent {intent!r}")
        intent = "unclear"

    skill = data.get("skill")
    if skill is not None and skill not in registry:
        notes.append(f"dropped unknown skill {skill!r}")
        skill = None
    if explicit_skill and explicit_skill in registry:
        skill = explicit_skill

    if intent == "install_r_package":
        packages = normalize_package_names(
            data.get("r_packages")
            or data.get("packages")
            or data.get("install_packages")
        )
        detected = detect_r_package_request(content)
        if detected:
            packages = list(detected)
        answer = data.get("answer")
        answer = answer if isinstance(answer, str) and answer.strip() else None
        return ProjectExtraction(
            intent="install_r_package",
            skill=None,
            answer=answer,
            install_packages=packages,
            degraded=False,
            note="; ".join(notes) if notes else None,
            llm_intent=True,
        )

    if explicit_skill is None and is_informational_question(content, registry=registry):
        answer_value = data.get("answer")
        if not isinstance(answer_value, str) or not answer_value.strip():
            from bioa.agent.interpret import deterministic_answer

            answer_value = deterministic_answer(content, memory, project_name="项目")
        notes.append("informational question answered from context/previews")
        was_grounded = validate_grounded_answer(answer_value.strip(), payload)[0]
        safe_answer = _sanitize_answer_with_note(
            answer_value.strip(), payload, content=content, memory=memory, notes=notes
        )
        return ProjectExtraction(
            intent="question",
            skill=pending["skill"] if pending else None,
            answer=safe_answer,
            degraded=not was_grounded,
            note="; ".join(notes) if notes else None,
            llm_intent=True,
        )

    contract: SkillContract | None = registry.get(skill) if skill is not None else None
    inputs: list[FieldPatch] = []
    params: list[FieldPatch] = []

    if contract is not None:
        for item in _normalise_items(data.get("inputs")):
            key = item.get("key")
            if not isinstance(key, str) or key not in contract.inputs:
                notes.append(f"dropped input {key!r}")
                continue
            value = item.get("value")
            if not isinstance(value, str) or not value.strip():
                notes.append(f"dropped input {key!r}: value must be a non-empty string")
                continue
            value = _normalise_input_value(value, key, artifacts)
            status = item.get("status")
            if status not in _ALLOWED_STATUSES:
                status = "agent_inferred"
            evidence = item.get("evidence")
            if status != "user_confirmed":
                artifact_label = _artifact_grounds_input(value, key, artifacts)
                if artifact_label is not None:
                    status = "user_confirmed"
                    evidence = f"matched project artifact: {artifact_label}"
            inputs.append(
                FieldPatch(
                    key,
                    value,
                    status,
                    "llm",
                    evidence if isinstance(evidence, str) else None,
                )
            )
        for item in _normalise_items(data.get("params")):
            key = item.get("key")
            if not isinstance(key, str) or key not in contract.params:
                notes.append(f"dropped param {key!r}")
                continue
            value = item.get("value")
            try:
                check_param_value(contract.params[key], value)
            except SkillContractError:
                notes.append(f"dropped param {key!r}: invalid value {value!r}")
                continue
            ordered_evidence = None
            if key == "contrast":
                value, ordered_evidence = _apply_ordered_contrast(
                    value, contract, content, notes
                )
            status = item.get("status")
            if status not in _ALLOWED_STATUSES:
                status = "agent_inferred"
            if key == "style" and isinstance(value, dict) and has_style_cue(content):
                status = "user_confirmed"
            evidence = item.get("evidence")
            if ordered_evidence is not None:
                status = "user_confirmed"
                evidence = ordered_evidence
            params.append(
                FieldPatch(
                    key,
                    value,
                    status,
                    "llm",
                    evidence if isinstance(evidence, str) else None,
                )
            )
    elif data.get("inputs") or data.get("params"):
        notes.append("dropped inputs/params because no valid skill was selected")

    if explicit_skill is None:
        skill, inputs, params = _reconcile_rule_conflict(
            content=content,
            skill_name=skill,
            inputs=inputs,
            params=params,
            registry=registry,
            files=files,
            notes=notes,
            explicit=None,
            pending_skill=(pending.get("skill") if pending else None),
        )
        if skill and intent in ("unclear", "question"):
            intent = "run_analysis"

    answer = data.get("answer")
    answer = answer if isinstance(answer, str) and answer.strip() else None
    if answer:
        answer = _sanitize_answer_with_note(
            answer, payload, content=content, memory=memory, notes=notes
        )

    return ProjectExtraction(
        intent=intent,
        skill=skill,
        inputs=inputs,
        params=params,
        answer=answer,
        degraded=False,
        note="; ".join(notes) if notes else None,
        llm_intent=True,
    )


INPUT_MATCH_SYSTEM_PROMPT = (
    "You map discovered local data files to a scientific analysis skill's input slots. "
    "File names may be arbitrary; infer each file's role from its file name, column "
    "headers (e.g. gene-id column plus sample columns for an expression matrix; "
    "sample/group-like columns for a sample metadata table) and the user's message. "
    "Do not rely on a fixed filename vocabulary. "
    'Reply with STRICT JSON only: {"mapping": {<input_key>: <file name or relative path>}}. '
    "Only include inputs confidently mapped to an existing discovered file; omit uncertain ones."
)


def match_inputs_with_llm(
    contract: SkillContract,
    files: list[dict[str, Any]],
    provider: LLMProvider,
    *,
    user_message: str | None = None,
    only_keys: list[str] | None = None,
) -> tuple[dict[str, str], str | None]:
    """Let the LLM map discovered files to skill inputs by meaning, not filename rules."""
    if not files:
        return {}, None
    wanted = set(only_keys) if only_keys is not None else set(contract.inputs)
    payload = json.dumps(
        {
            "skill": contract.name,
            "inputs": [
                {
                    "key": key,
                    "required": spec.required,
                    "description": spec.description,
                }
                for key, spec in contract.inputs.items()
                if key in wanted
            ],
            "discovered_files": [
                {
                    **entry,
                    "path": f["path"],
                }
                for entry, f in zip(
                    _discovered_file_entries(files, user_message),
                    files,
                )
            ],
            "user_message": user_message or "",
        },
        ensure_ascii=False,
        default=str,
    )
    try:
        raw = provider.complete_json(INPUT_MATCH_SYSTEM_PROMPT, payload)
        data = json.loads(strip_fence(raw))
    except (LLMError, ValueError, TypeError, AttributeError, NotImplementedError) as exc:
        return {}, f"LLM input matching failed ({exc})"
    if not isinstance(data, dict):
        return {}, "LLM input matching returned a non-object"
    raw_mapping = data.get("mapping", data)
    if not isinstance(raw_mapping, dict):
        return {}, "LLM input matching returned a non-object mapping"
    matched: dict[str, str] = {}
    notes: list[str] = []
    for key, value in raw_mapping.items():
        if key not in contract.inputs or key not in wanted:
            continue
        if not isinstance(value, str) or not value.strip():
            continue
        token = value.strip()
        found = None
        for item in files:
            if token in (item["path"], item["rel_path"], item["name"]):
                found = item
                break
        if found is None:
            found = find_mentioned_file(files, token)
        if found is None:
            notes.append(f"LLM mapped {key} to unknown file {token!r}")
            continue
        reason = _incompatible_input_reason(contract, key, found["path"])
        if reason:
            notes.append(
                f"LLM mapped {key} to incompatible file {found['name']} ({reason})"
            )
            continue
        matched[key] = found["path"]
    note = "; ".join(notes) if notes else None
    return matched, note


def plan_with_llm(
    content: str | None,
    *,
    action: str,
    attachments: dict[str, str],
    pending: dict[str, Any] | None,
    registry: SkillRegistry,
    memory: dict[str, Any],
    files: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
    recent_messages: list[dict[str, str]],
    provider: LLMProvider,
    last_skill: str | None,
    explicit_skill: str | None = None,
) -> ProjectExtraction:
    kwargs = dict(
        action=action,
        attachments=attachments,
        pending=pending,
        registry=registry,
        memory=memory,
        files=files,
        artifacts=artifacts,
        recent_messages=recent_messages,
        provider=provider,
        explicit_skill=explicit_skill,
    )
    tool_exc: Exception | None = None
    supports_tools = callable(getattr(provider, "complete_with_tools", None))
    if supports_tools:
        try:
            return _plan_with_tools(content, **kwargs)
        except _PLAN_ERRORS as exc:
            tool_exc = exc

    try:
        result = _plan_with_json(content, **kwargs)
        if tool_exc is not None:
            prefix = f"native tool calling failed ({tool_exc}); used JSON planning"
            result.note = f"{prefix}; {result.note}" if result.note else prefix
        return result
    except _PLAN_ERRORS as exc:
        fallback = rule_project_extraction(
            content,
            registry=registry,
            pending=pending,
            last_skill=last_skill,
            files=files,
            explicit_skill=explicit_skill,
        )
        fallback.degraded = True
        if tool_exc is not None:
            prefix = (
                f"LLM planning failed (native tools: {tool_exc}; json: {exc}); "
                "used rule-based planning"
            )
        else:
            prefix = f"LLM planning failed ({exc}); used rule-based planning"
        fallback.note = f"{prefix}; {fallback.note}" if fallback.note else prefix
        return fallback
