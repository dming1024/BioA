# BioA v0.2.1 TUI Experience Upgrade — 审计报告

> 对应规范：`BioA_v0.2.1_TUI_Engineering_Development_Specification.md`
> 审计时间：2026-12-28
> 起始 commit：`499be59`（`main`），工作区干净；开发分支：`feat/tui-experience-v021`

## 0. 环境与基线

| 项目 | 值 |
|---|---|
| Python | 3.13.13（`.venv`，conda-forge 构建） |
| Textual | 8.2.8 |
| Rich | 15.0.0 |
| Pillow | 13.0.0 |
| markdown-it-py | 4.4.0 |
| pytest / pytest-asyncio | 9.2.0 / 1.5.0 |
| 依赖声明 | `pyproject.toml`: `textual>=0.80`、`rich>=13.7`、`pillow>=10.0`；仓库无 `uv.lock` |
| 项目版本 | 0.2.0（`pyproject.toml`、`bioa/__init__.py`） |
| 当前终端环境 | `TERM=xterm`，无 `TMUX` / `SSH_TTY` / `DISPLAY`，无 `wl-copy`/`xclip`/`xsel`/`pbcopy`/`clip.exe` |
| 平台 | Linux（x86_64），本审计在真实 PTY + Textual 无头 `run_test` 下执行 |

### 0.1 现有 TUI 测试基线

```bash
.venv/bin/python -m pytest -q tests/test_tui.py \
  tests/test_tui_scroll_and_terminal_image.py \
  tests/test_tui_interactive_upgrades.py \
  tests/test_tui_experience_upgrades.py
# 35 passed in 116.04s
```

注：修改前全量 `pytest -q` 因仓库端到端测试耗时过长（运行约 6 分钟仅完成 22%），在 Phase 0
阶段中止；已完整记录与本次改动直接相关的 TUI 基线（35 passed）。修改后的全量回归计划在发布提交前
执行，结果记录于交付说明与 `TUI_TEST_MATRIX_v0.2.1.md`。

### 0.2 性能基线（修改前）

基准脚本：`tests/performance/benchmark_tui_transcript.py`（60/200/500 条混合消息，含短文本、长
Markdown/代码块/表格/中文、图片占位 Widget；无头指标通过 `run_test` 测量，避免 `Pilot.pause()`
的逐 Widget 回调开销污染结果）。

无头基线（修改前）：

| 消息数 | widgets | widgets/msg | mount_ms | append_ms | scroll p50/p95 (ms) | stream_update p50/p95 (ms) | idle CPU | RSS |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 60 | 743 | 12.18 | 1957 | 138.0 | 97.4 / 162.6 | 101.4 / 129.3 | 0.02% | 137.8 MB |
| 200 | 2387 | 11.88 | 7782 | 467.5 | 344.0 / 851.6 | 288.5 / 757.3 | 0.02% | 237.2 MB |
| 500 | 5929 | 11.83 | 18969 | 1383.8 | 839.2 / 1966.7 | 709.8 / 1915.1 | 0.01% | 444.7 MB |

真实 PTY 基线（`--pty`，120×40，SGR 滚轮事件，稳态）：

| 消息数 | wheel latency p50/p95/max (ms) | 每次滚轮输出字节（中位数） |
|---:|---:|---:|
| 60 | 12.0 / 13.8 / 15.0 | 10152 |
| 200 | 13.1 / 19.4 / 36.9 | 9522 |
| 500 | 13.2 / 98.0 / 100.2 | 9462 |

结论：无头/布局路径在 60 条消息时单次滚动/流式更新已需 ~100 ms，500 条消息时达到 0.7–2 s，
追加一条消息也需 1.4 s；真实 PTY 因差分渲染掩盖了部分开销，但在 500 条消息下仍有 ~100 ms
的 p95 卡顿，且首次滚入新区域、流式换行时会出现明显的重排停顿。根因是每条消息的 Textual
`Markdown` Widget 递归生成大量子 Widget，任何布局变化都会重新排列数千个 Widget（见 §1）。

### 0.3 复现方式

```bash
# 无头布局/事件基线
.venv/bin/python tests/performance/benchmark_tui_transcript.py --messages 60 200 500

# 真实 PTY 滚轮延迟（Linux 本地 PTY）
.venv/bin/python tests/performance/benchmark_tui_transcript.py --pty --messages 60 200 500
```

