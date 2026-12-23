// The setup window for clean_install.sh, through the accessibility API: AppleScript can't read a SwiftUI button's label.
//   ui texts          every word in it
//   ui click NAME     press that button
//   ui front          is it the app's front window?
//   ui main           the title of the window you're in, setup or not
import ApplicationServices
import AppKit

func fail(_ why: String) -> Never { FileHandle.standardError.write(Data((why + "\n").utf8)); exit(1) }
func attr(_ e: AXUIElement, _ name: String) -> CFTypeRef? {
    var v: CFTypeRef?
    return AXUIElementCopyAttributeValue(e, name as CFString, &v) == .success ? v : nil
}
func words(_ e: AXUIElement) -> [String] {
    ["AXTitle", "AXDescription", "AXAttributedDescription", "AXValue"].compactMap {
        let v = attr(e, $0)
        return (v as? String) ?? (v as? NSAttributedString)?.string
    }.filter { !$0.isEmpty }
}
func tree(_ e: AXUIElement) -> [AXUIElement] { [e] + (attr(e, "AXChildren") as? [AXUIElement] ?? []).flatMap(tree) }

let args = Array(CommandLine.arguments.dropFirst())
guard AXIsProcessTrusted() else { fail("no accessibility permission") }
guard let pid = NSWorkspace.shared.runningApplications.last(where: { $0.executableURL?.lastPathComponent == "Greenlight" })?.processIdentifier
else { fail("Greenlight isn't running") }
let app = AXUIElementCreateApplication(pid)
if args.first == "main" {
    guard let w = attr(app, "AXMainWindow") else { fail("no main window") }
    print(attr(w as! AXUIElement, "AXTitle") as? String ?? "")
    exit(0)
}
let windows = attr(app, "AXWindows") as? [AXUIElement] ?? []
let titles = windows.map { attr($0, "AXTitle") as? String ?? "" }  // front to back
guard let i = titles.firstIndex(of: "Set up Greenlight") else { fail("no setup window, only \(titles)") }
switch args.first {
case "front":
    if i != 0 { fail("setup is behind \(titles[0])") }
case "click" where args.count == 2:
    guard let b = tree(windows[i]).first(where: { attr($0, "AXRole") as? String == "AXButton" && words($0).contains(args[1]) }) else { fail("no button \(args[1])") }
    guard attr(b, "AXEnabled") as? Bool == true else { fail("\(args[1]) is disabled") }
    let r = AXUIElementPerformAction(b, "AXPress" as CFString)
    if r != .success && r != .cannotComplete { fail("\(args[1]) didn't press: \(r.rawValue)") }  // cannotComplete: Quit is gone before it answers
default:
    for e in tree(windows[i]) { print("\(attr(e, "AXRole") as? String ?? "?"): \(words(e).joined(separator: " | "))") }
}
