// skydive_cg — tiny CoreGraphics event synthesizer for the Skydive-style pipeline (fast path).
// Kept minimal (Foundation + CoreGraphics + ApplicationServices only; no Vision/AppKit) so process
// spawn + WindowServer attach stays ~60 ms instead of ~115-140 ms for the full skydive_native binary.
//
// Subcommands (all coordinates are logical display points, origin top-left of main display):
//   cgclick <x> <y> [--right] [--double] [--count N]   -> post mouse move + click(s)
//   cgtype "<text>" [--delay-ms N]                     -> post unicode text (handles \n and \t as keys)
//   cgkey <spec> [--delay-ms N]                        -> e.g. "cmd+a", "enter", "esc", "0x24", "cmd+shift+z"
//   cgpos                                              -> current cursor location {x,y} (debug)
// Every command prints one JSON object: {"ok":true,"ms":...} or {"ok":false,"error":"..."}.

import Foundation
import CoreGraphics
import ApplicationServices
import Carbon

func emit(_ obj: [String: Any], code: Int32 = 0) -> Never {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"ok\":false,\"error\":\"json_encode_failed\"}")
    }
    exit(code)
}

let kKeyCodes: [String: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
    "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
    "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31,
    "u": 32, "[": 33, "i": 34, "p": 35, "return": 36, "enter": 36, "l": 37, "j": 38, "'": 39,
    "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48,
    "space": 49, " ": 49, "`": 50, "grave": 50, "delete": 51, "backspace": 51, "escape": 53,
    "esc": 53, "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98,
    "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111, "home": 115, "pageup": 116,
    "forwarddelete": 117, "end": 119, "pagedown": 121, "left": 123, "arrowleft": 123,
    "right": 124, "arrowright": 124, "down": 125, "arrowdown": 125, "up": 126, "arrowup": 126,
]

let kModifiers: [String: CGEventFlags] = [
    "cmd": .maskCommand, "command": .maskCommand, "meta": .maskCommand,
    "shift": .maskShift,
    "alt": .maskAlternate, "option": .maskAlternate, "opt": .maskAlternate,
    "ctrl": .maskControl, "control": .maskControl,
    "fn": .maskSecondaryFn,
]

func parseKeySpec(_ spec: String) -> (CGKeyCode, CGEventFlags)? {
    let parts = spec.lowercased().split(separator: "+").map(String.init).filter { !$0.isEmpty }
    guard !parts.isEmpty else { return nil }
    var flags: CGEventFlags = []
    var keyPart = ""
    for part in parts {
        if keyPart.isEmpty && kModifiers[part] != nil {
            flags.insert(kModifiers[part]!)
        } else {
            keyPart = part
        }
    }
    if keyPart.isEmpty { return nil }
    var code: CGKeyCode?
    if let n = UInt16(keyPart) {                      // numeric keycode (decimal)
        code = CGKeyCode(n)
    } else if keyPart.hasPrefix("0x"), let n = UInt16(keyPart.dropFirst(2), radix: 16) {
        code = CGKeyCode(n)
    } else if keyPart.count == 1, let c = keyPart.uppercased().first {
        // CGKeyCode for printable characters not in the table: ask the layout translation.
        let src = TISCopyCurrentASCIICapableKeyboardLayoutInputSource()?.takeRetainedValue()
        if let ptr = src, let layoutPtr = TISGetInputSourceProperty(ptr, kTISPropertyUnicodeKeyLayoutData) {
            let layoutData = Unmanaged<CFData>.fromOpaque(layoutPtr).takeUnretainedValue() as Data
            let layout = layoutData.withUnsafeBytes { $0.bindMemory(to: UCKeyboardLayout.self).baseAddress! }
            var deadKeyState: UInt32 = 0
            var chars = [UniChar](repeating: 0, count: 4)
            var length = 0
            let status = UCKeyTranslate(layout, UInt16(c.asciiValue ?? 0), UInt16(kUCKeyActionDown), 0,
                                        UInt32(LMGetKbdType()), OptionBits(kUCKeyTranslateNoDeadKeysMask),
                                        &deadKeyState, 4, &length, &chars)
            if status == noErr && length > 0 {
                if let found = kKeyCodes[String(chars[0]).lowercased()] { code = found }
            }
        }
        if code == nil { code = kKeyCodes[String(c).lowercased()] }
    } else {
        code = kKeyCodes[keyPart]
    }
    guard let c = code else { return nil }
    return (c, flags)
}

