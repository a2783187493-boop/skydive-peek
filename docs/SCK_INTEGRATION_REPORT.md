# `skydive-peek` × ScreenCaptureKit 常驻流接入报告（2026-12-20 19:49–20:00 CST）

> 目标：把 `sck_stream` 原型（SCStream 常驻帧缓存 + delta 门）接入常驻 `perception_daemon`（`skydive-peek` v1.0.0 → v1.1.0），保持 NDJSON 协议向后兼容、任何异常自动回退到原 CG / SCScreenshotManager 路径；并做可选 pipeline `from_stream` 接入。
> 本机 Mac Studio M1 Max 32GB，macOS 27.3，主屏 2560×1440 @1x（displayID 2）。未碰 5090/GPU/其它机器；未打印密钥。
> 备份：`src/skydive_peek.swift.bak_sck`、`bin/skydive-peek.bak_sck`（daemon）；`pipeline/src/skydive_pipeline/native.py.bak_sck`（pipeline）。
> **daemon 已安全重启**：旧 pid 69786 → 新 **pid 68940**，参数完全相同（`bin/skydive-peek serve --sock /tmp/skydive_peek.sock --log /tmp/skydive_peek.log`，见 `out/old_daemon_cmd.txt`），`ping` OK、`stream.running=true`。

---

## 0. TL;DR

| 路径（同机、live daemon pid 68940，19:56–19:57） | 旧/普通路径 | SCK 流路径 | 变化 |
|---|---:|---:|---|
| `shot` jpg（wall p50，n=8 交替） | 35.4 ms（cap 17.1 + save 18.0） | **4.3 ms**（cap 0.1 + save 3.8） | **−31 ms / 8.2×**；2560×1440 495 KB → 1280×720 157 KB |
| `shot` png（wall p50，n=4 交替） | 66.8 ms | **32.3 ms** | −34.5 ms / 2.1× |
| `shot` from_stream + `region`（640×360 逻辑） | — | **1.0 ms** | 320×180 px |
| `ocr` 全屏（wall p50，n=8 交替，含偶发 Vision 卡顿） | 263.9 ms（cap 18.1 + down 23.1 + ocr 222.6） | **244.9 ms**（cap 0.1 + down 0.0 + ocr 243.5） | −19 ms；capture+downscale 41 ms 省掉，OCR 因图更清晰略慢 +20 ms；**items 54 → 68**（小字召回更多） |
| `ocr` from_stream + `region` [0,0,1280,720]（640×360） | — | **156.3 ms**（ocr 155.7） | 11 items |
| `wait_change` 静态全屏（timeout 1000） | — | ended **1012.8 ms**, `changed=false, timed_out=true` | gen 不变，0 次误报 |
| `wait_change` 打开 Calculator | — | **changed=true**，gen 0→1，`bbox_px [160,640,1120,720]` → `bbox_logical [320,1280,2240,1440]`，`region [320,1280,1920,160]`，tiles 12，reason `changed_hash`（hamming 5） | 调用后 709 ms 返回（600 ms 后才 open） |
| `wait_change` 关闭 Calculator | — | **changed=true**，gen 10→11，`bbox_logical [0,0,1600,960]`，tiles 8，`region [0,0,1600,960]` | 500 ms 后 quit，690.7 ms 返回 |
| 回退：`stream stop` 后 `from_stream` shot/ocr | — | 自动 CG 抓屏：`source_used="cg"`, `from_stream_used=false`, `stream_fallback="not_running"`；shot 40.5 ms / 2560×1440；ocr 554.3 ms（56 items） | 回退可靠 |
| 回退：`stream stop` 后 `wait_change` | — | `{ok:false, changed:false, error:"stream_unavailable"}`，0 ms 返回 | 调用方可回退 |
| daemon 空闲开销 | 旧：0% / 73–77 MB | **~1.9–2.6% 单核**（`top` 1.9–2.0%）、RSS ~62–76 MB（bench 峰值 123 MB） | 30 fps 1280×720 常驻流 + 整帧拷贝 + delta 门 |
| pipeline **offline 回归** | 6/6 smoke 通过 | — | — |
| pipeline `SKYDIVE_PEEK=1` step（rule/dry_run，n=6）| capture p50 45.4 ms，see→click 338.6 ms，elements 42–43 | `+SKYDIVE_PEEK_FROM_STREAM=1`：capture **10.0 ms**，see→click 326.6 ms，elements 47–51 | capture −35 ms；净 see→click −12 ms（OCR 图更清晰 +20 ms） |
| pipeline `--ax-first` pick（rule/dry_run，n=4）| capture p50 47.4 ms，非卡顿 see→click 400–555 ms | capture **4.2 ms**，非卡顿 see→click 331–389 ms | AX 无命中 → 走 OCR fallback（路径验证） |