真实终端矩阵（本地 PTY / SSH / tmux / Windows Terminal + WSL / WezTerm / Kitty）当前服务器均
无法人工验证的项目在 `TUI_TEST_MATRIX_v0.2.1.md` 中标记为 **Not Tested**。

---

## 1. 审计问题逐项回答

### 1.1 Conversation 包含多少 Widget；每条 Markdown 消息内部产生多少子 Widget

- 混合基准中，`Conversation` 直接子节点 = 历史消息 + 1 个 `WelcomeBanner`（60 条消息时 61 个）。
- 屏幕 Widget 总数（`Screen.walk_children()`）随消息线性增长：60/200/500 条消息分别
  743 / 2387 / 5929 个，平均 **11.8–12.2 个 Widget/消息**。
- 单条 `AssistantMessage`（`Vertical`）包含：
  - `CopyableStatic` 标题；
  - `textual.widgets.Markdown`（内部再创建 `MarkdownH1`、`MarkdownParagraph`、`MarkdownFence`、
    `MarkdownBulletList`/`MarkdownBullet`、`MarkdownTable`/`MarkdownTableContent`/
    `MarkdownTableCellContents` 等子 Widget）；
  - 典型长 Markdown 消息的 `walk_children()` 共 **30 个 Widget**（含容器本身）。
- `StreamingMessage` 只有 2 个子 Widget（标题 + `.streaming-body` `CopyableStatic`），其正文由
  `bioa/ui/markdown_stream.py:render_streaming_markdown` 渲染为 Rich `Text`，不依赖 Textual
  `Markdown`。
- `ProposalCard`、`SubagentCard`、`TerminalImage` 相对轻量；`TerminalImage` 目前会同步调用
  Pillow 渲染半块预览。

**根因**：非流式历史消息使用重量级 `Markdown` Widget，导致 Widget 数量放大约 6–30 倍；Textual
每次布局/滚动/更新都会遍历全部子 Widget，直接造成滚动与流式输出卡顿。

### 1.2 滚轮事件由哪个 Widget 接收；是否存在重复处理或手动转发

- Textual 解析终端 SGR 鼠标序列（`\x1b[<64;x;yM` 等）后交给 `Screen._forward_event`，再沿指针
  所在 Widget 冒泡到 `BioAApp`。
- `BioAApp.on_mouse_scroll_up` / `on_mouse_scroll_down`（`tui.py:2539-2543`）统一调用
  `_handle_mouse_scroll`：
  - 指针位于可见 `Sidebar` → `sidebar.scroll_relative`；
  - 指针位于展开的 `SlashMenu` → `slash_menu.scroll_relative`；
  - 其他位置 → `conversation.scroll_relative(y=±max(1, delta_y*3), animate=False)`；
  - 最后 `event.stop()`。
- 因此目前**只有 App 一处处理滚轮**，没有重复处理；ScrollView 自带的滚轮行为被 App 拦截，滚动条
  拖动由 `ScrollBar` 自身处理。
- `Conversation.watch_scroll_y` 只在“是否处于底部”翻转时 post `ScrollStateChanged`，App 收到后
  调用 `_update_status()`（注意：其中 `active_jobs` 会同步查询 SQLite，但仅在跨越底部/状态变化时
  发生，非每帧）。
- `Conversation.add_widget` 是对 `self.mount(widget)` 的同步包装（返回未等待的 `AwaitMount`），
  不重建历史消息。

### 1.3 流式输出、thinking、job polling、sidebar/status 更新分别由哪些 timer 驱动

| 驱动源 | 间隔 | 位置 | 说明 |
|---|---|---|---|
| `_progress_timer` | 0.08 s（12.5 Hz） | `tui.py:_run_turn` / `_drain_progress` | turn 进行期间驱动：取出进度队列事件、更新 `StreamingMessage`、驱动 thinking |
| thinking 动画节流 | 0.12 s（8.33 Hz） | `_drain_progress` 内时间戳判断 | `ThinkingIndicator.tick()`（`animate=False` 时不另起 timer） |
| `_jobs_timer` | 0.25 s（4 Hz） | `tui.py:_ensure_jobs_timer` / `_poll_jobs` | 仅存在活跃后台任务时运行；完成后自停；另有 `BackgroundJobUpdated/Finished` 即时消息推送 |
| `_flash_status` restore | 2.2 s 单次 | `tui.py:_flash_status` | 状态栏临时提示恢复 |
| Composer 光标闪烁 | 默认关闭 | `Composer.__init__` | Textual 默认 0.5 s 闪烁已禁用；`BIOA_TUI_CURSOR_BLINK=1` 可开启 |
| Sidebar / TopBar / StatusBar | 无 timer | 事件驱动 | 在 `_refresh_chrome` / `_update_status` / 滚动状态事件时更新，带 signature 去重 |