// modifier virtual keycodes (left variants); posting explicit modifier keyDown/keyUp keeps the
// WindowServer modifier state clean — setting .flags alone on a key event can leave a "sticky"
// Command flag that makes later unicode-string typing get interpreted as shortcuts.
let kModKeyCodes: [(CGEventFlags, CGKeyCode)] = [
    (.maskControl, 59), (.maskAlternate, 58), (.maskShift, 56), (.maskCommand, 55),
]

func postKey(_ code: CGKeyCode, flags: CGEventFlags, source: CGEventSource?) {
    var cur: CGEventFlags = []
    for (flag, kc) in kModKeyCodes where flags.contains(flag) {
        cur.insert(flag)
        let e = CGEvent(keyboardEventSource: source, virtualKey: kc, keyDown: true)
        e?.flags = cur
        e?.post(tap: .cghidEventTap)
        usleep(3000)
    }
    let down = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true)
    down?.flags = flags
    down?.post(tap: .cghidEventTap)
    usleep(5000)
    let up = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false)
    up?.flags = flags
    up?.post(tap: .cghidEventTap)
    usleep(3000)
    for (flag, kc) in kModKeyCodes.reversed() where flags.contains(flag) {
        cur.remove(flag)
        let e = CGEvent(keyboardEventSource: source, virtualKey: kc, keyDown: false)
        e?.flags = cur
        e?.post(tap: .cghidEventTap)
        usleep(3000)
    }
}

func postClick(x: Double, y: Double, right: Bool, count: Int) {
    let pt = CGPoint(x: x, y: y)
    let src = CGEventSource(stateID: .hidSystemState)
    let btn: CGMouseButton = right ? .right : .left
    let moveType: CGEventType = .mouseMoved
    let downType: CGEventType = right ? .rightMouseDown : .leftMouseDown
    let upType: CGEventType = right ? .rightMouseUp : .leftMouseUp
    if let mv = CGEvent(mouseEventSource: src, mouseType: moveType, mouseCursorPosition: pt, mouseButton: btn) {
        mv.flags = []
        mv.post(tap: .cghidEventTap)   // also moves the cursor (no CGWarp needed; saves ~12 ms)
    }
    usleep(6000)
    for i in 1...max(1, count) {
        let down = CGEvent(mouseEventSource: src, mouseType: downType, mouseCursorPosition: pt, mouseButton: btn)
        down?.flags = []
        down?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
        down?.post(tap: .cghidEventTap)
        usleep(6000)
        let up = CGEvent(mouseEventSource: src, mouseType: upType, mouseCursorPosition: pt, mouseButton: btn)
        up?.flags = []
        up?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
        up?.post(tap: .cghidEventTap)
        if count > 1 { usleep(30000) }
    }
}

func postText(_ text: String, delayUs: UInt32) {
    let src = CGEventSource(stateID: .combinedSessionState)
    var buf: [UniChar] = []
    var bufUnits = 0

    func flush() {
        guard !buf.isEmpty else { return }
        let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true)
        down?.flags = []
        buf.withUnsafeBufferPointer { p in
            down?.keyboardSetUnicodeString(stringLength: p.count, unicodeString: p.baseAddress!)
        }
        down?.flags = []
        down?.post(tap: .cghidEventTap)
        usleep(3000)
        let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false)
        up?.flags = []
        buf.withUnsafeBufferPointer { p in
            up?.keyboardSetUnicodeString(stringLength: p.count, unicodeString: p.baseAddress!)
        }
        up?.flags = []
        up?.post(tap: .cghidEventTap)
        if delayUs > 0 { usleep(delayUs) } else { usleep(3000) }
        buf.removeAll(keepingCapacity: true)
        bufUnits = 0
    }

    for ch in text {
        if ch == "\n" || ch == "\r" {
            flush()
            postKey(36, flags: [], source: src)        // Return
            usleep(6000)
            continue
        }
        if ch == "\t" {
            flush()
            postKey(48, flags: [], source: src)        // Tab
            usleep(6000)
            continue
        }
        let units = Array(String(ch).utf16)
        if bufUnits + units.count > 20 { flush() }     // CGEvent unicode payload limit is 20 UTF-16 units
        buf.append(contentsOf: units)
        bufUnits += units.count
    }
    flush()
}

