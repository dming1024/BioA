"""Presentation & Visualization Engine (Roadmap Phase 5).

Analysis and presentation are fully separated: renderers consume an
``AnalysisResult`` (or its artifact tables) and produce deterministic SVG
figures/reports; changing style never re-runs statistics.

Zero new dependencies: figures are rendered as SVG using the Python standard
library.  Optional conversion to PNG/PDF/TIFF is attempted only if an external
converter is available.
"""

from bioa.presentation.figure_manager import FigureManager, FigurePanel
from bioa.presentation.renderer_registry import (
    FigureArtifact,
    Renderer,
    RendererRegistry,
    default_registry,
)
from bioa.presentation.professional_report import (
    ProfessionalReportBuilder,
    build_professional_report,
    detect_report_request,
)
from bioa.presentation.report_builder import ReportBuilder
from bioa.presentation.result_interpreter import InterpretationResult, ResultInterpreter
from bioa.presentation.style import STYLE_PRESETS, StyleSpec, resolve_style

__all__ = [
    "FigureArtifact",
    "FigureManager",
    "FigurePanel",
    "InterpretationResult",
    "ProfessionalReportBuilder",
    "ReportBuilder",
    "build_professional_report",
    "detect_report_request",
    "Renderer",
    "RendererRegistry",
    "ResultInterpreter",
    "STYLE_PRESETS",
    "StyleSpec",
    "default_registry",
    "resolve_style",
]
