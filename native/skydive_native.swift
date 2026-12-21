// skydive_native — macOS native helper for the Skydive-style streaming pipeline.
// Subcommands:
//   ocr <image> [--fast] [--lang en-US,zh-Hans]   -> JSON array of {text,conf,x,y,w,h} (normalized, origin top-left)
//   windows                                       -> JSON array of onscreen windows {id,owner,name,pid,layer,x,y,w,h}
//   info                                          -> JSON {width,height,scale,ax_trusted,screen_capture,post_event}
//   axdump [--pid P] [--max N] [--depth D] [--timeout S] -> JSON {ok,pid,app,ms,count,truncated,items:[...]} AX tree
// Vision OCR needs no special permission; CGWindowList needs Screen Recording (granted here).

import Foundation
import Vision
import AppKit
import CoreGraphics
import ApplicationServices

func jsonOut(_ obj: Any) {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("[]")
    }
}

func loadCGImage(_ path: String) -> CGImage? {
    let url = URL(fileURLWithPath: path) as CFURL
    guard let src = CGImageSourceCreateWithURL(url, nil) else { return nil }
    return CGImageSourceCreateImageAtIndex(src, 0, nil)
}

func downscale(_ img: CGImage, maxDim: Int) -> CGImage {
    let w = img.width, h = img.height
    let m = max(w, h)
    if maxDim <= 0 || m <= maxDim { return img }
    let s = Double(maxDim) / Double(m)
    let nw = max(1, Int(round(Double(w) * s))), nh = max(1, Int(round(Double(h) * s)))
    let cs = CGColorSpaceCreateDeviceRGB()
    guard let ctx = CGContext(data: nil, width: nw, height: nh, bitsPerComponent: 8, bytesPerRow: 0,
                              space: cs, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return img }
    ctx.interpolationQuality = .medium
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: nw, height: nh))
    return ctx.makeImage() ?? img
}

func cmdOCR(_ args: [String]) {
    var path = ""
    var fast = false
    var langs: [String] = ["en-US", "zh-Hans"]
    var minH: Float = 0.006
    var maxDim = 1280
    var i = 0
    while i < args.count {
        let a = args[i]
        if a == "--fast" { fast = true }
        else if a == "--lang", i + 1 < args.count { langs = args[i + 1].split(separator: ",").map(String.init); i += 1 }
        else if a == "--minh", i + 1 < args.count { minH = Float(args[i + 1]) ?? minH; i += 1 }
        else if a == "--maxdim", i + 1 < args.count { maxDim = Int(args[i + 1]) ?? maxDim; i += 1 }
        else if !a.hasPrefix("--") { path = a }
        i += 1
    }
    guard let full = loadCGImage(path) else { jsonOut(["error": "cannot load \(path)"]); return }
    let img = downscale(full, maxDim: maxDim)
    let t0 = Date()
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = fast ? .fast : .accurate
    req.usesLanguageCorrection = false
    req.recognitionLanguages = langs
    req.minimumTextHeight = minH
    let handler = VNImageRequestHandler(cgImage: img, options: [:])
    do { try handler.perform([req]) } catch { jsonOut(["error": "vision: \(error)"]); return }
    var out: [[String: Any]] = []
    for obs in (req.results ?? []) {
        guard let cand = obs.topCandidates(1).first else { continue }
        let bb = obs.boundingBox
        out.append([
            "text": cand.string,
            "conf": Double(cand.confidence),
            "x": Double(bb.origin.x),
            "y": 1.0 - Double(bb.origin.y + bb.size.height),
            "w": Double(bb.size.width),
            "h": Double(bb.size.height),
        ])
    }
    let ms = Int(Date().timeIntervalSince(t0) * 1000)
    jsonOut(["ok": true, "w": img.width, "h": img.height, "ow": full.width, "oh": full.height, "ms": ms, "items": out])
}

func cmdWindows() {
    let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    var out: [[String: Any]] = []
    if let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] {
        for w in list {
            let owner = w[kCGWindowOwnerName as String] as? String ?? ""
            let name = w[kCGWindowName as String] as? String ?? ""
            let num = w[kCGWindowNumber as String] as? Int ?? 0
            let layer = w[kCGWindowLayer as String] as? Int ?? 0
            let pid = w[kCGWindowOwnerPID as String] as? Int ?? 0
            let bounds = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
            let bx = (bounds["X"] as? NSNumber)?.doubleValue ?? 0
            let by = (bounds["Y"] as? NSNumber)?.doubleValue ?? 0
            let bw = (bounds["Width"] as? NSNumber)?.doubleValue ?? 0
            let bh = (bounds["Height"] as? NSNumber)?.doubleValue ?? 0
            out.append(["id": num, "owner": owner, "name": name, "pid": pid, "layer": layer,
                        "x": bx, "y": by, "w": bw, "h": bh])
        }
    }
    jsonOut(out)
}