空闲 CPU 实测 0.01–0.02%，无持续后台重绘。

### 1.4 新 token 到达时是否重建 Markdown / 全部消息

- 不重建历史消息。
- 工作线程通过 `progress` 队列发送 `stream_start` / `stream_delta` / `stream_end` / `usage` 事件。
- `_drain_progress` 把 delta 累加到 `_stream_buffer`，复用同一个 `StreamingMessage`，每个刷新节拍
  调用一次 `set_text(buffer)`。
- `StreamingMessage._paint` 每次对**完整累积文本**调用 `render_streaming_markdown()`（O(n)），
  生成新的 Rich `Text` 后 `body.update(renderable, layout=lines_changed)`；仅当显示行数变化时
  `layout=True`，否则跳过布局。
- turn 结束时若最终文本与流式文本匹配（`streamed in final_text or final_text in streamed`），
  原地 `finalize()` 同一个 Widget；否则 `seal()` 保留旧气泡并追加新的 `AssistantMessage`。

**问题**：虽然不重建消息，但 `body.update(..., layout=True)` 会触发整个 `Conversation`（数千
Widget）重新布局；且每个 tick 重渲染完整 Markdown 文本。

### 1.5 鼠标选择状态机、复制触发时机、F2 模式与事件拦截逻辑

- 选择本体由 Textual `Screen._forward_event` 实现：`MouseDown` → `SelectState`，`MouseMove` 更新
  `SelectState.update_end`，`MouseUp` post `events.TextSelected`。在 `app.mouse_captured` 为真
  （`BIOA_TUI_MOUSE=1`，默认）时不会开始 Textual 文本选择（由终端处理原生拖选）。
- `BioAApp.on_text_selected`（`tui.py:2731`）：
  - 若 `BIOA_COPY_ON_SELECT=0` 或当前处于终端原生选择模式 → 忽略；
  - 用 `_selection_signature()`（`id(widget)+repr(Selection)`）去重，避免同一选区重复覆盖剪贴板；
  - 调用 `_copy_screen_selection(clear=False, notify=True)`：从 `screen.get_selected_text()` 或
    遍历 `screen.selections` 调用各 Widget `get_selection()` 提取文本 → `copy_text_detailed`。
  - `CopyableStatic.get_selection` 对渲染型内容（Panel/Table/Rich 等）回退到把 Renderable 按实际
    内容宽度渲染为纯文本再 `selection.extract`，并缓存结果。
- 右键：`Conversation._on_mouse_down` 在 `button == 3` 且存在有效选区时调用
  `_copy_screen_selection(clear=False)` 并 `stop/prevent_default`；无选区则按正常事件处理。
  `Composer` 中键/右键触发粘贴（`_paste_from_clipboard`）。
- 显式复制快捷键：`ctrl+shift+c` / `ctrl+insert` / `super+c` → `action_copy_selection` →
  优先 Composer `selected_text`，否则屏幕选区，`clear=True`。
- **缺陷（需修复）**：`action_interrupt`（`ctrl+c`）开头先调用 `_copy_active_selection()`，只要
  存在选区就会“复制并返回”，不会取消正在运行的任务，违反规范“Ctrl+C 必须保留 interrupt 语义”。
  现有测试 `test_tui_copy_selection_and_slash_copy` 依赖了该行为，需要改为使用
  `ctrl+shift+c` 并新增选中状态下 Ctrl+C 仍中断任务的回归测试。
