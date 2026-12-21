# WIRE_REPORT — 把「做了但没接上」的三条线接进主流程（wait_change+区域 OCR / voice 桥 / freefall 评估）

日期：2026-12-20 22:00–22:30 CST · 机器：Mac Studio M1 Max 32 GB · macOS 27.3 · 主屏 2560×1440 @1x
`skydive-peek` daemon v1.1.0 **未重启**（pid 68940，SCStream `running=true`）· 全程 `dry_run` / `SKYDIVE_SIMULATE=1`，未真点用户桌面 · 未打印密钥。

---

## 0. TL;DR

| 项 | 状态 | 实测（本机，22:26–22:29） |
|---|---|---|
| **1. wait_change + region 增量 OCR → `StreamingSession`** | **已接入**（opt-in：`--incremental` / `SKYDIVE_INCREMENTAL=1`；默认关=原行为） | synthetic 60 题：OCR 步 **60/60 → 6/60**（54 步静态 0 OCR），OCR 总耗时 **7957 → 709 ms（−91%）**，acc 0.5→0.5 不变；局部改动（0.61% 屏）区域 OCR **29.3 ms vs 全屏 131.6 ms（−78%）**，合并后命中新标签 `Dispatch` 且旧元素保留。real live 16 步：OCR 步 **10/10 → 3/16**（13 步静态 0 OCR），acc **1.00**，变化步 OCR **117.5 ms（30% 区域）/ 50.6 ms（4.7% 区域）** vs 全屏 p50 **196.9 ms**；变化步 see→click **125.1 / 59.0 ms** vs before p50 206.9 ms |
| **2. voice → pipeline 桥** | **已接入**：`bin/skydive_voice`（`python -m skydive_pipeline.voice_bridge`） | 实时 wav 回灌（Silero VAD + SenseVoice → `StreamingSession.step`）：话毕→动作开始 p50 **~565 ms**（fixture Save Draft 3 次 779.5/587.4/542.4；`打开计算器` 386.6；live 全屏 377.3/413.2）；拆解 VAD ~285 + ASR 47–92 + step 202–425 ms。`--mic` 已就绪但本机 PortAudio 枚举 **0 个输入设备**（见 §3.3） |
| **3. freefall 集成** | **不并**（写清原因/建议，见 §4） | 独立上游 pin + 自有 venv/架构；其 60 个 integ 测试仍全过；工作副本已有他人未提交的 `SKYDIVE_PEEK` opt-in 补丁 |
| 回归 | `tests/test_smoke.py` **8/8 PASS**（原 6 + 新 2：region merge / 增量 session 状态机） | 非增量路径行为不变（无新 rec 字段） |

---

## 1. 改动文件（全部在 `pipeline/` 下；`voice/` 只新增 wav；`freefall_integ/` 未改）

