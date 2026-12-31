"""Data standardization & adapter layer (Roadmap Phase 1).

Public surface::

    from bioa.data import (
        DatasetSpec, DataProfile, get_profile, list_profiles,
        DataProfiler, DataAdapter, validate_dataset_spec, DataInterviewer,
    )
"""

from bioa.data.adapter import DataAdapter, DataSemanticError
from bioa.data.column_mapping import (
    COLUMN_MAPPING_SCHEMA,
    apply_column_mapping,
    collect_input_columns,
    normalize_column_mapping,
    parse_column_mapping_text,
    wants_clear_column_mapping,
)
from bioa.data.column_requirements import (
    COLUMN_CLARIFICATION_SCHEMA,
    analyze_input_columns,
    clarification_state,
    format_column_clarification_question,
    wants_confirm_column_mapping,
)
from bioa.data.dataset_spec import DatasetSpec, FieldStatus
from bioa.data.interview import ClarificationQuestion, DataInterviewer
from bioa.data.preprocessing import (
    InputRole,
    apply_sample_selection,
    build_selection_scope,
    format_subset_requirement_message,
    inspect_input_roles,
    selection_summary,
    subset_requirement_blockers,
)
from bioa.data.profiles import DataProfile, get_profile, list_profiles, profile_names
from bioa.data.profiler import DataProfiler, ProfileResult
from bioa.data.remediation import remediation_advice
from bioa.data.understanding import (
    SCHEMA_VERSION as UNDERSTANDING_SCHEMA_VERSION,
    Confidence,
    DataUnderstandingResult,
    FileUnderstanding,
    build_data_understanding,
    inspect_file_understanding,
)
from bioa.data.validator import ValidationReport, validate_dataset_spec

__all__ = [
    "COLUMN_CLARIFICATION_SCHEMA",
    "COLUMN_MAPPING_SCHEMA",
    "ClarificationQuestion",
    "Confidence",
    "DataAdapter",
    "DataInterviewer",
    "DataProfile",
    "DataProfiler",
    "DataSemanticError",
    "DataUnderstandingResult",
    "DatasetSpec",
    "FieldStatus",
    "FileUnderstanding",
    "InputRole",
    "UNDERSTANDING_SCHEMA_VERSION",
    "ProfileResult",
    "ValidationReport",
    "analyze_input_columns",
    "apply_column_mapping",
    "apply_sample_selection",
    "build_data_understanding",
    "build_selection_scope",
    "clarification_state",
    "collect_input_columns",
    "format_column_clarification_question",
    "format_subset_requirement_message",
    "get_profile",
    "inspect_file_understanding",
    "inspect_input_roles",
    "list_profiles",
    "normalize_column_mapping",
    "parse_column_mapping_text",
    "profile_names",
    "remediation_advice",
    "selection_summary",
    "subset_requirement_blockers",
    "validate_dataset_spec",
    "wants_clear_column_mapping",
    "wants_confirm_column_mapping",
]
