# BioA v0.2.1 — TUI 测试与终端兼容矩阵

> 配套文档：`docs/engineering/TUI_AUDIT_v0.2.1.md`
> 记录时间：2026-12-28；环境：Linux x86_64，Python 3.13.13，Textual 8.2.8，Rich 15.0.0，
> Pillow 13.0.0（`.venv`）。本服务器 `TERM=xterm`，无 `TMUX`/`SSH_TTY`/`DISPLAY`，未安装
> `wl-copy`/`xclip`/`xsel`/`pbcopy`/`clip.exe`/`tmux`，无 Kitty/WezTerm/iTerm2/Sixel 终端。

## 1. 自动化测试结果

### 1.1 修改前基线

```bash
.venv/bin/python -m pytest -q tests/test_tui.py \
  tests/test_tui_scroll_and_terminal_image.py \
  tests/test_tui_interactive_upgrades.py \
  tests/test_tui_experience_upgrades.py
# 35 passed in 116.04s
```

### 1.2 修改后 TUI 与相关回归

```bash
.venv/bin/python -m pytest -q \
  tests/test_tui.py \
  tests/test_tui_scroll_and_terminal_image.py \
  tests/test_tui_interactive_upgrades.py \
  tests/test_tui_experience_upgrades.py \
  tests/test_tui_clipboard_v021.py \
  tests/test_tui_performance_v021.py \
  tests/test_terminal_capabilities_v021.py \
  tests/test_streaming_tokens.py \
  tests/test_streaming_and_image_fixes.py \
  tests/test_current_folder_and_mouse_paste.py \
  tests/test_bioa_ux_upgrades.py
```

结果：全部通过。修改后分三批重跑所有触及 `bioa/ui/*` 的测试文件（共 14 个文件、**128 passed**）：

- 6 个核心文件（`test_tui.py`、`test_tui_clipboard_v021.py`、`test_terminal_capabilities_v021.py`、
  `test_tui_performance_v021.py`、`test_tui_experience_upgrades.py`、
  `test_tui_scroll_and_terminal_image.py`）：53 passed in 113.21s；
- 5 个交互/流式/剪贴板文件（`test_tui_interactive_upgrades.py`、`test_streaming_tokens.py`、
  `test_streaming_and_image_fixes.py`、`test_current_folder_and_mouse_paste.py`、
  `test_bioa_ux_upgrades.py`）：49 passed in 107.51s；
- 3 个其他 UI 相关文件（`test_claude_ux.py`、`test_background_execution_and_output_dir.py`、
  `test_preprocessing_engineering.py`）：26 passed in 115.99s。

新增覆盖（对应规范 §5.5 / §6 / UX-04）：

- 拖选自动复制无需 F2；跨段落/跨消息选择；中文/emoji/代码块缩进/表格复制；右键无选区不复制；
- clipboard helper 缺失明确失败；helper 超时在 1.5s 内返回失败；`BIOA_OSC52=0` 不发驱动写入；
  未确认 OSC 52 时提示“已发送…未确认”而非“已复制”；所有复制不生成临时文件；
- Shift+拖动不触发内部自动复制；Ctrl+C 在存在选区且任务运行中仍中断任务且不复制；
- 选择中文/emoji/代码/表格复制准确；`WT_SESSION` 识别；
- 流式增长时上滚视口不被拉回、回到底部恢复跟随；状态栏更新不触发表格重排；
- TerminalImage 构造不阻塞、解码在工作线程、缓存命中与 mtime/大小变化失效；像素上限；
- 能力检测优先级（override > tmux > probe > heuristic，SSH 不信任启发式，invalid 告警回退）；
  probe 保留用户输入、恢复 termios、tmux 跳过、待处理输入回填 Composer；`/terminal` 面板；
  `/view` 显式路径 allowlist/产物校验与拒绝非图片文件；图片 caption 原图元数据与降级原因。

全量 `pytest -q` 回归在发布提交前执行（见 §4）。

## 2. 性能基准（修改前 vs 修改后）

脚本：`tests/performance/benchmark_tui_transcript.py`。无头数字为 Textual `run_test` 下
事件处理 + 渲染帧耗时（避开 `Pilot.pause()` 对每个 Widget 的逐项回调开销）；PTY 数字为真实
Linux PTY（120×40，SGR 滚轮事件）下从发送滚轮到输出最后一个字节的墙钟时间。