---

## 1. 改动文件

| 文件 | 说明 |
|---|---|
| `perception_daemon/src/skydive_peek.swift` | +~640 行：`SCStreamCache`（SCStream 常驻帧缓存 + delta 门）、`wait_change`、`stream`、`shot/ocr from_stream`、info 增加 `stream`、CLI `--from-stream`；`PEEK_VERSION` 1.0.0→**1.1.0** |
| `perception_daemon/bin/skydive-peek` | 重新编译 `swiftc -O src/skydive_peek.swift -o bin/skydive-peek`（326,544 B，旧 220,608 B；备份 `bin/skydive-peek.bak_sck`） |
| `perception_daemon/src/skydive_peek.swift.bak_sck`、`bin/skydive-peek.bak_sck` | 改动前备份 |
| `perception_daemon/client.py` | 向后兼容扩展：`PeekClient.ocr(..., from_stream=False)`、`shot(..., from_stream=False)`、新增 `wait_change(...)`、`stream(action)` |
| `perception_daemon/sck_bench.py` | 新增：验证 + A/B 基准脚本（本报告数字可复现） |
| `perception_daemon/out/sck_integration_baseline.json` | 旧 daemon（pid 69786）基线原始数 |
| `perception_daemon/out/sck_integration_bench.json` / `.log` | 新 daemon 全套基准/验证原始数 + 日志 |
| `perception_daemon/out/sck_waitchange_test*.json` | 测试实例上的 wait_change（含 region / gen_reset）原始数 |
| `pipeline/src/skydive_pipeline/native.py`（备份 `native.py.bak_sck`） | `capture_shot` 全屏分支：env `SKYDIVE_PEEK_FROM_STREAM=1` 时给 daemon `shot` 加 `from_stream: true`（默认 0 = 原行为；旧 client 无此参数会 TypeError→自动回退 CLI） |

未改 `pipeline` 其它文件（`frames.py` 无需改：`capture_full` 已从 shot 响应取 `logical_w/h`；stream 帧返回 `logical_w=2560, logical_h=1440`，元素坐标映射正确）。

---

## 2. daemon 实现要点