| 文件 | 改动 | 备份 |
|---|---|---|
| `src/skydive_pipeline/incremental.py` **新增** | `build_region_elements` / `merge_region_elements`（区域 OCR → 全局逻辑点元素 + 合并重编号）、`diff_region`、`PeekStreamBackend`（live：daemon `stream`/`wait_change`/`ocr(region, from_stream)`）、`FixtureStreamBackend`（离线 fixture 屏幕流：切屏=gen+1+像素 diff bbox；区域 OCR=真实 Vision OCR 裁剪图） | — |
| `src/skydive_pipeline/session.py` | `StreamingSession(..., incremental=None, stream=None)`；`step()` 前置增量门：`wait_change(since_gen)` → 静态复用缓存 SoM（0 捕获/0 OCR）/ 变化 → capture + region OCR+merge 或全屏 OCR；`_clamp_region` `_region_cache_ok` `_set_inc_cache`；`inc_stats`；新增 rec 字段 `incremental / incremental_ocr / inc_region / inc_region_frac / inc_region_items / inc_region_kept / inc_region_too_big / wait_ms` | `session.py.bak_wire` |
| `src/skydive_pipeline/native.py` | `stream_status()` / `wait_change()` / `ocr_region(region, from_stream)`（均走 `peek_client()`，失败返回 None） | `native.py.bak_wire` |
| `src/skydive_pipeline/config.py` | `incremental=False`, `incremental_timeout_ms=800`, `incremental_max_region_frac=0.35`, `incremental_pad=16.0` + env `SKYDIVE_INCREMENTAL` / `SKYDIVE_INCREMENTAL_TIMEOUT_MS` / `SKYDIVE_INCREMENTAL_MAX_REGION_FRAC` / `SKYDIVE_INCREMENTAL_PAD` | `config.py.bak_wire` |
| `src/skydive_pipeline/cli.py` | `pick`/`demo` 增加 `--incremental`；`info` 显示增量配置；`demo` 记录增加增量字段 | `cli.py.bak_wire` |
| `src/skydive_pipeline/bench.py` | 新段落 `incremental`（`bench --only incremental`）：`run_incremental_synthetic`（before/after + 局部改动区域测试）、`run_incremental_real`（live 两文档 RTF TextEdit 切屏）、`run_incremental_compare` → `results/wire_incremental.json` | `bench.py.bak_wire` |
| `src/skydive_pipeline/voice_bridge.py` **新增** | voice→pipeline 桥（VAD+SenseVoice→`step()`；话毕→动作开始全链路计时；`--wav/--mic/--text`；默认 dry_run） | — |
| `bin/skydive_voice` **新增** | 包装脚本（pipeline `.venv` 运行 `python -m skydive_pipeline.voice_bridge`） | — |
| `tests/test_smoke.py` | +2 离线测试：`test_incremental_region_merge`、`test_incremental_session_stream`（stub 流 + stub OCR：baseline→static→region→big-region full→stream_unavailable 回退） | `test_smoke.py.bak_wire` |
| `voice/wav/wire_*.wav` **新增** | `wire_save_draft.wav`（“Click the Save Draft button”，Samantha r150）、`wire_open_calc.wav`（“打开计算器”，Tingting r170）等测试语音（`say`+`afconvert`） | — |
| 产物 | `results/wire_incremental.json`、`results/wire_incremental_bench.log`、`results/wire_incremental_timeout250.json`、`results/wire_voice_bridge.json`、`results/telemetry_incremental_*.jsonl`、`results/telemetry_voice_bridge.jsonl`；`results/bench_results.json` 合并了新 `incremental` 段（原文件备份 `bench_results.json.bak_wire`） | — |

回退：
- 增量：默认关闭（`SKYDIVE_INCREMENTAL` 不设 = 原路径）；彻底回退 `cp src/skydive_pipeline/{session,native,config,cli,bench}.py.bak_wire`，并删 `incremental.py`。
- voice 桥：删 `voice_bridge.py` + `bin/skydive_voice` 即可，不影响其它文件。
- 测试：`cp tests/test_smoke.py.bak_wire tests/test_smoke.py`。

---

## 2. wait_change + region 增量 OCR（任务 1）

### 2.1 状态机（`StreamingSession.step()`）

仅当 `incremental=True` 且 **live 全屏**（`frame/frame_path` 未给、`source != "window"`、`stream` 可用）时生效；fixture 帧 / window 源 / 非增量 session 走原路径（逐字节不变，无新 rec 字段）。

| 情况 | 动作 | rec 标记 |
|---|---|---|
| 首步 / 无缓存（`_inc_gen is None` 或无 `_inc_elems`） | 先 `stream.status()` **快照 gen（在 capture 之前**，保守：OCR 期间若有变化，下一步 `wait_change(since_gen)` 立即返回 changed）→ 原 capture+gate+全屏 OCR → 缓存 SoM/frame/gen | `incremental="baseline"`, `incremental_ocr="full"` |
| `wait_change(since_gen=last_gen, timeout_ms, pad)` 超时 `changed=false` | **跳过 capture、gate、OCR**；复用缓存 frame + `_inc_elems`，直接进选择/确认/执行 | `incremental="static"`, `incremental_ocr="static_reuse"`, `ocr_ms=0`, `capture_ms=0`, `wait_ms=…` |
| `changed=true` 且 `region` 面积 ≤ `incremental_max_region_frac` 屏 | capture（peek from_stream ~50–120 ms 含 OCR；shot 4–7 ms）+ **只 OCR region**（daemon `ocr(region, from_stream=True)`，items 归一化到裁剪区域 → `rx + it.x*rw` 映射回全局逻辑点）+ 合并：缓存里与 region 相交的元素丢弃、region 外保留、重编号（行带 24pt） | `incremental="changed"`, `incremental_ocr="region"`, `inc_region=[x,y,w,h]`, `inc_region_frac`, `inc_region_items`, `inc_region_kept` |
| `changed=true` 但 region 缺失或面积 > 阈值 | capture + 原全屏 OCR（`native.ocr_file`） | `incremental="changed_full"`, `incremental_ocr="full_region_too_big"`（或 `full_cache_not_ocr`：缓存含 AX 元素时不做 region merge） |
| `wait_change` 返回 `ok=false`（`stream_unavailable` 等） | 记 `incremental="stream_unavailable"`，清 `_inc_gen`，本步走原 capture→FrameGate→OCR，下一步重新 baseline | `inc_stats["stream_fallbacks"]+=1` |
| 变化步 + AX-first 命中 | 仍走 AX-first（0 OCR），缓存更新为 AX 元素（`_inc_ocr_only=False` → 下次变化不做 region merge） | `ax_fallback`/`target_source="ax"` 等原字段不变 |

