# ScreenCaptureKit 常驻流原型 `sck-stream` — REPORT（2026-12-20 19:14–19:22 CST）

> 目标：用 `SCStream` 常驻流替代 `screencapture` CLI（~0.2–0.27 s/次）与单次 CG 抓屏（~20 ms），把 capture 压到 <10–30 ms/帧，为「连续视频 + 变化区增量 OCR」铺路。
> 本机：Mac Studio M1 Max 32 GB，macOS 27.3（26C62），主屏 2560×1440 @75 Hz @1x（displayID 2），Screen Recording 已授权。
> 时段条件：19:20:02–19:21:02，loadavg ≈ 7.7–8.3（其它 agent 同时在用机器，`bfs` 273% CPU）；所有对比都在同一时段交替采样。
> 未触碰/未重启 `skydive-peek` daemon（pid 69786 保持运行，只通过 client.py 发 RPC）；所有产物仅在 `~/claude-code/scratch/sck_stream/`；无后台常驻进程。

---

## 0. TL;DR

| 路径（同机同时段） | p50 | p95 | max | 说明 |
|---|---:|---:|---:|---|
| `screencapture -x -t png` → 文件（n=12） | **173.7 ms** | 372.3 | 527.4 | 旧 CLI 路径（另加 PIL 读 ~10–34 ms） |
| `screencapture -x -t jpg` → 文件（n=12） | 132.9 ms | 168.4 | 195.0 | |
| daemon `shot` jpg RPC wall（n=8） | 43.4 ms | 69.3 | 73.5 | capture 19.6 + jpg save 21.2 |
| daemon `ocr` RPC full/maxdim=1280（n=8） | 287.0 ms | 375.5 | 378.4 | capture 18.6 + downscale 27.6 + Vision 236.8 |
| **SCK 流 raw 2560×1440 30fps：收帧→锁+整帧拷贝** | **1.13 ms** | **2.51** | 5.66 | lock 0.13 ms + memcpy 14.7 MB 0.97 ms |
| **SCK 流 delta 门控 2560×1440 30fps：收帧→缩略图+dHash+diff** | **0.84 ms** | **1.95** | 4.73 | 不拷贝整帧；同帧比较/阈值 = pipeline FrameGate |
| **SCK 流 raw 1280×720 30fps（SCK 侧降采样）** | **0.36 ms** | **0.77** | 90.6* | 3.7 MB 拷贝（*首个 complete 帧一次锁等待） |
| **SCK 流 delta 1280×720 30fps** | **0.26 ms** | **0.59** | 1.31 | 0.8% 单核 |
| SCK 实测速率：30fps 请求（4 个 10 s run） | **25.8–29.1 fps** | — | — | 到达间隔 p50 34.0 ms / p95 36.5–56.0 ms；负载高时略掉帧 |
| SCK 实测速率：原生刷新（`--fps 0`，5 s） | **67.5–67.9 fps** | — | — | 间隔 p50 13.5 ms；屏 75 Hz |

- **每帧服务延迟 0.26–1.13 ms（p50）/ 0.59–2.51 ms（p95），比目标 <10–30 ms 小 1 个数量级**；相对 `screencapture` 173.7 ms 约 **150×**（相对 daemon CG 抓屏 19.6 ms 省 ~18 ms，同时可省 jpg 落盘 21 ms + PIL 读 ~10 ms + downscale 28 ms（若 1280×720 流））。
- **无变化时 SCK 仍按节奏回调**：帧 `status` 为 `idle`（**无图像 buffer**，回调本身 ~0 成本）；有变化时 `.complete` 带图像。但 **`.complete` ≠ 像素有变化**（delta_full 10 s：280 个 complete 帧，dHash hamming/ratio 全 0）→ 仍需 dHash/像素门（Swift 0.3–0.8 ms 可做）。
- `--mode delta` 证明「变化帧才 OCR」：静态 10 s **279/279 帧 unchanged 跳过**（0 次 OCR）；有变化 10 s 120 帧里 **6 帧放行（changed_hash 5 / changed_pixels 1）、114 跳过**；7 项确定性 selftest 全过；并能给出 16×9 脏 tile 的 bbox（如 400×200 框 → 10 tiles，bbox `[160,160,800,640]`）。
- 像素有效性：SCK 保存帧 vs 紧接着的 `screencapture` PNG：同尺寸 2560×1440，**98.5% 像素完全相同**，mean abs diff 0.05–0.11/255。
- 资源：单进程 CPU **0.8–4.2% 单核**；phys footprint 5–20 MB（maxrss 18–70 MB）。
- 结论：**可行，建议接入 perception_daemon 做常驻帧缓存**（详见 §5/§6）。