- F2 / Ctrl+Shift+S / `/select`（别名 `/mouse`）：`action_toggle_selection_mode` 通过直接向
  driver 写入 `?1000l/?1003l/?1015l/?1006l/?1016l` 或 `...h` 切换终端原生选择，清理屏幕选区，
  关闭自动回退，更新状态栏 `原生选择模式(F2恢复)`。输入框提示已移除 F2，但状态栏/README 仍
  以 F2 为主要恢复方式，需改为强调 `/select` 与兼容 F2。
- 自动回退 `_maybe_auto_switch_native_selection`：当无系统剪贴板工具且
  `terminal_likely_supports_osc52()` 为 False、且非 headless 时，首次复制后自动切换到终端原生
  选择模式（关闭鼠标捕获）并提示用户重新拖选；每个会话只自动切换一次。保留该兼容行为，但需把
  Windows Terminal（`WT_SESSION`）等纳入支持判断。
- Shift+Drag：尚无显式处理。多数终端在鼠标上报开启时会让 Shift 拖选绕过鼠标捕获；若终端仍上报
  带 `shift=True` 的鼠标事件，BioA 会按普通拖选自动复制，违反“Shift + Drag 不触发 BioA 内部
  自动复制”。需在事件层跟踪 Shift 并抑制 `on_text_selected` 自动复制。

### 1.6 clipboard helper 的调用顺序、超时、平台检测与失败行为

- 入口：`copy_text()` / `copy_text_detailed()`（`bioa/ui/clipboard.py`）。
- 当前顺序：**先 OSC 52**（Base64 → `_osc52_sequence` → `_sync_app_clipboard` 写
  `app._clipboard` → `driver.write` + `flush`），**再系统 helper**。
  - OSC 52 序列：默认 ST（`\x1b\\`），`BIOA_OSC52_TERMINATOR=bel` 可切换 BEL；`TMUX` 时包
    `\x1bPtmux;...`，`STY`/`screen` 时包 `\x1bP...`。
- 系统 helper 顺序（`_system_clipboard_commands`）：
  1. `BIOA_CLIPBOARD_COMMAND`（`shlex.split` 得到 argv）；
  2. macOS `pbcopy`；Windows `clip.exe`/`clip`；
  3. Linux GUI：`WAYLAND_DISPLAY` + `wl-copy`；`DISPLAY` + `xclip -selection clipboard` /
     `xsel --clipboard --input`；
  4. `TMUX` + `tmux load-buffer -w -` / `load-buffer -`；
  5. Termux `termux-clipboard-set`；
  6. WSL：`/proc/version` 含 microsoft 且存在 `clip.exe`。
- 读取 helper（粘贴）：`BIOA_CLIPBOARD_READ_COMMAND`、`pbpaste`、PowerShell、`wl-paste`、
  `xclip -o`、`xsel --output`、`tmux show-buffer`、`termux-clipboard-get`、WSL PowerShell；
  `subprocess.run(..., capture_output=True, timeout=1.5)`，同步在 UI 线程执行。
- 写入 helper：`subprocess.Popen(argv, stdin=PIPE, stdout=DEVNULL, stderr=DEVNULL,
  start_new_session=True)`，`communicate(input=text, timeout=0.5)`；超时视为 xclip/xsel 仍在
  作为选区所有者，保留进程并返回 True；`returncode == 0` 才成功。无 shell；不写临时文件；
  不记录复制文本。
- 问题：
  1. 即使系统 helper 成功也先发送 OSC 52（可能覆盖或冲突，且多一次终端转义输出）；
  2. `outcome.terminal` 仅代表 `driver.write()` 成功（或内部剪贴板同步成功），不代表终端真的接受
     OSC 52；`_copy_payload` 在非已知 OSC 52 终端时仍显示成功样式并提示可按 F2，措辞容易误导；
  3. 写入 helper 未捕获 stderr/returncode 详情；`communicate(timeout=0.5)` 在 UI 线程最多阻塞
     0.5s（多个 helper 顺序尝试时可能叠加）；读取 helper 在 UI 线程最多阻塞 1.5s/命令；
  4. `terminal_likely_supports_osc52()` 只识别 kitty/wezterm/ghostty/alacritty/foot/contour/iTerm；
     未覆盖 Windows Terminal（`WT_SESSION`）、VS Code（`TERM_PROGRAM=vscode`）等；
  5. 无法验证真实终端剪贴板（本环境无 GUI helper / 无原生终端）。

### 1.7 `/view` 的原生图形协议是否可用；对话中 `TerminalImage` 是否始终 half-block