其它细节：
- `region` 来自 daemon `wait_change`（tile 16×9 bbox + `pad`=16 逻辑点，裁剪到屏幕）；`region` 在逻辑点 2560×1440 坐标系，与 `capture_full` 帧的 `logical_w/h` 一致。
- 变化步不调用本地 `FrameGate`（流门替代之），`gate_reason` 记 `incremental_<daemon reason>`；`force=True` 只影响本地 gate，不绕过增量门（bench 用）。
- region OCR 失败（`ok=false`/异常）→ `inc_region_failed=True`，自动回退全屏 OCR。
- `open_app` 意图仍在感知前判断（增量模式下也 0 感知），且不更新缓存/gen（app 打开后屏幕变化 → 下一步 `wait_change` 立即 changed）。
- `_inc_logical` 与当前帧逻辑尺寸不一致（如分辨率变了）时不做 region merge → 全屏 OCR。

### 2.2 开关

```bash
# 打开（任选其一）
SKYDIVE_INCREMENTAL=1 ...                    # env
./bin/skydive pick "<ins>" --source full --incremental --dry-run   # CLI flag
StreamingSession(cfg, incremental=True)      # API
# 调参
SKYDIVE_INCREMENTAL_TIMEOUT_MS=800           # 静态屏最多等多久（默认 800）
SKYDIVE_INCREMENTAL_MAX_REGION_FRAC=0.35     # 变化 bbox > 35% 屏 → 退全屏 OCR
SKYDIVE_INCREMENTAL_PAD=16                   # bbox 外扩（逻辑点）
# 建议同时：SKYDIVE_PEEK=1 [SKYDIVE_PEEK_FROM_STREAM=1] （capture 走流帧 ~4–10 ms）
```
默认关闭 → 原有 `bench --only synthetic,real,...`、`pick/demo`、`tests` 行为不变。

### 2.3 bench before / after（`SKYDIVE_PEEK=1 SKYDIVE_PEEK_FROM_STREAM=1 SKYDIVE_PEEK_SHOT_FMT=jpg SKYDIVE_SIMULATE=1 skydive bench --only incremental`，原始数 `results/wire_incremental.json`、日志 `results/wire_incremental_bench.log`）

#### (a) synthetic（6 屏 × 10 题，rule，60 步；`FixtureStreamBackend` 模拟 SCStream，区域 OCR 用真实 Vision OCR 裁 fixture）

| | before（每步全屏 OCR） | after（增量：基线/静态/切换） | 变化 |
|---|---:|---:|---|
| accuracy（rule） | 0.50 | 0.50 | 相同（每屏 SoM 与全屏 OCR 逐题一致） |
| OCR 步数 | 60 / 60 | **6 / 60**（1 baseline + 5 屏切换 + 54 静态 0 OCR） | 静态步 **0 OCR**（54 步，`ocr_ms=0, capture_ms=0`） |
| OCR ms p50（有 OCR 的步） | 130.6（p95 147.7） | 117.8（p95 137.4） | — |
| OCR ms 总和（60 步） | **7957.2** | **709.4** | **−91.1%** |
| see→click p50 / p95 | 137.6 / 154.6 | 0.1* / 121.0 | *仿真流静态超时不睡墙钟（见注） |

