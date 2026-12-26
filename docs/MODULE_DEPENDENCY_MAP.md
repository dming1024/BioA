# BioA 模块依赖图（自动生成，v0.2.0）

箭头 `A -> B` 表示 A 导入 B（仅 `bioa.*` 内部依赖）。

```text
bioa.cli
  -> bioa.core.config, bioa.execution.env_manager, bioa.execution.paths,
     bioa.execution.r_packages, bioa.execution.r_runtime, bioa.execution.replay,
     bioa.onboarding, bioa.services, bioa.skills.{contract,installer,registry},
     bioa.ui, bioa.ui.classic, bioa.ui.tui

bioa.services
  -> bioa.agent.{llm,memory,project_chat}, bioa.core.{config,logging},
     bioa.db, bioa.db.base, bioa.db.models, bioa.execution.{discovery,paths}

bioa.agent.project_chat  (依赖最多的枢纽)
  -> bioa.agent.{context,extract,interpret,interview,llm,memory,planner,rules,style}
  -> bioa.core.config
  -> bioa.data.{group_table,preprocessing,profiler,remediation,selection}
  -> bioa.db.models
  -> bioa.execution.{adapters,discovery,env_manager,file_preview,geo_metadata,
                     paths,preflight,r_packages,r_runtime,runner,service,workspace}
  -> bioa.skills.{contract,registry}

bioa.agent.planner -> agent.{extract,interpret,llm,rules,style,tooling}
                    -> execution.{discovery,file_preview,preflight,r_packages}
                    -> skills.{contract,registry}

bioa.agent.rules -> agent.{extract,interview,style}
                  -> execution.{discovery,r_packages} -> skills.{contract,registry}

bioa.agent.context -> db.models, execution.paths, skills.contract
bioa.agent.memory  -> db.models, execution.workspace, skills.contract
bioa.agent.interview -> agent.context, execution.preflight, skills.contract
bioa.agent.interpret -> agent.llm, agent.rules

bioa.execution.service -> db.{enums,models}, execution.{r_runtime,runner,workspace},
                          skills.contract
bioa.execution.runner  -> execution.{r_runtime,workspace}, skills.contract
bioa.execution.replay  -> core.config, db, db.models,
                          execution.{env_manager,r_packages,service,workspace},
                          skills.registry
bioa.execution.preflight -> data.{group_table,preprocessing,remediation,selection}, execution.adapters, skills.contract
bioa.execution.discovery -> db.models, execution.{adapters,paths,workspace}, skills.contract
bioa.data.selection -> data.group_table
bioa.data.preprocessing -> data.{group_table,selection}, execution.adapters
bioa.data.remediation -> (stdlib only)
bioa.data.group_table -> execution.adapters
bioa.ui.render / bioa.core.plan_card -> data.selection
bioa.execution.env_manager -> core.config, execution.{r_packages,r_runtime}, skills.contract
bioa.execution.file_preview -> execution.{adapters,paths}
bioa.execution.geo_metadata -> execution.adapters

bioa.skills.registry  -> skills.contract
bioa.skills.installer -> core.config, skills.{contract,registry}
bioa.db.models -> db, db.base ; bioa.db.base -> core.config

bioa.ui.tui -> services, ui.{clipboard,widgets}, core.config, bioa
bioa.ui.classic -> services, ui ; bioa.ui.render -> services, bioa
```

## 低耦合基础模块（无内部依赖）

`core/config.py`, `core/logging.py`, `db/enums.py`, `execution/adapters.py`,
`execution/paths.py`, `execution/r_packages.py`, `execution/r_runtime.py`,
`execution/workspace.py`, `skills/contract.py`, `agent/style.py`,
`ui/clipboard.py`, `data/selection.py`（仅依赖标准库与 `data/group_table.py`）。

## 目标架构中的新增边界

新模块只允许“向下”依赖：`core/schemas`、`data`、`skills/contract`、`results`、`validation`
不依赖 `ui`、`agent/project_chat`；`presentation` 只依赖 `results` 与 `data`；
`benchmark` 可依赖 `skills`/`validation`/`data` 但不依赖 `ui`。`skills` 不依赖 `TUI`/`LLM`。
