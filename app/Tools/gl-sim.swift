import AppKit
import ApplicationServices
import Foundation

/// gl-sim: PID-scoped / Simulator-window-scoped macOS Accessibility CLI helper for Greenlight.
/// Never synthesizes global HID events: inspects and drives only the target app PID or matching Simulator window.

struct AXNode: Encodable {
    let role: String
    let identifier: String
    let title: String
    let label: String
    let value: String
    let frame: [String: Double]?
    let actions: [String]
    let children: [AXNode]
}

func jsonOut(_ obj: [String: Any], exitCode: Int32 = 0) -> Never {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
    exit(exitCode)
}

func axAttr(_ el: AXUIElement, _ attr: String) -> AnyObject? {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(el, attr as CFString, &value)
    return err == .success ? value : nil
}

func axStr(_ el: AXUIElement, _ attr: String) -> String {
    guard let v = axAttr(el, attr) else { return "" }
    if let s = v as? String { return s }
    if let n = v as? NSNumber { return n.stringValue }
    return ""
}

func axFrame(_ el: AXUIElement) -> [String: Double]? {
    var pos = CGPoint.zero
    var sz = CGSize.zero
    guard let pv = axAttr(el, kAXPositionAttribute),
          let sv = axAttr(el, kAXSizeAttribute),
          CFGetTypeID(pv) == AXValueGetTypeID(),
          CFGetTypeID(sv) == AXValueGetTypeID(),
          AXValueGetValue(pv as! AXValue, .cgPoint, &pos),
          AXValueGetValue(sv as! AXValue, .cgSize, &sz) else { return nil }
    return ["x": Double(pos.x), "y": Double(pos.y), "w": Double(sz.width), "h": Double(sz.height)]
}

func axActions(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    guard AXUIElementCopyActionNames(el, &names) == .success, let arr = names as? [String] else { return [] }
    return arr
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    guard let arr = axAttr(el, kAXChildrenAttribute) as? [AXUIElement] else { return [] }
    return arr
}

func walkTree(_ el: AXUIElement, depth: Int, maxDepth: Int, budget: inout Int) -> AXNode? {
    if budget <= 0 || depth > maxDepth { return nil }
    budget -= 1
    var kids: [AXNode] = []
    if depth < maxDepth {
        for c in axChildren(el) {
            if budget <= 0 { break }
            if let n = walkTree(c, depth: depth + 1, maxDepth: maxDepth, budget: &budget) {
                kids.append(n)
            }
        }
    }
    return AXNode(
        role: axStr(el, kAXRoleAttribute),
        identifier: axStr(el, "AXIdentifier"),
        title: axStr(el, kAXTitleAttribute),
        label: axStr(el, kAXDescriptionAttribute),
        value: String(axStr(el, kAXValueAttribute).prefix(200)),
        frame: axFrame(el),
        actions: axActions(el),
        children: kids
    )
}

func findMatch(_ el: AXUIElement, id: String, label: String, depth: Int = 0, maxDepth: Int = 14) -> AXUIElement? {
    if depth > maxDepth { return nil }
    let curId = axStr(el, "AXIdentifier")
    let curTitle = axStr(el, kAXTitleAttribute)
    let curDesc = axStr(el, kAXDescriptionAttribute)
    if !id.isEmpty && curId == id { return el }
    if !label.isEmpty {
        let low = label.lowercased()
        // a SwiftUI text field has only its placeholder
        if [curTitle, curDesc, axStr(el, kAXPlaceholderValueAttribute)].contains(where: { $0.lowercased() == low }) { return el }
    }
    for c in axChildren(el) {
        if let hit = findMatch(c, id: id, label: label, depth: depth + 1, maxDepth: maxDepth) {
            return hit
        }
    }
    return nil
}

func resolveRoot(pid: Int32?, simName: String?) -> (AXUIElement, String) {
    if let pid {
        return (AXUIElementCreateApplication(pid), "pid:\(pid)")
    }
    if let simName, !simName.isEmpty {
        guard let simApp = NSWorkspace.shared.runningApplications.first(where: { $0.bundleIdentifier == "com.apple.iphonesimulator" }) else {
            jsonOut(["ok": false, "error": "Simulator.app is not running"], exitCode: 1)
        }
        let appEl = AXUIElementCreateApplication(simApp.processIdentifier)
        let wins = (axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement]) ?? []
        if let match = wins.first(where: { axStr($0, kAXTitleAttribute).localizedCaseInsensitiveContains(simName) }) {
            return (match, "sim:\(simName)")
        }
        jsonOut(["ok": false, "error": "No Simulator window matching '\(simName)' found"], exitCode: 1)
    }
    jsonOut(["ok": false, "error": "Pass --pid <pid> or --sim-name <name>"], exitCode: 2)
}

func parseFlags(_ args: [String]) -> [String: String] {
    var out: [String: String] = [:]
    var i = 0
    while i < args.count {
        if args[i].hasPrefix("--"), i + 1 < args.count {
            out[String(args[i].dropFirst(2))] = args[i + 1]
            i += 2
        } else {
            i += 1
        }
    }
    return out
}

let argv = Array(CommandLine.arguments.dropFirst())
guard let cmd = argv.first else {
    jsonOut(["ok": false, "error": "usage: gl-sim <check|tree|press|set-value|type|move> [--pid P|--sim-name N]"], exitCode: 2)
}
let flags = parseFlags(Array(argv.dropFirst()))