---

## 1. 产出 / 文件位置

```
~/claude-code/scratch/sck_stream/
├── src/sck_stream.swift          # 原型（1036 行，单文件，swiftc -O）
├── bin/sck-stream                # 336 KB 单二进制（swiftc -O src/sck_stream.swift -o bin/sck-stream）
├── bench.py                      # 同机交替基准：screencapture / daemon shot+ocr / 6 个 SCK run
├── validate_frame.py             # SCK 帧 vs screencapture 像素校验（PIL）+ daemon ocr_file 对照
├── out/
│   ├── bench_results.json        # 全部原始数据（baseline_blocks + sck_runs + sck_summary + image_check）
│   ├── bench.log                 # 可读日志
│   ├── sck_raw_full_30fps.json   # 6 个 sck run 的完整 JSON 结果
│   ├── sck_delta_full_30fps.json
│   ├── sck_raw_half_30fps.json
│   ├── sck_delta_half_30fps.json
│   ├── sck_raw_half_native.json
│   ├── sck_raw_full_native.json
│   ├── selftest.json             # delta 门控确定性自测（7/7）
│   ├── image_validation.json     # 像素校验（validate_frame.py）
│   ├── sck_validate.json
│   ├── frame_sck.png             # SCK 流保存的首帧（2560×1440 PNG）
│   ├── frame_sck_validate.png
└── REPORT.md
```

CLI：

```
sck-stream [--mode raw|delta] [--seconds 10] [--fps 30] [--queue 3]
           [--width W --height H] [--cursor] [--save PATH] [--out PATH] [--label NAME] [--display ID]
sck-stream --selftest [--out PATH]
```

- `--fps 0` → `minimumFrameInterval = kCMTimeZero`（跟显示器原生刷新，本机测得 ~68 fps）。
- 默认：`SCContentFilter(display: 主屏, excludingWindows: [])`；`SCStreamConfiguration`：`width/height = d.width×filter.pointPixelScale`（本机 2560×1440）、`minimumFrameInterval = 1/30 s`、`pixelFormat = kCVPixelFormatType_32BGRA`、`queueDepth = 3`、`showsCursor = false`、`capturesAudio = false`、`scalesToFit = false`、`shouldBeOpaque = true`、`captureResolution = .best`。
- `SCStreamOutput.stream(_:didOutputSampleBuffer:of:)` 在专用串行队列 `sck_stream.sample`（userInteractive）收帧；约 10 s 后 `stopCapture()` 并自动退出。

### 1.1 每帧测了什么

| 字段 | 定义 |
|---|---|
| `tRelNs` | 进入 `didOutputSampleBuffer` 第一行的时间（相对 `startCapture()` 前） |
| `status` | 附件 `SCStreamFrameInfo.status` → complete(0) / idle(1) / blank(2) / suspended(3) / started(4) / stopped(5) |
| `lockMs` | 回调入口 → `CVPixelBufferLockBaseAddress(.readOnly)` 成功 |
| `computeMs` | lock 之后 → 像素处理完成（raw：整帧 memcpy 进自留 buffer；delta：96×54 灰度缩略图 + 17×16 dHash + 像素差/瓦片） |
| `usableMs` | 回调入口 → 像素可用（= lockMs + computeMs） |
| 到达间隔 | 相邻回调 `tRelNs` 差（all），以及相邻带图帧（fresh = complete/started）差 |
| `freshness` | 每 10 ms 一个查询点：最新 fresh 帧的年龄；到下一 fresh 帧的等待 |
| 附件 | `dirtyRects`（rect 数、面积%、映射到 16×9 瓦片数）、`displayTime`（mach ticks → 与回调时刻的差） |
| 资源 | getrusage（user/sys/maxrss）+ `task_info(TASK_VM_INFO).phys_footprint` |

