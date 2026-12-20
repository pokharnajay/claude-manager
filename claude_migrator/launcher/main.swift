// The launcher inside every instance app that Claude Manager creates.
//
// It opens a separate copy of Claude.app with its own data folder, so that
// copy can be signed in to its own account. Which folder is read from the
// launcher's own Info.plist (ClaudeUserDataDir), so one compiled binary serves
// every instance.
//
// Clicked while its copy is already running, it brings that copy forward
// instead of starting another.

import AppKit

let info = Bundle.main.infoDictionary ?? [:]
let bundleID = "com.anthropic.claudefordesktop"

func fail(_ message: String) -> Never {
    NSApplication.shared.setActivationPolicy(.accessory)
    NSApplication.shared.activate(ignoringOtherApps: true)
    let alert = NSAlert()
    alert.messageText = "This Claude instance could not start"
    alert.informativeText = message
    alert.runModal()
    exit(1)
}

guard let dataPath = info["ClaudeUserDataDir"] as? String, dataPath.hasPrefix("/") else {
    fail("Its data folder is not set. Make the instance again in Claude Manager.")
}
// Where Claude was when this instance was made; if it has moved since, ask
// macOS where it is now.
var claudeApp = URL(fileURLWithPath: (info["ClaudeAppPath"] as? String) ?? "/Applications/Claude.app")
if !FileManager.default.fileExists(atPath: claudeApp.path) {
    guard let moved = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) else {
        fail("Claude isn't installed on this Mac. Get it from claude.ai/download, then try again.")
    }
    claudeApp = moved
}
let dataArg = "--user-data-dir=\(dataPath)"

// The command line of a running process, via sysctl KERN_PROCARGS2.
func commandLine(of pid: pid_t) -> [String] {
    var mib: [Int32] = [CTL_KERN, KERN_PROCARGS2, pid]
    var size = 0
    guard sysctl(&mib, 3, nil, &size, nil, 0) == 0, size > 4 else { return [] }
    var buffer = [UInt8](repeating: 0, count: size)
    guard sysctl(&mib, 3, &buffer, &size, nil, 0) == 0 else { return [] }
    let argc = buffer.withUnsafeBytes { $0.load(as: Int32.self) }
    var index = 4
    while index < size && buffer[index] != 0 { index += 1 }   // the executable path
    while index < size && buffer[index] == 0 { index += 1 }   // its padding
    var args: [String] = []
    while args.count < argc && index < size {
        let start = index
        while index < size && buffer[index] != 0 { index += 1 }
        args.append(String(decoding: buffer[start..<index], as: UTF8.self))
        index += 1
    }
    return args
}

if let running = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
    .first(where: { commandLine(of: $0.processIdentifier).contains(dataArg) }) {
    if #available(macOS 14.0, *) { NSApplication.shared.yieldActivation(to: running) }
    running.unhide()
    running.activate(options: [.activateAllWindows])
    exit(0)
}

try? FileManager.default.createDirectory(atPath: dataPath, withIntermediateDirectories: true)

let configuration = NSWorkspace.OpenConfiguration()
configuration.createsNewApplicationInstance = true
configuration.arguments = [dataArg]
configuration.activates = true

let done = DispatchSemaphore(value: 0)
var launchError: Error?
NSWorkspace.shared.openApplication(at: claudeApp, configuration: configuration) { _, error in
    launchError = error
    done.signal()
}
_ = done.wait(timeout: .now() + 30)
if let launchError { fail(launchError.localizedDescription) }
exit(0)