- `/view` 链路：`_cmd_view` → `_resolve_view_image`（`resolve_project_image` 白名单/项目产物
  解析）→ `_open_image_task`：
  - `detect_image_protocol() == "halfblock"` 或 `force_modal` → 推入 TUI 内
    `ImageViewerScreen`（`render_terminal_image` 半块/ASCII，点击或 Esc/q/Enter 关闭）；
  - 否则 `show_image_viewer(app, image)`：通过 `external_terminal_session`（`app.suspend()` 或
    inline driver 的 `stop_application_mode/start_application_mode`）暂停 TUI →
    `_run_image_viewer`：
    - 进入备用屏 + 清屏 + 隐藏光标；
    - **Kitty**：发送原始 PNG 字节（`f=100`，Base64 分块，`a=T`，按 `_fit_cells` 定位）；
    - **iTerm2**：发送原始 PNG/JPEG/GIF 字节（OSC 1337 `File=inline=1`）；
    - **Sixel**：Pillow 量化 + DCS 六线图，按 8×16 像素/单元适配；
    - tmux 下 `_graphics_write` 包装 `DCS tmux; ... ST` 透传（双写 ESC）；
    - 等待任意键，恢复 termios 与备用屏。
  - 返回 None 或异常 → `_enable_halfblock_fallbacks` + 推入 `ImageViewerScreen`，带原因 note。
  - 该路径在真实 Kitty/iTerm2/Sixel 终端上**本环境无法验证**（无可用终端），只能验证编码字节
    与 suspension 流程的单元测试。
- 对话内 `TerminalImage`：
  - `__init__` 中 `detect_image_protocol()` 只用于 caption 文案；
  - `_native_card_mode()` 恒为 `False`，`_preview_text()` 始终用
    `render_image_renderable` → half-block（或 ASCII）预览；
  - 即规范中的 **Path B**：对话内始终半块预览，原生协议仅通过点击/`/view` 全屏原图使用。
- 问题：
  1. `TerminalImage.__init__` / `_fit_render` / `ImageViewerScreen._render_image` 均在 UI 主线程
     同步调用 Pillow 解码/缩放；`TerminalImage.__init__` 在挂载历史消息时即解码，无缓存、无最大
     像素/尺寸限制；
  2. `detect_image_protocol` 仅凭环境变量/`TERM` 启发式判断，无 `TerminalCapabilities` 结构化
     诊断；非法 `BIOA_IMAGE_PROTOCOL` 值静默忽略；`auto` 未列入别名；tmux 下若
     `BIOA_DETECTED_IMAGE_PROTOCOL` 存在会早于 tmux 判断返回原生协议（与“tmux 默认保守降级”
     不符）；
  3. 图片说明未展示原始尺寸/文件大小/协议来源/降级原因；
  4. 未提供终端能力诊断命令（UX-04）。

### 1.8 终端协议检测是否在 TUI 启动前执行；探测是否消费输入或干扰 stdin

- 是：`bioa/cli.py:_launch_tui` 在创建 `BioAApp` 与 `app.run()` 之前调用
  `probe_image_protocol()`；结果写入 `BIOA_DETECTED_IMAGE_PROTOCOL`（`setdefault`）。
- `probe_image_protocol(timeout=0.35)`：
  - 若设置了 `BIOA_IMAGE_PROTOCOL` / `BIOA_TERMINAL_IMAGE_PROTOCOL`（包括 `"auto"`）直接返回
    None；
  - 先置 `_PROBE_DONE = True` 再检查 `_termios_inputs()`（非 tty 时也会永久标记已完成）；
  - `tty.setcbreak(fd_in)`，向终端写 DA1（`\x1b[c`）+ Kitty graphics 查询，`select` 读取
    fd_in 直到收到两类回复或超时，finally 中 `termios.tcsetattr(..., TCSADRAIN, old)`；
  - 匹配 `\x1b_G...OK` → kitty；DA1 参数含 `4` → sixel；
  - **会消费用户在启动期间输入的任何字符**（与终端回复一起读入 `data` 后丢弃，既不回显也不
    交给 Textual），违反规范“不得吞掉用户在启动时输入的按键”；
  - tmux 下仍会发送查询（虽然默认返回半块），可能产生短暂延迟/转义污染；
  - 恢复 termios 用 `TCSADRAIN`（不丢弃输入），但已读走的数据无法恢复；
  - 探测在 Textual 接管 stdin 之前，本身不干扰 Textual 的 stdin 线程，但存在上述吞键问题。
