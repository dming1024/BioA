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
from bioa.data.profiles import DataProfile, get_profile, list_profiles, profile_names
from bioa.data.profiler import DataProfiler, ProfileResult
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
    "ProfileResult",
    "ValidationReport",
    "get_profile",
    "list_profiles",
    "profile_names",
    "validate_dataset_spec",
]