- 屏切换 diff bbox = 全屏面积 87.5% > 35% → 5 次都正确走「退全屏 OCR」（`changed_full/full_region_too_big`）。
- **局部改动区域 OCR**（mail_compose 把 `Send` 按钮重画成 `Dispatch`，diff bbox `[61,649,121,52]` = 屏面积 **0.61%**）：
  - 区域 OCR **29.3 ms** vs 同帧全屏 OCR **131.6 ms**（−78%）；`inc_region_items=1`，`inc_region_kept=14`，合并后 `n_elements=15`（= 全屏 OCR 15）；
  - `Click the Dispatch button` → rule 命中 `Dispatch`（target_box `[74.7,664.3,93.5,23.4]` 在按钮内）；下一步静态复用合并后的 SoM 命中 `Attach File`（0.1 ms，0 OCR）。
- 注：synthetic 用 FixtureStreamBackend 仿真，静态超时默认不睡（`sleep_timeout=False`），所以 see→click=select 耗时；真实耗时为 `timeout_ms + select`（见 real 与 §2.4）。

#### (b) real live（`TextEdit` 两篇大字号 RTF 880×580@(100,80)：doc A `Save Draft/Discard Changes/...`，doc B `Reply/Forward/...`；`open doc B` 与 `close doc B` 为真实屏幕变化；dry_run，无真点击）

| | before（非增量，每步全屏 OCR） | after（增量，默认 timeout=800 ms） |
|---|---:|---:|
| 准确率 | **1.00**（10/10） | **1.00**（16/16） |
| OCR 步数 / 静态 0-OCR 步 | 10 / 10 · 0 | **3 / 16 · 13**（1 baseline + 2 region + 13 static） |
| OCR ms（有 OCR 的步）p50 / p95 | 196.9 / 303.8（总和 2169.8） | 117.5 / 179.9（**总和 354.9**，−84%） |
| capture ms p50 | 3.95 | 0.0（静态步不抓屏） |
| 元素数 p50 | 45 | 45 |
| **变化步**（open doc B）：region/OCR/see→click | 全屏 OCR 195.4 / 198.4 ms，see 205.5 / 208.4 ms | region `[0,0,976,1136]` = **30.08%** 屏（含菜单栏变化）→ region OCR **117.5 ms**，see→click **125.1 ms**；随后 5 题静态 0 OCR 全部命中 |
| **变化步**（close doc B 回 doc A）：region/OCR/see→click | 全屏 OCR 310.2 / 183.0 ms，see 323.7 / 192.1 ms | region `[0,144,496,352]` = **4.74%** 屏 → region OCR **50.6 ms**（vs docB 同帧全屏参考 OCR **305.9 ms**），see→click **59.0 ms**；随后 3 题静态 0 OCR |
| 静态步 see→click（timeout=800） | — | **800.5–810.7 ms**（= wait 800 + select ~0.5） |
| 清理 | — | `post: frontmost=Claude, textedit_running=False`（只关自己的两篇文档、退出自己启动的 TextEdit、还原 Claude） |

实时静态超时 = 250 ms 复测（`results/wire_incremental_timeout250.json`，同流程）：before see p50 **204.3**（min 186.9，p95 1195.5 含 Vision 卡顿）vs after see p50 **258.4**（静态 250.8–264.8；变化步 **119.1 ms**（30.1% 区域）/ **72.4 ms**（4.7% 区域））；OCR 步仍 3/16、acc 1.00、13 步静态 0 OCR。

结论：
- **静态屏**：增量 0 OCR、0 capture；代价是 see→click = `wait_change` 超时（默认 800 ms；调 `SKYDIVE_INCREMENTAL_TIMEOUT_MS`）。做后台/待机轮询时设小 timeout 或直接长轮询等待变化（变化到来立即返回：docB 变化步 `wait_ms=0`）。
- **变化步**：只 OCR 变化 bbox（区域 OCR 与面积/文本密度成正比：4.7% → 50.6 ms，30% → 117.5 ms，全屏 → 197–306 ms）；see→click 125 / 59 ms vs before p50 207 ms（去掉 capture ~4 ms + 全屏 OCR 差额）。变化 bbox > 35% 屏自动退全屏 OCR（synthetic 换屏 87.5% 已验证）。

