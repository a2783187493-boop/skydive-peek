// skydive-peek — resident macOS perception daemon (capture -> downscale -> Apple Vision OCR -> JSON).
//
// One warm process, spoken to over a Unix domain socket with newline-delimited JSON:
//   request : {"cmd": "ocr", ...}\n
//   response: {"ok": true, ...}\n
//
// Commands
//   ping      -> {ok, pong, pid, version, uptime_s, requests}
//   info      -> display / permission info (same keys as `skydive_native info`) + daemon stats
//   windows   -> {ok, windows:[{id,owner,name,pid,layer,x,y,w,h}]} (same shape as skydive_native windows)
//   shot      -> capture (full screen | region | window), optional downscale, save png/jpg
//   ocr       -> capture -> downscale(<=maxdim) -> Vision OCR -> {items(normalized), elements(pixel bbox)}
//   ocr_file  -> same OCR on an existing image file (CLI drop-in without process spawn)
//   shutdown  -> reply then exit
//
// Capture: CGWindowListCreateImage via dlsym (16-19 ms, deprecated but present on macOS 27.3),
//          falling back to SCScreenshotManager.captureImage (public API, ~50-59 ms).
// OCR:     VNRecognizeTextRequest .accurate, usesLanguageCorrection=false (matches skydive_native).
//
// Usage:
//   skydive-peek serve [--sock PATH] [--lock PATH] [--log PATH]
//   skydive-peek ping|stop|info|windows [--sock PATH]
//   skydive-peek request '<json>' [--sock PATH]
// Env: SKYDIVE_PEEK_SOCK, SKYDIVE_PEEK_LOCK, SKYDIVE_PEEK_LOG

import Foundation
import Vision
import CoreGraphics
import ImageIO
import AppKit
import ScreenCaptureKit
import CoreMedia
import CoreVideo
import CoreText
import ApplicationServices
import Darwin

let PEEK_VERSION = "1.1.0"

// ---------------------------------------------------------------- utilities
@inline(__always) func nowMs() -> Double { CFAbsoluteTimeGetCurrent() * 1000.0 }
func r1(_ x: Double) -> Double { (x * 10.0).rounded() / 10.0 }

func toDouble(_ v: Any?) -> Double? {
    if let d = v as? Double { return d }
    if let i = v as? Int { return Double(i) }
    if let n = v as? NSNumber { return n.doubleValue }
    if let s = v as? String { return Double(s) }
    return nil
}
func toInt(_ v: Any?) -> Int? {
    if let i = v as? Int { return i }
    if let d = v as? Double { return Int(d) }
    if let n = v as? NSNumber { return n.intValue }
    if let s = v as? String { return Int(s) }
    return nil
}
func toBool(_ v: Any?) -> Bool? {
    if let b = v as? Bool { return b }
    if let n = v as? NSNumber { return n.boolValue }
    if let s = v as? String { return ["1", "true", "yes", "on"].contains(s.lowercased()) }
    return nil
}

let logLock = NSLock()
var gLogPath: String? = nil
func logLine(_ s: String) {
    let ts = ISO8601DateFormatter().string(from: Date())
    let line = "[\(ts)] \(s)\n"
    logLock.lock()
    defer { logLock.unlock() }
    if let p = gLogPath, let fh = FileHandle(forWritingAtPath: p) ?? {
        FileManager.default.createFile(atPath: p, contents: nil); return FileHandle(forWritingAtPath: p)
    }() {
        fh.seekToEndOfFile(); fh.write(Data(line.utf8)); try? fh.close()
    } else {
        FileHandle.standardError.write(Data(line.utf8))
    }
}

func jsonLine(_ obj: Any) -> Data {
    if let d = try? JSONSerialization.data(withJSONObject: obj, options: []) { return d }
    return Data("{\"ok\":false,\"error\":\"json_encode_failed\"}".utf8)
}

// ---------------------------------------------------------------- capture
typealias CGWinCreateImageFn = @convention(c) (CGRect, UInt32, UInt32, UInt32) -> Unmanaged<CGImage>?
let cgWinCreateImage: CGWinCreateImageFn? = {
    guard let h = dlopen("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics", RTLD_LAZY),
          let sym = dlsym(h, "CGWindowListCreateImage") else { return nil }
    return unsafeBitCast(sym, to: CGWinCreateImageFn.self)
}()

// ScreenCaptureKit cache (public-API fallback / source="sc"). Guarded by workLock.
var scContent: SCShareableContent? = nil
var scDisplay: SCDisplay? = nil
var scDisplayFilter: SCContentFilter? = nil
var scDisplayCfg: SCStreamConfiguration? = nil

@discardableResult
func scWarm(force: Bool = false) -> Bool {
    if scContent != nil && !force { return true }
    let sem = DispatchSemaphore(value: 0)
    var ok = false
    Task {
        if let c = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true) {
            scContent = c
            let mainID = CGMainDisplayID()
            let d = c.displays.first(where: { $0.displayID == mainID }) ?? c.displays.first
            scDisplay = d
            if let d = d {
                let f = SCContentFilter(display: d, excludingWindows: [])
                let cfg = SCStreamConfiguration()
                cfg.width = d.width; cfg.height = d.height; cfg.showsCursor = false
                scDisplayFilter = f; scDisplayCfg = cfg
                ok = true
            }
        }
        sem.signal()
    }
    sem.wait()
    return ok
}

func captureDisplaySC() -> CGImage? {
    guard scWarm(), let f = scDisplayFilter, let cfg = scDisplayCfg else { return nil }
    let sem = DispatchSemaphore(value: 0)
    var img: CGImage? = nil
    Task {
        img = try? await SCScreenshotManager.captureImage(contentFilter: f, configuration: cfg)
        sem.signal()
    }
    sem.wait()
    return img
}

func captureWindowSC(_ wid: CGWindowID) -> CGImage? {
    var win: SCWindow? = nil
    for attempt in 0..<2 {
        if scWarm(force: attempt > 0), let c = scContent {
            win = c.windows.first(where: { $0.windowID == wid })
            if win != nil { break }
        }
    }
    guard let w = win else { return nil }
    let f = SCContentFilter(desktopIndependentWindow: w)
    let cfg = SCStreamConfiguration()
    cfg.width = max(1, Int(w.frame.width)); cfg.height = max(1, Int(w.frame.height)); cfg.showsCursor = false
    let sem = DispatchSemaphore(value: 0)
    var img: CGImage? = nil
    Task {
        img = try? await SCScreenshotManager.captureImage(contentFilter: f, configuration: cfg)
        sem.signal()
    }
    sem.wait()
    return img
}

/// Crop a full-display capture to `region` (global display points, top-left origin).
func cropToRegion(_ img: CGImage, _ region: CGRect) -> CGImage? {
    let db = CGDisplayBounds(CGMainDisplayID())
    let sx = Double(img.width) / max(1.0, Double(db.width))
    let sy = Double(img.height) / max(1.0, Double(db.height))
    var x = (Double(region.minX - db.minX)) * sx
    var y = (Double(region.minY - db.minY)) * sy
    var w = Double(region.width) * sx
    var h = Double(region.height) * sy
    // clamp into image
    x = max(0, min(x, Double(img.width)))
    y = max(0, min(y, Double(img.height)))
    w = max(1, min(w, Double(img.width) - x))
    h = max(1, min(h, Double(img.height) - y))
    let rect = CGRect(x: x.rounded(), y: y.rounded(), width: w.rounded(), height: h.rounded())
    return img.cropping(to: rect)
}

// ---------------------------------------------------------------- SCStream resident cache
// A long-lived ScreenCaptureKit SCStream on the main display. A dedicated serial queue receives
// CMSampleBuffers (~30 fps), copies each fresh (complete/started) image frame into our own BGRA
// buffer and runs a delta gate (96x54 grayscale thumb + 17x16 dHash + 16x9 tile mask; thresholds
// equal to pipeline FrameGate: hamming > 3 OR changed_ratio >= 0.004, pixel level 12).
// Consumers: shot/ocr with {"from_stream": true}; wait_change long-poll; stream status/control.
// Any failure / stale stream makes from_stream fall back to the existing CG / SCScreenshotManager
// capture path (and wait_change returns ok:false error=stream_unavailable so callers can fall back).
// Env: SKYDIVE_PEEK_STREAM (default 1; "0"/"false"/"off"/"no" disables)
//      SKYDIVE_PEEK_STREAM_MAXDIM (default 1280; <=0 = native pixel size)
//      SKYDIVE_PEEK_STREAM_FPS (default 30; 0 = native display refresh)
//      SKYDIVE_PEEK_STREAM_QUEUE (default 3)
//      SKYDIVE_PEEK_STREAM_STALE_MS (default 500)
//      SKYDIVE_PEEK_STREAM_STALE_STRICT ("1" => frame age alone decides staleness; default: a fresh
//          idle callback also proves the stream is live because SCK sends no image buffer while
//          the screen is static)
let STREAM_TW = 96, STREAM_TH = 54
let STREAM_HTW = 17, STREAM_HTH = 16
let STREAM_TILE_COLS = 16, STREAM_TILE_ROWS = 9
let STREAM_TILE_N = STREAM_TILE_COLS * STREAM_TILE_ROWS
let STREAM_TILE_WORDS = (STREAM_TILE_N + 63) / 64
let STREAM_GATE_HAMMING = 3
let STREAM_GATE_RATIO = 0.004
let STREAM_GATE_LEVEL = 12

@inline(__always) func unixMs() -> Double { Date().timeIntervalSince1970 * 1000.0 }
func r4(_ x: Double) -> Double { (x * 10000.0).rounded() / 10000.0 }

@inline(__always) func streamLumaAt(_ row: UnsafeRawPointer, _ off: Int) -> Int {
    let b = Int(row.load(fromByteOffset: off, as: UInt8.self))
    let g = Int(row.load(fromByteOffset: off + 1, as: UInt8.self))
    let r = Int(row.load(fromByteOffset: off + 2, as: UInt8.self))
    return (77 * r + 150 * g + 29 * b + 128) >> 8
}