// ------------------------------------------------------------------ main
let args = Array(CommandLine.arguments.dropFirst())
guard let cmd = args.first else {
    emit(["ok": false, "error": "usage: skydive_cg cgclick|cgtype|cgkey ..."], code: 2)
}
let rest = Array(args.dropFirst())
let t0 = Date()

// allow synthetic/no-op probe (no event posted)
if args.contains("--probe") {
    emit(["ok": true, "probe": true, "post_event": CGPreflightPostEventAccess(),
          "trusted": AXIsProcessTrusted(), "ms": round(Date().timeIntervalSince(t0) * 100000) / 100])
}

if !CGPreflightPostEventAccess() {
    emit(["ok": false, "error": "post_event_not_granted"], code: 3)
}

switch cmd {
case "cgclick":
    var nums: [Double] = []
    var right = false, count = 1
    var i = 0
    while i < rest.count {
        let a = rest[i]
        if a == "--right" { right = true }
        else if a == "--double" { count = 2 }
        else if a == "--count", i + 1 < rest.count { count = Int(rest[i + 1]) ?? 1; i += 1 }
        else if let v = Double(a) { nums.append(v) }
        i += 1
    }
    guard nums.count >= 2 else { emit(["ok": false, "error": "cgclick needs x y"], code: 2) }
    postClick(x: nums[0], y: nums[1], right: right, count: count)
    let ms = round(Date().timeIntervalSince(t0) * 100000) / 100
    emit(["ok": true, "cmd": "cgclick", "x": nums[0], "y": nums[1], "right": right, "count": count, "ms": ms])

case "cgtype":
    var text = ""
    var delayUs: UInt32 = 0
    var i = 0
    var gotText = false
    while i < rest.count {
        let a = rest[i]
        if a == "--delay-ms", i + 1 < rest.count { delayUs = UInt32((Double(rest[i + 1]) ?? 0) * 1000); i += 1 }
        else if !gotText { text = a; gotText = true }
        i += 1
    }
    guard gotText else { emit(["ok": false, "error": "cgtype needs text"], code: 2) }
    postText(text, delayUs: delayUs)
    let ms = round(Date().timeIntervalSince(t0) * 100000) / 100
    emit(["ok": true, "cmd": "cgtype", "chars": text.count, "ms": ms])

case "cgkey":
    var spec = ""
    var delayUs: UInt32 = 0
    var i = 0
    while i < rest.count {
        let a = rest[i]
        if a == "--delay-ms", i + 1 < rest.count { delayUs = UInt32((Double(rest[i + 1]) ?? 0) * 1000); i += 1 }
        else if spec.isEmpty { spec = a }
        i += 1
    }
    guard let (code, flags) = parseKeySpec(spec) else {
        emit(["ok": false, "error": "unknown key spec '\(spec)'"], code: 2)
    }
    let src = CGEventSource(stateID: .hidSystemState)
    postKey(code, flags: flags, source: src)
    if delayUs > 0 { usleep(delayUs) }
    let ms = round(Date().timeIntervalSince(t0) * 100000) / 100
    emit(["ok": true, "cmd": "cgkey", "spec": spec, "keycode": Int(code), "ms": ms])

case "cgpos":
    var p = CGPoint.zero
    if let e = CGEvent(source: nil) { p = e.location }
    emit(["ok": true, "cmd": "cgpos", "x": Double(p.x), "y": Double(p.y)])

default:
    emit(["ok": false, "error": "unknown command \(cmd)"], code: 2)
}