delta 门控阈值与 `pipeline/src/skydive_pipeline/config.py` 默认值一致：`diff_pixel_level=12`、`diff_change_ratio=0.004`、`diff_hash_hamming=3`：
`passed = hamming > 3 OR changed_ratio >= 0.004`，reason = `changed_hash` / `changed_pixels` / `unchanged` / `first`。
缩略图：96×54 灰度（每格 4×4 点采样平均，luma=(77R+150G+29B+128)>>8）；dHash：17×16 灰度相邻列比较 → 256 bit（4×UInt64 popcount）。
瓦片：16×9 = 144 块（每块 160×160 px，= 6×6 缩略格），块内 ≥2/36 格 |Δluma|>12 记为脏；给出脏块数与包围盒（px）。

---

## 2. 实测：SCK 常驻流（6 个 run）

> 全部在 19:20:02–19:21:02 同一分钟段内连续跑；机器 loadavg ≈ 8（其它 agent 在跑）。displayID 2，2560×1440 @75Hz @1x。`queueDepth=3`，`showsCursor=false`。

| run | mode | 流尺寸 | 时长 | 帧数（complete/idle） | fps_all | 到达间隔 p50/p95/max (ms) | rx→lock p50/p95 | rx→usable p50/p95/max (ms) | 处理 p50/p95 | CPU%单核 | phys/ maxrss (MB) |
|---|---|---|---:|---|---:|---|---|---|---|---:|---|
| raw_full_30fps | raw | 2560×1440 | 10 s | 284 (199/85) | 28.35 | 34.14 / 40.11 / 46.91 | 0.13 / 0.49 | **1.13 / 2.51 / 5.66** | 拷贝 0.97 / 2.21 | 4.2% | 19.6 / 69.7 |
| delta_full_30fps | delta | 2560×1440 | 10 s | 294 (280/14) | 29.13 | 34.03 / 36.51 / 57.88 | 0.13 / 0.32 | **0.84 / 1.95 / 4.73** | 0.69 / 1.70 | 3.5% | 5.4 / 23.3 |
| raw_half_30fps | raw | 1280×720 | 10 s | 260 (234/26) | 25.76 | 34.03 / 55.95 / 196.94 | 0.13 / 0.45 | **0.36 / 0.77 / 90.61*** | 拷贝 0.15 / 0.44 | 1.6% | 9.0 / 25.5 |
| delta_half_30fps | delta | 1280×720 | 10 s | 287 (121/166) | 28.56 | 33.98 / 42.02 / 58.62 | 0.09 / 0.43 | **0.26 / 0.59 / 1.31** | 0.15 / 0.20 | 0.8% | 5.3 / 18.6 |
| raw_half_native | raw | 1280×720 | 5 s | 342 (244/98) | 67.88 | 13.50 / 23.29 / 37.55 | 0.16 / 0.39 | 0.28 / 0.54 / 2.89 | 0.11 / 0.15 | 2.1% | 9.0 / 22.4 |
| raw_full_native | raw | 2560×1440 | 5 s | 344 (246/98) | 67.54 | 13.47 / 23.35 / 27.23 | 0.06 / 0.26 | 0.51 / 0.68 / 3.17 | 0.40 / 0.50 | 3.3% | 19.4 / 53.9 |

\* raw_half_30fps 的首个 complete 帧 `usable=90.6 ms`（一次 `CVPixelBufferLockBaseAddress` 等锁：当时 `startCapture` 也花了 491 ms，该 run 高负载）；其余 233 帧 p50 0.36 ms。除首帧外该 run 的 max usable < 5 ms。
（CPU% = (utime+stime)/wall×100，即单核百分比。phys = `phys_footprint`，maxrss 为含 copy buffer 峰值。）

**启动/停止开销（一次性）**：`SCShareableContent` 38–64 ms；`startCapture()` 返回 56–492 ms（负载相关）；首帧到达 64–395 ms；`stopCapture()` 6.4–13.5 ms。

**每帧到达间隔（30fps 请求）**：p50 34.0 ms（目标 33.3 ms + 调度抖动），p95 36.5–40.1 ms（load 高时 56 ms），偶见 197 ms 缺口。实际 fps 25.8–29.1（4 个 run）→ 高负载机器上不要假设恒 30 fps。
**原生刷新（`--fps 0`）**：67.5–67.9 fps，间隔 p50 13.5 ms / p95 23.3 ms；比 75 Hz 低一些（估计受 SCK 调度/负载限制）。