func cmdInfo() {
    let main = CGMainDisplayID()
    let b = CGDisplayBounds(main)
    let mode = CGDisplayCopyDisplayMode(main)
    var scale = 1.0
    if let s = NSScreen.main { scale = Double(s.backingScaleFactor) }
    var front = ""
    var frontPid: Int = 0
    if let app = NSWorkspace.shared.frontmostApplication {
        front = app.localizedName ?? ""
        frontPid = Int(app.processIdentifier)
    }
    jsonOut([
        "width": b.size.width, "height": b.size.height,
        "pixel_width": mode?.pixelWidth ?? 0, "pixel_height": mode?.pixelHeight ?? 0,
        "scale": scale,
        "ax_trusted": AXIsProcessTrusted(),
        "screen_capture": CGPreflightScreenCaptureAccess(),
        "post_event": CGPreflightPostEventAccess(),
        "frontmost": front, "frontmost_pid": frontPid,
    ])
}

// ------------------------------------------------------------------ AX dump (Accessibility tree)
func axCopy(_ el: AXUIElement, _ attr: String) -> CFTypeRef? {
    var v: CFTypeRef?
    if AXUIElementCopyAttributeValue(el, attr as CFString, &v) == .success { return v }
    return nil
}

func axStr(_ el: AXUIElement, _ attr: String) -> String {
    guard let v = axCopy(el, attr) else { return "" }
    if let s = v as? String { return s }
    if let s = v as? NSString { return s as String }
    if let n = v as? NSNumber { return n.stringValue }
    return ""
}

func axBool(_ el: AXUIElement, _ attr: String) -> Bool {
    guard let v = axCopy(el, attr) else { return false }
    if let n = v as? NSNumber { return n.boolValue }
    return false
}

func axRect(_ el: AXUIElement) -> (Double, Double, Double, Double)? {
    guard let pv = axCopy(el, kAXPositionAttribute as String),
          let sv = axCopy(el, kAXSizeAttribute as String),
          CFGetTypeID(pv) == AXValueGetTypeID(), CFGetTypeID(sv) == AXValueGetTypeID() else { return nil }
    var pt = CGPoint.zero
    var sz = CGSize.zero
    AXValueGetValue(unsafeBitCast(pv, to: AXValue.self), .cgPoint, &pt)
    AXValueGetValue(unsafeBitCast(sv, to: AXValue.self), .cgSize, &sz)
    return (Double(pt.x), Double(pt.y), Double(sz.width), Double(sz.height))
}

func axValueText(_ el: AXUIElement) -> (String, Int) {
    guard let v = axCopy(el, kAXValueAttribute as String) else { return ("", 0) }
    if let s = v as? String { return (s, s.count) }
    if let s = v as? NSString { let t = s as String; return (t, t.count) }
    if let n = v as? NSNumber { let t = n.stringValue; return (t, t.count) }
    return ("", 0)
}

func axPressable(_ el: AXUIElement) -> Bool {
    var names: CFArray?
    if AXUIElementCopyActionNames(el, &names) == .success, let arr = names as? [String] {
        return arr.contains("AXPress")
    }
    return false
}

let kAXNoiseRoles: Set<String> = [
    "AXApplication", "AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea", "AXTabGroup",
    "AXToolbar", "AXMenuBar", "AXMenu", "AXList", "AXOutline", "AXTable", "AXBrowser", "AXWebArea", "AXSheet",
    "AXUnknown", "AXRow", "AXColumn", "AXScrollBar", "AXValueIndicator", "AXSplitter", "AXGrowArea",
    "AXRuler", "AXRulerMarker", "AXColumnHeader", "AXMenuItemMarkChar",
]
let kAXInteractiveRoles: Set<String> = [
    "AXButton", "AXMenuButton", "AXPopUpButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXMenuBarItem",
    "AXTextField", "AXSearchField", "AXTextArea", "AXComboBox", "AXLink", "AXTab", "AXSlider",
    "AXDisclosureTriangle", "AXIncrementor", "AXColorWell",
]

struct AXWalkState {
    var items: [[String: Any]] = []
    var visited = 0
    var maxNodes = 800
    var maxDepth = 14
    var start = Date()
    var budgetS = 2.0
    var truncated = false
    var timeUp = false
}

