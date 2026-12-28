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

## 7. 数据子集选择（Sample Selection）

用户驱动的最小分析集合通过统一的 `bioa.sample_selection/v1` 对象表达：

```json
{
  "schema": "bioa.sample_selection/v1",
  "keep_groups": ["Cancer", "Benign"],
  "excluded_groups": ["Surveillance"],
  "keep_samples": ["ST-1", "ST-2"],
  "excluded_samples": ["ST-15"],
  "explicit_sample_filter": true,
  "source_text": "只保留 Cancer 和 Benign 组并排除 ST-15"
}
```

- 解析入口：`bioa/data/selection.py::build_sample_selection`
  （分组解析由 `bioa/data/group_table.py::parse_group_selection_text` 提供；
  样本 ID 列表、区间、排除与中英文表达由 `parse_sample_selection_text` 解析）。
  支持“只分析其中两个分组”等未指明具体分组时的澄清追问
  （`group_subset_clarification` 列出可选分组）。
- 角色识别/应用入口：`bioa/data/preprocessing.py`（`inspect_input_roles` /
  `build_selection_scope` / `apply_sample_selection`），由
  `bioa/execution/preflight.py::prepare_input_adaptation(sample_selection=...)` 调用。
  在格式 profile 适配和 QC 之前完成筛选，复用 `adapters.py` 的固定 op 目录，
  输出到 `normalized/<skill>/<task_id>/selection/`；若输入格式尚不规范（例如宽表分组矩阵），
  先执行确定性格式规范化再筛选。
- 跨技能覆盖：不再局限于 `counts_matrix + sample_group_table`；
  `expression_matrix`、通用数值表达矩阵（如 WGCNA/drug-response 的 `expression`）、
  通用元数据/traits/batch 表（如 `batch_correction` 的 `metadata`）以及 sample-level
  临床/样本表都会按 sample 列同步过滤行或按样本列过滤矩阵，保持其他注释/协变量列不变。
- 约束：
  - 分组表存在 `sample`/`group`（或可识别分组列）时按分组和样本同时过滤行；
    表达矩阵按选中样本过滤样本列（转置矩阵过滤行）；非样本注释列保留；
  - 无分组表的 counts-only 技能支持显式样本 ID 筛选；若请求按分组筛选但不存在
    可识别分组表，则阻断并给出“提供 sample,group 分组表 / 改用样本 ID”等处理建议；
  - 空白分组/样本行等数据质量缺陷不会被筛选掩盖，直接阻断并要求修复；
  - 原始文件只读，筛选记录写入 adaptation record、`Artifact.meta_json.selection`
    与 `ProvenanceRecord`；
  - 选择结果与实际样本/分组核对，不存在的分组/样本报错；
  - “使用全部样本/取消筛选”会恢复原始输入路径。

## 8. 预处理与不可修复问题的处理建议（Preprocessing & Remediation）

预处理是 BioA 自身的确定性系统能力（不是分析技能，也不由 LLM 生成代码），
与认证分析技能严格分层：

| 层 | 位置 | 职责 |
|---|---|---|
| 格式适配 | `bioa/execution/adapters.py`、`preflight.py` | CSV/TSV/TXT(.gz)/XLSX 读取与 XLSX→UTF-8 CSV 转换；转置、注释列剔除、列名/别名规范化、宽表分组展开、空基因 ID 丢弃、样本名对齐；`.xls` 明确阻断并建议另存为 `.xlsx`/CSV |
| 通用子集预处理 | `bioa/data/preprocessing.py` | 识别矩阵/分组表/样本表/目录角色；对**所有相关输入**同步应用样本/分组筛选；格式不规范时先规范化再筛选 |
| 处理建议 | `bioa/data/remediation.py` | 对无法安全自动修复的阻断问题按 issue code 生成具体步骤/示例/可选策略（缺失值不静默填补、重复基因需 annotation+policy、样本 ID 对齐、系列矩阵先拆分等） |
| 编排与审计 | `bioa/agent/project_chat.py`、`preflight.py`、`execution/adapters.py` | 预处理副本写入 `normalized/`；筛选/适配写入 proposal、Artifact.meta_json、ProvenanceRecord；随后自动构建/调用对应认证技能方案（执行仍按审批流确认） |

- 不可安全自动修复的数据质量问题（缺失表达值、重复基因/样本、样本 ID 不一致、
  ranked list 方向冲突等）不会为了“跑通”而静默删改；`remediation_advice()` 会给出
  可执行修正建议，并在阻断消息中显示“处理建议”。
- 原始文件永不修改；所有适配/筛选输出为新的规范化 CSV 副本并记录源/目标 SHA-256 与 ops。
- XLSX 只读取第一个工作表；多工作表请先分别导出为 CSV/XLSX。
- **系统不变量（详见 `docs/ARCHITECTURE.md` §0）**：任何具备样本/分组维度的技能输入都
  支持用户选择部分数据；有效子集直接进入认证技能方案，仅在所选子集无法满足技能
  `preconditions`/QC（如 `min_samples`/`min_rows`/`min_genes`/`min_events`、组内重复
  不足、设计不可识别等）时阻断并给出“当前筛选 + 未满足项 + 放宽建议”的提醒，不会
  静默回退全量数据或静默修改数据语义。`subset_requirement_blockers` 与
  `format_subset_requirement_message` 实现该门禁，preflight 的 proposal 前路径统一调用。