if cmd == "check" {
    let trusted = AXIsProcessTrusted()
    jsonOut([
        "ok": trusted,
        "trusted": trusted,
        "fix": trusted ? "" : "System Settings -> Privacy & Security -> Accessibility -> enable Greenlight / Terminal",
    ], exitCode: trusted ? 0 : 1)
}

if cmd == "window-id" {
    guard let pid = flags["pid"].flatMap(Int32.init) else {
        jsonOut(["ok": false, "error": "window-id requires --pid <pid>"], exitCode: 2)
    }
    let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    let list = (CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]]) ?? []
    let hit = list.first {
        ($0[kCGWindowOwnerPID as String] as? Int32) == pid && (($0[kCGWindowLayer as String] as? Int) ?? 1) == 0
    }
    if let wid = hit?[kCGWindowNumber as String] as? Int {
        jsonOut(["ok": true, "window_id": wid, "pid": Int(pid)])
    }
    jsonOut(["ok": false, "error": "no capturable window found for PID \(pid)"], exitCode: 1)
}

guard AXIsProcessTrusted() else {
    jsonOut(["ok": false, "trusted": false, "error": "Accessibility permission not granted (System Settings -> Privacy & Security -> Accessibility)"], exitCode: 1)
}

let pidVal = flags["pid"].flatMap(Int32.init)
let (rootEl, targetLabel) = resolveRoot(pid: pidVal, simName: flags["sim-name"])

switch cmd {
case "tree":
    let maxDepth = min(20, max(1, Int(flags["max-depth"] ?? "10") ?? 10))
    var budget = 400
    guard let node = walkTree(rootEl, depth: 0, maxDepth: maxDepth, budget: &budget),
          let nodeData = try? JSONEncoder().encode(node),
          let nodeObj = try? JSONSerialization.jsonObject(with: nodeData) else {
        jsonOut(["ok": false, "error": "failed to read accessibility tree"], exitCode: 1)
    }
    jsonOut(["ok": true, "target": targetLabel, "tree": nodeObj])
case "press":
    let id = flags["id"] ?? ""
    let label = flags["label"] ?? ""
    guard !id.isEmpty || !label.isEmpty else {
        jsonOut(["ok": false, "error": "press requires --id or --label"], exitCode: 2)
    }
    guard let el = findMatch(rootEl, id: id, label: label) else {
        jsonOut(["ok": false, "error": "element not found (id=\(id), label=\(label))"], exitCode: 1)
    }
    let err = AXUIElementPerformAction(el, kAXPressAction as CFString)
    jsonOut(["ok": err == .success, "target": targetLabel, "code": Int(err.rawValue)], exitCode: err == .success ? 0 : 1)
case "set-value":
    let id = flags["id"] ?? ""
    let label = flags["label"] ?? ""
    let text = flags["text"] ?? ""
    guard !id.isEmpty || !label.isEmpty else {
        jsonOut(["ok": false, "error": "set-value requires --id or --label"], exitCode: 2)
    }
    guard let el = findMatch(rootEl, id: id, label: label) else {
        jsonOut(["ok": false, "error": "element not found (id=\(id), label=\(label))"], exitCode: 1)
    }
    let err = AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, text as CFTypeRef)
    jsonOut(["ok": err == .success, "target": targetLabel, "code": Int(err.rawValue)], exitCode: err == .success ? 0 : 1)
case "type":  // as typed: set-value alone shows the text, but SwiftUI's binding never hears of it. Brings the window forward.
    guard let el = findMatch(rootEl, id: flags["id"] ?? "", label: flags["label"] ?? "") else {
        jsonOut(["ok": false, "error": "element not found"], exitCode: 1)
    }
    AXUIElementSetAttributeValue(rootEl, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
    if let w = axAttr(el, kAXWindowAttribute) { AXUIElementPerformAction(w as! AXUIElement, kAXRaiseAction as CFString) }
    usleep(300_000)
    AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue)
    usleep(300_000)
    guard let f = axAttr(rootEl, kAXFocusedUIElementAttribute) else { jsonOut(["ok": false, "error": "nothing has focus"], exitCode: 1) }
    AXUIElementSetAttributeValue(f as! AXUIElement, kAXValueAttribute as CFString, "" as CFTypeRef)
    let err = AXUIElementSetAttributeValue(f as! AXUIElement, kAXSelectedTextAttribute as CFString, (flags["text"] ?? "") as CFTypeRef)
    jsonOut(["ok": err == .success, "target": targetLabel, "code": Int(err.rawValue)], exitCode: err == .success ? 0 : 1)
case "move":  // a window (its title in --label) to --x --y
    var at = CGPoint(x: Double(flags["x"] ?? "") ?? 0, y: Double(flags["y"] ?? "") ?? 0)
    guard let el = findMatch(rootEl, id: "", label: flags["label"] ?? ""), let v = AXValueCreate(.cgPoint, &at) else {
        jsonOut(["ok": false, "error": "element not found"], exitCode: 1)
    }
    let err = AXUIElementSetAttributeValue(el, kAXPositionAttribute as CFString, v)
    jsonOut(["ok": err == .success, "target": targetLabel, "code": Int(err.rawValue)], exitCode: err == .success ? 0 : 1)
default:
    jsonOut(["ok": false, "error": "unknown subcommand: \(cmd)"], exitCode: 2)
}
