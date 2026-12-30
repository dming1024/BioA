# ADR-002 — Visualization separation and domain foundation

- **Status:** Accepted (WP0, 2026-12-29)
- **Context:** BioA 2.0 specification §3.3, §6; baseline audit
  `docs/engineering/BIOA_2_BASELINE.md` §4, §5.

## Decision

1. Visualization becomes a first-class domain layer under `bioa/visualization/`.
2. Existing `bioa/presentation/` renderers, `StyleSpec`, `RendererRegistry`,
   `FigureManager` and deterministic SVG rendering are reused. **No second
   rendering engine** is introduced.
3. WP0 introduces only the minimal versioned contract:
   - `VisualizationSpec` with `schema_version: bioa.visualization_spec/v1`,
     `visualization_id`, one `analysis_result_id`, `chart_type`, `data_ref`
     (`artifact_id` + optional `content_hash`), encoding, display-only filters,
     transforms, style, annotations, renderer config and timestamps.
   - Pydantic schema validation and a small validator module.
   - A legacy reader/adapter for the existing `bioa.visual_metadata/v1`
     `metadata.json` sidecar format.
4. Style fields reuse `bioa.presentation.style.StyleSpec` directly (no duplicate
   StyleSpec definition). Legacy metadata style keys `width`/`height` are mapped
   to `figure_width`/`figure_height`.
5. **Threshold semantics:** display thresholds and display-only filters belong to
   `VisualizationSpec`; they must not modify AnalysisResult parameters or
   scientific summaries. Changes to statistical method, contrast or
   scientific-selection parameters require a new analysis proposal/execution.
   Ambiguous requests must be clarified; an analysis change must never be
   silently classified as a visualization change.
6. WP0 does **not** implement Plotly, new SVG renderers, full intent parsing,
   visualization history persistence/service, or TUI redesign. Those belong to
   WP2.

## Consequences

- WP2 can add `visualizations` / `visualization_versions` tables and services on
  top of this contract without changing the AnalysisResult store.
- Legacy `metadata.json` files remain readable and writable by current R/Python
  code; the new reader does not rewrite them.
- Existing rerender behavior remains presentation-only for style/highlight
  parameters and does not mutate AnalysisResult. Routing of ambiguous
  threshold/analysis requests and removal of cutoff parameters from
  presentation-only handling are WP2 work.

## Implementation

- `bioa/visualization/models.py`, `validators.py`, `legacy.py`, `__init__.py`.
- Tests: `tests/test_wp0_compatibility.py`.
