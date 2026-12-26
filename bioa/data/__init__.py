"""Data standardization & adapter layer (Roadmap Phase 1).

Public surface::

    from bioa.data import (
        DatasetSpec, DataProfile, get_profile, list_profiles,
        DataProfiler, DataAdapter, validate_dataset_spec, DataInterviewer,
    )
"""

from bioa.data.adapter import DataAdapter, DataSemanticError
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
from bioa.data.validator import ValidationReport, validate_dataset_spec

__all__ = [
    "ClarificationQuestion",
    "DataAdapter",
    "DataInterviewer",
    "DataProfile",
    "DataProfiler",
    "DataSemanticError",
    "DatasetSpec",
    "FieldStatus",
    "InputRole",
    "ProfileResult",
    "ValidationReport",
    "apply_sample_selection",
    "build_selection_scope",
    "format_subset_requirement_message",
    "get_profile",
    "inspect_input_roles",
    "list_profiles",
    "profile_names",
    "remediation_advice",
    "selection_summary",
    "subset_requirement_blockers",
    "validate_dataset_spec",
]
