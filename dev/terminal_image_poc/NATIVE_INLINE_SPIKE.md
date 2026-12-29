# 对话内原生图 Widget — 可行性 Spike 报告

> 日期：2026-12-29
> 关联：`docs/engineering/TUI_AUDIT_v0.2.1.md` §1.7 / §2.3、`dev/terminal_image_poc/README.md`
> 原型代码：`dev/terminal_image_poc/native_inline_spike.py`（不接入主程序、不新增依赖）

## 1. 目标

BioA 的核心使用场景之一是**基于用户需求不断调整可视化结果**：用户说“点大一点 /
换配色 / 少标几个基因”，BioA 通过 presentation-only rerender 重新出图（不重跑统计）。
要形成有效反馈闭环，用户必须在对话时间线里**直接看到真正的 PNG**，而不是半块缩略图或
每次都要 `/view` 全屏查看。

Spike 要回答的问题：

1. 能否在现有 Textual 8.2.8 的对话流里内嵌终端原生协议图片，并随滚动/裁剪/差分刷新
   正常工作？
2. 图片更新（样式调整）如何不残留旧图、不泄漏终端图片缓存？
3. 需要新依赖吗？与现有协议探测、tmux 策略、半块回退如何衔接？
4. 哪些必须在真实终端上验收？

## 2. 原型方案

原型实现了约 300 行零依赖的 `NativeInlineImage` Widget（Kitty Terminal Graphics
Protocol，TGP）：

- **Unicode placeholder 方案**：每个图片单元格渲染
  `U+10EEEE` + 行/列组合变音符 + 图片 id 变音符，前景色编码 image id 的低 24 位。
  图片的占位符是**文本网格的一部分**，因此 Textual compositor 的差分刷新、滚动、
  裁剪、resize 全部原样生效，不需要自己计算屏幕坐标或处理滚动残影。
- **通过 Textual driver 输出队列发送协议**：上传 PNG（`f=100`，4096 字节分块）、
  虚拟放置（`a=p,...,U=1`）、清理（`a=d,I=<id>`）全部在 `render()` 中调用
  `app._driver.write()` 排队，与帧输出共用同一 WriterThread，保证“上传 → 放置 →
  占位符帧”的顺序。这修正了 v0.2.1 中直接 `os.write(stdout, ...)` 与 Textual 差分
  渲染竞争的问题。
- **懒加载 + 生命周期**：文件读取 / PNG 转换在 worker 线程完成；Textual 只渲染可视
  Widget，图片滚出视口前不会上传协议；`set_image()` 原地更新（先释放旧 id 再发送新
  id）；`on_unmount` 释放当前 id；tmux 下自动包 `DCS tmux; ... ST` 透传。
- **尺寸**：复用 `terminal_image._fit_cells`（60×24 默认盒、按原图宽高比），发送原始
  PNG 字节、由终端按 `c/r` 放置缩放，不经过二次有损缩放。

### 运行方式

```bash
.venv/bin/python dev/terminal_image_poc/native_inline_spike.py --selftest
.venv/bin/python dev/terminal_image_poc/native_inline_spike.py --pty-selftest
# 需真实 Kitty 兼容终端；--show 中 u=样式调整(原地更新) a=追加新图 q=退出
.venv/bin/python dev/terminal_image_poc/native_inline_spike.py --show
# 非 Kitty 终端强制演示协议字节（仅实验）：
BIOA_IMAGE_PROTOCOL=kitty .venv/bin/python dev/terminal_image_poc/native_inline_spike.py --show
```

## 3. 已验证结果（本服务器，2026-12-29）

环境：Python 3.13.13、Textual 8.2.8、Rich 15.0.0、Pillow 13.0.0；`TERM=xterm-256color`，
无 Kitty/WezTerm/Ghostty/Sixel 终端、无 tmux。

### 3.1 `--selftest` 通过

- 协议字节：PNG 分块重组后与原文件逐字节一致；首块含 `i=<id>,m=1,f=100,q=2`，
  末块 `m=0`；放置块含 `a=p,i=<id>,c=cols,r=rows,U=1,q=2`；删除块含 `a=d,I=<id>`。
