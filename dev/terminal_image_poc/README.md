# Terminal Image PoC (v0.2.1, Phase 3)

本目录用于评估把终端原生图形协议（Kitty / iTerm2 / Sixel）内嵌到 Textual 对话
时间线的可行性。**它不接入主程序，也不引入任何新依赖。**

## 评估对象

| 方案 | 评估结论 |
|---|---|
| `textual-image` / `par-textual-image` 第三方 Widget | 需要新增运行时依赖；Textual 8.2.8 的 compositor 负责差分渲染与滚动裁剪，第三方 Widget 需与其生命周期/裁剪/清理完全配合。本环境没有真实 Kitty/Sixel 终端与对应包安装，无法完成规范要求的 6 项实机验证，故 v0.2.1 **不引入**。 |
| 在 Widget `render()` / 后台线程直接 `os.write(stdout, escape)` | **禁止**：会被 Textual 后续差分刷新覆盖，滚动后残留/错位，退出后可能污染终端，tmux/SSH 下不可控（PoC `--native` 仅演示该风险）。 |
| Path B：对话内 half-block 预览 + `/view` 全屏原生查看器 | v0.2.1 采用方案。预览与元数据（文件名/原图尺寸/文件大小）在 worker 线程渲染并缓存；`/view` 在支持协议的终端暂停 TUI 并全屏发送原始 PNG 字节（Kitty/iTerm2）或 Sixel，失败/不支持时回退 TUI 内半块/ASCII 模态查看器。 |

### 对话内原生图 Spike（2026-12-29）

`native_inline_spike.py` 原型验证了基于 Kitty TGP Unicode placeholders + Textual
driver 输出队列的 `NativeInlineImage` Widget（零新依赖）：支持随对话滚动/裁剪、
`set_image()` 原地样式更新、卸载/退出清理，并保留 halfblock 回退。协议字节、输出顺序与
生命周期已通过无头及 PTY 自测；真实终端视觉验收仍待完成。

```bash
.venv/bin/python dev/terminal_image_poc/native_inline_spike.py --selftest
.venv/bin/python dev/terminal_image_poc/native_inline_spike.py --pty-selftest
BIOA_IMAGE_PROTOCOL=kitty .venv/bin/python dev/terminal_image_poc/native_inline_spike.py --show
```

完整结论与接入方案见 `dev/terminal_image_poc/NATIVE_INLINE_SPIKE.md`。

## 验证状态

- 已在本环境验证：`--selftest`（半块渲染、原图元数据、缓存、协议检测）；
- 已通过自动化测试验证：Kitty/iTerm2/Sixel 编码字节、tmux DCS passthrough 包装、
  Native viewer 的 suspend/restore 调用顺序；
- **Not Tested（本服务器无对应终端）**：真实 Kitty / WezTerm / iTerm2 / Sixel 终端上的
  内嵌显示位置、滚动残影、卸载清理、tmux/SSH 透传。详见
  `docs/engineering/TUI_TEST_MATRIX_v0.2.1.md`。

## 运行

```bash
.venv/bin/python dev/terminal_image_poc/poc_inline_image.py --selftest
# 在真实终端中手动查看半块预览（可滚动、退出后检查终端状态恢复）：
.venv/bin/python dev/terminal_image_poc/poc_inline_image.py --show
```