### 2.1 `SCStreamCache`（单例，独立锁 `NSCondition`，不占 `workLock`）
- **配置**（env，默认开）：`SKYDIVE_PEEK_STREAM=1`（`0/false/off/no` 关闭）；`SKYDIVE_PEEK_STREAM_MAXDIM=1280`（≤0 = 原生像素尺寸）；`SKYDIVE_PEEK_STREAM_FPS=30`（0 = 原生刷新）；`SKYDIVE_PEEK_STREAM_QUEUE=3`；`SKYDIVE_PEEK_STREAM_STALE_MS=500`；`SKYDIVE_PEEK_STREAM_STALE_STRICT=0`。
- **流**：主显示器（`CGMainDisplayID()`），`SCContentFilter(display:, excludingWindows: [])`，`cfg.width/height = 1280×720`（display 长边按 maxdim 等比缩放），`minimumFrameInterval = 1/30 s`，`pixelFormat = 32BGRA`，`queueDepth=3`，`showsCursor=false`，`capturesAudio=false`，`captureResolution=.best`；专用串行队列 `skydive.peek.sck.sample`（userInteractive）收帧；`startCapture()` 在 `warmUp` 之后同步启动（启动后 log：`sck stream start ok=true target=1280x720 ... elapsed=160.0ms`；测试实例 254.9ms）。
- **每帧回调**：只处理 `.complete(0)/.started(4)` 且 `CMSampleBufferGetImageBuffer` 非 nil 的帧；其余（`.idle` 等）只记心跳 `lastCallbackUnixMs`（零像素成本）。新鲜帧：`CVPixelBufferLockBaseAddress(.readOnly)` → 整帧 memcpy 进 `workBuf`（1280×720×4=3.7 MB）→ 在拷贝上算 delta → 解锁 → 持锁把 `workBuf` 与已发布 `frameBuf` 互换（双缓冲，无额外拷贝）并更新元数据/代次。
- **delta 门**（与 `pipeline FrameGate` 同阈值同算法）：96×54 灰度缩略图 + 17×16 dHash（4×UInt64）+ 16×9 tile 脏块掩码（≥2/36 格 |Δluma|>12）；`passed = hamming>3 OR changed_ratio>=0.004`，`pixel_level=12`。首帧 reason=`first` 作基线，不计 change 事件。
- **change 事件**：`gen` 仅在 pass 后 +1，同时记录 `lastChange*`（mask/W/H/ts/seq/reason/hamming/ratio/tiles/bbox_px）。实测回调内 copy+delta `last_compute_ms ≈ 0.2–1.8 ms`（1280×720）。
- **生命周期**：`didStopWithError` 仅在回调的 stream 是当前流时生效（防旧流竞态），置 `running=false` 并 `broadcast` 唤醒等待者，随后后台自动重启最多 5 次（0.5s→1s→2s→4s→8s，成功清零尝试计数）；`stop()` 为手动停止（不自动重启）；`shutdown`/SIGTERM 时停流。`stream` 命令支持 `action: status|start|stop|restart`（测试/运维用）。
- **新鲜度判定**（`fetchFrame`）：`frame_age = now - frameUnixMs`，`callback_age = now - lastCallbackUnixMs`；默认 `stale = frame_age>500ms AND callback_age>500ms`（原因：屏幕静止时 SCK 不推图像 buffer（`idle` 无 buffer，或 `.complete` 像素未变），但 30Hz 回调/心跳仍在 → 旧帧仍是当前屏幕；只有流卡死/无回调 >500ms 才视为过期）。`SKYDIVE_PEEK_STREAM_STALE_STRICT=1` 可改为只看 frame_age。`fetchFrame` 另要求 `running=true`。

### 2.2 协议扩展（全部可选；旧请求/旧响应字段不变）
- `shot` / `ocr`：新增可选请求字段 `"from_stream": true`。
  - 成功：`source_used="stream"`、`from_stream_requested=true`、`from_stream_used=true`，并附 `frame_age_ms / frame_ts_ms / frame_seq / stream_gen / stream_w / stream_h / stream_running`。图像为流帧（1280×720；`region` 按全局逻辑点裁剪 → cropToRegion 通用缩放；`logical_w/h` 仍为 2560×1440 或 region 逻辑尺寸）。`ocr` 对 1280 流免 downscale（`downscale_ms=0`）。
  - 回退（流关闭/未运行/无帧/过期/窗口抓取不支持/裁剪失败）：走原 `capture()`（CG dlsym → SCScreenshotManager），响应 `from_stream_used=false`、`stream_fallback=<reason>`（如 `not_running` / `frame_too_old` / `no_frame_yet` / `window_not_supported` / `stream_disabled`），其余字段与原路径一致。
  - 不带 `from_stream` 时走 100% 原路径。
- `wait_change`（不持 `workLock`，长轮询不阻塞其他连接）：
  - 请求：`timeout_ms`（默认 2000，上限 300000）、`since_gen?`、`region?`（全局逻辑点 `[x,y,w,h]`）、`pad?`（逻辑点，用于扩 bbox/region）。
  - 语义：`since_gen` 缺省 → 以当前 `gen` 为基准等下一次变化；`since_gen == gen` → 等 `gen` 变化（在 region 内则立即返回）；`since_gen < gen` → 若最近一次变化命中 region（或无 region）**立即**返回 `changed=true, immediate=true`，否则以当前 gen 为基准继续等；`since_gen > gen`（daemon/流重启）→ `gen_reset=true` 以当前为基准。
  - 返回（changed）：`ok, changed=true, timed_out=false, immediate, gen, since_gen, reason, hamming, ratio, tiles, bbox_px:[x0,y0,x1,y1]（1280×720 帧像素，tile 对齐）, bbox_logical:[x0,y0,x1,y1]（显示逻辑点，含 pad，裁剪到 region/屏幕）, region:[x,y,w,h]（逻辑点，可直接回调 ocr 的 region）, frame_ts_ms（Unix ms）, frame_age_ms, frame_seq, elapsed_ms, w, h, logical_w, logical_h, stream_running`。
  - 超时：`ok, changed=false, timed_out=true, timeout=true, gen, since_gen, timeout_ms, elapsed_ms, frame_age_ms, last_callback_age_ms, frame_seq, w, h, logical_w, logical_h, stream_running`。
  - 流不可用：`{ok:false, changed:false, timed_out:false, error:"stream_unavailable"|"stream_stopped"|"stream_disabled", stream_running:false, stream_error}`（立即可判回退）。
  - region 过滤：把逻辑 region 映射到 16×9 tile 掩码，只对落入 region 的脏 tile 判定/求 bbox；region 外的变化忽略并继续等。