- 占位符：`rows × cols` 网格，每格 4 个码点（`U+10EEEE` + row/col/id 变音符），
  前景色 RGB 与 image id 低 24 位一致；超过 297 格明确抛 `ValueError`。
- tmux 包装：`\x1bPtmux;` + 双写 ESC 已验证。
- Textual 无头集成（`run_test`）：
  - 图片位于 30 条历史消息之后（初始视口外）时**不上传任何协议**（懒渲染）；
  - 滚动到视口后完成异步加载并发出上传 + 放置；滚出再滚回不重复上传、id 不变；
  - `set_image()` 原地更新（模拟样式调整）：发出旧 id 的 `a=d,I=` 与新 id 的上传；
  - `widget.remove()` / 清屏卸载时发出 `a=d,I=` 清理。

### 3.2 `--pty-selftest` 通过（真实 LinuxDriver + PTY）

在 100×30 的真实 PTY 中启动 `--demo-autoquit`，捕获约 51 KB 输出字节，断言：

- 输出顺序满足 `f=100`（上传）→ `U=1`（虚拟放置）→ `U+10EEEE` 占位符单元格 →
  `a=d,I=`（退出清理）；
- 真实 Textual `LinuxDriver` 输出队列与协议字节共存，无交错异常。

### 3.3 第三方 `textual-image` 评估

下载 `textual-image 0.14.4`（PyPI，LGPL-3.0）于临时目录实测：

- 与 Textual 8.2.8 无头集成可用，支持 TGP Unicode placeholders + Sixel + halfcell /
  unicode 回退，内部实现的正是本 spike 采用的 placeholder 方案（变音符表来源）；
- 但：协议写 `sys.__stdout__`（Textual `LinuxDriver` 写 `sys.__stderr__`，存在跨
  fd 与 WriterThread 的排序风险）；import 时同步探测终端（最多 2 秒，且必须在
  Textual 接管 stdin 前执行）；支持协议无 iTerm2；尺寸默认填满容器、需额外 CSS；
  LGPL 许可需评估分发义务。

结论：**本 spike 不引入 `textual-image` 依赖**；自研最小 TGP Widget 更贴合 BioA 现有
探测/回退/tmux/caption/iTerm2 全屏链路。若后续要做 Sixel 内嵌，可参考其
`render_lines` 注入方式或届时再评估引入。

### 3.4 未验证（需真实终端）

**Not Tested**：真实 Kitty / WezTerm / Ghostty / Konsole 上的视觉渲染效果、滚动残影、
resize 重排、tmux 透传占位符、SSH 场景、inline 模式（`BIOA_TUI_INLINE=1`）。本服务器
无这些终端，PTY 捕获只能证明协议字节与顺序正确，不能证明终端最终像素渲染正确。

## 4. 可行性结论

| 问题 | 结论 |
|---|---|
| Kitty TGP 对话内嵌 | ✅ 可行；零依赖约 300 行，Textual 生命周期/差分/滚动裁剪天然复用 placeholder 文本网格；协议字节与顺序已在 PTY 验证 |
| 样式调整迭代体验 | ✅ `set_image()` 原地更新已覆盖；追加新消息场景天然支持多 Widget 独立 id；旧图释放与退出清理已验证 |
| 依赖 | ✅ 不需要新增运行时依赖（复用现有 Pillow / Textual / Rich 与 `terminal_image.py`） |
| iTerm2 内嵌 | ⚠️ iTerm2 无 placeholder 等价协议，保持现有 half-block 预览 + 点击/`/view` 全屏原生图 |
| Sixel 内嵌 | ⚠️ 需额外实现基于 `render_lines` 的注入与裁剪（可参考 `textual-image`），建议立项第二阶段 |
| 终端兼容 | ⚠️ 依赖终端同时支持 TGP 与 Unicode placeholders 且启用真彩色；现有 tmux/SSH 保守降级为 halfblock 的策略应保留 |

### 主要风险与对策

