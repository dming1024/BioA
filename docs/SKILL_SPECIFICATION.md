# BioA Skill 契约与执行规范（SKILL_SPECIFICATION v1）

实现位置：`bioa/skills/{contract,registry,base,executor}.py`、`skills/<name>/`。

## 1. 目录结构（建议）

```text
skills/<name>/
    skill.md                 # YAML frontmatter 契约 + Markdown 指令（必需）
    lib/analysis.R           # 固定分析代码入口（必需，language: r）
    schemas/                 # 可选：input/output JSON schema 文档
    tests/                   # 可选：技能自带测试
    fixtures/                # 可选：示例数据
```

## 2. 契约字段（`skill.md` frontmatter）

必填：`name, version, language, description, triggers, entrypoint{file, call}, inputs,
params, outputs, dependencies, validation`。

可选扩展（Phase 2 新增，均向后兼容）：

| 字段 | 说明 |
|---|---|
| `environment` | `{profile, r_version, auto_create}` |
| `handoff` | 声明式下一步技能衔接 `[{skill, when_outputs, inputs}]` |
| `preconditions` | 执行前声明式检查：`min_samples`, `min_rows`, `min_genes`, `min_events`, `require_valid_contrast`, `require_confirmed_design`, `allowed_scales` |
| `scientific_constraints` | 字符串列表（或 mapping）：技能科学限制声明，写入 provenance 并可由确定性规则检查 |
| `species` / `tier` | 物种与技能层级（Tier 1/2/3，便于检索与展示） |
| `timeout_hint` | 秒 |

示例：

```yaml
---
name: differential_expression
version: 0.1.0
language: r
description: Bulk RNA-seq differential expression
triggers: [差异, 火山图, differential]
entrypoint: {file: lib/analysis.R, call: run_de}
inputs:
  required: [counts, group]
  properties:
    counts: {type: file, format: profile:counts_matrix}
    group: {type: file, format: profile:sample_metadata}
params:
  required: [contrast]
  properties:
    method: {type: string, enum: [auto, deseq2, edger, limma], default: auto}
    padj_cutoff: {type: number, default: 0.05}
    lfc_cutoff: {type: number, default: 1.0}
    expression_type: {type: string, enum: [counts, tpm, fpkm, logcpm, other], default: counts}
outputs:
  - {artifact: de_result, kind: table, path: outputs/DE_result.csv,
     schema: {columns: [gene, logFC, pvalue, padj]}}
  - {artifact: de_summary, kind: report, path: outputs/de_summary.json, schema: {required_keys: [...]}}
preconditions:
  min_samples: 2
  require_valid_contrast: true
scientific_constraints:
  - Counts 与非 counts 数据的适用方法不同
  - 不允许静默改变用户指定的分析方法
environment: {profile: bioa-transcriptomics, r_version: ">=4.3", auto_create: true}
---
```

`inputs` 的 `format` 使用 `profile:<name>`，由 `bioa/data/profiles.py` 统一解析
（旧名称如 `sample_group_table`、`de_result_table` 作为别名保留）。

## 3. 生命周期

```text
DISCOVERED → REGISTERED → CONTRACT_VALIDATED → INPUT_VALIDATED → READY
           → RUNNING → OUTPUT_VALIDATION → COMPLETED | FAILED
```

`SkillExecutor.execute(contract, context)` 严格执行：

1. `validate_contract`（名称、版本、输出、entrypoint）失败 → 不执行；
2. `skill.validate_inputs(context)`（必需输入存在、类型、`preconditions`）失败 → 不执行；
3. `skill.validate_parameters(ctx.params)` 失败 → 不执行；
4. 调用固定入口 `run_skill` → R 脚本；
5. 执行失败（非零退出）→ `FAILED`；
   输出契约校验失败（声明产物缺失）→ `INVALID_RESULT`；
   成功 → `SUCCESS`；
6. 每次转换带时间戳，写入 `result.provenance["lifecycle"]`。

## 4. BaseSkill / SkillResult

```python
class BaseSkill(ABC):
    def validate_inputs(self, context) -> list[str]
    def validate_parameters(self, parameters) -> dict
    def execute(self, context) -> SkillResult
    def validate_outputs(self, result) -> SkillResult
    def get_result(self) -> SkillResult | None

class SkillResult(BaseModel):
    status: SkillStatus  # SUCCESS | PARTIAL_SUCCESS | FAILED | INVALID_RESULT
    skill_name, skill_version
    outputs: dict
    metrics: dict
    warnings: list[str]
    errors: list[str]
    provenance: dict
    run_id, exit_code, run_workspace, artifacts: list[dict]
```

