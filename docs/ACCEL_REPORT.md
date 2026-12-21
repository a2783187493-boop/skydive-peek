# TCC 加速落地报告 — CGEvent 真点击 / AX-first / peek daemon 接入

日期：2026-12-20 19:10–20:10 CST · 机器：Mac Studio M1 Max 32 GB · macOS 27.3 · 2560×1440 @1x（逻辑点）
权限前提（本次已拿到）：`AXIsProcessTrusted()=true`、`CGPreflightPostEventAccess()=true`、Screen Recording=true。
工作目录：`/Users/<user>/claude-code/scratch/pipeline`
所有改动前备份：同目录 `*.bak_tcc`（含 `results/bench_results.json.bak_tcc`、`results/telemetry_*.jsonl.bak_tcc`）。

> 注意：本机桌面同时被其他 agent / 用户使用（期间 frontmost 在 Claude / Chrome / 系统设置 间切换）。
> 所有真点击验证**只**在自己 `open -a TextEdit` 的临时文档窗口内进行（`/tmp/skydive_tcc_smoke/*.txt`），
> 完成后关闭文档、退出 TextEdit、`tell application "Claude" to activate` 还原焦点；未触碰 Safari、系统设置、用户窗口。

---

## 0. TL;DR（实测数字）

| 能力 | Before（旧代码 / 无 TCC） | After（本次） | 备注 |
|---|---|---|---|
| click 执行 | osascript System Events 约 **462–496 ms/次**（无 TCC 时直接 failed ~173–185 ms → simulated） | CGEvent **90.7 ms p50**（`skydive_cg` 进程墙钟，含 spawn；Executor 端 101 ms） | 快 ~4.5×；进程启动+WindowServer 首连占 ~60 ms |
| key / type 执行 | osascript 196–225 ms（cmd+a）/ 199 ms（keystroke） | CGEvent **129 ms**（cmd+a）/ **104 ms**（12 字符 type） | 快 ~1.6–2× |
| 真输入验证 | 从未跑通（全 simulated） | TextEdit：click → `cmd+a` → type `SKYDIVE_CG_FINAL` → AX 值完全一致 **PASS** | osascript fallback 也 PASS（见 §4 注） |
| AX 树 dump | 无（无权限） | TextEdit **63.7–93.9 ms**（12 items / 31 visited）；Calculator 124.6 ms（30 items）；Finder 177 ms（94 items） | 剪掉「关闭菜单」子树后 TextEdit 486→64 ms |
| AX-first see→click（live TextEdit，peek 开） | OCR-only：580 / 642 ms 且**选不中**（中文菜单栏 OCR 读不到） | AX-first：**351 / 286 ms** 命中（`文件`/`编辑` menubaritem，OR 0 ms，OCR 跳过） | 窗口内按钮 `文稿操作`：258.8 ms vs OCR-only 467.6 ms（miss） |
| OCR（fixture mail_compose） | 直连 CLI 291.2 ms p50 | peek daemon **126.1 ms** p50（2.3×） | 全屏 jpg OCR：441→286 ms；偶发系统级 Vision 卡顿 1.6–9 s 两路都会中 |
| capture / windows / info | screencapture PNG 186.5 ms / windows 76.9 ms / info 108.8 ms | peek daemon：jpg **44.9 ms** / **0.6 ms** / **13.9 ms** | `SKYDIVE_PEEK=1` 才启用，失败自动回退 CLI（已验证） |
| synthetic bench (rule, 60 题) | 基线 p50 415 raw / 309–320 sim-corrected，acc 0.50 | 直连 **326.3 ms**（acc 0.50 一致）；peek **163.9 ms**（acc 0.50 一致） | 见 §5 |
| synthetic cascade (60 题, peek) | acc 1.00，routes 30/18/12，p50 884.6 raw（586 sim-corrected） | acc **1.00**，routes **30/18/12 完全一致**；p50 1565.9 ms（Qwen 排队 p50 3.3–10.8 s，共享服务器争用） | 准确率/路由/缓存 0 回归；时延被外部 queue 放大 |
| real windows (20 题, peek, simulated) | acc 0.90（2 个错窗），routes 5/13/2，p50 1946.7；capture 183.5 / OCR 296.5 | acc **1.00**（20/20），routes 6/14/0；capture **36.5** / OCR **223.1**；p50 2214.8（Qwen 排队） | 见 §5.3；`SKYDIVE_SIMULATE=1` 不真点 |

