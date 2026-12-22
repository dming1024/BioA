# BioA 数据标准规范（DATA_STANDARD v1）

实现位置：`bioa/data/`。

## 1. 核心原则

1. **Flexible Input**：接受 CSV / TSV / TXT（含 `.gz`、UTF-8/GB18030/Big5/Shift-JIS）
   与 XLSX（stdlib 解析，可选 openpyxl；`.xls` 明确拒绝并提示另存）。
2. **确定性转换**：所有转换由声明式 op 目录执行，LLM 不得生成任意转换代码。
3. **不改变数据语义**：禁止自动 log/线性转换、禁止擅自取整、禁止擅自改变分组；
   涉及语义的转换必须 `requires_confirmation=True` 并在用户确认后才能执行。
4. **原始文件只读**：适配结果写入新目录，记录源/目标 SHA-256。
5. **状态显式**：DatasetSpec 字段状态只能是 `user_provided` / `system_inferred` /
   `user_confirmed` / `undetermined`；关键字段（`experimental_design`、`expression_scale`）
   推断值必须确认后才能用于确证性分析。

## 2. 标准 Data Profile

| Profile | 类型 | 必需列/约束 | 兼容别名 |
|---|---|---|---|
| `counts_matrix` | matrix | 特征列 + 样本列；非负整数 | `raw_counts` |
| `expression_matrix` | matrix | 特征列 + 样本列；数值，声明尺度 | `normalized_matrix`, `expression` |
| `sample_metadata` | table | `sample`, `group`；样本 ID 唯一 | `sample_group_table`, `group_table`, `metadata` |
| `de_result` | table | `gene, logFC, pvalue, padj`；p/FDR ∈ [0,1] | `de_result_table` |
| `gene_list` | table | `gene` | — |
| `survival_data` | table | `time >= 0`, `event ∈ {0,1}` | — |
| `clinical_table` | table | 任意临床注释列 | — |
| `enrichment_result` | table | `term, pvalue`（可选 padj/count） | `enrichment_result_table` |
| 兼容技术 profile | — | `generic_table`(`table`), `gmt`, `series_matrix`, `expression_source` | 既有 `skill.md` 继续可用 |

所有 profile 定义在 `get_profile(name).schema` 中，含 `column_aliases` / `value_rules` 等
声明式约束。

## 3. DatasetSpec

```python
DatasetSpec(
    dataset_id="ds-...",
    assay_type="bulk_rnaseq",
    data_type="counts_matrix",
    files=[DatasetFile(path, role, format, sha256, size_bytes, read_only=True)],
    feature_id={...}, sample_metadata={...}, expression_scale="counts",
    experimental_design={"groups": {...}},
    quality_report={...}, field_confidence={...}, source_information={...},
    fields={field: FieldRecord(value, status, source, evidence, confidence)},
    warnings=[...],
)
```

- `set_user_provided(field, value)` / `set_inferred(field, value)` / `confirm(field)` /
  `mark_undetermined(field)`。
- `requires_confirmation()` 返回关键字段中尚未确认的列表。
- `save()/loads()` JSON 持久化；`validate_dataset_spec(spec, profile)` 做结构校验并
  阻止未确认关键字段。

## 4. Data Profiler

`DataProfiler().inspect(path) -> ProfileResult`（无 LLM）：

- 文件：format、encoding、delimiter、header_row、sample/truncated 行数；
- 结构：orientation（`features_x_samples` / `samples_x_features` / `table`）、
  feature_column、sample_columns、metadata_columns、numeric_columns；
- 质量：missing_cells/ratio、duplicate_rows、duplicate_feature_ids、gene_id_type
  （ensembl/entrez/symbol/mixed/unknown）；
- 尺度证据（仅提示，非事实）：min/max、has_negative、integer_ratio、all_integer、
  `expression_scale_hint` ∈ {counts_like, integer_ambiguous, log_like,
  continuous_nonnegative, log_or_normalized}，附 `scale_evidence.reason`；
- 候选 profile 及评分（`candidate_profiles`）。

## 5. DataAdapter 接口

```python
adapter = DataAdapter()
view = adapter.inspect(path)                         # ProfileResult
proposal = adapter.propose(path, "counts_matrix",
                           confirmed_scale=None, mapping=None)
transformed = adapter.transform(path, proposal)      # 未确认的语义转换会抛 DataSemanticError
report = adapter.validate(transformed, "counts_matrix")
out = adapter.materialize(transformed, out_dir)      # CSV + *.adaptation.json
```

`propose()` 返回：

```json
{
  "source": "...",
  "target_profile": "counts_matrix",
  "operations": [{"op": "transpose_table", "params": {...}}, ...],
  "warnings": [],
  "requires_confirmation": false,
  "confirmation_reasons": [],
  "observed": {...},
  "scale_semantics": {"source_hint": "counts_like", "declared_scale": null, "scale_changed": false}
}
```

`materialize()` 写出 `*.adaptation.json`（Roadmap 1.4 操作记录）：

```json
{
  "schema_version": "bioa.adaptation_record/v1",
  "source": "expression.xlsx", "source_sha256": "...",
  "target_profile": "counts_matrix",
  "operations": [...], "warnings": [], "confirmed": true,
  "output": ".../standard_counts_matrix.csv", "output_sha256": "...",
  "n_rows": 24, "n_cols": 5, "scale_semantics": {...}
}
```

支持的操作复用 `bioa.execution.adapters` 固定目录：`transcode_text`,
`transpose_table`, `rename_columns`, `rename_first_column`, `select_columns`,
`reorder_columns`, `drop_blank_rows`, `trim_values`, `rename_column_values`,
`filter_rows`, `dedupe_first_column_sum`, `melt_group_indicator`。

## 6. Interactive Data Interview

`DataInterviewer(spec, target_profile)`：

1. `apply_profile_result(profile_result)` 将识别结果写入 `SYSTEM_INFERRED`（不确认）；
2. `next_question()` 每次只返回一个关键问题：
   - `experimental_design`（分组归属）；
   - `expression_scale`（counts/tpm/fpkm/logcpm/other）；
   - `method_compatibility`（非 counts 输入请求 DESeq2/edgeR 时建议改用 limma，
     或明确继续且标记 exploratory）；
3. `answer(question_id, value)` 写回 DatasetSpec 并返回后续提示；
4. 已确认字段不会重复询问。

## 7. 验收对应

- CSV/TSV/XLSX 同一数据 → 相同标准输入（`test_data_layer.py::test_adapter_csv_tsv_xlsx_materialize_same_standard_input`）。
- 不同表头映射（`test_adapter_table_profile_renames_alias_columns`）。
- 不确定性通过访谈澄清（`test_interviewer_*`）。
- 不擅自改变尺度或分组（`test_adapter_never_changes_expression_scale_and_requires_confirmation`）。
- 原始文件保持只读（哈希对比测试）。
- 每个标准 Profile 有 Schema 与测试（`test_profiler_*`）。
