import AppKit

let app = NSApplication.shared
private var _delegate: App?
var delegate: App {
    if let d = _delegate { return d }
    let d = App()
    _delegate = d
    return d
}
if uitest || unittest { sweepTestDomains() }
#if GREENLIGHT_TESTS
if CommandLine.arguments.contains("--vimtest") { vimTest() }
if sshtest { sshTest() }
if unittest {
    app.setActivationPolicy(.accessory)
    unitTest()
}
if selftest {
    CommandLine.arguments.contains("--attachtest") ? attachOnly() : selfTest()
    app.setActivationPolicy(.accessory)
} else if uitest {
    app.delegate = delegate
    app.setActivationPolicy(.accessory)
} else {
    app.delegate = delegate
    app.setActivationPolicy(.regular)
}
#else
if uitest {
    app.delegate = delegate
    app.setActivationPolicy(.accessory)
} else {
    app.delegate = delegate
    app.setActivationPolicy(.regular)
}
#endif
app.run()