---

## 1. 改动文件清单（全部在 `pipeline/` 下，可回退）

| 文件 | 改动 | 备份 |
|---|---|---|
| `native/skydive_cg.swift` **新增** → `bin/skydive_cg`（~110 KB） | 极简 CoreGraphics helper（只依赖 Foundation/CoreGraphics/ApplicationServices/Carbon，**不**链接 Vision/AppKit，spawn ~34 ms）：`cgclick x y [--right] [--double] [--count N]`、`cgtype "<text>" [--delay-ms N]`、`cgkey <spec>`（`cmd+a`/`enter`/`esc`/`0x24`…）、`cgpos`、`--probe`。JSON 输出 `{"ok":...}`。 | — |
| `native/skydive_native.swift` → `bin/skydive_native` 重编译 | 新增 `axdump [--pid P] [--max N] [--depth D] [--timeout S] [--budget-s S]`：AXUIElement 遍历，输出 `{ok,pid,app,ms,count,visited,truncated,time_up,items:[{role,subrole,title,description,placeholder,value,valueLen,text,x,y,w,h,enabled,focused,press,interactive,depth}]}`。默认取 frontmost app；容器角色跳过属性 IPC；**关闭的 AXMenu（0×0 frame）整棵剪枝**；总节点/深度/时间预算防卡死。 | `native/skydive_native.swift.bak_tcc`、`bin/skydive_native.bak_tcc` |
| `src/skydive_pipeline/ax.py` **新增** | `dump(pid=None,...)` 调 `skydive_native axdump`；`to_som_items(raw, origin, clip, ...)` 适配 SoM：角色映射（`AXButton→button`…）、过滤容器角色、按 capture 区域平移/裁剪（window 捕获用窗口局部坐标）、label 优先级 title>placeholder>description>value、丢弃超长文档 `AXTextArea`、丢弃与文本控件同名的 `AXImage`、输出 `ref`（`ax:<pid>:<idx>:<role>`）/`enabled`/`focused`/`pressable`/`interactive`。 | — |
| `src/skydive_pipeline/som.py` | `Element` 增加 `ref`, `enabled`, `focused`（带默认值，向后兼容）；`build_elements(..., ax_items=...)` 携带 AX meta，嵌套在交互控件内的 AX 标签去重（沿用 OCR-vs-AX 去重）。 | `som.py.bak_tcc` |
| `src/skydive_pipeline/selector.py` | `RuleSelector` 新增 `_prefer_interactive()`：同标签多候选打平时（如 AX button "Save" + statictext "Save"）优先唯一交互控件；纯 OCR 列表（全 `text` 角色）行为不变。 | `selector.py.bak_tcc` |
| `src/skydive_pipeline/actions.py` | `Executor` 快路径 **CG (`bin/skydive_cg`) → osascript System Events → simulated**；`force_simulated` 参数；env `SKYDIVE_SIMULATE=1` / `SKYDIVE_EXEC_BACKEND=auto|cg|osascript|simulated`；`capabilities()` 增加 `cg_helper/backend/simulate_forced`，`real_click` 改为 cg 或 osascript 可用；能力探测走 `native.run_native(["info"])`（**绕过 peek daemon**，TCC 是按进程的）；修复旧 `key` 分支那个无意义的 `key code 0 using {key code 0}`，新增 `applescript_key()` 把 `cmd+q`/`enter`/`cmd+shift+z` 翻译成 System Events 语句。 | `actions.py.bak_tcc` |
| `src/skydive_pipeline/session.py` | `StreamingSession(ax_first=, ax_merge=)`（默认取 cfg，opt-in）；`ax_pid` 可覆盖；`_ax_context`（窗口帧用 meta 的 pid/origin/clip；全屏帧 pid=None 让 helper 自己取 frontmost，省一次 `info` spawn）；`_ax_dump_items`；**AX-first**：AX 树 → rule → Qwen（仅 AX 元素），命中即 `ocr_skipped=True`、`target_source="ax"`、`target_ref`，未命中 `ax_fallback=True` 回退 OCR（并复用已 dump 的 AX items 做 merge）；**open_app 意图在感知之前判断**，直接跳过 OCR/AX；fixture 帧（`frame_path`/`kind=file`）`force_simulated=True` 永不真点击；telemetry 增加 `ax_ms/ax_items/ax_elements/ocr_skipped/ax_fallback/target_ref/target_source`。 | `session.py.bak_tcc` |
| `src/skydive_pipeline/config.py` | `CG_BIN`；`ax_first` / `ax_merge` 字段 + env `SKYDIVE_AX_FIRST=1` / `SKYDIVE_AX_MERGE=1`。 | `config.py.bak_tcc` |
| `src/skydive_pipeline/cli.py` | 新子命令 `skydive ax [--pid] [--max] [--budget] [--json]`；`demo`/`pick` 增加 `--ax-first`、`--ax-merge`、`--ax-pid`、`--dry-run`；`skydive info` 增加 `native_local`、`executor` capabilities、ax 配置开关。 | `cli.py.bak_tcc` |
| `src/skydive_pipeline/frames.py` | 窗口捕获 meta 增加 `pid`（AX 定位窗口所属进程）。 | `frames.py.bak_tcc` |
| `src/skydive_pipeline/bench.py` | `run_synthetic` 的 session 加 `dry_run=True`（**安全修复**：拿到 TCC 后旧代码跑合成 fixture 会真的往屏幕坐标点过去）。 | `bench.py.bak_tcc` |
| `tests/test_smoke.py` | 新增 `test_ax_adapter_and_roles`（AX 适配、容器/textarea/image 过滤、role 打平、OCR/AX 去重）。6/6 PASS。 | `test_smoke.py.bak_tcc` |
| `native.py` | 验证 `SKYDIVE_PEEK` 路由/回退（07:49 上一轮已接入，本身逻辑未改）；**修复**：`frontmost()`/`frontmost_window()` 改为直连 `run_native(["info"])` —— peek daemon 的 `info.frontmost/frontmost_pid` 是**陈旧的**（实测停在启动时的 Claude），导致 `SKYDIVE_PEEK=1` 下 `capture_front_window` 抓错窗口（bench real 首跑 20/20 skipped）；`list_windows`/OCR/capture/info 仍走 daemon。 | `native.py.bak_tcc` |
| `frames.py` 的 `SKYDIVE_PEEK` 接入 | 早已存在；仅给窗口捕获 meta 增加 `pid`（AX 定位窗口所属进程）。 | `frames.py.bak_tcc` |

