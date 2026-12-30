"""Project-level conversational orchestrator: continuous analysis with context.

Flow per user turn:
  load durable memory + pending proposal + discovered files + artifact catalog
  -> interpret intent (LLM with rule fallback)
  -> answer question / cancel / plan analysis
  -> for analysis: create or reuse a Task, populate ScientificContext with
     current + inherited project context, compute readiness and propose
  -> on explicit confirmation: execute predefined skill script via shared
     execution service, persist artifacts/provenance, update project memory,
     interpret results (LLM with template fallback).
"""

from __future__ import annotations

import copy
import csv
import io
import json
import logging
import math
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from sqlalchemy.orm import Session

from bioa.agent.context import (
    Readiness,
    build_proposal,
    compute_readiness,
    delete_field,
    get_context_map,
    list_context,
    required_keys,
    upsert_field,
)
from bioa.agent.conversation_state import (
    AnalysisRequest,
    build_analysis_request,
    load_conversation_state,
    parse_request_metadata,
    refresh_state_from_db,
)
from bioa.agent.plan_store import (
    approve_plan,
    content_hash as plan_content_hash,
    invalidate_plan,
    load_pending_plan_record,
    persist_pending_plan,
    persist_workflow_plan_row,
    record_plan_results,
    snapshot_integrity_ok,
    verify_snapshot_against_context,
)
from bioa.agent.extract import FieldPatch
from bioa.agent.interpret import (
    deterministic_answer,
    format_summary_warnings,
    interpret_result,
)
from bioa.agent.llm import DisabledProvider, LLMProvider
from bioa.agent.progress import emit_progress
from bioa.core.cancellation import is_cancelled
from bioa.agent.memory import (
    add_project_message,
    artifact_catalog,
    clear_pending_proposal,
    delete_project_field,
    get_project_value,
    list_project_artifacts,
    list_project_messages,
    list_project_context,
    memory_snapshot,
    pending_proposal,
    record_run_artifacts_in_memory,
    resolve_artifact_reference,
    update_memory_after_run,
    upsert_project_field,
)
from bioa.data.interview import DataInterviewer

from bioa.agent.dataset_flow import (
    build_dataset_flow,
    format_question as format_data_question,
    parse_group_table,
    parse_method_compat_answer,
    parse_scale_answer,
)
from bioa.agent.interview import (
    is_affirmative,
    is_cancel,
    is_negative,
    next_question,
    starts_with_affirmative,
)
from bioa.agent.planner import match_inputs_with_llm, plan_with_llm
from bioa.agent.skill_guide import (
    detect_skill_guide_query,
    format_skill_catalog,
    format_skill_guide,
)
from bioa.agent.rules import (
    ProjectExtraction,
    detect_multi_skill_intents,
    requests_file_inspection,
    rule_project_extraction,
)
from bioa.agent.style import (
    is_clutter_request,
    merge_highlight_genes,
    merge_style,
    parse_style_text,
)
from bioa.core.config import Settings
from bioa.core.errors import diagnose_failure
from bioa.agent.project_state import is_resume_request
from bioa.agent.capability_resolution import (
    INPUT_PREFERENCE_CONTEXT_KEY,
    alternatives_to_clear,
    present_alternatives,
    preference_update,
    resolve_inline_payload,
    should_skip_auto_inheritance,
)
from bioa.skills.inline_inputs import materialize_inline_input
from bioa.core.workflow import (
    WorkflowEngine,
    WorkflowPlan,
    build_workflow_plan,
)
from bioa.db.models import (
    AnalysisPlan,
    ApprovalRecord,
    Artifact,
    Project,
    ProjectMessage,
    ProvenanceRecord,
    Task,
)
from bioa.execution.discovery import (
    describe_file,
    discover_project_files,
    find_mentioned_file,
    match_inputs_from_files,
    scan_project_files,
)
from bioa.execution.adapters import sha256_file
from bioa.execution.file_preview import format_file_preview, preview_file
from bioa.execution.geo_metadata import (
    derive_group_table,
    infer_group_field,
    parse_series_matrix,
    resolve_group_field,
    suggest_contrast_from_groups,
)
from bioa.execution.image_view import (
    image_descriptor,
    is_image_path,
    requests_terminal_image_view,
    resolve_project_image,
)
from bioa.execution.paths import (
    PathNotAllowedError,
    combined_roots,
    ensure_allowed_files,
    path_is_allowed,
)
from bioa.execution.preflight import (
    describe_group_candidates,
    prepare_input_adaptation,
    profile_input,
    resolve_profile,
    validate_contrast_against_group,
)
from bioa.data.group_table import (
    group_subset_clarification,
    read_group_table_info,
)
from bioa.data.selection import (
    build_sample_selection,
    selection_display_parts,
    validate_stored_selection,
    wants_clear_group_selection,
)
from bioa.data.column_mapping import (
    COLUMN_MAPPING_SCHEMA,
    collect_input_columns,
    parse_column_mapping_text,
    wants_clear_column_mapping,
)
from bioa.data.column_requirements import (
    COLUMN_CLARIFICATION_SCHEMA,
    analyze_input_columns,
    available_columns_from_state,
    clarification_state,
    format_column_clarification_question,
    suggested_mapping_from_state,
    wants_confirm_column_mapping,
)
from bioa.execution.runner import ExecutionError
from bioa.execution.env_manager import EnvManager
from bioa.execution.r_packages import (
    PackageInstallReport,
    detect_r_package_request,
    extract_missing_r_packages,
    format_install_report,
    install_r_packages,
    package_status,
    rscript_path,
)
from bioa.execution.r_runtime import (
    detect_r_runtime_request,
    reason_r_missing_message,
)
from bioa.execution.service import (
    ExecutionOutcome,
    execute_and_record,
    migrate_project_outputs,
)
from bioa.execution.outputs import OUTPUT_DIR_KEY, resolve_output_root
from bioa.execution.workspace import RESULTS_MARKER
from bioa.skills.contract import (
    ParamSpec,
    SkillContract,
    SkillContractError,
    check_param_value,
    path_matches_input_spec,
)
from bioa.skills.registry import SkillRegistry, discover

logger = logging.getLogger("bioa.project_chat")

VALID_ACTIONS = ("message", "confirm", "cancel")
_TERMINAL_STATES = {"completed", "failed", "cancelled", "blocked"}

_DATA_ROOT_QUESTION = (
    "请提供数据存储目录的绝对路径（数据所在目录，目录中应包含 counts/group 等项目数据文件）。"
)
_PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/])(?:~|/)[^\s,;'\"()\[\]{}<>，。、；：！？\u4e00-\u9fff]+"
)
_RELATIVE_PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/~-])"
    r"(?:\.{1,2}/[^\s,;'\"()\[\]{}<>，。、；：！？一-鿿]+"
    r"|(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]*)"
)
_DATA_FILE_SUFFIXES = {".csv", ".tsv", ".txt", ".gmt", ".rds", ".h5ad", ".xlsx"}
_DATA_FILE_GZ_SUFFIXES = (".csv.gz", ".tsv.gz", ".txt.gz", ".gmt.gz")


def _looks_like_data_file(path: Path) -> bool:
    name = path.name.lower()
    return (
        path.suffix.lower() in _DATA_FILE_SUFFIXES
        or name.endswith(_DATA_FILE_GZ_SUFFIXES)
    )
_DATA_ROOT_FILLER_WORDS = (
    "我的", "数据", "存放", "存储", "目录", "路径", "文件夹", "放在", "位于",
    "改到", "改为", "换成", "更新为", "确认", "使用", "请用", "请", "以上",
    "好的", "在", "是", "为", "的", "吧", "呢", "了", "一下", "，", ",",
    "。", ".", ":", "：", ";", "；", "!", "！", "?", "？", "'", '"',
    "“", "”", "‘", "’", "(", ")", "（", "）", "[", "]", "【", "】",
    "新建", "创建", "建立", "新建一个", "创建一个", "新的", "新", "一个",
    "工作", "工作目录", "作为", "当作", "文件夹", "目录名",
    "create", "new", "make", "set", "working", "directory", "folder",
    "please", "as", "to", "in", "the",
    # Current-folder / natural-language file location phrasing.
    "文件", "数据文件", "表格", "当前", "现在", "本", "这个", "该", "此",
    "这里", "这儿", "本地", "下面", "底下", "里面", "里", "中", "内", "下",
    "就", "都在", "都是", "都有", "都", "放", "存放", "包含", "包括",
    "帮我", "帮忙", "找", "找一下", "找找", "扫描", "扫描一下", "看看", "查看",
    "说错", "写错", "搞错", "弄错", "错了", "不对", "有误", "名字", "名称",
    "呀", "啊", "嘛", "哦", "哈", "结果", "分析", "分析结果", "结果文件",
    "file", "files", "data", "dataset", "table", "tables", "are", "is",
    "stored", "located", "placed", "saved", "kept", "found", "find", "scan",
    "check", "here", "there", "under", "below", "inside", "on", "at", "all",
    "just", "current", "present", "this", "cwd", "pwd",
)
_CURRENT_DIR_RE = re.compile(
    r"(?:当前|现在|本|这个|该|此)\s*(?:工作)?(?:文件夹|目录|路径)"
    r"|(?:current|present|this)\s+(?:working\s+)?(?:folder|directory|dir)\b"
    r"|\b(?:cwd|pwd)\b",
    re.IGNORECASE,
)
_CURRENT_DIR_LOOSE_RE = re.compile(
    r"这里|这儿|本地(?:文件夹|目录)?|\bhere\b",
    re.IGNORECASE,
)
_FILE_CONTEXT_RE = re.compile(
    r"文件|数据|表格|表达|files?|data(?:set)?|tables?|counts?|group",
    re.IGNORECASE,
)
_CURRENT_DIR_PREFIX_RE = re.compile(
    r"(?:当前|现在|本|这个|该|此)\s*(?:工作)?(?:文件夹|目录|路径)"
    r"(?:下|里|中|下面|里面|底下)?的?$"
    r"|(?:文件夹|目录)(?:下|里|中|下面|里面|底下)?的?$",
    re.IGNORECASE,
)
_FOLDER_HINT_AFTER_RE = re.compile(
    r"(?:工作目录|文件夹|目录|工作区|\bfolder\b|\bdirectory\b|\bdir\b)"
    r"\s*(?:名(?:字|称)?)?\s*(?:下|里|中|下面|里面|底下)?\s*(?:的)?\s*"
    r"(?:(?:是|为|叫|:|：)\s*)?[\\/]?[\"']?"
    r"([A-Za-z0-9_.~-][A-Za-z0-9_.~/\\-]*)[\"']?",
    re.IGNORECASE,
)
_FOLDER_HINT_BEFORE_RE = re.compile(
    r"(?<![A-Za-z0-9_.~/-])([A-Za-z0-9_.~-][A-Za-z0-9_.~-]*)\s*"
    r"(?:文件夹|目录|(?:\bfolder|\bdirectory|\bdir)\b)",
    re.IGNORECASE,
)
_FOLDER_HINT_STOPWORDS = {
    "of", "the", "a", "an", "and", "or", "to", "in", "on", "at", "for",
    "with", "is", "are", "was", "were", "this", "that", "current", "here",
    "please", "my", "our", "your", "folder", "directory", "dir", "files",
    "file", "contains", "contain", "has", "have", "includes", "include",
    "holds", "stores", "there", "below", "under", "inside", "new", "create",
    "make", "set", "open", "use", "working", "scan", "check", "find",
    "switch", "change", "cd", "can", "could", "would", "you", "me", "help",
    "want", "need", "like", "named", "called", "new", "work", "workdir",
    "one", "some", "any", "that", "it",
}
_FOLDER_NAME_CLAUSE_RE = re.compile(
    r"(?:文件夹|目录)\s*名(?:字|称)?\s*(?:是|为|叫|:|：)?\s*[\"']?"
    r"[A-Za-z0-9_.~/\\-]+[\"']?",
    re.IGNORECASE,
)
_CREATE_DIR_KEYWORDS = (
    "新建", "创建", "建立", "新开", "建一个", "mkdir", "create", "make",
    "新目录", "新工作目录", "新文件夹",
)
_CREATE_DIR_TARGET_WORDS = (
    "工作目录", "目录", "文件夹", "工作区", "directory", "folder", "dir",
)
_CREATE_DIR_TOKEN_RE = re.compile(
    r"(?:工作目录|目录|文件夹|工作区|directory|folder)"
    r"\s*(?:为|到|在|是|:|：)?\s*"
    r"(?:[\"']([^\"'\n]+)[\"']|([A-Za-z0-9_.~/\\-]+))",
    re.IGNORECASE,
)
_CREATE_DIR_STOPWORDS = _FOLDER_HINT_STOPWORDS | {
    "named", "called", "or", "and", "new", "work", "workdir", "switch",
    "change", "cd", "can", "could", "would", "you", "me", "help", "want",
    "need", "like", "to", "please", "one", "some", "any", "that", "it",
}

# Natural-language questions about whether BioA can switch/create directories
# must be answered with /cd guidance -- never treated as a directory name.
_DIR_MANAGEMENT_ACTION_WORDS = (
    "切换", "换到", "换目录", "换工作目录", "新建", "创建", "建立", "建一个",
    "更改", "修改", "设置", "进入", "切到", "改", "new", "switch", "change",
    "create", "make", "mkdir",
)
_DIR_MANAGEMENT_OBJECT_WORDS = (
    "目录", "文件夹", "工作目录", "工作区", "工作路径", "cwd", "pwd",
    "directory", "folder", "dir",
)
_DIR_MANAGEMENT_OUTPUT_RE = re.compile(
    r"(?:输出|结果|output|result)\s*(?:目录|文件夹|directory|folder)"
    r"|output_dir|results?_dir",
    re.IGNORECASE,
)
_DIR_MANAGEMENT_QUESTION_RE = re.compile(
    r"(?:吗|么|呢|[?？]|能不能|能否|可否|是否可以|可不可以|行不行|"
    r"如何|怎么|怎样|是否|什么|哪里|哪个|可以帮我|能帮我)",
    re.IGNORECASE,
)


def _wants_create_working_dir(content: str | None) -> bool:
    """True when the user explicitly asks to create a new working directory."""
    text = (content or "").lower()
    if not text:
        return False
    return any(k in text for k in _CREATE_DIR_KEYWORDS) and any(
        k in text for k in _CREATE_DIR_TARGET_WORDS
    )


def _looks_like_directory_capability_question(content: str | None) -> bool:
    """True for side questions like "你能切换目录或者新建目录吗？".

    These are capability/usage questions, not instructions with a concrete
    target path.  They must be answered deterministically (pointing at /cd)
    instead of creating a directory named after the prose.
    """
    text = (content or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if _DIR_MANAGEMENT_OUTPUT_RE.search(lowered):
        return False
    has_action = any(k in lowered for k in _DIR_MANAGEMENT_ACTION_WORDS)
    has_object = any(k in lowered for k in _DIR_MANAGEMENT_OBJECT_WORDS) or bool(
        re.search(r"\bcd\b", lowered)
    )
    if not (has_action and has_object):
        return False
    if not _DIR_MANAGEMENT_QUESTION_RE.search(text):
        return False
    # An explicit path / folder name / quoted name is a real request.
    if _PATH_TOKEN_RE.search(text) or _RELATIVE_PATH_TOKEN_RE.search(text):
        return False
    for match in _CREATE_DIR_TOKEN_RE.finditer(text):
        token = (match.group(1) or match.group(2) or "").strip().lower()
        if token and token not in _CREATE_DIR_STOPWORDS:
            return False
    if _folder_hint_matches(text):
        return False
    return True


@dataclass(frozen=True)
class DataRootCandidate:
    raw: str
    resolved: str
    is_dir: bool
    derived_from_file: bool = False


def _current_dir_match(text: str) -> re.Match[str] | None:
    match = _CURRENT_DIR_RE.search(text)
    if match is not None:
        return match
    if _FILE_CONTEXT_RE.search(text):
        return _CURRENT_DIR_LOOSE_RE.search(text)
    return None


def _preceded_by_folder_word(text: str, position: int) -> bool:
    """True when a /token is glued to "当前文件夹/..." style phrases."""
    prefix = text[max(0, position - 32):position]
    if not prefix or prefix[-1].isspace():
        return False
    return _CURRENT_DIR_PREFIX_RE.search(prefix) is not None


def _dir_has_data_files(root: Path, *, max_entries: int = 150) -> bool:
    """Cheap bounded scan used to choose between project root and process CWD."""
    try:
        if not root.is_dir():
            return False
    except OSError:
        return False
    stack: list[tuple[Path, int]] = [(root, 0)]
    seen = 0
    while stack and seen < max_entries:
        directory, depth = stack.pop()
        try:
            children = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if seen >= max_entries:
                break
            if child.name.startswith("."):
                continue
            seen += 1
            try:
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                if depth < 3:
                    stack.append((child, depth + 1))
                continue
            if _looks_like_data_file(child):
                return True
    return False


def _preferred_current_dir(base: Path) -> Path:
    """Pick the folder the user means by "当前文件夹".

    BioA's working directory (``base``) wins when it exists, except that an
    unset/stale empty project root falls back to the process CWD when that
    folder actually contains data files.
    """
    try:
        base_res = base.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        base_res = Path.cwd()
    try:
        cwd = Path.cwd().resolve()
    except (OSError, RuntimeError, ValueError):
        return base_res
    try:
        base_is_dir = base_res.is_dir()
        cwd_is_dir = cwd.is_dir()
    except OSError:
        return base_res
    if not base_is_dir and cwd_is_dir:
        return cwd
    if base_is_dir and cwd_is_dir and base_res != cwd:
        if _dir_has_data_files(cwd) and not _dir_has_data_files(base_res):
            return cwd
    return base_res if base_is_dir else cwd


def _folder_hint_matches(text: str) -> list[tuple[str, str]]:
    hints: list[tuple[str, str]] = []
    seen: set[str] = set()
    for pattern in (_FOLDER_HINT_AFTER_RE, _FOLDER_HINT_BEFORE_RE):
        for match in pattern.finditer(text):
            token = match.group(1).strip().rstrip(".,;:)]}>，。；：！？）】")
            if not token or token.lower() in _FOLDER_HINT_STOPWORDS:
                continue
            if "://" in token or token in seen:
                continue
            # "directory /tmp/x" is an absolute path handled elsewhere, not a
            # relative folder name attached to a keyword.
            group_start = match.start(1)
            if group_start > 0 and text[group_start - 1] in "/\\":
                before = text[group_start - 2] if group_start >= 2 else ""
                if not before or before.isspace() or before in "，,。.;；:：":
                    continue
            seen.add(token)
            hints.append((match.group(0).strip(), token))
    return hints


def _find_data_root_candidate(
    content: str | None,
    *,
    base_dir: str | Path | None = None,
    allow_create: bool = False,
) -> DataRootCandidate | None:
    text = content or ""
    base = Path(base_dir).expanduser() if base_dir else Path.cwd()
    current_ref = _current_dir_match(text)
    invalid: DataRootCandidate | None = None
    for match in _PATH_TOKEN_RE.finditer(text):
        if _preceded_by_folder_word(text, match.start()):
            # "当前文件夹/data" or "当前目录/data" is relative to the
            # current folder, not the filesystem root.
            continue
        raw = match.group(0).strip().rstrip(".,;:)]}>，。；：！？）】")
        raw = re.sub(r"[\x00-\x1f\x7f]", "", raw)
        if not raw or "://" in raw:
            continue
        try:
            path = Path(raw).expanduser()
            resolved = str(path.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if allow_create and not path.exists() and not _looks_like_data_file(path):
            return DataRootCandidate(raw=raw, resolved=resolved, is_dir=False)
        if path.is_file():
            # A user-supplied data file path implies its containing directory
            # is the data storage directory (e.g. an existing DE result table).
            if _looks_like_data_file(path):
                return DataRootCandidate(
                    raw=raw,
                    resolved=str(path.parent.resolve()),
                    is_dir=True,
                    derived_from_file=True,
                )
            continue
        if path.is_dir():
            return DataRootCandidate(raw=raw, resolved=resolved, is_dir=True)
        if _looks_like_data_file(path):
            continue
        if invalid is None:
            invalid = DataRootCandidate(raw=raw, resolved=resolved, is_dir=False)
    # Relative paths with an explicit directory component (e.g. ./data or
    # project/data) are resolved against the base working directory.  Only
    # existing paths qualify so ordinary prose containing "/" is ignored,
    # unless the user explicitly asked to create a new directory.
    for match in _RELATIVE_PATH_TOKEN_RE.finditer(text):
        raw = match.group(0).strip().rstrip(".,;:)]}>，。；：！？）】")
        if not raw or "://" in raw:
            continue
        try:
            path = (base / Path(raw).expanduser()).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if path.is_dir():
            return DataRootCandidate(raw=raw, resolved=str(path), is_dir=True)
        if path.is_file() and _looks_like_data_file(path):
            return DataRootCandidate(
                raw=raw,
                resolved=str(path.parent.resolve()),
                is_dir=True,
                derived_from_file=True,
            )
        if allow_create and not path.exists():
            return DataRootCandidate(raw=raw, resolved=str(path), is_dir=False)
    # Folder names mentioned in natural language, e.g. "当前文件夹/data",
    # "当前文件夹下的 data 目录", "data 文件夹".  Existing folders are used
    # directly; a misspelled name falls back to scanning the current folder.
    hint_matches = _folder_hint_matches(text)
    hint_invalid: DataRootCandidate | None = None
    for raw_match, token in hint_matches:
        try:
            token_path = Path(token).expanduser()
            if not token_path.is_absolute():
                token_path = base / token_path
            path = token_path.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if path.is_dir():
            return DataRootCandidate(
                raw=raw_match or token, resolved=str(path), is_dir=True
            )
        if path.is_file() and _looks_like_data_file(path):
            return DataRootCandidate(
                raw=raw_match or token,
                resolved=str(path.parent.resolve()),
                is_dir=True,
                derived_from_file=True,
            )
        if allow_create and not path.exists():
            return DataRootCandidate(
                raw=raw_match or token, resolved=str(path), is_dir=False
            )
        candidate = DataRootCandidate(
            raw=raw_match or token, resolved=str(path), is_dir=False
        )
        if hint_invalid is None:
            hint_invalid = candidate
        if invalid is None:
            invalid = candidate
    if allow_create and invalid is None and hint_invalid is None:
        # Also accept a bare directory name after keywords such as
        # "新建工作目录 bio_work".
        for match in _CREATE_DIR_TOKEN_RE.finditer(text):
            raw = (match.group(1) or match.group(2) or "").strip()
            raw = raw.rstrip(".,;:)]}>，。；：！？）】")
            if not raw or "://" in raw or raw in _CREATE_DIR_TARGET_WORDS:
                continue
            if raw.lower() in _CREATE_DIR_STOPWORDS:
                continue
            if raw in _CREATE_DIR_KEYWORDS or not re.search(
                r"[\w./~-]", raw
            ):
                continue
            try:
                path = (base / Path(raw).expanduser()).resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if path.is_dir():
                return DataRootCandidate(raw=raw, resolved=str(path), is_dir=True)
            if path.exists() and not path.is_dir():
                continue
            return DataRootCandidate(raw=raw, resolved=str(path), is_dir=False)
    # "文件就在当前文件夹下" / "current folder": scan that folder even when
    # it is not written as an explicit path, and even when an accompanying
    # folder name was misspelled or does not exist.
    if current_ref is not None:
        target = _preferred_current_dir(base)
        try:
            if target.is_dir():
                raw = current_ref.group(0).strip() or "当前文件夹"
                if hint_matches:
                    raw = hint_matches[0][0] or raw
                return DataRootCandidate(
                    raw=raw, resolved=str(target), is_dir=True
                )
        except OSError:
            pass
    # A misspelled bare folder ("dataa 文件夹") should not block discovery:
    # fall back to scanning the current folder when it holds data files.
    if hint_invalid is not None and not allow_create:
        target = _preferred_current_dir(base)
        try:
            if _dir_has_data_files(target):
                return DataRootCandidate(
                    raw=hint_invalid.raw,
                    resolved=str(target),
                    is_dir=True,
                )
        except OSError:
            pass
    return invalid


def _is_data_root_only_message(content: str | None, raw_token: str) -> bool:
    rest = content or ""
    rest = rest.replace(raw_token, "")
    rest = _FOLDER_NAME_CLAUSE_RE.sub(" ", rest)
    filler_words = sorted(
        (word for word in _DATA_ROOT_FILLER_WORDS if word),
        key=len,
        reverse=True,
    )
    changed = True
    while changed:
        changed = False
        for word in filler_words:
            pattern = re.compile(re.escape(word), re.IGNORECASE)
            new_rest, count = pattern.subn("", rest)
            if count:
                rest = new_rest
                changed = True
    return not rest.strip(" \t\r\n.,;:!?，。；：！？'\"“”‘’()（）[]【】")


def _has_valid_data_root(project: Project) -> bool:
    return bool(project.data_root) and Path(project.data_root).expanduser().is_dir()

_OUTPUT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/])(?:~|/|\.{1,2}/)[^\s,;'\"()\[\]{}<>，。、；：！？\u4e00-\u9fff]+",
)
_OUTPUT_KEYWORDS = (
    "结果", "输出", "产物", "导出", "result", "results", "output", "export",
)
_OUTPUT_SAVE_KEYWORDS = (
    "保存", "存到", "放到", "放在", "写入", "写到", "存至", "输出到", "save", "write",
)
_OUTPUT_DATA_KEYWORDS = ("数据", "原数据", "raw data", "dataset", "data")
_OUTPUT_FILLER_WORDS = _DATA_ROOT_FILLER_WORDS + (
    "结果", "输出", "产物", "分析", "分析结果", "所有", "全部", "每个", "技能",
    "使用", "写入", "写到", "保存", "存到", "放到", "放在", "导出", "到", "至",
    "作为", "的", "以后", "后续", "统一", "目录", "文件夹", "路径", "output",
    "results", "result", "save", "to", "into", "in", "as", "directory", "folder",
    "the", "my", "please", "请", "帮我", "把", "将", "dir", "dirs", "path",
    "at", "for", "中", "里", "里面",
)


@dataclass(frozen=True)
class OutputDirCandidate:
    raw: str
    resolved: str
    exists: bool


def _window_has_keyword(window: str, keywords: tuple[str, ...]) -> bool:
    """Keyword match with ASCII word boundaries ("result" != "de_result")."""
    lowered = (window or "").lower()
    for kw in keywords:
        k = str(kw).lower()
        if not k:
            continue
        if re.fullmatch(r"[a-z0-9_ ]+", k):
            if re.search(rf"(?<![a-z0-9_]){re.escape(k)}(?![a-z0-9_])", lowered):
                return True
        elif k in lowered:
            return True
    return False


_OUTPUT_DIR_ASSIGN_KEYS = {
    "output_dir", "out_dir", "result_dir", "results_dir", "output", "results",
}


def _find_output_dir_candidate(
    content: str | None,
    *,
    base_dir: str | Path | None = None,
) -> OutputDirCandidate | None:
    """Detect an explicit results directory in natural-language instructions.

    Examples: "结果保存到 /path/out", "输出目录：./results",
    "放到 /tmp/bioa_out，比较 treated 和 control".  The path is intentionally
    allowed to not exist yet (it will be created).
    """
    text = content or ""
    if not text:
        return None
    base = Path(base_dir).expanduser() if base_dir else Path.cwd()
    for match in _OUTPUT_PATH_RE.finditer(text):
        raw = match.group(0).strip().rstrip(".,;:)]}>，。；：！？）】")
        raw = re.sub(r"[\x00-\x1f\x7f]", "", raw)
        if not raw or "://" in raw:
            continue
        # Input/parameter assignments like "de_result=/path/DE_result.csv"
        # are inputs, not an output-directory instruction.
        prefix = text[: match.start()]
        assign = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*$", prefix)
        if assign and assign.group(1).lower() not in _OUTPUT_DIR_ASSIGN_KEYS:
            continue
        # Inspect a short window around the path for output-directory intent.
        before = text[max(0, match.start() - 64): match.start()]
        after = text[match.end(): match.end() + 32]
        clause_before = re.split(r"[，,。；;！!？?\n]", before)[-1].lower()
        clause_after = re.split(r"[，,。；;！!？?\n]", after)[0].lower()
        window = clause_before + " " + clause_after
        has_output_kw = _window_has_keyword(window, _OUTPUT_KEYWORDS)
        has_save_kw = _window_has_keyword(window, _OUTPUT_SAVE_KEYWORDS)
        has_data_kw = any(k in clause_before for k in _OUTPUT_DATA_KEYWORDS)
        if not has_output_kw and not (has_save_kw and not has_data_kw):
            continue
        try:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = base / candidate
            resolved = str(candidate.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        exists = Path(resolved).is_dir()
        if Path(resolved).exists() and not exists:
            # A file path is not a directory; let validation report it.
            pass
        return OutputDirCandidate(raw=raw, resolved=resolved, exists=exists)
    # Fallback: bare relative folder names such as "结果保存到 results".
    directive = re.search(
        r"(?:(?:分析)?结果|输出|产物|results?|output)"
        r"[^,，。.;；\n]{0,16}?"
        r"(?:目录|文件夹|路径|保存到|存到|放到|放在|写入|写到|导出到|输出到|设为|改为)"
        r"\s*[:：=]?\s*([A-Za-z0-9_.~][A-Za-z0-9_.~/\\-]*)",
        text,
        flags=re.IGNORECASE,
    )
    if directive:
        raw = directive.group(1).strip().rstrip(".,;:)]}>，。；：！？）】")
        if raw and Path(raw).suffix.lower() not in _DATA_FILE_SUFFIXES:
            try:
                candidate = Path(raw).expanduser()
                if not candidate.is_absolute():
                    candidate = base / candidate
                resolved = str(candidate.resolve())
                return OutputDirCandidate(
                    raw=raw,
                    resolved=resolved,
                    exists=Path(resolved).is_dir(),
                )
            except (OSError, RuntimeError, ValueError):
                return None
    return None


def _remove_output_token(text: str, raw: str) -> str:
    if not raw:
        return text
    pattern = re.compile(
        r"(?<![A-Za-z0-9_./~-])"
        + re.escape(raw)
        + r"(?![A-Za-z0-9_./~-])"
    )
    new_text, count = pattern.subn(" ", text, count=1)
    if count:
        return new_text
    return text.replace(raw, " ", 1)


def _strip_output_dir_phrase(content: str | None, raw: str) -> str:
    text = content or ""
    if not raw:
        return text
    return _remove_output_token(text, raw).strip()


def _is_output_dir_only_message(content: str | None, raw: str) -> bool:
    rest = _remove_output_token(content or "", raw)
    filler_words = sorted(
        (word for word in _OUTPUT_FILLER_WORDS if word),
        key=len,
        reverse=True,
    )
    changed = True
    while changed:
        changed = False
        for word in filler_words:
            if word.lower() in rest.lower():
                # Case-insensitive replacement preserving unrelated text.
                new_rest, count = re.subn(
                    re.escape(word), "", rest, flags=re.IGNORECASE
                )
                if count:
                    rest = new_rest
                    changed = True
    return not rest.strip(" \t\r\n.,;:!?，。；：！？'\"“”‘’()（）[]【】")


def _activate_output_dir(
    db: Session,
    project: Project,
    resolved: str,
    *,
    source: str = "user_text",
) -> str:
    target = Path(resolved).expanduser().resolve()
    if target.exists() and not target.is_dir():
        raise ValueError(f"输出路径不是目录：{target}")
    if project.data_root:
        try:
            if target == Path(project.data_root).expanduser().resolve():
                raise ValueError("结果目录不能与数据目录相同，请使用子目录或独立目录")
        except OSError:
            pass
    target.mkdir(parents=True, exist_ok=True)
    marker = target / RESULTS_MARKER
    try:
        if not marker.exists():
            marker.write_text("BioA results directory\n", encoding="utf-8")
    except OSError:
        pass
    upsert_project_field(
        db,
        project_id=project.id,
        key=OUTPUT_DIR_KEY,
        value=str(target),
        status="user_confirmed",
        source=source,
        evidence=str(target),
    )
    db.flush()
    return str(target)


def _inputs_satisfied(contract: SkillContract, ctx_map: dict[str, Any]) -> bool:
    """True when every required input already has a usable task/project value."""
    for key, spec in contract.inputs.items():
        if not spec.required:
            continue
        row = ctx_map.get(key)
        if row is None:
            return False
        if row.status not in ("user_confirmed", "file_verified", "agent_inferred"):
            return False
        if not (row.value_json or {}).get("value"):
            return False
    return True


def _activate_data_root(
    db: Session, project: Project, resolved: str, source: str = "user_text"
) -> str:
    normalized = str(Path(resolved).expanduser().resolve())
    project.data_root = normalized
    upsert_project_field(
        db,
        project_id=project.id,
        key="data_root",
        value=normalized,
        status="user_confirmed",
        source=source,
        evidence=normalized,
    )
    db.flush()
    return normalized


@dataclass
class ProjectChatResult:
    project_id: str
    state: str
    intent: str
    action: str
    skill: str | None
    task_id: str | None
    assistant: ProjectMessage
    missing_fields: list[str] = field(default_factory=list)
    question: str | None = None
    proposal: dict[str, Any] | None = None
    context: list = field(default_factory=list)
    outcome: ExecutionOutcome | None = None
    execution: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    note: str | None = None


def _join_notes(*notes: str | None) -> str | None:
    items = [note for note in notes if note]
    return "; ".join(items) if items else None



def _project_inline_inputs_dir(project: Project, settings: Settings) -> Path:
    return (Path(settings.data_dir) / "workspaces" / project.id / "inputs").resolve()


def _project_roots(
    project: Project,
    settings: Settings,
    extra_roots: list[str] | None = None,
) -> list[str]:
    """Allowed roots for a project, including BioA's own inline-input store."""
    extras = list(settings.allowed_root_list())
    for raw in extra_roots or []:
        if raw and raw not in extras:
            extras.append(raw)
    inline_dir = str(_project_inline_inputs_dir(project, settings))
    if inline_dir not in extras:
        extras.append(inline_dir)
    return combined_roots(project.data_root, extras)




def _param_ok(spec: ParamSpec, value: Any) -> bool:
    try:
        check_param_value(spec, value)
    except SkillContractError:
        return False
    return True


def _trusted_artifact_map(db: Session, project_id: str) -> tuple[set[str], dict[str, str]]:
    paths: set[str] = set()
    by_path: dict[str, str] = {}
    for artifact in list_project_artifacts(db, project_id):
        if artifact.kind == "log" or not artifact.path:
            continue
        paths.add(artifact.path)
        by_path[artifact.path] = artifact.id
        # Project-owned artifact directories (e.g. a multiple-output directory
        # such as outputs/tcga_download/expression_files/) are trusted as a
        # whole for downstream directory inputs.
        parent = Path(artifact.path).parent
        if parent != Path(artifact.path):
            paths.add(str(parent))
    return paths, by_path


def _augment_files_with_artifacts(
    files: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Expose tabular project artifacts (e.g. downloaded GEO files) to matching."""
    seen = {str(Path(f["path"]).resolve()) for f in files if f.get("path")}
    out = list(files)
    for artifact_name, entry in artifacts.items():
        raw_path = entry.get("path")
        if not raw_path:
            continue
        path = Path(str(raw_path))
        resolved = str(path.resolve())
        if resolved in seen:
            continue
        desc = describe_file(path, rel_path=artifact_name, name=path.name)
        if desc is None:
            continue
        desc["artifact"] = artifact_name
        out.append(desc)
        seen.add(resolved)
    return out


_ANALYSIS_INTENT_RE = re.compile(
    r"(?:差异|differential|deg|deseq2?|edger|limma|比较|对比|compare|contrast|"
    r"分析|analy[sz]e?|analysis|富集|enrich\w*|聚类|cluster\w*|热图|heatmap|"
    r"可视化|visuali[sz]e|pca|\bvs\.?\b|_vs_)",
    re.IGNORECASE,
)


def _request_wants_analysis(text: str | None) -> bool:
    """True when the user's original request asks for downstream analysis."""
    return bool(_ANALYSIS_INTENT_RE.search(text or ""))


def _task_origin_request_text(
    db: Session, project_id: str, task: Task | None
) -> str:
    """Return the original user request text that started a task/handoff chain."""
    if task is None:
        return ""
    try:
        req = get_project_value(db, project_id, f"analysis_request:{task.id}")
        if isinstance(req, dict):
            text = str(req.get("text") or "").strip()
            if text and text not in ("(confirm)", "(cancel)", "(message)"):
                return text
    except Exception:
        pass
    title = str(task.title or "").strip()
    if title and not title.startswith("续接 ") and title not in ("确认执行", "请继续"):
        return title
    return ""


def _infer_group_field_param(
    db: Session,
    *,
    task: Task,
    contract: SkillContract,
    series_matrix_path: str,
    contrast: str | None,
    origin_text: str | None,
    auto_select: bool,
    notes: list[str],
) -> str | None:
    """Infer and store an optional ``group_field`` param for extract tasks."""
    if "group_field" not in contract.params:
        return None
    ctx = get_context_map(db, task.id)
    row = ctx.get("group_field")
    if row is not None and (row.value_json or {}).get("value"):
        return str((row.value_json or {}).get("value"))
    meta = parse_series_matrix(series_matrix_path)
    if not meta or not meta.get("characteristics"):
        return None
    field, _err = resolve_group_field(
        meta,
        contrast=contrast,
        user_text=origin_text,
        auto_select=auto_select,
    )
    if not field:
        return None
    if auto_select and not contrast:
        _, reason = infer_group_field(meta)
        evidence = (
            f"inferred from series matrix characteristics field {field!r}"
            + (f" ({reason})" if reason else "")
        )
    elif contrast:
        evidence = f"resolved from contrast {contrast!r} against series matrix characteristics"
    else:
        evidence = "resolved from user request and series matrix characteristics"
    upsert_field(
        db,
        task_id=task.id,
        key="group_field",
        value=field,
        status="agent_inferred",
        source="data_inspection",
        evidence=evidence,
        is_required=False,
    )
    note_text = f"inferred group_field={field!r}: {evidence}"
    if note_text not in notes:
        notes.append(note_text)
    return field


def _infer_contrast_from_groups(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    groups: dict[str, int],
    notes: list[str],
    evidence_prefix: str = "inferred from group values",
) -> str | None:
    """Store an agent-inferred required ``contrast`` param when unambiguous."""
    if "contrast" not in contract.params:
        return None
    ctx = get_context_map(db, task.id)
    row = ctx.get("contrast")
    if row is not None and (row.value_json or {}).get("value"):
        return str((row.value_json or {}).get("value"))
    suggestion = suggest_contrast_from_groups(groups)
    if not suggestion:
        return None
    try:
        check_param_value(contract.params["contrast"], suggestion)
    except SkillContractError:
        return None
    group_text = "、".join(f"{k}({v})" for k, v in sorted(groups.items()))
    evidence = f"{evidence_prefix}: {group_text} → {suggestion}"
    upsert_field(
        db,
        task_id=task.id,
        key="contrast",
        value=suggestion,
        status="agent_inferred",
        source="handoff_inference",
        evidence=evidence,
        is_required=True,
    )
    note_text = f"inferred contrast={suggestion} ({evidence})"
    if note_text not in notes:
        notes.append(note_text)
    return suggestion


def _derive_group_from_series_matrix(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    files: list[dict[str, Any]],
    user_content: str | None,
    settings: Settings,
    notes: list[str],
) -> None:
    """Derive a sample/group table when a GEO series matrix provides metadata.

    Only triggers when ``group`` is a contract input and there is a series
    matrix candidate plus an existing counts input.  The grouping field is
    chosen from an explicit field name in the user's message or from the
    contrast group labels; otherwise the skill interview asks the user.
    """
    group_spec = contract.inputs.get("group")
    if group_spec is None:
        return
    ctx_map = get_context_map(db, task.id)
    counts_row = ctx_map.get("counts")
    counts_path = (
        (counts_row.value_json or {}).get("value") if counts_row is not None else None
    )
    if not isinstance(counts_path, str) or not Path(counts_path).is_file():
        return

    series_candidates = [
        f for f in files
        if f.get("path")
        and (
            f.get("role") == "series_matrix"
            or "series_matrix" in str(f.get("name", "")).lower()
        )
    ]
    contrast_row = ctx_map.get("contrast")
    contrast = (
        (contrast_row.value_json or {}).get("value")
        if contrast_row is not None else None
    )
    if not isinstance(contrast, str):
        contrast = None

    group_row = ctx_map.get("group")
    group_path = (
        (group_row.value_json or {}).get("value") if group_row is not None else None
    )
    if isinstance(group_path, str) and Path(group_path).is_file():
        prof = profile_input(group_path, group_spec)
        if prof.get("status") != "blocked":
            # Keep the derived group table unless the user explicitly asks for
            # a different characteristics field (e.g. "用 sex 分组").
            existing_field = None
            if group_row is not None and group_row.evidence_text:
                m_ev = re.search(r"field '([^']+)'", group_row.evidence_text)
                if m_ev:
                    existing_field = m_ev.group(1)
            desired_field = None
            if (
                user_content
                and user_content.strip() not in ("(confirm)", "(cancel)", "确认", "确认执行")
                and series_candidates
            ):
                meta = parse_series_matrix(series_candidates[0]["path"])
                if meta:
                    # Only override when the user actually names a
                    # characteristics field; a contrast alone should not
                    # replace an already-prepared group table.
                    field, _err = resolve_group_field(
                        meta,
                        contrast=None,
                        user_text=user_content,
                        auto_select=False,
                    )
                    if field and field != existing_field:
                        desired_field = field
            if not desired_field:
                return
            notes.append(
                f"re-deriving group table with user-requested field {desired_field!r} "
                f"(was {existing_field!r})"
            )
        else:
            notes.append(
                f"discarded incompatible group input {Path(group_path).name}: "
                + "; ".join(
                    str(i.get("message")) for i in prof.get("issues", [])[:2]
                    if i.get("severity") == "block"
                )
            )

    out_path = (
        Path(settings.data_dir) / "workspaces" / project.id
        / "normalized" / contract.name / task.id
        / "group_from_series_matrix.csv"
    )
    origin_text = user_content or _task_origin_request_text(db, project.id, task)
    wants_analysis = _request_wants_analysis(origin_text)
    for candidate in series_candidates:
        info, error = derive_group_table(
            candidate["path"],
            counts_path,
            out_path,
            contrast=contrast,
            user_text=user_content,
            auto_select=wants_analysis or bool(contract.handoff),
        )
        if info is None:
            if error:
                notes.append(f"group derivation from series_matrix skipped: {error}")
            continue
        required = set(required_keys(contract))
        inferred = bool(info.get("inferred"))
        evidence = (
            f"derived from {candidate.get('rel_path') or candidate['name']} "
            f"field {info['group_field']!r} ({info['sample_id_source']})"
        )
        if inferred:
            reason = info.get("inference_reason") or ""
            evidence += " [agent-inferred grouping field" + (
                f": {reason}" if reason else ""
            ) + "]"
        upsert_field(
            db,
            task_id=task.id,
            key="group",
            value=info["path"],
            status="file_verified",
            source="derived",
            evidence=evidence,
            is_required="group" in required,
        )
        sha = sha256_file(info["path"])
        db.add(
            Artifact(
                task_id=task.id,
                kind="table",
                path=str(Path(info["path"]).resolve()),
                sha256=sha,
                size_bytes=Path(info["path"]).stat().st_size,
                meta_json={
                    "artifact": "derived:group",
                    "source": "series_matrix_metadata",
                    "group_field": info["group_field"],
                    "sample_id_source": info["sample_id_source"],
                    "series_matrix": candidate["path"],
                    "inferred": inferred,
                    "inference_reason": info.get("inference_reason") or "",
                },
            )
        )
        db.flush()
        groups = ", ".join(
            f"{k}({v})" for k, v in sorted(info["groups"].items())
        )
        note_text = (
            f"derived group table from series_matrix field {info['group_field']!r} "
            f"({info['n_samples']} samples: {groups})"
        )
        if inferred:
            note_text += (
                f" — inferred grouping field ({info.get('inference_reason') or 'heuristic'}), "
                "please verify in the proposal"
            )
        notes.append(note_text)
        # When the user asked for differential analysis without spelling out a
        # contrast, suggest the obvious case-vs-control comparison so the flow
        # does not dead-end on a missing contrast parameter.
        if wants_analysis and "contrast" in contract.params and not contrast:
            _infer_contrast_from_groups(
                db,
                project=project,
                task=task,
                contract=contract,
                groups=dict(info["groups"]),
                notes=notes,
                evidence_prefix=f"inferred from series_matrix field {info['group_field']!r}",
            )
        return


def _infer_geo_extract_params(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    readiness: Any,
    notes: list[str],
) -> None:
    """Pre-fill extract params so a GEO metadata-only download never dead-ends.

    When a series matrix ships metadata only and a supplementary counts input
    is available, set ``expression_source=counts``; when characteristics fields
    are categorical, propose a ``group_field`` (and, if the original request
    asked for analysis, the obvious case-vs-control ``contrast``).  All values
    are recorded as ``agent_inferred`` and still require user confirmation in
    the proposal.
    """
    if contract.name != "geo_series_matrix_extract":
        return
    if "group_field" not in contract.params:
        return
    inputs = dict(getattr(readiness, "inputs", None) or {})
    sm_path = inputs.get("series_matrix")
    if not isinstance(sm_path, str) or not Path(sm_path).is_file():
        return
    meta = parse_series_matrix(sm_path)
    if not meta:
        return
    ctx = get_context_map(db, task.id)
    origin_text = _task_origin_request_text(db, project.id, task)
    wants_analysis = _request_wants_analysis(origin_text)

    counts_path = inputs.get("counts")
    if (
        meta.get("has_expression") is False
        and isinstance(counts_path, str)
        and Path(counts_path).is_file()
        and "expression_source" not in ctx
    ):
        upsert_field(
            db,
            task_id=task.id,
            key="expression_source",
            value="counts",
            status="agent_inferred",
            source="data_inspection",
            evidence=(
                "series matrix contains metadata only; expression values come "
                f"from {Path(counts_path).name}"
            ),
            is_required=False,
        )
        note = (
            "series matrix 仅含样本元数据，已推断 expression_source=counts"
        )
        if note not in notes:
            notes.append(note)

    field = _infer_group_field_param(
        db,
        task=task,
        contract=contract,
        series_matrix_path=sm_path,
        contrast=None,
        origin_text=origin_text,
        auto_select=True,
        notes=notes,
    )
    if not field:
        return
    chars = meta.get("characteristics") or {}
    groups: dict[str, int] = {}
    for raw in chars.get(field, []):
        value = str(raw).strip()
        if value:
            groups[value] = groups.get(value, 0) + 1
    if (
        wants_analysis
        and "contrast" in contract.params
        and len(groups) >= 2
    ):
        _infer_contrast_from_groups(
            db,
            project=project,
            task=task,
            contract=contract,
            groups=groups,
            notes=notes,
            evidence_prefix=f"inferred from series_matrix field {field!r}",
        )


def _series_matrix_has_expression(path: str | Path) -> bool | None:
    meta = parse_series_matrix(path)
    if not meta:
        return None
    return bool(meta.get("has_expression"))


def _geo_group_field_question(
    files: list[dict[str, Any]],
    contract: SkillContract,
    readiness: Any,
) -> str | None:
    """Explain available GEO characteristics fields instead of asking for a file."""
    if "group" not in contract.inputs or "group" not in (readiness.missing_inputs or []):
        return None
    candidates = [
        item for item in files
        if item.get("path")
        and (
            item.get("role") == "series_matrix"
            or "series_matrix" in str(item.get("name", "")).lower()
        )
        and Path(str(item["path"])).is_file()
    ]
    for item in candidates:
        meta = parse_series_matrix(item["path"])
        if not meta:
            continue
        chars = meta.get("characteristics") or {}
        order = meta.get("field_order") or []
        if not order:
            continue
        suggested, reason = infer_group_field(meta)
        lines = [
            f"检测到 GEO series matrix（{item.get('rel_path') or item.get('name')}），"
            "可以从其样本元数据自动生成 sample,group 分组表。可用 characteristics 字段："
        ]
        for field in order[:10]:
            vals = [str(v).strip() for v in chars.get(field, []) if str(v).strip()]
            counts: dict[str, int] = {}
            for val in vals:
                counts[val] = counts.get(val, 0) + 1
            top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
            shown = "、".join(f"{k}({v})" for k, v in top)
            mark = "（推荐）" if suggested and field == suggested else ""
            lines.append(f"- {field}{mark}：{shown}")
        if suggested:
            lines.append(
                f"建议使用字段 {suggested!r}（{reason or '按字段名与取值分布推断'}），"
                "并据此生成分组表后再做差异分析。"
            )
        lines.append(
            "请直接回复要使用的字段名（例如 cancer status），或提供 sample,group 注释文件。"
        )
        return "\n".join(lines)
    return None


def _format_proposal_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _truncate_text(value: Any, limit: int = 220) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _confidence_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if hasattr(value, "to_dict"):
        try:
            return dict(value.to_dict())
        except Exception:
            pass
    if isinstance(value, dict):
        return {
            "score": value.get("score"),
            "level": value.get("level"),
            "reason": value.get("reason"),
        }
    return {}


def _data_understanding_groups(
    spec: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (group preview, group confirmation statement metadata)."""
    design = getattr(spec, "experimental_design", None)
    raw_groups = (
        design.get("groups")
        if isinstance(design, dict) and isinstance(design.get("groups"), dict)
        else {}
    )
    groups: dict[str, Any] = {}
    for name, members in raw_groups.items():
        if isinstance(members, list):
            cleaned = [str(item) for item in members]
            groups[str(name)] = {
                "n_samples": len(cleaned),
                "samples": cleaned[:10],
            }
        else:
            groups[str(name)] = {
                "n_samples": members if isinstance(members, int) else None,
                "samples": [],
            }
    if groups:
        declaration = "、".join(
            f"{name}({info.get('n_samples')})" for name, info in groups.items()
        )
        statement = f"确认本方案将同时确认样本分组：{declaration}；未重新推断分组。"
        required = True
    else:
        statement = "样本分组尚未确认；系统不会自动推断或编造分组。"
        required = False
    status = "undetermined"
    if spec is not None and hasattr(spec, "field_status"):
        try:
            status = spec.field_status("experimental_design").value
        except Exception:
            status = "undetermined"
    confirmation = {
        "required_on_approval": required,
        "status": status,
        "statement": statement,
        "uninferred": True,
    }
    return groups, confirmation


def _data_understanding_summary(
    understanding: Any,
    *,
    spec: Any = None,
    understanding_path: str | None = None,
) -> dict[str, Any]:
    """Compact, JSON-safe DataUnderstanding summary for context/proposal."""
    if understanding is None:
        return {}
    evidence: list[dict[str, Any]] = []
    for item in list(getattr(understanding, "evidence", None) or [])[:8]:
        if not isinstance(item, dict):
            continue
        evidence.append(
            {
                "type": item.get("type"),
                "description": _truncate_text(item.get("description")),
                "source": item.get("source"),
                "strength": item.get("strength"),
            }
        )
    groups, group_confirmation = _data_understanding_groups(spec)
    understanding_sha256 = None
    if understanding_path:
        try:
            target = Path(understanding_path)
            if target.is_file():
                understanding_sha256 = sha256_file(target)
        except OSError:
            understanding_sha256 = None
    fields_view: dict[str, Any] = {}
    raw_fields = getattr(understanding, "fields", None) or {}
    if isinstance(raw_fields, dict):
        for key, value in raw_fields.items():
            if isinstance(value, dict):
                fields_view[str(key)] = {
                    "status": value.get("status"),
                    "requires_confirmation": bool(value.get("requires_confirmation")),
                }
    candidate_groups = [
        dict(item)
        for item in (getattr(understanding, "candidate_group_columns", None) or [])
        if isinstance(item, dict)
    ]
    return {
        "schema_version": getattr(understanding, "schema_version", None),
        "dataset_id": getattr(understanding, "dataset_id", None),
        "understanding_path": understanding_path,
        "understanding_sha256": understanding_sha256,
        "inferred_data_type": getattr(understanding, "inferred_data_type", None),
        "data_type_confidence": _confidence_dict(
            getattr(understanding, "data_type_confidence", None)
        ),
        "inferred_expression_type": getattr(
            understanding, "inferred_expression_type", None
        ),
        "expression_type_confidence": _confidence_dict(
            getattr(understanding, "expression_type_confidence", None)
        ),
        "candidate_gene_column": getattr(
            understanding, "candidate_gene_column", None
        ),
        "gene_column_confidence": _confidence_dict(
            getattr(understanding, "gene_column_confidence", None)
        ),
        "candidate_sample_columns": list(
            getattr(understanding, "candidate_sample_columns", None) or []
        ),
        "sample_columns_count": len(
            getattr(understanding, "candidate_sample_columns", None) or []
        ),
        "sample_columns_confidence": _confidence_dict(
            getattr(understanding, "sample_columns_confidence", None)
        ),
        "candidate_group_column": getattr(
            understanding, "candidate_group_column", None
        ),
        "candidate_group_columns": candidate_groups,
        "group_column_confidence": _confidence_dict(
            getattr(understanding, "group_column_confidence", None)
        ),
        "required_user_confirmations": list(
            getattr(understanding, "required_user_confirmations", None) or []
        ),
        "warnings": list(getattr(understanding, "warnings", None) or []),
        "evidence": evidence,
        "observations": list(getattr(understanding, "observations", None) or []),
        "fields": fields_view,
        "groups": groups,
        "group_confirmation": group_confirmation,
    }


def _proposal_understanding_lines(du: dict[str, Any]) -> list[str]:
    lines = ["数据理解（DataUnderstanding）："]
    dt = du.get("inferred_data_type") or "unknown"
    dt_conf = du.get("data_type_confidence") or {}
    dt_bits = []
    if dt_conf.get("level"):
        dt_bits.append(f"置信度 {dt_conf['level']}")
    if dt_conf.get("reason"):
        dt_bits.append(f"理由：{_truncate_text(dt_conf['reason'], 120)}")
    lines.append(
        f"- 推断数据类型：{dt}" + (f"（{'；'.join(dt_bits)}）" if dt_bits else "")
    )
    expr = du.get("inferred_expression_type") or "unknown"
    expr_conf = du.get("expression_type_confidence") or {}
    expr_bits = []
    if expr_conf.get("level"):
        expr_bits.append(f"置信度 {expr_conf['level']}")
    expr_status = ((du.get("fields") or {}).get("expression_scale") or {}).get("status")
    if expr_status:
        expr_bits.append(f"状态 {expr_status}")
    if expr_conf.get("reason"):
        expr_bits.append(_truncate_text(expr_conf["reason"], 120))
    lines.append(
        f"- 推断表达类型/尺度：{expr}"
        + (f"（{'；'.join(expr_bits)}）" if expr_bits else "")
    )
    gene = du.get("candidate_gene_column")
    gene_conf = (du.get("gene_column_confidence") or {}).get("level")
    lines.append(
        f"- 候选基因列：{gene or '未识别'}"
        + (f"（置信度 {gene_conf}）" if gene_conf else "")
    )
    sample_cols = list(du.get("candidate_sample_columns") or [])
    sample_preview = "、".join(sample_cols[:6]) + ("..." if len(sample_cols) > 6 else "")
    lines.append(
        f"- 候选样本列：{len(sample_cols)} 个"
        + (f"（{sample_preview}）" if sample_cols else "")
    )
    group_col = du.get("candidate_group_column")
    group_conf = (du.get("group_column_confidence") or {}).get("level")
    ranked = list(du.get("candidate_group_columns") or [])
    ranked_txt = ""
    if ranked:
        ranked_txt = "；候选：" + "、".join(
            f"{item.get('column')}(score={item.get('score')}, margin={item.get('margin')})"
            for item in ranked[:3]
        )
    lines.append(
        f"- 候选分组列：{group_col or '未识别'}"
        + (f"（置信度 {group_conf}）" if group_conf else "")
        + ranked_txt
    )
    groups = du.get("groups") or {}
    if groups:
        parts = []
        for name, info in groups.items():
            samples = info.get("samples") or []
            sample_txt = "、".join(str(s) for s in samples)
            parts.append(
                f"{name}（{info.get('n_samples')} 个样本"
                + (f"：{sample_txt}" if sample_txt else "")
                + "）"
            )
        lines.append("- 样本分组：" + "；".join(parts))
    statement = (du.get("group_confirmation") or {}).get("statement")
    if statement:
        lines.append(f"- {statement}")
    confirmations = list(du.get("required_user_confirmations") or [])
    if confirmations:
        lines.append("- 待确认项：" + "、".join(str(item) for item in confirmations))
    warnings = list(du.get("warnings") or [])
    if warnings:
        lines.append("- 数据理解提示：" + "；".join(str(w) for w in warnings[:5]))
    evidence = list(du.get("evidence") or [])
    if evidence:
        ev = evidence[0]
        desc = _truncate_text(ev.get("description"), 120)
        if desc:
            lines.append(f"- 关键证据：{desc}")
    if du.get("understanding_path"):
        sha = du.get("understanding_sha256")
        lines.append(
            f"- 数据理解文件：{du['understanding_path']}"
            + (f"（sha256={sha}）" if sha else "")
        )
    return lines


def _proposal_text(proposal: dict[str, Any], description: str | None = None) -> str:
    suffix = f"（{description}）" if description else ""
    lines = [f"准备执行技能 {proposal['skill']}{suffix}。", "输入："]
    if proposal["inputs"]:
        lines += [f"- {key}: {value}" for key, value in proposal["inputs"].items()]
    else:
        lines.append("- （无）")
    selection = proposal.get("sample_selection")
    if isinstance(selection, dict):
        parts = selection_display_parts(selection)
        if parts:
            lines.append("样本筛选：" + "；".join(parts))
    lines.append("参数：")
    if proposal["params"]:
        lines += [
            f"- {key}: {_format_proposal_value(value)}"
            for key, value in proposal["params"].items()
        ]
    else:
        lines.append("- （全部使用默认值）")
    if proposal["defaults_applied"]:
        defaults = proposal.get("defaults") or {}
        parts = [
            f"{name}={_format_proposal_value(defaults[name])}"
            if name in defaults
            else str(name)
            for name in proposal["defaults_applied"]
        ]
        lines.append("默认项：" + "、".join(parts))
    gc = proposal.get("group_candidates") or {}
    gc_fields = gc.get("fields") or []
    if gc_fields:
        source_name = gc.get("source") or "样本注释表"
        lines.append(f"可选分组字段（来自 {source_name}）：")
        for field in gc_fields:
            values = field.get("values") or {}
            shown = "、".join(
                f"{name} {count}" for name, count in list(values.items())[:10]
            )
            mark = "（当前使用）" if field.get("field") == gc.get("selected_field") else ""
            lines.append(f"- {field.get('field')}{mark}：{shown}")
        lines.append(
            "如需更换分组字段，直接说明字段名（例如“用 sex 分组”），"
            "或继续确认默认字段。"
        )
    adaptation = proposal.get("adaptation") or []
    if adaptation:
        lines.append("输入适配（原文件保持不变，将使用规范化副本）：")
        seen_details: set[str] = set()
        for rec in adaptation:
            labels = "、".join(
                _ADAPT_OP_LABELS.get(op.get("op"), str(op.get("op")))
                for op in rec.get("ops") or []
            )
            lines.append(
                f"- {rec['input']}: {Path(rec['source']).name} → "
                f"{Path(rec['output']).name}（{labels}）"
            )
            for detail in rec.get("details") or []:
                if detail and detail not in seen_details:
                    lines.append(f"  · {detail}")
                    seen_details.add(detail)
    ds = proposal.get("dataset_spec")
    if isinstance(ds, dict):
        scale_rec = (ds.get("fields") or {}).get("expression_scale") or {}
        design = ds.get("experimental_design") or {}
        groups = design.get("groups") if isinstance(design, dict) else None
        group_text = (
            "、".join(f"{k}({len(v) if isinstance(v, list) else v})" for k, v in groups.items())
            if isinstance(groups, dict) and groups
            else "NA"
        )
        lines.append(
            f"数据集画像：dataset_spec {ds.get('dataset_id')}；"
            f"data_type={ds.get('data_type')}；"
            f"表达尺度={ds.get('expression_scale')}({scale_rec.get('status', 'unknown')})；"
            f"分组={group_text}"
        )
    du = proposal.get("data_understanding")
    if isinstance(du, dict) and du:
        lines.extend(_proposal_understanding_lines(du))
    for warning in proposal.get("warnings") or []:
        lines.append(f"⚠ 风险提示：{warning}")
    plan_card = proposal.get("plan_card")
    if isinstance(plan_card, str) and plan_card.strip():
        lines.append("")
        lines.append(plan_card)
    lines.append("确认无误请回复“确认/运行”，或点击确认按钮。")
    return "\n".join(lines)


_ADAPT_OP_LABELS = {
    "transpose_table": "转置矩阵",
    "rename_columns": "重命名列",
    "rename_first_column": "重命名首列",
    "select_columns": "选择列",
    "reorder_columns": "调整列顺序",
    "drop_blank_rows": "丢弃空行",
    "trim_values": "清理空白",
    "rename_column_values": "标准化列值",
    "filter_rows": "过滤行",
    "dedupe_first_column_sum": "合并重复基因",
    "melt_group_indicator": "宽表转长表",
    "transcode_text": "转码 UTF-8",
}


_SAMPLE_SELECTION_CONTEXT_KEY = "__sample_selection__"
_LEGACY_GROUP_SELECTION_CONTEXT_KEY = "__group_selection__"
_SAMPLE_SELECTION_ORIGIN_KEY = "__sample_selection_origin__"
_LEGACY_GROUP_SELECTION_ORIGIN_KEY = "__group_selection_origin__"
_COLUMN_MAPPING_CONTEXT_KEY = "__column_mapping__"
_COLUMN_MAPPING_ORIGIN_KEY = "__column_mapping_origin__"


def _column_clarification_key(task_id: str) -> str:
    return f"column_mapping_clarification:{task_id}"


def _latest_user_message_text(db: Session, project_id: str) -> str:
    for msg in reversed(list_project_messages(db, project_id, limit=6)):
        if msg.role != "user":
            continue
        content = (msg.content or "").strip()
        if content and content not in ("(confirm)", "(cancel)"):
            return content
    return ""


def _input_keys(contract: SkillContract, inputs: dict[str, Any]) -> tuple[str | None, str | None]:
    group_key: str | None = None
    counts_key: str | None = None
    if "group" in inputs:
        group_key = "group"
    for key, spec in contract.inputs.items():
        if key not in inputs:
            continue
        prof = resolve_profile(spec)
        if prof == "sample_group_table" and group_key is None:
            group_key = key
        elif prof == "counts_matrix" and counts_key is None:
            counts_key = key
    return group_key, counts_key


def _counts_sample_columns(path: str | Path) -> list[str]:
    try:
        from bioa.data.profiler import DataProfiler

        prof = DataProfiler().inspect(Path(path))
        return [str(s) for s in (prof.sample_columns or []) if str(s).strip()]
    except Exception:
        return []


def _selection_scope(contract: SkillContract, inputs: dict[str, Any]) -> dict[str, Any]:
    """Available groups/samples for subset parsing across all input profiles.

    Uses the shared preprocessing role analyzer so canonical group tables,
    generic metadata/traits tables, counts/expression matrices and generic
    numeric matrices are all recognized consistently.
    """
    from bioa.data.preprocessing import build_selection_scope

    try:
        return build_selection_scope(contract, inputs)
    except Exception:
        logger.debug("preprocessing selection scope failed; falling back", exc_info=True)
    group_key, counts_key = _input_keys(contract, inputs)
    groups: dict[str, list[str]] = {}
    available_groups: list[str] = []
    available_samples: list[str] = []
    if group_key is not None:
        group_path = inputs.get(group_key)
        if isinstance(group_path, (str, Path)) and Path(group_path).is_file():
            info = read_group_table_info(group_path)
            if info:
                groups = {
                    str(k): [str(s) for s in v]
                    for k, v in (info.get("groups") or {}).items()
                }
                available_groups = list(groups.keys())
                available_samples = [str(s) for s in (info.get("samples") or [])]
    if not available_samples and counts_key is not None:
        counts_path = inputs.get(counts_key)
        if isinstance(counts_path, (str, Path)) and Path(counts_path).is_file():
            available_samples = _counts_sample_columns(counts_path)
    return {
        "group_key": group_key,
        "counts_key": counts_key,
        "groups": groups,
        "available_groups": available_groups,
        "available_samples": available_samples,
    }


def _stored_selection_context(db: Session, task_id: str) -> dict[str, Any] | None:
    ctx = get_context_map(db, task_id)
    for key in (
        _SAMPLE_SELECTION_CONTEXT_KEY,
        _LEGACY_GROUP_SELECTION_CONTEXT_KEY,
    ):
        row = ctx.get(key)
        if row is not None:
            value = (row.value_json or {}).get("value")
            if isinstance(value, dict):
                return value
    return None


def _resolve_sample_selection(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    inputs: dict[str, Any],
) -> dict[str, Any] | None:
    """Resolve a user-requested sample/group subset for this task turn.

    Supports group-level, sample-level and combined selection; the canonical
    selection object is parsed from the latest user message and persisted in
    task context so follow-up confirmations (e.g. "确认") keep the subset.
    """
    scope = _selection_scope(contract, inputs)
    if not scope["available_groups"] and not scope["available_samples"]:
        return None
    text = _latest_user_message_text(db, project.id)
    stored = _stored_selection_context(db, task.id)

    if wants_clear_group_selection(text):
        for key in (
            _SAMPLE_SELECTION_CONTEXT_KEY,
            _LEGACY_GROUP_SELECTION_CONTEXT_KEY,
        ):
            delete_field(db, task_id=task.id, key=key)
        return None

    parsed = build_sample_selection(
        text,
        available_groups=scope["available_groups"],
        available_samples=scope["available_samples"],
        groups=scope["groups"],
    )
    if parsed is None and isinstance(stored, dict):
        parsed = validate_stored_selection(
            stored,
            available_groups=scope["available_groups"],
            available_samples=scope["available_samples"],
            groups=scope["groups"],
        )
    if parsed is None:
        return None
    compare_keys = (
        "keep_groups",
        "excluded_groups",
        "keep_samples",
        "excluded_samples",
        "explicit_sample_filter",
    )
    same = isinstance(stored, dict) and all(
        (stored.get(key) or None) == (parsed.get(key) or None)
        for key in compare_keys
    )
    if not same:
        upsert_field(
            db,
            task_id=task.id,
            key=_SAMPLE_SELECTION_CONTEXT_KEY,
            value=parsed,
            status="user_confirmed",
            source="user_text",
            evidence=f"sample/group subset requested: {text[:160]}",
            is_required=False,
        )
        delete_field(db, task_id=task.id, key=_LEGACY_GROUP_SELECTION_CONTEXT_KEY)
    return parsed


def _available_input_columns(inputs: dict[str, Any]) -> list[str]:
    try:
        headers = collect_input_columns(inputs)
    except Exception:
        logger.debug("could not read input headers for column mapping", exc_info=True)
        return []
    ordered: list[str] = []
    for cols in headers.values():
        for col in cols:
            col_s = str(col)
            if col_s not in ordered:
                ordered.append(col_s)
    return ordered


def _resolve_column_mapping(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    inputs: dict[str, Any],
    roots: list[str],
    trusted: set[str],
) -> tuple[dict[str, str] | None, Readiness | None]:
    """Parse explicit user column mappings and persist them for traceability.

    Returns ``(mapping, restored_readiness)``.  ``restored_readiness`` is only
    populated when the user explicitly cleared a previous mapping and the
    original input paths were restored.
    """
    text = _latest_user_message_text(db, project.id)
    ctx = get_context_map(db, task.id)
    stored_row = ctx.get(_COLUMN_MAPPING_CONTEXT_KEY)
    clarify_state = get_project_value(
        db, project.id, _column_clarification_key(task.id)
    )
    if not isinstance(clarify_state, dict) or not clarify_state:
        clarify_state = None
    if wants_clear_column_mapping(text):
        delete_project_field(db, project.id, _column_clarification_key(task.id))
        origin_row = ctx.get(_COLUMN_MAPPING_ORIGIN_KEY)
        origin = (
            (origin_row.value_json or {}).get("value")
            if origin_row is not None else None
        )
        restored: Readiness | None = None
        if isinstance(origin, dict) and origin:
            required = set(required_keys(contract))
            for key, source in origin.items():
                if (
                    key in contract.inputs
                    and isinstance(source, str)
                    and Path(source).is_file()
                ):
                    upsert_field(
                        db,
                        task_id=task.id,
                        key=key,
                        value=source,
                        status="user_confirmed",
                        source="user_text",
                        evidence="column mapping cleared; restored original input",
                        is_required=key in required,
                    )
            for key in (_COLUMN_MAPPING_CONTEXT_KEY, _COLUMN_MAPPING_ORIGIN_KEY):
                delete_field(db, task_id=task.id, key=key)
            restored = compute_readiness(
                contract, get_context_map(db, task.id), roots, trusted_paths=trusted
            )
        else:
            delete_field(db, task_id=task.id, key=_COLUMN_MAPPING_CONTEXT_KEY)
        return None, restored

    available = _available_input_columns(inputs)
    state_columns = available_columns_from_state(clarify_state)
    available_for_parse = list(available)
    for col in state_columns:
        if col not in available_for_parse:
            available_for_parse.append(col)
    parsed = parse_column_mapping_text(
        text, available_columns=available_for_parse or None
    )
    if not parsed and clarify_state and wants_confirm_column_mapping(text, clarify_state):
        parsed = suggested_mapping_from_state(clarify_state) or None
    stored_value = (
        (stored_row.value_json or {}).get("value")
        if stored_row is not None else None
    )
    stored_mapping = (
        dict(stored_value.get("mapping") or {})
        if isinstance(stored_value, dict)
        and isinstance(stored_value.get("mapping"), dict)
        else {}
    )
    available_keys = {
        re.sub(r"\s+", "", str(c).strip().casefold()) for c in available
    }
    # Keep earlier mappings only while their source columns are still present
    # in the raw inputs (e.g. a previous turn was blocked before the mapped
    # copy was bound into task context).  Once the mapped copy is bound, the
    # source columns are gone and re-applying would be a no-op/error.
    applicable_stored = {
        src: dst for src, dst in stored_mapping.items()
        if re.sub(r"\s+", "", str(src).strip().casefold()) in available_keys
    }
    merged: dict[str, str] = dict(applicable_stored)
    if parsed:
        merged.update(parsed)
    if not merged:
        return None, None
    if parsed or merged != stored_mapping:
        info = {
            "schema": COLUMN_MAPPING_SCHEMA,
            "mapping": dict(merged),
            "source_text": (
                text[:300] if parsed
                else str(
                    (stored_value or {}).get("source_text") or ""
                )[:300]
            ),
        }
        upsert_field(
            db,
            task_id=task.id,
            key=_COLUMN_MAPPING_CONTEXT_KEY,
            value=info,
            status="user_confirmed",
            source="user_text",
            evidence="explicit user column mapping: " + ", ".join(
                f"{src}->{dst}" for src, dst in merged.items()
            ),
            is_required=False,
        )
        return merged, None
    # Stored mapping still applicable on unchanged raw inputs.
    return merged, None


def _adapt_inputs_if_needed(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    readiness,
    roots: list[str],
    trusted: set[str],
    settings: Settings,
    notes: list[str],
    provider: LLMProvider | None = None,
):
    """Profile inputs against declared formats and adapt if needed.

    Returns ``(readiness, adaptation_records, blocked_question)``.  Adapted
    files are written to the project normalized workspace, recorded as
    artifacts/provenance, and bound into task context; original files are
    never modified.
    """
    if not readiness.ready or not readiness.inputs:
        return readiness, None, None
    out_dir = (
        Path(settings.data_dir) / "workspaces" / project.id
        / "normalized" / contract.name / task.id
    )
    column_mapping, restored_readiness = _resolve_column_mapping(
        db,
        project=project,
        task=task,
        contract=contract,
        inputs=readiness.inputs,
        roots=roots,
        trusted=trusted,
    )
    if restored_readiness is not None:
        readiness = restored_readiness
        if not readiness.ready or not readiness.inputs:
            return readiness, None, None
    _params_in = dict(getattr(readiness, "params", None) or {})
    # Confirm skill input column requirements BEFORE any adaptation/analysis.
    # When required columns are missing (e.g. user headers are a1/a2/a3 instead
    # of time/status/group), ask the user to confirm/specify a mapping using
    # their real headers and value examples instead of letting the R script
    # fail at execution time.
    clarification = analyze_input_columns(
        contract,
        readiness.inputs,
        params=_params_in,
        mapping=column_mapping,
    )
    if clarification:
        clarify = clarification_state(
            contract,
            task.id,
            readiness.inputs,
            params=_params_in,
            mapping=column_mapping,
            analysis=clarification,
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=_column_clarification_key(task.id),
            value=clarify,
            status="agent_inferred",
            source="column_requirement_check",
            evidence="input columns do not match skill requirements; awaiting user mapping confirmation",
        )
        return (
            readiness,
            None,
            format_column_clarification_question(contract.name, clarify),
        )
    delete_project_field(db, project.id, _column_clarification_key(task.id))
    if wants_clear_group_selection(_latest_user_message_text(db, project.id)):
        ctx_before = get_context_map(db, task.id)
        sel_row = (
            ctx_before.get(_SAMPLE_SELECTION_CONTEXT_KEY)
            or ctx_before.get(_LEGACY_GROUP_SELECTION_CONTEXT_KEY)
        )
        origin_row = (
            ctx_before.get(_SAMPLE_SELECTION_ORIGIN_KEY)
            or ctx_before.get(_LEGACY_GROUP_SELECTION_ORIGIN_KEY)
        )
        origin = (origin_row.value_json or {}).get("value") if origin_row is not None else None
        if sel_row is not None and isinstance(origin, dict):
            required_keys_set = set(required_keys(contract))
            for key, source in origin.items():
                if key in contract.inputs and isinstance(source, str) and Path(source).is_file():
                    upsert_field(
                        db,
                        task_id=task.id,
                        key=key,
                        value=source,
                        status="user_confirmed",
                        source="user_text",
                        evidence="sample selection cleared; restored original input",
                        is_required=key in required_keys_set,
                    )
            for key in (
                _SAMPLE_SELECTION_CONTEXT_KEY,
                _LEGACY_GROUP_SELECTION_CONTEXT_KEY,
                _SAMPLE_SELECTION_ORIGIN_KEY,
                _LEGACY_GROUP_SELECTION_ORIGIN_KEY,
            ):
                delete_field(db, task_id=task.id, key=key)
            notes.append("sample selection cleared; restored original inputs")
            readiness = compute_readiness(
                contract, get_context_map(db, task.id), roots, trusted_paths=trusted
            )
    sample_selection = _resolve_sample_selection(
        db,
        project=project,
        task=task,
        contract=contract,
        inputs=readiness.inputs,
    )
    if sample_selection is None:
        # The user asked to restrict to some groups ("只分析其中两个分组" /
        # "指定分组") without naming concrete labels: ask which groups to keep
        # instead of silently analyzing every group.
        scope = _selection_scope(contract, readiness.inputs)
        if scope.get("available_groups"):
            question = group_subset_clarification(
                _latest_user_message_text(db, project.id),
                scope.get("available_groups") or [],
            )
            if question:
                return readiness, None, question
    result = prepare_input_adaptation(
        contract,
        readiness.inputs,
        out_dir,
        provider=provider,
        params=_params_in,
        expression_scale=str(_params_in.get("expression_type") or "") or None,
        # Method/scale compatibility is clarified by DataInterviewer and then
        # hard-gated in _proposal_from_context / execute_and_record; keep
        # structural + data-integrity QC active here.
        enforce_method_safety=False,
        sample_selection=sample_selection,
        column_mapping=column_mapping,
    )
    column_mapping_info = result.get("column_mapping")
    if column_mapping_info is not None:
        if column_mapping_info.get("source_text") is None:
            source_text = _latest_user_message_text(db, project.id)
            if source_text:
                column_mapping_info = {
                    **column_mapping_info,
                    "source_text": source_text[:300],
                }
        task._bioa_column_mapping = column_mapping_info
        mapping_text = column_mapping_info.get("mapping") or {}
        if mapping_text:
            note = "column mapping: " + ", ".join(
                f"{src}->{dst}" for src, dst in mapping_text.items()
            )
            if note not in notes:
                notes.append(note)
    selection_info = result.get("selection")
    if selection_info is None and isinstance(sample_selection, dict):
        selection_info = sample_selection
    if selection_info is not None:
        task._bioa_sample_selection = selection_info
    if result.get("records"):
        selection_records = [
            rec for rec in result.get("records") or [] if rec.get("selection")
        ]
        if selection_records:
            ctx_now = get_context_map(db, task.id)
            origin_row = (
                ctx_now.get(_SAMPLE_SELECTION_ORIGIN_KEY)
                or ctx_now.get(_LEGACY_GROUP_SELECTION_ORIGIN_KEY)
            )
            origin = (
                (origin_row.value_json or {}).get("value")
                if origin_row is not None else None
            )
            origin = dict(origin) if isinstance(origin, dict) else {}
            for rec in selection_records:
                # Remember the original user-provided path so "取消筛选/使用全部
                # 样本" restores the raw file (even if format normalization
                # ran before subset selection in a chained plan).
                original = readiness.inputs.get(rec["input"])
                origin.setdefault(
                    rec["input"],
                    str(original) if original is not None else rec["source"],
                )
            upsert_field(
                db,
                task_id=task.id,
                key=_SAMPLE_SELECTION_ORIGIN_KEY,
                value=origin,
                status="user_confirmed",
                source="user_text",
                evidence="original inputs before sample/group subset selection",
                is_required=False,
            )
        for rec in result.get("records") or []:
            sel = rec.get("selection")
            if sel:
                parts = selection_display_parts(sel)
                if parts:
                    notes.append("sample selection: " + "；".join(parts))
                break
    if result.get("records"):
        mapping_records = [
            rec for rec in result.get("records") or []
            if rec.get("preprocessing_stage") == "column_mapping"
        ]
        if mapping_records:
            ctx_now = get_context_map(db, task.id)
            origin_row = ctx_now.get(_COLUMN_MAPPING_ORIGIN_KEY)
            origin = (
                (origin_row.value_json or {}).get("value")
                if origin_row is not None else None
            )
            origin = dict(origin) if isinstance(origin, dict) else {}
            for rec in mapping_records:
                original = readiness.inputs.get(rec["input"])
                origin.setdefault(
                    rec["input"],
                    str(original) if original is not None else rec["source"],
                )
            upsert_field(
                db,
                task_id=task.id,
                key=_COLUMN_MAPPING_ORIGIN_KEY,
                value=origin,
                status="user_confirmed",
                source="user_text",
                evidence="original inputs before user column mapping",
                is_required=False,
            )
        task._bioa_adaptation_records = list(result.get("records") or [])
    if result.get("pre_qc"):
        task._bioa_pre_qc = result.get("pre_qc")
        for issue in (result["pre_qc"].get("issues") or []):
            if issue.get("severity") == "WARNING":
                txt = f"科学 QC 警告：[{issue.get('code')}] {issue.get('message')}"
                if txt not in notes:
                    notes.append(txt)
    if result.get("pre_qc_error"):
        err_txt = f"科学 QC 执行异常（已记录）：{result['pre_qc_error']}"
        if err_txt not in notes:
            notes.append(err_txt)
    if result["status"] == "ok":
        return readiness, None, None
    if result["status"] == "blocked":
        return readiness, result.get("records") or None, result.get("question") or (
            "输入数据无法自动适配为技能要求的格式。"
        )

    records = result["records"]
    if result.get("llm_planned"):
        notes.append("LLM composed input adaptation plan (validated by pre-flight)")
    required = set(required_keys(contract))
    for rec in records:
        key = rec["input"]
        source = readiness.inputs[key]
        label = "/".join(
            _ADAPT_OP_LABELS.get(op.get("op"), str(op.get("op")))
            for op in rec.get("ops") or []
        )
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=rec["output"],
            status="file_verified",
            source="adaptation",
            evidence=f"adapted from {source} via {label}",
            is_required=key in required,
        )
        out_path = Path(rec["output"])
        selection_meta = rec.get("selection") or (
            result.get("selection")
            if isinstance(result.get("selection"), dict)
            else (
                sample_selection
                if isinstance(sample_selection, dict)
                else None
            )
        )
        db.add(
            Artifact(
                task_id=task.id,
                kind="table",
                path=str(out_path),
                sha256=rec["output_sha256"],
                size_bytes=out_path.stat().st_size,
                meta_json={
                    "artifact": f"normalized:{key}",
                    "source": "adaptation",
                    "skill": contract.name,
                    "input_key": key,
                    "original_path": rec["source"],
                    "original_sha256": rec["source_sha256"],
                    "ops": rec.get("ops") or [],
                    "preprocessing_stage": rec.get("preprocessing_stage")
                    or ("subset_selection" if rec.get("selection") else "format_adaptation"),
                    **({"selection": selection_meta} if selection_meta else {}),
                    **(
                        {"column_mapping": rec.get("column_mapping")}
                        if rec.get("column_mapping") else {}
                    ),
                },
            )
        )
        db.add(
            ProvenanceRecord(
                task_id=task.id,
                record_type="input_adaptation",
                payload_json=rec,
            )
        )
        note_text = (
            f"adapted input {key}: {Path(source).name} -> {out_path.name} "
            f"({label})"
        )
        if note_text not in notes:
            notes.append(note_text)
    task._bioa_adaptation_records = list(records)
    if result.get("pre_qc"):
        task._bioa_pre_qc = result.get("pre_qc")
    db.flush()
    trusted_after = set(trusted) | {rec["output"] for rec in records}
    ctx_map = get_context_map(db, task.id)
    readiness_after = compute_readiness(
        contract, ctx_map, roots, trusted_paths=trusted_after
    )
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted_after,
        notes=notes,
    )
    ctx_map = get_context_map(db, task.id)
    readiness_after = compute_readiness(
        contract, ctx_map, roots, trusted_paths=trusted_after
    )
    return readiness_after, records, None


def _field_norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", (text or "").strip().lower())


def _proposal_group_candidates(
    contract: SkillContract,
    readiness,
    proposal: dict[str, Any],
    adaptation: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Describe available grouping fields for colData-like sample metadata."""
    source: str | None = None
    selected_field: str | None = None
    if contract.name == "metadata_group_table":
        source = readiness.inputs.get("metadata")
        selected_field = readiness.params.get("group_field")
    elif "group" in contract.inputs:
        source = readiness.inputs.get("group")
        if adaptation:
            rec = next(
                (r for r in adaptation if r.get("input") == "group"), None
            )
            if rec is not None:
                source = rec.get("source") or source
                for op in rec.get("ops") or []:
                    if op.get("op") == "select_columns":
                        cols = (op.get("params") or {}).get("columns") or []
                        if len(cols) >= 2:
                            selected_field = str(cols[1])
                    elif op.get("op") == "rename_columns" and selected_field is None:
                        mapping = (op.get("params") or {}).get("mapping") or {}
                        for old_name, new_name in mapping.items():
                            if new_name == "group":
                                selected_field = str(old_name)
                                break
    if not source:
        return None
    fields = describe_group_candidates(source)
    if not fields:
        return None
    # For an ordinary two-column sample/group table, the contrast question
    # already lists the groups; only surface the extra panel when there are
    # multiple grouping fields or when the skill is metadata_group_table.
    if contract.name != "metadata_group_table" and len(fields) <= 1:
        return None
    if selected_field:
        norm_sel = _field_norm(selected_field)
        for field in fields:
            if _field_norm(field["field"]) == norm_sel:
                selected_field = field["field"]
                break
    elif contract.name == "metadata_group_table":
        default = next(
            (f for f in fields if f.get("is_group_like")), fields[0]
        )
        selected_field = default["field"]
    return {
        "source": Path(source).name,
        "fields": fields[:8],
        "selected_field": selected_field,
    }


def _apply_post_hoc_threshold_policy(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    proposal: dict[str, Any],
) -> None:
    """Mark threshold edits made after an existing result as post-hoc.

    Changing padj/lfc cutoffs after inspecting results to obtain more
    "significant" genes is p-hacking.  Such reruns are still allowed as a
    transparent sensitivity analysis, but must be labeled exploratory and
    recorded as post-hoc in the proposal, provenance and result text.
    """
    threshold_keys = [
        key for key in ("padj_cutoff", "lfc_cutoff") if key in contract.params
    ]
    if not threshold_keys:
        return
    previous = get_project_value(db, project.id, f"latest_run:{contract.name}")
    if not isinstance(previous, dict):
        return
    if previous.get("task_id") != task.id:
        # A follow-up threshold modification may create a new task; treat it
        # as post-hoc only when it targets the same dataset as the existing
        # result.
        prev_result = get_project_value(db, project.id, f"latest_result:{contract.name}")
        prev_ds = (
            previous.get("dataset_id")
            or (prev_result.get("dataset_id") if isinstance(prev_result, dict) else None)
        )
        cur_ds = proposal.get("dataset_spec_id")
        if not (prev_ds and cur_ds and prev_ds == cur_ds):
            return
    prev_params = previous.get("params")
    if not isinstance(prev_params, dict):
        return
    effective = {
        **(proposal.get("defaults") or {}),
        **(proposal.get("params") or {}),
    }
    changed: dict[str, dict[str, Any]] = {}
    for key in threshold_keys:
        if key not in prev_params or key not in effective:
            continue
        try:
            old_val = float(prev_params.get(key))
            new_val = float(effective.get(key))
        except (TypeError, ValueError):
            old_val, new_val = prev_params.get(key), effective.get(key)
            if old_val == new_val:
                continue
            changed[key] = {"previous": old_val, "current": new_val}
            continue
        if abs(old_val - new_val) > 1e-12:
            changed[key] = {"previous": prev_params.get(key), "current": effective.get(key)}
    if not changed:
        return
    # Force exploratory inference and record the post-hoc decision.
    params = proposal.setdefault("params", {})
    params["inference_type"] = "exploratory"
    defaults = proposal.setdefault("defaults", {})
    defaults.pop("inference_type", None)
    proposal["defaults_applied"] = [
        x for x in (proposal.get("defaults_applied") or []) if x != "inference_type"
    ]
    changed_txt = "、".join(
        f"{k}: {v['previous']} -> {v['current']}" for k, v in changed.items()
    )
    warning = (
        f"事后阈值选择（post-hoc）：本次阈值是在已有结果（{previous.get('run_id') or '上次运行'}）"
        f"基础上调整的（{changed_txt}）。已强制按探索性（exploratory）解读，"
        "不得作为确证性显著性结论，也不应据此宣称显著基因增多。"
    )
    if warning not in (proposal.get("warnings") or []):
        proposal.setdefault("warnings", []).append(warning)
    proposal["post_hoc_threshold"] = {
        "threshold_selected_post_hoc": True,
        "changed": changed,
        "previous_run_id": previous.get("run_id"),
        "previous_result_id": get_project_value(
            db, project.id, f"latest_result_id:{contract.name}"
        ),
        "warning": warning,
    }
    # Keep the typed context consistent with the forced exploratory label so
    # confirm-time snapshot verification does not see a spurious drift.
    upsert_field(
        db,
        task_id=task.id,
        key="inference_type",
        value="exploratory",
        status="agent_inferred",
        source="post_hoc_threshold_policy",
        evidence=changed_txt,
        is_required=False,
    )


def _proposal_risk_warnings(
    contract: SkillContract, proposal: dict[str, Any]
) -> list[str]:
    """Surface risks when the user's explicit choices conflict with data assumptions."""
    warnings: list[str] = []
    if contract.name == "differential_expression":
        params = proposal.get("params") or {}
        method = str(params.get("method") or "").lower()
        expression_type = str(params.get("expression_type") or "counts").lower()
        if method in ("edger", "deseq2") and expression_type not in ("counts", ""):
            detail = (
                "输入矩阵被判定为非 counts"
                f"（expression_type={expression_type}），但已按你的指定保留 "
                f"method={method} 执行；该方法基于 counts 假设，"
                "会对非整数表达值取整并标记为 exploratory，结果可能不可靠，请谨慎解读。"
            )
            if expression_type in ("logcpm", "log2cpm", "log2-cpm"):
                detail += "输入疑似 log 尺度；若包含负值，该方法将无法运行并会明确报错。"
            warnings.append(detail)
    return warnings


def _contract_required_r_packages(contract: SkillContract) -> list[str]:
    return [
        str(pkg)
        for pkg in ((contract.dependencies or {}).get("r_packages") or [])
        if str(pkg).strip()
    ]


def _missing_contract_r_packages(contract: SkillContract) -> list[str]:
    """Required R packages declared by the skill that are not currently loadable."""
    required = _contract_required_r_packages(contract)
    if not required or rscript_path() is None:
        return []
    status = package_status(required)
    return [
        name for name in required
        if not bool((status.get(name) or {}).get("installed"))
    ]


_WORKFLOW_SKILL_MARKER = "__workflow__"


def _contract_ctx_values(
    contract: SkillContract,
    ctx_map: dict[str, Any],
    readiness: Any,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    values: dict[str, Any] = {}
    statuses: dict[str, str] = {}
    sources: dict[str, str] = {}
    for key in contract.params:
        row = ctx_map.get(key)
        if row is None:
            continue
        payload = getattr(row, "value_json", None)
        if isinstance(payload, dict) and payload.get("value") is not None:
            values[key] = payload["value"]
            statuses[key] = str(getattr(row, "status", "") or "")
            sources[key] = str(getattr(row, "source", "") or "")
    for key, value in (getattr(readiness, "params", {}) or {}).items():
        if key not in values and value is not None:
            values[key] = value
            statuses[key] = "default"
            sources[key] = "default"
    return values, statuses, sources


def _evaluate_dataset_flow(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    readiness: Any,
    ctx_map: dict[str, Any],
    settings: Settings | None,
    notes: list[str],
) -> tuple[Any, str | None]:
    """Build DatasetSpec + run DataInterviewer; returns (flow_result, question_text)."""
    if not getattr(readiness, "ready", False) or not getattr(readiness, "inputs", None):
        return None, None
    param_values, param_statuses, param_sources = _contract_ctx_values(contract, ctx_map, readiness)
    compat = get_project_value(db, project.id, f"data_compat:{task.id}")
    design = get_project_value(db, project.id, f"data_design:{task.id}")
    save_dir = (
        Path(settings.data_dir) / "workspaces" / project.id
        if settings is not None
        else None
    )
    try:
        flow = build_dataset_flow(
            readiness.inputs,
            contract=contract,
            param_values=param_values,
            param_statuses=param_statuses,
            param_sources=param_sources,
            method_compatibility=compat if isinstance(compat, str) else None,
            design_override=design if isinstance(design, dict) else None,
            adaptation_records=list(getattr(task, "_bioa_adaptation_records", None) or []),
            save_dir=save_dir,
            allow_questions="expression_type" in contract.params,
        )
    except Exception:  # dataset flow must never block the main pipeline
        logger.exception("dataset flow evaluation failed")
        return None, None
    if flow is None:
        return None, None
    for note_text in flow.notes:
        if note_text not in notes:
            notes.append(note_text)
    spec = flow.spec
    dataset_spec_sha256: str | None = None
    if flow.saved_path:
        try:
            if Path(flow.saved_path).is_file():
                dataset_spec_sha256 = sha256_file(flow.saved_path)
        except OSError:
            dataset_spec_sha256 = None
    understanding_summary: dict[str, Any] | None = None
    understanding_sha256: str | None = None
    understanding_path = getattr(flow, "understanding_path", None)
    understanding = getattr(flow, "understanding", None)
    if understanding is not None:
        understanding_summary = _data_understanding_summary(
            understanding,
            spec=spec,
            understanding_path=understanding_path,
        )
        understanding_sha256 = understanding_summary.get("understanding_sha256")
    summary = {
        "dataset_id": spec.dataset_id,
        "path": flow.saved_path,
        "dataset_spec_path": flow.saved_path,
        "dataset_spec_sha256": dataset_spec_sha256,
        "data_understanding_path": understanding_path,
        "data_understanding_sha256": understanding_sha256,
        "data_type": spec.data_type,
        "expression_scale": spec.expression_scale,
        "expression_scale_status": spec.field_status("expression_scale").value,
        "experimental_design": {
            "groups": {
                k: (len(v) if isinstance(v, list) else v)
                for k, v in ((spec.experimental_design or {}).get("groups") or {}).items()
            },
            "columns": list((spec.experimental_design or {}).get("columns") or []),
            "batch_column": (spec.experimental_design or {}).get("batch_column"),
            "pairing_column": (spec.experimental_design or {}).get("pairing_column"),
            "technical_replicate_column": (spec.experimental_design or {}).get("technical_replicate_column"),
            "biological_unit_column": (spec.experimental_design or {}).get("biological_unit_column"),
            "timepoint_column": (spec.experimental_design or {}).get("timepoint_column"),
            "replicate_classification": (spec.experimental_design or {}).get("replicate_classification"),
        } if isinstance(spec.experimental_design, dict) else {},
        "field_status": {k: v.status.value for k, v in spec.fields.items()},
        "requires_confirmation": spec.requires_confirmation(),
    }
    upsert_project_field(
        db,
        project_id=project.id,
        key="last_dataset_id",
        value=spec.dataset_id,
        status="file_verified",
        source="dataset_flow",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"dataset_spec:{contract.name}",
        value=summary,
        status="file_verified",
        source="dataset_flow",
    )
    if understanding_summary:
        for key in (
            f"data_understanding:{contract.name}",
            f"data_understanding:{spec.dataset_id}",
            f"task_data_understanding:{task.id}",
        ):
            upsert_project_field(
                db,
                project_id=project.id,
                key=key,
                value=understanding_summary,
                status="file_verified",
                source="dataset_flow",
            )
    else:
        for key in (
            f"task_data_understanding:{task.id}",
            f"task_understanding_path:{task.id}",
            f"task_understanding_sha256:{task.id}",
        ):
            delete_project_field(db, project.id, key)
    if understanding_path:
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_understanding_path:{task.id}",
            value=understanding_path,
            status="file_verified",
            source="dataset_flow",
        )
    elif understanding_summary:
        delete_project_field(db, project.id, f"task_understanding_path:{task.id}")
    if understanding_sha256:
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_understanding_sha256:{task.id}",
            value=understanding_sha256,
            status="file_verified",
            source="dataset_flow",
        )
    elif understanding_summary:
        delete_project_field(db, project.id, f"task_understanding_sha256:{task.id}")
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"task_dataset_id:{task.id}",
        value=spec.dataset_id,
        status="file_verified",
        source="dataset_flow",
    )
    if flow.saved_path:
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_dataset_path:{task.id}",
            value=flow.saved_path,
            status="file_verified",
            source="dataset_flow",
        )
        if dataset_spec_sha256:
            upsert_project_field(
                db,
                project_id=project.id,
                key=f"task_dataset_sha256:{task.id}",
                value=dataset_spec_sha256,
                status="file_verified",
                source="dataset_flow",
            )
    if flow.question is None:
        # Clear stale interview state once all data questions are resolved.
        delete_project_field(db, project.id, f"data_interview:{task.id}")
        return flow, None
    state = {
        "task_id": task.id,
        "skill": contract.name,
        "question_id": flow.question.id,
        "field": flow.question.field,
        "question": flow.question.question,
        "reason": flow.question.reason,
        "options": list(flow.question.options),
        "dataset_id": spec.dataset_id,
        "spec_path": flow.saved_path,
    }
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"data_interview:{task.id}",
        value=state,
        status="user_confirmed",
        source="dataset_flow",
    )
    if _pending_workflow_task(db, project.id, task.id):
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
            status="user_confirmed", source="agent",
        )
    else:
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=contract.name,
            status="user_confirmed", source="agent",
        )
    task.state = "interview"
    return flow, format_data_question(flow.question)


def _pending_workflow_task(db: Session, project_id: str, task_id: str) -> bool:
    req = get_project_value(db, project_id, f"workflow_request:{task_id}")
    return isinstance(req, str) and bool(req.strip())


def _requested_directions(db: Session, project_id: str) -> list[str]:
    try:
        state = load_conversation_state(db, project_id)
        if state.active_request and state.active_request.requested_directions:
            return list(state.active_request.requested_directions)
    except Exception:
        pass
    try:
        msgs = [
            m for m in list_project_messages(db, project_id)
            if m.role == "user" and m.content and m.content not in ("(confirm)", "(cancel)")
        ]
        if msgs:
            return list(
                parse_request_metadata(msgs[-1].content).get("requested_directions") or []
            )
    except Exception:
        pass
    return []


def _persist_proposal_plan(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    proposal: dict[str, Any],
) -> dict[str, Any] | None:
    """Persist a draft AnalysisPlan snapshot/hash and bind it into the proposal."""
    try:
        derived: dict[str, Any] = {}
        try:
            ctx_map = get_context_map(db, task.id)
        except Exception:
            ctx_map = {}
        for key, value in (proposal.get("params") or {}).items():
            row = ctx_map.get(key)
            row_val = ((row.value_json or {}).get("value")) if row is not None else None
            if row is None:
                derived[key] = value
            elif row.status == "user_confirmed" and row_val != value:
                # Explicit user-confirmed value differing from the proposal is
                # genuine context drift; do not mask it.
                continue
            elif row.status != "user_confirmed":
                # Agent/system-inferred values (e.g. exploratory inference_type
                # for non-count input) are carried by the proposal snapshot even
                # when they equal the current inferred row value; otherwise
                # confirm-time readiness would fall back to the contract
                # default and falsely report snapshot drift.
                derived[key] = value
        record = persist_pending_plan(
            db,
            project_id=project.id,
            task=task,
            contract=contract,
            proposal=proposal,
            requested_directions=_requested_directions(db, project.id),
            derived_params=derived,
        )
        proposal["plan_id"] = record["plan_id"]
        proposal["plan_hash"] = record["plan_hash"]
        proposal["plan_steps"] = list(record["snapshot"].get("steps") or [])
        return record
    except Exception:
        logger.exception("failed to persist pending analysis plan snapshot")
        return None


def _proposal_from_context(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    ctx_map,
    roots: list[str],
    trusted: set[str],
    settings: Settings,
    notes: list[str],
    provider: LLMProvider | None = None,
):
    readiness = compute_readiness(
        contract, ctx_map, roots, trusted_paths=trusted
    )
    if readiness.ready:
        _infer_geo_extract_params(
            db,
            project=project,
            task=task,
            contract=contract,
            readiness=readiness,
            notes=notes,
        )
        ctx_map = get_context_map(db, task.id)
        readiness = compute_readiness(
            contract, ctx_map, roots, trusted_paths=trusted
        )
    adaptation = None
    blocked_question = None
    if readiness.ready:
        readiness, adaptation, blocked_question = _adapt_inputs_if_needed(
            db,
            project=project,
            task=task,
            contract=contract,
            readiness=readiness,
            roots=roots,
            trusted=trusted,
            settings=settings,
            notes=notes,
            provider=provider,
        )
    data_flow = None
    if readiness.ready and blocked_question is None:
        data_flow, data_question = _evaluate_dataset_flow(
            db,
            project=project,
            task=task,
            contract=contract,
            readiness=readiness,
            ctx_map=ctx_map,
            settings=settings,
            notes=notes,
        )
        if data_question:
            blocked_question = data_question
    if (
        readiness.ready
        and blocked_question is None
        and readiness.params.get("contrast")
    ):
        blocked_question = validate_contrast_against_group(
            contract, readiness.inputs, readiness.params
        )
        if blocked_question:
            selected_ctx = (
                getattr(task, "_bioa_sample_selection", None)
                or getattr(task, "_bioa_group_selection", None)
            )
            if isinstance(selected_ctx, dict) and selected_ctx:
                from bioa.data.preprocessing import selection_summary

                summary = selection_summary(selected_ctx)
                if summary and "当前样本筛选" not in blocked_question:
                    blocked_question = (
                        f"当前样本筛选：{summary}。\n"
                        f"所选子集未满足技能 {contract.name} 的输入要求，"
                        "可放宽筛选条件多保留样本或分组后重试：\n"
                        + blocked_question
                    )
    proposal = build_proposal(contract, readiness) if (readiness.ready and blocked_question is None) else None
    if proposal is not None:
        if adaptation:
            proposal["adaptation"] = adaptation
        sample_selection = (
            getattr(task, "_bioa_sample_selection", None)
            or getattr(task, "_bioa_group_selection", None)
        )
        if isinstance(sample_selection, dict) and (
            sample_selection.get("keep_groups")
            or sample_selection.get("keep_samples")
            or sample_selection.get("explicit_sample_filter")
        ):
            clean_selection: dict[str, Any] = {}
            for key in (
                "schema",
                "keep_groups",
                "excluded_groups",
                "keep_samples",
                "excluded_samples",
                "explicit_sample_filter",
                "n_samples_selected",
                "source_text",
                "preprocessing_stage",
            ):
                value = sample_selection.get(key)
                if value is not None:
                    clean_selection[key] = (
                        list(value) if isinstance(value, list) else value
                    )
            proposal["sample_selection"] = clean_selection
        column_mapping_meta = getattr(task, "_bioa_column_mapping", None)
        if isinstance(column_mapping_meta, dict) and column_mapping_meta.get("mapping"):
            proposal["column_mapping"] = {
                "schema": column_mapping_meta.get("schema") or COLUMN_MAPPING_SCHEMA,
                "mapping": dict(column_mapping_meta.get("mapping") or {}),
                **(
                    {"source_text": column_mapping_meta.get("source_text")}
                    if column_mapping_meta.get("source_text") else {}
                ),
                **(
                    {"conflicts": list(column_mapping_meta.get("conflicts"))}
                    if column_mapping_meta.get("conflicts") else {}
                ),
            }
        if data_flow is not None:
            proposal["dataset_spec"] = data_flow.spec.model_dump(mode="json")
            proposal["dataset_spec_id"] = data_flow.spec.dataset_id
            if getattr(data_flow, "understanding", None) is not None:
                proposal["data_understanding"] = _data_understanding_summary(
                    data_flow.understanding,
                    spec=data_flow.spec,
                    understanding_path=getattr(data_flow, "understanding_path", None),
                )
        pre_qc = getattr(task, "_bioa_pre_qc", None)
        if pre_qc:
            proposal["pre_analysis_qc"] = pre_qc
            _design = (pre_qc.get("metrics") or {}).get("design")
            if _design:
                proposal["design"] = _design
            for issue in pre_qc.get("issues") or []:
                if issue.get("severity") == "WARNING":
                    warn_txt = f"科学 QC 警告：[{issue.get('code')}] {issue.get('message')}"
                    if warn_txt not in (proposal.get("warnings") or []):
                        proposal.setdefault("warnings", []).append(warn_txt)
        # Non-count scale safety: never default to counts/confirmatory; require
        # explicit exploratory override for count-based methods on non-count data.
        _expr_raw = (
            (proposal.get("params") or {}).get("expression_type")
            if (proposal.get("params") or {}).get("expression_type") is not None
            else (proposal.get("defaults") or {}).get("expression_type")
        )
        _expr = str(_expr_raw).lower() if _expr_raw is not None else ""
        _method_raw = (
            (proposal.get("params") or {}).get("method")
            if (proposal.get("params") or {}).get("method") is not None
            else (proposal.get("defaults") or {}).get("method", "auto")
        )
        _method = str(_method_raw or "auto").lower()
        if _expr and _expr != "counts":
            _inf_row = ctx_map.get("inference_type") if ctx_map else None
            _inf_value = ((getattr(_inf_row, "value_json", None) or {}).get("value")) if _inf_row is not None else None
            _inf_confirmed_exploratory = bool(
                _inf_row is not None
                and getattr(_inf_row, "status", None) == "user_confirmed"
                and str(_inf_value).lower() == "exploratory"
            )
            if _method in ("deseq2", "edger") and not _inf_confirmed_exploratory:
                return readiness, None, (
                    f"输入表达尺度为 {_expr}（非 counts），但选择了需要原始 counts 的方法 {_method}。"
                    "请改用 limma（推荐），或明确选择“仍按原方法执行并标注为 exploratory”。"
                )
            if "inference_type" in contract.params and not _inf_confirmed_exploratory:
                proposal.setdefault("params", {})["inference_type"] = "exploratory"
                proposal.setdefault("defaults", {}).pop("inference_type", None)
                proposal["defaults_applied"] = [
                    x for x in (proposal.get("defaults_applied") or []) if x != "inference_type"
                ]
            non_count_warning = (
                f"非 counts 输入（expression_type={_expr}）：结果按探索性（exploratory）解读"
                + (
                    "；方法将使用 limma/limma-trend"
                    if _method in ("auto", "")
                    else f"；当前方法 {_method}"
                )
            )
            if non_count_warning not in (proposal.get("warnings") or []):
                proposal.setdefault("warnings", []).append(non_count_warning)
        risk_warnings = _proposal_risk_warnings(contract, proposal)
        if risk_warnings:
            proposal["warnings"] = list(proposal.get("warnings") or []) + risk_warnings
        _apply_post_hoc_threshold_policy(
            db,
            project=project,
            task=task,
            contract=contract,
            proposal=proposal,
        )
        legacy_r = rscript_path()
        required_r = _contract_required_r_packages(contract)
        if legacy_r is None:
            legacy_missing = list(required_r)
        else:
            legacy_missing = _missing_contract_r_packages(contract)
        env_res = EnvManager(settings).resolve(
            contract,
            legacy_missing=legacy_missing,
            legacy_rscript=legacy_r,
        )
        if env_res.backend == "mamba":
            proposal["analysis_environment"] = env_res.to_dict()
            if env_res.needs_create:
                missing_txt = (
                    "当前 R 环境缺少：" + "、".join(env_res.missing_packages)
                    if env_res.missing_packages else ""
                )
                suffix = f"（{missing_txt}）" if missing_txt else ""
                proposal["missing_r_packages"] = list(env_res.missing_packages)
                proposal.setdefault("warnings", []).append(
                    f"技能需要分析环境 profile={env_res.profile!r}{suffix}，"
                    "当前尚未就绪。确认执行时将使用 mamba/conda 自动创建或补装"
                    "（可能需要数分钟）；如不希望自动创建，可回复“取消”。"
                )
            elif not env_res.available:
                proposal.setdefault("warnings", []).append(
                    f"分析环境 profile={env_res.profile!r} 不可用：{env_res.reason}"
                )
        elif legacy_r is None:
            proposal.setdefault("warnings", []).append(
                "当前环境未检测到 R 运行时（Rscript），分析技能需要 R 才能执行。"
                "请先在终端运行 `BioA --install-r` 安装 R（或手动安装），"
                "安装后用 `BioA --doctor` 检查。"
            )
        elif legacy_missing:
            proposal["missing_r_packages"] = legacy_missing
            proposal.setdefault("warnings", []).append(
                "当前缺少技能所需 R 包："
                + "、".join(legacy_missing)
                + "。确认执行时将自动尝试安装（优先 Conda，其次 CRAN/Bioconductor）；"
                "如不希望自动安装，可回复“取消”。"
            )
        candidates = _proposal_group_candidates(
            contract, readiness, proposal, adaptation
        )
        if candidates:
            proposal["group_candidates"] = candidates
        try:
            from bioa.core.plan_card import plan_from_proposal

            proposal["plan_card"] = plan_from_proposal(
                contract,
                proposal,
                research_question=contract.description or contract.name,
            ).render_card()
        except Exception:
            pass
        try:
            from bioa.validation.verdict import build_verdict

            proposal["decision_verdict"] = build_verdict(
                warnings=proposal.get("warnings") or [],
                declared_constraints=contract.scientific_constraints,
                preconditions=contract.preconditions,
                stage="proposal",
            ).to_dict()
        except Exception:
            pass
    return readiness, proposal, blocked_question


def _run_artifacts_payload(outcome: ExecutionOutcome) -> list[dict[str, Any]]:
    artifact_ids = list(getattr(outcome, "artifact_ids", None) or [])
    rows: list[dict[str, Any]] = []
    for idx, artifact in enumerate(outcome.result.artifacts):
        item = {
            "artifact": artifact.artifact,
            "kind": artifact.kind,
            "path": str((outcome.workspace / artifact.path).resolve()),
            "size_bytes": artifact.size_bytes,
            "sha256": artifact.sha256,
        }
        if idx < len(artifact_ids):
            item["artifact_id"] = artifact_ids[idx]
        rows.append(item)
    return rows


def _execution_payload(outcome: ExecutionOutcome, task_id: str) -> dict[str, Any]:
    result = outcome.result
    payload = {
        "task_id": task_id,
        "run_id": outcome.run_id,
        "skill": result.skill,
        "ok": result.ok,
        "exit_code": result.exit_code,
        "params": result.params,
        "inputs": result.inputs,
        "input_hashes": result.input_hashes,
        "summary": outcome.summary,
        "artifacts": _run_artifacts_payload(outcome),
        "workspace": str(outcome.workspace),
        "result_id": outcome.result_id,
        "result_ids": list(getattr(outcome, "contrast_result_ids", None) or (
            [outcome.result_id] if outcome.result_id else []
        )),
        "contrast_result_ids": list(outcome.contrast_result_ids),
        "skill_status": getattr(outcome, "skill_status", "SUCCESS"),
        "lifecycle": list(getattr(outcome, "lifecycle", None) or []),
        "constraint_verdict": dict(getattr(outcome, "constraint_verdict", None) or {}),
        "manifest_path": getattr(outcome, "manifest_path", None),
        "artifact_ids": list(getattr(outcome, "artifact_ids", None) or []),
        "dataset_id": getattr(outcome, "dataset_id", None),
        "plan_id": getattr(outcome, "plan_id", None),
        "plan_hash": getattr(outcome, "plan_hash", None),
        "approval_id": getattr(outcome, "approval_id", None),
        "execution_id": getattr(outcome, "execution_id", None),
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    return payload


def _preview_table(contract: SkillContract, workspace: Path) -> list[dict[str, Any]]:
    for output in contract.outputs:
        if output.kind != "table":
            continue
        path = Path(workspace) / output.path
        if not path.is_file():
            continue
        try:
            with path.open(newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                rows = []
                for idx, row in enumerate(reader):
                    if idx >= 5:
                        break
                    rows.append({k: v for k, v in row.items() if k is not None})
                return rows
        except OSError:
            continue
    return []


def _resolve_input_patch_value(
    raw: str,
    *,
    project: Project,
    db: Session,
    files: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Return (resolved absolute path or artifact ref, note) without allow-list."""
    value = raw.strip()
    if value.startswith(("artifact:", "latest:")):
        artifact = resolve_artifact_reference(db, project.id, value)
        if artifact is None:
            return None, f"unresolved artifact reference {value!r}"
        path = Path(artifact.path)
        if not path.is_file():
            return None, f"artifact file missing: {value!r}"
        return str(path.resolve()), None
    candidate = Path(value)
    if not candidate.is_absolute():
        found = find_mentioned_file(files, value)
        if found is not None:
            candidate = Path(found["path"])
        elif project.data_root:
            candidate = Path(project.data_root) / value
    if not (candidate.is_file() or candidate.is_dir()):
        return None, f"input path not found: {value!r}"
    return str(candidate.resolve()), None


def _ctx_value(rows: dict[str, Any], key: str) -> Any:
    row = rows.get(key)
    if row is None:
        return None
    payload = getattr(row, "value_json", None)
    if isinstance(payload, dict):
        return payload.get("value")
    return None


def _previous_style(
    memory_ctx: dict[str, Any],
    existing_ctx: dict[str, Any],
    skill: str,
) -> dict[str, Any]:
    """Latest style for this skill/project (summary < param:style < params:skill)."""
    merged: dict[str, Any] = {}
    summary = _ctx_value(memory_ctx, f"summary:{skill}")
    if isinstance(summary, dict) and isinstance(summary.get("style"), dict):
        merged = merge_style(merged, summary["style"])
    param_style = _ctx_value(memory_ctx, "param:style")
    if isinstance(param_style, dict):
        merged = merge_style(merged, param_style)
    skill_params = _ctx_value(memory_ctx, f"params:{skill}")
    if isinstance(skill_params, dict) and isinstance(skill_params.get("style"), dict):
        merged = merge_style(merged, skill_params["style"])
    existing = _ctx_value(existing_ctx, "style")
    if isinstance(existing, dict):
        merged = merge_style(merged, existing)
    return merged


def _previous_highlight(
    memory_ctx: dict[str, Any],
    existing_ctx: dict[str, Any],
    skill: str,
) -> str:
    value = _ctx_value(existing_ctx, "highlight_genes")
    if isinstance(value, str):
        return value
    skill_params = _ctx_value(memory_ctx, f"params:{skill}")
    if isinstance(skill_params, dict) and isinstance(skill_params.get("highlight_genes"), str):
        return skill_params["highlight_genes"]
    value = _ctx_value(memory_ctx, "param:highlight_genes")
    if isinstance(value, str):
        return value
    return ""


_RERUN_CUE_RE = re.compile(
    r"重新(?:跑|做|分析|计算)|重跑|再跑一次|rerun|re-run|redo\s+(?:the\s+)?analysis",
    re.IGNORECASE,
)


def _is_visualization_control_message(
    db: Session, project_id: str, content: str | None
) -> bool:
    try:
        from bioa.agent.visualization_flow import requests_visualization_control

        return requests_visualization_control(db, project_id, content)
    except Exception:
        return False


def _has_saved_presentation_result(db: Session, project_id: str, skill: str) -> bool:
    try:
        from bioa.presentation.rerender import has_saved_result

        return has_saved_result(db, project_id, skill)
    except Exception:
        return False


def _should_rerender_presentation(
    extraction: ProjectExtraction,
    contract: SkillContract,
    content: str | None,
    *,
    pending: dict[str, Any] | None,
    attachments: dict[str, Any],
    has_saved: Callable[[], bool] | None = None,
) -> bool:
    """True when a request only changes figure appearance on a saved result."""
    if pending is not None or attachments:
        return False
    if extraction.intent not in ("modify_analysis", "run_analysis"):
        return False
    if extraction.inputs or not extraction.params:
        return False
    if content and _RERUN_CUE_RE.search(content):
        return False
    try:
        from bioa.presentation.rerender import (
            presentation_param_keys,
            supports_presentation_update,
        )
    except Exception:
        return False
    if not supports_presentation_update(contract.name):
        return False
    allowed = presentation_param_keys(contract.name)
    if any(patch.key not in allowed for patch in extraction.params):
        return False
    # A real presentation change is required (style / highlight / top_n ...).
    if not any(patch.key in allowed for patch in extraction.params):
        return False
    if has_saved is not None and not has_saved():
        return False
    return True


def _apply_style_refinement(
    db: Session,
    *,
    task: Task,
    contract: SkillContract,
    extraction: ProjectExtraction,
    content: str | None,
    memory_ctx: dict[str, Any],
    notes: list[str],
) -> None:
    """Detect natural-language plotting style edits and merge them into extraction.

    Deterministic wording (e.g. "字体太大" -> decrease, "换个 Nature 风格") is
    authoritative over model guesses; previous style values are used as the
    baseline for relative edits so multi-turn refinement only changes what the
    user asked for.
    """
    if "style" not in contract.params and "highlight_genes" not in contract.params:
        return
    existing_ctx = get_context_map(db, task.id)
    prev_style = _previous_style(memory_ctx, existing_ctx, contract.name)
    rule_patch, rule_genes, clear = parse_style_text(content, current=prev_style)
    clutter = is_clutter_request(content)
    if clutter:
        rule_patch.setdefault("show_grid", False)
        rule_patch.setdefault("label_rotation", True)

    kept: list[FieldPatch] = []
    llm_style: dict[str, Any] | None = None
    llm_highlight: FieldPatch | None = None
    for patch in extraction.params:
        if patch.key == "style":
            if patch.source == "rule":
                continue
            if isinstance(patch.value, dict):
                llm_style = merge_style(llm_style, patch.value)
            continue
        if patch.key == "highlight_genes":
            if patch.source == "rule":
                continue
            llm_highlight = patch
            continue
        kept.append(patch)

    final_style: dict[str, Any] = {}
    if llm_style:
        final_style = merge_style(final_style, llm_style)
    if rule_patch:
        final_style = merge_style(final_style, rule_patch)
    if final_style and "style" in contract.params:
        spec = contract.params["style"]
        try:
            check_param_value(spec, final_style)
        except SkillContractError:
            final_style = {
                k: v for k, v in final_style.items() if k in spec.properties
            }
        if final_style:
            kept.append(
                FieldPatch(
                    "style",
                    final_style,
                    "user_confirmed",
                    "rule" if rule_patch else "llm",
                    "visualization style request in user message",
                )
            )
            notes.append(
                "style refinement: "
                + ", ".join(
                    f"{k}={v}" for k, v in final_style.items()
                )
            )

    if llm_highlight is not None and not (rule_genes is not None or clear):
        value = llm_highlight.value
        if isinstance(value, str) and value.strip():
            tokens = [
                t.strip().lower()
                for t in re.split(r"[,，;；\s]+", value)
                if t.strip()
            ]
            lowered_content = (content or "").lower()
            if any(token in lowered_content for token in tokens):
                llm_highlight = FieldPatch(
                    "highlight_genes",
                    value,
                    "user_confirmed",
                    llm_highlight.source,
                    "highlight genes in user message",
                )
        kept.append(llm_highlight)
    if "highlight_genes" in contract.params and (rule_genes is not None or clear):
        prev_highlights = _previous_highlight(
            memory_ctx, existing_ctx, contract.name
        )
        value = merge_highlight_genes(
            prev_highlights, rule_genes, clear=clear, text=content
        )
        if value is not None:
            kept.append(
                FieldPatch(
                    "highlight_genes",
                    value,
                    "user_confirmed",
                    "rule",
                    "highlight request in user message",
                )
            )
            notes.append(
                "highlight genes: " + (value if value else "(cleared)")
            )

    if clutter:
        # "The figure is too cluttered" -> simplify existing annotations:
        # cap top_n to 10 (when currently larger) and keep at most one
        # highlighted gene from the previous style/highlight metadata.
        if "top_n" in contract.params:
            existing_top = _ctx_value(existing_ctx, "top_n")
            if not isinstance(existing_top, (int, float)):
                skill_params = _ctx_value(memory_ctx, f"params:{contract.name}")
                if isinstance(skill_params, dict):
                    existing_top = skill_params.get("top_n")
            if not isinstance(existing_top, (int, float)):
                spec = contract.params["top_n"]
                existing_top = spec.default if isinstance(spec.default, (int, float)) else 20
            new_top = int(existing_top)
            if new_top > 10:
                new_top = 10
            else:
                new_top = max(3, new_top)
            if new_top != existing_top:
                kept.append(
                    FieldPatch(
                        "top_n",
                        new_top,
                        "user_confirmed",
                        "rule",
                        "simplify cluttered figure: reduce top_n",
                    )
                )
                notes.append(f"clutter simplification: top_n={new_top}")
        if "highlight_genes" in contract.params and rule_genes is None and not clear:
            prev_hl = _previous_highlight(memory_ctx, existing_ctx, contract.name)
            tokens = [
                t.strip()
                for t in re.split(r"[,，;；\s]+", prev_hl or "")
                if t.strip()
            ]
            if len(tokens) > 1:
                kept.append(
                    FieldPatch(
                        "highlight_genes",
                        tokens[0],
                        "user_confirmed",
                        "rule",
                        "simplify cluttered figure: keep first highlighted gene",
                    )
                )
                notes.append(
                    f"clutter simplification: highlight_genes={tokens[0]}"
                )
        notes.append("clutter simplification: hide grid and rotate labels")
    extraction.params = kept

def _apply_extraction(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    extraction: ProjectExtraction,
    attachment_paths: dict[str, Path],
    roots: list[str],
    files: list[dict[str, Any]],
    notes: list[str],
    trusted: set[str],
) -> None:
    required = set(required_keys(contract))
    ctx_map = get_context_map(db, task.id)

    # 1) structured attachments always win for this turn
    for key, path in attachment_paths.items():
        ctx_map[key] = upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=str(path),
            status="file_verified",
            source="attachment",
            evidence=None,
            is_required=key in required,
        )

    # 2) extracted input patches
    for patch in extraction.inputs:
        if patch.key in attachment_paths:
            continue
        resolved, problem = _resolve_input_patch_value(
            str(patch.value), project=project, db=db, files=files
        )
        if resolved is None:
            notes.append(f"ignored {patch.key}: {problem}")
            continue
        if not path_is_allowed(resolved, roots) and resolved not in trusted:
            notes.append(f"ignored {patch.key} path (outside allowed roots): {patch.value}")
            continue
        existing = ctx_map.get(patch.key)
        if (
            existing is not None
            and existing.status == "user_confirmed"
            and patch.status == "agent_inferred"
        ):
            continue
        ctx_map[patch.key] = upsert_field(
            db,
            task_id=task.id,
            key=patch.key,
            value=resolved,
            status=patch.status,
            source=patch.source,
            evidence=patch.evidence,
            is_required=patch.key in required,
        )

    # 3) extracted param patches
    for patch in extraction.params:
        if patch.key not in contract.params:
            continue
        existing = ctx_map.get(patch.key)
        if (
            existing is not None
            and existing.status == "user_confirmed"
            and patch.status == "agent_inferred"
        ):
            continue
        ctx_map[patch.key] = upsert_field(
            db,
            task_id=task.id,
            key=patch.key,
            value=patch.value,
            status=patch.status,
            source=patch.source,
            evidence=patch.evidence,
            is_required=patch.key in required,
        )


def _inherit_project_context(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    roots: list[str],
    files: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
    memory_ctx: dict[str, Any],
    notes: list[str],
) -> None:
    required = set(required_keys(contract))
    ctx_map = get_context_map(db, task.id)
    pref_row = ctx_map.get(INPUT_PREFERENCE_CONTEXT_KEY)
    pref_value = (pref_row.value_json or {}).get("value") if pref_row is not None else None
    present = present_alternatives(contract, ctx_map)

    # inputs
    for key, spec in contract.inputs.items():
        if should_skip_auto_inheritance(
            key=key,
            contract=contract,
            ctx_map=ctx_map,
            pref_value=pref_value,
            present=present,
        ):
            continue
        existing = ctx_map.get(key)
        had_inferred = existing is not None and existing.status == "agent_inferred"
        if existing is not None and not had_inferred:
            continue
        # a) previously confirmed input for this project
        mem_row = memory_ctx.get(f"input:{key}")
        mem_value = (mem_row.value_json or {}).get("value") if mem_row is not None else None
        inherited = False
        if isinstance(mem_value, str):
            resolved_path: str | None = None
            if mem_value.startswith(("artifact:", "latest:")):
                artifact = resolve_artifact_reference(db, project.id, mem_value)
                if artifact is not None and Path(artifact.path).is_file():
                    resolved_path = str(Path(artifact.path).resolve())
            else:
                candidate = Path(mem_value)
                if (
                    path_matches_input_spec(spec, candidate)
                    and path_is_allowed(candidate, roots)
                ):
                    resolved_path = str(candidate.resolve())
            if resolved_path is not None:
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=resolved_path,
                    status="user_confirmed",
                    source="project_context",
                    evidence="inherited from project context",
                    is_required=key in required,
                )
                inherited = True
                notes.append(f"inherited input {key} from project context")
        if inherited:
            present.add(key)
            continue
        if had_inferred:
            # Keep LLM-inferred inputs for explicit confirmation unless a
            # confirmed project-context value can replace them.
            continue
        # b) latest upstream artifact whose logical name equals the input key
        entry = artifacts.get(key)
        if entry is not None and Path(entry["path"]).is_file():
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=str(Path(entry["path"]).resolve()),
                status="file_verified",
                source="artifact",
                evidence=f"latest:{key}",
                is_required=key in required,
            )
            notes.append(f"using latest artifact {key} from previous task")
            present.add(key)
            continue
        # c) directory/path inputs can bind directly to the confirmed data root
        # when it is a folder of per-sample expression files.
        if spec.kind in ("directory", "path") and project.data_root:
            root_candidate = Path(project.data_root)
            if (
                root_candidate.is_dir()
                and path_matches_input_spec(spec, root_candidate)
                and path_is_allowed(root_candidate, roots)
            ):
                profile = profile_input(root_candidate, spec)
                observed = profile.get("observed") or {}
                # A single matrix file is matched as a file in step (d); only
                # auto-bind the directory itself when it holds multiple files
                # (per-sample layout) or the skill explicitly needs a directory.
                if (
                    spec.kind == "directory"
                    and profile.get("status") != "blocked"
                ) or (
                    spec.kind == "path"
                    and profile.get("status") != "blocked"
                    and observed.get("kind") == "directory"
                    and int(observed.get("n_files", 0) or 0) >= 2
                ):
                    upsert_field(
                        db,
                        task_id=task.id,
                        key=key,
                        value=str(root_candidate.resolve()),
                        status="user_confirmed",
                        source="discovery",
                        evidence=f"project data_root {root_candidate.name}",
                        is_required=key in required,
                    )
                    notes.append(
                        f"auto-discovered input {key}: project data_root "
                        f"({root_candidate.name})"
                    )
                    present.add(key)
                    continue
        # d) deterministic discovery from the project data directory
        if files:
            assigned_paths: set[str] = set()
            for other_key, other_row in ctx_map.items():
                if other_key == key or other_row is None:
                    continue
                other_value = (other_row.value_json or {}).get("value")
                if isinstance(other_value, str) and other_value:
                    try:
                        assigned_paths.add(str(Path(other_value).resolve()))
                    except OSError:
                        pass
            candidate_files = [
                f
                for f in files
                if str(Path(f["path"]).resolve()) not in assigned_paths
            ]
            if not spec.required and key == "gene_sets":
                candidate_files = [f for f in candidate_files if f["suffix"] == ".gmt"]
            matched = match_inputs_from_files(
                contract, candidate_files, key=key
            )
            if key in matched:
                found = find_mentioned_file(files, matched[key])
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=matched[key],
                    status="user_confirmed",
                    source="discovery",
                    evidence=found["rel_path"] if found else matched[key],
                    is_required=key in required,
                )
                notes.append(
                    f"auto-discovered input {key}: "
                    f"{(found['rel_path'] if found else matched[key])}"
                )
                present.add(key)
                continue

    # params from project memory (only valid against this contract)
    ctx_map = get_context_map(db, task.id)
    for key, spec in contract.params.items():
        existing = ctx_map.get(key)
        had_inferred = existing is not None and existing.status == "agent_inferred"
        if existing is not None and not had_inferred:
            if spec.type == "object":
                cur_val = (existing.value_json or {}).get("value")
                prev_val = None
                if key == "style":
                    prev_val = _previous_style(memory_ctx, {}, contract.name)
                else:
                    prev_val = _ctx_value(memory_ctx, f"param:{key}")
                if isinstance(cur_val, dict) and isinstance(prev_val, dict):
                    merged = (
                        merge_style(prev_val, cur_val)
                        if key == "style"
                        else {**prev_val, **cur_val}
                    )
                    if merged != cur_val:
                        upsert_field(
                            db,
                            task_id=task.id,
                            key=key,
                            value=merged,
                            status=existing.status,
                            source=existing.source,
                            evidence="merged with previous style",
                            is_required=key in required,
                        )
                        notes.append(f"merged {key} with previous style")
            continue
        mem_row = memory_ctx.get(f"param:{key}")
        mem_value_override = None
        if mem_row is None and key == "style":
            mem_value_override = _previous_style(memory_ctx, {}, contract.name)
        if mem_row is not None:
            value = (mem_row.value_json or {}).get("value")
            if value is not None and _param_ok(spec, value):
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=value,
                    status="user_confirmed",
                    source="project_context",
                    evidence="inherited from project context",
                    is_required=key in required,
                )
                continue
            if had_inferred:
                continue
        elif mem_value_override and _param_ok(spec, mem_value_override):
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=mem_value_override,
                status="user_confirmed",
                source="project_context",
                evidence="inherited style from project context",
                is_required=key in required,
            )
            continue
        elif had_inferred:
            continue
        sug_row = memory_ctx.get(f"suggested_param:{key}")
        if sug_row is None:
            continue
        value = (sug_row.value_json or {}).get("value")
        if value is None or not _param_ok(spec, value):
            continue
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=value,
            status="agent_inferred",
            source="upstream_summary",
            evidence="inferred from upstream summary; confirm in proposal",
            is_required=key in required,
        )
        notes.append(
            f"inferred {key}={value} from upstream summary (confirm in proposal)"
        )

    for key, row in get_context_map(db, task.id).items():
        if row.source == "upstream_summary" and row.status == "agent_inferred":
            value = (row.value_json or {}).get("value")
            note_text = (
                f"inferred {key}={value} from upstream summary (confirm in proposal)"
            )
            if note_text not in notes:
                notes.append(note_text)


def _cancel_pending(db: Session, project_id: str, pending: dict[str, Any] | None) -> None:
    if pending is not None:
        task_id = pending["task_id"]
        task = db.get(Task, task_id)
        if task is not None and task.state not in _TERMINAL_STATES:
            task.state = "cancelled"
        # Transactional rollback: a cancelled proposal must not leak its
        # sample selection, column mapping or clarification state into the
        # next request.
        for key in (
            _SAMPLE_SELECTION_CONTEXT_KEY,
            _LEGACY_GROUP_SELECTION_CONTEXT_KEY,
            _SAMPLE_SELECTION_ORIGIN_KEY,
            _LEGACY_GROUP_SELECTION_ORIGIN_KEY,
            _COLUMN_MAPPING_CONTEXT_KEY,
            _COLUMN_MAPPING_ORIGIN_KEY,
        ):
            delete_field(db, task_id=task_id, key=key)
        for key in (
            f"data_interview:{task_id}",
            f"workflow_request:{task_id}",
            f"pending_workflow_plan:{task_id}",
            f"pending_workflow_plan_hash:{task_id}",
            f"pending_plan_record:{task_id}",
            _column_clarification_key(task_id),
        ):
            delete_project_field(db, project_id, key)
        for map_key in (
            f"multi_plan_for_step:{task_id}",
            f"multi_plan_for_coordinator:{task_id}",
        ):
            plan_id = get_project_value(db, project_id, map_key)
            if isinstance(plan_id, str) and plan_id:
                plan = get_project_value(
                    db, project_id, f"{_MULTI_PLAN_PREFIX}{plan_id}"
                )
                plan = copy.deepcopy(plan) if isinstance(plan, dict) else plan
                if isinstance(plan, dict) and plan.get("status") not in (
                    "completed", "failed",
                ):
                    plan["status"] = "cancelled"
                    _save_multi_plan(db, project_id, plan)
            delete_project_field(db, project_id, map_key)
        plan_record = load_pending_plan_record(db, project_id, task_id)
        if isinstance(plan_record, dict) and plan_record.get("plan_id"):
            invalidate_plan(
                db, plan_record.get("plan_id"), "pending proposal cancelled by user"
            )
    clear_pending_proposal(db, project_id)
    db.flush()


def _record_expression_suggestion(
    db: Session, project_id: str, summary: dict[str, Any] | None
) -> str | None:
    """Persist an expression_type suggestion derived from a run summary."""
    expr = summary.get("expression") if isinstance(summary, dict) else None
    if not isinstance(expr, dict):
        return None
    all_integer = expr.get("all_integer")
    all_nonnegative = expr.get("all_nonnegative")
    if not isinstance(all_integer, bool) or not isinstance(all_nonnegative, bool):
        return None
    if all_integer and all_nonnegative:
        delete_project_field(db, project_id, "suggested_param:expression_type")
        return None
    value = "other"
    upsert_project_field(
        db,
        project_id=project_id,
        key="suggested_param:expression_type",
        value=value,
        status="agent_inferred",
        source="upstream_summary",
        evidence="expression values are not non-negative integer counts",
    )
    return value


def _infer_expression_type_from_matrix(
    path: Path, max_rows: int = 50, max_samples: int = 30
) -> str | None:
    """Classify sampled matrix values as counts/tpm/fpkm/logcpm/other.

    Delimiter is auto-detected (CSV/TSV/;-delimited, optionally gzipped) so TSV
    matrices such as expression_tpm.tsv are sampled correctly.  Filename or
    column-header hints (tpm/fpkm/logcpm) refine continuous non-negative data
    where values alone cannot distinguish TPM from FPKM.  Returns None when the
    file cannot be sampled or contains non-numeric cells.
    """
    try:
        from bioa.execution.adapters import detect_delimiter, open_text

        with open_text(path) as fh:
            first = fh.readline()
            if not first or not first.strip():
                return None
            delimiter = detect_delimiter(first)
            header = [
                c.strip().strip('"')
                for c in next(csv.reader(io.StringIO(first), delimiter=delimiter))
            ]
            if not header or len(header) < 2:
                return None
            hint_text = (path.name + " " + " ".join(header)).lower()
            hint: str | None = None
            if "fpkm" in hint_text:
                hint = "fpkm"
            elif "tpm" in hint_text:
                hint = "tpm"
            elif any(k in hint_text for k in ("logcpm", "log2cpm", "log2-cpm", "log_cpm")):
                hint = "logcpm"
            saw_value = False
            non_integer = False
            saw_negative = False
            max_value = float("-inf")
            for row_idx, row in enumerate(csv.reader(fh, delimiter=delimiter)):
                if row_idx >= max_rows:
                    break
                for cell in row[1 : 1 + max_samples]:
                    text = cell.strip()
                    if not text:
                        continue
                    try:
                        value = float(text)
                    except ValueError:
                        return None
                    saw_value = True
                    if not math.isfinite(value):
                        continue
                    max_value = max(max_value, value)
                    if value < 0:
                        saw_negative = True
                    if abs(value - round(value)) > 1e-9:
                        non_integer = True
            if not saw_value:
                return None
            if saw_negative:
                return "logcpm"
            if not non_integer:
                if hint in ("tpm", "fpkm", "logcpm"):
                    return hint
                return "counts"
            if hint in ("tpm", "fpkm", "logcpm"):
                return hint
            if max_value <= 30:
                return "logcpm"
            return "other"
    except OSError:
        return None

def _matrix_looks_non_count(path: Path, max_rows: int = 50, max_samples: int = 30) -> bool:
    """Sample a few expression-matrix rows and report non-count values."""
    inferred = _infer_expression_type_from_matrix(path, max_rows, max_samples)
    return inferred is not None and inferred != "counts"


def _maybe_infer_expression_type(
    db: Session,
    *,
    task: Task,
    contract: SkillContract,
    roots: list[str],
    trusted: set[str],
    notes: list[str],
) -> None:
    """Infer expression_type=other when sampled counts values are non-integer.

    Only runs for skills that declare ``expression_type`` and never overrides a
    user-confirmed or upstream-summary value. The suggestion is exposed in the
    proposal (status=agent_inferred, source=data_inspection) so the user still
    explicitly confirms it before execution.
    """
    if "expression_type" not in contract.params:
        return
    ctx_map = get_context_map(db, task.id)
    row = ctx_map.get("expression_type")
    if row is not None and row.status == "user_confirmed":
        return
    if row is not None and row.source == "upstream_summary":
        return
    counts_row = ctx_map.get("counts")
    value = (counts_row.value_json or {}).get("value") if counts_row is not None else None
    if not isinstance(value, str) or not Path(value).is_file():
        return
    if not (path_is_allowed(value, roots) or value in trusted):
        return
    if row is not None and row.source == "data_inspection" and row.status == "agent_inferred":
        return
    inferred_type = _infer_expression_type_from_matrix(Path(value))
    if inferred_type is None or inferred_type == "counts":
        return
    upsert_field(
        db,
        task_id=task.id,
        key="expression_type",
        value=inferred_type,
        status="agent_inferred",
        source="data_inspection",
        evidence=(
            f"sampled values in {Path(value).name} are not non-negative integer counts "
            f"(inferred {inferred_type})"
        ),
        is_required="expression_type" in set(required_keys(contract)),
    )
    note_text = (
        f"inferred expression_type={inferred_type} from sampled expression values "
        "(confirm in proposal)"
    )
    if note_text not in notes:
        notes.append(note_text)


def _select_handoff_file(
    target_key: str,
    entries: list[Any],
    outcome_workspace: Path,
) -> tuple[Path, str] | None:
    """Choose the most suitable single file from a multiple-output artifact."""
    scored: list[tuple[int, Path, str]] = []
    for item in entries:
        path = (outcome_workspace / item.path).resolve()
        if not path.is_file():
            continue
        name = path.name.lower()
        if name.endswith((".tar", ".tar.gz", ".tgz", ".zip", ".bz2", ".rar")):
            continue
        if not name.endswith((".csv", ".tsv", ".txt", ".csv.gz", ".tsv.gz", ".txt.gz")):
            continue
        score = -10
        if target_key == "counts":
            if any(k in name for k in ("count", "readcount", "raw_count")):
                score += 12
            if any(k in name for k in ("expr", "matrix")):
                score += 6
            if any(k in name for k in ("tpm", "fpkm", "cpm", "rpkm")):
                score += 3
            if any(k in name for k in ("meta", "sample", "clinical", "annot")):
                score -= 8
        else:
            if target_key.lower() in name:
                score += 8
            if any(k in name for k in ("expr", "matrix", "count")):
                score += 3
        if name.endswith((".csv", ".tsv", ".csv.gz", ".tsv.gz")):
            score += 2
        scored.append((score, path, str(item.artifact)))
    if not scored:
        return None
    scored.sort(key=lambda row: (-row[0], row[1].name))
    best = scored[0]
    if best[0] <= -10:
        return None
    return best[1], best[2]


def _resolve_handoff_input_path(
    db: Session,
    *,
    project: Project,
    target_contract: SkillContract,
    target_key: str,
    source_artifact: str,
    artifact_map: dict[str, Any],
    outcome_workspace: Path,
    exclude_paths: set[str],
    roots: list[str],
) -> tuple[str | None, str]:
    """Resolve one downstream input from upstream outputs, artifacts or data_root."""
    upstream = artifact_map.get(source_artifact)
    if upstream is not None:
        path = (outcome_workspace / upstream.path).resolve()
        if path.is_file():
            return str(path), f"upstream output {source_artifact}"
        upstream = None

    # Multiple-output directories are registered as ``<artifact>:<file_name>``.
    spec = target_contract.inputs.get(target_key)
    prefix = f"{source_artifact}:"
    prefixed = [
        item for name, item in artifact_map.items()
        if str(name).startswith(prefix)
    ]
    # A downstream input that expects a path/directory can consume the parent
    # directory (e.g. tcga_download expression_files -> expression_import source).
    if upstream is None and spec is not None and spec.kind in ("directory", "path"):
        matching = prefixed
        if matching:
            dirs = {
                (outcome_workspace / item.path).resolve().parent
                for item in matching
            }
            if len(dirs) == 1:
                directory = next(iter(dirs))
                if directory.is_dir():
                    return str(directory), (
                        f"upstream output {source_artifact} "
                        f"({len(matching)} files)"
                    )
    # Single-file inputs can also select one file from a multiple-output
    # directory (e.g. geo_download supplementary counts -> extract counts).
    if upstream is None and spec is not None and spec.kind == "file" and prefixed:
        chosen = _select_handoff_file(target_key, prefixed, outcome_workspace)
        if chosen is not None:
            chosen_path, chosen_name = chosen
            return str(chosen_path), (
                f"upstream output {chosen_name or source_artifact}"
            )

    # Fall back to compatible project artifacts or discovered files (e.g. a
    # downloaded GEO supplementary counts file or a data_root counts matrix).
    catalog = artifact_catalog(db, project.id)
    discovered = scan_project_files(project, roots) if project.data_root else []
    entries = _augment_files_with_artifacts(discovered, catalog)
    entries = [
        entry for entry in entries
        if str(Path(entry["path"]).resolve()) not in exclude_paths
    ]
    matched = match_inputs_from_files(target_contract, entries, key=target_key)
    candidate = matched.get(target_key)
    if candidate and Path(candidate).is_file():
        resolved = str(Path(candidate).resolve())
        label = next(
            (
                str(entry.get("artifact") or entry.get("name"))
                for entry in entries
                if str(Path(entry["path"]).resolve()) == resolved
            ),
            Path(resolved).name,
        )
        return resolved, f"project artifact {label}"
    return None, ""


def _infer_handoff_params(
    db: Session,
    *,
    target_task: Task,
    target_contract: SkillContract,
    source_contract: SkillContract,
    outcome_summary: dict[str, Any] | None,
    resolved_inputs: dict[str, str],
    required: set[str],
) -> dict[str, Any]:
    """Carry forward safe optional parameter suggestions from upstream results."""
    suggested: dict[str, Any] = {}
    if "expression_type" not in target_contract.params:
        return suggested
    summary = outcome_summary or {}
    expr = summary.get("expression") if isinstance(summary.get("expression"), dict) else {}
    non_count = False
    evidence = ""
    if isinstance(expr.get("all_integer"), bool):
        non_count = not (expr.get("all_integer") and expr.get("all_nonnegative"))
        evidence = f"non-count expression values in upstream {source_contract.name} summary"
    elif "counts" in resolved_inputs:
        counts_path = Path(resolved_inputs["counts"])
        if counts_path.is_file() and _matrix_looks_non_count(counts_path):
            non_count = True
            evidence = (
                f"non-integer expression values in {counts_path.name} "
                "(inferred by sampling; confirm in proposal)"
            )
    if non_count:
        upsert_field(
            db,
            task_id=target_task.id,
            key="expression_type",
            value="other",
            status="agent_inferred",
            source="upstream_summary",
            evidence=evidence,
            is_required="expression_type" in required,
        )
        suggested["expression_type"] = "other"
    return suggested


def _inherit_handoff_params(
    db: Session,
    *,
    project: Project,
    source_task: Task | None,
    source_contract: SkillContract,
    target_task: Task,
    target_contract: SkillContract,
    outcome: ExecutionOutcome,
    resolved_inputs: dict[str, str],
    request_text: str | None = None,
) -> dict[str, Any]:
    """Carry contrast/scale/method/design parameters across a skill handoff."""
    inherited: dict[str, Any] = {}
    evidence: dict[str, str] = {}
    source_params: dict[str, Any] = {}
    inferred_keys: set[str] = set()
    source_result = getattr(outcome, "result", None)
    if source_result is not None:
        source_params.update(getattr(source_result, "params", None) or {})
    ctx_map: dict[str, Any] = {}
    if source_task is not None:
        try:
            ctx_map = get_context_map(db, source_task.id)
        except Exception:
            ctx_map = {}
        for key, row in ctx_map.items():
            value = (row.value_json or {}).get("value")
            if value is not None and row.status in (
                "user_confirmed", "file_verified", "agent_inferred"
            ):
                source_params.setdefault(key, value)
                if row.status == "agent_inferred":
                    inferred_keys.add(key)
    # Deterministic request metadata (contrast/scale/method) from the active
    # request or, when the user just confirmed, from the original request text.
    request_meta: dict[str, Any] = {}
    try:
        from bioa.agent.conversation_state import parse_request_metadata
    except Exception:  # pragma: no cover - defensive
        parse_request_metadata = None
    try:
        state = load_conversation_state(db, project.id)
        request = state.active_request
    except Exception:
        request = None
    if request is not None and request.text and request.text not in ("(confirm)", "(cancel)", "(message)"):
        if parse_request_metadata is not None:
            request_meta.update(parse_request_metadata(request.text))
    if request_text and parse_request_metadata is not None:
        parsed = parse_request_metadata(request_text)
        for key in ("requested_contrasts", "requested_scale", "requested_method"):
            if not request_meta.get(key) and parsed.get(key):
                request_meta[key] = parsed[key]
    contrasts = request_meta.get("requested_contrasts") or []
    if contrasts:
        source_params.setdefault("contrast", contrasts[0])
        if len(contrasts) > 1:
            source_params.setdefault("contrasts", list(contrasts))
        inferred_keys.discard("contrast")
    if request_meta.get("requested_scale"):
        source_params.setdefault("expression_type", request_meta["requested_scale"])
        inferred_keys.discard("expression_type")
    if request_meta.get("requested_method"):
        source_params.setdefault("method", request_meta["requested_method"])
        inferred_keys.discard("method")
    design_keys = {
        "expression_type", "method", "inference_type", "contrast", "contrasts",
        "direction", "batch_column", "subject_column", "paired_column",
        "duplicate_gene_policy", "padj_cutoff", "lfc_cutoff",
    }
    for key, spec in target_contract.params.items():
        if key in ("style", "highlight_genes"):
            continue
        if key not in source_params:
            pv = get_project_value(db, project.id, f"param:{key}")
            if pv is not None:
                source_params[key] = pv
            elif key not in design_keys:
                continue
        value = source_params.get(key)
        if value is None:
            continue
        try:
            check_param_value(spec, value)
        except SkillContractError:
            continue
        if key not in inherited:
            inherited[key] = value
            evidence[key] = f"inherited from {source_contract.name}"
    # Design metadata columns detected directly from the upstream metadata table.
    group_path: Path | None = None
    for key in ("group", "metadata", "sample_metadata"):
        row = ctx_map.get(key)
        if row is not None:
            value = (row.value_json or {}).get("value")
            if isinstance(value, str) and Path(value).is_file():
                group_path = Path(value)
                break
    if group_path is None:
        for key in ("group", "metadata", "sample_metadata"):
            raw = resolved_inputs.get(key)
            if raw and Path(raw).is_file():
                group_path = Path(raw)
                break
    if group_path is not None:
        try:
            from bioa.agent.dataset_flow import parse_group_table

            parsed = parse_group_table(group_path) or {}
            candidates = {
                "batch_column": parsed.get("batch_column"),
                "subject_column": parsed.get("pairing_column") or parsed.get("subject_column"),
                "paired_column": parsed.get("pairing_column"),
            }
            for key, value in candidates.items():
                if not value or key in inherited:
                    continue
                spec = target_contract.params.get(key)
                if spec is None:
                    continue
                try:
                    check_param_value(spec, str(value))
                except SkillContractError:
                    continue
                inherited[key] = str(value)
                evidence[key] = f"detected in upstream metadata {group_path.name}"
        except Exception:
            pass
    if inherited:
        required = set(required_keys(target_contract))
        for key, value in inherited.items():
            if key in inferred_keys:
                upsert_field(
                    db,
                    task_id=target_task.id,
                    key=key,
                    value=value,
                    status="agent_inferred",
                    source="upstream_summary",
                    evidence=evidence.get(
                        key, f"inferred upstream by {source_contract.name}; confirm in proposal"
                    ),
                    is_required=key in required,
                )
            else:
                upsert_field(
                    db,
                    task_id=target_task.id,
                    key=key,
                    value=value,
                    status="user_confirmed",
                    source="handoff",
                    evidence=evidence.get(key, f"inherited from {source_contract.name}"),
                    is_required=key in required,
                )
    return inherited


def _prepare_skill_handoffs(
    db: Session,
    *,
    project: Project,
    outcome: ExecutionOutcome,
    settings: Settings,
    source_task: Task | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Generic follow-up skill wiring declared via ``handoff`` in skill.md."""
    try:
        registry = discover(settings.skills_dir, extra_dirs=[getattr(settings, "community_skills_dir", "")])
    except SkillContractError:
        return None
    source_name = outcome.result.skill
    if source_name not in registry:
        return None
    source_contract = registry.get(source_name)
    if not source_contract.handoff:
        return None

    artifact_map = {a.artifact: a for a in outcome.result.artifacts}
    exclude_paths = {
        str((outcome.workspace / artifact.path).resolve())
        for artifact in outcome.result.artifacts
    }
    roots = _project_roots(project, settings)
    summary = outcome.summary or {}

    def _artifact_present(name: str) -> bool:
        return name in artifact_map or any(
            str(key).startswith(f"{name}:") for key in artifact_map
        )

    origin_text = _task_origin_request_text(db, project.id, source_task)
    wants_downstream = _request_wants_analysis(origin_text)

    for handoff in source_contract.handoff:
        if handoff.when_outputs and not all(
            _artifact_present(name) for name in handoff.when_outputs
        ):
            continue
        if handoff.skill not in registry:
            continue
        target_contract = registry.get(handoff.skill)
        resolved: dict[str, str] = {}
        provenance: dict[str, str] = {}
        for target_key, source_artifact in handoff.inputs.items():
            if target_key not in target_contract.inputs:
                continue
            path, label = _resolve_handoff_input_path(
                db,
                project=project,
                target_contract=target_contract,
                target_key=target_key,
                source_artifact=source_artifact,
                artifact_map=artifact_map,
                outcome_workspace=outcome.workspace,
                exclude_paths=exclude_paths,
                roots=roots,
            )
            if path is not None:
                resolved[target_key] = path
                provenance[target_key] = label
        missing_required = [
            key
            for key, spec in target_contract.inputs.items()
            if spec.required and key not in resolved
        ]
        if missing_required:
            continue

        target_task = Task(
            project_id=project.id,
            title=f"续接 {handoff.skill}（来自 {source_name}）",
            analysis_type=handoff.skill,
            state="interview",
        )
        db.add(target_task)
        db.flush()
        db.refresh(target_task)
        required = set(required_keys(target_contract))
        for key, path in resolved.items():
            upsert_field(
                db,
                task_id=target_task.id,
                key=key,
                value=path,
                status="file_verified",
                source="artifact",
                evidence=f"handoff {provenance.get(key, key)}",
                is_required=key in required,
            )
        inherited = _inherit_handoff_params(
            db,
            project=project,
            source_task=source_task,
            source_contract=source_contract,
            target_task=target_task,
            target_contract=target_contract,
            outcome=outcome,
            resolved_inputs=resolved,
            request_text=origin_text,
        )
        suggested = _infer_handoff_params(
            db,
            target_task=target_task,
            target_contract=target_contract,
            source_contract=source_contract,
            outcome_summary=summary,
            resolved_inputs=resolved,
            required=required,
        )
        inherited = {**inherited, **suggested}
        handoff_notes: list[str] = []
        if target_contract.name == "geo_series_matrix_extract":
            series_path = resolved.get("series_matrix")
            if series_path:
                meta = parse_series_matrix(series_path)
                if (
                    meta
                    and meta.get("has_expression") is False
                    and "counts" in resolved
                ):
                    ctx_e = get_context_map(db, target_task.id)
                    if "expression_source" not in ctx_e:
                        upsert_field(
                            db,
                            task_id=target_task.id,
                            key="expression_source",
                            value="counts",
                            status="agent_inferred",
                            source="upstream_summary",
                            evidence=(
                                "series matrix contains metadata only; expression "
                                f"values come from {Path(resolved['counts']).name}"
                            ),
                            is_required=False,
                        )
                        handoff_notes.append(
                            "series matrix 仅含样本元数据，已推断 expression_source=counts"
                        )
                ctx_after = get_context_map(db, target_task.id)
                contrast_row = ctx_after.get("contrast")
                contrast_val = (
                    (contrast_row.value_json or {}).get("value")
                    if contrast_row is not None else None
                )
                if not isinstance(contrast_val, str):
                    contrast_val = inherited.get("contrast")
                _infer_group_field_param(
                    db,
                    task=target_task,
                    contract=target_contract,
                    series_matrix_path=series_path,
                    contrast=contrast_val if isinstance(contrast_val, str) else None,
                    origin_text=origin_text,
                    auto_select=wants_downstream,
                    notes=handoff_notes,
                )
        if (
            target_contract.name == "differential_expression"
            and "group" in resolved
            and wants_downstream
        ):
            ctx_d = get_context_map(db, target_task.id)
            contrast_row = ctx_d.get("contrast")
            has_contrast = bool(
                contrast_row is not None
                and (contrast_row.value_json or {}).get("value")
            )
            if not has_contrast:
                groups: dict[str, int] = {}
                try:
                    group_path = resolved["group"]
                    if Path(group_path).is_file():
                        from bioa.agent.dataset_flow import parse_group_table

                        parsed_gt = parse_group_table(group_path) or {}
                        gvals = parsed_gt.get("groups") or {}
                        if isinstance(gvals, dict):
                            for name, val in gvals.items():
                                if isinstance(val, (list, tuple)):
                                    groups[str(name)] = len(val)
                                elif isinstance(val, (int, float)):
                                    groups[str(name)] = int(val)
                                elif isinstance(val, str):
                                    groups[str(name)] = 1 if val else 0
                    if not groups:
                        for cand in describe_group_candidates(group_path):
                            vals = cand.get("values") or {}
                            if isinstance(vals, dict) and len(vals) >= 2:
                                groups = {str(k): int(v) for k, v in vals.items()}
                                break
                except Exception:
                    groups = {}
                if len(groups) >= 2:
                    _infer_contrast_from_groups(
                        db,
                        project=project,
                        task=target_task,
                        contract=target_contract,
                        groups=groups,
                        notes=handoff_notes,
                        evidence_prefix="inferred from group table",
                    )
        upstream_ids = list(
            getattr(outcome, "contrast_result_ids", None)
            or (
                [getattr(outcome, "result_id", None)]
                if getattr(outcome, "result_id", None) else []
            )
        )
        if upstream_ids:
            upsert_project_field(
                db,
                project_id=project.id,
                key=f"upstream_result_ids:{target_task.id}",
                value=upstream_ids,
                status="file_verified",
                source="handoff",
            )
        try:
            from bioa.agent.conversation_state import build_analysis_request

            req = build_analysis_request(
                project_id=project.id,
                text=(
                    origin_text
                    if origin_text
                    else f"续接 {handoff.skill}（来自 {source_name}）"
                ),
                action="message",
                explicit_skill=handoff.skill,
                task_id=target_task.id,
                confirmed_fields=inherited,
            )
            upsert_project_field(
                db,
                project_id=project.id,
                key=f"analysis_request:{target_task.id}",
                value=req.model_dump(mode="json"),
                status="user_confirmed",
                source="handoff",
            )
        except Exception:
            logger.debug("handoff request persistence failed", exc_info=True)
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=target_task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=handoff.skill,
            status="user_confirmed",
            source="agent",
        )

        lines = [f"下一步可以直接续接 {handoff.skill}：上游产物已准备好。"]
        for key, path in resolved.items():
            label = provenance.get(key)
            suffix = f"（{label}）" if label else ""
            lines.append(f"- {key}: {Path(path).name}{suffix}")
        group_info = summary.get("group") if isinstance(summary.get("group"), dict) else {}
        groups = group_info.get("groups") if isinstance(group_info.get("groups"), dict) else {}
        if group_info.get("present") and groups:
            group_text = "、".join(f"{k} ({v})" for k, v in groups.items())
            field = group_info.get("field")
            lines.append(
                f"检测到分组（字段 {field}）：{group_text}。"
                if field
                else f"检测到分组：{group_text}。"
            )
        if inherited:
            lines.append(
                "已继承上游参数："
                + "、".join(f"{k}={v}" for k, v in sorted(inherited.items()))
            )
        if handoff_notes:
            lines.append("已推断的后续参数（请在确认前核对）：")
            lines.extend(f"- {note}" for note in handoff_notes)
        if suggested.get("expression_type") and "expression_type" not in inherited:
            lines.append(
                "已根据表达值分布推断 expression_type=other（非 counts，默认建议走 "
                "limma-trend 并标记为 exploratory；若你明确指定 edgeR/DESeq2，"
                "会按你的指定执行并提示风险），会在提案参数中列出，确认前请留意。"
            )
        try:
            roots = _project_roots(project, settings)
            trusted, _ = _trusted_artifact_map(db, project.id)
            ctx_map = get_context_map(db, target_task.id)
            readiness = compute_readiness(
                target_contract, ctx_map, roots, trusted_paths=trusted
            )
            if readiness.ready:
                lines.append("请确认是否执行，或继续补充参数。")
            else:
                lines.append(next_question(target_contract, readiness))
        except Exception:  # pragma: no cover - defensive
            pass
        info = {
            "skill": handoff.skill,
            "task_id": target_task.id,
            "inputs": resolved,
            "suggested_params": suggested,
            "inherited_params": inherited,
            "inferred_notes": handoff_notes,
            "upstream_result_ids": upstream_ids,
            "from_skill": source_name,
        }
        return "\n".join(lines), info
    return None


def _execute_with_r_package_install(
    execute: Callable[[], ExecutionOutcome],
    *,
    install: Callable[[list[str]], PackageInstallReport] | None = None,
    max_retries: int = 2,
) -> tuple[ExecutionOutcome, list[PackageInstallReport]]:
    """Run ``execute`` and auto-install missing R packages before retrying."""
    installer = install or install_r_packages
    reports: list[PackageInstallReport] = []
    retries = 0
    while True:
        outcome = execute()
        if outcome.result.ok or retries >= max_retries:
            return outcome, reports
        missing = extract_missing_r_packages(
            "\n".join(
                part
                for part in (outcome.result.stderr, outcome.result.stdout)
                if part
            )
        )
        if not missing:
            return outcome, reports
        try:
            report = installer(missing)
        except Exception:
            logger.exception("automatic R package installation failed")
            return outcome, reports
        reports.append(report)
        if not report.ok:
            return outcome, reports
        retries += 1


def _handle_plan_drift(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    roots: list[str],
    trusted: set[str],
    settings: Settings,
    provider: LLMProvider | None,
    drift_reasons: list[str],
    intent: str,
    action: str,
) -> ProjectChatResult:
    """Block execution of a stale/tampered plan snapshot and request re-approval."""
    delete_project_field(db, project.id, f"pending_plan_record:{task.id}")
    turn_notes: list[str] = []
    readiness, proposal, blocked = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=contract,
        ctx_map=get_context_map(db, task.id),
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=turn_notes,
        provider=provider,
    )
    reason_txt = "、".join(drift_reasons) or "unknown_change"
    prefix = (
        f"批准后上下文已发生变化或计划快照无效（{reason_txt}），已阻止执行旧计划快照；"
        "请重新审阅并确认新方案。\n"
    )
    note = _join_notes(*turn_notes) or None
    if blocked:
        task.state = "interview"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="question", content=prefix + blocked,
            payload={"missing_fields": [], "adaptation_blocked": True,
                     "plan_drift": list(drift_reasons)},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent=intent, action=action,
            skill=contract.name, task_id=task.id, assistant=assistant,
            missing_fields=[], question=prefix + blocked,
            context=list_project_context(db, project.id), note=note,
        )
    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        plan_rec = _persist_proposal_plan(
            db, project=project, task=task, contract=contract, proposal=proposal
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=contract.name,
            status="user_confirmed", source="agent",
        )
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="approval_request",
            content=prefix + _proposal_text(proposal, contract.description),
            payload={
                "proposal": proposal,
                "plan_drift": list(drift_reasons),
                **(
                    {"plan_id": plan_rec["plan_id"], "plan_hash": plan_rec["plan_hash"]}
                    if plan_rec else {}
                ),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent=intent, action=action,
            skill=contract.name, task_id=task.id, assistant=assistant,
            proposal=proposal, context=list_project_context(db, project.id),
            note=note,
        )
    task.state = "interview"
    question = prefix + next_question(contract, readiness)
    assistant = add_project_message(
        db, project_id=project.id, task_id=task.id, role="agent",
        message_type="question", content=question,
        payload={"missing_fields": list(readiness.missing),
                 "plan_drift": list(drift_reasons)},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id, state=task.state, intent=intent, action=action,
        skill=contract.name, task_id=task.id, assistant=assistant,
        missing_fields=list(readiness.missing), question=question,
        context=list_project_context(db, project.id), note=note,
    )


def _direction_steps(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return []
    out: list[dict[str, Any]] = []
    for step in snapshot.get("steps") or []:
        if not isinstance(step, dict):
            continue
        meta = step.get("metadata") if isinstance(step.get("metadata"), dict) else {}
        if meta.get("step_kind") == "direction" and meta.get("direction") in ("up", "down"):
            out.append(step)
    return out


def _execute_direction_steps(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    settings: Settings,
    llm: LLMProvider | None,
    user_msg: ProjectMessage,
    user_content: str | None,
    intent: str,
    extraction_degraded: bool,
    note: str | None,
    approved_snapshot: dict[str, Any],
    plan_id: str | None,
    approval_id: str | None,
) -> ProjectChatResult:
    """Execute every direction step (up/down) of an approved plan snapshot."""
    steps = _direction_steps(approved_snapshot)
    results: list[tuple[str, ProjectChatResult]] = []
    for idx, step in enumerate(steps, start=1):
        meta = step.get("metadata") or {}
        direction = str(meta.get("direction"))
        step_snapshot = copy.deepcopy(approved_snapshot)
        step_params = dict(step.get("parameters") or step_snapshot.get("params") or {})
        step_params["direction"] = direction
        step_snapshot["params"] = step_params
        step_snapshot["direction_step"] = direction
        res = _execute_task(
            db,
            project=project,
            task=task,
            contract=contract,
            settings=settings,
            llm=llm,
            user_msg=user_msg,
            user_content=user_content,
            intent=intent,
            extraction_degraded=extraction_degraded,
            note=note,
            approved_snapshot=step_snapshot,
            plan_id=plan_id,
            approval_id=approval_id,
            attempt_no=idx,
        )
        results.append((direction, res))
        if res.state != "completed":
            # Persist what succeeded, but stop if R/QC failed hard.
            if res.state == "failed":
                break
    if not results:
        # Defensive fallback; should not happen for multi-direction snapshots.
        return _execute_task(
            db,
            project=project,
            task=task,
            contract=contract,
            settings=settings,
            llm=llm,
            user_msg=user_msg,
            user_content=user_content,
            intent=intent,
            extraction_degraded=extraction_degraded,
            note=note,
            approved_snapshot=approved_snapshot,
            plan_id=plan_id,
            approval_id=approval_id,
        )
    last = results[-1][1]
    result_ids: list[str] = []
    direction_results: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    seen_art: set[tuple[str, str]] = set()
    assistant_parts: list[str] = []
    for direction, res in results:
        ex = res.execution if isinstance(res.execution, dict) else {}
        rid = ex.get("result_id")
        if isinstance(rid, str) and rid:
            result_ids.append(rid)
        direction_results.append({
            "direction": direction,
            "skill": res.skill,
            "result_id": rid,
            "state": res.state,
            "result_ids": list(ex.get("result_ids") or ([rid] if rid else [])),
        })
        for art in res.artifacts or []:
            key = (str(art.get("artifact")), str(art.get("path")))
            if key not in seen_art:
                seen_art.add(key)
                artifacts.append(art)
        assistant_parts.append(f"【{direction}】\n{res.assistant.content}")
    combined_execution = dict(last.execution or {})
    combined_execution["result_ids"] = result_ids
    combined_execution["contrast_result_ids"] = result_ids
    if result_ids:
        combined_execution["result_id"] = result_ids[0]
    combined_execution["direction_results"] = direction_results
    combined_state = "completed" if all(r.state == "completed" for _, r in results) else (
        "failed" if any(r.state == "failed" for _, r in results) else results[-1][1].state
    )
    combined_text = "\n\n".join(assistant_parts)
    # The last step's result message carries the combined user-facing summary.
    last.assistant.content = combined_text
    payload = dict(last.assistant.payload_json or {})
    payload["direction_results"] = direction_results
    last.assistant.payload_json = payload
    if last.outcome is not None:
        try:
            last.outcome.contrast_result_ids = result_ids
        except Exception:
            pass
    db.add(last.assistant)
    db.commit()
    return ProjectChatResult(
        project_id=last.project_id,
        state=combined_state,
        intent=last.intent,
        action=last.action,
        skill=last.skill,
        task_id=last.task_id,
        assistant=last.assistant,
        missing_fields=[],
        question=last.question,
        proposal=None,
        context=last.context,
        outcome=last.outcome,
        execution=combined_execution,
        artifacts=artifacts,
        degraded=bool(any(r.degraded for _, r in results) or extraction_degraded),
        note=_join_notes(note, *(r.note for _, r in results)),
    )


def _task_data_understanding(
    db: Session,
    project: Project,
    *,
    contract_name: str,
    task_id: str,
    task_dataset_id: str | None,
) -> dict[str, Any] | None:
    """Return the understanding summary owned by this task/dataset only.

    Task-scoped summaries are authoritative.  Project-level fallback is used
    only when its ``dataset_id`` matches the task's dataset id, so stale
    understanding from a previous dataset can never attach to a new run.
    """
    scoped = get_project_value(
        db, project.id, f"task_data_understanding:{task_id}"
    )
    if isinstance(scoped, dict):
        scoped_ds = scoped.get("dataset_id")
        if (
            isinstance(task_dataset_id, str)
            and task_dataset_id
            and isinstance(scoped_ds, str)
            and scoped_ds
            and scoped_ds != task_dataset_id
        ):
            return None
        return scoped
    if not isinstance(task_dataset_id, str) or not task_dataset_id:
        return None
    candidate = get_project_value(db, project.id, f"data_understanding:{contract_name}")
    if not isinstance(candidate, dict):
        return None
    candidate_ds = candidate.get("dataset_id")
    if isinstance(candidate_ds, str) and candidate_ds == task_dataset_id:
        return candidate
    return None


def _confirmation_groups_from_summary(summary: dict[str, Any]) -> dict[str, int]:
    raw_groups = summary.get("groups")
    groups: dict[str, int] = {}
    if isinstance(raw_groups, dict):
        for name, info in raw_groups.items():
            if isinstance(info, dict):
                count = info.get("n_samples")
                samples = info.get("samples")
                if not isinstance(count, int) and isinstance(samples, list):
                    count = len(samples)
                if isinstance(count, int):
                    groups[str(name)] = count
            elif isinstance(info, int):
                groups[str(name)] = info
    return groups


def _confirmation_sample_sets_from_summary(
    summary: dict[str, Any],
) -> tuple[dict[str, list[str]], bool]:
    """Return ({group: sorted samples}, complete) from the compact summary."""
    raw_groups = summary.get("groups")
    if not isinstance(raw_groups, dict) or not raw_groups:
        return {}, False
    out: dict[str, list[str]] = {}
    complete = True
    for name, info in raw_groups.items():
        if not isinstance(info, dict):
            complete = False
            continue
        samples = info.get("samples")
        count = info.get("n_samples")
        if not isinstance(samples, list):
            complete = False
            continue
        cleaned = sorted(str(sample) for sample in samples)
        if isinstance(count, int) and len(cleaned) < count:
            complete = False
        out[str(name)] = cleaned
    return out, complete


def _record_data_understanding_confirmation(
    db: Session,
    *,
    project: Project,
    contract: SkillContract,
    task: Task,
    readiness: Any,
    task_dataset_id: str | None = None,
) -> dict[str, Any] | None:
    """Record the user's generic confirm as explicit group confirmation."""
    if contract.name != "differential_expression":
        return None
    if not isinstance(task_dataset_id, str) or not task_dataset_id:
        task_dataset_id = get_project_value(
            db, project.id, f"task_dataset_id:{task.id}"
        )
    if not isinstance(task_dataset_id, str) or not task_dataset_id:
        return None
    summary = _task_data_understanding(
        db,
        project,
        contract_name=contract.name,
        task_id=task.id,
        task_dataset_id=task_dataset_id,
    )
    if not isinstance(summary, dict):
        return None
    summary_ds = summary.get("dataset_id")
    if isinstance(summary_ds, str) and summary_ds != task_dataset_id:
        return None
    group_path: str | None = None
    for key, raw in (getattr(readiness, "inputs", None) or {}).items():
        spec = contract.inputs.get(key)
        try:
            profile = resolve_profile(spec) if spec is not None else None
        except Exception:
            profile = None
        if profile == "sample_group_table" and isinstance(raw, str):
            group_path = raw
            break
    if group_path is None:
        raw_group = (getattr(readiness, "inputs", None) or {}).get("group")
        if isinstance(raw_group, str):
            group_path = raw_group

    confirmed_groups = _confirmation_groups_from_summary(summary)
    groups_source = "understanding_summary"
    if not confirmed_groups:
        design = get_project_value(db, project.id, f"data_design:{task.id}")
        if isinstance(design, dict) and isinstance(design.get("groups"), dict):
            from bioa.data.understanding import _summarize_value

            summarized = _summarize_value("experimental_design", design)
            if isinstance(summarized, dict) and isinstance(
                summarized.get("groups"), dict
            ):
                for name, count in summarized["groups"].items():
                    if isinstance(count, int):
                        confirmed_groups[str(name)] = count
            if confirmed_groups:
                groups_source = "data_design_override"

    file_groups: dict[str, int] | None = None
    file_samples: dict[str, list[str]] = {}
    if group_path and Path(group_path).is_file():
        try:
            parsed = parse_group_table(group_path) or {}
            raw_groups = parsed.get("groups") or {}
            if isinstance(raw_groups, dict) and raw_groups:
                file_groups = {
                    str(name): (len(members) if isinstance(members, list) else members)
                    for name, members in raw_groups.items()
                }
                file_samples = {
                    str(name): sorted(str(sample) for sample in members)
                    for name, members in raw_groups.items()
                    if isinstance(members, list)
                }
        except Exception:
            file_groups = None
            file_samples = {}
    confirmed_samples, samples_complete = (
        _confirmation_sample_sets_from_summary(summary)
    )
    mismatch: dict[str, Any] | None = None
    verified: bool | None = None
    if file_groups is not None:
        counts_match = bool(confirmed_groups) and file_groups == confirmed_groups
        if samples_complete and file_samples:
            sample_sets_match: bool | None = file_samples == confirmed_samples
            verified = counts_match and bool(sample_sets_match)
        else:
            sample_sets_match = None
            verified = counts_match
        if not verified:
            mismatch = {
                "confirmed_groups": dict(confirmed_groups),
                "file_groups": dict(file_groups),
                "counts_match": counts_match,
                "sample_sets_match": sample_sets_match,
            }
            if samples_complete:
                mismatch["confirmed_samples"] = {
                    name: list(samples)
                    for name, samples in confirmed_samples.items()
                }
            if file_samples:
                mismatch["file_samples"] = {
                    name: list(samples) for name, samples in file_samples.items()
                }
    from datetime import datetime, timezone

    value: dict[str, Any] = {
        "confirmed": True,
        "dataset_id": summary.get("dataset_id") or task_dataset_id,
        "schema_version": summary.get("schema_version"),
        "understanding_sha256": summary.get("understanding_sha256"),
        "groups": confirmed_groups,
        "groups_source": groups_source,
        "group_source": group_path,
        "group_file_verification": {
            "checked": file_groups is not None,
            "verified": verified,
            "file_groups": file_groups,
            "mismatch": mismatch,
        },
        "source": "user_confirm",
        "confirmed_at": datetime.now(timezone.utc).isoformat(),
    }
    if mismatch is not None:
        value["warnings"] = [
            "确认的分组与分组文件解析结果不一致；审计记录保留理解/方案中用户确认的分组。"
        ]
    upsert_project_field(
        db,
        project_id=project.id,
        key="data_understanding_confirmation:differential_expression",
        value=value,
        status="user_confirmed",
        source="data_understanding",
        evidence="generic proposal confirmation explicitly confirms dataset groups",
    )
    return value


def _execute_task(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    settings: Settings,
    llm: LLMProvider | None,
    user_msg: ProjectMessage,
    user_content: str | None,
    intent: str,
    extraction_degraded: bool,
    note: str | None,
    approved_snapshot: dict[str, Any] | None = None,
    plan_id: str | None = None,
    approval_id: str | None = None,
    attempt_no: int = 1,
) -> ProjectChatResult:
    emit_progress(
        "prepare",
        f"准备执行分析：{contract.name}",
        detail="读取已批准的参数与输入",
    )
    roots = _project_roots(project, settings)
    trusted, artifact_by_path = _trusted_artifact_map(db, project.id)
    extra_notes: list[str] = []
    if approved_snapshot is not None:
        # Execute exactly the approved snapshot (inputs + effective params).
        snap_inputs = {
            key: str(rec.get("path"))
            for key, rec in (approved_snapshot.get("inputs") or {}).items()
            if isinstance(rec, dict) and rec.get("path")
        }
        readiness = Readiness(
            inputs=snap_inputs,
            params=dict(approved_snapshot.get("params") or {}),
        )
        note = _join_notes(
            note, f"executing approved plan snapshot {approved_snapshot.get('plan_hash')}"
        )
        ctx_map = get_context_map(db, task.id)
    else:
        _maybe_infer_expression_type(
            db,
            task=task,
            contract=contract,
            roots=roots,
            trusted=trusted,
            notes=extra_notes,
        )
        if extra_notes:
            note = _join_notes(note, *extra_notes)
        ctx_map = get_context_map(db, task.id)
        readiness = compute_readiness(
            contract, ctx_map, roots, trusted_paths=trusted
        )
    post_hoc_meta = dict((approved_snapshot or {}).get("post_hoc_threshold") or {})
    if not readiness.ready:
        task.state = "interview"

        question = next_question(contract, readiness)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"missing_fields": readiness.missing},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=readiness.missing,
            question=question,
            proposal=None,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=note,
        )

    raw_inputs: dict[str, str] = {}
    allowed_inputs: dict[str, Path] = {}
    artifact_inputs: dict[str, Path] = {}
    for key, raw_path in readiness.inputs.items():
        resolved = Path(raw_path)
        if raw_path in trusted:
            artifact_inputs[key] = resolved
            artifact_id = artifact_by_path.get(raw_path)
            raw_inputs[key] = (
                f"artifact:{artifact_id}" if artifact_id else raw_path
            )
        else:
            allowed_inputs[key] = resolved
            raw_inputs[key] = raw_path
    # Enforce allow-list for non-artifact inputs.
    ensure_allowed_files({k: str(v) for k, v in allowed_inputs.items()}, roots)
    inputs_resolved: dict[str, Path] = {**artifact_inputs, **allowed_inputs}

    task.state = "executing"
    clear_pending_proposal(db, project.id)
    db.flush()
    # Persist the executing state before preparing environments / running R so
    # other UI actions can read and write the database while analysis runs.
    db.commit()
    output_root = resolve_output_root(db, project, settings, create=True)
    legacy_r = rscript_path()
    required_r = _contract_required_r_packages(contract)
    legacy_missing_pkgs = (
        list(required_r) if legacy_r is None else _missing_contract_r_packages(contract)
    )
    env_manager = EnvManager(settings)
    env_res = env_manager.resolve(
        contract,
        legacy_missing=legacy_missing_pkgs,
        legacy_rscript=legacy_r,
    )
    if (
        env_res.backend == "mamba"
        and env_res.needs_create
        and getattr(settings, "analysis_env_autocreate", True)
    ):
        try:
            env_res = env_manager.ensure_env(
                contract,
                legacy_missing=legacy_missing_pkgs,
                legacy_rscript=legacy_r,
            )
        except Exception as exc:
            env_res.needs_create = False
            env_res.available = False
            env_res.reason = f"分析环境准备异常：{exc}"
        if env_res.available:
            note = _join_notes(
                note,
                f"analysis environment ready: profile={env_res.profile}",
            )
    if env_res.backend == "mamba" and not env_res.available:
        task.state = "failed"
        content = (
            "执行失败：分析环境准备失败："
            + (env_res.reason or "未知错误")
            + "\n可运行 `BioA --doctor` 检查 mamba/conda、网络与镜像配置，"
            "或设置 BIOA_ANALYSIS_ENV_BACKEND=legacy 使用当前 Rscript。"
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=content,
            payload={
                "task_id": task.id,
                "skill": contract.name,
                "error": "analysis_environment_failed",
                "analysis_environment": env_res.to_dict(),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=_join_notes(note, "analysis environment failed"),
        )
    if env_res.backend == "legacy" and legacy_r is None:
        task.state = "failed"
        content = "执行失败：" + reason_r_missing_message()
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=content,
            payload={
                "task_id": task.id,
                "skill": contract.name,
                "error": "r_runtime_missing",
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=_join_notes(note, "R runtime missing"),
        )

    preinstall_reports: list[PackageInstallReport] = []
    if (
        getattr(settings, "auto_install_r_packages", True)
        and env_res.backend != "mamba"
    ):
        missing_r_packages = _missing_contract_r_packages(contract)
        if missing_r_packages:
            try:
                pre_report = install_r_packages(
                    missing_r_packages, backend=getattr(settings, "pkg_backend", "auto")
                )
            except Exception as exc:  # keep task state persisting cleanly
                pre_report = PackageInstallReport(
                    requested=list(missing_r_packages),
                    failed=list(missing_r_packages),
                    reasons={name: f"自动安装异常：{exc}" for name in missing_r_packages},
                    error=f"自动安装异常：{exc}",
                )
            preinstall_reports.append(pre_report)
            if not pre_report.ok:
                task.state = "failed"
                content = (
                    "执行失败：缺少技能所需 R 包，自动安装未成功。\n"
                    + format_install_report(pre_report)
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task.id,
                    role="agent",
                    message_type="error",
                    content=content,
                    payload={
                        "task_id": task.id,
                        "skill": contract.name,
                        "error": "r_package_install_failed",
                    },
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state=task.state,
                    intent=intent,
                    action="confirm",
                    skill=contract.name,
                    task_id=task.id,
                    assistant=assistant,
                    context=list_project_context(db, project.id),
                    degraded=extraction_degraded,
                    note=_join_notes(note, "R package auto-install failed"),
                )
            note = _join_notes(
                note,
                "auto-installed required R packages: "
                + ", ".join(pre_report.installed or []),
            )

    def _install_missing_packages(pkgs: list[str]) -> PackageInstallReport:
        return install_r_packages(
            pkgs, backend=getattr(settings, "pkg_backend", "auto")
        )

    task_dataset_id = get_project_value(db, project.id, f"task_dataset_id:{task.id}")
    task_dataset_spec_path = get_project_value(db, project.id, f"task_dataset_path:{task.id}")
    raw_upstream_ids = get_project_value(db, project.id, f"upstream_result_ids:{task.id}")
    upstream_ids = (
        [str(x) for x in raw_upstream_ids if x]
        if isinstance(raw_upstream_ids, list) else None
    )
    task_dataset_id = task_dataset_id if isinstance(task_dataset_id, str) else None
    provenance_extra: dict[str, Any] = dict(post_hoc_meta or {})
    if contract.name == "differential_expression":
        try:
            _record_data_understanding_confirmation(
                db,
                project=project,
                contract=contract,
                task=task,
                readiness=readiness,
                task_dataset_id=task_dataset_id,
            )
        except Exception:
            logger.exception("failed to record data understanding confirmation")
    if isinstance(task_dataset_spec_path, str) and Path(task_dataset_spec_path).is_file():
        try:
            provenance_extra.setdefault(
                "dataset_spec_sha256", sha256_file(task_dataset_spec_path)
            )
        except OSError:
            pass
    understanding_summary = _task_data_understanding(
        db,
        project,
        contract_name=contract.name,
        task_id=task.id,
        task_dataset_id=task_dataset_id,
    )
    if isinstance(understanding_summary, dict):
        understanding_path = get_project_value(
            db, project.id, f"task_understanding_path:{task.id}"
        )
        if not isinstance(understanding_path, str):
            candidate = understanding_summary.get("understanding_path")
            if isinstance(candidate, str):
                understanding_path = candidate
        if isinstance(understanding_path, str) and Path(understanding_path).is_file():
            provenance_extra.setdefault("data_understanding_path", understanding_path)
            try:
                provenance_extra.setdefault(
                    "data_understanding_sha256", sha256_file(understanding_path)
                )
            except OSError:
                pass
        if (
            "data_understanding_sha256" not in provenance_extra
            and isinstance(understanding_summary.get("understanding_sha256"), str)
        ):
            provenance_extra["data_understanding_sha256"] = understanding_summary[
                "understanding_sha256"
            ]
    emit_progress(
        "execute",
        f"运行分析技能：{contract.name}",
        detail="准备输入并启动计算",
    )
    try:
        outcome, install_reports = _execute_with_r_package_install(
            lambda: execute_and_record(
                db,
                task,
                contract,
                inputs_resolved,
                readiness.params,
                settings.data_dir,
                confirmed_by="user_turn",
                trigger_message_id=user_msg.id,
                project_output_root=output_root,
                environment=env_res.to_dict(include_env=True),
                upstream_result_ids=upstream_ids,
                dataset_id=task_dataset_id if isinstance(task_dataset_id, str) else None,
                dataset_spec_path=(
                    task_dataset_spec_path
                    if isinstance(task_dataset_spec_path, str)
                    else None
                ),
                plan_id=plan_id,
                approval_id=approval_id,
                attempt_no=attempt_no,
                provenance_extra=provenance_extra or None,
                commit_before_execute=True,
            ),
            install=_install_missing_packages,
        )
    except (SkillContractError, ExecutionError) as exc:
        task.state = "failed"
        guidance = diagnose_failure(exc, stage="execution").to_dict()
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=f"执行失败：{exc}\n\n建议：{guidance['suggestion']}",
            payload={
                "task_id": task.id,
                "skill": contract.name,
                "error": "execution_failed",
                "failure_guidance": guidance,
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction_degraded,
            note=_join_notes(note, str(exc)),
        )

    emit_progress(
        "result",
        "计算完成",
        detail=f"退出码 {outcome.result.exit_code} · 耗时 {outcome.result.duration_s:.1f}s",
    )
    execution = _execution_payload(outcome, task.id)
    artifacts = _run_artifacts_payload(outcome)
    install_notes = [
        format_install_report(r) for r in (*preinstall_reports, *install_reports)
    ]
    if not outcome.result.ok:
        task.state = "failed"
        stderr_tail = (outcome.result.stderr or "").strip()[-500:]
        stdout_tail = (outcome.result.stdout or "").strip()[-500:]
        detail = stderr_tail or stdout_tail
        log_path = outcome.workspace / "logs" / f"{contract.name}.log"
        if not log_path.is_file():
            log_path = outcome.run_workspace / "logs" / "run.log"
        content = (
            f"执行失败（exit_code={outcome.result.exit_code}）。"
            + (f"错误信息：{detail}" if detail else "请检查输入或参数后重试。")
            + f" 日志：{log_path}"
        )
        risk_warnings = _proposal_risk_warnings(contract, {"params": readiness.params})
        if risk_warnings:
            content += "\n\n" + "\n".join(
                f"⚠ 风险提示：{warning}" for warning in risk_warnings
            )
        if install_notes:
            content += "\n\nR 包自动安装尝试：\n" + "\n\n".join(install_notes)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=content,
            payload={"task_id": task.id, "skill": contract.name},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            outcome=outcome,
            execution=execution,
            artifacts=artifacts,
            degraded=extraction_degraded,
            note=_join_notes(note, *install_notes),
        )
    qc_failed = bool(
        getattr(outcome, "qc_errors", None)
        or (outcome.output_qc is not None and not outcome.output_qc.ok)
        or (outcome.input_qc is not None and not outcome.input_qc.ok)
    )
    if qc_failed:
        task.state = "failed"
        qc_parts = ["执行后科学 QC 未通过（任务未标记为完成，且不会触发 handoff）："]
        if outcome.input_qc is not None and not outcome.input_qc.ok:
            qc_parts.extend(
                f"- 输入 QC [{i.severity}] {i.code}: {i.message}"
                for i in outcome.input_qc.blockers
            )
        if outcome.output_qc is not None and not outcome.output_qc.ok:
            qc_parts.extend(
                f"- 输出 QC [{i.severity}] {i.code}: {i.message}"
                for i in outcome.output_qc.blockers
            )
        for err in (getattr(outcome, "qc_errors", None) or []):
            qc_parts.append(f"- QC 执行异常：{err}")
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content="\n".join(qc_parts),
            payload={
                "task_id": task.id,
                "skill": contract.name,
                "error": "scientific_qc_failed",
                "qc_errors": list(getattr(outcome, "qc_errors", None) or []),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            outcome=outcome,
            execution=execution,
            artifacts=artifacts,
            degraded=extraction_degraded,
            note=_join_notes(note, *install_notes),
        )
    skill_failed_status = getattr(outcome, "skill_status", "SUCCESS") not in (
        "SUCCESS",
        "PARTIAL_SUCCESS",
    ) or (
        outcome.analysis_result is not None
        and getattr(outcome.analysis_result, "status", "SUCCESS")
        not in ("SUCCESS", "PARTIAL_SUCCESS")
    )
    if skill_failed_status:
        task.state = "failed"
        analysis_status = (
            getattr(outcome.analysis_result, "status", None)
            or getattr(outcome, "skill_status", "INVALID_RESULT")
        )
        guidance = dict(getattr(outcome, "failure_guidance", None) or {})
        if not guidance:
            guidance = diagnose_failure(
                errors=[
                    *(getattr(getattr(outcome, "skill_result", None), "errors", None) or []),
                    *(getattr(outcome, "qc_errors", None) or []),
                ],
                stage=(
                    "output_validation"
                    if analysis_status == "INVALID_RESULT"
                    else "execution"
                ),
            ).to_dict()
        guidance_line = (
            f"\n\n建议：{guidance['suggestion']}" if guidance.get("suggestion") else ""
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content=(
                f"执行结果状态为 {analysis_status}（任务未标记为完成，且不会触发 handoff）。"
                "请检查输入/参数或输出校验后重试。" + guidance_line
            ),
            payload={
                "task_id": task.id,
                "skill": contract.name,
                "error": "skill_result_invalid",
                "skill_status": getattr(outcome, "skill_status", None),
                "analysis_status": analysis_status,
                "failure_guidance": guidance,
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=intent,
            action="confirm",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
            outcome=outcome,
            execution=execution,
            artifacts=artifacts,
            degraded=extraction_degraded,
            note=_join_notes(note, *install_notes),
        )
    if install_notes:
        note = _join_notes(note, *install_notes)

    task.state = "completed"
    recorded = record_run_artifacts_in_memory(
        db,
        project_id=project.id,
        task_id=task.id,
        skill=contract.name,
        artifacts=outcome.result.artifacts,
        workspace=outcome.workspace,
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="last_run_id",
        value=outcome.run_id,
        status="file_verified",
        source="execution",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"latest_run:{contract.name}",
        value={
            "run_id": outcome.run_id,
            "task_id": task.id,
            "skill": contract.name,
            "params": outcome.result.params,
            "dataset_id": (
                getattr(outcome, "dataset_id", None)
                or (task_dataset_id if isinstance(task_dataset_id, str) else None)
            ),
        },
        status="file_verified",
        source="execution",
    )
    if getattr(outcome, "result_id", None):
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"latest_result_id:{contract.name}",
            value=outcome.result_id,
            status="file_verified",
            source="execution",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"latest_result:{contract.name}",
            value={
                "result_id": outcome.result_id,
                "dataset_id": getattr(outcome, "dataset_id", None),
                "skill": contract.name,
                "run_id": outcome.run_id,
            },
            status="file_verified",
            source="execution",
        )
    update_memory_after_run(
        db,
        project_id=project.id,
        task_id=task.id,
        skill=contract.name,
        inputs={k: str(v) for k, v in readiness.inputs.items()},
        raw_inputs=raw_inputs,
        params=outcome.result.params,
        summary=outcome.summary,
        artifacts=recorded,
    )
    _record_expression_suggestion(db, project.id, outcome.summary)
    # Release the write transaction before the (potentially slow) LLM
    # interpretation step so the UI remains fully interactive.
    db.commit()
    preview = _preview_table(contract, outcome.run_workspace)
    artifact_names = [a.artifact for a in outcome.result.artifacts]
    emit_progress("interpret", "整理分析结果", detail="生成结果摘要与解读")
    text, interpret_degraded, interpret_note = interpret_result(
        skill=contract.name,
        summary=outcome.summary,
        artifact_names=artifact_names,
        preview=preview,
        provider=None if isinstance(llm, DisabledProvider) else llm,
        user_message=user_content,
        skill_instructions=contract.instructions or None,
    )
    if contract.name == "differential_expression":
        warning_text = format_summary_warnings(outcome.summary)
        if warning_text and warning_text not in text:
            text = text.rstrip() + "\n\n" + warning_text + "。"
    if post_hoc_meta.get("threshold_selected_post_hoc"):
        changed_txt = "、".join(
            f"{k}: {v.get('previous')} -> {v.get('current')}"
            for k, v in (post_hoc_meta.get("changed") or {}).items()
        )
        caveat = (
            "注意：threshold_selected_post_hoc=true — 本次阈值是在参考已有结果后调整的"
            f"（{changed_txt}），已按探索性（exploratory）解读，"
            "不构成确证性显著性证据，也不应据此宣称显著基因增多。"
        )
        if caveat not in text:
            text = text.rstrip() + "\n\n" + caveat
    followup_question: str | None = None
    followup_info: dict[str, Any] | None = None
    if contract.handoff and not get_project_value(
        db, project.id, f"multi_plan_for_step:{task.id}"
    ):
        prepared = _prepare_skill_handoffs(
            db, project=project, outcome=outcome, settings=settings,
            source_task=task,
        )
        if prepared is not None:
            followup_question, followup_info = prepared
            text = text + "\n\n" + followup_question
    if contract.name == "geo_download":
        sm_path = next(
            (a["path"] for a in artifacts if a.get("artifact") == "series_matrix"),
            None,
        )
        has_expr = _series_matrix_has_expression(sm_path) if sm_path else None
        supp_names = [
            str(a.get("artifact", "")).split(":", 1)[-1]
            for a in artifacts
            if str(a.get("artifact", "")).startswith("supplementary:")
        ]
        if has_expr is False:
            guidance = "注意：主 series matrix 只有样本元数据（不含表达矩阵）。"
            if supp_names:
                guidance += (
                    f"补充文件 {', '.join(supp_names[:3])} 可作为下游 counts 矩阵。"
                )
            guidance += (
                "下一步可以先拆分 series matrix 提取样本元数据并按分组字段生成分组表，"
                "再结合补充 counts 做差异分析。"
            )
            text = text + "\n\n" + guidance
    auto_viz: dict[str, Any] | None = None
    payload_image: dict[str, Any] | None = None
    if contract.name == "differential_expression":
        try:
            from bioa.agent.visualization_flow import (
                ensure_initial_visualization_for_result,
            )

            auto_viz = ensure_initial_visualization_for_result(
                db,
                project,
                analysis_result_id=getattr(outcome, "result_id", None),
                settings=settings,
                roots=roots,
                chart_type="volcano",
                user_request=user_content or "差异分析完成后自动创建初始火山图",
            )
        except Exception as exc:  # never fail the DE result on viz errors
            logger.exception("auto visualization creation failed")
            auto_viz = {
                "ok": False,
                "created": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if auto_viz is not None and not auto_viz.get("ok"):
            note = _join_notes(
                note, f"auto visualization failed: {auto_viz.get('error')}"
            )
            warn_line = (
                "火山图可视化自动创建失败（不影响差异分析结果）："
                f"{auto_viz.get('error')}"
            )
            if warn_line not in text:
                text = text.rstrip() + "\n\n⚠ " + warn_line + "。"
        elif auto_viz is not None:
            viz_id = auto_viz.get("visualization_id")
            ver = auto_viz.get("version_number")
            rid = auto_viz.get("analysis_result_id") or getattr(outcome, "result_id", None)
            auto_line = (
                f"已自动创建初始火山图可视化：AnalysisResult: {rid}；"
                f"Visualization: {viz_id} v{ver}（仅展示，未重新运行分析）。"
            )
            if auto_line not in text:
                text = text.rstrip() + "\n" + auto_line
        for item in artifacts:
            if item.get("artifact") != "volcano":
                continue
            candidate = Path(str(item.get("path") or ""))
            try:
                if candidate.is_file() and is_image_path(candidate):
                    payload_image = image_descriptor(candidate)
                    break
            except OSError:
                continue
    payload: dict[str, Any] = {
        "task_id": task.id,
        "skill": contract.name,
        "summary": outcome.summary,
        "artifacts": artifacts,
        "degraded": interpret_degraded,
    }
    if post_hoc_meta:
        payload["post_hoc_threshold"] = post_hoc_meta
    if followup_info is not None:
        payload["followup"] = followup_info
    if payload_image is not None:
        payload["image"] = payload_image
    if auto_viz is not None:
        payload["visualization"] = {
            key: auto_viz.get(key)
            for key in (
                "ok",
                "created",
                "visualization_id",
                "version_id",
                "version_number",
                "chart_type",
                "analysis_result_id",
                "error",
            )
            if auto_viz.get(key) is not None
        }
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="result",
        content=text,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent=intent,
        action="confirm",
        skill=contract.name,
        task_id=task.id,
        assistant=assistant,
        question=followup_question,
        context=list_project_context(db, project.id),
        outcome=outcome,
        execution=execution,
        artifacts=artifacts,
        degraded=extraction_degraded or interpret_degraded,
        note=_join_notes(note, interpret_note),
    )


def _fill_missing_inputs_with_llm(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    files: list[dict[str, Any]],
    roots: list[str],
    provider: LLMProvider | None,
    user_message: str | None,
    notes: list[str],
) -> None:
    """Use the LLM to semantically map discovered files to still-missing inputs."""
    if provider is None or isinstance(provider, DisabledProvider) or not files:
        return
    trusted, _ = _trusted_artifact_map(db, project.id)
    ctx_map = get_context_map(db, task.id)
    missing_keys: list[str] = []
    for key, spec in contract.inputs.items():
        if not spec.required:
            continue
        row = ctx_map.get(key)
        value = (row.value_json or {}).get("value") if row is not None else None
        present = (
            row is not None
            and isinstance(value, str)
            and path_matches_input_spec(spec, value)
            and (path_is_allowed(value, roots) or value in trusted)
        )
        if not present:
            missing_keys.append(key)
    if not missing_keys:
        return
    matched, note = match_inputs_with_llm(
        contract,
        files,
        provider,
        user_message=user_message,
        only_keys=missing_keys,
    )
    required = set(required_keys(contract))
    for key, path in matched.items():
        found = find_mentioned_file(files, path)
        evidence = found["rel_path"] if found else path
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=path,
            status="user_confirmed",
            source="llm_discovery",
            evidence=f"LLM matched discovered file: {evidence}",
            is_required=key in required,
        )
        notes.append(f"LLM matched input {key}: {evidence}")
    if note:
        notes.append(note)


def _resume_task_after_data_root(
    db: Session,
    *,
    project: Project,
    pending: dict[str, Any],
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    path_prefix: str,
    note: str | None,
    provider: LLMProvider | None = None,
    settings: Settings | None = None,
) -> ProjectChatResult:
    """Continue a pending task once the user confirms the data directory."""
    task = db.get(Task, pending["task_id"])
    if task is None:
        clear_pending_proposal(db, project.id)
        question = "待确认的任务不存在，请重新描述你的分析需求。"
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="text",
            content=question,
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="idle",
            intent="run_analysis",
            action="message",
            skill=None,
            task_id=None,
            assistant=assistant,
            question=question,
            context=list_project_context(db, project.id),
        )
    if pending.get("workflow") or pending.get("skill") == _WORKFLOW_SKILL_MARKER:
        request_text = get_project_value(
            db, project.id, f"workflow_request:{task.id}"
        ) or (task.title or "")
        return _continue_workflow_planning(
            db,
            project=project,
            task=task,
            registry=registry,
            files=files,
            roots=roots,
            settings=settings or getattr(project, "_bioa_settings", None),
            provider=provider,
            request_text=request_text,
            notes=[note] if note else [],
        )
    contract = registry.get(pending["skill"])
    task.state = "understanding"
    task.analysis_type = contract.name
    required = set(required_keys(contract))
    notes: list[str] = [note] if note else []
    ctx_map = get_context_map(db, task.id)

    # Fill missing or stale required inputs by re-running deterministic
    # discovery against the newly confirmed data directory.
    for key in contract.inputs:
        row = ctx_map.get(key)
        value = (row.value_json or {}).get("value") if row is not None else None
        valid = (
            row is not None
            and row.status in ("file_verified", "user_confirmed")
            and isinstance(value, str)
            and path_matches_input_spec(contract.inputs[key], value)
            and path_is_allowed(value, roots)
        )
        if valid:
            continue
        matched = match_inputs_from_files(contract, files, key=key)
        if key not in matched:
            continue
        found = find_mentioned_file(files, matched[key])
        ctx_map[key] = upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=matched[key],
            status="user_confirmed",
            source="discovery",
            evidence=found["rel_path"] if found else matched[key],
            is_required=key in required,
        )
        notes.append(
            f"auto-discovered input {key}: "
            f"{(found['rel_path'] if found else matched[key])}"
        )

    # Inherit known parameters from durable project memory.
    memory_ctx = {row.field_key: row for row in list_project_context(db, project.id)}
    for key, spec in contract.params.items():
        if key in ctx_map:
            continue
        mem_row = memory_ctx.get(f"param:{key}")
        if mem_row is None:
            continue
        value = (mem_row.value_json or {}).get("value")
        if value is None or not _param_ok(spec, value):
            continue
        upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=value,
            status="user_confirmed",
            source="project_context",
            evidence="inherited from project context",
            is_required=key in required,
        )

    _fill_missing_inputs_with_llm(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        roots=roots,
        provider=provider,
        user_message=None,
        notes=notes,
    )
    if settings is not None:
        _derive_group_from_series_matrix(
            db,
            project=project,
            task=task,
            contract=contract,
            files=files,
            user_content=None,
            settings=settings,
            notes=notes,
        )

    trusted, _ = _trusted_artifact_map(db, project.id)
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=notes,
    )
    ctx_map = get_context_map(db, task.id)
    result_settings = settings
    if result_settings is None:
        try:
            from bioa.core.config import get_settings

            result_settings = get_settings()
        except Exception:  # pragma: no cover - defensive
            result_settings = None
    if result_settings is not None:
        readiness, proposal, adaptation_blocked = _proposal_from_context(
            db,
            project=project,
            task=task,
            contract=contract,
            ctx_map=ctx_map,
            roots=roots,
            trusted=trusted,
            settings=result_settings,
            notes=notes,
            provider=provider,
        )
    else:
        readiness = compute_readiness(contract, ctx_map, roots, trusted_paths=trusted)
        proposal = build_proposal(contract, readiness) if readiness.ready else None
        if proposal is not None:
            risk_warnings = _proposal_risk_warnings(contract, proposal)
            if risk_warnings:
                proposal["warnings"] = risk_warnings
        adaptation_blocked = None
    note_text = _join_notes(*notes)

    if adaptation_blocked:
        task.state = "interview"
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=contract.name,
            status="user_confirmed", source="agent",
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=path_prefix + adaptation_blocked,
            payload={"missing_fields": [], "adaptation_blocked": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_analysis",
            action="message",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=[],
            question=path_prefix + adaptation_blocked,
            context=list_project_context(db, project.id),
            note=note_text,
        )

    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        _plan_rec = _persist_proposal_plan(
            db, project=project, task=task, contract=contract, proposal=proposal
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="approval_request",
            content=path_prefix + _proposal_text(proposal, contract.description),
            payload={
                "proposal": proposal,
                **(
                    {"plan_id": _plan_rec["plan_id"], "plan_hash": _plan_rec["plan_hash"]}
                    if _plan_rec else {}
                ),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_analysis",
            action="message",
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            proposal=proposal,
            context=list_project_context(db, project.id),
            note=note_text,
        )

    task.state = "interview"
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_task_id",
        value=task.id,
        status="user_confirmed",
        source="agent",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_skill",
        value=contract.name,
        status="user_confirmed",
        source="agent",
    )

    question = path_prefix + (
        _geo_group_field_question(files, contract, readiness)
        or next_question(contract, readiness)
    )
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="question",
        content=question,
        payload={"missing_fields": readiness.missing},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent="run_analysis",
        action="message",
        skill=contract.name,
        task_id=task.id,
        assistant=assistant,
        missing_fields=readiness.missing,
        question=question,
        context=list_project_context(db, project.id),
        note=note_text,
    )


_FILE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])("
    r"/(?:[^\s,;'\"()，。、；：！？\u4e00-\u9fff]+)"
    r"|[A-Za-z0-9_][A-Za-z0-9_./-]*\."
    r"(?:csv|tsv|txt|gmt|json|md|xlsx|rds|h5ad)"
    r"(?!\.gz)(?:\.gz)?"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _handle_report_request(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any] | None,
    content: str | None,
    settings: Settings,
    llm: LLMProvider | None,
) -> ProjectChatResult:
    """Generate a professional NSFChelp-style HTML report from saved results."""
    emit_progress("report", "生成专业分析报告", detail="汇总已有分析结果与图表")
    from datetime import datetime, timezone

    from bioa.presentation.professional_report import (
        SKILL_LABELS,
        ProfessionalReportBuilder,
        collect_project_results,
    )
    from bioa.execution.workspace import sha256_file

    results = collect_project_results(db, project, settings)
    provider = None if llm is None or isinstance(llm, DisabledProvider) else llm
    builder = ProfessionalReportBuilder(provider=provider)
    artifact = builder.build_for_project(db, project, settings)

    output_root = resolve_output_root(db, project, settings, create=True)
    if output_root is not None:
        reports_dir = output_root / "reports"
    else:
        reports_dir = Path(settings.data_dir) / "workspaces" / project.id / "outputs" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    target = reports_dir / f"analysis_report_{stamp}.html"
    artifact.save(target)
    # Also keep a stable "latest" copy for convenience.
    latest = reports_dir / "analysis_report.html"
    try:
        latest.write_text(artifact.content, encoding="utf-8")
    except OSError:
        latest = target

    task = Task(
        project_id=project.id,
        title=(content or "生成分析报告")[:80],
        analysis_type="report_generation",
        state="completed",
    )
    db.add(task)
    db.flush()
    sha = sha256_file(target)
    report_artifact = Artifact(
        task_id=task.id,
        kind="report",
        path=str(target),
        sha256=sha,
        size_bytes=target.stat().st_size,
        meta_json={
            "artifact": "analysis_report",
            "skill": "report_generation",
            "format": "html",
            "title": artifact.title,
            "included_skills": [r.skill for r in results],
            "n_results": len(results),
            "analysis_rerun": False,
        },
    )
    db.add(report_artifact)
    db.flush()
    artifact_payload = {
        "artifact": "analysis_report",
        "kind": "report",
        "path": str(target),
        "size_bytes": target.stat().st_size,
        "sha256": sha,
    }
    upsert_project_field(
        db,
        project_id=project.id,
        key="latest_report",
        value={
            "path": str(target),
            "latest_path": str(latest),
            "title": artifact.title,
            "format": "html",
            "included_skills": [r.skill for r in results],
            "n_results": len(results),
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        status="file_verified",
        source="report",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="latest_artifact:analysis_report",
        value={
            "artifact_id": report_artifact.id,
            "artifact": "analysis_report",
            "kind": "report",
            "path": str(target),
            "sha256": sha,
            "task_id": task.id,
            "skill": "report_generation",
        },
        status="file_verified",
        source="report",
    )

    included = "、".join(
        SKILL_LABELS.get(r.skill, r.skill) for r in results
    ) or "暂无已完成分析"
    n_figures = len(artifact.figures)
    if results:
        reply = (
            "已生成专业 HTML 分析结果报告（NSFChelp 风格）。\n"
            f"- 报告文件：`{target}`\n"
            f"- 最新副本：`{latest}`\n"
            f"- 纳入分析（{len(results)} 项）：{included}\n"
            f"- 嵌入图表：{n_figures} 幅\n"
            "- 报告包含：报告摘要、一般性描述、结果图表与关键数据预览、结论性描述、"
            "专家性解读、局限性与后续建议、可复现性信息。\n"
            "请在浏览器中打开 HTML 文件查看完整报告；如需调整图表，可继续用自然语言修改样式后重新生成报告。"
        )
    else:
        reply = (
            "当前项目还没有已完成的分析结果，无法生成分析报告。请先运行至少一个分析技能"
            "（例如数据探索、差异表达分析或富集分析），然后再生成报告。\n"
            f"已生成空白模板报告：`{target}`"
        )
    payload = {
        "intent": "generate_report",
        "skill": "report_generation",
        "report_path": str(target),
        "latest_report_path": str(latest),
        "title": artifact.title,
        "artifacts": [artifact_payload],
        "included_skills": [r.skill for r in results],
        "n_results": len(results),
        "n_figures": n_figures,
        "analysis_rerun": False,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="result" if results else "question",
        content=reply,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state="completed",
        intent="generate_report",
        action="message",
        skill="report_generation",
        task_id=task.id,
        assistant=assistant,
        question=None if results else reply,
        context=list_project_context(db, project.id),
        execution=None,
        artifacts=[artifact_payload],
        degraded=provider is None,
        note="professional HTML report generated",
    )


def _handle_r_runtime_request(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any] | None,
    content: str | None,
    settings: Settings | None = None,
) -> ProjectChatResult:
    script = rscript_path()
    runtime_profile: str | None = None
    if not script and settings is not None:
        hit = EnvManager(settings).existing_profile_rscript()
        if hit:
            script, runtime_profile = hit
    if script:
        from bioa.execution.r_runtime import detect_r_version

        version = detect_r_version(script) or "R"
        profile_note = f"，profile={runtime_profile}" if runtime_profile else ""
        reply = (
            f"当前环境已安装 R 运行时：{script}（{version}{profile_note}）。\n"
            "如需安装分析所需的 R 包，可以说“帮我安装 R 包 xxx”，"
            "或运行 `BioA --install-r-packages`。"
        )
        payload = {"intent": "r_runtime_help", "r_available": True}
        note = "R runtime already available"
    else:
        reply = reason_r_missing_message()
        payload = {"intent": "r_runtime_help", "r_available": False}
        note = "R runtime missing; returned installation guidance"
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=pending["task_id"] if pending else None,
        role="agent",
        message_type="text",
        content=reply,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=pending["state"] if pending else "idle",
        intent="r_runtime_help",
        action="message",
        skill=pending["skill"] if pending else None,
        task_id=pending["task_id"] if pending else None,
        assistant=assistant,
        context=list_project_context(db, project.id),
        degraded=False,
        note=note,
    )


def _handle_r_package_install(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any] | None,
    packages: list[str],
    note: str | None = None,
) -> ProjectChatResult:
    """Install requested R packages and persist the conversation outcome."""
    requested = [str(p).strip() for p in packages if str(p).strip()]
    if not requested:
        question = (
            "请告诉我要安装哪些 R 包（例如：安装 R 包 pROC，"
            "或一次安装多个：安装 pROC 和 ggplot2）。"
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"intent": "install_r_package", "missing_fields": ["packages"]},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=pending["state"] if pending else "idle",
            intent="install_r_package",
            action="message",
            skill=None,
            task_id=None,
            assistant=assistant,
            missing_fields=["packages"],
            question=question,
            context=list_project_context(db, project.id),
            degraded=False,
            note=_join_notes(note, "no R package names provided"),
        )

    try:
        report: PackageInstallReport = install_r_packages(requested)
    except Exception as exc:  # keep the conversation alive on installer errors
        logger.exception("R package installation failed unexpectedly")
        report = PackageInstallReport(
            requested=requested,
            failed=list(requested),
            reasons={name: f"安装过程异常：{exc}" for name in requested},
            error=f"安装过程异常：{exc}",
        )
    text = format_install_report(report)
    payload = {
        "intent": "install_r_package",
        "packages": requested,
        "installed": report.installed,
        "already_present": report.already_present,
        "failed": report.failed,
        "versions": report.versions,
        "reasons": report.reasons,
        "conflict": report.conflict,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        role="agent",
        message_type="text" if report.ok else "error",
        content=text,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=pending["state"] if pending else "idle",
        intent="install_r_package",
        action="message",
        skill=None,
        task_id=None,
        assistant=assistant,
        context=list_project_context(db, project.id),
        degraded=False,
        note=_join_notes(
            note,
            f"R package install ok={report.ok}: "
            f"installed={report.installed}, already={report.already_present}, "
            f"failed={report.failed}",
        ),
    )


def _handle_terminal_image_view(
    db: Session,
    project: Project,
    *,
    pending: dict[str, Any] | None,
    content: str | None,
    settings: Settings,
    roots: list[str],
) -> ProjectChatResult:
    """Reply with a terminal-renderable image descriptor for an existing figure."""
    emit_progress("result", "准备终端图片", detail="查找最近的分析图片")
    output_root: Path | None = None
    try:
        output_root = resolve_output_root(db, project, settings, create=False)
    except Exception:
        output_root = None
    extra_dirs: list[Path] = [output_root] if output_root is not None else []
    path, error = resolve_project_image(
        content or "",
        db=db,
        project=project,
        roots=roots,
        extra_directories=extra_dirs,
    )
    if path is None:
        answer = error or (
            "当前项目中还没有找到可显示的图片。"
            "请先完成绘图分析，或在消息中给出图片路径（例如：在终端查看 top_genes.png）。"
        )
        payload: dict[str, Any] = {"intent": "display_image"}
        message_type = "text"
        note = error or "no project image found"
    else:
        descriptor = image_descriptor(path)
        answer = (
            f"已在终端显示图片：{descriptor['name']}。\n"
            f"- 路径：{descriptor['path']}\n"
            f"- 对话内预览：真彩色半块渲染（固定显示区域 {descriptor['width']}×{descriptor['max_height']} 字符）\n"
            "- 全屏查看：支持 Kitty / iTerm2 / Sixel 的终端会直接全屏显示原始图片（不做转换）；"
            "其他终端在 TUI 内打开全屏半块/ASCII 预览。\n"
            "- 可随时点击图片或输入 `/view` 重新打开；`/view ascii` 可切换字符预览，"
            "也可用 `BIOA_IMAGE_PROTOCOL=kitty|iterm2|sixel|halfblock` 强制指定协议。"
        )
        payload = {"intent": "display_image", "image": descriptor}
        message_type = "result"
        note = f"terminal image view: {descriptor['path']}"
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=pending["task_id"] if pending else None,
        role="agent",
        message_type=message_type,
        content=answer,
        payload=payload,
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=pending["state"] if pending else "idle",
        intent="display_image",
        action="message",
        skill=pending["skill"] if pending else None,
        task_id=pending["task_id"] if pending else None,
        assistant=assistant,
        context=list_project_context(db, project.id),
        degraded=False,
        note=note,
    )


def _find_inspection_target(
    content: str | None,
    files: list[dict[str, Any]],
    roots: list[str],
) -> Path | None:
    text = content or ""
    lower = text.lower()
    # 1) explicit path or filename token in the message
    for match in _FILE_REF_RE.finditer(text):
        token = match.group(1).strip().rstrip(".,;:)]}>，。；：！？）】").strip("'\"")
        if not token:
            continue
        if token.startswith("/"):
            candidate = Path(token)
            if candidate.is_file() and path_is_allowed(candidate, roots):
                return candidate.resolve()
        else:
            found = find_mentioned_file(files, token)
            if found is not None:
                candidate = Path(found["path"])
                if candidate.is_file() and path_is_allowed(candidate, roots):
                    return candidate.resolve()
    # 2) discovered filename mentioned bare anywhere in the message
    for item in sorted(files, key=lambda f: -len(f["name"])):
        if item["name"].lower() in lower:
            candidate = Path(item["path"])
            if candidate.is_file() and path_is_allowed(candidate, roots):
                return candidate.resolve()
    return None


def _handle_question(
    db: Session,
    project: Project,
    *,
    extraction: ProjectExtraction,
    content: str | None,
    memory: dict[str, Any],
    pending: dict[str, Any] | None,
) -> ProjectChatResult:
    answer = extraction.answer
    note = extraction.note
    degraded = extraction.degraded
    if not answer:
        answer = deterministic_answer(content, memory, project_name=project.name)
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=pending["task_id"] if pending else None,
        role="agent",
        message_type="text",
        content=answer,
        payload={
            "intent": "question",
            "skill": extraction.skill,
            "llm": not degraded,
        },
    )
    db.commit()
    state = pending["state"] if pending else "idle"
    return ProjectChatResult(
        project_id=project.id,
        state=state,
        intent="question",
        action="message",
        skill=extraction.skill,
        task_id=pending["task_id"] if pending else memory.get("last_task_id"),
        assistant=assistant,
        context=list_project_context(db, project.id),
        degraded=degraded,
        note=note,
    )


def _data_interview_state(
    db: Session, project_id: str, pending: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not pending:
        return None
    state = get_project_value(db, project_id, f"data_interview:{pending['task_id']}")
    if isinstance(state, dict) and state.get("question_id"):
        return state
    return None


def _apply_data_interview_answer(
    db: Session,
    *,
    project: Project,
    state: dict[str, Any],
    contract: SkillContract,
    content: str,
) -> tuple[bool, str | None, list[str]]:
    """Record a user's answer to a DataInterviewer question into task context.

    Returns ``(ok, retry_message, notes)``.
    """
    task_id = str(state.get("task_id"))
    field = str(state.get("field") or state.get("question_id") or "")
    qid = str(state.get("question_id") or field)
    required = set(required_keys(contract))
    notes: list[str] = []
    if qid == "expression_scale" or field == "expression_scale":
        scale = parse_scale_answer(content)
        if scale is None:
            return (
                False,
                "未能识别表达量尺度。请回复 counts / tpm / fpkm / logcpm / other（或“原始 counts”“TPM”等）。",
                notes,
            )
        upsert_field(
            db,
            task_id=task_id,
            key="expression_type",
            value=scale,
            status="user_confirmed",
            source="data_interview",
            evidence=f"user clarification: {content}",
            is_required="expression_type" in required,
        )
        notes.append(f"data interview confirmed expression_type={scale}")
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        return True, None, notes

    if qid == "experimental_design" or field == "experimental_design":
        design = DataInterviewer._parse_design(content)  # noqa: SLF001 - deterministic parser
        if not design.get("parsed") or not design.get("groups"):
            return (
                False,
                "请说明样本分组，例如：treated: S1,S2; control: S3,S4。",
                notes,
            )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"data_design:{task_id}",
            value=design,
            status="user_confirmed",
            source="data_interview",
            evidence=f"user clarification: {content}",
        )
        notes.append("data interview confirmed experimental_design")
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        return True, None, notes

    if qid == "method_compatibility" or field == "method_compatibility":
        action = parse_method_compat_answer(content)
        if action is None:
            return (
                False,
                "请选择：改用 limma（推荐）/ 仍按原方法执行并标注探索性 / 修改表达尺度。",
                notes,
            )
        if action == "switch_to_limma":
            upsert_field(
                db,
                task_id=task_id,
                key="method",
                value="limma",
                status="user_confirmed",
                source="data_interview",
                evidence="user chose limma after scale/method compatibility check",
                is_required="method" in required,
            )
            compat_value = "switched_to_limma"
            notes.append("data interview switched method to limma")
        elif action == "continue_exploratory":
            if "inference_type" in contract.params:
                upsert_field(
                    db,
                    task_id=task_id,
                    key="inference_type",
                    value="exploratory",
                    status="user_confirmed",
                    source="data_interview",
                    evidence="user kept count-based method on non-count input; marked exploratory",
                    is_required="inference_type" in required,
                )
            compat_value = "exploratory_confirmed"
            notes.append("data interview kept method as exploratory")
        else:  # change_scale
            upsert_field(
                db,
                task_id=task_id,
                key="expression_type",
                value=None,
                status="missing",
                source="data_interview",
                evidence="user requested to change expression scale",
                is_required="expression_type" in required,
            )
            delete_project_field(db, project.id, f"data_compat:{task_id}")
            notes.append("data interview requested expression scale correction")
            delete_project_field(db, project.id, f"data_interview:{task_id}")
            return True, None, notes
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"data_compat:{task_id}",
            value=compat_value,
            status="user_confirmed",
            source="data_interview",
        )
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        return True, None, notes

    delete_project_field(db, project.id, f"data_interview:{task_id}")
    return True, None, notes


def _resume_task_after_column_clarification(
    db: Session,
    *,
    project: Project,
    pending: dict[str, Any],
    registry: SkillRegistry,
    roots: list[str],
    settings: Settings,
    llm: LLMProvider | None,
    content: str,
) -> ProjectChatResult:
    """Apply the user's column-mapping clarification and re-plan the task."""
    task = db.get(Task, pending["task_id"])
    if task is None:
        delete_project_field(
            db, project.id, _column_clarification_key(str(pending["task_id"]))
        )
        clear_pending_proposal(db, project.id)
        question = "待确认的任务不存在，请重新描述你的分析需求。"
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="text",
            content=question,
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="idle", intent="modify_analysis",
            action="message", skill=None, task_id=None, assistant=assistant,
            question=question, context=list_project_context(db, project.id),
        )
    contract = registry.get(pending["skill"])
    task.state = "understanding"
    task.analysis_type = contract.name
    trusted, _ = _trusted_artifact_map(db, project.id)
    provider = None if llm is None or isinstance(llm, DisabledProvider) else llm
    notes: list[str] = ["column mapping clarification reply"]
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, blocked_question = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=contract,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=notes,
        provider=provider,
    )
    note = _join_notes(*notes)
    if blocked_question:
        task.state = "interview"
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=contract.name,
            status="user_confirmed", source="agent",
        )
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="question", content=blocked_question,
            payload={"missing_fields": [], "adaptation_blocked": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="modify_analysis",
            action="message", skill=contract.name, task_id=task.id,
            assistant=assistant, missing_fields=[], question=blocked_question,
            context=list_project_context(db, project.id), note=note,
        )
    delete_project_field(
        db, project.id, _column_clarification_key(task.id)
    )
    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=contract.name,
            status="user_confirmed", source="agent",
        )
        _plan_rec = _persist_proposal_plan(
            db, project=project, task=task, contract=contract, proposal=proposal
        )
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="approval_request",
            content=_proposal_text(proposal, contract.description),
            payload={
                "proposal": proposal,
                **(
                    {"plan_id": _plan_rec["plan_id"], "plan_hash": _plan_rec["plan_hash"]}
                    if _plan_rec else {}
                ),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="modify_analysis",
            action="message", skill=contract.name, task_id=task.id,
            assistant=assistant, proposal=proposal,
            context=list_project_context(db, project.id), note=note,
        )
    task.state = "interview"
    question = next_question(contract, readiness)
    assistant = add_project_message(
        db, project_id=project.id, task_id=task.id, role="agent",
        message_type="question", content=question,
        payload={"missing_fields": list(readiness.missing)},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id, state=task.state, intent="modify_analysis",
        action="message", skill=contract.name, task_id=task.id,
        assistant=assistant, missing_fields=list(readiness.missing),
        question=question, context=list_project_context(db, project.id), note=note,
    )


def _resume_task_after_data_interview(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    notes: list[str] | None = None,
) -> ProjectChatResult:
    """Recompute readiness/proposal for a single-skill task after data clarification."""
    task.state = "understanding"
    task.analysis_type = contract.name
    turn_notes: list[str] = list(notes or [])
    trusted, _ = _trusted_artifact_map(db, project.id)
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=turn_notes,
    )
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, blocked_question = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=contract,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=turn_notes,
        provider=provider,
    )
    note = _join_notes(*turn_notes)
    if blocked_question:
        task.state = "interview"
        upsert_project_field(db, project_id=project.id, key="pending_task_id", value=task.id,
                             status="user_confirmed", source="agent")
        upsert_project_field(db, project_id=project.id, key="pending_skill", value=contract.name,
                             status="user_confirmed", source="agent")
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="question", content=blocked_question,
            payload={"missing_fields": [], "adaptation_blocked": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="clarify_dataset",
            action="message", skill=contract.name, task_id=task.id,
            assistant=assistant, missing_fields=[], question=blocked_question,
            context=list_project_context(db, project.id), note=note,
        )
    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        upsert_project_field(db, project_id=project.id, key="pending_task_id", value=task.id,
                             status="user_confirmed", source="agent")
        upsert_project_field(db, project_id=project.id, key="pending_skill", value=contract.name,
                             status="user_confirmed", source="agent")
        _plan_rec = _persist_proposal_plan(
            db, project=project, task=task, contract=contract, proposal=proposal
        )
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="approval_request",
            content=_proposal_text(proposal, contract.description),
            payload={
                "proposal": proposal,
                **(
                    {"plan_id": _plan_rec["plan_id"], "plan_hash": _plan_rec["plan_hash"]}
                    if _plan_rec else {}
                ),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="modify_analysis",
            action="message", skill=contract.name, task_id=task.id,
            assistant=assistant, proposal=proposal,
            context=list_project_context(db, project.id), note=note,
        )
    task.state = "interview"
    upsert_project_field(db, project_id=project.id, key="pending_task_id", value=task.id,
                         status="user_confirmed", source="agent")
    upsert_project_field(db, project_id=project.id, key="pending_skill", value=contract.name,
                         status="user_confirmed", source="agent")
    question = next_question(contract, readiness)
    assistant = add_project_message(
        db, project_id=project.id, task_id=task.id, role="agent",
        message_type="question", content=question,
        payload={"missing_fields": readiness.missing},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id, state=task.state, intent="modify_analysis",
        action="message", skill=contract.name, task_id=task.id,
        assistant=assistant, missing_fields=list(readiness.missing),
        question=question, context=list_project_context(db, project.id), note=note,
    )


def _with_missing_group_hint(
    contract: SkillContract, readiness: Any, question: str | None
) -> str | None:
    try:
        missing = set(getattr(readiness, "missing_inputs", None) or [])
        for key, spec in contract.inputs.items():
            if key not in missing:
                continue
            if resolve_profile(spec) != "sample_group_table":
                continue
            hint = (
                "请提供 sample/group 分组表文件路径，或直接回复样本分组映射"
                "（例如：treated: S4,S5,S6; control: S1,S2,S3）；系统不会自动推断分组。"
            )
            text = question or ""
            return text + ("\n" if text else "") + hint
    except Exception:
        pass
    return question


def _pending_group_input_key(contract: SkillContract) -> str | None:
    for key, spec in contract.inputs.items():
        try:
            if resolve_profile(spec) == "sample_group_table":
                return key
        except Exception:
            continue
    if "group" in contract.inputs:
        return "group"
    return None


def _materialize_group_mapping_file(
    *,
    project: Project,
    settings: Settings,
    task_id: str,
    groups: dict[str, list[str]],
) -> Path:
    target_dir = _project_inline_inputs_dir(project, settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"group_mapping_{task_id}_{uuid.uuid4().hex[:12]}.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sample", "group"])
        for group_name, members in groups.items():
            for sample in members:
                writer.writerow([sample, group_name])
    return path


def _copy_group_attachment_file(
    *,
    project: Project,
    settings: Settings,
    task_id: str,
    source: Path,
) -> Path:
    """Copy a validated attached group table preserving all metadata columns."""
    target_dir = _project_inline_inputs_dir(project, settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / (
        f"group_input_{task_id}_{uuid.uuid4().hex[:12]}{source.suffix or '.csv'}"
    )
    path.write_bytes(source.read_bytes())
    return path


def _validate_group_assignment(
    groups: dict[str, list[str]], sample_order: list[str]
) -> tuple[dict[str, list[str]] | None, str | None]:
    """Validate a supplied group assignment strictly against counts samples."""
    if not isinstance(groups, dict) or not groups:
        return None, "未能解析出有效的样本分组映射。"
    cleaned_groups: dict[str, list[str]] = {}
    seen: dict[str, str] = {}
    duplicates: list[str] = []
    for raw_name, raw_members in groups.items():
        name = str(raw_name).strip()
        if not name:
            return None, "分组名不能为空，请使用明确的分组名称。"
        members = [
            str(sample).strip()
            for sample in (raw_members or [])
            if str(sample).strip()
        ]
        if not members:
            return None, f"分组 {name!r} 没有样本；每个分组都必须包含样本。"
        for sample in members:
            if sample in seen:
                duplicates.append(sample)
            else:
                seen[sample] = name
        cleaned_groups[name] = members
    if duplicates:
        dup_txt = "、".join(dict.fromkeys(duplicates))
        return (
            None,
            f"分组映射中样本重复出现：{dup_txt}；每个样本只能属于一个分组。",
        )
    if len(cleaned_groups) < 2:
        return None, "分组映射至少需要两个分组才能进行组间比较。"
    if not sample_order:
        return None, "无法读取 counts 样本列，无法验证分组映射；请检查 counts 文件后重试。"
    valid = set(sample_order)
    unknown = [sample for sample in seen if sample not in valid]
    if unknown:
        return (
            None,
            "分组映射包含不在 counts 中的样本：" + "、".join(unknown) + "。",
        )
    missing = [sample for sample in sample_order if sample not in seen]
    if missing:
        return (
            None,
            "分组映射未覆盖全部 counts 样本，缺少：" + "、".join(missing) + "。",
        )
    ordered_samples: dict[str, list[str]] = {}
    for sample in sample_order:
        ordered_samples.setdefault(seen[sample], []).append(sample)
    final: dict[str, list[str]] = {}
    for name in cleaned_groups:
        if name in ordered_samples:
            final[name] = ordered_samples[name]
    return final, None


def _group_supply_retry_result(
    db: Session,
    *,
    project: Project,
    task: Task,
    contract: SkillContract,
    group_key: str,
    readiness: Any,
    detail: str,
) -> ProjectChatResult:
    question = _with_missing_group_hint(contract, readiness, detail)
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="question",
        content=question,
        payload={
            "missing_fields": [group_key],
            "group_mapping_validation": True,
        },
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state="interview",
        intent="clarify_dataset",
        action="message",
        skill=contract.name,
        task_id=task.id,
        assistant=assistant,
        question=question,
        missing_fields=[group_key],
        context=list_project_context(db, project.id),
        note="group mapping validation failed; re-asked",
    )


def _try_handle_pending_group_supply(
    db: Session,
    *,
    project: Project,
    pending: dict[str, Any] | None,
    content: str | None,
    attachments: dict[str, str],
    registry: SkillRegistry,
    roots: list[str],
    settings: Settings,
    llm: LLMProvider | None,
) -> ProjectChatResult | None:
    """Accept a validated group mapping answer or attachment for a pending task."""
    if pending is None or pending.get("workflow"):
        return None
    skill = pending.get("skill")
    if not isinstance(skill, str) or skill not in registry:
        return None
    task = db.get(Task, pending["task_id"])
    if task is None or task.state in _TERMINAL_STATES:
        return None
    contract = registry.get(skill)
    group_key = _pending_group_input_key(contract)
    if group_key is None:
        return None
    group_spec = contract.inputs.get(group_key)
    if group_spec is None:
        return None
    try:
        if resolve_profile(group_spec) != "sample_group_table":
            return None
    except Exception:
        return None
    trusted, _ = _trusted_artifact_map(db, project.id)
    ctx_map = get_context_map(db, task.id)
    readiness = compute_readiness(contract, ctx_map, roots, trusted_paths=trusted)
    if group_key not in (getattr(readiness, "missing_inputs", None) or []):
        return None

    counts_key = None
    for key, spec in contract.inputs.items():
        try:
            if resolve_profile(spec) == "counts_matrix":
                counts_key = key
                break
        except Exception:
            continue
    counts_path = readiness.inputs.get(counts_key) if counts_key else None
    sample_order = _counts_sample_columns(counts_path) if counts_path else []

    supplied_path: str | None = None
    evidence = ""
    if attachments and group_key in attachments:
        try:
            att_paths = ensure_allowed_files(
                {group_key: str(attachments[group_key])}, roots
            )
        except PathNotAllowedError:
            raise
        source = Path(att_paths[group_key]).resolve()
        parsed = parse_group_table(source)
        raw_groups = parsed.get("groups") if isinstance(parsed, dict) else None
        if not isinstance(raw_groups, dict) or not raw_groups:
            return _group_supply_retry_result(
                db,
                project=project,
                task=task,
                contract=contract,
                group_key=group_key,
                readiness=readiness,
                detail=(
                    f"附件分组表 {source.name} 无法解析为可用的 sample/group 表格，"
                    "请检查文件内容后重新提供分组表或分组映射。"
                ),
            )
        parsed_groups = {
            str(name): [str(sample) for sample in (members or [])]
            for name, members in raw_groups.items()
        }
        validated, error = _validate_group_assignment(parsed_groups, sample_order)
        if error or validated is None:
            return _group_supply_retry_result(
                db,
                project=project,
                task=task,
                contract=contract,
                group_key=group_key,
                readiness=readiness,
                detail=f"附件分组表 {source.name} 校验失败：{error}",
            )
        path = _copy_group_attachment_file(
            project=project,
            settings=settings,
            task_id=task.id,
            source=source,
        )
        supplied_path = str(path.resolve())
        design_columns = [
            f"{key}={parsed.get(key)}"
            for key in (
                "batch_column",
                "pairing_column",
                "technical_replicate_column",
                "biological_unit_column",
                "timepoint_column",
            )
            if isinstance(parsed, dict) and parsed.get(key)
        ]
        design_txt = (
            f"; preserved design columns: {', '.join(design_columns)}"
            if design_columns
            else ""
        )
        evidence = (
            f"user attached group file {source.name} "
            f"(validated against counts: {len(validated)} groups, "
            f"{len(sample_order)} samples{design_txt})"
        )
    elif content and not attachments:
        design = DataInterviewer._parse_design(content)
        raw_groups = design.get("groups") if isinstance(design, dict) else None
        if not design.get("parsed") or not isinstance(raw_groups, dict):
            return None
        if not raw_groups:
            return _group_supply_retry_result(
                db,
                project=project,
                task=task,
                contract=contract,
                group_key=group_key,
                readiness=readiness,
                detail="未能从回复中解析出样本分组映射，请按“分组: 样本1,样本2; 分组2: 样本3,样本4”格式重试。",
            )
        mapping = {
            str(name).strip(): [
                str(sample).strip()
                for sample in (members or [])
                if str(sample).strip()
            ]
            for name, members in raw_groups.items()
        }
        validated, error = _validate_group_assignment(mapping, sample_order)
        if error or validated is None:
            return _group_supply_retry_result(
                db,
                project=project,
                task=task,
                contract=contract,
                group_key=group_key,
                readiness=readiness,
                detail=f"分组映射校验失败：{error}",
            )
        path = _materialize_group_mapping_file(
            project=project,
            settings=settings,
            task_id=task.id,
            groups=validated,
        )
        supplied_path = str(path.resolve())
        evidence = (
            f"user group mapping in conversation "
            f"({len(validated)} groups, {len(sample_order)} samples)"
        )
    if supplied_path is None:
        return None
    upsert_field(
        db,
        task_id=task.id,
        key=group_key,
        value=supplied_path,
        status="user_confirmed",
        source="data_interview",
        evidence=evidence,
        is_required=group_key in set(required_keys(contract)),
    )
    notes = [evidence]
    provider = None if llm is None or isinstance(llm, DisabledProvider) else llm
    return _resume_task_after_data_interview(
        db,
        project=project,
        task=task,
        contract=contract,
        roots=roots,
        settings=settings,
        provider=provider,
        notes=notes,
    )


def _handle_data_interview_answer_turn(
    db: Session,
    *,
    project: Project,
    pending: dict[str, Any],
    state: dict[str, Any],
    content: str,
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    artifacts: list[dict[str, Any]],
    memory: dict[str, Any],
    memory_ctx: dict[str, Any],
    settings: Settings,
    provider: LLMProvider | None,
) -> ProjectChatResult:
    import bioa.agent.project_chat as _self  # late-bound for test monkeypatching

    task_id = str(state.get("task_id") or pending["task_id"])
    task = db.get(Task, task_id)
    if task is None:
        delete_project_field(db, project.id, f"data_interview:{task_id}")
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="text",
            content="待澄清的任务不存在，请重新描述你的分析需求。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="idle", intent="clarify_dataset", action="message",
            skill=None, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    is_workflow = bool(pending.get("workflow")) or str(task.analysis_type or "").startswith("workflow_")
    contract_name = "differential_expression" if is_workflow else pending["skill"]
    contract = registry.get(contract_name)
    ok, retry_message, notes = _apply_data_interview_answer(
        db, project=project, state=state, contract=contract, content=content
    )
    if not ok:
        question = _self.format_data_question_from_state(state)
        prompt = f"{question}\n\n{retry_message}" if retry_message else question
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="question", content=prompt,
            payload={"data_interview": True, "field": state.get("field")},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="interview", intent="clarify_dataset",
            action="message", skill=contract_name, task_id=task.id,
            assistant=assistant, question=prompt,
            context=list_project_context(db, project.id),
            note="data interview answer not understood; re-asked",
        )
    if is_workflow:
        request_text = get_project_value(db, project.id, f"workflow_request:{task.id}")
        if not isinstance(request_text, str) or not request_text.strip():
            request_text = content
        return _continue_workflow_planning(
            db,
            project=project,
            task=task,
            registry=registry,
            files=files,
            roots=roots,
            settings=settings,
            provider=provider,
            request_text=f"{request_text}\n{content}",
            notes=notes,
        )
    return _resume_task_after_data_interview(
        db,
        project=project,
        task=task,
        contract=contract,
        roots=roots,
        settings=settings,
        provider=provider,
        notes=notes,
    )


def format_data_question_from_state(state: dict[str, Any]) -> str:
    """Re-render a stored DataInterviewer question (used on unparsed answers)."""
    from bioa.data.interview import ClarificationQuestion

    question = ClarificationQuestion(
        id=str(state.get("question_id") or ""),
        field=str(state.get("field") or ""),
        question=str(state.get("question") or "请确认数据信息。"),
        options=list(state.get("options") or []),
        reason=state.get("reason"),
    )
    return format_data_question(question)


# ---------------------------------------------------------------------------
# Workflow integration (Phase 7 in conversational main flow)
# ---------------------------------------------------------------------------

_WORKFLOW_LABEL = "workflow_bulk_rnaseq"


def _is_workflow_request(content: str | None) -> bool:
    text = (content or "").strip().lower()
    if not text:
        return False
    if any(k in text for k in ("工作流", "workflow", "pipeline", "完整流程", "全流程", "标准流程", "一键分析")):
        return True
    if re.search(r"(完整|全|标准|一键).{0,20}流程", text):
        return True
    if "流程" in text and any(k in text for k in ("差异", "富集", "gsea", "bulk", "rna-seq", "rnaseq", "可视化")):
        return True
    return False


def _is_workflow_resume_request(content: str | None) -> bool:
    text = (content or "").strip().lower()
    if not text:
        return False
    return any(
        k in text
        for k in ("继续工作流", "重试工作流", "恢复工作流", "继续执行工作流", "resume workflow", "retry workflow")
    )


def _workflow_state_dir(settings: Settings, project_id: str) -> Path:
    return Path(settings.data_dir) / "workspaces" / project_id / "workflows"


def _find_workflow_gene_sets(
    files: list[dict[str, Any]], request_text: str | None
) -> str | None:
    candidates: list[dict[str, Any]] = []
    for entry in files or []:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or "")
        name = str(entry.get("name") or Path(path).name)
        role = str(entry.get("role") or "")
        if role == "gene_sets" or name.lower().endswith(".gmt") or path.lower().endswith(".gmt"):
            candidates.append(entry)
    if not candidates:
        return None
    text = request_text or ""
    for entry in candidates:
        name = str(entry.get("name") or Path(str(entry.get("path") or "")).name)
        rel = str(entry.get("rel_path") or "")
        if (name and name in text) or (rel and rel in text) or str(entry.get("path") or "") in text:
            return str(entry.get("path"))
    if len(candidates) == 1:
        return str(candidates[0].get("path"))
    return None


def _workflow_plan_options(
    db: Session,
    *,
    project: Project,
    files: list[dict[str, Any]],
    request_text: str | None,
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Collect explicit workflow step parameters/inputs to propagate."""
    meta = parse_request_metadata(request_text)
    directions = list(meta.get("requested_directions") or [])
    if not directions:
        directions = _requested_directions(db, project.id)
    params = dict(proposal.get("params") or {})
    defaults = dict(proposal.get("defaults") or {})
    eff = {**defaults, **params}
    contrasts: list[str] = []
    raw_contrasts = eff.get("contrasts")
    if isinstance(raw_contrasts, (list, tuple)):
        contrasts = [str(c).strip() for c in raw_contrasts if str(c).strip()]
    elif isinstance(raw_contrasts, str) and raw_contrasts.strip():
        contrasts = [raw_contrasts.strip()]
    if not contrasts and eff.get("contrast"):
        contrasts = [str(eff["contrast"]).strip()]
    design = proposal.get("design") if isinstance(proposal.get("design"), dict) else {}
    if not design:
        group_path = None
        for key in ("group", "metadata", "sample_metadata"):
            val = (proposal.get("inputs") or {}).get(key)
            if val and Path(str(val)).is_file():
                group_path = str(val)
                break
        if group_path:
            try:
                from bioa.agent.dataset_flow import parse_group_table

                parsed = parse_group_table(group_path) or {}
                design = {
                    "batch_column": parsed.get("batch_column"),
                    "pairing_column": parsed.get("pairing_column"),
                    "subject_column": parsed.get("pairing_column"),
                }
            except Exception:
                design = {}
    lowered = str(request_text or "").lower()
    batch_correction = any(
        k in lowered for k in (
            "批次校正", "去批次", "去除批次", "batch correction", "batch correction",
            "remove batch", "batch-correct", "correct batch", "批次效应",
        )
    )
    gene_sets = _find_workflow_gene_sets(files, request_text)
    return {
        "gene_sets": gene_sets,
        "directions": directions,
        "contrasts": contrasts,
        "design": design,
        "batch_column": design.get("batch_column"),
        "subject_column": design.get("pairing_column") or design.get("subject_column"),
        "batch_correction": batch_correction,
        "request_text": request_text or "",
    }


def _contrast_step_slug(contrast: str) -> str:
    cid = re.sub(r"[^A-Za-z0-9_.-]+", "_", contrast or "")
    return re.sub(r"^_+|_+$", "", cid) or "contrast"


def _build_workflow_plan(
    registry: SkillRegistry,
    primary_proposal: dict[str, Any],
    research_question: str,
    *,
    options: dict[str, Any] | None = None,
) -> WorkflowPlan | None:
    if "differential_expression" not in registry:
        return None
    options = dict(options or {})
    steps: list[dict[str, Any]] = []
    primary_inputs = dict(primary_proposal.get("inputs") or {})
    primary_params = dict(primary_proposal.get("params") or {})
    for key, value in (primary_proposal.get("defaults") or {}).items():
        primary_params.setdefault(key, value)

    de_contract = registry.get("differential_expression")
    design = options.get("design") if isinstance(options.get("design"), dict) else {}
    batch_column = options.get("batch_column") or design.get("batch_column")
    subject_column = options.get("subject_column") or design.get("pairing_column") or design.get("subject_column")
    if batch_column and "batch_column" in de_contract.params:
        primary_params.setdefault("batch_column", str(batch_column))
    if subject_column and "subject_column" in de_contract.params:
        primary_params.setdefault("subject_column", str(subject_column))
    contrasts = list(options.get("contrasts") or [])
    if contrasts and "contrast" in de_contract.params:
        primary_params.setdefault("contrast", contrasts[0])
    if len(contrasts) > 1 and "contrasts" in de_contract.params:
        primary_params.setdefault("contrasts", list(contrasts))

    explore_added = False
    if "explore_data" in registry:
        explore_contract = registry.get("explore_data")
        explore_inputs = {k: v for k, v in primary_inputs.items() if k in explore_contract.inputs}
        if all(
            not spec.required or key in explore_inputs
            for key, spec in explore_contract.inputs.items()
        ):
            steps.append({
                "step_id": "explore",
                "skill": "explore_data",
                "title": "Data exploration",
                "inputs": explore_inputs,
                "parameters": {},
            })
            explore_added = True

    batch_semantics = {
        "de_inputs": "raw_counts",
        "de_model": "batch_covariate" if batch_column else "standard_design",
        "batch_correction_scope": "exploratory_visualization_only",
        "corrected_logcpm_to_de": False,
    }
    if options.get("batch_correction") and "batch_correction" in registry:
        bc_contract = registry.get("batch_correction")
        bc_inputs: dict[str, str] = {}
        for key, spec in bc_contract.inputs.items():
            if key == "counts" and "counts" in primary_inputs:
                bc_inputs[key] = primary_inputs["counts"]
            elif key in ("metadata", "group") and "group" in primary_inputs:
                bc_inputs[key] = primary_inputs["group"]
        if all(
            not spec.required or key in bc_inputs
            for key, spec in bc_contract.inputs.items()
        ) and bc_inputs:
            bc_params: dict[str, Any] = {}
            if batch_column and "batch_field" in bc_contract.params:
                bc_params["batch_field"] = str(batch_column)
            steps.append({
                "step_id": "batch_correction",
                "skill": "batch_correction",
                "title": "Exploratory batch correction (log2-CPM, never DE input)",
                "depends_on": [],
                "inputs": bc_inputs,
                "parameters": bc_params,
            })

    de_inputs = {k: v for k, v in primary_inputs.items() if k in de_contract.inputs}
    steps.append({
        "step_id": "de",
        "skill": "differential_expression",
        "title": "Differential expression",
        "depends_on": ["explore"] if explore_added else [],
        "inputs": de_inputs,
        "parameters": primary_params,
    })

    gene_sets = options.get("gene_sets")
    directions = [d for d in (options.get("directions") or []) if d in ("up", "down")]
    if len(contrasts) > 1:
        de_refs = [
            (
                _contrast_step_slug(c),
                f"@de:de_contrast_bundle:contrasts/{_contrast_step_slug(c)}/DE_result.csv",
            )
            for c in contrasts
        ]
    else:
        de_refs = [("", "@de:de_result")]

    downstream = (
        ("enrichment", "enrichment_analysis", "Enrichment analysis"),
        ("gsea", "gsea_prerank", "GSEA"),
        ("visualize", "visualize_de", "Visualization"),
    )
    for step_id, skill_name, title in downstream:
        if skill_name not in registry:
            continue
        contract = registry.get(skill_name)
        for slug, de_ref in de_refs:
            step_inputs: dict[str, str] = {}
            ok = True
            for key, spec in contract.inputs.items():
                if key == "de_result" or "de_result" in str(spec.format or ""):
                    step_inputs[key] = de_ref
                    continue
                if key == "ranked_genes":
                    # Workflow downstream always consumes the upstream DE result,
                    # not a pre-ranked list.
                    continue
                if key == "gene_sets":
                    if gene_sets:
                        step_inputs[key] = str(gene_sets)
                    elif spec.required:
                        ok = False
                        break
                    continue
                if not spec.required:
                    continue
                ok = False
                break
            if not ok:
                continue
            base_params: dict[str, Any] = {}
            suffix = f"-{slug}" if slug else ""
            if skill_name == "enrichment_analysis" and "direction" in contract.params:
                if len(directions) > 1:
                    for direction in directions:
                        steps.append({
                            "step_id": f"{step_id}-{direction}{suffix}",
                            "skill": skill_name,
                            "title": f"{title} ({direction})",
                            "depends_on": ["de"],
                            "inputs": dict(step_inputs),
                            "parameters": {**base_params, "direction": direction},
                        })
                    continue
                elif len(directions) == 1:
                    base_params["direction"] = directions[0]
            steps.append({
                "step_id": f"{step_id}{suffix}",
                "skill": skill_name,
                "title": title + (f" ({slug})" if slug else ""),
                "depends_on": ["de"],
                "inputs": step_inputs,
                "parameters": base_params,
            })

    gene_set_qc = None
    if gene_sets:
        try:
            from bioa.validation.gene_set_qc import validate_gene_set_overlap

            target_path = primary_inputs.get("counts") or primary_inputs.get("group")
            gene_set_qc = validate_gene_set_overlap(gene_sets, target_path=target_path)
        except Exception:
            gene_set_qc = None
    context: dict[str, Any] = {
        "template": "bulk_rnaseq",
        "propagated": {
            "gene_sets": gene_sets,
            "directions": directions,
            "contrasts": contrasts,
            "design": design,
            "step_parameters": primary_params,
            "batch_correction": bool(options.get("batch_correction")),
        },
        "batch_semantics": batch_semantics,
    }
    if gene_set_qc is not None:
        context["gene_set_qc"] = gene_set_qc
    try:
        return build_workflow_plan(
            research_question=research_question or "Bulk RNA-seq workflow",
            steps=steps,
            context=context,
        )
    except Exception:
        logger.exception("failed to build bulk rnaseq workflow plan")
        return None


def _workflow_card_text(plan: WorkflowPlan, primary_proposal: dict[str, Any]) -> str:
    lines = [
        "BioA Workflow Plan",
        "",
        f"Task: {plan.research_question or 'Bulk RNA-seq workflow'}",
        f"Selected Workflow: {_WORKFLOW_LABEL}",
        "Steps:",
    ]
    for idx, step in enumerate(plan.steps, start=1):
        dep = f"（depends on {', '.join(step.depends_on)}）" if step.depends_on else ""
        lines.append(f"{idx}. {step.step_id}: {step.skill} — {step.title}{dep}")
    primary_card = primary_proposal.get("plan_card")
    if isinstance(primary_card, str) and primary_card.strip():
        lines.append("")
        lines.append("Primary step details (differential_expression):")
        lines.append(primary_card)
    return "\n".join(lines)


def _format_workflow_proposal_text(
    proposal: dict[str, Any], plan: WorkflowPlan, description: str | None = None
) -> str:
    return _proposal_text(proposal, description or "完整 bulk RNA-seq 工作流")


def _workflow_plan_payload(plan: WorkflowPlan) -> dict[str, Any]:
    ctx = plan.context if isinstance(plan.context, dict) else {}
    return {
        "template": "bulk_rnaseq",
        "workflow_id": plan.workflow_id,
        "research_question": plan.research_question,
        "steps": [
            {
                "step_id": step.step_id,
                "skill": step.skill,
                "title": step.title,
                "depends_on": list(step.depends_on),
                "parameters": dict(step.parameters),
                "inputs": dict(step.inputs),
            }
            for step in plan.steps
        ],
        "propagated": ctx.get("propagated") or {},
        "batch_semantics": ctx.get("batch_semantics") or {},
        "gene_set_qc": ctx.get("gene_set_qc"),
    }


def _handle_workflow_request(
    db: Session,
    *,
    project: Project,
    content: str | None,
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    pending: dict[str, Any] | None,
    explicit_skill: str | None,
) -> ProjectChatResult:
    if explicit_skill is not None:
        raise ValueError("workflow request cannot combine with explicit skill")
    if "differential_expression" not in registry:
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="text",
            content="当前技能库缺少 differential_expression，无法规划 bulk RNA-seq 工作流。",
            payload={"intent": "run_workflow"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="idle", intent="run_workflow", action="message",
            skill=None, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    if pending is not None and not pending.get("workflow"):
        _cancel_pending(db, project.id, pending)
        pending = None
    if pending is not None and pending.get("workflow"):
        task = db.get(Task, pending["task_id"])
        if task is None:
            clear_pending_proposal(db, project.id)
            pending = None
    if pending is not None and pending.get("workflow"):
        task = db.get(Task, pending["task_id"])
        request_text = get_project_value(db, project.id, f"workflow_request:{task.id}") or content or ""
        request_text = f"{request_text}\n{content or ''}".strip()
    else:
        task = Task(
            project_id=project.id,
            title=((content or "bulk RNA-seq workflow").strip()[:80] or "workflow"),
            analysis_type=_WORKFLOW_LABEL,
            state="understanding",
        )
        db.add(task)
        db.flush()
        db.refresh(task)
        request_text = (content or "运行完整 bulk RNA-seq 工作流").strip()
    return _continue_workflow_planning(
        db,
        project=project,
        task=task,
        registry=registry,
        files=files,
        roots=roots,
        settings=settings,
        provider=provider,
        request_text=request_text,
        notes=[],
    )


def _continue_workflow_planning(
    db: Session,
    *,
    project: Project,
    task: Task,
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    request_text: str,
    notes: list[str] | None = None,
) -> ProjectChatResult:
    notes = list(notes or [])
    task.analysis_type = _WORKFLOW_LABEL
    task.state = "understanding"
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"workflow_request:{task.id}",
        value=request_text,
        status="user_confirmed",
        source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_task_id", value=task.id,
        status="user_confirmed", source="agent",
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
        status="user_confirmed", source="agent",
    )
    if "differential_expression" not in registry:
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content="当前技能库缺少 differential_expression，无法规划工作流。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    primary = registry.get("differential_expression")
    from bioa.validation.design_qc import detect_unsupported_design_text

    _unsupported_wf = detect_unsupported_design_text(request_text)
    if _unsupported_wf:
        task.state = "interview"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="question", content=_unsupported_wf,
            payload={"missing_fields": [], "adaptation_blocked": True, "unsupported_design": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state=task.state, intent="run_workflow",
            action="message", skill=_WORKFLOW_LABEL, task_id=task.id,
            assistant=assistant, question=_unsupported_wf,
            context=list_project_context(db, project.id),
            degraded=False, note=_join_notes(*notes, "unsupported complex design request blocked"),
        )
    trusted, _ = _trusted_artifact_map(db, project.id)
    memory_ctx = {row.field_key: row for row in list_project_context(db, project.id)}
    artifacts = artifact_catalog(db, project.id)
    previous_skill = memory_ctx.get("last_skill")
    last_skill = (
        (previous_skill.value_json or {}).get("value")
        if previous_skill is not None
        else None
    )

    extraction = rule_project_extraction(
        request_text,
        registry=registry,
        pending=None,
        last_skill=last_skill,
        files=files,
        explicit_skill="differential_expression",
    )
    _apply_extraction(
        db,
        project=project,
        task=task,
        contract=primary,
        extraction=extraction,
        attachment_paths={},
        roots=roots,
        files=files,
        notes=notes,
        trusted=trusted,
    )

    required = set(required_keys(primary))
    ctx_map = get_context_map(db, task.id)
    for key, spec in primary.inputs.items():
        row = ctx_map.get(key)
        value = (row.value_json or {}).get("value") if row is not None else None
        valid = (
            row is not None
            and row.status in ("file_verified", "user_confirmed")
            and isinstance(value, str)
            and path_matches_input_spec(spec, value)
            and (path_is_allowed(value, roots) or value in trusted)
        )
        if valid:
            continue
        matched = match_inputs_from_files(primary, files, key=key)
        if key not in matched:
            continue
        found = find_mentioned_file(files, matched[key])
        ctx_map[key] = upsert_field(
            db,
            task_id=task.id,
            key=key,
            value=matched[key],
            status="user_confirmed",
            source="discovery",
            evidence=found["rel_path"] if found else matched[key],
            is_required=key in required,
        )
        notes.append(
            f"workflow auto-discovered input {key}: {found['rel_path'] if found else matched[key]}"
        )

    _inherit_project_context(
        db,
        project=project,
        task=task,
        contract=primary,
        roots=roots,
        files=files,
        artifacts=artifacts,
        memory_ctx=memory_ctx,
        notes=notes,
    )
    _maybe_infer_expression_type(
        db, task=task, contract=primary, roots=roots, trusted=trusted, notes=notes
    )
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, blocked_question = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=primary,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=notes,
        provider=provider,
    )
    note_text = _join_notes(*notes)
    if blocked_question:
        task.state = "interview"
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
            status="user_confirmed", source="agent",
        )
        data_state = _data_interview_state(
            db, project.id, {"task_id": task.id, "skill": _WORKFLOW_SKILL_MARKER}
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=blocked_question,
            payload={
                "missing_fields": [],
                "adaptation_blocked": True,
                "data_interview": data_state is not None,
                "workflow": True,
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_workflow",
            action="message",
            skill=_WORKFLOW_LABEL,
            task_id=task.id,
            assistant=assistant,
            missing_fields=[],
            question=blocked_question,
            context=list_project_context(db, project.id),
            note=note_text,
        )
    if not (readiness.ready and proposal is not None):
        task.state = "interview"
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=task.id,
            status="user_confirmed", source="agent",
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
            status="user_confirmed", source="agent",
        )
        question = next_question(primary, readiness)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"missing_fields": list(readiness.missing), "workflow": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent="run_workflow",
            action="message",
            skill=_WORKFLOW_LABEL,
            task_id=task.id,
            assistant=assistant,
            missing_fields=list(readiness.missing),
            question=question,
            context=list_project_context(db, project.id),
            note=note_text,
        )

    wf_options = _workflow_plan_options(
        db, project=project, files=files, request_text=request_text, proposal=proposal
    )
    plan = _build_workflow_plan(registry, proposal, request_text, options=wf_options)
    if plan is None:
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content="无法基于当前技能库与输入构建 bulk RNA-seq 工作流。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id), note=note_text,
        )

    wf_proposal = dict(proposal)
    wf_proposal["skill"] = _WORKFLOW_LABEL
    wf_proposal["workflow"] = _workflow_plan_payload(plan)
    wf_proposal["plan_card"] = _workflow_card_text(plan, proposal)
    wf_warnings = list(proposal.get("warnings") or [])
    wf_warnings.append(
        f"工作流包含 {len(plan.steps)} 个步骤（{' -> '.join(s.skill for s in plan.steps)}）；"
        "任一步骤失败将停止其下游步骤，已完成步骤的结果会保留，可回复“继续工作流”从断点恢复。"
    )
    gs_qc = (plan.context or {}).get("gene_set_qc") if isinstance(plan.context, dict) else None
    if isinstance(gs_qc, dict) and gs_qc.get("message"):
        if gs_qc.get("severity") == "BLOCKER":
            wf_warnings.append("基因集重叠检查：BLOCKER — " + str(gs_qc["message"]))
        elif gs_qc.get("severity") == "WARNING":
            wf_warnings.append("基因集重叠检查：WARNING — " + str(gs_qc["message"]))
    wf_proposal["warnings"] = wf_warnings

    plan_payload = plan.model_dump(mode="json")
    plan_hash = plan_content_hash(plan_payload)
    plan_record = persist_workflow_plan_row(
        db,
        project_id=project.id,
        task=task,
        plan_payload=plan_payload,
        plan_hash=plan_hash,
        research_question=plan.research_question,
        requested_directions=wf_options.get("directions"),
    )
    wf_proposal["plan_id"] = plan_record["plan_id"]
    wf_proposal["plan_hash"] = plan_hash
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"pending_workflow_plan:{task.id}",
        value=plan_payload,
        status="file_verified",
        source="workflow",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"pending_workflow_plan_hash:{task.id}",
        value=plan_hash,
        status="file_verified",
        source="workflow",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key=f"pending_plan_record:{task.id}",
        value={"plan_id": plan_record["plan_id"], "plan_hash": plan_hash},
        status="file_verified",
        source="workflow",
    )
    task.state = "awaiting_execution_approval"
    upsert_project_field(
        db, project_id=project.id, key="pending_task_id", value=task.id,
        status="user_confirmed", source="agent",
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_skill", value=_WORKFLOW_SKILL_MARKER,
        status="user_confirmed", source="agent",
    )
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="approval_request",
        content=_format_workflow_proposal_text(wf_proposal, plan),
        payload={
            "proposal": wf_proposal,
            "workflow": plan.summary(),
            "plan_id": plan_record["plan_id"],
            "plan_hash": plan_hash,
        },
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent="run_workflow",
        action="message",
        skill=_WORKFLOW_LABEL,
        task_id=task.id,
        assistant=assistant,
        proposal=wf_proposal,
        context=list_project_context(db, project.id),
        note=note_text,
    )


def _resolve_workflow_step_environment(
    settings: Settings, contract: SkillContract
) -> tuple[dict[str, Any] | None, str | None]:
    legacy_r = rscript_path()
    required_r = _contract_required_r_packages(contract)
    legacy_missing = list(required_r) if legacy_r is None else _missing_contract_r_packages(contract)
    env_manager = EnvManager(settings)
    env_res = env_manager.resolve(
        contract, legacy_missing=legacy_missing, legacy_rscript=legacy_r
    )
    if (
        env_res.backend == "mamba"
        and env_res.needs_create
        and getattr(settings, "analysis_env_autocreate", True)
    ):
        try:
            env_res = env_manager.ensure_env(
                contract, legacy_missing=legacy_missing, legacy_rscript=legacy_r
            )
        except Exception as exc:
            env_res.available = False
            env_res.needs_create = False
            env_res.reason = f"分析环境准备异常：{exc}"
    if env_res.backend == "mamba" and not env_res.available:
        return None, f"分析环境 profile={env_res.profile!r} 不可用：{env_res.reason}"
    if env_res.backend == "legacy" and legacy_r is None:
        return None, reason_r_missing_message()
    if env_res.backend == "mamba":
        return env_res.to_dict(include_env=True), None
    return None, None


def _handle_workflow_confirm(
    db: Session,
    *,
    project: Project,
    task: Task,
    pending: dict[str, Any],
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    settings: Settings,
    provider: LLMProvider | None,
    user_msg: ProjectMessage,
) -> ProjectChatResult:
    plan_payload = get_project_value(db, project.id, f"pending_workflow_plan:{task.id}")
    if not isinstance(plan_payload, dict) or task.state != "awaiting_execution_approval":
        request_text = get_project_value(db, project.id, f"workflow_request:{task.id}")
        if not isinstance(request_text, str) or not request_text.strip():
            request_text = task.title or "运行完整 bulk RNA-seq 工作流"
        return _continue_workflow_planning(
            db,
            project=project,
            task=task,
            registry=registry,
            files=files,
            roots=roots,
            settings=settings,
            provider=provider,
            request_text=request_text,
            notes=[],
        )
    try:
        plan = WorkflowPlan.model_validate(plan_payload)
    except Exception as exc:
        clear_pending_proposal(db, project.id)
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content=f"工作流计划损坏，无法执行：{exc}",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="confirm", action="confirm",
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    stored_hash = get_project_value(
        db, project.id, f"pending_workflow_plan_hash:{task.id}"
    )
    computed_hash = plan_content_hash(plan_payload)
    model_hash = plan_content_hash(plan.model_dump(mode="json"))
    plan_record = load_pending_plan_record(db, project.id, task.id)
    record_hash = (
        plan_record.get("plan_hash") if isinstance(plan_record, dict) else None
    )
    if (
        not stored_hash
        or stored_hash != computed_hash
        or stored_hash != model_hash
        or (record_hash is not None and record_hash != stored_hash)
    ):
        if isinstance(plan_record, dict):
            invalidate_plan(
                db, plan_record.get("plan_id"),
                "workflow plan hash/tamper verification failed",
            )
        clear_pending_proposal(db, project.id)
        delete_project_field(db, project.id, f"pending_workflow_plan:{task.id}")
        delete_project_field(db, project.id, f"pending_workflow_plan_hash:{task.id}")
        delete_project_field(db, project.id, f"pending_plan_record:{task.id}")
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error",
            content=(
                "工作流计划哈希校验失败（计划可能在批准后被篡改或损坏），已拒绝执行。"
                "请重新规划工作流。"
            ),
            payload={"error": "workflow_plan_tampered",
                     "stored_hash": stored_hash,
                     "computed_hash": computed_hash},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="confirm", action="confirm",
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    plan_id = plan_record.get("plan_id") if isinstance(plan_record, dict) else None
    approval = approve_plan(
        db,
        plan_id=plan_id,
        task=task,
        snapshot={"plan_hash": stored_hash, "steps": plan_payload.get("steps")},
        approved_by="user",
        approval_type="plan",
        comment=f"workflow_plan_hash={stored_hash}",
    )
    upsert_project_field(
        db, project_id=project.id, key=f"task_approval_id:{task.id}",
        value=approval.id, status="user_confirmed", source="analysis_plan",
    )
    clear_pending_proposal(db, project.id)
    delete_project_field(db, project.id, f"pending_workflow_plan:{task.id}")
    delete_project_field(db, project.id, f"pending_workflow_plan_hash:{task.id}")
    delete_project_field(db, project.id, f"pending_plan_record:{task.id}")
    task.state = "executing"
    db.flush()
    output_root = resolve_output_root(db, project, settings, create=True)
    return _execute_workflow_plan(
        db,
        project=project,
        task=task,
        plan=plan,
        registry=registry,
        settings=settings,
        user_msg=user_msg,
        output_root=output_root,
        resume=False,
        plan_id=plan_id,
        approval_id=approval.id,
    )


def _execute_workflow_plan(
    db: Session,
    *,
    project: Project,
    task: Task,
    plan: WorkflowPlan,
    registry: SkillRegistry,
    settings: Settings,
    user_msg: ProjectMessage | None,
    output_root: Path | None,
    resume: bool = False,
    plan_id: str | None = None,
    approval_id: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> ProjectChatResult:
    if cancel_check is None:
        cancel_check = is_cancelled
    effective_plan_id = plan_id
    effective_approval_id = approval_id
    effective_plan_hash: str | None = None
    try:
        from bioa.agent.plan_store import resolve_active_approval

        if not effective_plan_id or not effective_approval_id:
            resolved = resolve_active_approval(db, task.id)
            effective_plan_id = effective_plan_id or resolved.get("plan_id")
            effective_approval_id = effective_approval_id or resolved.get("approval_id")
            effective_plan_hash = resolved.get("plan_hash")
        elif effective_plan_id:
            row = db.get(AnalysisPlan, effective_plan_id)
            effective_plan_hash = row.plan_hash if row is not None else None
    except Exception:
        logger.debug("could not resolve workflow plan/approval", exc_info=True)
    step_outputs: dict[str, dict[str, str]] = {}
    step_result_ids: dict[str, str] = {}
    step_records: list[dict[str, Any]] = []
    all_artifacts: list[dict[str, Any]] = []
    execution_notes: list[str] = []
    state_dir = _workflow_state_dir(settings, project.id)
    state_dir.mkdir(parents=True, exist_ok=True)
    action = "confirm"

    if resume:
        # Restore artifact/result references of already succeeded steps so
        # downstream steps can consume them after a checkpoint resume (also
        # when the caller passes a freshly built plan with only workflow_id).
        checkpoint_steps: dict[str, Any] = {}
        try:
            checkpoint_path = state_dir / f"{plan.workflow_id}.json"
            if checkpoint_path.is_file():
                loaded_plan = WorkflowPlan.model_validate_json(
                    checkpoint_path.read_text(encoding="utf-8")
                )
                checkpoint_steps = {s.step_id: s for s in loaded_plan.steps}
        except Exception:
            checkpoint_steps = {}
        for step in plan.steps:
            ref_step = step if step.status == "succeeded" else checkpoint_steps.get(step.step_id)
            if ref_step is None or getattr(ref_step, "status", None) != "succeeded":
                continue
            metrics = (getattr(ref_step, "result_summary", None) or {}).get("metrics") or {}
            arts = metrics.get("artifacts") if isinstance(metrics, dict) else None
            if isinstance(arts, dict):
                step_outputs[step.step_id] = {str(k): str(v) for k, v in arts.items()}
            rid = metrics.get("result_id") if isinstance(metrics, dict) else None
            if rid:
                step_result_ids[step.step_id] = str(rid)

    def _exit_artifacts(outcome: ExecutionOutcome) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for art in outcome.result.artifacts:
            path = Path(art.path)
            if not path.is_absolute():
                path = Path(outcome.workspace) / path
            mapping[art.artifact] = str(path.resolve())
        return mapping

    def step_runner(step: Any, current_plan: WorkflowPlan) -> dict[str, Any]:
        contract = registry.get(step.skill)
        try:
            _progress_index = [
                s.step_id for s in current_plan.steps
            ].index(step.step_id) + 1
        except ValueError:
            _progress_index = 1
        emit_progress(
            "workflow",
            f"工作流步骤 {_progress_index}/{len(current_plan.steps)}：{contract.name}",
            detail="准备该步骤的输入与环境",
        )
        inputs: dict[str, Path] = {}
        for key, raw in (step.inputs or {}).items():
            text = str(raw)
            if text.startswith("@"):
                ref = text[1:]
                if ":" not in ref:
                    return {"status": "failed", "error": f"invalid upstream reference {text!r}"}
                upstream_step, artifact_name = ref.split(":", 1)
                upstream_path = (step_outputs.get(upstream_step) or {}).get(artifact_name)
                if not upstream_path or not Path(upstream_path).is_file():
                    return {
                        "status": "failed",
                        "error": f"upstream artifact {upstream_step}:{artifact_name} is unavailable",
                    }
                inputs[key] = Path(upstream_path)
            else:
                path = Path(text)
                if not path.exists():
                    return {"status": "failed", "error": f"input {key!r} not found: {text}"}
                inputs[key] = path
        environment, env_error = _resolve_workflow_step_environment(settings, contract)
        if env_error:
            return {"status": "failed", "error": env_error}
        task.state = "executing"
        db.flush()
        db.commit()
        upstream_ids = [
            step_result_ids[d] for d in step.depends_on if d in step_result_ids
        ]

        _wf_dataset_id = get_project_value(db, project.id, f"task_dataset_id:{task.id}")
        _wf_dataset_spec = get_project_value(db, project.id, f"task_dataset_path:{task.id}")
        try:
            _step_index = [
                s.step_id for s in current_plan.steps
            ].index(step.step_id) + 1
        except ValueError:
            _step_index = 1

        def _run() -> ExecutionOutcome:
            return execute_and_record(
                db,
                task,
                contract,
                inputs,
                dict(step.parameters or {}),
                settings.data_dir,
                confirmed_by="user_turn",
                trigger_message_id=user_msg.id if user_msg is not None else None,
                project_output_root=output_root,
                environment=environment,
                upstream_result_ids=upstream_ids or None,
                dataset_id=_wf_dataset_id if isinstance(_wf_dataset_id, str) else None,
                dataset_spec_path=(
                    _wf_dataset_spec if isinstance(_wf_dataset_spec, str) else None
                ),
                plan_id=effective_plan_id,
                approval_id=effective_approval_id,
                attempt_no=_step_index,
                commit_before_execute=True,
            )

        try:
            if getattr(settings, "auto_install_r_packages", True):
                def _install(pkgs: list[str]) -> PackageInstallReport:
                    return install_r_packages(
                        pkgs, backend=getattr(settings, "pkg_backend", "auto")
                    )

                outcome, install_reports = _execute_with_r_package_install(
                    _run, install=_install
                )
            else:
                outcome, install_reports = _run(), []
        except (SkillContractError, ExecutionError) as exc:
            return {
                "status": "failed",
                "error": str(exc),
                "failure_guidance": diagnose_failure(exc, stage="execution").to_dict(),
            }
        except Exception as exc:  # contain step failure; downstream stops
            logger.exception("workflow step %s failed", step.step_id)
            return {
                "status": "failed",
                "error": str(exc),
                "failure_guidance": diagnose_failure(exc, stage="execution").to_dict(),
            }

        if not outcome.result.ok:
            detail = (outcome.result.stderr or outcome.result.stdout or "").strip()[-600:]
            guidance = dict(getattr(outcome, "failure_guidance", None) or {})
            if not guidance:
                guidance = diagnose_failure(
                    errors=detail or "skill execution failed", stage="execution"
                ).to_dict()
            return {
                "status": "failed",
                "error": detail or f"step {step.skill} failed (exit_code={outcome.result.exit_code})",
                "summary": outcome.summary or {},
                "failure_guidance": guidance,
            }
        if getattr(outcome, "skill_status", "SUCCESS") not in ("SUCCESS", "PARTIAL_SUCCESS"):
            guidance = dict(getattr(outcome, "failure_guidance", None) or {})
            if not guidance:
                guidance = diagnose_failure(
                    errors=f"result status={getattr(outcome, 'skill_status', None)}",
                    stage="output_validation",
                ).to_dict()
            return {
                "status": "failed",
                "error": f"step {step.skill} result status={getattr(outcome, 'skill_status', None)}",
                "summary": outcome.summary or {},
                "failure_guidance": guidance,
            }
        _wf_qc_failed = bool(
            getattr(outcome, "qc_errors", None)
            or (outcome.output_qc is not None and not outcome.output_qc.ok)
            or (outcome.input_qc is not None and not outcome.input_qc.ok)
        )
        if _wf_qc_failed:
            issues = []
            for qc_rep in (outcome.input_qc, outcome.output_qc):
                if qc_rep is not None and not qc_rep.ok:
                    issues.extend(f"{i.code}: {i.message}" for i in qc_rep.blockers)
            issues.extend(str(x) for x in (getattr(outcome, "qc_errors", None) or []))
            return {
                "status": "failed",
                "error": "scientific QC failed: " + "; ".join(issues),
                "summary": outcome.summary or {},
                "failure_guidance": diagnose_failure(
                    errors=issues, stage="scientific_qc"
                ).to_dict(),
            }
        artifacts_payload = _run_artifacts_payload(outcome)
        for _art_item in artifacts_payload:
            _art_item["step_id"] = step.step_id
            _art_item["skill"] = contract.name
            _art_item["run_id"] = outcome.run_id
            _art_item["result_id"] = outcome.result_id
        all_artifacts.extend(artifacts_payload)
        recorded = record_run_artifacts_in_memory(
            db,
            project_id=project.id,
            task_id=task.id,
            skill=contract.name,
            artifacts=outcome.result.artifacts,
            workspace=outcome.workspace,
        )
        update_memory_after_run(
            db,
            project_id=project.id,
            task_id=task.id,
            skill=contract.name,
            inputs={k: str(v) for k, v in inputs.items()},
            raw_inputs={k: str(v) for k, v in inputs.items()},
            params=outcome.result.params,
            summary=outcome.summary,
            artifacts=recorded,
        )
        upsert_project_field(
            db, project_id=project.id, key="last_run_id", value=outcome.run_id,
            status="file_verified", source="workflow",
        )
        upsert_project_field(
            db, project_id=project.id, key=f"latest_run:{contract.name}",
            value={
                "run_id": outcome.run_id,
                "task_id": task.id,
                "skill": contract.name,
                "params": outcome.result.params,
            },
            status="file_verified", source="workflow",
        )
        if outcome.result_id:
            upsert_project_field(
                db, project_id=project.id, key=f"latest_result_id:{contract.name}",
                value=outcome.result_id, status="file_verified", source="workflow",
            )
            upsert_project_field(
                db, project_id=project.id, key=f"latest_result:{contract.name}",
                value={
                    "result_id": outcome.result_id,
                    "dataset_id": getattr(outcome, "dataset_id", None),
                    "skill": contract.name,
                    "run_id": outcome.run_id,
                },
                status="file_verified", source="workflow",
            )
        step_output_map = _exit_artifacts(outcome)
        step_outputs[step.step_id] = step_output_map
        if outcome.result_id:
            step_result_ids[step.step_id] = outcome.result_id
        step_records.append({
            "step_id": step.step_id,
            "skill": contract.name,
            "status": "succeeded",
            "run_id": outcome.run_id,
            "result_id": outcome.result_id,
            "artifacts": artifacts_payload,
        })
        for report in install_reports:
            text = format_install_report(report)
            if text:
                execution_notes.append(text)
        db.commit()
        return {
            "status": "succeeded",
            "result_ref": outcome.result_id or outcome.run_id,
            "summary": outcome.summary or {},
            "metrics": {
                "run_id": outcome.run_id,
                "result_id": outcome.result_id,
                "artifacts": step_output_map,
            },
        }

    engine = WorkflowEngine(step_runner=step_runner)
    try:
        final_plan = engine.run(
            plan, state_dir=state_dir, resume=resume, cancel_check=cancel_check
        )
    except Exception as exc:
        task.state = "failed"
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content=f"工作流执行异常：{exc}",
            payload={"workflow_id": plan.workflow_id, "status": "failed"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action=action,
            skill=_WORKFLOW_LABEL, task_id=task.id, assistant=assistant,
            context=list_project_context(db, project.id),
            note=_join_notes(*execution_notes),
        )

    workflow_succeeded = final_plan.status == "succeeded"
    if final_plan.status == "cancelled":
        task.state = "cancelled"
    elif workflow_succeeded:
        task.state = "completed"
    else:
        task.state = "failed"
    result_ids = [
        rid for sid in (s.step_id for s in final_plan.steps) if (rid := step_result_ids.get(sid))
    ]
    wf_result_info: dict[str, Any] = {}
    try:
        from bioa.results.workflow_result import persist_workflow_result

        _wf_dataset = get_project_value(db, project.id, f"task_dataset_id:{task.id}")
        wf_result_info = persist_workflow_result(
            db,
            data_dir=settings.data_dir,
            project_id=project.id,
            task_id=task.id,
            workflow_id=final_plan.workflow_id,
            skill_name=_WORKFLOW_LABEL,
            plan=final_plan,
            result_ids=result_ids,
            artifacts=all_artifacts,
            step_records=step_records,
            plan_id=effective_plan_id,
            approval_id=effective_approval_id,
            plan_hash=effective_plan_hash,
            dataset_id=_wf_dataset if isinstance(_wf_dataset, str) else None,
        )
    except Exception as exc:
        logger.exception("failed to persist workflow result")
        execution_notes.append(f"workflow result persistence failed: {exc}")
    workflow_summary = {
        **final_plan.summary(),
        "template": "bulk_rnaseq",
        "task_id": task.id,
        "result_ids": result_ids,
        "artifacts_count": len(all_artifacts),
        "result_id": wf_result_info.get("result_id"),
        "workflow_result_id": wf_result_info.get("result_id"),
        "workflow_result_status": wf_result_info.get("status"),
        "qc": wf_result_info.get("qc"),
        "plan_id": effective_plan_id,
        "plan_hash": effective_plan_hash,
        "approval_id": effective_approval_id,
        "batch_semantics": (
            (plan.context or {}).get("batch_semantics")
            if isinstance(plan.context, dict) else None
        ),
        "propagated": (
            (plan.context or {}).get("propagated")
            if isinstance(plan.context, dict) else None
        ),
        "gene_set_qc": (
            (plan.context or {}).get("gene_set_qc")
            if isinstance(plan.context, dict) else None
        ),
    }
    wf_prov_id: str | None = None
    try:
        wf_prov = ProvenanceRecord(
            task_id=task.id,
            record_type="workflow_run",
            payload_json={
                **workflow_summary,
                "step_records": step_records,
                "artifact_ids": [a.get("artifact_id") for a in all_artifacts],
            },
        )
        db.add(wf_prov)
        db.flush()
        wf_prov_id = wf_prov.id
    except Exception:
        logger.exception("failed to record workflow provenance")
    try:
        record_plan_results(
            db,
            project_id=project.id,
            task_id=task.id,
            result_id=wf_result_info.get("result_id"),
            contrast_result_ids=[],
            steps=[
                {
                    "step_id": s.step_id,
                    "skill": s.skill,
                    "metadata": {"workflow_step": True},
                }
                for s in final_plan.steps
            ],
            status=str(wf_result_info.get("status") or "FAILED"),
        )
    except Exception:
        logger.debug("failed to record workflow plan results", exc_info=True)
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_id", value=final_plan.workflow_id,
        status="file_verified", source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_status", value=final_plan.status,
        status="file_verified", source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_task_id", value=task.id,
        status="file_verified", source="workflow",
    )
    upsert_project_field(
        db, project_id=project.id, key="last_workflow_summary", value=workflow_summary,
        status="file_verified", source="workflow",
    )

    lines: list[str] = []
    if workflow_succeeded:
        lines.append(f"工作流执行完成：{_WORKFLOW_LABEL}（共 {len(final_plan.steps)} 个步骤）。")
    elif final_plan.status == "partial":
        lines.append(f"工作流部分完成：{_WORKFLOW_LABEL}（部分步骤失败/被跳过，已完成结果已保留）。")
    elif final_plan.status == "cancelled":
        lines.append(f"工作流已取消：{_WORKFLOW_LABEL}（已完成步骤结果已保留）。")
    else:
        lines.append(f"工作流执行失败：{_WORKFLOW_LABEL}。")
    for step in final_plan.steps:
        line = f"- [{step.status}] {step.skill}"
        summary = step.result_summary or {}
        if step.status == "succeeded" and summary:
            detail_parts: list[str] = []
            if summary.get("method"):
                detail_parts.append(f"method={summary['method']}")
            if summary.get("n_significant") is not None:
                detail_parts.append(f"n_significant={summary['n_significant']}")
            if summary.get("n_tested") is not None:
                detail_parts.append(f"n_tested={summary['n_tested']}")
            metrics = summary.get("metrics") if isinstance(summary.get("metrics"), dict) else {}
            arts = metrics.get("artifacts") if isinstance(metrics, dict) else None
            if isinstance(arts, dict) and arts:
                detail_parts.append("artifacts=" + ",".join(sorted(arts)))
            if detail_parts:
                line += "（" + "；".join(detail_parts) + "）"
        elif step.error:
            line += f"：{step.error}"
        lines.append(line)
    if not workflow_succeeded:
        lines.append("已完成步骤的结果与产物已保存；修复问题后可回复“继续工作流”从断点恢复。")
    if execution_notes:
        lines.append("")
        lines.append("R 包自动安装记录：")
        lines.extend(execution_notes)
    content_text = "\n".join(lines)

    step_record_by_id = {
        str(r.get("step_id")): r for r in step_records if isinstance(r, dict)
    }
    results_payload = [
        {
            "step_id": step.step_id,
            "skill": step.skill,
            "status": step.status,
            "run_id": (step_record_by_id.get(step.step_id) or {}).get("run_id"),
            "result_id": step_result_ids.get(step.step_id),
            "result_ref": step.result_ref,
            "summary": step.result_summary,
            "error": step.error,
            "artifacts": (step_record_by_id.get(step.step_id) or {}).get("artifacts") or [],
        }
        for step in final_plan.steps
    ]
    workflow_meta = {
        "workflow_id": final_plan.workflow_id,
        "status": final_plan.status,
        "plan_id": effective_plan_id,
        "plan_hash": effective_plan_hash,
        "approval_id": effective_approval_id,
        "result_ids": result_ids,
        "result_id": wf_result_info.get("result_id"),
        "workflow_result_id": wf_result_info.get("result_id"),
        "workflow_result_status": wf_result_info.get("status"),
        "qc": wf_result_info.get("qc"),
        "provenance_id": wf_prov_id,
        "propagated": workflow_summary.get("propagated"),
        "batch_semantics": workflow_summary.get("batch_semantics"),
        "gene_set_qc": workflow_summary.get("gene_set_qc"),
    }
    execution_payload = {
        "ok": workflow_succeeded,
        "workflow": final_plan.summary(),
        "summary": workflow_summary,
        "workflow_id": final_plan.workflow_id,
        "status": final_plan.status,
        "results": results_payload,
        "result_ids": result_ids,
        "artifacts": all_artifacts,
        **workflow_meta,
        "workflow_result": wf_result_info,
    }
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="result" if final_plan.status in ("succeeded", "partial") else "error",
        content=content_text,
        payload={
            "intent": "run_workflow",
            "workflow_id": final_plan.workflow_id,
            "status": final_plan.status,
            "summary": workflow_summary,
            "results": results_payload,
            "artifacts": all_artifacts,
            "result_ids": result_ids,
            **workflow_meta,
            "workflow_result": wf_result_info,
        },
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent="run_workflow",
        action=action,
        skill=_WORKFLOW_LABEL,
        task_id=task.id,
        assistant=assistant,
        context=list_project_context(db, project.id),
        execution=execution_payload,
        artifacts=all_artifacts,
        note=_join_notes(
            f"workflow {final_plan.workflow_id} status={final_plan.status}",
            *execution_notes,
        ),
    )


def _handle_workflow_resume(
    db: Session,
    *,
    project: Project,
    registry: SkillRegistry,
    settings: Settings,
    user_msg: ProjectMessage,
) -> ProjectChatResult:
    workflow_id = get_project_value(db, project.id, "last_workflow_id")
    status = get_project_value(db, project.id, "last_workflow_status")
    if not workflow_id or status not in ("partial", "failed", "cancelled"):
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="text",
            content="当前没有可恢复的工作流（仅部分完成、失败或取消的工作流支持断点续跑）。",
            payload={"intent": "run_workflow"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="idle", intent="run_workflow", action="message",
            skill=None, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    path = _workflow_state_dir(settings, project.id) / f"{workflow_id}.json"
    if not path.is_file():
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="error",
            content=f"找不到工作流 {workflow_id} 的断点文件：{path}",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    try:
        plan = WorkflowPlan.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as exc:
        assistant = add_project_message(
            db, project_id=project.id, role="agent", message_type="error",
            content=f"工作流断点文件损坏：{exc}",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_workflow", action="message",
            skill=_WORKFLOW_LABEL, task_id=None, assistant=assistant,
            context=list_project_context(db, project.id),
        )
    task_id = get_project_value(db, project.id, "last_workflow_task_id")
    task = db.get(Task, task_id) if task_id else None
    if task is None:
        task = Task(
            project_id=project.id,
            title=f"Resume workflow {workflow_id}",
            analysis_type=_WORKFLOW_LABEL,
            state="understanding",
        )
        db.add(task)
        db.flush()
        db.refresh(task)
    task.state = "executing"
    clear_pending_proposal(db, project.id)
    db.flush()
    output_root = resolve_output_root(db, project, settings, create=True)
    return _execute_workflow_plan(
        db,
        project=project,
        task=task,
        plan=plan,
        registry=registry,
        settings=settings,
        user_msg=user_msg,
        output_root=output_root,
        resume=True,
    )


# ---------------------------------------------------------------------------
# Multi-intent analysis planning (sequential dependency chain / parallel subagents)
# ---------------------------------------------------------------------------

_MULTI_SKILL_MARKER = "__multi__"
_MULTI_PLAN_PREFIX = "multi_plan:"


def _skill_dependency_map(
    skills: list[str], registry: SkillRegistry
) -> dict[str, set[str]]:
    """Return ``skill -> set(upstream skills)`` within the requested set."""
    order = list(dict.fromkeys(skills))
    deps: dict[str, set[str]] = {name: set() for name in order}
    for producer in order:
        p_contract = registry.get(producer)
        out_names = {o.artifact for o in p_contract.outputs}
        for consumer in order:
            if producer == consumer:
                continue
            c_contract = registry.get(consumer)
            if any(h.skill == consumer for h in p_contract.handoff):
                deps[consumer].add(producer)
                continue
            for key, spec in c_contract.inputs.items():
                prof = (resolve_profile(spec) or "").strip()
                matched = False
                if key in out_names:
                    matched = True
                elif prof in ("de_result_table", "ranked_gene_list") and "de_result" in out_names:
                    matched = True
                elif prof == "sample_group_table" and "group" in out_names:
                    matched = True
                elif prof in ("counts_matrix", "expression_matrix") and (
                    out_names & {"counts", "expression_matrix", "corrected_matrix"}
                ):
                    matched = True
                elif prof == "series_matrix" and "series_matrix" in out_names:
                    matched = True
                elif prof == "expression_source" and (
                    out_names & {"expression_files", "counts", "series_matrix"}
                ):
                    matched = True
                if matched:
                    deps[consumer].add(producer)
                    break
    return deps


def _topo_order_skills(
    skills: list[str], deps: dict[str, set[str]]
) -> list[str]:
    remaining = list(dict.fromkeys(skills))
    ordered: list[str] = []
    while remaining:
        ready = next(
            (s for s in remaining if deps.get(s, set()) <= set(ordered)),
            None,
        )
        if ready is None:
            ready = remaining[0]
        ordered.append(ready)
        remaining.remove(ready)
    return ordered


def _prepare_multi_step_proposal(
    db: Session,
    *,
    project: Project,
    skill: str,
    extraction: ProjectExtraction,
    content: str | None,
    attachments: dict[str, str],
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    artifacts: dict[str, dict[str, Any]],
    memory_ctx: dict[str, Any],
    settings: Settings,
    provider: LLMProvider | None,
    notes: list[str],
) -> dict[str, Any]:
    """Create a task and full validated proposal for one multi-intent step."""
    contract = registry.get(skill)
    task = Task(
        project_id=project.id,
        title=(content or skill).strip()[:80] or skill,
        analysis_type=skill,
        state="understanding",
    )
    db.add(task)
    db.flush()
    db.refresh(task)
    local_notes = list(notes)
    trusted, _ = _trusted_artifact_map(db, project.id)
    attachment_paths: dict[str, Path] = {}
    if attachments:
        wanted = {k: v for k, v in attachments.items() if k in contract.inputs}
        if wanted:
            attachment_paths = ensure_allowed_files(wanted, roots)
    _apply_extraction(
        db,
        project=project,
        task=task,
        contract=contract,
        extraction=extraction,
        attachment_paths=attachment_paths,
        roots=roots,
        files=files,
        notes=local_notes,
        trusted=trusted,
    )
    _inherit_project_context(
        db,
        project=project,
        task=task,
        contract=contract,
        roots=roots,
        files=files,
        artifacts=artifacts,
        memory_ctx=memory_ctx,
        notes=local_notes,
    )
    _fill_missing_inputs_with_llm(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        roots=roots,
        provider=provider,
        user_message=content,
        notes=local_notes,
    )
    _derive_group_from_series_matrix(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        user_content=content,
        settings=settings,
        notes=local_notes,
    )
    trusted, _ = _trusted_artifact_map(db, project.id)
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=local_notes,
    )
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, blocked = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=contract,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=local_notes,
        provider=provider,
    )
    if readiness.ready and proposal is not None and not blocked:
        task.state = "awaiting_execution_approval"
        plan_record = _persist_proposal_plan(
            db, project=project, task=task, contract=contract, proposal=proposal
        )
        return {
            "ok": True,
            "task": task,
            "contract": contract,
            "proposal": proposal,
            "plan_record": plan_record or {},
            "notes": local_notes,
        }
    task.state = "interview"
    question = (
        blocked
        or _geo_group_field_question(files, contract, readiness)
        or next_question(contract, readiness)
    )
    return {
        "ok": False,
        "task": task,
        "contract": contract,
        "question": question,
        "missing_fields": list(readiness.missing),
        "notes": local_notes,
    }


def _save_multi_plan(db: Session, project_id: str, plan: dict[str, Any]) -> None:
    # Persist a plain deep copy so JSON-column change detection sees new state.
    snapshot = json.loads(json.dumps(plan, ensure_ascii=False, default=str))
    upsert_project_field(
        db,
        project_id=project_id,
        key=f"{_MULTI_PLAN_PREFIX}{plan['plan_id']}",
        value=snapshot,
        status="user_confirmed",
        source="multi_analysis",
    )


def _multi_plan_public(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "plan_id": plan.get("plan_id"),
        "mode": plan.get("mode"),
        "status": plan.get("status"),
        "order": list(plan.get("order") or []),
        "current_index": plan.get("current_index", 0),
        "steps": [
            {
                "skill": s.get("skill"),
                "depends_on": list(s.get("depends_on") or []),
                "status": s.get("status"),
                "task_id": s.get("task_id"),
                "plan_id": s.get("plan_id"),
                "plan_hash": s.get("plan_hash"),
            }
            for s in (plan.get("steps") or [])
        ],
    }


def _handle_multi_analysis_request(
    db: Session,
    *,
    project: Project,
    content: str | None,
    intents: list[ProjectExtraction],
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    roots: list[str],
    artifacts: dict[str, dict[str, Any]],
    memory_ctx: dict[str, Any],
    settings: Settings,
    provider: LLMProvider | None,
    attachments: dict[str, str],
) -> ProjectChatResult | None:
    ordered: list[str] = []
    by_skill: dict[str, ProjectExtraction] = {}
    for ex in intents:
        if ex.skill and ex.skill in registry and ex.skill not in by_skill:
            by_skill[ex.skill] = ex
            ordered.append(ex.skill)
    if len(ordered) < 2:
        return None

    deps = _skill_dependency_map(ordered, registry)
    mode = "parallel" if all(not ds for ds in deps.values()) else "sequential"
    order = ordered if mode == "parallel" else _topo_order_skills(ordered, deps)

    coordinator = Task(
        project_id=project.id,
        title=f"多技能分析：{', '.join(order)}"[:80],
        analysis_type="multi_analysis",
        state="executing",
    )
    db.add(coordinator)
    db.flush()
    db.refresh(coordinator)
    plan_id = f"multi-{uuid.uuid4().hex[:10]}"
    plan: dict[str, Any] = {
        "plan_id": plan_id,
        "coordinator_task_id": coordinator.id,
        "mode": mode,
        "request": content or "",
        "order": order,
        "current_index": 0,
        "status": "pending_approval",
        "steps": [
            {
                "step_id": skill,
                "skill": skill,
                "depends_on": sorted(deps.get(skill, set())),
                "status": "pending",
                "task_id": None,
                "plan_id": None,
                "plan_hash": None,
            }
            for skill in order
        ],
    }
    notes: list[str] = []

    if mode == "parallel":
        step_infos: list[tuple[int, str, ProjectExtraction, dict[str, Any]]] = []
        for idx, skill in enumerate(order):
            info = _prepare_multi_step_proposal(
                db,
                project=project,
                skill=skill,
                extraction=by_skill[skill],
                content=content,
                attachments=attachments,
                registry=registry,
                files=files,
                roots=roots,
                artifacts=artifacts,
                memory_ctx=memory_ctx,
                settings=settings,
                provider=provider,
                notes=notes,
            )
            if not info["ok"]:
                plan["status"] = "needs_input"
                plan["steps"][idx].update(
                    {"task_id": info["task"].id, "status": "needs_input"}
                )
                plan["steps"][idx]["plan_id"] = None
                _save_multi_plan(db, project.id, plan)
                upsert_project_field(
                    db, project_id=project.id, key=f"multi_plan_for_step:{info['task'].id}",
                    value=plan_id,
                )
                upsert_project_field(
                    db, project_id=project.id, key="pending_task_id", value=info["task"].id,
                )
                upsert_project_field(
                    db, project_id=project.id, key="pending_skill", value=skill,
                )
                question = f"并行多技能计划需要补充 {skill} 的输入：\n{info['question']}"
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=info["task"].id,
                    role="agent",
                    message_type="question",
                    content=question,
                    payload={"intent": "run_multi_analysis", "multi_analysis": _multi_plan_public(plan)},
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state="interview",
                    intent="run_multi_analysis",
                    action="message",
                    skill=skill,
                    task_id=info["task"].id,
                    assistant=assistant,
                    question=question,
                    missing_fields=info.get("missing_fields") or [],
                    context=list_project_context(db, project.id),
                )
            rec = info["plan_record"] or {}
            plan["steps"][idx].update(
                {
                    "task_id": info["task"].id,
                    "plan_id": rec.get("plan_id"),
                    "plan_hash": rec.get("plan_hash"),
                    "inputs": dict(info["proposal"].get("inputs") or {}),
                    "params": dict(info["proposal"].get("params") or {}),
                    "status": "awaiting_approval",
                }
            )
            upsert_project_field(
                db, project_id=project.id, key=f"multi_plan_for_step:{info['task'].id}",
                value=plan_id,
            )
            step_infos.append((idx, skill, by_skill[skill], info))

        coordinator.state = "awaiting_execution_approval"
        plan["status"] = "awaiting_approval"
        _save_multi_plan(db, project.id, plan)
        upsert_project_field(
            db, project_id=project.id, key="pending_task_id", value=coordinator.id,
        )
        upsert_project_field(
            db, project_id=project.id, key="pending_skill", value=_MULTI_SKILL_MARKER,
        )
        upsert_project_field(
            db, project_id=project.id,
            key=f"multi_plan_for_coordinator:{coordinator.id}", value=plan_id,
        )
        card_parts = [
            f"检测到 {len(order)} 个无依赖关系的分析请求，将启动 **Subagent 并行模式**：",
            "并行步骤：" + "、".join(order),
            "确认后将同时启动对应子代理独立执行，任何一个失败不会影响其他子代理。",
        ]
        combined_steps = []
        for idx, skill, _ex, info in step_infos:
            card_parts.append(
                f"\n--- 子代理 {idx + 1}/{len(order)}：{skill} ---\n"
                + _proposal_text(info["proposal"], info["contract"].description)
            )
            combined_steps.append(
                {
                    "skill": skill,
                    "task_id": info["task"].id,
                    "plan_id": (info["plan_record"] or {}).get("plan_id"),
                    "plan_hash": (info["plan_record"] or {}).get("plan_hash"),
                    "proposal": info["proposal"],
                }
            )
        card_parts.append("\n输入 确认 / y 同时启动全部子代理；或输入取消。")
        card_text = "\n".join(card_parts)
        proposal_card = {
            "skill": "multi_analysis",
            "multi_analysis": _multi_plan_public(plan),
            "mode": "parallel",
            "plan_id": plan_id,
            "steps": combined_steps,
            "plan_card": card_text,
        }
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=coordinator.id,
            role="agent",
            message_type="approval_request",
            content=card_text,
            payload={
                "intent": "run_multi_analysis",
                "multi_analysis": _multi_plan_public(plan),
                "proposal": proposal_card,
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="awaiting_execution_approval",
            intent="run_multi_analysis",
            action="message",
            skill="multi_analysis",
            task_id=coordinator.id,
            assistant=assistant,
            proposal=proposal_card,
            context=list_project_context(db, project.id),
            note=f"multi-analysis plan {plan_id} mode=parallel steps={','.join(order)}",
        )

    # --- dependency chain: sequential, one confirmation per step ---
    first_skill = order[0]
    info = _prepare_multi_step_proposal(
        db,
        project=project,
        skill=first_skill,
        extraction=by_skill[first_skill],
        content=content,
        attachments=attachments,
        registry=registry,
        files=files,
        roots=roots,
        artifacts=artifacts,
        memory_ctx=memory_ctx,
        settings=settings,
        provider=provider,
        notes=notes,
    )
    plan["steps"][0].update(
        {
            "task_id": info["task"].id,
            "plan_id": (info.get("plan_record") or {}).get("plan_id"),
            "plan_hash": (info.get("plan_record") or {}).get("plan_hash"),
            "status": "awaiting_approval" if info["ok"] else "needs_input",
        }
    )
    _save_multi_plan(db, project.id, plan)
    upsert_project_field(
        db, project_id=project.id, key=f"multi_plan_for_step:{info['task'].id}",
        value=plan_id,
    )
    upsert_project_field(
        db, project_id=project.id, key=f"multi_plan_for_coordinator:{coordinator.id}",
        value=plan_id,
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_task_id", value=info["task"].id,
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_skill", value=first_skill,
    )
    if not info["ok"]:
        coordinator.state = "interview"
        plan["status"] = "needs_input"
        _save_multi_plan(db, project.id, plan)
        question = f"多技能顺序分析第 1/{len(order)} 步（{first_skill}）需要补充信息：\n{info['question']}"
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=info["task"].id,
            role="agent",
            message_type="question",
            content=question,
            payload={"intent": "run_multi_analysis", "multi_analysis": _multi_plan_public(plan)},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="interview",
            intent="run_multi_analysis",
            action="message",
            skill=first_skill,
            task_id=info["task"].id,
            assistant=assistant,
            question=question,
            missing_fields=info.get("missing_fields") or [],
            context=list_project_context(db, project.id),
        )
    coordinator.state = "executing"
    plan["status"] = "awaiting_step_approval"
    _save_multi_plan(db, project.id, plan)
    intro = (
        f"检测到 {len(order)} 个存在依赖关系的分析请求，将按顺序逐个分析；"
        "**每一步启动前都会请你确认**。\n"
        f"执行顺序：{' → '.join(order)}\n"
        f"当前第 1/{len(order)} 步：{first_skill}\n\n"
        + _proposal_text(info["proposal"], info["contract"].description)
        + f"\n\n输入 确认 / y 执行第 1/{len(order)} 步；完成后会自动准备下一步并再次请你确认。"
    )
    proposal = dict(info["proposal"])
    proposal["multi_analysis"] = _multi_plan_public(plan)
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=info["task"].id,
        role="agent",
        message_type="approval_request",
        content=intro,
        payload={
            "intent": "run_multi_analysis",
            "multi_analysis": _multi_plan_public(plan),
            "proposal": proposal,
            **(
                {
                    "plan_id": (info.get("plan_record") or {}).get("plan_id"),
                    "plan_hash": (info.get("plan_record") or {}).get("plan_hash"),
                }
                if info.get("plan_record")
                else {}
            ),
        },
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state="awaiting_execution_approval",
        intent="run_multi_analysis",
        action="message",
        skill=first_skill,
        task_id=info["task"].id,
        assistant=assistant,
        proposal=proposal,
        context=list_project_context(db, project.id),
        note=f"multi-analysis plan {plan_id} mode=sequential order={'->'.join(order)}",
    )


def _handle_multi_confirm(
    db: Session,
    *,
    project: Project,
    task: Task,
    pending: dict[str, Any],
    registry: SkillRegistry,
    settings: Settings,
    user_msg: ProjectMessage | None,
) -> ProjectChatResult:
    """Confirm handler for parallel independent subagents."""
    plan_id = get_project_value(
        db, project.id, f"multi_plan_for_coordinator:{task.id}"
    )
    plan = (
        get_project_value(db, project.id, f"{_MULTI_PLAN_PREFIX}{plan_id}")
        if isinstance(plan_id, str)
        else None
    )
    plan = copy.deepcopy(plan) if isinstance(plan, dict) else plan
    if not isinstance(plan, dict):
        clear_pending_proposal(db, project.id)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="error",
            content="多技能并行计划状态丢失，请重新发送分析请求。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="failed",
            intent="run_multi_analysis",
            action="confirm",
            skill="multi_analysis",
            task_id=task.id,
            assistant=assistant,
            context=list_project_context(db, project.id),
        )

    approved_steps: list[dict[str, Any]] = []
    for step in plan.get("steps") or []:
        step_task_id = step.get("task_id")
        step_task = db.get(Task, step_task_id) if step_task_id else None
        contract = registry.get(step["skill"])
        if step_task is None:
            continue
        plan_rec = load_pending_plan_record(db, project.id, step_task.id)
        snapshot = plan_rec.get("snapshot") if isinstance(plan_rec, dict) else None
        if not isinstance(snapshot, dict) or not snapshot_integrity_ok(
            snapshot,
            recorded_hash=plan_rec.get("plan_hash"),
        ):
            step["status"] = "failed"
            step["error"] = "plan snapshot missing or tampered"
            continue
        approval = approve_plan(
            db,
            plan_id=plan_rec.get("plan_id"),
            task=step_task,
            snapshot=snapshot,
            approved_by="user",
            comment=f"parallel subagent plan_hash={snapshot.get('plan_hash')}",
            approval_type="plan",
        )
        upsert_project_field(
            db, project_id=project.id, key=f"task_approval_id:{step_task.id}",
            value=approval.id, status="user_confirmed", source="multi_analysis",
        )
        delete_project_field(db, project.id, f"pending_plan_record:{step_task.id}")
        step_task.state = "executing"
        approved_steps.append(
            {
                "step": step,
                "task_id": step_task.id,
                "skill": step["skill"],
                "contract": contract,
                "snapshot": snapshot,
                "plan_id": plan_rec.get("plan_id"),
                "approval_id": approval.id,
            }
        )
    clear_pending_proposal(db, project.id)
    task.state = "executing"
    db.commit()

    if not approved_steps:
        plan["status"] = "failed"
        _save_multi_plan(db, project.id, plan)
        assistant = add_project_message(
            db, project_id=project.id, task_id=task.id, role="agent",
            message_type="error", content="多技能并行计划没有可执行的步骤（计划快照缺失或被修改）。",
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id, state="failed", intent="run_multi_analysis",
            action="confirm", skill="multi_analysis", task_id=task.id,
            assistant=assistant, context=list_project_context(db, project.id),
        )

    from contextlib import nullcontext

    from bioa.jobs import start_background_turn, wait_for_job

    cfg = settings
    user_msg_id = user_msg.id if user_msg is not None else None

    def _make_sender(
        *,
        step_task_id: str,
        skill: str,
        snapshot: dict[str, Any],
        plan_id_value: str | None,
        approval_id: str | None,
    ):
        def _sender(
            project_id: str,
            *,
            content: str | None = None,
            action: str = "confirm",
            attachments: dict[str, str] | None = None,
            explicit_skill: str | None = None,
            settings: Any | None = None,
            llm: Any | None = None,
            progress: Callable[[dict[str, Any]], None] | None = None,
            cancel_event: Any | None = None,
        ) -> ProjectChatResult:
            from bioa.agent.progress import progress_scope
            from bioa.core.cancellation import cancellation_scope
            from bioa.db import base as db_base_local

            with db_base_local.SessionLocal() as wdb:
                wproject = wdb.get(Project, project_id)
                wtask = wdb.get(Task, step_task_id)
                wcontract = registry.get(skill)
                p_ctx = progress_scope(progress) if progress is not None else nullcontext()
                c_ctx = (
                    cancellation_scope(cancel_event)
                    if cancel_event is not None
                    else nullcontext()
                )
                with p_ctx, c_ctx:
                    return _execute_task(
                        wdb,
                        project=wproject,
                        task=wtask,
                        contract=wcontract,
                        settings=settings or cfg,
                        llm=None,
                        user_msg=SimpleNamespace(id=user_msg_id),
                        user_content=content,
                        intent="confirm",
                        extraction_degraded=False,
                        note=f"parallel subagent step {skill}",
                        approved_snapshot=snapshot,
                        plan_id=plan_id_value,
                        approval_id=approval_id,
                    )

        return _sender

    job_items: list[tuple[dict[str, Any], str]] = []
    for item in approved_steps:
        sender = _make_sender(
            step_task_id=item["task_id"],
            skill=item["skill"],
            snapshot=item["snapshot"],
            plan_id_value=item["plan_id"],
            approval_id=item["approval_id"],
        )
        job = start_background_turn(
            project.id,
            content="子代理并行执行",
            action="confirm",
            settings=settings,
            llm=None,
            label=f"Subagent: {item['skill']}",
            skill=item["skill"],
            send_fn=sender,
        )
        job_items.append((item, job.job_id))

    results_payload: list[dict[str, Any]] = []
    all_artifacts: list[dict[str, Any]] = []
    lines = [
        f"已完成多技能并行分析（Subagent 模式，共 {len(job_items)} 个子代理）："
    ]
    n_succeeded = 0
    for item, job_id in job_items:
        final_job = wait_for_job(job_id)
        res = getattr(final_job, "result", None) if final_job is not None else None
        state = getattr(res, "state", None) if res is not None else None
        succeeded = state == "completed" and bool(
            (res.execution or {}).get("ok", True) if isinstance(res.execution, dict) else True
        )
        if succeeded:
            n_succeeded += 1
        step = item["step"]
        step["status"] = "completed" if succeeded else "failed"
        if res is not None and isinstance(res.execution, dict):
            execution = dict(res.execution)
            step["result_id"] = execution.get("result_id")
            step["run_id"] = execution.get("run_id")
            step["summary"] = execution.get("summary")
            item_artifacts = list(res.artifacts or [])
            all_artifacts.extend(item_artifacts)
            results_payload.append(
                {
                    "skill": item["skill"],
                    "task_id": item["task_id"],
                    "status": "completed" if succeeded else "failed",
                    "execution": execution,
                    "artifacts": item_artifacts,
                }
            )
        else:
            err = getattr(final_job, "error", None) if final_job is not None else "job not found"
            step["error"] = err
            results_payload.append(
                {
                    "skill": item["skill"],
                    "task_id": item["task_id"],
                    "status": "failed",
                    "error": err,
                }
            )
        lines.append(
            f"\n【{item['skill']}】{'成功' if succeeded else '失败'}"
        )
        if res is not None and getattr(res, "assistant", None) is not None:
            lines.append(str(res.assistant.content or ""))
        elif state is None:
            lines.append(f"错误：{step.get('error')}")

    all_ok = n_succeeded == len(job_items)
    plan["status"] = "completed" if all_ok else ("partial" if n_succeeded else "failed")
    _save_multi_plan(db, project.id, plan)
    task.state = "completed" if n_succeeded else "failed"
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="result" if n_succeeded else "error",
        content="\n".join(lines),
        payload={
            "intent": "run_multi_analysis",
            "mode": "parallel",
            "multi_analysis": _multi_plan_public(plan),
            "steps": results_payload,
            "artifacts": all_artifacts,
        },
    )
    db.commit()
    execution_payload = {
        "ok": bool(n_succeeded),
        "skill": "multi_analysis",
        "mode": "parallel",
        "plan_id": plan["plan_id"],
        "summary": {
            "n_steps": len(job_items),
            "n_succeeded": n_succeeded,
            "skills": [item["skill"] for item, _ in job_items],
        },
        "steps": results_payload,
        "artifacts": all_artifacts,
    }
    return ProjectChatResult(
        project_id=project.id,
        state="completed" if n_succeeded else "failed",
        intent="run_multi_analysis",
        action="confirm",
        skill="multi_analysis",
        task_id=task.id,
        assistant=assistant,
        context=list_project_context(db, project.id),
        execution=execution_payload,
        artifacts=all_artifacts,
        note=f"multi-analysis plan {plan['plan_id']} mode=parallel finished: {n_succeeded}/{len(job_items)} succeeded",
    )


def _maybe_advance_multi_plan(
    db: Session,
    *,
    project: Project,
    result: ProjectChatResult,
    registry: SkillRegistry,
    settings: Settings,
    provider: LLMProvider | None,
) -> ProjectChatResult:
    """After a sequential multi-analysis step completes, propose the next step."""
    task_id = result.task_id
    if not task_id:
        return result
    plan_id = get_project_value(db, project.id, f"multi_plan_for_step:{task_id}")
    if not isinstance(plan_id, str) or not plan_id:
        return result
    plan = get_project_value(db, project.id, f"{_MULTI_PLAN_PREFIX}{plan_id}")
    plan = copy.deepcopy(plan) if isinstance(plan, dict) else plan
    if not isinstance(plan, dict) or plan.get("mode") != "sequential":
        return result
    steps = plan.get("steps") or []
    idx = next(
        (i for i, s in enumerate(steps) if s.get("task_id") == task_id), None
    )
    if idx is None:
        return result
    steps[idx]["status"] = result.state
    ex = result.execution if isinstance(result.execution, dict) else {}
    if ex:
        steps[idx]["result_id"] = ex.get("result_id")
        steps[idx]["run_id"] = ex.get("run_id")
        steps[idx]["summary"] = ex.get("summary")
    if result.state != "completed":
        plan["status"] = "failed" if result.state == "failed" else "paused"
        _save_multi_plan(db, project.id, plan)
        return result
    next_idx = idx + 1
    total = len(steps)
    previous_text = str(getattr(result.assistant, "content", "") or "")
    if next_idx >= total:
        plan["status"] = "completed"
        _save_multi_plan(db, project.id, plan)
        content = (
            previous_text
            + f"\n\n---\n顺序多技能分析已全部完成（共 {total} 步）："
            + " → ".join(plan.get("order") or [])
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=result.task_id,
            role="agent",
            message_type="result",
            content=content,
            payload={
                "intent": "run_multi_analysis",
                "multi_analysis": _multi_plan_public(plan),
            },
        )
        db.commit()
        result.assistant = assistant
        result.state = "completed"
        result.intent = "run_multi_analysis"
        result.note = _join_notes(result.note, f"multi-analysis plan {plan_id} completed")
        return result

    next_skill = plan["order"][next_idx]
    roots = _project_roots(project, settings)
    files = discover_project_files(db, project, roots)
    artifacts = artifact_catalog(db, project.id)
    files = _augment_files_with_artifacts(files, artifacts)
    memory_ctx = {row.field_key: row for row in list_project_context(db, project.id)}
    extraction = rule_project_extraction(
        plan.get("request") or "",
        registry=registry,
        pending=None,
        last_skill=steps[idx].get("skill"),
        files=files,
        explicit_skill=next_skill,
    )
    extraction.intent = "run_analysis"
    notes: list[str] = []
    info = _prepare_multi_step_proposal(
        db,
        project=project,
        skill=next_skill,
        extraction=extraction,
        content=plan.get("request"),
        attachments={},
        registry=registry,
        files=files,
        roots=roots,
        artifacts=artifacts,
        memory_ctx=memory_ctx,
        settings=settings,
        provider=provider,
        notes=notes,
    )
    steps[next_idx].update(
        {
            "task_id": info["task"].id,
            "plan_id": (info.get("plan_record") or {}).get("plan_id"),
            "plan_hash": (info.get("plan_record") or {}).get("plan_hash"),
            "status": "awaiting_approval" if info["ok"] else "needs_input",
        }
    )
    plan["current_index"] = next_idx
    _save_multi_plan(db, project.id, plan)
    upsert_project_field(
        db, project_id=project.id, key=f"multi_plan_for_step:{info['task'].id}",
        value=plan_id,
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_task_id", value=info["task"].id,
    )
    upsert_project_field(
        db, project_id=project.id, key="pending_skill", value=next_skill,
    )
    if not info["ok"]:
        plan["status"] = "needs_input"
        _save_multi_plan(db, project.id, plan)
        question = (
            previous_text
            + f"\n\n---\n顺序多技能分析第 {next_idx + 1}/{total} 步（{next_skill}）需要补充信息：\n"
            + str(info["question"])
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=info["task"].id,
            role="agent",
            message_type="question",
            content=question,
            payload={"intent": "run_multi_analysis", "multi_analysis": _multi_plan_public(plan)},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="interview",
            intent="run_multi_analysis",
            action="confirm",
            skill=next_skill,
            task_id=info["task"].id,
            assistant=assistant,
            question=str(info["question"]),
            missing_fields=info.get("missing_fields") or [],
            context=list_project_context(db, project.id),
            execution=result.execution,
            artifacts=result.artifacts,
            degraded=result.degraded,
            note=_join_notes(result.note, f"multi-analysis step {next_idx + 1}/{total} needs input"),
        )
    plan["status"] = "awaiting_step_approval"
    _save_multi_plan(db, project.id, plan)
    card = (
        previous_text
        + f"\n\n---\n顺序多技能分析：已完成第 {idx + 1}/{total} 步（{steps[idx].get('skill')}）。\n"
        + f"下一步（第 {next_idx + 1}/{total} 步）：{next_skill}\n\n"
        + _proposal_text(info["proposal"], info["contract"].description)
        + "\n\n输入 确认 / y 执行该步骤（每一步启动前都会请你确认）。"
    )
    proposal = dict(info["proposal"])
    proposal["multi_analysis"] = _multi_plan_public(plan)
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=info["task"].id,
        role="agent",
        message_type="approval_request",
        content=card,
        payload={
            "intent": "run_multi_analysis",
            "multi_analysis": _multi_plan_public(plan),
            "proposal": proposal,
            **(
                {
                    "plan_id": (info.get("plan_record") or {}).get("plan_id"),
                    "plan_hash": (info.get("plan_record") or {}).get("plan_hash"),
                }
                if info.get("plan_record")
                else {}
            ),
        },
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state="awaiting_execution_approval",
        intent="run_multi_analysis",
        action="confirm",
        skill=next_skill,
        task_id=info["task"].id,
        assistant=assistant,
        proposal=proposal,
        context=list_project_context(db, project.id),
        execution=result.execution,
        artifacts=result.artifacts,
        outcome=result.outcome,
        degraded=result.degraded,
        note=_join_notes(
            result.note,
            f"multi-analysis step {next_idx + 1}/{total} proposed: {next_skill}",
        ),
    )


def _collect_multi_intents(
    content: str | None,
    extraction: ProjectExtraction,
    *,
    registry: SkillRegistry,
    files: list[dict[str, Any]],
    last_skill: str | None,
) -> list[ProjectExtraction]:
    """Merge LLM multiple tool calls with deterministic multi-clause routing."""
    by_skill: dict[str, ProjectExtraction] = {}
    for ex in [extraction, *(extraction.additional or [])]:
        if ex.skill and ex.skill in registry and ex.skill not in by_skill:
            by_skill[ex.skill] = ex
    detected = detect_multi_skill_intents(
        content, registry=registry, files=files, last_skill=last_skill
    )
    if len(detected) >= 2:
        out: list[ProjectExtraction] = []
        seen: set[str] = set()
        for ex in detected:
            if not ex.skill or ex.skill in seen:
                continue
            seen.add(ex.skill)
            out.append(by_skill.get(ex.skill, ex))
        return out if len(out) >= 2 else []
    if len(by_skill) >= 2:
        return list(by_skill.values())
    return []


def _handle_project_chat_impl(
    db: Session,
    project: Project,
    *,
    content: str | None,
    action: str,
    attachments: dict[str, str],
    explicit_skill: str | None,
    settings: Settings,
    llm: LLMProvider | None,
) -> ProjectChatResult:
    if action not in VALID_ACTIONS:
        raise ValueError(f"invalid action {action!r}")
    emit_progress(
        "understand",
        "理解需求",
        detail=(
            "确认并执行待确认方案"
            if action == "confirm"
            else "取消待确认方案"
            if action == "cancel"
            else "读取请求"
        ),
    )

    registry = discover(settings.skills_dir, extra_dirs=[getattr(settings, "community_skills_dir", "")])
    if explicit_skill is not None and explicit_skill not in registry:
        raise ValueError(
            f"未知技能 {explicit_skill!r}；可用技能：{', '.join(registry.names())}"
        )
    extra_roots = list(settings.allowed_root_list())
    if attachments:
        # Explicitly attached files are authorized for this turn even when the
        # project has no confirmed data directory (CLI ``--attach`` workflow).
        for raw in attachments.values():
            candidate = Path(raw).expanduser()
            if candidate.is_file():
                extra_roots.append(str(candidate.resolve()))
    roots = _project_roots(project, settings, extra_roots)
    # Migrate legacy installation-workspace outputs into the project folder
    # before loading artifacts/memory so every downstream view sees new paths.
    legacy_outputs = Path(settings.data_dir) / "workspaces" / project.id / "outputs"
    if legacy_outputs.is_dir():
        target_root = resolve_output_root(db, project, settings, create=True)
        if target_root is not None:
            try:
                migrate_project_outputs(db, project.id, settings.data_dir, target_root)
            except Exception:  # pragma: no cover - migration must not block chat
                logger.exception("failed to migrate legacy project outputs")
    files = discover_project_files(db, project, roots)
    artifacts = artifact_catalog(db, project.id)
    files = _augment_files_with_artifacts(files, artifacts)
    if project.data_root:
        emit_progress(
            "discover",
            "扫描工作目录",
            detail=(
                f"发现 {len(files)} 个数据文件"
                if files
                else "目录中未发现支持的数据文件"
            ),
        )
    else:
        emit_progress("discover", "等待工作目录", detail="可直接在对话中给出数据路径")
    memory = memory_snapshot(db, project.id)
    pending = pending_proposal(db, project.id)
    memory_ctx = {
        row.field_key: row for row in list_project_context(db, project.id)
    }
    recent = [
        {"role": msg.role, "content": (msg.content or "")[:2000]}
        for msg in list_project_messages(db, project.id, limit=40)
    ]

    cancel_requested = action == "cancel" or (
        action == "message" and not attachments and is_cancel(content)
    )
    user_content = content if content is not None else (
        "(confirm)" if action == "confirm" else "(cancel)" if action == "cancel" else ""
    )
    user_msg = add_project_message(
        db,
        project_id=project.id,
        task_id=pending["task_id"] if pending else None,
        role="user",
        message_type="text",
        content=user_content,
    )

    if cancel_requested:
        from bioa.agent.visualization_flow import PENDING_VISUALIZATION_CLARIFICATION_KEY

        had_viz_pending = (
            get_project_value(db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY)
            is not None
        )
        delete_project_field(db, project.id, PENDING_VISUALIZATION_CLARIFICATION_KEY)
        _cancel_pending(db, project.id, pending)
        if pending is not None:
            cancel_text = "已取消待确认的分析方案。"
        elif had_viz_pending:
            cancel_text = "已取消待处理的图表澄清。"
        else:
            cancel_text = "当前没有待确认的分析方案。"
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="text",
            content=cancel_text,
            payload={"intent": "cancel"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="cancelled" if (pending or had_viz_pending) else "idle",
            intent="cancel",
            action="cancel",
            skill=(None if pending.get("workflow") else pending["skill"]) if pending else None,
            task_id=pending["task_id"] if pending else None,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=False,
        )

    # --- explicit R runtime installation/help request --------------------
    if action == "message" and content and detect_r_runtime_request(content):
        return _handle_r_runtime_request(
            db,
            project,
            pending=pending,
            content=content,
            settings=settings,
        )

    # --- explicit R package installation request -------------------------
    if action == "message" and content:
        detected_packages = detect_r_package_request(content)
        if detected_packages is not None:
            return _handle_r_package_install(
                db,
                project,
                pending=pending,
                packages=detected_packages,
                note="deterministic R package install request",
            )

    # --- skill usage / data-preparation guidance --------------------------
    if action == "message" and content and not attachments:
        from bioa.agent.memory import get_project_value as _get_project_value

        guided_skill = _get_project_value(db, project.id, "last_skill_guide")
        if not isinstance(guided_skill, str) or guided_skill not in registry:
            guided_skill = None
        fallback_skill = (
            pending["skill"]
            if pending and pending.get("skill") in registry
            else (memory.get("last_skill") if memory.get("last_skill") in registry else None)
        ) or guided_skill
        guide_query = detect_skill_guide_query(
            content,
            registry,
            default_skill=explicit_skill or fallback_skill,
        )
        if guide_query is not None:
            if guide_query.kind == "catalog":
                reply = format_skill_catalog(registry)
                payload = {"intent": "skill_help", "kind": "catalog"}
                guide_skill = None
                guide_note = "deterministic skill catalog"
            else:
                contract = registry.get(guide_query.skill)
                reply = format_skill_guide(
                    contract,
                    data_root=project.data_root,
                    files=files,
                )
                payload = {
                    "intent": "skill_help",
                    "kind": "guide",
                    "skill": contract.name,
                }
                guide_skill = contract.name
                guide_note = f"deterministic skill usage guide: {contract.name}"
                upsert_project_field(
                    db,
                    project_id=project.id,
                    key="last_skill_guide",
                    value=contract.name,
                    status="agent_inferred",
                    source="skill_guide",
                )
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="text",
                content=reply,
                payload=payload,
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=pending["state"] if pending else "idle",
                intent="skill_help",
                action=action,
                skill=guide_skill,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                context=list_project_context(db, project.id),
                degraded=False,
                note=guide_note,
            )

    # --- professional analysis report request -----------------------------
    if action == "message" and content:
        from bioa.presentation.professional_report import detect_report_request

        if detect_report_request(content):
            return _handle_report_request(
                db,
                project,
                pending=pending,
                content=content,
                settings=settings,
                llm=llm,
            )

    # --- terminal image display request -----------------------------------
    if (
        action == "message"
        and content
        and not attachments
        and requests_terminal_image_view(content)
        and not _is_visualization_control_message(db, project.id, content)
    ):
        return _handle_terminal_image_view(
            db,
            project,
            pending=pending,
            content=content,
            settings=settings,
            roots=roots,
        )

    # --- conversational output-directory instruction ---------------------
    output_candidate = (
        _find_output_dir_candidate(content, base_dir=project.data_root)
        if action == "message" and content and not attachments
        else None
    )
    if output_candidate is not None:
        try:
            resolved_output = _activate_output_dir(
                db, project, output_candidate.resolved, source="user_text"
            )
        except Exception as exc:
            question = f"输出目录设置失败：{exc}"
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": ["output_dir"]},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=pending["state"] if pending else "idle",
                intent="set_output_dir",
                action=action,
                skill=pending["skill"] if pending else None,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                question=question,
                missing_fields=["output_dir"],
                context=list_project_context(db, project.id),
                note=f"invalid output_dir candidate: {output_candidate.resolved}",
            )
        if _is_output_dir_only_message(content, output_candidate.raw):
            reply = (
                f"已设置分析结果输出目录：{resolved_output}。\n"
                "所有技能的分析结果都会直接写入该目录（不再按技能创建单独文件夹）。"
            )
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="text",
                content=reply,
                payload={
                    "intent": "set_output_dir",
                    "output_dir": resolved_output,
                },
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=pending["state"] if pending else "idle",
                intent="set_output_dir",
                action=action,
                skill=pending["skill"] if pending else None,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                context=list_project_context(db, project.id),
                note=f"output_dir set: {resolved_output}",
            )
        # The same message also contains an analysis request: strip the output
        # path token so it is not mistaken for the data directory, then plan.
        content = _strip_output_dir_phrase(content, output_candidate.raw) or content

    # --- directory switching / creation capability question --------------
    if (
        action == "message"
        and content
        and not attachments
        and _looks_like_directory_capability_question(content)
    ):
        root = project.data_root or "（未设置）"
        reply_lines = [
            "可以切换或新建工作目录：",
            "• 在对话中输入 /cd <目录> 即可切换工作目录（目录不存在时会自动创建），"
            "例如 /cd ~/new_project。",
            "• 也可以直接发送“新建工作目录 <目录名或绝对路径>”。",
            f"当前工作目录：{root}",
        ]
        if pending is not None:
            reply_lines.append("当前待确认的分析方案保持不变，可继续回复“确认”执行。")
        reply = "\n".join(reply_lines)
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=pending["task_id"] if pending else None,
            role="agent",
            message_type="text",
            content=reply,
            payload={
                "intent": "directory_help",
                "data_root": project.data_root,
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=pending["state"] if pending else "idle",
            intent="directory_help",
            action=action,
            skill=pending["skill"] if pending else None,
            task_id=pending["task_id"] if pending else None,
            assistant=assistant,
            context=list_project_context(db, project.id),
            note="deterministic directory capability help",
        )

    # --- conversational data-directory confirmation ---------------------
    create_intent = bool(
        action == "message"
        and content
        and not attachments
        and _wants_create_working_dir(content)
    )
    data_root_candidate = (
        _find_data_root_candidate(
            content,
            base_dir=project.data_root or Path.cwd(),
            allow_create=create_intent,
        )
        if action == "message" and content and not attachments
        else None
    )
    created_root = False
    if (
        data_root_candidate is not None
        and not data_root_candidate.is_dir
        and create_intent
    ):
        candidate_path = Path(data_root_candidate.resolved)
        try:
            if candidate_path.exists() and not candidate_path.is_dir():
                raise ValueError(f"路径不是目录: {candidate_path}")
            candidate_path.mkdir(parents=True, exist_ok=True)
            created_root = True
            data_root_candidate = DataRootCandidate(
                raw=data_root_candidate.raw,
                resolved=str(candidate_path.resolve()),
                is_dir=True,
            )
        except (OSError, ValueError):
            created_root = False
    if data_root_candidate is not None:
        path_only = _is_data_root_only_message(content, data_root_candidate.raw)
        if (
            project.data_root
            and Path(project.data_root).expanduser().is_dir()
            and data_root_candidate.derived_from_file
            and not path_only
            and not create_intent
        ):
            # Mentioning an input/result file must not silently re-bind the
            # project data root (and especially not to BioA_results/).
            data_root_candidate = None
        elif data_root_candidate.is_dir:
            resolved = _activate_data_root(
                db, project, data_root_candidate.resolved, source="user_text"
            )
            roots = _project_roots(project, settings)
            files = discover_project_files(db, project, roots)
            files = _augment_files_with_artifacts(files, artifacts)
            memory = memory_snapshot(db, project.id)
            memory_ctx = {
                row.field_key: row for row in list_project_context(db, project.id)
            }
            if created_root:
                path_prefix = f"已创建并确认工作目录：{resolved}。\n"
                path_note = f"created data_root: {resolved}"
            else:
                path_prefix = f"已确认数据存储路径：{resolved}。\n"
                path_note = f"confirmed data_root: {resolved}"
            if path_only:
                if pending is not None and pending.get("workflow"):
                    wf_task = db.get(Task, pending["task_id"])
                    if wf_task is not None:
                        request_text = get_project_value(
                            db, project.id, f"workflow_request:{wf_task.id}"
                        ) or (content or "")
                        return _continue_workflow_planning(
                            db,
                            project=project,
                            task=wf_task,
                            registry=registry,
                            files=files,
                            roots=roots,
                            settings=settings,
                            provider=(
                                None
                                if llm is None or isinstance(llm, DisabledProvider)
                                else llm
                            ),
                            request_text=request_text,
                            notes=[path_note] if path_note else [],
                        )
                if pending is not None:
                    return _resume_task_after_data_root(
                        db,
                        project=project,
                        pending=pending,
                        registry=registry,
                        files=files,
                        roots=roots,
                        path_prefix=path_prefix,
                        note=path_note,
                        provider=(
                            None
                            if llm is None or isinstance(llm, DisabledProvider)
                            else llm
                        ),
                        settings=settings,
                    )
                file_names = [f["name"] for f in files]
                if file_names:
                    files_text = "发现数据文件：" + "、".join(file_names[:10]) + "。"
                else:
                    files_text = (
                        "目录中暂未发现支持的数据文件"
                        "（.csv/.tsv/.txt/.gmt/.rds/.h5ad/.xlsx）。"
                    )
                reply = (
                    path_prefix
                    + files_text
                    + "请告诉我你想执行的分析（例如“比较 treated 和 control 做差异分析”）。"
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    role="agent",
                    message_type="text",
                    content=reply,
                    payload={
                        "intent": "set_data_root",
                        "data_root": resolved,
                        "files": file_names,
                    },
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state="idle",
                    intent="set_data_root",
                    action="message",
                    skill=None,
                    task_id=None,
                    assistant=assistant,
                    question=reply,
                    context=list_project_context(db, project.id),
                    note=path_note,
                )
            # Otherwise the message contains both a data directory and an
            # analysis request; continue planning with the refreshed files.
        else:
            if (not _has_valid_data_root(project) or pending is not None or path_only):
                task_id = pending["task_id"] if pending else None
                skill_name = pending["skill"] if pending else None
                if task_id:
                    task = db.get(Task, task_id)
                    if task is not None and task.state not in _TERMINAL_STATES:
                        task.state = "interview"
                question = (
                    f"数据存储路径不存在或不是目录：{data_root_candidate.resolved}。"
                    "请提供有效的数据目录绝对路径。"
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task_id,
                    role="agent",
                    message_type="question",
                    content=question,
                    payload={"missing_fields": ["data_root"]},
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state="interview" if pending else "idle",
                    intent="provide_data_root",
                    action="message",
                    skill=skill_name,
                    task_id=task_id,
                    assistant=assistant,
                    missing_fields=["data_root"],
                    question=question,
                    context=list_project_context(db, project.id),
                    note=f"invalid data_root candidate: {data_root_candidate.resolved}",
                )

    # --- direct read-only file inspection --------------------------------
    # "查看 group_table.csv" must read the file and answer with its structure,
    # not be routed to an analysis skill (explore_data etc.).
    if (
        action == "message"
        and content
        and not attachments
        and project.data_root
    ):
        inspection_target = _find_inspection_target(content, files, roots)
        if inspection_target is not None and requests_file_inspection(
            content, has_target=True
        ):
            try:
                preview = preview_file(inspection_target, roots=roots)
                answer = format_file_preview(preview)
                payload = {
                    "intent": "inspect_file",
                    "file": {
                        "path": str(inspection_target),
                        "name": inspection_target.name,
                    },
                    "preview": preview,
                }
                inspect_note = f"inspected file {inspection_target.name}"
            except (OSError, PermissionError) as exc:
                answer = f"无法查看文件 {inspection_target.name}：{exc}"
                payload = {
                    "intent": "inspect_file",
                    "file": {"path": str(inspection_target)},
                }
                inspect_note = f"failed to inspect {inspection_target.name}: {exc}"
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="text",
                content=answer,
                payload=payload,
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=pending["state"] if pending else "idle",
                intent="inspect_file",
                action=action,
                skill=pending["skill"] if pending else None,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                context=list_project_context(db, project.id),
                degraded=False,
                note=inspect_note,
            )

    # --- column-mapping clarification answer in pending task -----------
    if action == "message" and content and not attachments and pending is not None:
        col_state = get_project_value(
            db, project.id, _column_clarification_key(pending["task_id"])
        )
        if isinstance(col_state, dict) and col_state and pending["skill"] in registry:
            state_cols = available_columns_from_state(col_state)
            parsed_reply = parse_column_mapping_text(
                content, available_columns=state_cols or None
            )
            if (
                parsed_reply is not None
                or wants_confirm_column_mapping(content, col_state)
                or wants_clear_column_mapping(content)
            ):
                return _resume_task_after_column_clarification(
                    db,
                    project=project,
                    pending=pending,
                    registry=registry,
                    roots=roots,
                    settings=settings,
                    llm=llm,
                    content=content,
                )

    # --- DataInterviewer clarification answer in pending task -----------
    if action == "message" and content and not attachments:
        data_state = _data_interview_state(db, project.id, pending)
        if data_state is not None:
            return _handle_data_interview_answer_turn(
                db,
                project=project,
                pending=pending,
                state=data_state,
                content=content,
                registry=registry,
                files=files,
                roots=roots,
                artifacts=artifacts,
                memory=memory,
                memory_ctx=memory_ctx,
                settings=settings,
                provider=(
                    None
                    if llm is None or isinstance(llm, DisabledProvider)
                    else llm
                ),
            )

    # --- missing-group mapping answer / attachment for a pending task ----
    if action == "message" and pending is not None and (content or attachments):
        group_result = _try_handle_pending_group_supply(
            db,
            project=project,
            pending=pending,
            content=content,
            attachments=attachments,
            registry=registry,
            roots=roots,
            settings=settings,
            llm=llm,
        )
        if group_result is not None:
            return group_result

    # --- conversational WP2 visualization flow ---------------------------
    if action == "message" and content and not attachments:
        from bioa.agent.visualization_flow import try_handle_visualization_turn

        viz_result = try_handle_visualization_turn(
            db,
            project,
            content=content,
            action=action,
            attachments=attachments,
            settings=settings,
            roots=roots,
            memory_ctx=memory_ctx,
            pending=pending,
        )
        if viz_result is not None:
            return viz_result

    # --- workflow resume / planning triggers ----------------------------
    workflow_provider = (
        None if llm is None or isinstance(llm, DisabledProvider) else llm
    )
    if action == "message" and content and not attachments and explicit_skill is None:
        last_workflow_status = get_project_value(db, project.id, "last_workflow_status")
        if _is_workflow_resume_request(content) or (
            pending is None
            and is_resume_request(
                content,
                registry=registry,
                workflow_status=last_workflow_status
                if isinstance(last_workflow_status, str)
                else None,
            )
        ):
            return _handle_workflow_resume(
                db,
                project=project,
                registry=registry,
                settings=settings,
                user_msg=user_msg,
            )
        if _is_workflow_request(content):
            return _handle_workflow_request(
                db,
                project=project,
                content=content,
                registry=registry,
                files=files,
                roots=roots,
                settings=settings,
                provider=workflow_provider,
                pending=pending,
                explicit_skill=explicit_skill,
            )
    # Continue a pending workflow interview (e.g. missing contrast answer)
    if (
        action == "message"
        and content
        and not attachments
        and pending is not None
        and pending.get("workflow")
        and not is_affirmative(content)
        and not is_negative(content)
    ):
        wf_task = db.get(Task, pending["task_id"])
        if wf_task is not None:
            request_text = get_project_value(
                db, project.id, f"workflow_request:{wf_task.id}"
            ) or ""
            return _continue_workflow_planning(
                db,
                project=project,
                task=wf_task,
                registry=registry,
                files=files,
                roots=roots,
                settings=settings,
                provider=workflow_provider,
                request_text=f"{request_text}\n{content}".strip(),
                notes=[],
            )

    wants_reject = (
        action == "message"
        and not attachments
        and pending is not None
        and is_negative(content)
    )
    if wants_reject:
        task = db.get(Task, pending["task_id"])
        if task is None:
            clear_pending_proposal(db, project.id)
            pending = None
        elif pending.get("workflow"):
            question = (
                "请直接说明要修改的工作流内容或参数（例如“对比改为 treated_vs_control”），"
                "或回复“取消”放弃当前方案。"
            )
            assistant = add_project_message(
                db, project_id=project.id, task_id=task.id, role="agent",
                message_type="question", content=question,
                payload={"missing_fields": [], "workflow": True},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id, state=task.state, intent="run_workflow",
                action=action, skill=_WORKFLOW_LABEL, task_id=task.id,
                assistant=assistant, question=question,
                context=list_project_context(db, project.id),
            )
        else:
            contract = registry.get(pending["skill"])
            trusted, _ = _trusted_artifact_map(db, project.id)
            ctx_map = get_context_map(db, task.id)
            readiness = compute_readiness(
                contract, ctx_map, roots, trusted_paths=trusted
            )
            if (
                not readiness.missing_inputs
                and not readiness.missing_params
                and readiness.inferred_required
            ):
                key = readiness.inferred_required[0]
                row = ctx_map[key]
                value = (row.value_json or {}).get("value")
                upsert_field(
                    db,
                    task_id=task.id,
                    key=key,
                    value=value,
                    status="missing",
                    source="user_text",
                    evidence="user rejected inferred value",
                    is_required=key in set(required_keys(contract)),
                )
                ctx_map = get_context_map(db, task.id)
                readiness = compute_readiness(
                    contract, ctx_map, roots, trusted_paths=trusted
                )
                task.state = "interview"
                question = "好的，已清除该推断值。" + next_question(contract, readiness)
            else:
                task.state = task.state if task.state in _TERMINAL_STATES else "interview"
                question = "请告诉我需要修改哪个参数或输入，以及新的值。"
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": readiness.missing},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=task.state,
                intent="modify_analysis",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=readiness.missing,
                question=question,
                context=list_project_context(db, project.id),
                degraded=False,
            )

    wants_confirm = action == "confirm" or (
        action == "message"
        and not attachments
        and (
            is_affirmative(content)
            or (
                pending is not None
                and is_resume_request(content, pending=pending, registry=registry)
            )
        )
    )

    if wants_confirm:
        if pending is None:
            assistant = add_project_message(
                db,
                project_id=project.id,
                role="agent",
                message_type="text",
                content="当前没有待确认的分析方案。请先描述你想做的分析。",
                payload={"intent": "confirm"},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="idle",
                intent="confirm",
                action=action,
                skill=None,
                task_id=None,
                assistant=assistant,
                context=list_project_context(db, project.id),
            )
        task = db.get(Task, pending["task_id"])
        if task is None:
            clear_pending_proposal(db, project.id)
            assistant = add_project_message(
                db,
                project_id=project.id,
                role="agent",
                message_type="error",
                content="待确认的任务不存在，已清除待确认状态。",
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="idle",
                intent="confirm",
                action=action,
                skill=None,
                task_id=None,
                assistant=assistant,
                context=list_project_context(db, project.id),
            )
        if pending.get("workflow") or pending.get("skill") == _WORKFLOW_SKILL_MARKER:
            return _handle_workflow_confirm(
                db,
                project=project,
                task=task,
                pending=pending,
                registry=registry,
                files=files,
                roots=roots,
                settings=settings,
                provider=(
                    None
                    if llm is None or isinstance(llm, DisabledProvider)
                    else llm
                ),
                user_msg=user_msg,
            )
        if pending.get("skill") == _MULTI_SKILL_MARKER:
            return _handle_multi_confirm(
                db,
                project=project,
                task=task,
                pending=pending,
                registry=registry,
                settings=settings,
                user_msg=user_msg,
            )
        contract = registry.get(pending["skill"])
        trusted, _ = _trusted_artifact_map(db, project.id)
        ctx_map = get_context_map(db, task.id)
        readiness = compute_readiness(
            contract, ctx_map, roots, trusted_paths=trusted
        )
        if (
            not _has_valid_data_root(project)
            and not readiness.ready
            and contract.inputs
            and not _inputs_satisfied(contract, ctx_map)
        ):
            task.state = "interview"
            upsert_project_field(
                db,
                project_id=project.id,
                key="pending_task_id",
                value=task.id,
                status="user_confirmed",
                source="agent",
            )
            upsert_project_field(
                db,
                project_id=project.id,
                key="pending_skill",
                value=contract.name,
                status="user_confirmed",
                source="agent",
            )
            question = _DATA_ROOT_QUESTION
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": ["data_root"]},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="interview",
                intent="confirm",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=["data_root"],
                question=question,
                context=list_project_context(db, project.id),
                degraded=False,
            )
        # Allow "yes" to confirm the first inferred required field, but never
        # execute directly: after confirming the field the user must still see
        # and approve the full proposal (inputs, params, defaults, adaptation).
        confirmed_inferred_key: str | None = None
        if (
            not readiness.ready
            and action == "message"
            and not readiness.missing_inputs
            and not readiness.missing_params
            and readiness.inferred_required
        ):
            key = readiness.inferred_required[0]
            row = ctx_map[key]
            value = (row.value_json or {}).get("value")
            required = set(required_keys(contract))
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=value,
                status="user_confirmed",
                source="user_text",
                evidence="user confirmed in interview",
                is_required=key in required,
            )
            confirmed_inferred_key = key
            ctx_map = get_context_map(db, task.id)
            readiness = compute_readiness(
                contract, ctx_map, roots, trusted_paths=trusted
            )
        if not readiness.ready:
            task.state = "interview"
    
            question = _with_missing_group_hint(
                contract, readiness, next_question(contract, readiness)
            )
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": readiness.missing},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=task.state,
                intent="confirm",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=readiness.missing,
                question=question,
                context=list_project_context(db, project.id),
                degraded=False,
            )
        blocked_question = validate_contrast_against_group(
            contract, readiness.inputs, readiness.params
        )
        if blocked_question:
            task.state = "interview"
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="question",
                content=blocked_question,
                payload={"missing_fields": [], "adaptation_blocked": True},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state=task.state,
                intent="confirm",
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                missing_fields=[],
                question=blocked_question,
                context=list_project_context(db, project.id),
                degraded=False,
            )
        if confirmed_inferred_key is not None and readiness.ready:
            turn_notes: list[str] = [
                f"confirmed inferred {confirmed_inferred_key}="
                f"{readiness.params.get(confirmed_inferred_key)}"
            ]
            confirm_provider = (
                None
                if llm is None or isinstance(llm, DisabledProvider)
                else llm
            )
            readiness, proposal, adaptation_blocked = _proposal_from_context(
                db,
                project=project,
                task=task,
                contract=contract,
                ctx_map=get_context_map(db, task.id),
                roots=roots,
                trusted=trusted,
                settings=settings,
                notes=turn_notes,
                provider=confirm_provider,
            )
            if adaptation_blocked:
                task.state = "interview"
                upsert_project_field(
                    db, project_id=project.id, key="pending_task_id",
                    value=task.id, status="user_confirmed", source="agent",
                )
                upsert_project_field(
                    db, project_id=project.id, key="pending_skill",
                    value=contract.name, status="user_confirmed", source="agent",
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task.id,
                    role="agent",
                    message_type="question",
                    content=adaptation_blocked,
                    payload={"missing_fields": [], "adaptation_blocked": True},
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state=task.state,
                    intent="modify_analysis",
                    action=action,
                    skill=contract.name,
                    task_id=task.id,
                    assistant=assistant,
                    missing_fields=[],
                    question=adaptation_blocked,
                    context=list_project_context(db, project.id),
                    degraded=False,
                    note=_join_notes(*turn_notes),
                )
            if readiness.ready and proposal is not None:
                task.state = "awaiting_execution_approval"
                upsert_project_field(
                    db,
                    project_id=project.id,
                    key="pending_task_id",
                    value=task.id,
                    status="user_confirmed",
                    source="agent",
                )
                upsert_project_field(
                    db,
                    project_id=project.id,
                    key="pending_skill",
                    value=contract.name,
                    status="user_confirmed",
                    source="agent",
                )
                _plan_rec = _persist_proposal_plan(
                    db, project=project, task=task, contract=contract, proposal=proposal
                )
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task.id,
                    role="agent",
                    message_type="approval_request",
                    content=_proposal_text(proposal, contract.description),
                    payload={
                        "proposal": proposal,
                        **(
                            {"plan_id": _plan_rec["plan_id"], "plan_hash": _plan_rec["plan_hash"]}
                            if _plan_rec else {}
                        ),
                    },
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state=task.state,
                    intent="modify_analysis",
                    action=action,
                    skill=contract.name,
                    task_id=task.id,
                    assistant=assistant,
                    proposal=proposal,
                    context=list_project_context(db, project.id),
                    degraded=False,
                    note=_join_notes(*turn_notes),
                )
        plan_record = load_pending_plan_record(db, project.id, task.id)
        dataset_id_approved = get_project_value(db, project.id, f"task_dataset_id:{task.id}")
        dataset_id_approved = (
            dataset_id_approved if isinstance(dataset_id_approved, str) else None
        )
        approved_snapshot: dict[str, Any] | None = None
        drift_reasons: list[str] = []
        if isinstance(plan_record, dict) and isinstance(plan_record.get("snapshot"), dict):
            snapshot = plan_record["snapshot"]
            plan_row = (
                db.get(AnalysisPlan, plan_record.get("plan_id"))
                if plan_record.get("plan_id") else None
            )
            if not snapshot_integrity_ok(
                snapshot,
                recorded_hash=plan_record.get("plan_hash"),
                plan_row_hash=(plan_row.plan_hash if plan_row is not None else None),
            ):
                drift_reasons = ["plan_snapshot_tampered"]
                invalidate_plan(
                    db, plan_record.get("plan_id"),
                    "plan snapshot integrity check failed",
                )
            else:
                derived = snapshot.get("derived_params") or {}
                current_params = dict(readiness.params)
                if isinstance(derived, dict):
                    ctx_now = get_context_map(db, task.id)
                    for key, value in derived.items():
                        row = ctx_now.get(key)
                        if row is None or row.status != "user_confirmed":
                            current_params[key] = value
                ok_snap, diffs, _current_snap = verify_snapshot_against_context(
                    approved_snapshot=snapshot,
                    contract=contract,
                    project_id=project.id,
                    task_id=task.id,
                    current_inputs=readiness.inputs,
                    current_params=current_params,
                    dataset_id=(
                        dataset_id_approved
                        if dataset_id_approved is not None
                        else snapshot.get("dataset_id")
                    ),
                )
                if ok_snap:
                    approved_snapshot = snapshot
                else:
                    drift_reasons = diffs or ["context_changed"]
                    invalidate_plan(
                        db, plan_record.get("plan_id"),
                        f"post-approval context drift: {drift_reasons}",
                    )
        else:
            drift_reasons = ["missing_plan_snapshot"]
        if (
            approved_snapshot is None
            and drift_reasons == ["missing_plan_snapshot"]
            and readiness.ready
        ):
            # Legacy/handoff direct confirmations may not have a stored
            # proposal snapshot; persist one from the ready context and treat
            # this explicit confirmation as its approval.
            fallback_proposal = build_proposal(contract, readiness)
            if dataset_id_approved:
                fallback_proposal["dataset_spec_id"] = dataset_id_approved
            fallback_rec = _persist_proposal_plan(
                db,
                project=project,
                task=task,
                contract=contract,
                proposal=fallback_proposal,
            )
            if isinstance(fallback_rec, dict):
                plan_record = {
                    "plan_id": fallback_rec.get("plan_id"),
                    "plan_hash": fallback_rec.get("plan_hash"),
                    "snapshot": fallback_rec.get("snapshot"),
                }
                snapshot = plan_record["snapshot"]
                plan_row = (
                    db.get(AnalysisPlan, plan_record.get("plan_id"))
                    if plan_record.get("plan_id") else None
                )
                if isinstance(snapshot, dict) and snapshot_integrity_ok(
                    snapshot,
                    recorded_hash=plan_record.get("plan_hash"),
                    plan_row_hash=(plan_row.plan_hash if plan_row is not None else None),
                ):
                    approved_snapshot = snapshot
                    drift_reasons = []
        if approved_snapshot is None:
            confirm_provider = (
                None if llm is None or isinstance(llm, DisabledProvider) else llm
            )
            return _handle_plan_drift(
                db,
                project=project,
                task=task,
                contract=contract,
                roots=roots,
                trusted=trusted,
                settings=settings,
                provider=confirm_provider,
                drift_reasons=drift_reasons,
                intent="confirm",
                action=action,
            )
        approval = approve_plan(
            db,
            plan_id=plan_record.get("plan_id"),
            task=task,
            snapshot=approved_snapshot,
            approved_by="user",
            comment=f"plan_hash={approved_snapshot.get('plan_hash')}",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key=f"task_approval_id:{task.id}",
            value=approval.id,
            status="user_confirmed",
            source="analysis_plan",
        )
        delete_project_field(db, project.id, f"pending_plan_record:{task.id}")
        direction_steps = _direction_steps(approved_snapshot)
        if len(direction_steps) > 1:
            return _execute_direction_steps(
                db,
                project=project,
                task=task,
                contract=contract,
                settings=settings,
                llm=llm,
                user_msg=user_msg,
                user_content=content,
                intent="confirm",
                extraction_degraded=False,
                note=None,
                approved_snapshot=approved_snapshot,
                plan_id=plan_record.get("plan_id"),
                approval_id=approval.id,
            )
        exec_result = _execute_task(
            db,
            project=project,
            task=task,
            contract=contract,
            settings=settings,
            llm=llm,
            user_msg=user_msg,
            user_content=content,
            intent="confirm",
            extraction_degraded=False,
            note=None,
            approved_snapshot=approved_snapshot,
            plan_id=plan_record.get("plan_id"),
            approval_id=approval.id,
        )
        return _maybe_advance_multi_plan(
            db,
            project=project,
            result=exec_result,
            registry=registry,
            settings=settings,
            provider=(
                None if llm is None or isinstance(llm, DisabledProvider) else llm
            ),
        )

    # --- column-mapping follow-up after a previous task ------------------
    # If the user supplies only a column mapping (e.g. responding to a skill
    # error such as "missing required column"), route it back to the most
    # recent task for this project so its inputs/params are reused and the
    # mapping is applied before re-planning.
    mapping_followup_skill: str | None = None
    if (
        action == "message"
        and content
        and not attachments
        and pending is None
        and parse_column_mapping_text(content) is not None
    ):
        previous_task = (
            db.query(Task)
            .filter(Task.project_id == project.id)
            .order_by(Task.updated_at.desc(), Task.created_at.desc())
            .first()
        )
        if (
            previous_task is not None
            and previous_task.analysis_type in registry
        ):
            pending = {
                "task_id": previous_task.id,
                "skill": previous_task.analysis_type,
                "state": previous_task.state,
                "workflow": False,
            }
            mapping_followup_skill = previous_task.analysis_type

    # --- planning / extraction ------------------------------------------
    provider = None if isinstance(llm, DisabledProvider) else llm
    emit_progress(
        "plan",
        "生成分析方案",
        detail="规则模式" if provider is None else "调用模型理解请求",
    )
    if provider is None:
        extraction = rule_project_extraction(
            content,
            registry=registry,
            pending=pending,
            last_skill=memory.get("last_skill"),
            files=files,
            explicit_skill=explicit_skill,
        )
        extraction.degraded = True
        extraction.note = _join_notes(
            "LLM disabled; used rule-based planning", extraction.note
        )
    else:
        extraction = plan_with_llm(
            content,
            action=action,
            attachments=attachments,
            pending=pending,
            registry=registry,
            memory=memory,
            files=files,
            artifacts=artifacts,
            recent_messages=recent,
            provider=provider,
            last_skill=memory.get("last_skill"),
            explicit_skill=explicit_skill,
        )
        if (
            not attachments
            and extraction.skill is None
            and extraction.intent not in ("cancel", "question")
            and not (extraction.answer or "").strip()
        ):
            rule_extraction = rule_project_extraction(
                content,
                registry=registry,
                pending=pending,
                last_skill=memory.get("last_skill"),
                files=files,
                explicit_skill=explicit_skill,
            )
            if rule_extraction.skill is not None:
                rule_extraction.degraded = extraction.degraded
                fallback_note = (
                    "no data directory confirmed yet; used deterministic skill detection"
                    if not _has_valid_data_root(project)
                    else "LLM returned no skill; used deterministic skill detection"
                )
                rule_extraction.note = _join_notes(
                    extraction.note, fallback_note
                )
                extraction = rule_extraction

    # --- declarative inline input (pasted values in conversation) --------
    inline_payload = None
    if action == "message" and content and not attachments:
        inline_payload = resolve_inline_payload(
            content,
            registry,
            priority_skills=[
                extraction.skill,
                pending.get("skill") if isinstance(pending, dict) else None,
                memory.get("last_skill"),
            ],
        )
    if inline_payload is not None:
        skill_name = inline_payload.skill
        input_key = inline_payload.input_key
        values = inline_payload.values
        if extraction.skill is None:
            extraction.skill = skill_name
            extraction.note = _join_notes(
                extraction.note,
                f"detected inline {input_key} ({len(values)} values) for {skill_name}",
            )
        if extraction.skill == skill_name:
            if extraction.intent in ("question", "unclear", ""):
                extraction.intent = (
                    "modify_analysis"
                    if pending is not None and pending.get("skill") == skill_name
                    else "run_analysis"
                )
            inline_path = materialize_inline_input(
                data_dir=settings.data_dir,
                project_id=project.id,
                input_key=input_key,
                spec=inline_payload.spec,
                inline=inline_payload.inline,
                values=values,
            )
            extraction.inputs = [
                patch for patch in extraction.inputs if patch.key != input_key
            ]
            extraction.inputs.append(
                FieldPatch(
                    input_key,
                    str(inline_path),
                    "user_confirmed",
                    "rule",
                    f"inline {input_key} parsed from message ({len(values)} values)",
                )
            )
            extraction.note = _join_notes(
                extraction.note,
                f"materialized inline {input_key} ({len(values)} values)",
            )

    if mapping_followup_skill and extraction.skill:
        extraction.note = _join_notes(
            extraction.note,
            f"column mapping follow-up routed to previous skill {mapping_followup_skill}",
        )
    if (
        action == "message"
        and content
        and pending is None
        and explicit_skill is None
        and extraction.intent in ("run_analysis", "modify_analysis")
    ):
        multi_intents = _collect_multi_intents(
            content,
            extraction,
            registry=registry,
            files=files,
            last_skill=memory.get("last_skill"),
        )
        if len(multi_intents) >= 2:
            multi_result = _handle_multi_analysis_request(
                db,
                project=project,
                content=content,
                intents=multi_intents,
                registry=registry,
                files=files,
                roots=roots,
                artifacts=artifacts,
                memory_ctx=memory_ctx,
                settings=settings,
                provider=provider,
                attachments=attachments,
            )
            if multi_result is not None:
                return multi_result
    if extraction.skill:
        emit_progress("plan", "方案已生成", detail=f"技能：{extraction.skill}")
    else:
        emit_progress(
            "plan",
            "规划完成",
            detail=f"意图：{extraction.intent or 'text'}",
        )

    if extraction.intent == "cancel":
        _cancel_pending(db, project.id, pending)
        assistant = add_project_message(
            db,
            project_id=project.id,
            role="agent",
            message_type="text",
            content="已取消待确认的分析方案。",
            payload={"intent": "cancel"},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="cancelled" if pending else "idle",
            intent="cancel",
            action=action,
            skill=pending["skill"] if pending else None,
            task_id=pending["task_id"] if pending else None,
            assistant=assistant,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=extraction.note,
        )

    if extraction.intent == "question":
        return _handle_question(
            db,
            project,
            extraction=extraction,
            content=content,
            memory=memory,
            pending=pending,
        )

    if extraction.intent == "install_r_package":
        packages = list(extraction.install_packages or [])
        if not packages:
            detected = detect_r_package_request(content)
            packages = list(detected or [])
        return _handle_r_package_install(
            db,
            project,
            pending=pending,
            packages=packages,
            note=extraction.note,
        )

    if extraction.skill is None or extraction.skill not in registry:
        if not _has_valid_data_root(project) and extraction.intent != "question":
            question = _DATA_ROOT_QUESTION
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="question",
                content=question,
                payload={"missing_fields": ["data_root"]},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="interview" if pending else "idle",
                intent=extraction.intent,
                action=action,
                skill=None,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                missing_fields=["data_root"],
                question=question,
                context=list_project_context(db, project.id),
                degraded=extraction.degraded,
                note=_join_notes(
                    extraction.note, "waiting for data directory confirmation"
                ),
            )
        descriptions = "、".join(
            f"{name}: {registry.get(name).description.split('.')[0]}"
            for name in registry.names()
        )
        used_inputs = [
            f"{k.split(':', 1)[1]}={v}"
            for k, v in memory.items()
            if k.startswith("input:") and isinstance(v, str)
        ]
        file_names = [f["name"] for f in files]
        hint = (
            "我还不确定要执行哪个分析技能。"
            + (f"我看到项目中的数据文件：{'、'.join(file_names[:6])}。" if file_names else "")
            + (f"当前已知参数/输入：{'、'.join(used_inputs[:4])}。" if used_inputs else "")
            + f"可用技能：{descriptions}。"
            "请描述你的目标（例如“先做数据质控探索”、“比较 treated 和 control 做差异分析”、"
            "“用 GSEA 做基因集富集分析”或“做样本聚类并画热图”）。"
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=pending["task_id"] if pending else None,
            role="agent",
            message_type="question",
            content=hint,
            payload={"intent": extraction.intent},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=pending["state"] if pending else "idle",
            intent=extraction.intent,
            action=action,
            skill=None,
            task_id=pending["task_id"] if pending else None,
            assistant=assistant,
            question=hint,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=extraction.note,
        )

    contract = registry.get(extraction.skill)
    notes: list[str] = [extraction.note or ""]
    if contract.name == "differential_expression":
        from bioa.validation.design_qc import detect_unsupported_design_text

        _unsupported_design = detect_unsupported_design_text(content)
        if _unsupported_design:
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=pending["task_id"] if pending else None,
                role="agent",
                message_type="question",
                content=_unsupported_design,
                payload={"missing_fields": [], "adaptation_blocked": True, "unsupported_design": True},
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="interview",
                intent=extraction.intent,
                action=action,
                skill=contract.name,
                task_id=pending["task_id"] if pending else None,
                assistant=assistant,
                question=_unsupported_design,
                missing_fields=[],
                context=list_project_context(db, project.id),
                degraded=extraction.degraded,
                note=_join_notes(extraction.note, "unsupported complex design request blocked"),
            )

    # Validate attachments before touching state.
    unknown_att = set(attachments) - set(contract.inputs)
    if unknown_att:
        raise ValueError(f"unknown attachment key(s): {sorted(unknown_att)}")
    try:
        attachment_paths = (
            ensure_allowed_files(attachments, roots) if attachments else {}
        )
    except PathNotAllowedError:
        raise
    for key, path in attachment_paths.items():
        if not path_matches_input_spec(contract.inputs[key], path):
            raise ValueError(f"attachment {key!r} not found: {path}")

    # Reuse pending task only when continuing with the same skill.
    reuse = (
        pending is not None
        and pending.get("skill") == contract.name
        and extraction.intent in ("modify_analysis", "run_analysis")
    )
    if reuse:
        task = db.get(Task, pending["task_id"])
        if task is None:
            reuse = False
    if not reuse:
        if pending is not None:
            old_task = db.get(Task, pending["task_id"])
            if old_task is not None and old_task.state not in _TERMINAL_STATES:
                old_task.state = "cancelled"
            clear_pending_proposal(db, project.id)
        title = (content or contract.description or contract.name).strip()[:80]
        task = Task(
            project_id=project.id,
            title=title or contract.name,
            analysis_type=contract.name,
            state="understanding",
        )
        db.add(task)
        db.flush()
        db.refresh(task)
    else:
        task.state = "understanding"
        task.analysis_type = contract.name
        db.flush()

    trusted, _ = _trusted_artifact_map(db, project.id)
    _apply_style_refinement(
        db,
        task=task,
        contract=contract,
        extraction=extraction,
        content=content,
        memory_ctx=memory_ctx,
        notes=notes,
    )
    # --- presentation-only update: style/figure edits must NOT re-run statistics
    if _should_rerender_presentation(
        extraction,
        contract,
        content,
        pending=pending,
        attachments=attachments,
        has_saved=lambda: _has_saved_presentation_result(db, project.id, contract.name),
    ):
        try:
            from bioa.presentation.rerender import (
                apply_presentation_update,
                presentation_param_keys,
            )

            overrides = {
                p.key: p.value
                for p in extraction.params
                if p.key in presentation_param_keys(contract.name)
            }
            emit_progress(
                "rerender",
                "重新渲染图表",
                detail="仅更新展示样式，不重新计算统计量",
            )
            update = apply_presentation_update(
                db,
                project=project,
                task=task,
                skill=contract.name,
                param_overrides=overrides,
                settings=settings,
                prev_style=_previous_style(
                    memory_ctx,
                    get_context_map(db, task.id),
                    contract.name,
                ),
            )
        except Exception as exc:  # keep conversation alive; never silently rerun
            logger.exception("presentation-only update failed")
            update = None
            notes.append(f"presentation update failed: {exc}")
        if update is not None:
            if update.ok:
                task.state = "completed"
                task.analysis_type = contract.name
                _lineage = [
                    a.get("lineage") for a in update.artifacts
                    if isinstance(a, dict) and a.get("lineage")
                ]
                _artifact_ids = [
                    a.get("artifact_id") for a in update.artifacts
                    if isinstance(a, dict) and a.get("artifact_id")
                ]
                execution = {
                    "task_id": task.id,
                    "run_id": update.run_id,
                    "skill": contract.name,
                    "ok": True,
                    "rerendered": True,
                    "analysis_rerun": False,
                    "analysis_rerun_not_performed": True,
                    "result_id": update.result_id,
                    "source_result_id": update.result_id,
                    "source_run_id": update.run_id,
                    "params": update.params,
                    "summary": update.summary,
                    "style": update.style,
                    "figures": update.figures,
                    "artifacts": update.artifacts,
                    "artifact_ids": _artifact_ids,
                    "lineage": _lineage,
                }
                payload = {
                    "task_id": task.id,
                    "skill": contract.name,
                    "summary": update.summary,
                    "artifacts": update.artifacts,
                    "degraded": False,
                    "rerendered": True,
                    "analysis_rerun": False,
                    "style": update.style,
                    "result_id": update.result_id,
                    "source_result_id": update.result_id,
                    "run_id": update.run_id,
                    "source_run_id": update.run_id,
                    "artifact_ids": _artifact_ids,
                    "lineage": _lineage,
                }
                assistant = add_project_message(
                    db,
                    project_id=project.id,
                    task_id=task.id,
                    role="agent",
                    message_type="result",
                    content=update.message,
                    payload=payload,
                )
                db.commit()
                return ProjectChatResult(
                    project_id=project.id,
                    state="completed",
                    intent=extraction.intent,
                    action=action,
                    skill=contract.name,
                    task_id=task.id,
                    assistant=assistant,
                    context=list_project_context(db, project.id),
                    execution=execution,
                    artifacts=update.artifacts,
                    degraded=extraction.degraded,
                    note=_join_notes(*notes, "presentation-only update; analysis not rerun"),
                )
            # Could not render but never fall back to re-running the analysis.
            task.state = "failed"
            content_err = (
                "图表样式更新失败（未重新运行分析）："
                + (update.reason or "无法基于现有结果重绘图表")
            )
            payload = {
                "task_id": task.id,
                "skill": contract.name,
                "error": "presentation_update_failed",
                "analysis_rerun": False,
            }
            assistant = add_project_message(
                db,
                project_id=project.id,
                task_id=task.id,
                role="agent",
                message_type="error",
                content=content_err,
                payload=payload,
            )
            db.commit()
            return ProjectChatResult(
                project_id=project.id,
                state="failed",
                intent=extraction.intent,
                action=action,
                skill=contract.name,
                task_id=task.id,
                assistant=assistant,
                context=list_project_context(db, project.id),
                degraded=extraction.degraded,
                note=_join_notes(*notes, "presentation-only update failed"),
            )
    explicit_keys = {patch.key for patch in extraction.inputs}
    pref_update = preference_update(
        contract,
        explicit_input_keys=explicit_keys,
        content=content,
    )
    if pref_update is not None:
        preferred_key, pref_value = pref_update
        upsert_field(
            db,
            task_id=task.id,
            key=INPUT_PREFERENCE_CONTEXT_KEY,
            value=pref_value,
            status="user_confirmed",
            source="user_text",
            evidence=(
                f"user supplies/requests inline input {preferred_key} "
                f"for {contract.name}"
            ),
            is_required=False,
        )
        for other_key in alternatives_to_clear(
            contract,
            preferred_key=preferred_key,
            explicit_input_keys=explicit_keys,
        ):
            delete_field(db, task_id=task.id, key=other_key)
    _apply_extraction(
        db,
        project=project,
        task=task,
        contract=contract,
        extraction=extraction,
        attachment_paths=attachment_paths,
        roots=roots,
        files=files,
        notes=notes,
        trusted=trusted,
    )
    # A message like "正确，用 limma" both confirms the pending inferred value
    # and applies the extra edit, avoiding a repeated confirmation loop.
    if reuse and starts_with_affirmative(content):
        ctx_after = get_context_map(db, task.id)
        required = set(required_keys(contract))
        for key in required_keys(contract):
            row = ctx_after.get(key)
            if row is None or row.status != "agent_inferred":
                continue
            value = (row.value_json or {}).get("value")
            upsert_field(
                db,
                task_id=task.id,
                key=key,
                value=value,
                status="user_confirmed",
                source="user_text",
                evidence="user confirmed with additional instruction",
                is_required=key in required,
            )
            notes.append(f"confirmed inferred {key}={value}")
            break

    _inherit_project_context(
        db,
        project=project,
        task=task,
        contract=contract,
        roots=roots,
        files=files,
        artifacts=artifacts,
        memory_ctx=memory_ctx,
        notes=notes,
    )

    _fill_missing_inputs_with_llm(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        roots=roots,
        provider=provider,
        user_message=content,
        notes=notes,
    )
    _derive_group_from_series_matrix(
        db,
        project=project,
        task=task,
        contract=contract,
        files=files,
        user_content=content,
        settings=settings,
        notes=notes,
    )

    # Skills without declared file inputs (e.g. geo_download), or whose required
    # inputs are already satisfied by inherited artifacts, do not need a data_root.
    ctx_after_inherit = get_context_map(db, task.id)
    needs_data_root = (
        contract.inputs
        and not _inputs_satisfied(contract, ctx_after_inherit)
    )
    if not _has_valid_data_root(project) and not attachments and needs_data_root:
        task.state = "interview"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        question = _DATA_ROOT_QUESTION
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=question,
            payload={"missing_fields": ["data_root"]},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state="interview",
            intent=extraction.intent,
            action=action,
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=["data_root"],
            question=question,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=_join_notes(*notes, "waiting for data directory confirmation"),
        )

    trusted, _ = _trusted_artifact_map(db, project.id)
    _maybe_infer_expression_type(
        db,
        task=task,
        contract=contract,
        roots=roots,
        trusted=trusted,
        notes=notes,
    )
    ctx_map = get_context_map(db, task.id)
    readiness, proposal, adaptation_blocked = _proposal_from_context(
        db,
        project=project,
        task=task,
        contract=contract,
        ctx_map=ctx_map,
        roots=roots,
        trusted=trusted,
        settings=settings,
        notes=notes,
        provider=provider,
    )
    note = _join_notes(*notes)

    if adaptation_blocked:
        task.state = "interview"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="question",
            content=adaptation_blocked,
            payload={"missing_fields": [], "adaptation_blocked": True},
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=extraction.intent,
            action=action,
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            missing_fields=[],
            question=adaptation_blocked,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=note,
        )

    if readiness.ready and proposal is not None:
        task.state = "awaiting_execution_approval"
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_task_id",
            value=task.id,
            status="user_confirmed",
            source="agent",
        )
        upsert_project_field(
            db,
            project_id=project.id,
            key="pending_skill",
            value=contract.name,
            status="user_confirmed",
            source="agent",
        )
        _plan_rec = _persist_proposal_plan(
            db, project=project, task=task, contract=contract, proposal=proposal
        )
        assistant = add_project_message(
            db,
            project_id=project.id,
            task_id=task.id,
            role="agent",
            message_type="approval_request",
            content=_proposal_text(proposal, contract.description),
            payload={
                "proposal": proposal,
                **(
                    {"plan_id": _plan_rec["plan_id"], "plan_hash": _plan_rec["plan_hash"]}
                    if _plan_rec else {}
                ),
            },
        )
        db.commit()
        return ProjectChatResult(
            project_id=project.id,
            state=task.state,
            intent=extraction.intent,
            action=action,
            skill=contract.name,
            task_id=task.id,
            assistant=assistant,
            proposal=proposal,
            context=list_project_context(db, project.id),
            degraded=extraction.degraded,
            note=note,
        )

    task.state = "interview"
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_task_id",
        value=task.id,
        status="user_confirmed",
        source="agent",
    )
    upsert_project_field(
        db,
        project_id=project.id,
        key="pending_skill",
        value=contract.name,
        status="user_confirmed",
        source="agent",
    )

    question = _with_missing_group_hint(
        contract,
        readiness,
        _geo_group_field_question(files, contract, readiness)
        or next_question(contract, readiness),
    )
    assistant = add_project_message(
        db,
        project_id=project.id,
        task_id=task.id,
        role="agent",
        message_type="question",
        content=question,
        payload={"missing_fields": readiness.missing},
    )
    db.commit()
    return ProjectChatResult(
        project_id=project.id,
        state=task.state,
        intent=extraction.intent,
        action=action,
        skill=contract.name,
        task_id=task.id,
        assistant=assistant,
        missing_fields=readiness.missing,
        question=question,
        context=list_project_context(db, project.id),
        degraded=extraction.degraded,
        note=note,
    )


def handle_project_chat(
    db: Session,
    project: Project,
    *,
    content: str | None,
    action: str,
    attachments: dict[str, str],
    explicit_skill: str | None,
    settings: Settings,
    llm: LLMProvider | None,
) -> ProjectChatResult:
    """Wrapper around the conversational engine with typed state persistence."""
    emit_progress("session", "载入会话")
    project_id = project.id
    state = None
    try:
        state = load_conversation_state(db, project_id)
    except Exception:
        logger.exception("failed to load typed conversation state")
    pending = pending_proposal(db, project_id)
    task_id_hint = (
        pending.get("task_id") if isinstance(pending, dict)
        else (state.pending.task_id if state is not None and state.pending is not None else None)
    )
    confirmed_fields: dict[str, Any] = {}
    dataset_id_hint: str | None = None
    if task_id_hint:
        try:
            for key, row in get_context_map(db, task_id_hint).items():
                value = (row.value_json or {}).get("value")
                if row.status in ("user_confirmed", "file_verified") and value is not None:
                    confirmed_fields[key] = value
        except Exception:
            pass
        try:
            raw_ds = get_project_value(db, project_id, f"task_dataset_id:{task_id_hint}")
            dataset_id_hint = raw_ds if isinstance(raw_ds, str) else None
        except Exception:
            pass
    turn_index = (state.turn_count if state is not None else 0) + 1
    request = build_analysis_request(
        project_id=project_id,
        text=content if content is not None else f"({action})",
        action=action,
        attachments=attachments,
        explicit_skill=(
            explicit_skill
            or (
                pending.get("skill")
                if isinstance(pending, dict) and not pending.get("workflow")
                else None
            )
        ),
        task_id=task_id_hint,
        turn_index=turn_index,
        dataset_id=dataset_id_hint,
        confirmed_fields=confirmed_fields,
    )
    result = _handle_project_chat_impl(
        db,
        project,
        content=content,
        action=action,
        attachments=attachments,
        explicit_skill=explicit_skill,
        settings=settings,
        llm=llm,
    )
    is_workflow_turn = result.skill in (_WORKFLOW_SKILL_MARKER, _WORKFLOW_LABEL)
    try:
        if result.task_id and not request.task_id:
            request.task_id = result.task_id
        if (
            result.skill
            and not is_workflow_turn
            and not request.requested_skill
        ):
            request.requested_skill = result.skill
            if result.skill not in request.requested_skills:
                request.requested_skills.append(result.skill)
        ex = result.execution if isinstance(result.execution, dict) else {}
        if isinstance(ex.get("dataset_id"), str):
            request.dataset_id = ex["dataset_id"]
        if isinstance(result.proposal, dict):
            pp = result.proposal.get("params") or {}
            if isinstance(pp, dict):
                c = pp.get("contrast")
                if isinstance(c, str) and c and c not in request.requested_contrasts:
                    request.requested_contrasts.append(c)
                cs = pp.get("contrasts")
                if isinstance(cs, (list, tuple)):
                    for item in cs:
                        if isinstance(item, str) and item and item not in request.requested_contrasts:
                            request.requested_contrasts.append(item)
        if state is None:
            state = load_conversation_state(db, project_id)
        if state is not None:
            if turn_index > state.turn_count:
                state.turn_count = turn_index
            rid = ex.get("result_id")
            if (
                isinstance(rid, str) and result.skill
                and not is_workflow_turn
            ):
                state.last_result_ids[result.skill] = rid
            cids = ex.get("contrast_result_ids")
            if isinstance(cids, list) and cids and result.skill:
                state.last_contrast_result_ids[result.skill] = [str(x) for x in cids]
            if result.task_id and not is_workflow_turn:
                plan_row = None
                try:
                    rows = list(
                        db.query(AnalysisPlan)
                        .filter(AnalysisPlan.task_id == result.task_id)
                        .order_by(AnalysisPlan.version.desc())
                        .all()
                    )
                    plan_row = rows[0] if rows else None
                except Exception:
                    plan_row = None
                if plan_row is not None and (
                    ex or result.state in ("completed", "failed", "cancelled")
                ):
                    st = (
                        ex.get("skill_status")
                        if isinstance(ex.get("skill_status"), str)
                        else ("SUCCESS" if result.state == "completed" else "FAILED")
                    )
                    steps_meta = []
                    try:
                        for step_meta in ((plan_row.methods_json or {}).get("steps") or []):
                            if isinstance(step_meta, dict):
                                steps_meta.append(step_meta)
                    except Exception:
                        steps_meta = []
                    outcome = getattr(result, "outcome", None)
                    result_id_for_plan = (
                        rid if isinstance(rid, str)
                        else (getattr(outcome, "result_id", None) if outcome is not None else None)
                    )
                    record_plan_results(
                        db,
                        project_id=project_id,
                        task_id=result.task_id,
                        result_id=result_id_for_plan,
                        contrast_result_ids=[str(x) for x in cids] if isinstance(cids, list) else [],
                        steps=steps_meta,
                        status=st,
                    )
            refresh_state_from_db(
                db,
                project_id,
                state,
                request=request,
                task_id=result.task_id,
                skill=result.skill,
                dataset_id=(
                    ex.get("dataset_id") if isinstance(ex.get("dataset_id"), str) else None
                ),
                proposal=result.proposal if isinstance(result.proposal, dict) else None,
            )
    except Exception:
        logger.exception("failed to persist typed conversation state after turn")
    return result