/// 4x4 point-sampled box-average grayscale thumbnail straight from a locked BGRA buffer.
func streamGrayThumb(_ base: UnsafeRawPointer, _ bpr: Int, _ w: Int, _ h: Int,
                     _ outW: Int, _ outH: Int, _ out: inout [UInt8]) {
    let n = 4
    let denom = n * n
    for oy in 0..<outH {
        let y0 = oy * h / outH
        let y1 = max(y0 + 1, (oy + 1) * h / outH)
        let dy = y1 - y0
        for ox in 0..<outW {
            let x0 = ox * w / outW
            let x1 = max(x0 + 1, (ox + 1) * w / outW)
            let dx = x1 - x0
            var sum = 0
            for sy in 0..<n {
                let yy = y0 + (sy * 2 + 1) * dy / (2 * n)
                let row = base + yy * bpr
                for sx in 0..<n {
                    let xx = x0 + (sx * 2 + 1) * dx / (2 * n)
                    sum += streamLumaAt(row, xx * 4)
                }
            }
            out[oy * outW + ox] = UInt8(min(255, sum / denom))
        }
    }
}

func streamBuildDHash(_ ht: [UInt8]) -> [UInt64] {
    var words = [UInt64](repeating: 0, count: 4)
    var bit = 0
    for r in 0..<STREAM_HTH {
        for c in 0..<(STREAM_HTW - 1) {
            if ht[r * STREAM_HTW + c] > ht[r * STREAM_HTW + c + 1] {
                words[bit >> 6] |= (UInt64(1) << UInt64(bit & 63))
            }
            bit += 1
        }
    }
    return words
}

func streamHamming(_ a: [UInt64], _ b: [UInt64]) -> Int {
    var d = 0
    for i in 0..<min(a.count, b.count) { d += (a[i] ^ b[i]).nonzeroBitCount }
    return d
}

struct StreamDelta {
    var thumb: [UInt8]
    var hash: [UInt64]
    var ratio: Double
    var hamming: Int
    var passed: Bool
    var reason: String
    var tiles: Int
    var bbox: [Int]?
    var mask: [UInt64]
}

func computeStreamDelta(_ base: UnsafeRawPointer, _ bpr: Int, _ w: Int, _ h: Int, prev: StreamDelta?,
                        gateHamming: Int, gateRatio: Double, gateLevel: Int) -> StreamDelta {
    var thumb = [UInt8](repeating: 0, count: STREAM_TW * STREAM_TH)
    var ht = [UInt8](repeating: 0, count: STREAM_HTW * STREAM_HTH)
    streamGrayThumb(base, bpr, w, h, STREAM_TW, STREAM_TH, &thumb)
    streamGrayThumb(base, bpr, w, h, STREAM_HTW, STREAM_HTH, &ht)
    let words = streamBuildDHash(ht)
    var mask = [UInt64](repeating: 0, count: STREAM_TILE_WORDS)
    guard let p = prev else {
        return StreamDelta(thumb: thumb, hash: words, ratio: 0, hamming: 0, passed: true,
                           reason: "first", tiles: 0, bbox: nil, mask: mask)
    }
    var changed = 0
    var tileChanged = [Int](repeating: 0, count: STREAM_TILE_N)
    let cw = STREAM_TW / STREAM_TILE_COLS   // 6
    let ch = STREAM_TH / STREAM_TILE_ROWS   // 6
    thumb.withUnsafeBufferPointer { cur in
        p.thumb.withUnsafeBufferPointer { old in
            for i in 0..<(STREAM_TW * STREAM_TH) {
                let d = Int(cur[i]) - Int(old[i])
                if d > gateLevel || d < -gateLevel {
                    changed += 1
                    let cx = i % STREAM_TW, cy = i / STREAM_TW
                    tileChanged[(cy / ch) * STREAM_TILE_COLS + (cx / cw)] += 1
                }
            }
        }
    }
    let ratio = Double(changed) / Double(STREAM_TW * STREAM_TH)
    let hd = streamHamming(words, p.hash)
    var tCnt = 0
    var minTx = STREAM_TILE_COLS, minTy = STREAM_TILE_ROWS, maxTx = -1, maxTy = -1
    for ty in 0..<STREAM_TILE_ROWS {
        for tx in 0..<STREAM_TILE_COLS {
            let ti = ty * STREAM_TILE_COLS + tx
            if tileChanged[ti] >= 2 {
                tCnt += 1
                mask[ti >> 6] |= (UInt64(1) << UInt64(ti & 63))
                minTx = min(minTx, tx); maxTx = max(maxTx, tx)
                minTy = min(minTy, ty); maxTy = max(maxTy, ty)
            }
        }
    }
    var bbox: [Int]? = nil
    if tCnt > 0 {
        bbox = [minTx * w / STREAM_TILE_COLS, minTy * h / STREAM_TILE_ROWS,
                (maxTx + 1) * w / STREAM_TILE_COLS, (maxTy + 1) * h / STREAM_TILE_ROWS]
    }
    let passHash = hd > gateHamming
    let passPix = ratio >= gateRatio
    let passed = passHash || passPix
    let reason = passHash ? "changed_hash" : (passPix ? "changed_pixels" : "unchanged")
    return StreamDelta(thumb: thumb, hash: words, ratio: ratio, hamming: hd, passed: passed,
                       reason: reason, tiles: tCnt, bbox: bbox, mask: mask)
}

@inline(__always) func tileBitGet(_ m: [UInt64], _ i: Int) -> Bool {
    i >= 0 && i < STREAM_TILE_N && ((m[i >> 6] >> UInt64(i & 63)) & 1) == 1
}

func tileTilesIntersect(_ a: [UInt64], _ b: [UInt64]) -> Bool {
    for i in 0..<min(a.count, b.count) where (a[i] & b[i]) != 0 { return true }
    return false
}

func tileBBoxPx(_ mask: [UInt64], _ w: Int, _ h: Int) -> [Int]? {
    guard w > 0, h > 0 else { return nil }
    var minTx = STREAM_TILE_COLS, minTy = STREAM_TILE_ROWS, maxTx = -1, maxTy = -1
    for ty in 0..<STREAM_TILE_ROWS {
        for tx in 0..<STREAM_TILE_COLS where tileBitGet(mask, ty * STREAM_TILE_COLS + tx) {
            minTx = min(minTx, tx); maxTx = max(maxTx, tx)
            minTy = min(minTy, ty); maxTy = max(maxTy, ty)
        }
    }
    if maxTx < 0 { return nil }
    return [minTx * w / STREAM_TILE_COLS, minTy * h / STREAM_TILE_ROWS,
            (maxTx + 1) * w / STREAM_TILE_COLS, (maxTy + 1) * h / STREAM_TILE_ROWS]
}

/// Tile mask of the 16x9 grid cells overlapping `region` (display logical points).
func tileMaskForRegion(_ region: CGRect, disp: CGRect, w: Int, h: Int) -> [UInt64] {
    var mask = [UInt64](repeating: 0, count: STREAM_TILE_WORDS)
    guard w > 0, h > 0, disp.width > 0, disp.height > 0 else { return mask }
    let sx = Double(w) / Double(disp.width), sy = Double(h) / Double(disp.height)
    let x0 = max(0.0, min(Double(w), (Double(region.minX) - Double(disp.minX)) * sx))
    let y0 = max(0.0, min(Double(h), (Double(region.minY) - Double(disp.minY)) * sy))
    let x1 = max(0.0, min(Double(w), (Double(region.maxX) - Double(disp.minX)) * sx))
    let y1 = max(0.0, min(Double(h), (Double(region.maxY) - Double(disp.minY)) * sy))
    if x1 <= x0 || y1 <= y0 { return mask }
    let c0 = max(0, min(STREAM_TILE_COLS - 1, Int(floor(x0 * Double(STREAM_TILE_COLS) / Double(w)))))
    let c1 = max(0, min(STREAM_TILE_COLS - 1, Int(floor((x1 - 0.0001) * Double(STREAM_TILE_COLS) / Double(w)))))
    let r0 = max(0, min(STREAM_TILE_ROWS - 1, Int(floor(y0 * Double(STREAM_TILE_ROWS) / Double(h)))))
    let r1 = max(0, min(STREAM_TILE_ROWS - 1, Int(floor((y1 - 0.0001) * Double(STREAM_TILE_ROWS) / Double(h)))))
    for ty in r0...r1 {
        for tx in c0...c1 {
            let ti = ty * STREAM_TILE_COLS + tx
            mask[ti >> 6] |= (UInt64(1) << UInt64(ti & 63))
        }
    }
    return mask
}

func makeBGRAImage(_ data: Data, w: Int, h: Int, bpr: Int) -> CGImage? {
    guard w > 0, h > 0, bpr >= w * 4, data.count >= bpr * h,
          let provider = CGDataProvider(data: data as CFData) else { return nil }
    let info = CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue)
    return CGImage(width: w, height: h, bitsPerComponent: 8, bitsPerPixel: 32, bytesPerRow: bpr,
                   space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: info,
                   provider: provider, decode: nil, shouldInterpolate: false, intent: .defaultIntent)
}

final class SCStreamCache: NSObject, SCStreamOutput, SCStreamDelegate {
    static let shared = SCStreamCache()

    let sampleQueue = DispatchQueue(label: "skydive.peek.sck.sample", qos: .userInteractive)
    let cond = NSCondition()

    // config (immutable after init)
    let enabled: Bool
    let maxDim: Int
    let targetFPS: Double
    let queueDepth: Int
    let staleMs: Double
    let strictStale: Bool

    // protected by cond
    var running = false
    var manualStop = false
    var stream: SCStream? = nil
    var streamStartedUnixMs = 0.0
    var targetW = 0, targetH = 0
    var dispBounds = CGRect.zero
    var lastError: String? = nil
    var restartAttempts = 0

    // latest image frame (full-frame BGRA copy)
    var frameBuf: [UInt8] = []
    var frameW = 0, frameH = 0, frameBpr = 0
    var frameUnixMs = 0.0
    var frameSeq = 0
    var lastCallbackUnixMs = 0.0
    var hasFrame: Bool { frameW > 0 && frameH > 0 }

    // delta / change events
    var gen = 0
    var lastChangeMask: [UInt64] = [UInt64](repeating: 0, count: STREAM_TILE_WORDS)
    var lastChangeW = 0, lastChangeH = 0
    var lastChangeUnixMs = 0.0
    var lastChangeSeq = 0
    var lastChangeReason = ""
    var lastChangeHamming = 0
    var lastChangeRatio = 0.0
    var lastChangeTiles = 0
    var lastChangeBBoxPx: [Int]? = nil

    // stats
    var nCallbacks = 0, nComplete = 0, nStarted = 0, nIdle = 0, nOther = 0
    var nImageFrames = 0, nPassed = 0, nSkipped = 0, nLockFail = 0, nFirst = 0
    var lastLockMs = 0.0, lastComputeMs = 0.0