### 2.4 注意 / 边界
- 共享桌面：本机同时有其它 agent 窗口；live 测试的 diff 区域包含菜单栏变化（30.08% 那步）；静态阶段若别的窗口/通知变化，`wait_change` 会如实报 changed 并做 region/full OCR（不丢更新，只是静态步数变少）。本次 live 运行中 13/13 静态步均未受干扰。
- `region` 阈值默认 0.35（实测 30% 区域 OCR 117 ms 仍明显快于全屏 ~200–300 ms；ACCEL 报告曾建议 25–40% 退全屏，取 0.35 为折中）。
- 只对 full-screen SCStream 生效；`source="window"` 仍走原窗口抓取+全屏 OCR；窗口级 SCK 流未做。
- 保守 gen 快照：若 change 落在 baseline 的 capture/OCR 期间，下一步会立即再处理一次（不丢帧，可能多一次 OCR）。
- 增量路径下 `Qwen / VLM` 选择仍照常工作（元素表来自缓存/合并）；本次 bench 用 rule 以隔离变量。
- 测试用的 live RTF 文档/窗口/解释器均已清理；`TextEdit` 未在运行；没用真点击（`dry_run=True` + `SKYDIVE_SIMULATE=1`）。

---

## 3. voice → pipeline 桥（任务 2）

### 3.1 结构（`pipeline/src/skydive_pipeline/voice_bridge.py`，入口 `bin/skydive_voice` / `python -m skydive_pipeline.voice_bridge`）

```
wav (16k PCM, realtime 32ms 帧) / 麦克风(sounddevice InputStream)
  → Silero VAD (sherpa-onnx，与 voice_loop 同模型/同参数：threshold 0.5, min_silence 0.30, min_speech 0.20)
     └─ Utt pop（含 ~290 ms hangover）→ t_eos_vad
          → SenseVoice-Small int8 转写（voice_loop.SenseVoiceASR，~50–90 ms）→ t_final_asr
               → StreamingSession.step(instruction=transcript)  ← 与主流程同一个类（rule/qwen/cascade/vlm，可 --incremental/--ax-first）
                    → on_event: exec_begin 时记 t_action_begin
```
- 通过 `_bootstrap_voice()` 复用 `voice/voice_loop.py` 的 `SenseVoiceASR`/VAD 配置与 `voice/.venv` 的 `sherpa_onnx`（pipeline venv 已有 numpy/PIL，同 CPython 3.12）；不启 TTS/聊天 LLM。
- 计时口径（`perf_counter`）：`t_speech_end`（VAD 段最后一个语音帧的 feed 时刻，同 voice_loop 公式）→ `t_eos_vad`（VAD 弹出段）→ `t_final_asr`（终稿解码完）→ `t_step_begin` → `t_action_begin`（`exec_begin` 事件；无动作时退回 step 返回时刻并标 `action_emitted=false`）。输出 `speech_end_to_action_ms`（话毕→动作开始）及各段拆分。
- 默认 `dry_run`（`--execute` 才真执行）；`--confirm auto_approve`（仿真下让风险动作也走到 exec_begin，便于量时延）；`--source image:<fixture>` 可做确定性回放，`--source full|window` 走 live 屏幕。

### 3.2 实测（`results/wire_voice_bridge.json`；`--wav` 为实时回灌，VAD hangover 0.30 s）

| 运行 | 转写（ASR 输出） | 选中/动作 | VAD ms | ASR ms | step→action ms | **话毕→动作开始 ms** |
|---|---|---|---:|---:|---:|---:|
| fixture save_draft ×3 | `Click the Save draft button.` | rule → `Save Draft` (278,674) simulated | 298.5 / 281.6 / 284.0 | 56.2 / 92.5 / 56.1 | 424.7 / 213.1 / 202.1 | **779.5 / 587.4 / 542.4**（p50 587.4） |
| fixture open_calc | `打开计算器。` | intent_open_app → `Calculator` simulated | 279.8 | 85.3 | 21.4 | **386.6** |
| text（跳过 VAD/ASR） | `Click the Save Draft button` | rule → `Save Draft` simulated | 0 | 0 | 312.7 | 312.7 |
| live 全屏 open_calc ×2（SKYDIVE_PEEK=1 from_stream） | `打开计算器。` | intent_open_app → `Calculator` simulated | 289.1 / 283.4 | 46.8 / 96.3 | 41.3 / 33.4 | **377.3 / 413.2** |