- `stream`：`{cmd:"stream"}`（或 `action:start|stop|restart`）→ 状态/控制：`enabled, running, manual_stop, target_w/h, target_fps, queue_depth, maxdim_env, stale_ms, strict_stale, gen, has_frame, frame_seq, frame_w/h, frame_age_ms, last_callback_age_ms, frame_ts_ms, stale, display_w/h, logical_w/h, frames_total, complete, started, idle, other, image_frames, first_frames, passed, skipped, lock_fail, last_change{gen,age_ms,ts_ms,frame_seq,reason,hamming,ratio,tiles,bbox_px,bbox_logical,region,w,h}, error, restart_attempts, stream_started_ts_ms, last_lock_ms, last_compute_ms`。
- `info`：原有键全保留，新增 `stream`（同 `stream` 状态）与 `stream_running`。
- `client.py`：`PeekClient.ocr(from_stream=True)` / `shot(from_stream=True)`；`wait_change(timeout_ms, since_gen, region, pad)`；`stream(action)`。

---

## 3. 基线（旧 daemon pid 69786 v1.0.0，19:49–19:50，`out/sck_integration_baseline.json`）

| 项 | n | p50 | min | max | 备注 |
|---|---:|---:|---:|---:|---|
| shot jpg wall | 5 | 55.9 ms | 47.3 | 104.7 | cap 20.1 / save 27.7 |
| shot png wall | 5 | 74.8 ms | 72.6 | 76.3 | cap 18.6 / save 54.8 |
| ocr 全屏 wall | 5 | 275.5 ms | 251.9 | 857.2 | cap 19.6 / down 30.0 / ocr 213.3（1 次 Vision 卡顿 807.6） |
| ocr_file fixtures wall | 6 | 229.1 ms | 138.2 | 939.8 | 1 次卡顿 |

（与旧 `REPORT.md` 历史数一致：fixture ~126–291ms、全屏单步 ~325ms、daemon shot jpg 43ms、daemon ocr ~287ms。）

---

## 4. 验证与实测（新 daemon pid 68940 v1.1.0，19:55–19:57，`out/sck_integration_bench.json`）

### 4.1 兼容 / 回归
- `ping`：`{ok:true, pong:true, pid:68940, version:"1.1.0"}`（3–4 ms）。
- `info`：原键全在（width=2560,height=1440,pixel_width=2560,pixel_height=1440,scale=1,ax_trusted,screen_capture,cg_available,sc_warm,frontmost,...），新增 `stream_running=true`、`stream{...}`。
- `windows`：21 个窗口，形状不变。
- `ocr_file` fixtures（6 图）：wall p50 **171.1 ms**（max 263.3，无卡顿）——未受影响。
- 不带 `from_stream` 的 `shot`/`ocr` 与旧版相同路径（`source_used="cg"`，2560×1440、cap ~18 ms、downscale ~23 ms）。
- 测试前先在独立 socket（`/tmp/skydive_peek_test.sock`，pid 67454）完整验证后才切换正式 daemon；测试实例已干净关闭。