### 2.1 缓存帧新鲜度（查询时刻"最新帧有多旧"）

| run | age p50 | age p95 | age >33ms 占比 | 等下一 fresh 帧 p50/p95 |
|---|---:|---:|---:|---|
| raw_full_30fps | 24.95 ms | 313.4 ms | 34.3% | 25.1 / 315.7 ms |
| delta_full_30fps | 18.04 ms | 35.9 ms | 8.8% | 17.8 / 35.8 ms |
| raw_half_30fps | 20.86 ms | 207.3 ms | 20.7% | 21.0 / 211.9 ms |
| delta_half_30fps | 64.68 ms | 406.2 ms | 60.5% | 61.9 / 400.5 ms |
| raw_half_native | 10.14 ms | 33.96 ms | 5.7% | 10.0 / 34.0 ms |
| raw_full_native | 10.16 ms | 33.60 ms | 5.6% | 10.2 / 33.2 ms |

注：age 大 = 屏幕有一段时间**没变化**（idle 不推图，"最新 complete 帧"仍是当前屏幕，内容未过期）。屏幕活跃变化时 p50 只有 10–25 ms（30 fps）/ 10 ms（68 fps）。

---

## 3. 帧状态 / 无变化行为（关键发现）

1. **无变化时 SCK 仍推回调，但推的是 `idle` 状态、且没有图像 buffer**：`idle_with_image = 0`、`idle_without_image = 全部 idle 帧`（6 个 run 一致）。`idle` 回调以同样的 ~30 Hz 节奏到达（例：delta_half 第 3–7 s 每秒 total 29 帧、其中 idle 21–25 帧），但 `CMSampleBufferGetImageBuffer` 返回 nil，几乎零成本。
2. **`.complete` 不等于"像素变了"**：`delta_full_30fps` 10 s 里 280 个 complete 帧全部带图，但 dHash hamming p50/p95 = 0/0、changed_ratio = 0/0 → 像素级完全一致（0/279 通过门）。因此**不能只用 frame status 做「变化才 OCR」**，必须配像素门（我们实测 0.26–0.84 ms/帧可做）。
3. **`dirtyRects` 附件可用但偏吵**：complete 帧几乎都带（delta_full 279/280、raw_full 198/199、其余 run 同样 ≥99%），以 `NSArray<NSDictionary{X,Y,Width,Height}>`（不是 NSValue/CGRect）给出；delta_full（像素无变化）里 rect 数 p50 4 / p95 8，映射 16×9 瓦片 p50 1 / p95 19，面积 p50 0.03%（= 很小区域被 WindowServer 重绘，如光标闪烁/小图标）。活跃变化时段（raw_full）rect p50 3 / p95 12、瓦片 p50 15 / p95 81、面积 p50 3.0%。→ **只适合当"可能有变化"的廉价提示，触发 OCR 前仍需像素门去噪**；它也能直接给变化区域（省一次全屏 diff），代价是误报多。
4. **`displayTime` 附件**：macOS 27.3 给的是 `NSNumber`（mach absolute ticks，非 CMTime）。与回调时刻差：p50 −5.2 ms（137/284 帧为负 → 略超前）到 +7.0 ms，范围约 −10…+22 ms → 它是"呈现时刻"不是端到端延迟，**不建议当延迟指标**。
5. 状态混合比例随屏幕活动波动很大（idle 占比 5%–58%）：delta_full 14/294，delta_half 166/287。同一段静态屏幕，complete 也可持续出现（见第 2 点）。

---

## 4. delta 门控（`--mode delta` + `--selftest`）

| run | 评估帧（首帧后） | passed | skipped | reasons | hamming p50/p95 | ratio p50/p95 | tiles_diff p50/p95 | 门控耗时 rx→usable p50/p95 |
|---|---:|---:|---:|---|---|---|---|---|
| delta_full_30fps（屏幕基本静止） | 279 | 0 | 279 | unchanged 279 | 0 / 0 | 0 / 0 | 0 / 0 | 0.84 / 1.95 ms |
| delta_half_30fps（有零星变化） | 120 | **6** | 114 | unchanged 114, changed_hash 5, changed_pixels 1 | 0 / 2 (max 11) | 0 / 0.003 (max 0.018) | 0 / 4 (max 8) | 0.26 / 0.59 ms |