    // scratch owned exclusively by sampleQueue
    private var workBuf: [UInt8] = []
    private var prevDelta: StreamDelta? = nil

    override init() {
        let env = ProcessInfo.processInfo.environment
        func envInt(_ k: String, _ d: Int) -> Int { if let s = env[k], let v = Int(s) { return v }; return d }
        func envDouble(_ k: String, _ d: Double) -> Double { if let s = env[k], let v = Double(s) { return v }; return d }
        func envBool(_ k: String, _ d: Bool) -> Bool {
            guard let s = env[k]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() else { return d }
            return !["0", "false", "off", "no", ""].contains(s)
        }
        enabled = envBool("SKYDIVE_PEEK_STREAM", true)
        maxDim = envInt("SKYDIVE_PEEK_STREAM_MAXDIM", 1280)
        targetFPS = envDouble("SKYDIVE_PEEK_STREAM_FPS", 30.0)
        queueDepth = max(1, envInt("SKYDIVE_PEEK_STREAM_QUEUE", 3))
        staleMs = max(50.0, envDouble("SKYDIVE_PEEK_STREAM_STALE_MS", 500.0))
        strictStale = envBool("SKYDIVE_PEEK_STREAM_STALE_STRICT", false)
        super.init()
    }

    // ------------------------------------------------------------ stream delegate / output
    func stream(_ stream: SCStream, didStopWithError error: Error) {
        let msg = "\(error)"
        cond.lock()
        if self.stream !== stream { cond.unlock(); return }   // stale callback from a replaced stream
        self.stream = nil
        running = false
        let manual = manualStop
        if !manual { lastError = "stopped: \(msg)" }
        cond.broadcast()
        cond.unlock()
        logLine("sck stream stopped: \(msg) (manual=\(manual))")
        if !manual { scheduleRestart(afterMs: 500.0) }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        let tRecv = unixMs()
        var statusRaw = -1
        if let atts = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
           let a = atts.first {
            if let n = a[.status] as? NSNumber { statusRaw = n.intValue }
            else if let i = a[.status] as? Int { statusRaw = i }
        }
        guard let imageBuf = CMSampleBufferGetImageBuffer(sampleBuffer), statusRaw == 0 || statusRaw == 4 else {
            // idle / blank / suspended / stopped / no image buffer: heartbeat only, zero pixel cost
            cond.lock()
            nCallbacks += 1
            lastCallbackUnixMs = tRecv
            if statusRaw == 1 { nIdle += 1 } else { nOther += 1 }
            cond.unlock()
            return
        }
        let pw = CVPixelBufferGetWidth(imageBuf)
        let ph = CVPixelBufferGetHeight(imageBuf)
        let pbpr = CVPixelBufferGetBytesPerRow(imageBuf)
        let tLock0 = nowMs()
        let lk = CVPixelBufferLockBaseAddress(imageBuf, .readOnly)
        let lockMs = nowMs() - tLock0
        var dOut: StreamDelta? = nil
        var computeMs = 0.0
        var hadPrev = false
        if lk == kCVReturnSuccess, let base = CVPixelBufferGetBaseAddress(imageBuf), pw > 0, ph > 0, pbpr >= pw * 4 {
            let baseRaw = UnsafeRawPointer(base)
            let total = pbpr * ph
            if workBuf.count < total { workBuf = [UInt8](repeating: 0, count: total) }
            let tC0 = nowMs()
            workBuf.withUnsafeMutableBytes { dst in
                guard let d = dst.baseAddress else { return }
                for y in 0..<ph { memcpy(d + y * pbpr, baseRaw + y * pbpr, pbpr) }
            }
            CVPixelBufferUnlockBaseAddress(imageBuf, .readOnly)
            hadPrev = (prevDelta != nil)
            let d = workBuf.withUnsafeBufferPointer { p in
                computeStreamDelta(p.baseAddress!, pbpr, pw, ph, prev: prevDelta,
                                   gateHamming: STREAM_GATE_HAMMING, gateRatio: STREAM_GATE_RATIO,
                                   gateLevel: STREAM_GATE_LEVEL)
            }
            computeMs = nowMs() - tC0
            prevDelta = d
            dOut = d
        } else {
            if lk == kCVReturnSuccess { CVPixelBufferUnlockBaseAddress(imageBuf, .readOnly) }
        }
        cond.lock()
        nCallbacks += 1
        lastCallbackUnixMs = tRecv
        if statusRaw == 0 { nComplete += 1 } else if statusRaw == 4 { nStarted += 1 } else { nOther += 1 }
        guard let d = dOut else {
            nLockFail += 1
            cond.unlock()
            return
        }
        // swap the freshly written workBuf in as the published frame; the old published buffer
        // becomes our scratch for the next frame (both arrays uniquely referenced -> no copy)
        let oldFrame = frameBuf
        frameBuf = workBuf
        workBuf = oldFrame
        frameW = pw; frameH = ph; frameBpr = pbpr
        frameUnixMs = tRecv
        frameSeq += 1
        nImageFrames += 1
        lastLockMs = lockMs
        lastComputeMs = computeMs
        if !hadPrev {
            nFirst += 1
        } else if d.passed {
            gen += 1
            nPassed += 1
            lastChangeMask = d.mask
            lastChangeW = pw; lastChangeH = ph
            lastChangeUnixMs = tRecv
            lastChangeSeq = frameSeq
            lastChangeReason = d.reason
            lastChangeHamming = d.hamming
            lastChangeRatio = d.ratio
            lastChangeTiles = d.tiles
            lastChangeBBoxPx = d.bbox
            cond.broadcast()
        } else {
            nSkipped += 1
        }
        cond.unlock()
    }