- 修复方案：探测前先 `select(..., 0)` 检查是否有待处理输入，有则跳过探测；解析后把非响应残留
  保存到模块级待处理队列并由 `BioAApp.on_mount` 写入 Composer（不清空用户输入）；tmux/screen 下
  直接跳过探测；修正 `_PROBE_DONE` 设置时机；支持 `BIOA_IMAGE_PROTOCOL=auto` 与非法值告警。

### 1.9 Linux 本地 PTY、SSH、tmux 下的行为差异

| 维度 | Linux 本地 PTY | SSH | SSH + tmux |
|---|---|---|---|
| 协议探测 | 可读到 DA1/Kitty 回复；探测准确率高 | 探测在本机服务器 pty 上运行，回复经 SSH 透传，通常同样有效；但服务器端 env 启发式不能代表客户端 | 当前会发查询；修复后跳过探测并默认 `halfblock`，除非显式 `BIOA_IMAGE_PROTOCOL`；显式原生协议时自动包 `DCS tmux;` 透传 |
| 图片查看 | `/view` 原生协议或 TUI 模态半块 | 同左；若探测失败/SSH 只转发 `TERM` 可能误判，需保守降级 | 默认半块模态；显式协议依赖 `allow-passthrough` 与终端支持 |
| 剪贴板 | GUI 会话下 `wl-copy`/`xclip`/`xsel` 可用；否则 OSC 52 | 通常无 DISPLAY，仅 OSC 52（取决于本地客户端，MobaXterm/PuTTY 等会忽略）或 tmux buffer | OSC 52 需 tmux passthrough/`set-clipboard`；`tmux load-buffer` 可用；自动回退会在未识别 OSC 52 时切终端原生选择 |
| 鼠标/选择 | Textual 鼠标捕获，滚轮/滚动条/拖选复制；Shift+drag 通常终端原生 | 同上，但鼠标事件经 SSH 转发；原生拖选由客户端处理 | tmux 下鼠标事件可能被 tmux 截获（需 `set -g mouse on` 或按住 Shift 透传） |
| 终端恢复 | 退出后恢复备用屏/鼠标/光标（Textual driver） | 同左（经 SSH） | 同左；退出 TUI 后 tmux 状态由 tmux 维护 |

### 1.10 现有测试未覆盖的真实终端行为

现有 TUI 测试全部使用 Textual `run_test` 无头驱动 + 合成事件，未覆盖：

1. 真实 PTY 下的滚轮延迟、Output 字节量、滚动是否实际改变视口、无闪烁；
2. 流式输出期间向上滚动视口不被拉回（仅有静态 `add_widget` 版本）；
3. `probe_image_protocol` 吞掉启动按键、termios 恢复、tmux 跳过、无 tty 行为、非法协议值告警；
4. Kitty / iTerm2 / Sixel 在真实终端的图像显示（仅测了编码字节与包装函数）；
5. TUI 退出后备用屏/鼠标模式/光标恢复；
6. 原生图片查看器暂停/恢复后的输入焦点、滚动位置、Composer 内容保留；
7. 拖选跨两段、中文/emoji、代码块缩进、表格复制；Shift+drag 不触发自动复制；
8. `Ctrl+C` 在有选区且任务运行中的 interrupt 语义（现存在缺陷）；
9. clipboard helper 不存在时明确失败、helper 超时下 UI 不长时间阻塞、OSC 52 不假报成功；
10. TerminalImage / 图片查看器的非阻塞渲染、大图限制、缓存失效（mtime/size/路径/终端尺寸）。

---

## 2. 三个用户问题的实际根因（结论）

1. **滚动/流式卡顿**：每条历史消息使用 Textual `Markdown` Widget，单条消息可产生 ~30 个 Widget，
   500 条消息约 5900 个 Widget；滚轮滚动、追加消息、流式换行都会触发整个 `Conversation` 重新
   布局（无头基线 500 条消息：滚动 p50 839 ms、流式更新 p50 710 ms、追加 1384 ms、挂载
   19 s）。次要因素：流式每 80 ms 重渲染完整 Markdown；`TerminalImage` 在 UI 线程同步解码；
   `_update_status` 在滚动跨越底部时同步查 SQLite。