- 话毕→动作开始 ≈ **VAD hangover ~285 ms + SenseVoice 47–96 ms + pipeline step（rule 选中 + 全屏 OCR 178–425 ms，或 open_app 意图仅 capture 21–41 ms，或 fixture 命中缓存 0 OCR 时 ~20 ms）**。均 `simulated=True`（未真点/未真开 app）。
- 踩坑：`say -v Samantha -r 190 "Click the Save Draft button"` 被 SenseVoice 听成 `Sa draft`（rule 不中）→ 降速到 `-r 150` 后稳定为 `Save draft`（rule 归一化小写后命中）；`wire_*` wav 已按 r150/170 重生成。
- 测试代码：`bin/skydive_voice --wav ../voice/wav/wire_save_draft.wav --source image:results/fixtures/synthetic/mail_compose.png --mode rule --json`。

### 3.3 麦克风现状 / 如何实时接
- `sounddevice.query_devices()` 当前枚举 **0 个输入设备**（与 `VOICE_REPORT.md §6.1` 一致：蓝牙耳机断开、无内置输入），故 `--mic` 目前返回 `{"error":"no_input_device"}`（exit 2，已实测），无法做真麦克风说话验证；TCC 麦克风权限已授权（链路代码与 voice_loop.run_mic 相同，设备接上即可用：`bin/skydive_voice --mic --once`）。
- 实时性：桥本身就是实时 VAD 流式（wav 实时回灌已按墙钟 32 ms 帧喂入验证）；若要把「话毕」再提前，可复用 voice_loop 的 ~220 ms partial 解码做 **speculative prefill**（最后 partial 在 4 条测试语音里均等于终稿，VOICE_REPORT §6.5）——本轮未接。桥只做 ASR→动作，不接 Qwen 聊天回复/TTS（voice_loop 原有链路保留；若要语音回复可在 `_handle_transcript` 后调 voice_loop 的 `Pipeline.start_answer`）。

---

## 4. freefall 集成（任务 3）：**不并进 pipeline**（保留独立 lane）

### 4.1 现状核查
- `scratch/freefall_integ/freefall` = 上游 `walidboulanouar/freefall` 0.3.0（MIT，pin `67d3757`）+ 3 个提交（tag `integ-v0.3`，`skydive-integ` 分支）：`src/freefall/integ/` 9 个模块 1836 行（`zh.py` 中文 instant、`ocr.py` OCR `#N` 表、`grounders.py` LAN Solfan/UI-Venus、`textfirst.py` OcrPump/OcrTableStore/LocalElementExecutor、`fallback.py` planner 失败→grounder 回退、`singleflight.py` :8080 单飞、`runner.py`/`cli.py`），60 个 integ 测试本轮重跑 **60 passed**；另有上游 ~450 测试。`git status` 显示 `src/freefall/integ/ocr.py` 已有一处**未提交**的 `SKYDIVE_PEEK` opt-in 补丁（daemon OCR 失败自动回退 CLI）。
- 它是**多轮 planner 式 agent**（freefall `Brain` + 4.2k 字符系统提示 + 逐行命令 `click x y` / `press #N` / `type #N …` / `done` / `say` + freefall `SafetyGate`/decider + provider 抽象 + 六时钟 JSONL + server/client）；pipeline 是**单步 SoM picker + 执行器**（rule/Qwen/VLM cascade + 追加式 KV history + ConfirmationGate + CGEvent/osascript Executor + 本轮增量流门）。两者有自己的 venv（pipeline: PIL/numpy/httpx；freefall: editable install + 自家依赖）、配置命名空间（`SKYDIVE_*` vs `FREEFALL_*`）、风险门与遥测格式，唯一共同点是 OCR 助手（`skydive_native`）与 LAN grounder 协议（`/ground`，`trust_env=False`）。

