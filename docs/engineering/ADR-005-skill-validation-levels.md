# ADR-005 — Skill validation levels and hashing

- **Status:** Accepted (WP0, 2026-12-29)
- **Context:** BioA 2.0 specification §5; baseline audit
  `docs/engineering/BIOA_2_BASELINE.md` §4 (WP1).

## Decision

1. Keep existing `contract_hash()` semantics unchanged for backward
   compatibility: it continues to hash `skill.md` bytes (used as
   `contract_sha256` in provenance/manifests).
2. Introduce separate hash helpers/concepts (additive):
   - `entrypoint_hash(contract)`: SHA-256 of the declared entrypoint file
     (e.g. `lib/analysis.R`), exposed in a stable `sha256:<hex>` format where
     used by new reports (legacy `contract_sha256` remains bare hex).
   - `package_hash(contract)`: deterministic SHA-256 over contract + declared
     entrypoint/library files (relative paths + bytes), excluding local caches
     and validation outputs, so validation evidence can be invalidated when
     code changes.
3. Full validation framework (L0–L4, report schema
   `bioa.skill_validation/v1`, package `tests/`/`fixtures/`/`expected/`/
   `validation/`, stale detection, `--validate-skill`, known-answer scientific
   tests) belongs to WP1, not WP0.
4. A Skill must never be presented as validated merely because tests pass;
   levels bind to exact hashes once WP1 implements reports.

## Consequences

- Existing manifest/provenance fields and tests remain valid.
- WP1 can implement hash-bound validation reports without breaking Skill
  contracts or the existing capability audit.
- Helpers are available for WP1 and tests; no existing Skill files are modified
  in WP0.

## Implementation (WP0)

- `bioa/skills/base.py`: preserve `contract_hash()`, add `entrypoint_hash()`
  and `package_hash()` helpers.

## Implementation (WP1)

- `bioa/validation/validation_levels.py`: L0–L4 definitions and effective
  status enum (`VALID` / `STALE` / `FAILED` / `NOT_VALIDATED`).
- `bioa/validation/validation_report.py`: `bioa.skill_validation/v1` report
  parser/validator. Rejects unknown fields, failing tests in a validated
  report, level promotion without passing evidence at every lower level,
  L2+ reports without datasets/expected results/tolerances, and L4 reports
  without an explicit non-automated expert reviewer.
- `bioa/validation/hash_verification.py`: compares report hashes against
  current `contract_hash()` / `entrypoint_hash()` / `package_hash()`; any
  mismatch (or Skill version mismatch) makes the report `STALE`. It also
  verifies every dataset and expected-results file referenced in
  `report.datasets` by recomputing SHA-256 (relative paths resolve against the
  Skill package directory); a modified/missing file, missing recorded hash, or
  mismatched hash marks the report `STALE`.
- `bioa/validation/skill_suites.py`: executable L1 suites for Wave A Skills
  (`explore_data`, `normalize_expression`, `deg_heatmap`,
  `enrichment_analysis`, `gsea_prerank`) and L2 known-answer suite for
  `differential_expression`. Suites run in temporary workspaces through the
  normal `SkillExecutor`; expected values live in each Skill's
  `validation/expected/expected_results.yaml`. The DE L2 suite additionally
  verifies volcano-renderer input correspondence (required plot fields, point
  count, renderer up/down/NS counts vs `DE_result.csv`), explicitly rejects
  unsupported `method` values, and verifies an explicitly requested supported
  method (`edger`) is preserved rather than silently substituted. BH p-value
  comparison uses `rel_tol=1e-6` with `abs_tol=0.0` for nonzero adjusted
  p-values (no overly permissive absolute tolerance).
- `bioa/validation/skill_validator.py`: static report validation, stale
  detection, suite execution and report generation.
- `bioa/cli.py`: `--validate-skill <skill>` (static) plus opt-in
  `--validate-skill-execute` / `--write-validation-report`, and
  `--validate-skill-level` / `--level <L0-L4>` to require a VALID report at
  or above the requested level. `scripts/ci_check.sh` validates the hashes of
  every checked-in `validation_report.yaml` so a changed Skill script turns
  CI red via stale-report detection.
- Reports live at `skills/<skill>/validation/validation_report.yaml`. Only
  `differential_expression` is L2; the five Wave A Skills are L1; the other
  21 Skills remain `NOT_VALIDATED`. No Skill is L3 or L4.
- `package_hash()` inclusion rules (relative to the Skill package directory):
  `skill.md`, the declared entrypoint, and every regular file recursively under
  `lib/` and `resources/` (static resources that can affect scientific output,
  e.g. GMT gene sets). Exclusion rules: top-level trees outside the allow-list
  are excluded, including `validation/` (reports/fixtures/expected results),
  `tests/`, `fixtures/`, `expected/` and generated output directories; within
  included roots, cache dirs (`__pycache__`, `.git`, `.pytest_cache`,
  `.mypy_cache`, `.ruff_cache`), hidden files, and temporary/compiled files
  (`.pyc`, `.pyo`, `.tmp`, `.swp`, `.swo`, `.bak`, `~`) are skipped. Reports
  therefore never affect their own package hash (no circular hashing), while a
  changed analysis-relevant resource invalidates the report via `STALE`.
- All six validation reports were regenerated after the dataset-hash,
  resource-hash and DE L2 suite updates (see work memo for the local
  environment recorded in the reports).
