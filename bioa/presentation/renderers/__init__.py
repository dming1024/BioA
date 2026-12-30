"""Built-in renderer collection."""

from bioa.presentation.renderer_registry import RendererRegistry
from bioa.presentation.renderers.boxplot import BoxplotRenderer
from bioa.presentation.renderers.deg_bar import DEGenesBarRenderer
from bioa.presentation.renderers.enrichment_dotplot import (
    EnrichmentDotplotRenderer,
)
from bioa.presentation.renderers.enrichment_plot import EnrichmentPlotRenderer
from bioa.presentation.renderers.gsea_plot import GSEAPlotRenderer
from bioa.presentation.renderers.heatmap import HeatmapRenderer
from bioa.presentation.renderers.ma_plot import MAPlotRenderer
from bioa.presentation.renderers.network_plot import NetworkPlotRenderer
from bioa.presentation.renderers.pca import PCARenderer
from bioa.presentation.renderers.roc_plot import ROCPlotRenderer
from bioa.presentation.renderers.survival_plot import SurvivalPlotRenderer
from bioa.presentation.renderers.volcano import VolcanoRenderer


def register_all(registry: RendererRegistry) -> RendererRegistry:
    registry.register(VolcanoRenderer(), aliases=("volcano_plot",))
    registry.register(DEGenesBarRenderer(), aliases=("top_genes_bar", "bar_plot"))
    registry.register(HeatmapRenderer())
    registry.register(MAPlotRenderer(), aliases=("ma",))
    registry.register(PCARenderer())
    registry.register(BoxplotRenderer(), aliases=("box_plot",))
    registry.register(SurvivalPlotRenderer(), aliases=("km_plot", "kaplan_meier"))
    registry.register(ROCPlotRenderer(), aliases=("roc",))
    registry.register(EnrichmentDotplotRenderer())
    registry.register(EnrichmentPlotRenderer(), aliases=("enrichment",))
    registry.register(GSEAPlotRenderer(), aliases=("gsea",))
    registry.register(NetworkPlotRenderer(), aliases=("network",))
    return registry