**确定性 selftest（`--selftest` → out/selftest.json，7/7 ok，同一 `computeDelta()` 代码路径，2560×1440 合成 BGRA，耗时 44 ms）**：

| case | 结果 |
|---|---|
| first_frame | passed, reason=first |
| identical_frame_skipped | unchanged, hamming 0, ratio 0, tiles 0 |
| tiny_10x10_change_skipped | unchanged（噪声抑制） |
| box_400x200_passed_with_bbox | passed（changed_hash，hamming 5），ratio 0.025，**tiles 10，bbox `[160,160,800,640]`**（真值 300,300–700,500 落在框内） |
| uniform_+20_passed_via_pixels | passed（changed_pixels；hamming 0，ratio 1.0，tiles 144） |
| invert_passed_via_hash | passed（changed_hash，hamming 254） |
| right_half_changed_tiles>=72 | passed，**tiles 72**，bbox `[1280,0,2560,1440]` |

→「变化帧才 OCR + 只 OCR 变化区（tile bbox → region）」在算法层面已验证；实际屏幕上静态段 0 误报、有变化段按门放行。

---

## 5. 同机同时段基线（交替采样，4 个 block，见 `out/bench_results.json → baseline_blocks`）

| 路径 | n | min | p50 | p95 | max | 均值 | 备注 |
|---|---:|---:|---:|---:|---:|---:|---|
| `screencapture -x -t png` → 文件 | 12 | 145.6 | **173.7** | 372.3 | 527.4 | 210.8 | 旧 CLI（pipeline 原路径还要 +PIL 读 10–34 ms） |
| `screencapture -x -t jpg` → 文件 | 12 | 118.8 | **132.9** | 168.4 | 195.0 | 137.1 | |
| daemon `shot` jpg RPC wall | 8 | 36.2 | **43.4** | 69.3 | 73.5 | 48.8 | capture p50 19.6 / save jpg p50 21.2 |
| daemon `shot` png RPC wall | 5 | 64.9 | **70.0** | 75.5 | 76.6 | 69.5 | capture ~19 / save png ~49 |
| daemon `ocr` RPC（full，maxdim 1280）wall | 8 | 233.0 | **287.0** | 375.5 | 378.4 | 296.0 | capture 18.6 / downscale 27.6 / OCR 236.8；本时段无 Vision 卡顿（均 <320 ms） |

**像素有效性（`validate_frame.py` → out/image_validation.json）**：`screencapture ref1 → sck-stream --mode raw --seconds 1 --save frame → screencapture ref2`：

| 对比 | 尺寸 | mean abs diff (RGB) | 完全相同像素 | \|diff\|>8 像素 | \|diff\|>32 像素 |
|---|---|---:|---:|---:|---:|
| SCK 帧 vs ref1（之前） | 2560×1440 = 同 | 0.047 / 0.047 / 0.048 | 98.53% | 0.031% | 0.024% |
| SCK 帧 vs ref2（之后） | 2560×1440 = 同 | 0.114 / 0.114 / 0.115 | 98.45% | 0.116% | 0.091% |

（差异来自两次截图间隔 ~0.2–1.5 s 内屏幕的实时变化 + 轻微色彩转换。）daemon `ocr_file` 对两图都能正常 OCR（36 vs 40 items，差异因实时屏幕内容在两图时刻不同，非像素质量）。
文件大小：SCK 帧 PNG 618 KB vs screencapture PNG 704 KB（同量级）。

**推算：接入后单步能省多少**（由上面实测相加/相减，标注「推算」）：
- 现状 `StreamingSession.step()` 若走 daemon（REPORT 旧数字 409 ms，本时段同构：shot jpg 43.4 + PIL ~10 + ocr RPC 287 ≈ 340 ms）：capture 段 53 ms → SCK 缓存取帧 **~0–2 ms**（省 ~50 ms）；若 daemon 直接用流帧做 OCR（1280×720 流）则 ocr RPC ≈ 4 ms IPC + 237 ms OCR ≈ **241 ms**（省 19 + 28 = ~46 ms，另免 jpg 编解码 ~30 ms）。→ 单步 capture+OCR **340 → ~240–290 ms（推算）**。
- 旧 CLI 路径（screencapture png 174 + PIL 34 + OCR）→ 第一步就省 ~200 ms。
- 连续轮询 / 等待状态变化场景（change-gate）：每帧只做 delta 检查 **0.26–0.84 ms**，屏幕没变时 **0 次 OCR**（静态 10 s：279 跳 0 过）；变化时每变化事件 1 次 OCR。相比每步 ~300 ms 的轮询是数量级差别。