### 4.2 `shot` / `ocr`（普通 vs `from_stream`，交替采样）
- shot jpg：普通 wall p50 35.4（cap 17.1 / save 18.0 / 494,623 B / 2560×1440）→ 流 **4.3 ms**（cap 0.1 / save 3.8 / 156,771 B / 1280×720，`logical_w=2560, logical_h=1440`，`frame_age_ms` 7–33 ms）。
- shot png：66.8 → 32.3 ms（save 47.8 → 31.9）。
- shot from_stream region [100,100,640,360]：w=320,h=180，total 0.8 ms，wall 1.0 ms。
- ocr 全屏（maxdim 1280）wall 全样本：普通 p50 263.9（[310.9, 1810.0*, 258.9, 236.9, 260.3, 270.2, 238.8, 267.5]）→ 流 p50 **244.9**（[1605.8*, 318.6, 246.5, 223.0, 280.2, 243.3, 193.4, 242.2]）（*=各 1 次系统级 Vision 卡顿）。非卡顿（ocr<1000ms）：普通 ocr p50 220.7 / wall p50 260.3；流 ocr p50 242.1 / wall p50 243.3。
  - items 数：普通 52–56（p50 54）→ 流 **68–69（p50 68）**：1280×720 流比「2560×1440 CGContext medium 缩小到 1280」更清晰，侧栏小字多识别出 12–14 项（主文本区域两边一致）。代价是 Vision 在更清晰图上多花 ~20 ms，抵消了 capture 18 ms + downscale 23 ms 的节省，净 wall 仍快 ~17–19 ms。
- ocr from_stream region [0,0,1280,720]：w=640,h=360，ocr 155.7，wall 156.3 ms，11 items。

### 4.3 `wait_change`
- 静态全屏 timeout 1000：wall 1012.8 ms，`{ok:true, changed:false, timed_out:true, gen:0, elapsed_ms:1010, stream_running:true}`；随后 `stream.gen` 仍为 0（0 误报；此期间 `skipped` 累计上千帧）。
- 静态 region [0,0,400,300] timeout 500：507.8 ms，timed_out。
- 打开 Calculator（等待开始 600 ms 后 `open -na Calculator`）：`changed=true, immediate=false, gen 0→1, elapsed_ms 709.2, reason=changed_hash, hamming=5, ratio=0.0149, tiles=12, bbox_px=[160,640,1120,720], bbox_logical=[320,1280,2240,1440], region=[320,1280,1920,160], frame_ts_ms=1797767768579.3, frame_age_ms=0.6`。（开窗动画期间 gen 继续 1→10，多次 pass，符合逐帧 delta 门语义。）
- `since_gen=0`（旧代次）在 gen=10 时调用：立即返回 `{changed:true, immediate:true, gen:10, elapsed_ms:0, tiles:6, bbox_logical:[1280,480,1600,960], region:[1280,480,320,480]}`。
- 关闭 Calculator：`changed=true, gen 10→11, elapsed_ms 690.7, hamming=12, ratio=0.0199, tiles=8, bbox_logical=[0,0,1600,960], region=[0,0,1600,960]`。
- 关闭后静态等待 timeout 1000：1008.1 ms，`changed=false, timed_out=true`。
- 测试实例上另验证（`out/sck_waitchange_test*.json`）：`region` 过滤（region [0,0,300,200] 只报 region 内 tile `[0,0,160,160]`）、`pad=16` 外扩（bbox [1280,480,1616,976] → region [1280,480,336,496]）、`since_gen>gen` → `gen_reset=true` 正常超时、`stream restart` 后 gen 保持连续。

### 4.4 回退（`stream action=stop` → 测 → `start`）
- 停止后 `stream{ok:true, running:false, manual_stop:true}`。
- `shot from_stream`：`ok:true, source_used:"cg", from_stream_requested:true, from_stream_used:false, stream_fallback:"not_running", w:2560,h:1440, capture_ms:17.6, save_ms:22.3, wall_ms:40.5`。
- `ocr from_stream`：`ok:true, source_used:"cg", from_stream_used:false, stream_fallback:"not_running", cap 18.6 / down 26.2 / ocr 507.9 / wall 554.3, items 56`。
- `wait_change`：`{ok:false, changed:false, error:"stream_unavailable", elapsed_ms:0, stream_running:false}`。
- `stream action=start`（`start_ok:true, running:true`，~120 ms 内恢复）；0.8 s 后 `shot from_stream`：`source_used:"stream", capture_ms:0.2, save_ms:10.2, wall_ms:10.9, frame_age_ms:83.4, w:1280,h:720`。
- 恢复后 daemon 日志仅 2 条 `stopped manually` / `start ok=true ... err=-`，无 error。