### 2.1 无头（60 / 200 / 500 条混合消息，含长 Markdown/表格/代码/中文/图片占位）

| 指标 | 60 前 | 60 后 | 200 前 | 200 后 | 500 前 | 500 后 |
|---|---:|---:|---:|---:|---:|---:|
| Widget 总数 | 743 | 131 | 2387 | 395 | 5929 | 963 |
| Widget/消息 | 12.18 | 2.15 | 11.88 | 1.97 | 11.83 | 1.92 |
| mount_ms | 1957 | 444 | 7782 | 1201 | 18969 | 3426 |
| append_ms | 138.0 | 37.0 | 467.5 | 98.2 | 1383.8 | 212.2 |
| scroll 中位 (ms) | 97.4 | 10.1 | 344.0 | 8.3 | 839.2 | 7.5 |
| scroll p95 (ms) | 162.6 | 10.6 | 851.6 | 24.1 | 1966.7 | 9.4 |
| stream 中位 (ms) | 101.4 | 10.2 | 288.5 | 8.8 | 709.8 | 9.0 |
| stream p95 (ms) | 129.3 | 30.6 | 757.3 | 12.7 | 1915.1 | 140.1 |
| idle CPU | 0.02% | 0.02% | 0.02% | 0.02% | 0.01% | 0.01% |
| RSS (MB) | 137.8 | 96.6 | 237.2 | 117.5 | 444.7 | 152.7 |

说明：500 条消息下 stream p95 140 ms 来自节流后的单次高度重排（约每 0.25 s 一次）；正常会话
（≤60 条）stream p95 30.6 ms、scroll p95 10.6 ms。append 在 500 条消息时仍为一次性 212 ms
（新增 Widget 触发的全量布局），常规 60 条为 37 ms。

### 2.2 真实 PTY 滚轮延迟

| 消息数 | 修改前中位 / p95 / max (ms) | 修改后中位 / p95 / max (ms) | 输出字节中位数（前→后） |
|---:|---:|---:|---:|
| 60 | 12.0 / 13.8 / 15.0 | 9.4 / 14.6 / 35.2 | 10152 → 18821 |
| 200 | 13.1 / 19.4 / 36.9 | 8.7 / 11.9 / 41.5 | 9522 → 19170 |
| 500 | 13.2 / 98.0 / 100.2 | 8.8 / 12.2 / 40.8 | 9462 → 19172 |

注：真实 PTY 每次滚动的输出字节数中位数约翻倍（~9.5 KB → ~19 KB），与单 Widget Rich 文本
跨整行渲染的差分输出有关；延迟仍显著下降，但 SSH 慢速链路下带宽占用是后续可优化项。

### 2.3 真实 PTY 终端恢复检查

通过 PTY 启动 TUI（30×100），等待就绪后按 Ctrl+D 正常退出，捕获输出尾部观察到
`?1000l`（关闭鼠标上报）、`?1049l`（离开备用屏）、`?25h`（恢复光标）序列，确认退出路径
恢复了终端状态（本地 PTY 自动检查；未进行人工肉眼验收）。

## 3. 真实终端矩阵

| 环境 | 滚轮/滚动条 | Shift+Drag 终端原生选择 | 复制到外部/剪贴板 | 原生图片协议 | 状态 |
|---|---|---|---|---|---|
| Linux 本地 PTY | 自动化 PTY 基准通过（见 §2.2）；退出恢复序列已验证 | 逻辑/事件测试通过；真实终端人工验证 Not Tested | 本环境无 GUI helper，实际系统剪贴板写入 Not Tested；OSC 52/失败路径单测通过 | 无图形终端；half-block 模态查看器测试通过；Kitty/Sixel/iTerm2 实机 **Not Tested** | 部分验证 |
| Linux SSH | **Not Tested**（无 SSH 会话） | **Not Tested** | OSC 52/自动回退逻辑单测通过；真实客户端 **Not Tested** | 探测/SSH 保守降级逻辑单测通过；实机 **Not Tested** | Not Tested |
| SSH + tmux | **Not Tested**（未安装 tmux） | **Not Tested** | tmux buffer/OSC 52 包装单测通过；实机 **Not Tested** | tmux 默认 halfblock + DCS passthrough 包装单测通过；实机 **Not Tested** | Not Tested |
| Windows Terminal + WSL | **Not Tested** | **Not Tested** | `WT_SESSION`/`clip.exe` 路径逻辑单测通过；实机 **Not Tested** | WSL 服务器端能力不可推断 → 需探测/显式配置；实机 **Not Tested** | Not Tested |
| WezTerm | **Not Tested** | **Not Tested** | 终端识别逻辑单测通过；实机 **Not Tested** | iTerm2/Kitty 编码字节单测通过；实机 **Not Tested** | Not Tested |
| Kitty / Ghostty | **Not Tested** | **Not Tested** | 终端识别逻辑单测通过；实机 **Not Tested** | Kitty 原始 PNG 分块编码单测通过；实机 **Not Tested** | Not Tested |