备注：`native.py` 的 peek 路由会在第一次调用时缓存 `PeekClient`（长连接）；运行中改 `SKYDIVE_PEEK_SOCK` 不会生效，需要新进程（验证回退时用的新进程）。

---

## 2. CGEvent 真点击/键入（任务 1）

### 2.1 为什么单独写 `skydive_cg` 而不是塞进 `skydive_native`
- `skydive_native` 链接 Vision+AppKit，`info` 一次 spawn 就要 **114.6–130 ms**；纯 CoreGraphics helper 的 `--probe`（含 spawn+preflight）**34.3 ms p50**。
- 进程内拆分（最小 probe）：`CGPreflightPostEventAccess` ~14.5 ms（首次）→ 首个 `CGEvent` 创建/attach WindowServer ~44 ms → 首次 `post` ~16 ms → 事件间 usleep 6+6 ms。合计 wall ≈ **88–93 ms**（+ Swift runtime spawn ~34 ms 已含在 wall 内）。
- 坐标：CGEvent 鼠标坐标就是主屏全局逻辑点（原点左上，2560×1440 @1x），与 `screencapture`/AX frame 一致，无换算。

### 2.2 踩到的坑（重要，已修）
- **Sticky Command**：只在 keyDown/keyUp 事件上设 `.maskCommand`（而不发 Command 键自身的 down/up）会在 WindowServer 留下粘滞修饰键 → 之后的 `cgtype`（`CGEventKeyboardSetUnicodeString`）被当成 Cmd 快捷键，**字符全部丢失**（只插入 `\n` 等 keycode 事件）。修复：`postKey` 按序发真实修饰键 keyDown（55/56/58/59）→ 主键 down/up → 逆序 keyUp；`cgtype`/`cgclick` 的事件显式 `flags = []`。修复后 click→cmd+a→type 序列稳定 PASS。
- `CGWarpMouseCursorPosition` 多余（`mouseMoved` 已移动光标）且耗 ~12 ms，已去；事件间 sleep 12→6 ms。
- 已知限制：`cgkey` 命名键表是 US/ANSI 键码（字母数字/方向/功能键）；`cgtype` 走 unicode string 事件（≤20 UTF-16 单元分块；`\n`/`\t` 用 keycode 36/48），不受键盘布局限制。每次调用一个进程（想再降到 ~2–5 ms 需要常驻 exec daemon，本轮未做）。

