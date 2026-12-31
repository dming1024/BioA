# ADR-004 — Renderer strategy

- **Status:** Accepted (WP0, 2026-12-29)
- **Context:** BioA 2.0 specification §6.7; baseline audit
  `docs/engineering/BIOA_2_BASELINE.md` §4.

## Decision

1. **ggplot2 remains** the static publication renderer for existing scientific
   skills (`skills/*/lib/analysis.R` + `bioa/execution/plot_style.R`).
2. **Python SVG renderers remain** for presentation refinement and deterministic
   re-rendering from stored result tables (`bioa/presentation/renderers/`,
   `RendererRegistry`, `FigureManager`). Optional PNG/PDF/TIFF conversion keeps
   using external converters when available.
3. **Plotly remains optional and out of scope for WP0.** It may be added later
   only as an optional dependency/profile behind the visualization renderer
   abstraction if deployment footprint is validated.
4. The visualization domain layer delegates rendering to these existing
   renderers; `VisualizationSpec.renderer` records a namespaced preference
   (`preferred: "ggplot2"` or `"svg"`, `interactive: false`) without embedding
   renderer internals in core spec fields.
5. **Do not duplicate style vocabularies.** New code reuses
   `bioa.presentation.style.StyleSpec` and the existing theme/palette lists.
   Consolidating the existing Python/R/skill.md style definitions is a WP2
   follow-up and must not create a third vocabulary.

## Consequences

- No new runtime dependency in WP0.
- Existing figure outputs and `metadata.json` behavior are unchanged.
- `bioa/visualization` can validate/render through existing adapters in WP2
  without introducing another rendering stack.