`DeclarativeSkill` 是现有 R 技能的适配器，无需改写现有技能即可满足统一接口。
技能不依赖 TUI 或 LLM 即可独立运行。

## 5. 执行上下文与 Provenance

`SkillContext`：`inputs, params, workspace, rscript, extra_env, timeout, environment,
dataset_id, upstream_result_ids, llm_provider, llm_model`。

Provenance 记录：技能与版本、契约路径与 SHA-256、entrypoint、参数、输入路径与哈希、
输出路径与哈希、Python/平台/R 版本、环境信息、随机种子（默认 1）、开始/结束时间、
dataset_id、上游 Result ID、LLM provider/model（仅规划/解释元数据，不作为统计依据）、
lifecycle 转换序列、声明的 scientific_constraints。

## 6. 科学约束（确定性规则）

`bioa/skills/base.py::check_scientific_constraints` 目前内置：

- `differential_expression`：
  - 非 counts + `method in {deseq2, edger}` → warning（结果应视为探索性）；
  - 非 counts + 其他方法 → warning（exploratory 解释）；
  - `contrast` 必须为 `A_vs_B`，否则 blocker。
- `survival_analysis`：空的 `time_col`/`event_col` → blocker。

规则由代码维护，不由 LLM 生成。新增技能可在同一函数按技能名添加确定性规则。

## 6.1 数据子集选择与预处理（跨技能能力）

任何声明矩阵（`counts_matrix` / `expression_matrix`）或通用表格输入（`generic_table` /
`sample_group_table` / `sample_metadata` / `expression_source` 等）的技能，都会在执行前
自动获得统一的数据预处理与子集选择能力（实现见 `bioa/data/selection.py`、
`bioa/data/group_table.py`、`bioa/data/preprocessing.py`、
`bioa/data/remediation.py`、`bioa/execution/preflight.py`）：

- 用户可在自然语言中指定保留/剔除分组、保留/剔除样本 ID、样本区间或组合条件
  （如“只分析 Cancer 组的数据做 PCA”“分析 Cancer 和 Benign 两组数据”）；
  未指明具体分组时会列出可选分组并追问；
- 解析结果为 `bioa.sample_selection/v1`，提案中展示 `sample_selection`；
- preflight/preprocessing 在格式校验、QC 与技能调用之前生成规范化过滤副本：
  分组/metadata/traits/样本表按行过滤（保留 batch/协变量等额外列），矩阵按样本列过滤
  （转置矩阵按行），原始文件只读；若输入格式不规范（如宽表分组矩阵、XLSX）先由 BioA
  确定性规范化再筛选；适配记录与 `Artifact.meta_json` 保存 `selection` 与
  `preprocessing_stage`；
- 技能 R 脚本仍只接收 `inputs`（已过滤/规范化后的副本），**无需新增参数或修改脚本**；
- 技能契约如存在 `params.contrast`，对比校验、QC 与设计检查都基于过滤后的样本集合；
- 无法安全自动修复的格式/数据质量问题由 `bioa/data/remediation.py` 生成具体处理建议
  （缺失值、重复基因、样本 ID 不一致、`.xls` 等），不会静默改变统计语义；
- **子集充分性门禁**：筛选后在生成提案前调用 `subset_requirement_blockers` 检查技能
  `preconditions`（`min_samples`/`min_rows`/`min_genes`/`min_events`/
  `require_valid_contrast`/`allowed_scales`）与输入/QC 约束；满足要求必须继续提案
  （大部分场景满足用户子集分析需求），只有不满足时才阻断并返回包含当前筛选与放宽
  建议的提醒（不静默回退全量数据）；
- 新技能不得在 R 脚本中重复实现自然语言筛选，保持“BioA 确定性 Python 预处理 +
  认证技能固定 R 统计”边界；预处理不属于分析代码生成，LLM 仍不得生成统计代码。
  新技能只要声明标准矩阵/样本表 profile，或输入表含可识别样本列/分组列，即自动继承
  通用子集选择与子集充分性门禁（系统工程不变量见 `docs/ARCHITECTURE.md` §0）。

## 7. 兼容性

- 现有 27 个内置技能全部通过 `validate_contract`（`test_skill_engine.py`）。
- 现有 `skill.md` 未声明的可选字段默认为空。
- 既有 runner / service / replay 行为不变；`service.execute_and_record` 额外写入
  AnalysisResult、QC 与 dataset_spec。