    // ------------------------------------------------------------ start / stop / restart
    @discardableResult
    func start() -> Bool {
        cond.lock()
        if running { cond.unlock(); return true }
        manualStop = false
        cond.unlock()
        let sem = DispatchSemaphore(value: 0)
        var ok = false
        var errMsg: String? = nil
        Task {
            var created: SCStream? = nil
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
                let mainID = CGMainDisplayID()
                guard let d = content.displays.first(where: { $0.displayID == mainID }) ?? content.displays.first else {
                    throw NSError(domain: "skydive.peek.sck", code: 1,
                                  userInfo: [NSLocalizedDescriptionKey: "no display in SCShareableContent"])
                }
                let filter = SCContentFilter(display: d, excludingWindows: [])
                let pps = Double(filter.pointPixelScale)
                let fullW = max(1, Int((Double(d.width) * pps).rounded()))
                let fullH = max(1, Int((Double(d.height) * pps).rounded()))
                var cw = fullW, ch = fullH
                if self.maxDim > 0 && max(fullW, fullH) > self.maxDim {
                    let s = Double(self.maxDim) / Double(max(fullW, fullH))
                    cw = max(1, Int((Double(fullW) * s).rounded()))
                    ch = max(1, Int((Double(fullH) * s).rounded()))
                }
                let cfg = SCStreamConfiguration()
                cfg.width = cw; cfg.height = ch
                if self.targetFPS > 0 {
                    cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(Int(self.targetFPS.rounded())))
                } else {
                    cfg.minimumFrameInterval = CMTime.zero
                }
                cfg.pixelFormat = kCVPixelFormatType_32BGRA
                cfg.queueDepth = self.queueDepth
                cfg.showsCursor = false
                cfg.capturesAudio = false
                cfg.scalesToFit = false
                cfg.shouldBeOpaque = true
                if #available(macOS 14.0, *) { cfg.captureResolution = .best }
                let s = SCStream(filter: filter, configuration: cfg, delegate: self)
                created = s
                try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: self.sampleQueue)
                self.cond.lock()
                self.stream = s
                self.targetW = cw; self.targetH = ch
                self.dispBounds = CGDisplayBounds(mainID)
                self.streamStartedUnixMs = unixMs()
                self.cond.unlock()
                try await s.startCapture()
                self.cond.lock()
                self.running = true
                self.lastError = nil
                self.restartAttempts = 0
                self.cond.broadcast()
                self.cond.unlock()
                ok = true
            } catch {
                errMsg = "\(error)"
                self.cond.lock()
                if created != nil && self.stream === created { self.stream = nil }
                self.running = false
                self.lastError = errMsg
                self.cond.broadcast()
                self.cond.unlock()
            }
            sem.signal()
        }
        let w = sem.wait(timeout: .now() + 8.0)
        if w == .timedOut && !ok { errMsg = "start_timeout" }
        cond.lock()
        let info = "ok=\(ok) target=\(targetW)x\(targetH) fps=\(targetFPS) q=\(queueDepth) err=\(errMsg ?? "-")"
        cond.unlock()
        logLine("sck stream start \(info)")
        return ok
    }

    @discardableResult
    func stop() -> Bool {
        cond.lock()
        manualStop = true
        let s = stream
        stream = nil
        running = false
        cond.broadcast()
        cond.unlock()
        if let st = s {
            let sem = DispatchSemaphore(value: 0)
            Task {
                try? await st.stopCapture()
                sem.signal()
            }
            _ = sem.wait(timeout: .now() + 3.0)
            logLine("sck stream stopped manually")
        }
        return true
    }

    func scheduleRestart(afterMs: Double) {
        cond.lock()
        if manualStop || !enabled || restartAttempts >= 5 {
            cond.unlock()
            return
        }
        restartAttempts += 1
        let attempt = restartAttempts
        cond.unlock()
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + afterMs / 1000.0) { [weak self] in
            guard let self = self else { return }
            self.cond.lock()
            let skip = !self.enabled || self.manualStop || self.running
            self.cond.unlock()
            if skip { return }
            logLine("sck stream restart attempt \(attempt)")
            let ok = self.start()
            if !ok {
                self.scheduleRestart(afterMs: min(8000.0, 500.0 * Double(1 << min(attempt, 4))))
            }
        }
    }

    // ------------------------------------------------------------ consumers
    struct StreamFrame {
        var image: CGImage?
        var reason: String?
        var meta: [String: Any]
    }

    /// Snapshot of the latest cached frame (optional logical-point region crop).
    /// Returns image == nil with `reason` when the stream is disabled / down / has no frame / stale.
    func fetchFrame(region: CGRect?) -> StreamFrame {
        cond.lock()
        let now = unixMs()
        var meta: [String: Any] = [
            "stream_running": running,
            "stream_target_w": targetW, "stream_target_h": targetH,
        ]
        func fail(_ why: String, _ err: String? = nil) -> StreamFrame {
            meta["stream_fallback"] = why
            if let e = err { meta["stream_error"] = e }
            cond.unlock()
            return StreamFrame(image: nil, reason: why, meta: meta)
        }
        if !enabled { return fail("stream_disabled") }
        if !hasFrame {
            return fail(running ? "no_frame_yet" : "not_running", lastError)
        }
        let frameAge = now - frameUnixMs
        let cbAge = lastCallbackUnixMs > 0 ? now - lastCallbackUnixMs : Double.infinity
        let stale = strictStale ? (frameAge > staleMs) : (frameAge > staleMs && cbAge > staleMs)
        meta["frame_age_ms"] = r1(frameAge)
        meta["last_callback_age_ms"] = cbAge.isFinite ? r1(cbAge) as Any : NSNull()
        meta["frame_ts_ms"] = r1(frameUnixMs)
        meta["frame_seq"] = frameSeq
        meta["stream_gen"] = gen
        meta["stream_w"] = frameW
        meta["stream_h"] = frameH
        meta["stale_ms"] = staleMs
        if !running { return fail("not_running", lastError) }
        if stale { return fail("frame_too_old") }
        let data = Data(frameBuf)
        let w = frameW, h = frameH, bpr = frameBpr
        cond.unlock()
        guard let img0 = makeBGRAImage(data, w: w, h: h, bpr: bpr) else {
            meta["stream_fallback"] = "cgimage_failed"
            return StreamFrame(image: nil, reason: "cgimage_failed", meta: meta)
        }
        var img = img0
        if let reg = region {
            if let c = cropToRegion(img, reg) {
                img = c
            } else {
                meta["stream_fallback"] = "region_crop_failed"
                return StreamFrame(image: nil, reason: "region_crop_failed", meta: meta)
            }
        }
        return StreamFrame(image: img, reason: nil, meta: meta)
    }

    func status() -> [String: Any] {
        cond.lock()
        let now = unixMs()
        let fa = hasFrame ? now - frameUnixMs : -1.0
        let ca = lastCallbackUnixMs > 0 ? now - lastCallbackUnixMs : -1.0
        let stale = hasFrame && (strictStale ? fa > staleMs : (fa > staleMs && ca > staleMs))
        let w = frameW, h = frameH
        let db = dispBounds
        let errVal: Any = lastError ?? NSNull()
        let tsVal: Any = frameUnixMs > 0 ? r1(frameUnixMs) : NSNull()
        let startedVal: Any = streamStartedUnixMs > 0 ? r1(streamStartedUnixMs) : NSNull()
        var lastChangeVal: Any = NSNull()
        if lastChangeSeq > 0 {
            let cw = lastChangeW, ch = lastChangeH
            let sx = cw > 0 ? Double(db.width) / Double(cw) : 1.0
            let sy = ch > 0 ? Double(db.height) / Double(ch) : 1.0
            var bboxLogical: Any = NSNull()
            var regionXYWH: Any = NSNull()
            if let bb = lastChangeBBoxPx {
                let lx0 = Double(db.minX) + Double(bb[0]) * sx
                let ly0 = Double(db.minY) + Double(bb[1]) * sy
                let lx1 = Double(db.minX) + Double(bb[2]) * sx
                let ly1 = Double(db.minY) + Double(bb[3]) * sy
                bboxLogical = [r1(lx0), r1(ly0), r1(lx1), r1(ly1)]
                regionXYWH = [r1(lx0), r1(ly0), r1(lx1 - lx0), r1(ly1 - ly0)]
            }
            var lc: [String: Any] = [
                "gen": gen,
                "age_ms": r1(max(0.0, now - lastChangeUnixMs)),
                "ts_ms": r1(lastChangeUnixMs),
                "frame_seq": lastChangeSeq,
                "reason": lastChangeReason,
                "hamming": lastChangeHamming,
                "ratio": r4(lastChangeRatio),
                "tiles": lastChangeTiles,
                "bbox_px": lastChangeBBoxPx.map { $0 as Any } ?? NSNull(),
                "bbox_logical": bboxLogical,
                "region": regionXYWH,
                "w": cw, "h": ch,
            ]
            lc["bbox_px"] = lastChangeBBoxPx.map { $0 as Any } ?? NSNull()
            lastChangeVal = lc
        }
        let d: [String: Any] = [
            "enabled": enabled,
            "running": running,
            "manual_stop": manualStop,
            "target_w": targetW, "target_h": targetH,
            "target_fps": targetFPS, "queue_depth": queueDepth,
            "maxdim_env": maxDim, "stale_ms": staleMs, "strict_stale": strictStale,
            "gen": gen,
            "has_frame": hasFrame,
            "frame_seq": frameSeq,
            "frame_w": w, "frame_h": h,
            "frame_age_ms": r1(fa),
            "last_callback_age_ms": r1(ca),
            "frame_ts_ms": tsVal,
            "stale": stale,
            "display_w": r1(Double(db.width)), "display_h": r1(Double(db.height)),
            "logical_w": r1(Double(db.width)), "logical_h": r1(Double(db.height)),
            "frames_total": nCallbacks, "complete": nComplete, "started": nStarted,
            "idle": nIdle, "other": nOther,
            "image_frames": nImageFrames, "first_frames": nFirst,
            "passed": nPassed, "skipped": nSkipped, "lock_fail": nLockFail,
            "last_change": lastChangeVal,
            "error": errVal,
            "restart_attempts": restartAttempts,
            "stream_started_ts_ms": startedVal,
            "last_lock_ms": r1(lastLockMs), "last_compute_ms": r1(lastComputeMs),
        ]
        cond.unlock()
        return d
    }

    // ------------------------------------------------------------ wait_change helpers (cond held)
    func changeEventResponse(sinceGen: Int?, region: CGRect?, regionMask: [UInt64]?,
                             pad: Double, elapsedMs: Double, immediate: Bool, genReset: Bool) -> [String: Any] {
        var mask = lastChangeMask
        if let rm = regionMask {
            var m = [UInt64](repeating: 0, count: STREAM_TILE_WORDS)
            for i in 0..<STREAM_TILE_WORDS { m[i] = lastChangeMask[i] & rm[i] }
            mask = m
        }
        let w = lastChangeW, h = lastChangeH
        let bboxPx: [Int]? = tileBBoxPx(mask, w, h)
        let db = dispBounds
        let sx = w > 0 ? Double(db.width) / Double(w) : 1.0
        let sy = h > 0 ? Double(db.height) / Double(h) : 1.0
        var bboxLogical: [Double]? = nil
        var regionXYWH: [Double]? = nil
        if let bb = bboxPx {
            var lx0 = Double(db.minX) + Double(bb[0]) * sx - pad
            var ly0 = Double(db.minY) + Double(bb[1]) * sy - pad
            var lx1 = Double(db.minX) + Double(bb[2]) * sx + pad
            var ly1 = Double(db.minY) + Double(bb[3]) * sy + pad
            if let reg = region {
                lx0 = max(lx0, Double(reg.minX)); ly0 = max(ly0, Double(reg.minY))
                lx1 = min(lx1, Double(reg.maxX)); ly1 = min(ly1, Double(reg.maxY))
            }
            lx0 = max(lx0, Double(db.minX)); ly0 = max(ly0, Double(db.minY))
            lx1 = min(lx1, Double(db.maxX)); ly1 = min(ly1, Double(db.maxY))
            if lx1 > lx0 && ly1 > ly0 {
                bboxLogical = [r1(lx0), r1(ly0), r1(lx1), r1(ly1)]
                regionXYWH = [r1(lx0), r1(ly0), r1(lx1 - lx0), r1(ly1 - ly0)]
            }
        }
        if regionXYWH == nil {
            if let reg = region {
                bboxLogical = [r1(Double(reg.minX)), r1(Double(reg.minY)), r1(Double(reg.maxX)), r1(Double(reg.maxY))]
                regionXYWH = [r1(Double(reg.minX)), r1(Double(reg.minY)), r1(Double(reg.width)), r1(Double(reg.height))]
            } else {
                bboxLogical = [r1(Double(db.minX)), r1(Double(db.minY)), r1(Double(db.maxX)), r1(Double(db.maxY))]
                regionXYWH = [r1(Double(db.minX)), r1(Double(db.minY)), r1(Double(db.width)), r1(Double(db.height))]
            }
        }
        let now = unixMs()
        let sinceVal: Any = sinceGen.map { $0 as Any } ?? NSNull()
        let d: [String: Any] = [
            "ok": true, "cmd": "wait_change",
            "changed": true, "timed_out": false, "timeout": false,
            "immediate": immediate, "gen_reset": genReset,
            "gen": gen, "since_gen": sinceVal,
            "frame_ts_ms": r1(lastChangeUnixMs),
            "frame_age_ms": r1(max(0.0, now - lastChangeUnixMs)),
            "frame_seq": lastChangeSeq,
            "reason": lastChangeReason,
            "hamming": lastChangeHamming,
            "ratio": r4(lastChangeRatio),
            "tiles": lastChangeTiles,
            "bbox_px": bboxPx.map { $0 as Any } ?? NSNull(),
            "bbox_logical": bboxLogical.map { $0 as Any } ?? NSNull(),
            "region": regionXYWH.map { $0 as Any } ?? NSNull(),
            "w": w, "h": h,
            "logical_w": r1(Double(db.width)), "logical_h": r1(Double(db.height)),
            "elapsed_ms": r1(elapsedMs),
            "stream_running": true,
        ]
        return d
    }

    func timeoutResponse(sinceGen: Int?, timeoutMs: Int, elapsedMs: Double, genReset: Bool) -> [String: Any] {
        let now = unixMs()
        let db = dispBounds
        let sinceVal: Any = sinceGen.map { $0 as Any } ?? NSNull()
        let fa = hasFrame ? max(0.0, now - lastCallbackUnixMs) : -1.0
        return [
            "ok": true, "cmd": "wait_change",
            "changed": false, "timed_out": true, "timeout": true,
            "gen_reset": genReset,
            "gen": gen, "since_gen": sinceVal,
            "timeout_ms": timeoutMs,
            "elapsed_ms": r1(elapsedMs),
            "frame_age_ms": hasFrame ? r1(max(0.0, now - frameUnixMs)) : -1.0,
            "last_callback_age_ms": r1(fa),
            "frame_seq": frameSeq,
            "w": frameW, "h": frameH,
            "logical_w": r1(Double(db.width)), "logical_h": r1(Double(db.height)),
            "stream_running": running,
        ]
    }
}