2. **复制依赖 F2 / 复制不可靠**：（a）`Ctrl+C` 在有选区时被当作复制，破坏 interrupt 语义；
   （b）Shift+Drag 没有显式隔离，可能被 Textual 自动选择/自动复制；（c）OSC 52 总是先发送，
   且 `CopyOutcome.terminal` 只表示已写入 driver，UI 对未确认终端支持的情况使用了成功样式，
   容易造成“假报成功”；（d）`terminal_likely_supports_osc52` 未识别 Windows Terminal / VS Code；
   （e）F2 仍出现在状态栏/README 的恢复提示中。
3. **图片只能半块显示**：对话内 `TerminalImage` 设计为始终 half-block 预览（Path B），原生协议
   仅用于 `/view` 全屏查看器；对话内原生 inline 渲染尚未实现且未评估第三方 Widget 兼容性。
   此外图片解码/缩放全部在 UI 主线程同步执行、无缓存/像素上限、无协议能力结构化诊断与原图元数据
   说明。

---

## 3. 计划修改（按 Phase）

- **Phase 1（滚动性能）**：用单 Widget 的 Rich 文本渲染替换历史消息中的 Textual `Markdown`
  Widget（复用 `render_streaming_markdown`，消息 Widget 数 30 → 1–3）；保持完整 Markdown 语义
  （标题/粗体/代码/表格/列表/中文/换行）与选择复制能力；流式刷新节拍 0.06–0.08 s、未变化跳过；
  图片预览改线程渲染 + 缓存 + 像素上限；基准复测 60/200/500 条消息。
- **Phase 2（选择与复制）**：移除 `Ctrl+C` 的复制分支（保留 interrupt）；Shift 修饰鼠标不触发
  自动复制；剪贴板优先系统 helper、其次 OSC 52（可禁用/不信任时不假报成功）；捕获 stderr/
  returncode；限制写入超时；扩展 OSC 52 终端识别（WT_SESSION/VS Code）；F2 保留兼容但文档/提示
  改为 Ctrl+Shift+C / Ctrl+Insert / `/select`；补齐规范 5.5 所列测试。
- **Phase 3（图片）**：新增 `TerminalCapabilities` + 能力诊断（`/terminal`）；修复探测吞键/时序/
  tmux 保守策略/非法值告警；`TerminalImage` 与 `ImageViewerScreen` 异步渲染、缓存 key 含
  路径+mtime+size+尺寸+协议+色彩模式、最大像素/尺寸守卫、caption 显示原图尺寸/大小/降级原因；
  创建 `dev/terminal_image_poc` 评估 inline native 方案并记录结论（本版本交付 Path B）；更新
  真实终端矩阵中未验证项为 Not Tested。
- **Phase 4**：全量回归、版本号 0.2.1、README / DEVELOPMENT / dev_changes / 测试矩阵更新、按
  Phase 独立提交。

> 不修改 Agent Core、Skill Engine、R 执行流程、数据库 schema、Artifact/Provenance schema；
> 不更换 Textual、不新增运行时依赖；不默认关闭鼠标捕获。


---

## 4. 修改后结果摘要（2026-12-28）

- 三条问题的根因对应修改：轻量单 Widget 消息渲染 + 状态栏 `layout=False` + 流式布局节流；
  `Ctrl+C` 纯 interrupt + Shift 拖动隔离 + 剪贴板 helper 优先/OSC 52 真状态提示；图片 worker
  渲染缓存 + `TerminalCapabilities`/安全探测 + `/terminal` 诊断 + `/view` allowlist + Path B PoC。
- 性能（500 条混合消息，无头）：scroll p95 1966.7 → 9.4 ms；stream p50 709.8 → 9.0 ms；
  mount 18969 → 3426 ms；真实 PTY 滚轮 p95 98.0 → 12.2 ms。
- 测试与终端矩阵：见 `docs/engineering/TUI_TEST_MATRIX_v0.2.1.md`（真实 Kitty/Sixel/WSL/SSH/tmux
  项均诚实标记为 Not Tested；本地 PTY 完成滚轮基准与退出恢复序列检查）。
