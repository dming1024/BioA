"""Native tool/function-calling definitions generated from skill contracts.

Every skill's ``skill.md`` frontmatter becomes an OpenAI-compatible function
tool (its instructions become the tool description), so the LLM can select a
skill and fill arguments through native tool calling instead of ad-hoc JSON or
regex keyword matching. Two orchestration tools cover Q&A and cancellation.
"""

from __future__ import annotations

from typing import Any, Iterable

from bioa.agent.retrieval import select_skills
from bioa.skills.contract import SkillContract
from bioa.skills.registry import SkillRegistry

ANSWER_QUESTION_TOOL = "answer_question"
CANCEL_PENDING_TOOL = "cancel_pending_analysis"
INSTALL_R_PACKAGE_TOOL = "install_r_package"
DEFAULT_TOOL_TOP_K = 12

_JSON_TYPES = {
    "string": "string",
    "number": "number",
    "integer": "integer",
    "boolean": "boolean",
    "object": "object",
    "array": "array",
}


def _param_schema(spec) -> dict[str, Any]:
    prop: dict[str, Any] = {
        "type": _JSON_TYPES.get(spec.type, "string"),
    }
    if spec.type == "array":
        prop["items"] = {"type": "string"}
    if spec.description:
        prop["description"] = spec.description
    if spec.enum:
        prop["enum"] = list(spec.enum)
    if spec.pattern:
        prop["pattern"] = spec.pattern
    if spec.default is not None:
        prop["default"] = spec.default
    if spec.type == "object" and spec.properties:
        prop["properties"] = {
            key: _param_schema(sub) for key, sub in spec.properties.items()
        }
        # Nested fields are deliberately optional so the model can send only
        # the style fields the user actually asked to change.
        prop["additionalProperties"] = False
    return prop

MAX_TOOL_INSTRUCTIONS_CHARS = 1200


def skill_tool_schema(contract: SkillContract) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for key, spec in contract.inputs.items():
        desc = spec.description or f"Input file for {key}."
        inline_note = ""
        if isinstance(spec.inline, dict):
            kind = str(spec.inline.get("kind") or "").strip()
            keywords = ", ".join(str(k) for k in (spec.inline.get("keywords") or [])[:6])
            inline_note = (
                f" Supports inline pasted input in conversation (kind={kind or 'inline'}"
                + (f"; e.g. {keywords}" if keywords else "")
                + ")."
            )
        properties[key] = {
            "type": "string",
            "description": (
                f"{desc}{inline_note} Provide an absolute path, a filename/relative "
                "path from the discovered project files, or 'latest:<artifact_name>' "
                "for an upstream artifact."
            ),
        }
    for key, spec in contract.params.items():
        properties[key] = _param_schema(spec)

    description = contract.description.strip()
    if contract.instructions.strip():
        doc = contract.instructions.strip()[:MAX_TOOL_INSTRUCTIONS_CHARS]
        description = f"{description}\n\n## Skill instructions (skill.md)\n{doc}"

    # Deliberately do NOT mark fields as JSON-schema required: the model must be
    # able to omit unknown values so the agent can ask the user for them. The
    # deterministic contract validation enforces required fields before execution.
    return {
        "type": "function",
        "function": {
            "name": contract.name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
            },
        },
    }


def builtin_tool_schemas() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": ANSWER_QUESTION_TOOL,
                "description": (
                    "Answer the user's question about the project, previous "
                    "results, artifacts, parameters or data using only the "
                    "provided project memory, recent messages, results and "
                    "discovered_files previews (columns, sample rows, value "
                    "counts). For requests to view/inspect a file, answer from "
                    "its preview instead of calling an analysis skill. Do not "
                    "invent numbers or results."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "answer": {
                            "type": "string",
                            "description": (
                                "Grounded answer in the same language as the user's message."
                            ),
                        }
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": CANCEL_PENDING_TOOL,
                "description": (
                    "Cancel the pending analysis proposal when the user asks to "
                    "cancel, abort, stop or give up the current analysis."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reason": {
                            "type": "string",
                            "description": "Optional short reason.",
                        }
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": INSTALL_R_PACKAGE_TOOL,
                "description": (
                    "Install one or more R packages (from CRAN, Bioconductor or "
                    "GitHub specs like owner/repo) when the user asks to install, "
                    "add or fix missing R packages. The installer verifies and "
                    "retries multiple sources until the packages load."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "packages": {
                            "type": "string",
                            "description": (
                                "Comma-separated R package names to install, "
                                "e.g. 'pROC, ggplot2'."
                            ),
                        }
                    },
                    "required": ["packages"],
                },
            },
        },
    ]