func handleWaitChange(_ req: [String: Any]) -> [String: Any] {
    let t0 = nowMs()
    let timeoutMs = max(0, min(300_000, toInt(req["timeout_ms"]) ?? 2000))
    let sinceGenIn = toInt(req["since_gen"])
    let region = parseRegion(req["region"])
    let pad = max(0.0, toDouble(req["pad"]) ?? 0.0)
    let c = SCStreamCache.shared

    func streamErr(_ why: String, _ extra: [String: Any] = [:]) -> [String: Any] {
        var d: [String: Any] = ["ok": false, "cmd": "wait_change", "changed": false,
                               "timed_out": false, "timeout": false, "error": why,
                               "stream_running": c.running,
                               "elapsed_ms": r1(nowMs() - t0)]
        for (k, v) in extra { d[k] = v }
        return d
    }

    c.cond.lock()
    defer { c.cond.unlock() }
    if !c.enabled { return streamErr("stream_disabled") }
    if !c.running {
        let e: Any = c.lastError ?? NSNull()
        return streamErr("stream_unavailable", ["stream_error": e])
    }
    // wait for the very first frame if needed (counts against the timeout)
    if !c.hasFrame {
        let fdl = Date(timeIntervalSinceNow: Double(timeoutMs) / 1000.0)
        while !c.hasFrame {
            if !c.running {
                let e: Any = c.lastError ?? NSNull()
                return streamErr("stream_unavailable", ["stream_error": e])
            }
            if !c.cond.wait(until: fdl) && !c.hasFrame {
                if nowMs() - t0 >= Double(timeoutMs) {
                    return c.timeoutResponse(sinceGen: sinceGenIn, timeoutMs: timeoutMs,
                                             elapsedMs: nowMs() - t0, genReset: false)
                }
            }
        }
    }
    var regionMask: [UInt64]? = nil
    if let reg = region {
        regionMask = tileMaskForRegion(reg, disp: c.dispBounds, w: c.frameW, h: c.frameH)
    }
    let curGen = c.gen
    var baseline = curGen
    var immediate = false
    var genReset = false
    if let sg = sinceGenIn {
        if sg < curGen {
            if let rm = regionMask {
                immediate = tileTilesIntersect(c.lastChangeMask, rm)
            } else {
                immediate = true
            }
            if !immediate { baseline = curGen }
        } else if sg == curGen {
            baseline = curGen
        } else {
            baseline = curGen
            genReset = true
        }
    }
    if immediate {
        return c.changeEventResponse(sinceGen: sinceGenIn, region: region, regionMask: regionMask,
                                     pad: pad, elapsedMs: nowMs() - t0, immediate: true, genReset: false)
    }
    let deadline = nowMs() + Double(timeoutMs)
    while true {
        if !c.running {
            let e: Any = c.lastError ?? NSNull()
            return streamErr("stream_stopped", ["stream_error": e, "gen": c.gen,
                                                "since_gen": sinceGenIn.map { $0 as Any } ?? NSNull()])
        }
        if c.gen != baseline {
            if let rm = regionMask {
                if tileTilesIntersect(c.lastChangeMask, rm) {
                    return c.changeEventResponse(sinceGen: sinceGenIn, region: region, regionMask: regionMask,
                                                 pad: pad, elapsedMs: nowMs() - t0, immediate: false, genReset: genReset)
                }
                baseline = c.gen   // change happened outside the watched region; keep waiting
            } else {
                return c.changeEventResponse(sinceGen: sinceGenIn, region: region, regionMask: regionMask,
                                             pad: pad, elapsedMs: nowMs() - t0, immediate: false, genReset: genReset)
            }
        }
        let remain = deadline - nowMs()
        if remain <= 0 {
            return c.timeoutResponse(sinceGen: sinceGenIn, timeoutMs: timeoutMs,
                                     elapsedMs: nowMs() - t0, genReset: genReset)
        }
        _ = c.cond.wait(until: Date(timeIntervalSinceNow: remain / 1000.0))
    }
}

func handleStreamCmd(_ req: [String: Any]) -> [String: Any] {
    let action = ((req["action"] as? String) ?? "status").lowercased()
    let c = SCStreamCache.shared
    var extra: [String: Any] = [:]
    switch action {
    case "status":
        break
    case "start":
        if !c.enabled { return errResp("stream", "stream_disabled", extra: ["enabled": false]) }
        let ok = c.start()
        extra["action"] = "start"; extra["start_ok"] = ok
    case "stop":
        _ = c.stop()
        extra["action"] = "stop"
    case "restart":
        if !c.enabled { return errResp("stream", "stream_disabled", extra: ["enabled": false]) }
        _ = c.stop()
        usleep(120_000)
        let ok = c.start()
        extra["action"] = "restart"; extra["start_ok"] = ok
    default:
        return errResp("stream", "unknown action '\(action)'", extra: ["actions": ["status", "start", "stop", "restart"]])
    }
    var d = c.status()
    d["ok"] = true
    d["cmd"] = "stream"
    for (k, v) in extra { d[k] = v }
    return d
}

struct CapResult { var image: CGImage?; var ms: Double; var source: String; var err: String? }

/// source: "auto" (CG first, SC fallback) | "cg" | "sc"
func capture(region: CGRect?, windowID: CGWindowID?, source: String) -> CapResult {
    let t0 = nowMs()
    let forcedSC = (source == "sc")
    let forcedCG = (source == "cg")
    let db = CGDisplayBounds(CGMainDisplayID())

    if !forcedSC, let fn = cgWinCreateImage {
        var im: CGImage? = nil
        if let wid = windowID, wid != 0 {
            if let u = fn(CGRect.null, 8 /* IncludingWindow */, UInt32(wid), 1 /* BoundsIgnoreFraming */) {
                im = u.takeRetainedValue()
            }
        } else {
            if let u = fn(db, 1 /* OnScreenOnly */, 0, 1) { im = u.takeRetainedValue() }
        }
        if let im = im {
            if let reg = region, windowID == nil || windowID == 0 {
                if let c = cropToRegion(im, reg) {
                    return CapResult(image: c, ms: nowMs() - t0, source: "cg", err: nil)
                }
                return CapResult(image: nil, ms: nowMs() - t0, source: "cg", err: "cg_crop_failed")
            }
            return CapResult(image: im, ms: nowMs() - t0, source: "cg", err: nil)
        }
        if forcedCG { return CapResult(image: nil, ms: nowMs() - t0, source: "cg", err: "cg_failed") }
    }

    // ScreenCaptureKit path
    var im: CGImage? = nil
    if let wid = windowID, wid != 0 {
        im = captureWindowSC(wid)
    } else {
        im = captureDisplaySC()
        if let full = im, let reg = region {
            if let c = cropToRegion(full, reg) { im = c } else { im = nil }
        }
    }
    if let im = im { return CapResult(image: im, ms: nowMs() - t0, source: "sc", err: nil) }
    return CapResult(image: nil, ms: nowMs() - t0, source: "sc", err: "capture_failed")
}

func windowBounds(_ wid: CGWindowID) -> (Double, Double)? {
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else { return nil }
    for w in list {
        if (toInt(w[kCGWindowNumber as String]) ?? -1) == Int(wid),
           let b = w[kCGWindowBounds as String] as? [String: Any] {
            let ww = toDouble(b["Width"]) ?? 0, hh = toDouble(b["Height"]) ?? 0
            if ww > 0 && hh > 0 { return (ww, hh) }
        }
    }
    return nil
}

func listWindows() -> [[String: Any]] {
    var out: [[String: Any]] = []
    if let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] {
        for w in list {
            let bounds = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
            out.append([
                "id": toInt(w[kCGWindowNumber as String]) ?? 0,
                "owner": w[kCGWindowOwnerName as String] as? String ?? "",
                "name": w[kCGWindowName as String] as? String ?? "",
                "pid": toInt(w[kCGWindowOwnerPID as String]) ?? 0,
                "layer": toInt(w[kCGWindowLayer as String]) ?? 0,
                "x": toDouble(bounds["X"]) ?? 0,
                "y": toDouble(bounds["Y"]) ?? 0,
                "w": toDouble(bounds["Width"]) ?? 0,
                "h": toDouble(bounds["Height"]) ?? 0,
            ])
        }
    }
    return out
}

// ---------------------------------------------------------------- imaging
func downscale(_ img: CGImage, maxDim: Int) -> CGImage {
    let w = img.width, h = img.height
    let m = max(w, h)
    if maxDim <= 0 || m <= maxDim { return img }
    let s = Double(maxDim) / Double(m)
    let nw = max(1, Int(round(Double(w) * s))), nh = max(1, Int(round(Double(h) * s)))
    guard let ctx = CGContext(data: nil, width: nw, height: nh, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpaceCreateDeviceRGB(),
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return img }
    ctx.interpolationQuality = .medium
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: nw, height: nh))
    return ctx.makeImage() ?? img
}

func loadCGImage(_ path: String) -> CGImage? {
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil) else { return nil }
    return CGImageSourceCreateImageAtIndex(src, 0, nil)
}

func saveImage(_ img: CGImage, path: String, fmt: String, quality: Double) -> (Bool, Int, String?) {
    let parent = (path as NSString).deletingLastPathComponent
    if !parent.isEmpty {
        try? FileManager.default.createDirectory(atPath: parent, withIntermediateDirectories: true)
    }
    let isJpg = (fmt == "jpg" || fmt == "jpeg")
    let uti = (isJpg ? "public.jpeg" : "public.png") as CFString
    guard let dest = CGImageDestinationCreateWithURL(URL(fileURLWithPath: path) as CFURL, uti, 1, nil) else {
        return (false, 0, "dest_create_failed")
    }
    var props: [CFString: Any] = [:]
    if isJpg { props[kCGImageDestinationLossyCompressionQuality] = quality }
    CGImageDestinationAddImage(dest, img, props as CFDictionary)
    guard CGImageDestinationFinalize(dest) else { return (false, 0, "finalize_failed") }
    let attrs = try? FileManager.default.attributesOfItem(atPath: path)
    let bytes = (attrs?[.size] as? Int) ?? 0
    return (true, bytes, nil)
}

