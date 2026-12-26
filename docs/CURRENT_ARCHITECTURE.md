# BioA v0.2.0 当前架构（审计快照）

## 1. 运行时分层

```text
ui/ (tui.py / classic.py / render.py)
  ↓ 调用
services.py (项目 / 会话 / 历史 / 清理，UI 无关)
  ↓
agent/project_chat.py (对话主流程)
  ├─ agent/llm.py            LLM Provider（OpenAI 兼容）
  ├─ agent/planner.py        LLM 规划 + tool calling + 规则降级
  ├─ agent/rules.py          确定性意图/参数抽取
  ├─ agent/extract.py        FieldPatch / ProjectExtraction
  ├─ agent/context.py        ScientificContext、readiness、proposal
  ├─ agent/interview.py      缺失字段追问
  ├─ agent/style.py          样式自然语言解析
  ├─ agent/interpret.py      确定性模板 + LLM 解读
  ├─ agent/memory.py         项目级记忆、对话历史、产物目录
  ├─ data/group_table.py     样本/分组列识别（按取值排序）与分组筛选解析
  ├─ data/selection.py       统一数据子集选择 bioa.sample_selection/v1
  ├─ data/preprocessing.py   通用预处理：输入角色识别 + 跨技能分组/样本子集过滤
  ├─ data/remediation.py     不可安全自动修复问题的可执行处理建议
  └─ execution/
       ├─ discovery.py       文件发现与角色匹配
       ├─ preflight.py       输入 profile 检测、数据子集选择过滤与适配计划
       ├─ adapters.py        确定性表转换 ops
       ├─ service.py         execute_and_record：运行 + 提升 + manifest + provenance
       ├─ runner.py          生成薄 R glue 并执行技能 entrypoint
       ├─ env_manager.py     Mamba/R profile 环境解析与懒创建
       ├─ r_runtime.py / r_packages.py
       ├─ workspace.py       项目/任务工作区布局
       └─ replay.py          manifest 驱动复现
  ↓
skills/<name>/skill.md (YAML 契约 + Markdown 指令) + lib/analysis.R
```

## 2. 持久化

- SQLite（SQLAlchemy 2.0）：`projects`, `tasks`, `scientific_contexts`,
  `project_contexts`, `project_messages`, `artifacts`, `provenance_records`,
  `data_inspections`, `project_files`，以及预留的空表 `executions`,
  `approval_records`, `analysis_plans`。
- 文件系统：
  - `<用户指定目录，默认 data_root/BioA_results>/`：所有技能共享的扁平产物目录 + `run_manifest_<run_id>.json` + `logs/`
  - `data/workspaces/<project_id>/_runs/<run_id>/`：输入只读副本、run.R、run_spec.json、outputs、logs
  - `data/workspaces/<project_id>/normalized/<skill>/<task_id>/`：适配后的规范化 CSV

## 3. 技能契约（`skill.md`）

Frontmatter 字段：`name, version, language, description, triggers, entrypoint{file,call},
inputs{required, properties{key:{type, format, schema}}}, params{required, properties},
outputs[{artifact, kind, path, schema, required, multiple}], dependencies{r_packages,
r_optional}, validation, environment{profile, r_version, auto_create}, handoff, timeout_hint`。

`format: profile:<name>` 驱动 preflight：当前实现 8 个 profile：
`counts_matrix, sample_group_table, de_result_table, gmt, series_matrix,
expression_source, generic_table, table`。

## 4. 主流程（对话）

1. 加载项目上下文、会话、发现文件、pending proposal。
2. 请求分类：取消 / 数据根绑定 / 文件预览 / R 运行时与包安装帮助 / 问答 / 分析规划。
3. 规划：LLM（tool calling 或 JSON）→ 规则降级 → `ProjectExtraction`。
4. 样式微调意图与上一轮合并（只改样式参数，不改统计参数）。
5. 继承项目上下文（输入/参数/产物/style）。
6. 缺失输入追问（规则/LLM）。
7. `_proposal_from_context`：readiness → 数据子集预处理（分组/样本筛选；宽表/格式不规范先确定性规范化）→ preflight/adaptation（XLSX→CSV、转置/列名/宽表分组等）→ 环境解析 → 缺失 R 包预检 → proposal（含 `sample_selection` / `adaptation` / `preprocessing_stage`）；不可自动修复时返回带“处理建议”的阻断问题。
8. 用户确认 → `_execute_task` → 环境创建/补装 → `execute_and_record`：
   复制只读输入、写 run_spec/run.R、执行 R、finalize 输出、提升产物、写 manifest/provenance。
9. 记录记忆，结果解读，生成 handoff 下一步。

## 5. 已知结构性问题

- `project_chat.py` 4112 行，混合状态机、上下文、提案、执行、样式、handoff。
- `preflight.py` 1858 行，profile 识别与适配计划一体化。
- 无独立于 R runner 的技能执行抽象与结果模型。
- 无 QC / benchmark / 报告生成 / workflow 引擎。
