# 测试基线报告（Phase 0）

- 执行时间：2026-12-22
- 命令：`.venv/bin/python -m pytest -q --tb=short`
- Python：3.13（项目 venv，`pyproject.toml` requires-python >=3.11）
- 耗时：562.15s（含真实 R 技能执行）

## 结果

| 指标 | 数量 |
|---|---|
| 通过 | 344 |
| 失败 | 7 |
| 跳过 | 0 |

## 失败清单与原因

全部 7 个失败均为同一根因：合成测试数据上 DESeq2
`estimateDispersionsFit()` 报错
“all gene-wise dispersion estimates are within 2 orders of magnitude from the minimum value…”，
进程 exit_code=1。

| 测试 | 说明 |
|---|---|
| `tests/test_agent_usability.py::test_de_skill_executes_with_chinese_group_labels` | DE 执行 |
| `tests/test_de_skill_e2e.py::test_de_skill_noncounts_explicit_method_is_respected_with_warning[deseq2]` | 非 counts 指定 DESeq2 |
| `tests/test_execution_service.py::test_execute_and_record_flushes_but_does_not_commit_and_records_confirmation` | execute_and_record |
| `tests/test_execution_service.py::test_execute_and_record_omits_optional_provenance_keys_when_none` | execute_and_record |
| `tests/test_execution_service.py::test_execute_and_record_with_relative_data_dir` | execute_and_record |
| `tests/test_generalization_inputs.py::test_expression_import_per_sample_service_flow_rule_mode` | import→DE 流程 |
| `tests/test_tcga_download.py::test_tcga_download_service_handoff_to_import_and_de` | TCGA→DE 流程 |

## 处理原则

- 不降低断言、不删除失败测试。
- 该问题属既有缺陷（DESeq2 拟合退化时未回退/提示），应在 Phase 3
  （Scientific QC / 执行可靠性）阶段修复：在 `skills/differential_expression/lib/analysis.R`
  对 `estimateDispersionsFit` 失败做显式捕获与可配置回退（使用 gene-wise dispersion
  估计并记录 warning），修复后复跑上述 7 项。

## Phase 3 修复记录（2026-12-22 后续）

上述 7 个失败已通过 `skills/differential_expression/lib/analysis.R` 中 DESeq2
`estimateDispersionsFit` 退化回退修复：捕获离散度拟合错误后按 DESeq2 官方建议
使用 gene-wise dispersion（`estimateDispersionsGeneEst` + `dispGeneEst`）继续
`nbinomWaldTest`，并在 `de_summary.json` 的 `warnings` 中明确记录该回退。
7 个原失败测试复跑全部通过。