1. **终端兼容性**：默认仅在 `detect_image_protocol()=="kitty"` 且
   `detect_image_color_mode()=="truecolor"` 时启用；提供 `BIOA_IMAGE_INLINE_NATIVE=0`
   关闭开关与 `/terminal` 诊断；任何异常回退现有半块预览 + `/view`。真实终端验收通过
   前建议默认仅对 Kitty/Ghostty 等已知终端开启，或先做显式开关灰度。
2. **前景色量化**：placeholder 用前景色编码 image id，必须 truecolor。BioA 在 tmux 下
   默认 256 色，此时不得启用原生内嵌（沿用 tmux→halfblock 保守策略）。
3. **带宽与 UI 线程**：原型在 worker 读文件/转 PNG，但 base64 分块在 `render()` 中
   同步编码；生产实现应在 worker 预生成分块或提前 base64，并复用现有像素/字节上限；
   大图可先在 worker 缩放到显示盒 2× 像素尺寸再发送以降低流量。
4. **终端图片缓存**：长会话中多张历史图会占用终端内存；生产实现可按“离开视口释放、
   回到视口重传”或保留当前数张策略。当前已验证卸载/清屏清理，未做视口驱逐。
5. **ID 冲突**：32 位随机起始计数器；同一终端并存多个 Widget 时各自独立。

## 5. 接入 BioA 的建议路径

1. **MVP（约 1–2 天）**
   - 将 spike Widget 整理为 `bioa/ui/native_image.py`（或并入 `terminal_image.py`），
     复用 `_fit_cells`、`image_metadata`、像素/字节上限与缓存 key（路径 + mtime +
     size + 显示盒 + 协议）。
   - `TerminalImage` 内部按能力选择：`kitty` + `truecolor` + 开关开启 → 挂载
     `NativeInlineImage`；否则保持现有异步半块 `render_cached_preview`。调用方
     （`AssistantMessage.compose`、`StreamingMessage.finalize`）不变。
   - Caption 改为“原图内嵌（Kitty 图形协议）”；点击仍打开 `/view` 全屏。
   - `/terminal` 增加 native inline 状态与降级原因；新增环境开关
     `BIOA_IMAGE_INLINE_NATIVE=auto|1|0`。
   - 样式调整返回的新图（新消息或原地更新）即可在对话内以原图质量呈现。
2. **验证（约 1–2 天）**
   - 在真实 Kitty / Ghostty / WezTerm / Konsole 终端按下列清单验收；补充 tmux/SSH 用例；
   - 补充 pytest：协议字节、placeholder 编码、懒渲染、滚动不重复上传、`set_image`
     释放旧 id、卸载清理、非 kitty/非 truecolor 回退半块（默认测试环境仍走 halfblock，
     不破坏现有 128 项 UI 测试）。
3. **后续可选**
   - Sixel 内嵌；视口离开释放/重传；大图预缩放与传输压缩；
   - 若确认“样式调整时应替换上一条预览而不是追加新消息”，直接调用 `set_image()` 即可。

## 6. 真实终端验收清单

在 Kitty（以及希望支持的 Ghostty/WezTerm/Konsole）中运行 `--show`：

- [ ] 图片清晰显示、宽高比正确、不超出预留网格或被文字覆盖；
- [ ] 滚轮/PageUp/PageDown 滚动时图片随文本移动，视口边缘正确裁剪，无残影；
- [ ] 调整终端窗口大小 / 切换侧栏后图片尺寸重排，无旧位置残留；
- [ ] 连续按 `u`：新图替换旧图，无旧图像素残留，退出后无异常；
- [ ] 连续按 `a`：多张图片同时存在时滚动与清理正常；
- [ ] `Ctrl+L`（清屏）或 `/new` 后旧图全部清除；
- [ ] `q` 退出后 shell 提示符/备用屏恢复正常，无转义序列泄漏；
- [ ] tmux（开启 `allow-passthrough`）与 SSH 下行为符合预期或明确降级半块；
- [ ] 非支持终端（当前 xterm）自动保持半块预览，`/terminal` 给出原因。
