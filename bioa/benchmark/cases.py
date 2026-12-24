"""Built-in benchmark cases for Tier-1 differential expression (Phase 3.3).

Each case specifies deterministic input files, a user prompt and expected
outcomes (recognition, adapter behaviour, QC blockers/warnings, routing and
extracted parameters).  ``materialize_case`` writes the case under
``benchmarks/<skill>/<name>/`` with ``input/`` files, ``expected/`` outputs
and a machine-readable ``case.json``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SAMPLES = ["ctrl_1", "ctrl_2", "ctrl_3", "ctrl_4", "trt_1", "trt_2", "trt_3", "trt_4"]
GENES = [f"G{i:03d}" for i in range(1, 25)]


def _base_counts(n_samples: int = 8, *, drop_trt: bool = False) -> dict[str, list[int]]:
    """Deterministic synthetic counts with planted DE genes."""
    data: dict[str, list[int]] = {}
    for gi, gene in enumerate(GENES):
        base = 20 + (gi * 17) % 80
        row: list[int] = []
        for si in range(n_samples):
            val = base + (si * 7 + gi * 3) % 11
            if si >= 4 and not drop_trt:
                if gi < 6:  # up-regulated in treated
                    val *= 4
                elif gi < 10:  # down-regulated in treated
                    val = max(1, val // 4)
            row.append(int(val))
        data[gene] = row
    return data


def _counts_rows(data: dict[str, list[int]], samples: list[str]) -> list[list[str]]:
    return [[g] + [str(v) for v in vals] for g, vals in data.items()]


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join([",".join(header)] + [",".join(r) for r in rows]) + "\n",
        encoding="utf-8",
    )


@dataclass
class CaseSpec:
    name: str
    skill: str = "differential_expression"
    description: str = ""
    prompt: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    files: dict[str, tuple[list[str], list[list[str]]]] = field(default_factory=dict)
    expected: dict[str, Any] = field(default_factory=dict)
    synthetic_summary: dict[str, Any] | None = None
    synthetic_de_rows: list[list[str]] | None = None


def _standard_counts_rows() -> list[list[str]]:
    return _counts_rows(_base_counts(8), SAMPLES)


def _standard_group() -> tuple[list[str], list[list[str]]]:
    rows = [[s, "control" if s.startswith("ctrl") else "treated"] for s in SAMPLES]
    return ["sample", "group"], rows


def _standard_de_outputs() -> tuple[dict[str, Any], list[list[str]]]:
    data = _base_counts(8)
    rows: list[list[str]] = []
    n_sig = n_up = n_down = 0
    for gi, gene in enumerate(GENES):
        vals = data[gene]
        mean_c = sum(vals[:4]) / 4
        mean_t = sum(vals[4:]) / 4
        import math

        lfc = math.log2((mean_t + 1) / (mean_c + 1))
        if gi < 6:
            p, padj = 1e-6, 1e-4
        elif gi < 10:
            p, padj = 5e-5, 5e-4
        else:
            p, padj = 0.4, 0.8
        if padj < 0.05 and abs(lfc) >= 1.0:
            n_sig += 1
            if lfc > 0:
                n_up += 1
            else:
                n_down += 1
        rows.append([gene, f"{lfc:.4f}", f"{p:.6g}", f"{padj:.6g}"])
    summary = {
        "method": "limma-voom",
        "contrast": "treated_vs_control",
        "expression_type": "counts",
        "inference_type": "confirmatory",
        "treatment": "treated",
        "control": "control",
        "n_tested": len(GENES),
        "n_significant": n_sig,
        "n_up": n_up,
        "n_down": n_down,
    }
    return summary, rows


_STD_HEADER, _STD_GROUP_ROWS = _standard_group()
_SUM, _DE_ROWS = _standard_de_outputs()


def _make_cases() -> list[CaseSpec]:
    cases: list[CaseSpec] = []
    std_files = {
        "counts.csv": (["gene"] + SAMPLES, _standard_counts_rows()),
        "group.csv": (_STD_HEADER, _STD_GROUP_ROWS),
    }
    std_expected = {
        "profile": {"data_type": "counts_matrix", "orientation": "features_x_samples",
                    "scale_hint_source": ["counts_like"]},
        "adapter": {"requires_confirmation": False},
        "qc_blockers": [],
        "qc_warnings": [],
        "qc_codes_present": ["contrast_valid"],
        "expected_skill": "differential_expression",
        "expected_contrast": "treated_vs_control",
        "expected_method": "limma",
        "output_qc_ok": True,
    }
    std_prompt = "请对 treated 和 control 做差异分析，对比 treated_vs_control，方法用 limma"

    cases.append(CaseSpec(
        name="standard_counts", description="Standard counts matrix with replicates and planted DE genes",
        prompt=std_prompt, params={"contrast": "treated_vs_control", "method": "limma", "expression_type": "counts"},
        files=std_files, expected=std_expected,
        synthetic_summary=_SUM, synthetic_de_rows=_DE_ROWS,
    ))

    # low_sample_size: one replicate per group
    low_samples = ["ctrl_1", "trt_1"]
    cases.append(CaseSpec(
        name="low_sample_size", description="No biological replicates (1 sample per group)",
        prompt=std_prompt, params={"contrast": "treated_vs_control", "method": "limma"},
        files={
            "counts.csv": (["gene"] + low_samples,
                           _counts_rows(_base_counts(2), low_samples)),
            "group.csv": (["sample", "group"], [["ctrl_1", "control"], ["trt_1", "treated"]]),
        },
        expected={
            "profile": {"data_type": "counts_matrix", "orientation": "features_x_samples"},
            "adapter": {"requires_confirmation": False},
            "qc_blockers": [
                "insufficient_biological_replicates_n1",
                "insufficient_replicates",
                "zero_residual_df",
            ],
            "qc_codes_present": [],
            "expected_skill": "differential_expression",
            "expected_contrast": "treated_vs_control",
        },
    ))

    # missing_values: empty cells in two samples
    missing_rows = _standard_counts_rows()
    missing_rows[3][2] = ""
    missing_rows[7][5] = ""
    cases.append(CaseSpec(
        name="missing_values", description="Counts matrix with missing cells",
        prompt=std_prompt, params={"contrast": "treated_vs_control", "method": "limma"},
        files={
            "counts.csv": (["gene"] + SAMPLES, missing_rows),
            "group.csv": (_STD_HEADER, _STD_GROUP_ROWS),
        },
        expected={
            "profile": {"data_type": "counts_matrix", "orientation": "features_x_samples"},
            "adapter": {"requires_confirmation": False},
            "qc_warnings_include": ["missing_values"],
            "qc_blockers": [],
            "expected_skill": "differential_expression",
            "expected_contrast": "treated_vs_control",
        },
    ))

    # duplicate_genes
    dup_rows = [list(r) for r in _standard_counts_rows()]
    dup_rows.append(list(dup_rows[0]))
    cases.append(CaseSpec(
        name="duplicate_genes", description="Duplicate gene IDs requiring aggregation",
        prompt=std_prompt, params={"contrast": "treated_vs_control", "method": "limma"},
        files={
            "counts.csv": (["gene"] + SAMPLES, dup_rows),
            "group.csv": (_STD_HEADER, _STD_GROUP_ROWS),
        },
        expected={
            "profile": {"data_type": "counts_matrix", "orientation": "features_x_samples",
                        "duplicate_feature_ids_min": 1},
            "adapter": {"requires_confirmation": True},
            "qc_blockers": ["duplicate_genes"],
            "expected_skill": "differential_expression",
            "expected_contrast": "treated_vs_control",
        },
    ))

    # non_counts: decimal expression (TPM-like)
    tpm_rows = []
    for gi, gene in enumerate(GENES):
        vals = []
        for si in range(8):
            v = ((gi * 13 + si * 5) % 40) / 7.0 + 0.3
            if si >= 4 and gi < 6:
                v *= 3
            vals.append(f"{v:.2f}")
        tpm_rows.append([gene] + vals)
    cases.append(CaseSpec(
        name="non_counts", description="Non-count expression matrix (TPM-like decimals); explicit counts method must be flagged",
        prompt="请用 deseq2 对 treated 和 control 做差异分析，对比 treated_vs_control，表达类型为 tpm",
        params={"contrast": "treated_vs_control", "method": "deseq2", "expression_type": "tpm"},
        files={
            "counts.csv": (["gene"] + SAMPLES, tpm_rows),
            "group.csv": (_STD_HEADER, _STD_GROUP_ROWS),
        },
        expected={
            "profile": {"data_type_nonempty": True, "orientation": "features_x_samples"},
            "adapter": {"requires_confirmation": True},
            "qc_blockers": ["scale_method_mismatch", "non_count_for_count_method"],
            "expected_skill": "differential_expression",
            "expected_contrast": "treated_vs_control",
        },
    ))

    # batch_confounded
    batch_rows = [
        [s, "control" if s.startswith("ctrl") else "treated",
         "batch1" if s.startswith("ctrl") else "batch2"]
        for s in SAMPLES
    ]
    cases.append(CaseSpec(
        name="batch_confounded", description="Batch perfectly confounded with group",
        prompt=std_prompt, params={"contrast": "treated_vs_control", "method": "limma"},
        files={
            "counts.csv": (["gene"] + SAMPLES, _standard_counts_rows()),
            "group.csv": (["sample", "group", "batch"], batch_rows),
        },
        expected={
            "profile": {"data_type": "counts_matrix", "orientation": "features_x_samples"},
            "adapter": {"requires_confirmation": False},
            "qc_blockers": ["batch_confounded", "design_rank_deficient"],
            "qc_warnings_include": ["batch_present"],
            "expected_skill": "differential_expression",
            "expected_contrast": "treated_vs_control",
        },
    ))

    # paired_design
    paired_samples = ["P1_ctrl", "P1_trt", "P2_ctrl", "P2_trt", "P3_ctrl", "P3_trt"]
    paired_group = [
        ["P1_ctrl", "control", "P1"], ["P1_trt", "treated", "P1"],
        ["P2_ctrl", "control", "P2"], ["P2_trt", "treated", "P2"],
        ["P3_ctrl", "control", "P3"], ["P3_trt", "treated", "P3"],
    ]
    base_paired = _base_counts(6)
    paired_counts = {g: _base_counts(8)[g][:3] + _base_counts(8)[g][4:7] for g in GENES}
    cases.append(CaseSpec(
        name="paired_design", description="Paired design (same patients in both groups)",
        prompt=std_prompt, params={"contrast": "treated_vs_control", "method": "limma"},
        files={
            "counts.csv": (["gene"] + paired_samples, _counts_rows(paired_counts, paired_samples)),
            "group.csv": (["sample", "group", "patient"], paired_group),
        },
        expected={
            "profile": {"data_type": "counts_matrix", "orientation": "features_x_samples"},
            "adapter": {"requires_confirmation": False},
            "qc_blockers": [],
            "qc_codes_present": ["contrast_valid"],
            "expected_skill": "differential_expression",
            "expected_contrast": "treated_vs_control",
        },
    ))

    # invalid_metadata: missing group column
    cases.append(CaseSpec(
        name="invalid_metadata", description="Metadata lacks group column (must be blocked)",
        prompt=std_prompt, params={"contrast": "treated_vs_control", "method": "limma"},
        files={
            "counts.csv": (["gene"] + SAMPLES, _standard_counts_rows()),
            "group.csv": (["sample"], [[s] for s in SAMPLES]),
        },
        expected={
            "profile": {"data_type": "counts_matrix", "orientation": "features_x_samples"},
            "adapter": {"requires_confirmation": True, "target_profile": "sample_metadata"},
            "qc_blockers": ["missing_group_column"],
            "expected_skill": "differential_expression",
            "expected_contrast": "treated_vs_control",
        },
    ))
    return cases


CASES: list[CaseSpec] = _make_cases()
CASES_BY_NAME = {c.name: c for c in CASES}


def materialize_case(case: CaseSpec, root: str | Path) -> Path:
    """Write a case's input files, expected outputs and ``case.json``."""
    case_dir = Path(root) / case.skill / case.name
    input_dir = case_dir / "input"
    for filename, (header, rows) in case.files.items():
        _write_csv(input_dir / filename, header, rows)
    if case.synthetic_de_rows is not None and case.synthetic_summary is not None:
        exp_dir = case_dir / "expected"
        _write_csv(exp_dir / "DE_result.csv", ["gene", "logFC", "pvalue", "padj"], case.synthetic_de_rows)
        (exp_dir / "de_summary.json").write_text(
            json.dumps(case.synthetic_summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    meta = {
        "name": case.name,
        "skill": case.skill,
        "description": case.description,
        "prompt": case.prompt,
        "params": case.params,
        "inputs": sorted(case.files),
        "expected": case.expected,
    }
    (case_dir / "case.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return case_dir