// ---------------------------------------------------------------- OCR
func langsFrom(_ s: String?) -> [String] {
    let raw = (s ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    switch raw.lowercased() {
    case "", "default", "auto": return ["en-US", "zh-Hans"]
    case "en", "en-us", "english": return ["en-US"]
    case "zh", "zh-hans", "zh-cn", "chinese": return ["zh-Hans", "en-US"]
    default:
        let parts = raw.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        return parts.isEmpty ? ["en-US", "zh-Hans"] : parts
    }
}

struct OcrOut { var items: [[String: Any]]; var ms: Double; var error: String? }

func visionOCR(_ img: CGImage, langs: [String], fast: Bool, minH: Float, correction: Bool) -> OcrOut {
    let t0 = nowMs()
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = fast ? .fast : .accurate
    req.usesLanguageCorrection = correction
    req.recognitionLanguages = langs
    req.minimumTextHeight = minH
    let handler = VNImageRequestHandler(cgImage: img, options: [:])
    do { try handler.perform([req]) } catch {
        return OcrOut(items: [], ms: nowMs() - t0, error: "vision: \(error)")
    }
    var out: [[String: Any]] = []
    for obs in (req.results ?? []) {
        guard let c = obs.topCandidates(1).first else { continue }
        let bb = obs.boundingBox
        out.append([
            "text": c.string,
            "conf": Double(c.confidence),
            "x": Double(bb.origin.x),
            "y": 1.0 - Double(bb.origin.y + bb.size.height),
            "w": Double(bb.size.width),
            "h": Double(bb.size.height),
        ])
    }
    return OcrOut(items: out, ms: nowMs() - t0, error: nil)
}

/// Pixel-space element table: bbox = [x, y, w, h] in the *captured image* pixels (origin top-left).
func pixelElements(_ items: [[String: Any]], ow: Int, oh: Int) -> [[String: Any]] {
    let W = Double(ow), H = Double(oh)
    return items.map { it in
        let x = (it["x"] as? Double ?? 0) * W
        let y = (it["y"] as? Double ?? 0) * H
        let w = (it["w"] as? Double ?? 0) * W
        let h = (it["h"] as? Double ?? 0) * H
        return ["text": it["text"] ?? "", "conf": it["conf"] ?? 0.0,
                "bbox": [r1(x), r1(y), r1(w), r1(h)]]
    }
}

// ---------------------------------------------------------------- info
func displayInfo() -> [String: Any] {
    let main = CGMainDisplayID()
    let b = CGDisplayBounds(main)
    let mode = CGDisplayCopyDisplayMode(main)
    var scale = 1.0
    if let s = NSScreen.main { scale = Double(s.backingScaleFactor) }
    var front = ""
    var frontPid = 0
    if let app = NSWorkspace.shared.frontmostApplication {
        front = app.localizedName ?? ""
        frontPid = Int(app.processIdentifier)
    }
    return [
        "width": Double(b.size.width), "height": Double(b.size.height),
        "pixel_width": mode?.pixelWidth ?? 0, "pixel_height": mode?.pixelHeight ?? 0,
        "scale": scale,
        "ax_trusted": AXIsProcessTrusted(),
        "screen_capture": CGPreflightScreenCaptureAccess(),
        "post_event": CGPreflightPostEventAccess(),
        "frontmost": front, "frontmost_pid": frontPid,
    ]
}

// ---------------------------------------------------------------- request handling
var workLock = NSLock()
let gStartedAt = Date()
var gSockPath = "/tmp/skydive_peek.sock"
var gLockPath = "/tmp/skydive_peek.lock"
var gStopRequested = false
var gWarmMs: Double = -1.0
var gStats: [String: Any] = ["requests": 0, "ocr": 0, "ocr_file": 0, "shots": 0, "errors": 0]

func bump(_ key: String) {
    gStats[key] = ((gStats[key] as? Int) ?? 0) + 1
}

func parseRegion(_ v: Any?) -> CGRect? {
    if let a = v as? [Any], a.count == 4,
       let x = toDouble(a[0]), let y = toDouble(a[1]), let w = toDouble(a[2]), let h = toDouble(a[3]), w > 0, h > 0 {
        return CGRect(x: x, y: y, width: w, height: h)
    }
    if let d = v as? [String: Any],
       let x = toDouble(d["x"]), let y = toDouble(d["y"]), let w = toDouble(d["w"]), let h = toDouble(d["h"]), w > 0, h > 0 {
        return CGRect(x: x, y: y, width: w, height: h)
    }
    return nil
}

func logicalSizeForCapture(windowID: CGWindowID?, region: CGRect?, img: CGImage) -> (Double, Double) {
    if let wid = windowID, wid != 0 {
        if let wb = windowBounds(wid) { return wb }
        return (Double(img.width), Double(img.height))
    }
    let db = CGDisplayBounds(CGMainDisplayID())
    if let reg = region { return (Double(reg.width), Double(reg.height)) }
    return (Double(db.width), Double(db.height))
}

func errResp(_ cmd: String, _ msg: String, extra: [String: Any] = [:]) -> [String: Any] {
    var d: [String: Any] = ["ok": false, "cmd": cmd, "error": msg]
    for (k, v) in extra { d[k] = v }
    return d
}

func parseOcrParams(_ req: [String: Any]) -> (maxdim: Int, langs: [String], fast: Bool, minH: Float, corr: Bool) {
    let maxdim = toInt(req["maxdim"]) ?? 1280
    let langs = langsFrom(req["lang"] as? String)
    let fast = toBool(req["fast"]) ?? false
    let minH = Float(toDouble(req["minh"]) ?? 0.006)
    let corr = toBool(req["correction"]) ?? false
    return (maxdim, langs, fast, minH, corr)
}

struct CaptureSel {
    var cap: CapResult
    var wantStream: Bool
    var usedStream: Bool
    var streamMeta: [String: Any]?
}

/// Capture for one request. With {"from_stream": true} the latest SCStream cached frame is used
/// (source "stream"); if the stream is disabled/unavailable/stale it silently falls back to the
/// regular CG / SCScreenshotManager capture path and reports why in `stream_fallback`.
func captureWithOptionalStream(req: [String: Any], region: CGRect?, windowID: CGWindowID?,
                               source: String) -> CaptureSel {
    let wantStream = toBool(req["from_stream"]) ?? false
    if !wantStream {
        return CaptureSel(cap: capture(region: region, windowID: windowID, source: source),
                          wantStream: false, usedStream: false, streamMeta: nil)
    }
    if let wid = windowID, wid != 0 {
        return CaptureSel(cap: capture(region: region, windowID: windowID, source: source),
                          wantStream: true, usedStream: false,
                          streamMeta: ["stream_fallback": "window_not_supported"])
    }
    let tS = nowMs()
    let sf = SCStreamCache.shared.fetchFrame(region: region)
    if let img = sf.image {
        return CaptureSel(cap: CapResult(image: img, ms: nowMs() - tS, source: "stream", err: nil),
                          wantStream: true, usedStream: true, streamMeta: sf.meta)
    }
    var meta = sf.meta
    if meta["stream_fallback"] == nil { meta["stream_fallback"] = sf.reason ?? "unknown" }
    return CaptureSel(cap: capture(region: region, windowID: windowID, source: source),
                      wantStream: true, usedStream: false, streamMeta: meta)
}

func addStreamFields(_ resp: inout [String: Any], _ sel: CaptureSel) {
    guard sel.wantStream else { return }
    resp["from_stream_requested"] = true
    resp["from_stream_used"] = sel.usedStream
    if let sm = sel.streamMeta {
        for (k, v) in sm { resp[k] = v }
    }
}

func handleOcr(_ req: [String: Any]) -> [String: Any] {
    let tAll = nowMs()
    let source = (req["source"] as? String) ?? "auto"
    let windowID = toInt(req["window"]).map { CGWindowID(UInt32($0)) }
    let region = parseRegion(req["region"])
    let sel = captureWithOptionalStream(req: req, region: region, windowID: windowID, source: source)
    let cap = sel.cap
    guard let img = cap.image else {
        var e = errResp("ocr", cap.err ?? "capture_failed", extra: ["capture_ms": r1(cap.ms), "source_used": cap.source,
                                                                    "total_ms": r1(nowMs() - tAll)])
        addStreamFields(&e, sel)
        return e
    }
    let p = parseOcrParams(req)
    let td = nowMs()
    let small = p.maxdim > 0 ? downscale(img, maxDim: p.maxdim) : img
    let downMs = nowMs() - td
    let r = visionOCR(small, langs: p.langs, fast: p.fast, minH: p.minH, correction: p.corr)
    let total = nowMs() - tAll
    let (lw, lh) = logicalSizeForCapture(windowID: windowID, region: region, img: img)
    var resp: [String: Any] = [
        "ok": r.error == nil, "cmd": "ocr",
        "w": small.width, "h": small.height, "ow": img.width, "oh": img.height,
        "logical_w": r1(lw), "logical_h": r1(lh),
        "ms": r1(total), "total_ms": r1(total),
        "capture_ms": r1(cap.ms), "downscale_ms": r1(downMs), "ocr_ms": r1(r.ms),
        "source_used": cap.source, "lang": p.langs, "fast": p.fast,
        "items": r.items, "elements": pixelElements(r.items, ow: img.width, oh: img.height),
    ]
    if let e = r.error { resp["error"] = e }
    addStreamFields(&resp, sel)
    bump("ocr"); bump("requests")
    gStats["last_ocr_ms"] = r1(total)
    gStats["last_capture_ms"] = r1(cap.ms)
    gStats["last_breakdown"] = ["capture_ms": r1(cap.ms), "downscale_ms": r1(downMs), "ocr_ms": r1(r.ms)]
    return resp
}

func handleOcrFile(_ req: [String: Any]) -> [String: Any] {
    let tAll = nowMs()
    let path = (req["path"] as? String) ?? ""
    let tL = nowMs()
    guard let full = loadCGImage(path) else {
        return errResp("ocr_file", "cannot load \(path)", extra: ["ms": 0, "items": [], "elements": []])
    }
    let loadMs = nowMs() - tL
    let p = parseOcrParams(req)
    let td = nowMs()
    let small = p.maxdim > 0 ? downscale(full, maxDim: p.maxdim) : full
    let downMs = nowMs() - td
    let r = visionOCR(small, langs: p.langs, fast: p.fast, minH: p.minH, correction: p.corr)
    let total = nowMs() - tAll
    var resp: [String: Any] = [
        "ok": r.error == nil, "cmd": "ocr_file",
        "w": small.width, "h": small.height, "ow": full.width, "oh": full.height,
        "ms": r1(total), "total_ms": r1(total),
        "load_ms": r1(loadMs), "downscale_ms": r1(downMs), "ocr_ms": r1(r.ms),
        "lang": p.langs, "fast": p.fast,
        "items": r.items, "elements": pixelElements(r.items, ow: full.width, oh: full.height),
    ]
    if let e = r.error { resp["error"] = e }
    bump("ocr_file"); bump("requests")
    gStats["last_ocr_ms"] = r1(total)
    gStats["last_breakdown"] = ["load_ms": r1(loadMs), "downscale_ms": r1(downMs), "ocr_ms": r1(r.ms)]
    return resp
}

func handleShot(_ req: [String: Any]) -> [String: Any] {
    let tAll = nowMs()
    let source = (req["source"] as? String) ?? "auto"
    let windowID = toInt(req["window"]).map { CGWindowID(UInt32($0)) }
    let region = parseRegion(req["region"])
    let sel = captureWithOptionalStream(req: req, region: region, windowID: windowID, source: source)
    let cap = sel.cap
    guard let img = cap.image else {
        var e = errResp("shot", cap.err ?? "capture_failed", extra: ["capture_ms": r1(cap.ms), "total_ms": r1(nowMs() - tAll)])
        addStreamFields(&e, sel)
        return e
    }
    var outImg = img
    var downMs = 0.0
    let maxdim = toInt(req["maxdim"]) ?? 0
    if maxdim > 0 {
        let td = nowMs()
        outImg = downscale(img, maxDim: maxdim)
        downMs = nowMs() - td
    }
    let fmt = ((req["fmt"] as? String) ?? "png").lowercased()
    let ext = (fmt == "jpg" || fmt == "jpeg") ? "jpg" : "png"
    var path = (req["path"] as? String) ?? ""
    if path.isEmpty {
        let dir = (req["dir"] as? String) ?? "/tmp/skydive_peek_shots"
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        path = "\(dir)/shot_\(Int(Date().timeIntervalSince1970 * 1000)).\(ext)"
    }
    let quality = toDouble(req["quality"]) ?? 0.9
    let tS = nowMs()
    let (ok, bytes, err) = saveImage(outImg, path: path, fmt: fmt, quality: quality)
    let saveMs = nowMs() - tS
    let total = nowMs() - tAll
    let (lw, lh) = logicalSizeForCapture(windowID: windowID, region: region, img: img)
    bump("shots"); bump("requests")
    gStats["last_shot_ms"] = r1(total)
    if !ok {
        var e = errResp("shot", err ?? "save_failed", extra: ["path": path, "capture_ms": r1(cap.ms), "save_ms": r1(saveMs)])
        addStreamFields(&e, sel)
        return e
    }
    var resp: [String: Any] = [
        "ok": true, "cmd": "shot", "path": path, "fmt": ext, "bytes": bytes,
        "w": outImg.width, "h": outImg.height, "ow": img.width, "oh": img.height,
        "logical_w": r1(lw), "logical_h": r1(lh),
        "ms": r1(total), "total_ms": r1(total),
        "capture_ms": r1(cap.ms), "downscale_ms": r1(downMs), "save_ms": r1(saveMs),
        "source_used": cap.source,
    ]
    addStreamFields(&resp, sel)
    return resp
}

func handleInfo() -> [String: Any] {
    var d = displayInfo()
    d["ok"] = true
    d["cmd"] = "info"
    d["pid"] = Int(getpid())
    d["version"] = PEEK_VERSION
    d["sock"] = gSockPath
    d["uptime_s"] = r1(Date().timeIntervalSince(gStartedAt))
    d["warm_ms"] = r1(gWarmMs)
    d["cg_available"] = cgWinCreateImage != nil
    d["sc_warm"] = scContent != nil
    let sst = SCStreamCache.shared.status()
    d["stream"] = sst
    d["stream_running"] = (sst["running"] as? Bool) ?? false
    d["stats"] = gStats
    bump("requests")
    return d
}

/// Process a raw request line. Caller must NOT hold workLock.
func processLine(_ line: Data) -> [String: Any] {
    var parsed: Any? = nil
    do { parsed = try JSONSerialization.jsonObject(with: line, options: []) } catch {
        return ["ok": false, "error": "bad_json"]
    }
    guard let req = parsed as? [String: Any] else { return ["ok": false, "error": "bad_request"] }
    let cmd = (req["cmd"] as? String) ?? ""
    // wait_change is a long-poll: it must NOT hold workLock (other clients keep working while waiting)
    if cmd == "wait_change" {
        workLock.lock()
        bump("requests"); bump("wait_change")
        workLock.unlock()
        return handleWaitChange(req)
    }
    workLock.lock()
    defer { workLock.unlock() }
    switch cmd {
    case "ping":
        bump("requests")
        return ["ok": true, "pong": true, "cmd": "ping", "pid": Int(getpid()), "version": PEEK_VERSION,
                "uptime_s": r1(Date().timeIntervalSince(gStartedAt)),
                "requests": (gStats["requests"] as? Int) ?? 0]
    case "info":
        return handleInfo()
    case "windows":
        bump("requests")
        return ["ok": true, "cmd": "windows", "windows": listWindows()]
    case "shot":
        return handleShot(req)
    case "ocr":
        return handleOcr(req)
    case "ocr_file":
        return handleOcrFile(req)
    case "stream":
        bump("requests")
        return handleStreamCmd(req)
    case "wait_change":
        return handleWaitChange(req)
    case "shutdown", "stop":
        bump("requests")
        gStopRequested = true
        _ = SCStreamCache.shared.stop()
        return ["ok": true, "cmd": "shutdown", "stopping": true, "pid": Int(getpid())]
    default:
        bump("errors")
        return ["ok": false, "error": "unknown cmd '\(cmd)'",
                "commands": ["ping", "info", "windows", "shot", "ocr", "ocr_file", "stream", "wait_change", "shutdown"]]
    }
}

// ---------------------------------------------------------------- unix socket server
func sendAll(_ fd: Int32, _ data: Data) {
    data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
        guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return }
        var sent = 0
        let n = data.count
        while sent < n {
            let k = send(fd, base + sent, n - sent, 0)
            if k <= 0 {
                if errno == EINTR { continue }
                break
            }
            sent += k
        }
    }
}