---

## 6. 可行性结论

1. **延迟目标达成**：SCK 常驻流单帧「收到 CMSampleBuffer → 可用像素（锁/拷贝或 delta 门）」p50 **0.26–1.13 ms**、p95 **0.59–2.51 ms**，远低于 <10–30 ms 目标；比 `screencapture`（173.7 ms）快 ~150×，比 daemon 现有 CG 抓屏（19.6 ms）再省 ~18 ms 且无需落盘/解码。
2. **持续流可用**：30 fps 请求在 loadavg≈8 的忙碌机上实测 25.8–29.1 fps（间隔 p50 34.0 ms）；原生刷新 ~68 fps（间隔 p50 13.5 ms）。帧率会随系统负载抖动（偶发 197 ms 缺口），设计上不能假设硬 33 ms。
3. **「变化才 OCR」可行**：dHash+像素门 0.26–0.84 ms/帧即可；`.complete` 状态不可信（可像素无变化），`dirtyRects` 偏吵（p50 1–15 tiles 但大量是重绘噪声）；像素门 + 16×9 tile bbox 足够做「只 OCR 变化区」的裁剪输入。
4. **成本可接受**：0.8–4.2% 单核 CPU、5–20 MB footprint（maxrss 18–70 MB，含 14.7 MB 拷贝 buffer 与 SCK 3 帧队列）。24/7 常驻建议用 **1280×720 流 + delta 模式**（0.8% 单核、5 MB）——恰好是 pipeline OCR 用的 maxdim 1280，还省掉每次 27.6 ms 的 CGContext 降采样。
5. 建议接入点：**perception_daemon（skydive-peek）内做常驻帧缓存 + delta 事件**（见 §7）；pipeline 的 `frames.py` 只需走 daemon 新命令/新字段，原 `screencapture` 和 CG 路径全部保留作回退。

---

## 7. 接入建议（怎么接到 perception_daemon / pipeline frames.py）

### 7.1 perception_daemon（`perception_daemon/src/skydive_peek.swift`）

新增一个 `SCStreamCache`（类似本次原型逻辑，可整段搬 `src/sck_stream.swift` 的回调 + `computeDelta`）：

1. **启动**（warm-up 阶段，`scWarm()` 之后）：`SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)` → 取 `CGMainDisplayID()` 对应 `SCDisplay` → `SCContentFilter(display:, excludingWindows: [])` → `SCStreamConfiguration`：`width=1280,height=720`（或全像素 `d.width×filter.pointPixelScale`，env 可切）、`minimumFrameInterval=CMTime(value:1,timescale:30)`、`pixelFormat=kCVPixelFormatType_32BGRA`、`queueDepth=3`、`showsCursor=false`、`capturesAudio=false`、`captureResolution=.best`（macOS 14+）→ `SCStream(filter:configuration:delegate:)` + `addStreamOutput(self, type: .screen, sampleHandlerQueue: streamQueue)` + `try await stream.startCapture()`。一次性 0.15–0.9 s（本次实测；负载相关），失败则保持现有 CG 路径。
2. **回调**（专用队列，不碰现有 `workLock`）：
   - 解析附件：`CMSampleBufferGetSampleAttachmentsArray(..., false) as? [[SCStreamFrameInfo: Any]]`；`status = (a[.status] as? NSNumber)?.intValue`；
   - **`.complete`(0)/`.started`(4) 才有 `CMSampleBufferGetImageBuffer`**；`.idle`(1) 返回 nil（跳过，零成本）；`.blank/.suspended/.stopped` 标记流不可用；
   - `CVPixelBufferLockBaseAddress(pb, .readOnly)` →（A）拷贝整帧到常驻 buffer（或保留 CVImageBuffer + 记录尺寸/stride）并算 `computeDelta()`（dHash + 96×54 + 16×9 tiles）；→ unlock；
   - 短锁更新缓存：`{buffer, gen += 1, tFrame, changed(Bool), reason, tiles, bboxPx, w, h, stride}`；同时累计 stats（frames/complete/idle/passed/skipped）。
   - 注意附件实际格式（macOS 27.3 实测）：`dirtyRects` 是 `NSArray<NSDictionary{X,Y,Width,Height}>`；`displayTime` 是 `NSNumber`（mach ticks）。