> 本版本**不声称**在所有终端支持原生图片；对话内始终提供 half-block 预览，原生协议仅作为
> `/view` 全屏增强，不可用/失败时回退 TUI 模态半块/ASCII 查看器。

## 4. 全量回归与批处理

### 4.1 全量 pytest

```bash
.venv/bin/python -m pytest -q
# 3 failed, 656 passed in 1836.36s (30:36)
```

失败项与结论：

1. `tests/test_phase5_step1_qc.py::test_metadata_extra_columns_preserved_and_dataset_spec_design_fields`
   （`pairing_column` 为 `None` 而期望 `patient_id`）——**既有失败，与本次改动无关**：已在基线
   commit `499be59` 的独立 worktree 中复现完全相同的失败（1 failed），本次未触碰
   `bioa/data/*` / `bioa/services.py` / phase5 相关逻辑。
2. `tests/test_tui_experience_upgrades.py::test_tui_modal_image_viewer_halfblock_and_ascii`
   与 `tests/test_tui_scroll_and_terminal_image.py::test_tui_mounts_terminal_image_widget`——
   异步图片 worker 渲染在整机高负载全量运行下超过测试固定的 `pilot.pause(0.4)` 等待窗口，断言读到了
   “正在渲染…”占位符。已将测试改为轮询等待 `.terminal-image`/`#image-viewer-body` 出现
   `▀`（3s 超时），重跑 `tests/test_tui_scroll_and_terminal_image.py tests/test_tui_experience_upgrades.py`
   → **21 passed in 14.49s**；相关 4 个图片用例单独重跑亦全部通过。

除上述 1 个既有失败外，全量其余 658 项测试全部通过（含本次新增的剪贴板/性能/终端能力测试）。

### 4.2 批处理与回归声明

- 生信分析批处理回归（`tests/run_batch_tests.py`）：本次修改仅涉及 `bioa/ui/*` 与对应测试/文档，
  未改动 Agent Core、Skill Engine、R 执行器、数据库 schema 与产物格式；批处理完整运行需真实 R
  环境与较长时间，本次未重跑（**Not Run**），非 TUI 代码路径 0 改动。
- 已知非本次引入的环境限制（审计前既有）：R 4.5.3/DESeq2 1.50.2 在少量合成数据上的
  `estimateDispersionsFit` 环境性失败；`test_phase5_step1_qc` 的 `pairing_column` 失败（见 4.1）。

## 5. 未解决风险

1. 500 条消息时新增一条消息仍会触发一次性 ~200 ms 布局（Textual 全量重排）；流式高度更新在
   大时间线下约每 0.25 s 有一次 ~140 ms 重排尖峰。默认 60 条历史上限下表现平滑。
2. 真实 Kitty/iTerm2/Sixel、Windows Terminal + WSL、SSH、tmux 的原生协议/剪贴板行为未实机验证。
3. 本地 clipboard helper 写入仍使用同步 `communicate(timeout=0.5)`（UI 线程最多阻塞 0.5 s 后
   分离/放弃）；读取 helper 超时 1.5 s 仍在 UI 线程执行（粘贴动作）。
4. 原生全屏图片查看器在 TUI 挂起期间编码/发送图片（Sixel 量化、PNG 读取）位于 UI 主线程；
   此时终端控制权已交给查看器，不影响 TUI 交互，但大图编码仍会延迟首屏出现。