### 2.3 实测（同一 TextEdit 测试窗口）
| 调用 | Executor `executed/simulated` | Executor 端 ms | helper 内部 `ms` | System Events 对照 |
|---|---|---:|---:|---:|
| click (637,327) | True / False | **101.4** | 93.35 | 462.3–496.2 |
| key `cmd+a` | True / False | **129.3** | 122.08 | 195.7–225.3 |
| type 12 chars | True / False | **103.7** | 96.57 | 186.2–198.7（17 chars） |
| raw `cgclick` ×10 wall | — | 90.7 p50（min 88.0，max 454 首次冷） | ~84–93 | — |
| `SKYDIVE_EXEC_BACKEND=osascript` fallback（无 cg 二进制） | True / False | 462.3 | — | 可用 |

- 旧代码口径（PIPELINE_REPORT）：无 TCC 时 click/type/key 全 simulated（0.3 ms 假动作）；有 TCC 但旧代码会走 osascript click（实测 ~460–500 ms 真点击；上一轮 173–185 ms 是失败 osascript 的耗时）。
- Executor 首次 `capabilities()` 因包含 osascript 探针 + local info 约 713 ms（一次性）；真点击热路径**不再**触发 `local_info()` 探针（已改为由 helper 自己 preflight，失败返回 `post_event_not_granted` 再回退），首击从 211 ms 降到 101 ms。

---

## 3. AX-first（任务 2）

### 3.1 AX 能取到什么（本机实测）
- **TextEdit** (`open -a TextEdit /tmp/.../ax_note.txt`)：12 items —— `AXTextArea`（文档文本、focused、frame）、`AXMenuButton '文稿操作'`、`AXImage`/`AXStaticText 'test_note.txt'`、8 个 `AXMenuBarItem`（Apple/文本编辑/文件/编辑/格式/显示/窗口/帮助，frame 在 y=0..30，press=True）。菜单项（302 个）在菜单**关闭**时全部是 0×0 frame，剪枝后 visited 364→31。
- **Calculator** (`open -a Calculator`)：30 items —— 全部按钮有中文标签+frame（7/8/9/乘/加/等于/全部清除/删除/百分比/除/减/更改正负号/0/1-6…，press=True）+ 6 个菜单栏项 + 2 个静态文本；124.6 ms。
- **Finder**：94 items（28 statictext + 28 image + 11 radio + 10 button + 8 menubaritem + 7 textfield + …），177 ms（优化后，无截断）；优化前 1.66 s（visited 800 截断）。
- 窗口捕获时坐标按 `(wx, wy)` 平移并裁剪到窗口矩形；菜单栏元素（屏幕 y=0..30）在窗口局部坐标下自然被裁掉；超过窗口面积 35% 的 `AXTextArea` 文档区被丢弃（避免吞掉 OCR 行）；valueLen>30 的 `AXTextArea` 丢弃。

### 3.2 AX-first 路径（`--ax-first` / `SKYDIVE_AX_FIRST=1`）
`capture → gate → (intent? 直接 open_app，跳过感知) → axdump(65–95 ms) → to_som_items → build_elements → rule → Qwen(仅 AX 元素) → 命中即执行（0 ms OCR）；未命中 → 回退 OCR(+可选 AX merge) → 原 cascade`。
实测（live TextEdit，`SKYDIVE_PEEK=1`，`dry_run=True`，`mode=rule`）：

| 场景 | 路径 | see→click ms | OCR ms | AX ms | 选中 |
|---|---|---:|---:|---:|---|
| 全屏 `Click the 文件 menu` | AX-first | **351.0** | 0 (skipped) | 65.5 | 文件 menubaritem [115,0,46,30] ref `ax:…:6:menubaritem` |
| 同上 | OCR-only | 579.9 | 400.4 | — | **no_rule_match**（中文菜单栏 OCR 读不到） |
| 同上 | AX-merge | 717.2 | 422.2 | 69.2 | 文件（n_el 25→35，role=menubaritem） |
| 全屏 `Click the 编辑 menu` | AX-first | **285.5** | 0 | 70.0 | 编辑 menubaritem |
| 同上 | OCR-only | 641.7 | 430.7 | — | no_rule_match |
| 窗口 `Click the 文稿操作 button` | AX-first | **258.8** | 0 | 65.5 | 文稿操作 menubutton ref `ax:…:1:menubutton` |
| 同上 | OCR-only | 467.6 | 253.9 | — | no_rule_match |
| 同上 | AX-merge | 528.4 | 270.7 | 68.5 | 文稿操作（n_el 4→5） |
| 窗口 `Click test_note.txt`（AX 打平回退） | AX-first | 589.2 | 215.1 | 161.1 | no_rule_match（回退 OCR） |
| 同上 | OCR-only | 501.5 | 287.7 | — | no_rule_match |