### 4.2 不并的原因
1. **架构/依赖不在同一层**：freefall 是 vendored 上游 pin + 独立 venv/依赖/测试体系；把它的 planner 并进 pipeline 等于同时维护两套会话模型/提示/解析器/安全门，或让 pipeline 反向依赖一个 git pin 的 editable 包（破坏 pipeline 轻依赖）。
2. **能力重叠而非互补**：OCR（同 `skydive_native`/peek）、grounder（同 Solfan :8790 / UI-Venus :8791 `/ground`）、本地 Qwen4（:8080，白盒 prompt 不同）、快路径（instant vs RuleSelector）两边都已各自实现，合并主要是去重工作量，不产生新能力。
3. **差距已被 pipeline 这轮补上**：freefall 仍卡 TCC（只能 dry-run；本轮 pipeline 已用 `skydive_cg` CGEvent 真点击 + AX-first + 增量流门）；freefall 的 OcrPump demand OCR 仍按回合全屏 OCR（pipeline 现可 wait_change 静态 0 OCR + region OCR）。
4. 现有 `freefall_integ` 是独立可复现产物（报告/六时钟/runs），强行并入会破坏其 pin/rebase 说明与测试。

### 4.3 建议（将来若要合）
- 保留 **pipeline = 感知/选择/执行 lane**，**freefall = 多轮 planner lane**，不做 vendoring；用一个薄适配层互通：
  1. OCR：把 `integ/ocr.py` 那个未提交的 `SKYDIVE_PEEK` 补丁提交（或直接调用 pipeline `native.ocr_file / native.ocr_region`），免费拿到 daemon 2.3× OCR 与 region 增量；
  2. 执行：freefall `LocalElementExecutor` 的 dry-run 后端换成 pipeline `Executor`（`bin/skydive_cg`，TCC 已对本机 helper 授权）→ freefall `--live` 可落地；
  3. 流感知：freefall `OcrTableStore`/demand OCR 换成 pipeline 增量门（`wait_change` 静态跳过 + 变化 bbox 只 OCR 区域）；
  4. grounder：两边 `/ground` 客户端只留一份（pipeline `GrounderClient` 或 freefall `LanGrounder`）；
  5. 入口统一（可选）：voice → 单步快选走 pipeline `StreamingSession`，多步任务规划走 freefall `Brain`，六时钟字段并入同一 JSONL。

---

## 5. 未做 / 风险 / 复现

**未做**
- 窗口级 SCStream 流（增量只覆盖主屏全屏；`source="window"` 仍原路径）；多显示器 / Retina 未测。
- 增量 OCR 直接走 daemon `ocr(from_stream=True)` 免 jpg 落盘/PIL 读（现在 capture 仍走 `capture_shot` jpg ~4–10 ms + 读图）；省 ~10 ms 级别。
- region merge 与 AX 元素混合（缓存含 AX 时改走全屏 OCR / AX-first）；Qwen/VLM 路由下的增量未单测（rule 已覆盖）。
- voice 桥不接 TTS/聊天回复；`--mic` 无硬件可测（0 输入设备）；partial speculative prefill 未接。
- freefall 不并（原因/建议见 §4）；其 `ocr.py` 未提交补丁未动（非本轮文件）。

**风险**
- 增量默认关；打开后静态步 see→click 受 `incremental_timeout_ms` 支配（800 ms 默认），需按场景调小或接受长轮询。
- 共享桌面上任何屏幕变化都会触发一次 changed（region/full OCR），静态 0-OCR 步数依赖桌面安静度。
- live bench 用两篇 RTF TextEdit 文档做「两屏」；`results/fixtures/wire_big_note*.rtf` 与 `wire_incremental*.json` 留在 results/ 供复核。

**复现**
```bash
cd ~/claude-code/scratch/pipeline
.venv/bin/python tests/test_smoke.py                        # 8/8 PASS
SKYDIVE_PEEK=1 SKYDIVE_PEEK_FROM_STREAM=1 SKYDIVE_PEEK_SHOT_FMT=jpg SKYDIVE_SIMULATE=1 \
  ./bin/skydive bench --only incremental                    # synthetic + live real, ~70 s → results/wire_incremental.json
./bin/skydive_voice --wav ../voice/wav/wire_save_draft.wav \
  --source image:results/fixtures/synthetic/mail_compose.png --mode rule --json
SKYDIVE_PEEK=1 SKYDIVE_PEEK_FROM_STREAM=1 ./bin/skydive_voice --wav ../voice/wav/wire_open_calc.wav --source full --mode rule --json
./bin/skydive pick "Click the Save Draft button" --source image:results/fixtures/synthetic/mail_compose.png --mode rule --dry-run --confirm auto_approve --quiet
```