func handleClient(_ cfd: Int32) {
    defer { close(cfd) }
    var buf = Data()
    var tmp = [UInt8](repeating: 0, count: 65536)
    while true {
        let n = recv(cfd, &tmp, tmp.count, 0)
        if n <= 0 { break }
        buf.append(contentsOf: tmp[0..<n])
        while let nl = buf.firstIndex(of: 0x0A) {
            let lineData = buf.subdata(in: buf.startIndex..<nl)
            buf.removeFirst(nl + 1 - buf.startIndex + 0)   // drop through the newline
            if lineData.isEmpty { continue }
            let resp = processLine(lineData)
            var out = jsonLine(resp)
            out.append(0x0A)
            sendAll(cfd, out)
            if gStopRequested {
                close(cfd)
                unlink(gSockPath)
                logLine("shutdown requested")
                usleep(30_000)
                exit(0)
            }
        }
    }
}

func makeClientAddr(_ sockPath: String) -> sockaddr_un {
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(sockPath.utf8.prefix(103))
    withUnsafeMutableBytes(of: &addr.sun_path) { dst in
        for (i, b) in bytes.enumerated() { dst[i] = b }
        dst[bytes.count] = 0
    }
    return addr
}

func connectUnix(_ sockPath: String, timeoutMs: Int32 = 20000) -> Int32? {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    if fd < 0 { return nil }
    var tv = timeval(tv_sec: Int(timeoutMs / 1000), tv_usec: Int32((timeoutMs % 1000) * 1000))
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
    var addr = makeClientAddr(sockPath)
    let r = withUnsafePointer(to: &addr) { p in
        p.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    if r != 0 { close(fd); return nil }
    return fd
}

/// One request/response over a fresh connection (used by CLI subcommands).
func swiftRequest(_ sockPath: String, _ reqObj: [String: Any]) -> [String: Any]? {
    guard let fd = connectUnix(sockPath) else { return nil }
    defer { close(fd) }
    var line = jsonLine(reqObj); line.append(0x0A)
    sendAll(fd, line)
    var buf = Data()
    var tmp = [UInt8](repeating: 0, count: 65536)
    while true {
        if let nl = buf.firstIndex(of: 0x0A) {
            let d = buf.subdata(in: buf.startIndex..<nl)
            return (try? JSONSerialization.jsonObject(with: d, options: [])) as? [String: Any]
        }
        let n = recv(fd, &tmp, tmp.count, 0)
        if n <= 0 { break }
        buf.append(contentsOf: tmp[0..<n])
    }
    if let d = try? JSONSerialization.jsonObject(with: buf, options: []) as? [String: Any] { return d }
    return nil
}

func printJSON(_ obj: Any) {
    if let d = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]) {
        FileHandle.standardOutput.write(d); FileHandle.standardOutput.write(Data("\n".utf8))
    }
}

func warmUp(doVision: Bool) -> Double {
    let t0 = nowMs()
    _ = displayInfo()
    // warm capture path (CG first; also confirms Screen Recording permission)
    _ = capture(region: nil, windowID: nil, source: "auto")
    // warm SCScreenshotManager content cache (public fallback)
    _ = scWarm()
    if doVision {
        // IMPORTANT: warm up with a *text* image. A blank/tiny image sends Vision down a
        // ~55 s one-time detector-initialization path on this host (measured), while a text
        // image warms in ~0.3-1.2 s.
        let w = 640, h = 120
        if let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                               space: CGColorSpaceCreateDeviceRGB(),
                               bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) {
            ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
            ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
            let attrs: [NSAttributedString.Key: Any] = [
                .font: NSFont.systemFont(ofSize: 42), .foregroundColor: NSColor.black,
            ]
            let line = CTLineCreateWithAttributedString(NSAttributedString(string: "Hello world 123 Save Cancel", attributes: attrs))
            ctx.textPosition = CGPoint(x: 12, y: 40)
            CTLineDraw(line, ctx)
            if let img = ctx.makeImage() {
                _ = visionOCR(img, langs: ["en-US"], fast: false, minH: 0.006, correction: false)
            }
        }
    }
    return nowMs() - t0
}

var gSignalSources: [DispatchSourceSignal] = []