- 结论：AX 命中时省 OCR（约 −200～−360 ms）且能选中 OCR 压根读不到的菜单栏/中文标签；AX miss 回退比纯 OCR 多花 ~90–160 ms（AX dump 成本）。AX 调用本身受系统负载影响有抖动（55–486 ms 均见过；p50 ~64–94 ms）。
- AX-first + **Qwen** 分支也验证过（TextEdit 窗口，`mode=qwen --ax-first --dry-run`，`Click the 文稿操作 button`）：`route=qwen, route_reason="ax_ok", target_text="文稿操作", target_ref="ax:52178:1:menubutton", target_source="ax", ax_ms=83.4, ax_items=2, ocr_ms=0, ocr_skipped=True`；elements 仅 2 个（`statictext qwen_ax.txt` + `menubutton 文稿操作`，重复 image 已去掉）。该次 Qwen 排队 11.1 s（共享服务器），属外部争用不是代码耗时。
- open_app 意图感知前移：`dry_run` 下 `Open Calculator` → `route=intent_open_app, perception_skipped=intent_open_app, ocr_ms=0, som_ms=0, select_ms=0, n_elements=0`（不再做 OCR/AX；当时 peek daemon 正被后台 bench 占着所以整步 wall 930 ms，空闲时只剩 capture+gate ~100 ms）。
- AX-first 命中时 telemetry 记录 `ax_ms, ax_items, ax_elements, ocr_skipped=True, target_source="ax", target_ref`；回退时 `ax_fallback=True`。事件流仍发 `som`（`via: "ax"`）。
- AX 只能看到 frontmost app（全屏）或窗口 pid（窗口捕获）；非 frontmost 的其他窗口仍靠 OCR → 没命中自动回退，不会丢功能。
- CLI：`./bin/skydive ax --pid $(pgrep -x TextEdit)` 可看适配后的 AX 元素；`./bin/skydive demo "…" --source window --mode rule --ax-first --dry-run` 可安全试选（不真点）。

---

## 4. 真点击 smoke test（任务 4，仅自己的 TextEdit 窗口）

流程（脚本在 `/tmp/skydive_probe/`，临时文档 `/tmp/skydive_tcc_smoke/*.txt`，未入库）：
1. 记录当前 frontmost → `open -a TextEdit /tmp/...` → `activate` → `axdump` 取 `AXTextArea` frame 算安全点击点 (637,327)（窗口中心，文档区内）。
2. `Executor(cfg)` → capabilities：`{ax_trusted:true, post_event:true, osascript_ax:true, cg_helper:true, backend:"cg", real_click:true}`。
3. CG 快路径：`click (637,327)` → `cmd+a` → `type "SKYDIVE_CG_FINAL"` → AXTextArea value == `SKYDIVE_CG_FINAL` **PASS**（之前一轮 `HELLO_FROM_CG 123` 同样 PASS）。
4. 回退：`SKYDIVE_EXEC_BACKEND=osascript`（及 `cg_bin` 指向不存在路径）→ click executed=True 462–496 ms；cmd+a + keystroke 能改文本，**但 System Events keystroke 把 `_` 打成了 ` a `**（"OSA_FALLBACK" → "OSA a FALLBACK"）→ 真实场景请以 CG 为主路径。
5. 安全守卫：`force_simulated=True`（fixture 帧）→ `executed=False, simulated=True`，`cgpos` 确认光标未动。
6. 清理：`close every document saving no`（只有我们的 1 个文档）→ `quit TextEdit` → `tell application "Claude" to activate` → 确认 frontmost=Claude、TextEdit 已退出。全程未对 Safari / 系统设置 / 用户窗口发送任何点击或按键。
7. 小插曲：TextEdit 会自动保存到临时文件（第一次 `saving no` 前已 autosave "OSA" 到 /tmp 测试文件，无害）。