def build_tool_definitions(
    registry: SkillRegistry,
    explicit_skill: str | None = None,
    *,
    query: str | None = None,
    top_k: int | None = None,
    include_skills: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    names = registry.names()
    if query and top_k is not None and len(names) > top_k:
        shortlisted = set(select_skills(query, registry, top_k))
        if explicit_skill:
            shortlisted.add(explicit_skill)
        for extra in include_skills or ():
            if extra in registry:
                shortlisted.add(extra)
        names = [name for name in names if name in shortlisted]
    tools: list[dict[str, Any]] = []
    for name in names:
        if explicit_skill and name != explicit_skill:
            continue
        tools.append(skill_tool_schema(registry.get(name)))
    tools.extend(builtin_tool_schemas())
    return tools


TOOL_SYSTEM_PROMPT = (
    "You are the planning component of a conversational scientific data-analysis "
    "agent with native tools. You have one tool per analysis skill plus "
    "'answer_question', 'cancel_pending_analysis' and 'install_r_package'.\n"
    "Rules:\n"
    "- Call exactly ONE tool per turn when the user wants an analysis, asks a "
    "question, asks to cancel, or asks to install R packages.\n"
    "- When the user asks to install/install/add R packages (e.g. '安装 R 包 "
    "pROC', 'install ggplot2 and limma', '缺少 WGCNA 包帮我装上'), call "
    "'install_r_package' with the requested package names instead of an "
    "analysis skill or answer_question.\n"
    "- Distinguish pure questions about existing results from requests to run "
    "an analysis or QC. If the user asks to check/run QC or an analysis (e.g. "
    "'看看数据质量', '帮我看看数据质量怎么样', '做一下质控', '比较 A 和 B 做差异分析') "
    "and no matching result exists yet, call the matching skill tool even if the "
    "sentence contains a question word. Call 'answer_question' when asking "
    "about already-computed results/artifacts or project state (e.g. '哪些基因显著"
    "上调/下调', '一共有多少个', '富集最显著的通路是什么', '有没有离群样本' after QC "
    "finished, '这个文件是什么格式'), or when explaining without running anything. "
    "NEVER call an analysis skill tool just to answer a question or list results; "
    "use artifact_previews / project_memory / recent_messages exactly and never "
    "invent values.\n"
    "- If the user asks for a plot/figure/result that already exists as a "
    "project artifact (e.g. '画个火山图' after differential_expression already "
    "produced volcano), call 'answer_question' to point to that existing "
    "artifact path instead of rerunning the analysis; only rerun a skill when "
    "the user asks to change parameters/method or regenerate.\n"
    "- To run or modify an analysis, call the matching skill tool. Fill ONLY "
    "inputs/params that the user explicitly stated, attached, or that are "
    "unambiguously referenced from previous turns/artifacts. OMIT unknown or "
    "defaultable fields — the agent will ask the user for missing required "
    "values, and project files/previous context are inherited automatically.\n"
    "- Never invent file paths, thresholds or results.\n"
    "- For inputs, use an absolute path, a filename/relative path from the "
    "discovered project files, or 'latest:<artifact_name>' when referring to a "
    "previous step's artifact (e.g. de_result).\n"
    "- Discovered files may have arbitrary names. Infer which file fills each "
    "input from its name, column headers and the user's message semantically; do "
    "not depend on a fixed filename keyword list. Fill the input when the mapping "
    "is clear.\n"
    "- Inputs that declare inline/pasted support in their skill contract can be "
    "supplied directly from conversation text (the runtime materializes them); "
    "prefer that simpler alternative over an upstream artifact and never silently "
    "reuse an older artifact when the user says they only have the simpler input. "
    "For example, gene-list-only ORA uses enrichment_analysis input gene_list, not "
    "a previous de_result.\n"
    "- If the user explicitly names a file (e.g. counts_with_missing.tsv), use "
    "exactly that file for the matching input; never substitute another file in "
    "the same project directory.\n"
    "- Follow each skill tool's description (from skill.md) for triggers, "
    "clarification guidance and parameter meaning.\n"
    "- If the user only asks to view/inspect/show a data file (e.g. '查看 "
    "group_table.csv', columns/rows/groups/content), DO NOT call an analysis "
    "skill. Call 'answer_question' and report what the matching entry in "
    "discovered_files (its preview: columns, preview_rows, n_rows, "
    "column_stats) actually shows. Say so if the preview does not contain the "
    "answer.\n"
    "- For questions about the project/results, call 'answer_question' with an "
    "answer based ONLY on project_memory, recent_messages and provided context; "
    "never invent numbers or biological claims.\n"
    "- If the user's request is too vague to choose a skill or key details are "
    "missing (e.g. '我有一个表达数据，请你帮我分析一下'), call 'answer_question' "
    "with a concise clarifying question that references the discovered project "
    "files and lists the most relevant analysis options from the available skills. "
    "Do not guess a skill when intent is unclear.\n"
    "- Visualization style/refinement: plotting skills accept a nested `style` "
    "object (theme, palette, font_size, label_size, label_rotation, show_grid, "
    "width, height, dpi) and some accept `highlight_genes`. When the user asks "
    "to change appearance (e.g. '换个 Nature 风格', '字体大一点', '标签旋转', "
    "'换 Lancet 配色', '把 TP53 标出来'), call the plotting skill tool (often the "
    "last figure-producing skill from visual_metadata/previous turns) with ONLY "
    "the changed style fields and/or highlight_genes. Keep the previous analysis "
    "inputs/params unchanged and rely on inheritance; never claim statistics "
    "changed. Use visual_metadata to see the current style of each figure.\n"
    "- For cancellation, call 'cancel_pending_analysis'.\n"
    "- If a previous analysis result is referenced (e.g. enrichment/plotting of "
    "the previous DE result), continue from that artifact.\n"
    "- Do not generate analysis code/scripts (Python, R, shell) and do not "
    "invent custom pipelines. BioA only runs vetted built-in skills. For "
    "requests to write code, export Excel/other formats, or do operations no "
    "skill supports, call 'answer_question' to explain the available "
    "artifacts/skills and limitations.\n"
    "- Answer in the same language as the user's message."
)