3. **命令**：
   - 现有 `shot`/`ocr`/`ocr_file`/`info` 保持签名；`shot`/`ocr` 加 `"from_stream": true`（或 env `SKYDIVE_STREAM=1` 默认开）：`capture_ms ≈ 0`，直接从缓存帧出发（1280×720 流连 downscale 也省，`downscale_ms=0`）→ `ocr` 预期 ~240 ms（OCR 236.8 + IPC），`shot` jpg ≈ 21 ms（只剩 save）。
   - 新增 `stream` 命令：`{running, gen, frames, complete, idle, passed, skipped, age_ms, last_change_age_ms, last_bbox_px, reason, error}`；新增 `wait_change {since_gen, timeout_ms}`（长轮询，gen 前进即返回 `{changed:true, frame/bbox}`；超时 `{changed:false}`）——给轮询循环用，屏幕不变时整个等待只耗 Δ 门控 0.3–0.8 ms/帧、0 次 OCR。
   - `ocr` 支持增量区域：delta `passed` 时用 tile bbox（加 ~16 px padding）作为 `region` 只 OCR 变化区；bbox 面积 > ~25–40% 屏或首帧/门 reason=changed_hash 大幅变化时全屏 OCR。tile 160×160 px 较粗，可把网格改成 32×18 或 8×8 缩略格。
4. **回退/健壮性**：流未启动/出错（`stream(_:didStopWithError:)`）/权限缺失/尺寸变化 → 自动回退现有 `CGWindowListCreateImage` dlsym → `SCScreenshotManager`；`capture_window_by_id`（窗口级）继续走原路径（SCK 窗口过滤 `SCContentFilter(desktopIndependentWindow:)` 可后续再加）。
5. 若不想一直 30 fps：空闲时下调 `minimumFrameInterval`（或 `updateConfiguration`）可再省 CPU；本次未测。

### 7.2 pipeline（`pipeline/src/skydive_pipeline/frames.py`）

- `capture_full()` / `StreamingSession.step()`：`SKYDIVE_PEEK=1` 时 `native.capture_shot()` 已走 daemon `shot`——daemon 侧改为流缓存后，**frames.py 可零改动受益**（`capture_ms` 从 ~43 ms 掉到 ~1–21 ms）；若要彻底去掉「jpg 落盘 + PIL 读」（~10 ms），可加 `native.capture_stream()` 或让 `step` 调 daemon `ocr` 的 `from_stream`，省掉 Frame 文件环节。
- `FrameGate`（Python，2.2–2.5 ms + PIL decode）：保留作兜底；启用流时改用 daemon 回调里的 delta 结果：`wait_change(since_gen, timeout_ms)` 返回 changed/unchanged 及 `bbox_px` → unchanged 直接跳过（不抓帧、不 PIL、不 OCR），changed 则用 `bbox_px` 作 `ocr` 的 `region`（增量 OCR）。
- `SKYDIVE_STREAM=1`（默认 0）开关 + 任何异常回退现有 CG/`screencapture` 路径（与现有 `SKYDIVE_PEEK` 同风格）；原 `tests/test_smoke.py` 默认不设 env 不受影响。

---

## 8. 风险 / 坑