---

## 5. bench 重跑（任务 5）

**环境现实**：跑 bench 时 Qwen4（:8080）正被其他 agent 共享占用，`queue_to_start` 单次 0.2–19 s（观测 33.9 s/次的最坏用例）；系统级 Vision 偶发卡顿 1.6–9.3 s（daemon 报告里也记录过）；桌面被其他 agent 使用（frontmost 多次跳变）。因此所有数字都注明口径；`real` 段会用 `SKYDIVE_SIMULATE=1` 跑（不真点），并在结束后关闭自己打开的 TextEdit/Safari。

### 5.1 基线（Before，来自 `results/bench_results.json.bak_tcc` / PIPELINE_REPORT，无 TCC、无 peek）
| 项 | 数值 |
|---|---|
| synthetic rule (60) | acc 0.50（verbatim 17/17, paraphrase 13/31, icon 0/12），p50 **415.0** raw / ~309–320 sim-corrected，OCR p50 300.5 ms |
| synthetic qwen (60) | acc 0.80（text 48/48, icon 12/12 abstain），p50 **1687.8** ms，select p50 1158.3 ms |
| synthetic cascade (60) | acc **1.00**，routes rule 30 / qwen 18 / vlm 12，p50 **884.6** raw / 586 sim-corrected |
| cache session（qwen 60 步） | 60/60 `cache=hit`，cached fraction **96.33 %**（451 424 / 468 616 tokens） |
| real windows (20) | acc 0.90，routes rule 5 / qwen 13 / vlm 2，see→click p50 **1946.7** ms / p95 3681.4；TextEdit 673×439 OCR 396 ms，Safari 1324×940 OCR 302 ms |
| live E2E | `Open Calculator` see→click 1709–2010 ms（exec 918–1199）；`打开文本编辑` 2352–2763 ms |

### 5.2 After — synthetic rule（60 题，两次独立运行，输出隔离到 `/tmp/skydive_bench_rule_*`）
| 配置 | acc | routes/by_kind | see→click p50 / p95 | wall |
|---|---:|---|---:|---:|
| 直连（SKYDIVE_PEEK 未设） | 0.50 | rule 60；verbatim 1.0 / paraphrase 0.4194 / icon 0.0（与基线完全一致） | **326.3 / 2222.9 ms** | 36.7 s |
| peek daemon（SKYDIVE_PEEK=1） | 0.50 | 同上完全一致 | **163.9 / 250.5 ms** | 21.3 s |

→ 直连与基线 sim-corrected 309–320 ms 一致（无回归；p95 2222 ms 是一次 Vision 卡顿）；peek 把 OCR 主导的 rule 路径再砍一半（≈2.0×，与 daemon 报告 149.5 ms 同量级）。

### 5.3 After — full `bench --only synthetic,cache`（`SKYDIVE_PEEK=1`，19:27:59–19:43:49，wall ~16 min，几乎全耗在共享 Qwen 队列）
输出：`results/bench_results.json`（本次覆盖写入；原文件在 `results/bench_results.json.bak_tcc`）+ `results/bench_accel_after_synthetic_cache.log`。