## 8.1 用户声明的列映射（Column Mapping）

认证技能脚本不可修改、对输入列名有固定要求。当用户数据列名与技能所需列名不一致
（如数据列为 `a1,a2,a3`，技能要求 `sab,abc,scd`），且用户在自然语言中**明确指出**
对应关系时，BioA 自身在预处理阶段确定性完成列重命名：

```text
a1就是sab, a2就是abc, a3就是scd
将 a1 重命名为 sab，a2 映射为 abc
a1 -> sab; a2 -> abc
rename a1 to sab, map a2 to abc
sab就是a1            # 对称表述：按真实表头解析为 a1 -> sab
```

- 实现：`bioa/data/column_mapping.py`（解析 `parse_column_mapping_text`、
  应用 `apply_column_mapping`），由 `bioa/execution/preflight.py` 的
  `prepare_input_adaptation(column_mapping=...)` 在样本筛选、格式 profile
  校验与 QC 之前执行，并由 `bioa/agent/project_chat.py` 从最新用户消息解析、
  持久化并在失败后仅补发映射时路由回上一技能。
- 仅使用固定 op 目录中的 `rename_columns` 操作，在 `normalized/<skill>/<task>/column_mapping/`
  生成新的规范化 CSV 副本；原始文件保持只读不被修改。
- 映射记录写入 adaptation record（`preprocessing_stage=column_mapping`、
  `column_mapping`）、`Artifact.meta_json`、`ProvenanceRecord` 与 proposal
  （`proposal.column_mapping`），可在计划卡片/上下文中审计。
- 校验：源列不存在、多个源列映射到同一目标列时阻断并给出处理建议；
  映射仅作用于包含对应源列的表，不在 skill 代码或 skill 文档中做任何改动。
- 目标列冲突（用户数据已有 `A` 列，却要把 `C` 列作为技能要求的 `A` 列）不再阻断：
  - 若映射同时给出链式改名（如 `converted_id就是gene，之前的gene列改为ensembl`），
    所有改名同时生效（`converted_id->gene, gene->ensembl`）；
  - 若目标列仍与未改名的现有列重名，BioA 自动把现有列改名为唯一的
    `<列名>__original` 并继续分析，同时在 `column_mapping.mapping`、
    `column_mapping.conflicts` 与 adaptation record 中透明记录。
- 自然语言解析支持“X作为<分析>的Y列”（如“converted_id作为go分析的gene列”→
  `converted_id -> gene`），不会把“go分析”误当目标列。
- 支持多轮续接：若首轮因缺列失败，用户仅回复列映射关系，BioA 会沿用上一技能的
  输入/参数重新生成方案；被阻断的映射在后续确认轮次仍可复用。

### 8.2 分析前输入列要求检查与多轮确认

在生成方案/执行分析**之前**，`bioa/data/column_requirements.py::analyze_input_columns`
会按技能契约（profile schema + 通用表技能声明）检查每个输入表是否包含必需列：

- 对声明了 `profile:*` 的输入，先让确定性 profiler 判断是否可直接适配（如两列分组表、
  宽表展开、别名重命名）；只有 profiler 因缺列阻断时才追问，避免误报；
- 对 `generic_table` 技能（生存分析 `time/status/group`、药敏 `cell_line/drug/response`、
  PPI `geneA/geneB/combined_score`、ROC `outcome`、CNV `chromosome/start/end/...`、
  MAF/突变/CRISPR/MSI/DMR 等）使用声明的必需列与别名；
- 缺失时 BioA **不直接报错终止**，而是构造结构化澄清状态
  （`column_mapping_clarification:<task_id>`），向用户展示：实际列名、所需列及常见别名、
  各列取值示例、基于列名/取值类型（数值/二分类/类别/染色体等）推断的建议映射；
- 用户可多轮回复：`确认映射` / `按建议映射`、`a1就是time，a2就是status`、
  `第一列是 time，第二列是 status`、`a1 -> time`、`column 1 is time` 等；
  未映射完整时继续追问剩余列，未找到源列时重新给出可选列；
- 确认后的映射仍由 `apply_column_mapping` 在 `normalized/.../column_mapping/` 生成规范化
  副本，原文件保持只读；映射记录写入 proposal / Artifact / ProvenanceRecord；
- 相关测试：`tests/test_column_mapping.py`、`tests/test_streaming_and_image_fixes.py`。

## 9. 验收对应

- CSV/TSV/XLSX 同一数据 → 相同标准输入（`test_data_layer.py::test_adapter_csv_tsv_xlsx_materialize_same_standard_input`）。
- 不同表头映射（`test_adapter_table_profile_renames_alias_columns`）。
- 不确定性通过访谈澄清（`test_interviewer_*`）。
- 不擅自改变尺度或分组（`test_adapter_never_changes_expression_scale_and_requires_confirmation`）。
- 原始文件保持只读（哈希对比测试）。
- 每个标准 Profile 有 Schema 与测试（`test_profiler_*`）。
- 预处理工程回归：`tests/test_preprocessing_engineering.py`
  （XLSX 转换+子集、`.xls` 建议、宽表分组先规范化后筛选、通用 metadata/表达矩阵/traits
  跨技能子集、缺分组表阻断+建议、缺失值/重复基因处理建议、单分组/未指明分组解析与追问、
  对话中按子集预处理后自动生成认证技能方案、提案展示）。