func runServe(sockPath: String, lockPath: String, logPath: String?, doWarm: Bool) -> Never {
    gSockPath = sockPath
    gLockPath = lockPath
    gLogPath = logPath
    signal(SIGPIPE, SIG_IGN)

    // ---- single-instance lock (flock; released by the kernel if the process dies)
    let lfd = open(lockPath, O_CREAT | O_RDWR, 0o644)
    if lfd < 0 {
        FileHandle.standardError.write(Data("skydive-peek: cannot open lock \(lockPath) errno=\(errno)\n".utf8)); exit(1)
    }
    if flock(lfd, LOCK_EX | LOCK_NB) != 0 {
        print("{\"status\":\"already_running\",\"sock\":\"\(sockPath)\"}")
        exit(0)
    }
    ftruncate(lfd, 0)
    let pidStr = "\(getpid())\n"
    _ = pidStr.withCString { write(lfd, $0, strlen($0)) }

    // ---- socket
    unlink(sockPath)
    let sfd = socket(AF_UNIX, SOCK_STREAM, 0)
    if sfd < 0 { FileHandle.standardError.write(Data("skydive-peek: socket() failed errno=\(errno)\n".utf8)); exit(1) }
    var addr = makeClientAddr(sockPath)
    let br = withUnsafePointer(to: &addr) { p in
        p.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(sfd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    if br != 0 {
        FileHandle.standardError.write(Data("skydive-peek: bind(\(sockPath)) failed errno=\(errno)\n".utf8)); exit(1)
    }
    chmod(sockPath, 0o666)
    if listen(sfd, 64) != 0 {
        FileHandle.standardError.write(Data("skydive-peek: listen failed errno=\(errno)\n".utf8)); exit(1)
    }

    // ---- clean shutdown on SIGTERM/SIGINT
    signal(SIGTERM, SIG_IGN); signal(SIGINT, SIG_IGN)
    let sigQ = DispatchQueue(label: "skydive-peek.sig")
    for sig in [SIGTERM, SIGINT] {
        let src = DispatchSource.makeSignalSource(signal: sig, queue: sigQ)
        src.setEventHandler {
            unlink(sockPath)
            _ = SCStreamCache.shared.stop()
            logLine("signal \(sig) -> exit")
            exit(0)
        }
        src.resume()
        gSignalSources.append(src)
    }

    // ---- warm-up (Vision models, capture path, SC content)
    if doWarm {
        gWarmMs = warmUp(doVision: true)
        logLine("warm-up \(r1(gWarmMs))ms (cg_available=\(cgWinCreateImage != nil) sc=\(scContent != nil) screen_capture=\(CGPreflightScreenCaptureAccess()))")
    }
    // ---- resident SCStream frame cache (default on; SKYDIVE_PEEK_STREAM=0 disables)
    if SCStreamCache.shared.enabled {
        let tS0 = nowMs()
        let ok = SCStreamCache.shared.start()
        let st = SCStreamCache.shared.status()
        logLine("sck stream \(ok ? "started" : "start_failed") target=\(st["target_w"] ?? 0)x\(st["target_h"] ?? 0) maxdim=\(SCStreamCache.shared.maxDim) fps=\(SCStreamCache.shared.targetFPS) elapsed=\(r1(nowMs() - tS0))ms err=\(st["error"] ?? NSNull())")
    } else {
        logLine("sck stream disabled (SKYDIVE_PEEK_STREAM=0)")
    }
    logLine("serving pid=\(getpid()) sock=\(sockPath) version=\(PEEK_VERSION)")
    print("{\"status\":\"serving\",\"pid\":\(getpid()),\"sock\":\"\(sockPath)\"}")
    fflush(stdout)

    // ---- accept loop (main thread)
    while true {
        let cfd = accept(sfd, nil, nil)
        if cfd < 0 {
            if errno == EINTR { continue }
            break
        }
        DispatchQueue.global(qos: .userInitiated).async { handleClient(cfd) }
    }
    exit(0)
}

// ---------------------------------------------------------------- CLI
func usage() -> Never {
    print("""
    skydive-peek \(PEEK_VERSION) — resident capture + Vision OCR daemon
    usage:
      skydive-peek serve [--sock PATH] [--lock PATH] [--log PATH] [--no-warm]
      skydive-peek ping|stop|info|windows [--sock PATH]
      skydive-peek request '<json>' [--sock PATH]
      skydive-peek ocr [--region x,y,w,h] [--window ID] [--lang en|zh|auto|en-US,zh-Hans] [--maxdim N] [--fast] [--source auto|cg|sc] [--from-stream] [--sock PATH]
      skydive-peek shot [--path P] [--fmt png|jpg] [--maxdim N] [--region x,y,w,h] [--window ID] [--source auto|cg|sc] [--from-stream] [--sock PATH]
      skydive-peek version
    extra JSON cmds: stream {action:status|start|stop|restart}; wait_change {timeout_ms, since_gen?, region?, pad?}
    env: SKYDIVE_PEEK_SOCK (default /tmp/skydive_peek.sock), SKYDIVE_PEEK_LOCK, SKYDIVE_PEEK_LOG
         SKYDIVE_PEEK_STREAM=0 disables the SCStream cache (default on); SKYDIVE_PEEK_STREAM_MAXDIM=1280
    """)
    exit(2)
}

func optValue(_ args: [String], _ name: String) -> String? {
    if let i = args.firstIndex(of: name), i + 1 < args.count { return args[i + 1] }
    return nil
}

let argv = Array(CommandLine.arguments.dropFirst())
let env = ProcessInfo.processInfo.environment
let defaultSock = env["SKYDIVE_PEEK_SOCK"] ?? "/tmp/skydive_peek.sock"
let defaultLock = env["SKYDIVE_PEEK_LOCK"] ?? "/tmp/skydive_peek.lock"
let defaultLog = env["SKYDIVE_PEEK_LOG"] ?? "/tmp/skydive_peek.log"

guard let cmd = argv.first else { usage() }
let rest = Array(argv.dropFirst())
let sockPath = optValue(rest, "--sock") ?? defaultSock

switch cmd {
case "serve":
    runServe(sockPath: sockPath,
             lockPath: optValue(rest, "--lock") ?? defaultLock,
             logPath: optValue(rest, "--log") ?? defaultLog,
             doWarm: !rest.contains("--no-warm"))
case "ping":
    if let r = swiftRequest(sockPath, ["cmd": "ping"]) { printJSON(r); exit(r["ok"] as? Bool == true ? 0 : 1) }
    print("{\"ok\":false,\"error\":\"no_response_or_not_running\",\"sock\":\"\(sockPath)\"}"); exit(1)
case "stop":
    if let r = swiftRequest(sockPath, ["cmd": "shutdown"]) { printJSON(r); exit(0) }
    print("{\"ok\":false,\"error\":\"no_response_or_not_running\",\"sock\":\"\(sockPath)\"}"); exit(1)
case "info":
    if let r = swiftRequest(sockPath, ["cmd": "info"]) { printJSON(r); exit(r["ok"] as? Bool == true ? 0 : 1) }
    print("{\"ok\":false,\"error\":\"no_response_or_not_running\",\"sock\":\"\(sockPath)\"}"); exit(1)
case "windows":
    if let r = swiftRequest(sockPath, ["cmd": "windows"]) { printJSON(r); exit(0) }
    print("{\"ok\":false,\"error\":\"no_response_or_not_running\",\"sock\":\"\(sockPath)\"}"); exit(1)
case "request":
    guard let raw = rest.first(where: { !$0.hasPrefix("--") }),
          let req = (try? JSONSerialization.jsonObject(with: Data(raw.utf8), options: [])) as? [String: Any] else { usage() }
    if let r = swiftRequest(sockPath, req) { printJSON(r); exit(r["ok"] as? Bool == true ? 0 : 1) }
    print("{\"ok\":false,\"error\":\"no_response_or_not_running\",\"sock\":\"\(sockPath)\"}"); exit(1)
case "ocr", "shot":
    var req: [String: Any] = ["cmd": cmd]
    if let v = optValue(rest, "--region") {
        let a = v.split(separator: ",").compactMap { Double($0) }
        if a.count == 4 { req["region"] = a }
    }
    if let v = optValue(rest, "--window"), let i = Int(v) { req["window"] = i }
    if let v = optValue(rest, "--lang") { req["lang"] = v }
    if let v = optValue(rest, "--maxdim"), let i = Int(v) { req["maxdim"] = i }
    if let v = optValue(rest, "--source") { req["source"] = v }
    if let v = optValue(rest, "--path") { req["path"] = v }
    if let v = optValue(rest, "--fmt") { req["fmt"] = v }
    if rest.contains("--from-stream") { req["from_stream"] = true }
    if rest.contains("--fast") { req["fast"] = true }
    let jsonOnly = rest.contains("--json")
    if let r = swiftRequest(sockPath, req) {
        if jsonOnly || !(r["ok"] as? Bool == true) { printJSON(r); exit(r["ok"] as? Bool == true ? 0 : 1) }
        if cmd == "ocr" {
            let items = (r["items"] as? [[String: Any]]) ?? []
            print("ok=true w=\(r["w"] ?? 0) h=\(r["h"] ?? 0) ow=\(r["ow"] ?? 0) oh=\(r["oh"] ?? 0) capture_ms=\(r["capture_ms"] ?? 0) downscale_ms=\(r["downscale_ms"] ?? 0) ocr_ms=\(r["ocr_ms"] ?? 0) total_ms=\(r["total_ms"] ?? 0) source=\(r["source_used"] ?? "?") items=\(items.count)")
            for it in items.prefix(40) {
                print("  \"\(it["text"] ?? "")\" conf=\(it["conf"] ?? 0) xywh=[\(it["x"] ?? 0), \(it["y"] ?? 0), \(it["w"] ?? 0), \(it["h"] ?? 0)]")
            }
        } else {
            print("ok=true path=\(r["path"] ?? "") w=\(r["w"] ?? 0) h=\(r["h"] ?? 0) capture_ms=\(r["capture_ms"] ?? 0) downscale_ms=\(r["downscale_ms"] ?? 0) save_ms=\(r["save_ms"] ?? 0) total_ms=\(r["total_ms"] ?? 0) source=\(r["source_used"] ?? "?")")
        }
        exit(0)
    }
    print("{\"ok\":false,\"error\":\"no_response_or_not_running\",\"sock\":\"\(sockPath)\"}"); exit(1)
case "version", "--version":
    print("skydive-peek \(PEEK_VERSION)"); exit(0)
default:
    usage()
}