| 项 | After（peek on） | 对比 Before（无 TCC / 无 peek） |
|---|---|---|
| synthetic **rule** (60) | acc **0.50**，routes rule 60（substring 23 / token_gap 7 / no_rule_match 30），verbatim 1.0 / paraphrase 0.4194 / icon 0.0 —— **与基线逐类一致**；OCR p50 **184.9**（p95 459.1，max 8444 一次 Vision 卡顿）；see→click p50 **192.7** / p95 467.4；capture 4.9 / gate 2.1 | 基线 OCR 300.5 / see→click 415 raw（309–320 sim-corrected）；OCR ~1.6×、rule 路径 ~1.6–2× 提速；另两次干净的 rule-only 跑：直连 326.3、peek 163.9（§5.2） |
| synthetic **qwen** (60) | acc **0.80**（verbatim 17/17、paraphrase 31/31、icon **12/12 abstain**，text_acc 1.0）；routes qwen 60；**cache hit 60/60，cached fraction 96.07%**（450 208 / 468 616 tokens；基线 96.33%）；see→click p50 **14260.6** / p95 26243.9；select p50 13990；**qwen_queue p50 10 839 ms / p95 19 191 / max 28 112 ms** | 准确率/缓存完全一致；基线 p50 1687.8（当时 queue p50 513ms）→ 时延差异 100% 来自共享服务器排队（qwen 路径代码未动） |
| synthetic **cascade** (60) | acc **1.00**（60/60，verbatim/paraphrase/icon 全 1.0）；routes **rule 30 / qwen 18 / vlm 12**（与基线完全一致）；qwen cache hit **18/18**，cached fraction **92.04%**（基线 92.0%）；see→click p50 **1565.9** / p95 9733.9；OCR p50 224.8 / capture 6.7 / gate 2.1；select_ttft(qwen rows) p50 4014.2；qwen_queue p50 3277 ms；分路：rule 30 条 p50 **240.2**、qwen 18 条 p50 4247.9、vlm 12 条 p50 5685.5（Solfan 也受 LAN/负载影响，select 5157 vs 基线 2165） | 准确率 100%、路由拆分、KV 缓存全部与基线一致；rule 路 240ms vs 基线 320ms；qwen/vlm 路被外部 queue 放大 |
| cache ablation | append_only: cold_ttft **571.4**，warm_ttft p50 4040.1（p95 7116）；cached_frac_warm **78.32%**，cached tokens 随 history 增长 288→1888（prompt 301→2188）；stateless: cold 6612.3，warm p50 4356.3，cached_frac **47.37%**，cached 卡在 96–448 | 前缀复用仍然生效（append 78% vs stateless 47%，且 cached 单调增长）；绝对 TTFT 被同一共享队列噪声淹没（单次 297 ms–7.6 s 波动） |

### 5.4 After — `bench --only real`（`SKYDIVE_PEEK=1 SKYDIVE_SIMULATE=1`，19:44:50–19:46:20；**不真点屏幕**）
输出：`results/bench_accel_after_real.log`、`results/telemetry_real_cascade.jsonl`（20 条，`simulated=true, executed=false, exec_detail="SKYDIVE_SIMULATE: click at (…)"`）。

| 项 | After | Before（基线，无 TCC/无 peek） |
|---|---|---|
| windows | TextEdit `sample_note.txt` 673×439 owner 文本编辑，ocr 239.1 ms，SoM 12；Safari `Inbox — Demo App` 1324×940 owner Safari浏览器，ocr 263.7 ms，SoM 17 | TextEdit 673×439 ocr 396；Safari 1324×940 ocr 302；SoM 12 / 18 |
| accuracy / routes | **acc 1.00（20/20）**；rule 6 / qwen 14 / vlm 0；verbatim 5/5、paraphrase 15/15；skipped 0 | acc 0.90（18/20；2 个 vlm 任务抓到 Claude 窗口）；rule 5 / qwen 13 / vlm 2 |
| 分量 p50 | capture **36.5**（p95 45.9）· OCR **223.1**（p95 1152）· gate 0.5 · som 0.1 · select **1431.6**（qwen rows ttft p50 3834.4，queue 争用）· confirm 0.0 · exec **0.0**（simulated；真 CG 点击约 +100 ms） | capture 183.5 · OCR 296.5 · gate 0.6 · select 1089 · exec ~177（失败 osascript） |
| see→click | p50 **2214.8** / p95 13618.7（min 123.6 为 rule 命中样本）；per-route：rule 与 qwen 均 100% | p50 1946.7 / p95 3681.4（raw，含失败 osascript ~177ms） |

- 说明：本次 real 路线准确率从 0.90→1.00 并非改了选择逻辑，而是窗口捕获改走 peek daemon + `frontmost` 修复后不再抓错窗口（且本轮桌面较安静）；时延 p50 比基线高 ~270 ms 全部是 Qwen 共享队列（select_ttft p50 3834 vs 基线 1141）。
- **踩坑记录（已修）**：第一次 `SKYDIVE_PEEK=1 bench --only real` 时 TextEdit 与 Safari 都抓到了 `Claude 2560×1311` 窗口 → 20/20 skipped。原因：peek daemon 的 `info.frontmost/frontmost_pid` 陈旧（停在启动时的 Claude），而 `capture_front_window → native.frontmost_window()` 走了 `native_info()`（peek 路由）。修复：`frontmost()/frontmost_window()` 改直连 `run_native(["info"])`（~110 ms，一次/步）；重跑后正常抓到 `文本编辑/sample_note.txt` 与 `Safari浏览器/Inbox — Demo App`。修复后 `frontmost_window` 仍用 daemon 的 `list_windows`（0.6 ms）。
- 桌面清理：real bench 会 `open -a TextEdit/Safari` 并 activate，结束不会自己关闭；本轮结束后已 `close every document saving no` + quit TextEdit、quit Safari（运行前确认两者都未运行），并 `tell application "Claude" to activate` 还原焦点。