### 4.5 资源（pid 68940）
- 启动：warm-up 511 ms（本次机器空闲），stream start 160 ms；启动后 RSS 50.6 MB。
- 空闲 30 fps 常驻流：`top` 采样 CPU **1.9–2.0%**；`ps -o time` 5 s 增量 0.13 s = **2.6% 单核**；RSS 62–76 MB（旧 daemon 空闲 73–77 MB；bench 跑完 OCR 后瞬时 123 MB）。
- 流统计（~3.5 min 后）：frames_total 5340 = complete 3963 + idle 1377；image_frames 3963；first 1；passed 22；skipped 3940；lock_fail 0；`last_compute_ms` 0.2–1.8 ms；`stale=false`，`restart_attempts=0`。
- 流帧像素校验（原型阶段 `sck_stream` 已测：98.5% 像素与 screencapture 完全一致；本次抽检正常 shot vs 流 shot 缩放后 mean abs diff 0.85–1.08/255，流帧 8 次间 diff 0.02）→ 内容正确且不陈旧。

---

## 5. 可选：pipeline 接入（已完成最小版）

- `pipeline/src/skydive_pipeline/native.py::capture_shot`：仅当 env `SKYDIVE_PEEK_FROM_STREAM=1`（且 `SKYDIVE_PEEK=1`、全屏、非 window）时发 `from_stream:true`；默认不设 = 原行为（byte-for-byte）。若 client 不支持该参数 → TypeError 被 except 捕获返回 None → 调用方回退 CLI。备份 `native.py.bak_sck`。
- 回归：6/6 `tests/test_smoke.py` 通过（直接调用测试函数，venv 未装 pytest）。
- `StreamingSession.step(source="full", mode="rule", dry_run=True, force=True)`（`perception_daemon/bench.py --worker pipeline-step`，`SKYDIVE_PEEK_SHOT_FMT=jpg`，n=6 各）：
  - 普通 daemon shot：capture_ms p50 **45.4**（40.9–51.8），ocr_ms p50 284.5，see_to_click p50 **338.6**，n_elements 42–43，route=rule。
  - from_stream：capture_ms p50 **10.0**（6.8–17.8；daemon shot 4–10 ms + PIL 加载 1280×720 jpg），ocr_ms p50 304.6，see_to_click p50 **326.6**，n_elements 47–51，route=rule，frame_kind=full。
  - Frame 元数据核对：stream 帧 1280×720，`logical_w/h = 2560/1440`，`meta.source_used="stream"`，`capture_ms` 4.6 vs 普通 54.8；`capture_full` 逻辑尺寸正确。
- `cli pick "Click the Save button" --mode rule --source full --ax-first --dry-run --confirm auto_approve`（n=4 各，AX 可用但无 Save 按钮 → `ax_fallback=true` 走 OCR）：
  - 普通：capture_ms p50 47.4；see_to_click（非卡顿）400.5/436.3/508.4/554.9（p50 ~472）。
  - from_stream：capture_ms p50 **4.2**（4.2–4.6）；非卡顿 see_to_click 331.2/356.2/388.6（p50 356.2），另 1 次系统级 Vision 卡顿 2137.6；`ax_ms` ~64–66，n_elements 45–49 vs 40–42。
  - 结论：`--ax-first` + `SKYDIVE_PEEK=1` 路径工作正常，from_stream 使 capture 段 47.4→4.2 ms；端到端收益受 Vision OCR ~250–300 ms 与偶发卡顿主导（非卡顿样本净省 ~50–100 ms）。
- **未做**：把 `wait_change` / tile-bbox `region` 增量 OCR 接进 `StreamingSession`/`frames.py` 的 gate/感知主流程；`ocr_file` 换成 daemon `ocr(from_stream)`（省 jpg 落盘+PIL 读 ~10 ms）也未接；如需可后续在 session.py 加 `SKYDIVE_STREAM_GATE=1` 分支（`wait_change` 静态跳过 / 变化时用返回 `region` 调 `ocr from_stream`）。窗口级 SCK 流、多显示器流未实现（窗口抓取仍走原 CG/SC 路径）。