func axWalk(_ el: AXUIElement, depth: Int, st: inout AXWalkState) {
    if st.visited >= st.maxNodes { st.truncated = true; return }
    if st.visited % 16 == 0 && Date().timeIntervalSince(st.start) > st.budgetS {
        st.truncated = true; st.timeUp = true; return
    }
    st.visited += 1
    let role = axStr(el, kAXRoleAttribute as String)
    // Closed menus keep their full AXMenuItem subtree in the tree with 0x0 frames at (0, screen_h).
    // Skip that subtree unless the menu is actually open (non-zero frame): 300+ nodes saved on TextEdit.
    if role == "AXMenu" {
        guard let (_, _, mw, mh) = axRect(el), mw >= 2, mh >= 2 else { return }
    }
    // Container roles are never emitted (they would swallow OCR children); skip all attribute
    // round-trips for them and go straight to children -> much faster on big trees (Finder/Chrome).
    if !kAXNoiseRoles.contains(role) {
        if let (x, y, w, h) = axRect(el), w >= 2, h >= 2 {
            let interactive = kAXInteractiveRoles.contains(role)
            let title = axStr(el, kAXTitleAttribute as String)
            let placeholder = title.isEmpty ? axStr(el, "AXPlaceholderValue") : ""
            let desc = (title.isEmpty && placeholder.isEmpty) ? axStr(el, kAXDescriptionAttribute as String) : ""
            let (value, valueLen) = (title.isEmpty && placeholder.isEmpty && desc.isEmpty) ? axValueText(el) : ("", 0)
            let focused = interactive ? axBool(el, kAXFocusedAttribute as String) : false
            let text = !title.isEmpty ? title : (!placeholder.isEmpty ? placeholder : (!desc.isEmpty ? desc : value))
            if !text.isEmpty || (focused && interactive) {
                let vt = value.count > 160 ? String(value.prefix(160)) : value
                var item: [String: Any] = [
                    "role": role,
                    "subrole": axStr(el, kAXSubroleAttribute as String),
                    "title": title,
                    "description": desc,
                    "placeholder": placeholder,
                    "value": vt,
                    "valueLen": valueLen,
                    "text": text.count > 160 ? String(text.prefix(160)) : text,
                    "x": x, "y": y, "w": w, "h": h,
                    "enabled": axBool(el, kAXEnabledAttribute as String),
                    "focused": focused,
                    "press": interactive ? axPressable(el) : false,
                    "depth": depth,
                ]
                item["interactive"] = interactive
                st.items.append(item)
            }
        }
    }
    if depth < st.maxDepth {
        if let kids = axCopy(el, kAXChildrenAttribute as String) as? [AXUIElement] {
            for k in kids {
                if st.visited >= st.maxNodes { st.truncated = true; break }
                if Date().timeIntervalSince(st.start) > st.budgetS { st.truncated = true; st.timeUp = true; break }
                axWalk(k, depth: depth + 1, st: &st)
            }
        }
    }
}

func cmdAXDump(_ args: [String]) {
    var pid: Int32 = 0
    var maxNodes = 800
    var maxDepth = 14
    var timeout: Float = 0.5
    var budgetS = 2.0
    var i = 0
    while i < args.count {
        let a = args[i]
        if a == "--pid", i + 1 < args.count { pid = Int32(args[i + 1]) ?? 0; i += 1 }
        else if a == "--max", i + 1 < args.count { maxNodes = Int(args[i + 1]) ?? maxNodes; i += 1 }
        else if a == "--depth", i + 1 < args.count { maxDepth = Int(args[i + 1]) ?? maxDepth; i += 1 }
        else if a == "--timeout", i + 1 < args.count { timeout = Float(args[i + 1]) ?? timeout; i += 1 }
        else if a == "--budget-s", i + 1 < args.count { budgetS = Double(args[i + 1]) ?? budgetS; i += 1 }
        i += 1
    }
    if pid == 0, let app = NSWorkspace.shared.frontmostApplication {
        pid = app.processIdentifier
    }
    guard pid > 0 else { jsonOut(["ok": false, "error": "no pid"]); return }
    let t0 = Date()
    let appEl = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(appEl, timeout)
    var st = AXWalkState()
    st.maxNodes = maxNodes
    st.maxDepth = maxDepth
    st.budgetS = budgetS
    st.start = t0
    axWalk(appEl, depth: 0, st: &st)
    let appName = NSRunningApplication(processIdentifier: pid)?.localizedName ?? ""
    jsonOut(["ok": true, "pid": Int(pid), "app": appName,
             "ms": round(Date().timeIntervalSince(t0) * 100000) / 100,
             "count": st.items.count, "visited": st.visited, "truncated": st.truncated,
             "time_up": st.timeUp, "items": st.items])
}

let args = Array(CommandLine.arguments.dropFirst())
guard let cmd = args.first else { print("usage: skydive_native ocr|windows|info ..."); exit(2) }
let rest = Array(args.dropFirst())
switch cmd {
case "ocr": cmdOCR(rest)
case "windows": cmdWindows()
case "info": cmdInfo()
case "axdump": cmdAXDump(rest)
default: print("unknown command \(cmd)"); exit(2)
}