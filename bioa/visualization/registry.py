"""Chart adapter/renderer registry for BioA 2.0 visualizations (WP2-C1).

Only chart types with a registered adapter and renderer may be used for
visualization creation.  Importing this module registers the volcano MVP.
"""

from __future__ import annotations

from dataclasses import dataclass

from bioa.visualization.data import (
    ADAPTER_VERSION,
    ChartAdapter,
    EnrichmentDotplotAdapter,
    PcaAdapter,
    VolcanoAdapter,
)
from bioa.visualization.errors import VisualizationValidationError

__all__ = [
    "ChartRegistration",
    "get_chart_registration",
    "register_chart",
    "supported_visualization_charts",
]


@dataclass(frozen=True)
class ChartRegistration:
    chart_type: str
    adapter: ChartAdapter
    renderer_name: str
    adapter_version: str


_REGISTRATIONS: dict[str, ChartRegistration] = {}


def register_chart(registration: ChartRegistration) -> ChartRegistration:
    if not isinstance(registration, ChartRegistration):
        raise VisualizationValidationError(
            "registration must be a ChartRegistration, "
            f"got {type(registration).__name__}"
        )
    chart_type = str(registration.chart_type or "").strip()
    if not chart_type:
        raise VisualizationValidationError("chart_type must be a non-empty string")
    adapter = registration.adapter
    if not hasattr(adapter, "validate") or not hasattr(adapter, "load"):
        raise VisualizationValidationError(
            f"adapter for {chart_type!r} must implement validate() and load()"
        )
    adapter_chart_type = getattr(adapter, "chart_type", None)
    if adapter_chart_type != chart_type:
        raise VisualizationValidationError(
            f"adapter chart_type {adapter_chart_type!r} does not match "
            f"registration chart_type {chart_type!r}"
        )
    renderer_name = str(registration.renderer_name or "").strip()
    if not renderer_name:
        raise VisualizationValidationError("renderer_name must be a non-empty string")
    adapter_version = str(registration.adapter_version or "").strip()
    if not adapter_version:
        raise VisualizationValidationError("adapter_version must be a non-empty string")
    normalized = ChartRegistration(
        chart_type=chart_type,
        adapter=adapter,
        renderer_name=renderer_name,
        adapter_version=adapter_version,
    )
    _REGISTRATIONS[chart_type] = normalized
    return normalized


def get_chart_registration(chart_type: str) -> ChartRegistration:
    key = str(chart_type or "").strip()
    registration = _REGISTRATIONS.get(key)
    if registration is None:
        supported = supported_visualization_charts()
        raise VisualizationValidationError(
            f"unsupported visualization chart type {chart_type!r}; "
            f"supported: {list(supported)}"
        )
    return registration


def supported_visualization_charts() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRATIONS))


register_chart(
    ChartRegistration(
        chart_type=VolcanoAdapter.chart_type,
        adapter=VolcanoAdapter(),
        renderer_name="volcano",
        adapter_version=ADAPTER_VERSION,
    )
)

register_chart(
    ChartRegistration(
        chart_type=PcaAdapter.chart_type,
        adapter=PcaAdapter(),
        renderer_name="pca",
        adapter_version=ADAPTER_VERSION,
    )
)

register_chart(
    ChartRegistration(
        chart_type=EnrichmentDotplotAdapter.chart_type,
        adapter=EnrichmentDotplotAdapter(),
        renderer_name="enrichment_dotplot",
        adapter_version=ADAPTER_VERSION,
    )
)