---

## 6. 风险 / 注意 / 没做完的

1. **共享桌面风险**：`bench --only real` 会 `open -a TextEdit/Safari` 并 activate（抢焦点）。本轮用 `SKYDIVE_SIMULATE=1` 防真点，并记录/清理；若其他 agent 同时在操作桌面，real 段的窗口归属可能被抢（基线里的 2 个 Safari miss 就是这个原因）。
2. **默认开关全关**：`ax_first`、`ax_merge`、`SKYDIVE_PEEK` 默认均不启用（行为与基线逐字节一致）；要提速请设 `SKYDIVE_PEEK=1 SKYDIVE_AX_FIRST=1` 或 `--ax-first`。`open_app` 跳过感知是唯一默认行为变化（不改路由与结果，只省 ~0.3–0.6 s OCR）。
3. **peek daemon 的 TCC 状态/字段不同**：daemon 进程自己 `ax_trusted=false`（`skydive info` 的 `native.ax_trusted` 会显示 false），且 `info.frontmost/frontmost_pid` 陈旧（停在启动时的 app）——`Executor` 用直连 helper 探测 capability、`native.frontmost()/frontmost_window()` 已改直连 helper、AX-first 全屏让 `axdump` helper 自己取 frontmost（NSWorkspace，新鲜）。别用 daemon info 的 `ax_trusted`/`frontmost` 做任何决策。
4. **AX 依赖 app 实现**：TextEdit/Calculator/Finder 很好；Electron/Chrome 树巨大（有 max/depth/timeout/budget 截断保护）；AX-first 全屏只覆盖 frontmost app；普通 OCR 仍兜底。
5. **CG helper 单次 ~90–130 ms**：主要花在每进程首次 attach WindowServer（~60 ms）+ Swift spawn（~34 ms）+ 事件间 sleep。若要 <5 ms/次，可下一步加常驻 `skydive-exec` unix-socket daemon（与 perception_daemon 同款），本轮未做。
6. **`cgkey` 命名键表**只覆盖 US/ANSI 键码；`cgtype` 任意 unicode 可用；多行文本按 keycode 36/48 发 Return/Tab。
7. **osascript fallback**：能点/能敲，但 System Events `keystroke` 对 `_` 等需 shift 的字符不可靠（实测 `_`→` a `）；仅作兜底。
8. **Vision 系统级抖动**：`OCR` 单次偶发 1.6–9.3 s（直连与 daemon 都中，与负载相关）；bench p50 不受影响，p95/max 会。
9. **未做**：常驻 exec daemon；AX 直接 `AXPress` 动作（本轮只用 AX 取坐标，仍走 CGEvent 点击）；`live` bench 重跑（会 open/quit 应用+抢焦点，未要求）；`vlm` route 的 AX/VLM 组合；`docs/README` 未更新（仅本报告；README 的权限表仍写 Accessibility/PostEvent=false，已过时）。

---

## 7. 复现

```bash
cd ~/claude-code/scratch/pipeline
swiftc -O native/skydive_cg.swift -o bin/skydive_cg
swiftc -O native/skydive_native.swift -o bin/skydive_native
.venv/bin/python tests/test_smoke.py
./bin/skydive info                                 # executor.backend == "cg", ax_trusted/post_event true
./bin/skydive ax --pid $(pgrep -x TextEdit)        # AX -> SoM items
./bin/skydive demo "Click the 文件 menu" --source full --mode rule --ax-first --dry-run
SKYDIVE_PEEK=1 ./bin/skydive bench --only synthetic --modes rule     # ~21 s, p50 ~164 ms
./bin/skydive bench --only synthetic --modes rule                    # ~37 s, p50 ~326 ms
SKYDIVE_SIMULATE=1 ./bin/skydive bench --only real                   # 不真点
# 回退：cp xxx.bak_tcc xxx，并重新编译 bin/skydive_native
```