| 风险 | 实测/说明 | 缓解 |
|---|---|---|
| 内存 | SCK 内部 queueDepth=3 × 2560×1440×4 ≈ 44 MB IOSurface（WindowServer+本进程）+ 自留整帧副本 14.7 MB；实测 phys 19.6 MB / maxrss 69.7 MB（raw full），delta 5.4 / 23.3 MB，1280×720 9.0 / 25.5 MB | 用 1280×720 流（3.7 MB/帧）或 delta 模式（不拷贝整帧，phys 5 MB）；queueDepth 2–3 |
| 权限 / TCC | 与现有抓屏同一个 Screen Recording 授权（本次从宿主 shell 启动直接成功，无新弹窗）。从 SSH / launchd 等非 Aqua 会话起 daemon 可能只拿到壁纸或失败；授权变更后旧进程需重启 | 流失败自动回退 CG/SCScreenshotManager；daemon 仍由登录会话拉起 |
| 多显示器 | 本原型只开主屏（displayID 2）；多屏需每屏一个 SCStream（或分别配置），坐标加 `SCDisplay.frame` 原点到全局逻辑坐标；本机仅 1 屏未实测多屏 | 只对主屏开流；其它屏按需用 CG 路径/多流 |
| Retina / 缩放 | `SCDisplay.width/height` 是点，像素需 ×`filter.pointPixelScale`（本机 1.0，未在 2× 屏验证）；dirtyRects 单位按表面像素处理（1× 下等价） | 用 `pointPixelScale` 算 cfg 宽高；像素门在流自身像素空间做，OCR region 换算回逻辑点时用 `logical_w/frame_w` |
| 帧率抖动 / 负载 | loadavg≈8 时 30 fps 请求 → 25.8–29.1 fps，间隔 p95 最高 56 ms，偶发 197 ms 缺口；原生 75 Hz → ~68 fps | 不假设硬 33 ms；用 `wait_change` 事件驱动；必要时降到 15 fps |
| 状态语义 | `.complete` ≠ 像素有变化；`.idle` 帧无图像 buffer；`dirtyRects` 大量重绘噪声；状态比例随桌面活动变化（idle 5–58%） | 必须像素门（dHash+ratio）；处理 buffer 前判 status/`CMSampleBufferGetImageBuffer`；dirtyRects 只当提示 |
| 屏幕休眠/锁屏/切分辨率 | `blank`/`suspended` 状态（本次未出现）；分辨率变化/显示器断开可能使流停止 | `SCStreamDelegate.stream(_:didStopWithError:)` + 重建流；blank 时回退 CG |
| cursor / HUD | `showsCursor=false`：鼠标移动不会产生变化帧（本次观察到的持续重绘来自其它小动画/光标闪烁类元素）；需光标入帧设 `--cursor`，但会让每次鼠标移动都触发变化 | 保持 false（与 pipeline 模拟点击一致）；HUD 可 `excludingWindows` |
| CPU / 电量 | 单核 0.8%（1280×720 delta）–4.2%（2560×1440 raw）；WindowServer/GPU 合成开销未单独测；30 fps 全屏 24/7 会一直唤醒显示管线 + 菜单栏显示录制指示 | 默认可考虑 15–30 fps 或空闲降频；需要零延迟时才 30–68 fps |
| 其他 | `capture_window_by_id` 窗口抓取不在本原型内（仍走 CG/SC）；多客户端并发开流未测；`displayTime` 附件不是延迟指标（±10 ms 于回调时刻） | 窗口级保持原路径；延迟用我们定义的 rx→usable 口径 |

---

## 9. 复现

```bash
cd ~/claude-code/scratch/sck_stream
swiftc -O src/sck_stream.swift -o bin/sck-stream          # 编译（~16 s）
./bin/sck-stream --selftest --out out/selftest.json       # delta 门控确定性自测 7/7
./bin/sck-stream --mode raw   --seconds 10 --fps 30 --label raw_full_30fps --out out/sck_raw_full_30fps.json > /dev/null
./bin/sck-stream --mode delta --seconds 10 --fps 30 --out out/sck_delta_full_30fps.json > /dev/null
./bin/sck-stream --mode raw --seconds 10 --fps 30 --width 1280 --height 720 --out out/sck_raw_half_30fps.json > /dev/null
./bin/sck-stream --mode raw --seconds 5 --fps 0 --out out/sck_raw_full_native.json > /dev/null
python3 bench.py                                          # 全套基准（~60 s，写 out/bench_results.json / bench.log）
~/claude-code/scratch/pipeline/.venv/bin/python validate_frame.py   # 像素校验（PIL）
```

关键数据来源：`out/bench_results.json`（`baseline_blocks` / `baseline_summary` / `sck_runs` / `sck_summary` / `image_check`）、`out/selftest.json`、`out/image_validation.json`、`out/bench.log`。