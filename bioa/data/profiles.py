"""Standard Data Profile registry (Roadmap Phase 1.2).

A *Data Profile* is the canonical, deterministic description of a tabular
dataset shape that skills accept as input.  Both the new ``bioa.data`` layer
and the legacy ``execution.preflight`` profiles resolve through this registry
so historic ``profile:<name>`` values keep working.

Profile kinds:

* ``matrix``  — features (rows) × samples (columns), numeric values.
* ``table``   — row-oriented table with named columns.

Each profile declares a lightweight JSON-style schema
(``required_columns``, ``column_aliases``, ``value_rules``, ``key_columns``)
used by ``profiler.py`` / ``validator.py``.  Schemas are intentionally
declarative; no statistical assumptions are encoded here beyond structural
constraints (e.g. p-values must be in [0, 1]).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DataProfile:
    name: str
    kind: str  # "matrix" | "table" | "text"
    description: str
    schema: dict[str, Any] = field(default_factory=dict)
    aliases: tuple[str, ...] = ()
    version: str = "1.0"


_PROFILES: dict[str, DataProfile] = {}


def _register(profile: DataProfile) -> None:
    _PROFILES[profile.name] = profile
    for alias in profile.aliases:
        _PROFILES[alias] = profile


_register(
    DataProfile(
        name="counts_matrix",
        kind="matrix",
        description="Raw gene count matrix: features as rows, samples as columns, non-negative integer counts.",
        aliases=("raw_counts",),
        schema={
            "layout": "features_x_samples",
            "feature_column": {"required": True, "aliases": ["gene", "gene_id", "geneid", "symbol", "feature", "id", "ensembl", "ensembl_id"]},
            "value_columns": {"type": "number", "min": 0, "integer": True, "min_count": 1},
            "rows": {"unique_feature_ids": True, "min_rows": 1},
            "semantics": {"scale": "raw_counts"},
        },
    )
)

_register(
    DataProfile(
        name="expression_matrix",
        kind="matrix",
        description="Gene expression matrix with values on a declared scale (counts/tpm/fpkm/logcpm/other).",
        aliases=("normalized_matrix", "expression"),
        schema={
            "layout": "features_x_samples",
            "feature_column": {"required": True, "aliases": ["gene", "gene_id", "geneid", "symbol", "feature", "id", "ensembl", "ensembl_id"]},
            "value_columns": {"type": "number"},
            "rows": {"unique_feature_ids": True, "min_rows": 1},
            "semantics": {"scale": "declared", "allowed_scales": ["counts", "tpm", "fpkm", "logcpm", "other"]},
        },
    )
)

_register(
    DataProfile(
        name="sample_metadata",
        kind="table",
        description="One row per sample with sample identifier and group/condition columns.",
        aliases=("sample_group_table", "group_table", "metadata"),
        schema={
            "required_columns": ["sample", "group"],
            "column_aliases": {
                "sample": ["sample", "sampleid", "sample_id", "sample_name", "samplename", "gsm", "id", "name", "样本", "样本id", "样本名"],
                "group": ["group", "condition", "treatment", "class", "status", "type", "label", "phenotype", "分组", "组别", "处理", "条件"],
            },
            "rows": {"unique_sample_ids": True, "min_rows": 2},
        },
    )
)

_register(
    DataProfile(
        name="de_result",
        kind="table",
        description="Differential expression result table with gene, logFC, pvalue, padj.",
        aliases=("de_result_table",),
        schema={
            "required_columns": ["gene", "logFC", "pvalue", "padj"],
            "column_aliases": {
                "gene": ["gene", "gene_id", "geneid", "symbol", "gene_symbol", "feature", "id", "ensembl"],
                "logFC": ["logfc", "log2fc", "log2foldchange", "log2_fold_change", "logfoldchange", "lfc"],
                "pvalue": ["pvalue", "p_value", "pval", "p.value", "p", "praw", "rawp"],
                "padj": ["padj", "p_adj", "padjust", "adjusted_pvalue", "fdr", "qvalue", "qval", "adjp"],
            },
            "value_rules": {
                "pvalue": {"min": 0.0, "max": 1.0},
                "padj": {"min": 0.0, "max": 1.0},
            },
            "rows": {"min_rows": 1},
        },
    )
)

_register(
    DataProfile(
        name="gene_list",
        kind="table",
        description="Single-column or keyed list of gene identifiers.",
        schema={
            "required_columns": ["gene"],
            "column_aliases": {
                "gene": ["gene", "gene_id", "geneid", "symbol", "gene_symbol", "id", "ensembl", "feature"],
            },
            "rows": {"min_rows": 1},
        },
    )
)

_register(
    DataProfile(
        name="survival_data",
        kind="table",
        description="Survival dataset with time, event status and optional covariates.",
        schema={
            "required_columns": ["time", "event"],
            "column_aliases": {
                "time": ["time", "os_time", "os.time", "survival_time", "survival_time_days", "follow_up", "futime", "time_days"],
                "event": ["event", "status", "os_status", "os.status", "dead", "vital_status", "event_status", "censor"],
            },
            "value_rules": {
                "time": {"min": 0.0},
                "event": {"allowed": [0, 1]},
            },
            "rows": {"min_rows": 2},
        },
    )
)

_register(
    DataProfile(
        name="clinical_table",
        kind="table",
        description="Clinical annotation table (one row per sample/patient).",
        schema={
            "required_columns": [],
            "rows": {"min_rows": 1},
        },
    )
)

_register(
    DataProfile(
        name="enrichment_result",
        kind="table",
        description="Enrichment analysis result table (term, p-value/FDR, gene counts).",
        aliases=("enrichment_result_table",),
        schema={
            "required_columns": ["term", "pvalue"],
            "column_aliases": {
                "term": ["term", "pathway", "description", "id", "name", "gene_set", "term_name"],
                "pvalue": ["pvalue", "p_value", "pval", "p"],
                "padj": ["padj", "p_adj", "fdr", "qvalue", "adjusted_pvalue"],
                "gene_count": ["count", "gene_count", "overlap_size", "size", "ngenes"],
            },
            "rows": {"min_rows": 1},
        },
    )
)

_register(
    DataProfile(
        name="ranked_gene_list",
        kind="table",
        description="Ranked gene list with unique gene identifiers and an explicit signed rank metric (positive=up, negative=down).",
        schema={
            "required_columns": ["gene_id", "rank_metric"],
            "column_aliases": {
                "gene_id": ["gene_id", "geneid", "gene", "gene_symbol", "symbol", "feature", "id"],
                "rank_metric": ["rank_metric", "rank_score", "score", "stat", "logfc", "log2foldchange", "lfc"],
                "rank": ["rank", "rank_order", "rank_position"],
            },
            "rows": {"min_rows": 2},
        },
    )
)

# Legacy-compatible technical profiles kept in the same registry so that
# ``profile:<name>`` declared in existing ``skill.md`` files resolves uniformly.
_register(
    DataProfile(
        name="generic_table",
        kind="table",
        description="Any delimited table (legacy preflight profile).",
        aliases=("table",),
        schema={"required_columns": [], "rows": {"min_rows": 0}},
    )
)
_register(
    DataProfile(
        name="gmt",
        kind="text",
        description="Gene Matrix Transposed gene-set file (GMT).",
        schema={"format": "gmt", "min_lines": 1},
    )
)
_register(
    DataProfile(
        name="series_matrix",
        kind="text",
        description="GEO series matrix file.",
        schema={"format": "geo_series_matrix", "min_lines": 1},
    )
)
_register(
    DataProfile(
        name="expression_source",
        kind="matrix",
        description="User-provided expression source of any supported layout; imported via expression_import.",
        schema={"layout": "any", "semantics": {"scale": "declared"}},
    )
)


def profile_names(*, include_legacy: bool = True) -> list[str]:
    names = sorted({p.name for p in _PROFILES.values()})
    if include_legacy:
        names += sorted(
            alias for alias, p in _PROFILES.items() if alias not in {q.name for q in _PROFILES.values()}
        )
    return sorted(set(names))


def get_profile(name: str) -> DataProfile:
    key = (name or "").strip()
    if key.startswith("profile:"):
        key = key.split(":", 1)[1].strip()
    try:
        return _PROFILES[key]
    except KeyError:
        raise KeyError(
            f"unknown data profile {name!r}; available: {profile_names(include_legacy=True)}"
        ) from None


def list_profiles(*, include_legacy: bool = False) -> list[DataProfile]:
    unique: dict[str, DataProfile] = {}
    for profile in _PROFILES.values():
        if include_legacy or profile.name not in {"generic_table", "gmt", "series_matrix", "expression_source"}:
            unique[profile.name] = profile
    return [unique[k] for k in sorted(unique)]


def profile_schema(name: str) -> dict[str, Any]:
    return dict(get_profile(name).schema)