---

## 6. 风险 / 注意事项

| 风险 | 说明 / 缓解 |
|---|---|
| 常驻 30 fps 开销 | ~2% 单核 + WindowServer 合成 + 菜单栏录屏指示；可用 `SKYDIVE_PEEK_STREAM_FPS=15` 或 `SKYDIVE_PEEK_STREAM=0` 关闭。1280×720 已是 OCR maxdim，省 downscale。 |
| `from_stream` 分辨率 | 流 shot/ocr 输出 1280×720（`logical_w/h` 仍 2560×1440）；需要全像素时不要传 `from_stream`（或 `SKYDIVE_PEEK_STREAM_MAXDIM=0` 开原生 2560×1440 流，原型 raw full 1.13 ms/帧、~4.2% 单核，本次未在 daemon 内实测）。 |
| OCR 结果差异 | 流 1280×720 更清晰：items 68 vs 54（多识别侧栏小字），Vision 时间 +~20 ms；主文本一致。若下游对固定 items 数敏感需注意。 |
| 新鲜度语义 | 默认 `stale = frame_age>500ms AND callback_age>500ms`（静态时 SCK 不推图但心跳在，旧帧仍有效）；`STALE_STRICT=1` 可改严格。`frame_too_old` 分支已实现但未端到端触发（测试用 stop 验证 `not_running` 回退；显示休眠/流无回调时会命中）。 |
| 流异常恢复 | `didStopWithError` → 后台自动重启（≤5 次，0.5→8 s 退避），期间 `from_stream` 自动回退 CG、`wait_change` 返回 `stream_unavailable`；真实系统级 stop 错误未人为注入测试（只测了手动 stop/start/restart）。 |
| 多显示器 / Retina | 仅主屏；逻辑→帧坐标映射用 `dispBounds` 与帧尺寸比值（2× 屏理论可用但未测）；region 裁剪按 `CGMainDisplayID` 边界。 |
| `wait_change` 粒度 | tile 16×9（1280×720 上每块 80×80 px = 160×160 逻辑点），粗；客户端可传 `pad` 扩 bbox，大变化（bbox 面积 >25–40% 屏）建议全屏 OCR。逐帧门（相邻帧比较）与 pipeline FrameGate 一致：持续动画期间会产生多个 gen 事件（实测开 Calculator 1.5 s 内 gen 1→10）。 |
| 并发 | `wait_change` 不持 `workLock`，等待期间其他连接 `ping/shot/ocr` 不受阻；`shot/ocr` 仍由 `workLock` 串行；缓存读写由 `NSCondition` + 双缓冲保护（无数据竞争）。 |
| 版本 / 兼容 | `PEEK_VERSION` 1.1.0；所有旧命令/字段不变，新字段均为可选；旧 `client.py`/旧调用方无影响。编译有 Swift 6 并发警告（`NSCondition.lock/unlock` in async Task，Swift 5 模式仅 warning），未来切 Swift 6 需改 `withLock`/`os_unfair_lock`。 |

---

## 7. 复现

```bash
cd ~/claude-code/scratch/perception_daemon
swiftc -O src/skydive_peek.swift -o bin/skydive-peek        # ~6 s
/usr/bin/python3 sck_bench.py --n 8                          # 全套验证+基准（会 stop/start 流并开关 Calculator）
cat out/sck_integration_bench.log
# 单命令
bin/skydive-peek request '{"cmd":"stream"}'
bin/skydive-peek request '{"cmd":"wait_change","timeout_ms":1000,"since_gen":0,"region":[0,0,1280,720],"pad":16}'
bin/skydive-peek shot --from-stream --fmt jpg --path /tmp/x.jpg
bin/skydive-peek ocr --from-stream --json
# pipeline（可选 from_stream）
cd ../pipeline
SKYDIVE_PEEK=1 SKYDIVE_PEEK_FROM_STREAM=1 SKYDIVE_PEEK_SHOT_FMT=jpg PYTHONPATH=src .venv/bin/python -m skydive_pipeline.cli pick "Click the Save button" --mode rule --source full --ax-first --dry-run --confirm auto_approve --quiet
```