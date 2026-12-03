// hearth-preflight: block mac-verify when the Mac is locked or a permission banner is up.
// Prints human-readable lines to stdout; exit 10 = locked, 11 = permission dialog visible.
// Informational "Background Items Added" notices are WARN only (see hearth_daemon.mac_verify_preflight).
import AppKit
import ApplicationServices
import CoreGraphics
import Quartz
import Vision

func out(_ s: String) { print(s); fflush(stdout) }

let backgroundWarn =
    "WARN: macOS Background Items notice visible (informational; dismiss when convenient)"

func norm(_ s: String) -> String {
    s.lowercased()
        .split(whereSeparator: { $0.isWhitespace })
        .joined(separator: " ")
}

func hasBackgroundActivityBodyPair(_ n: String) -> Bool {
    n.contains("can run in the background") && n.contains("login items")
}

func hasBackgroundActivityTitle(_ n: String) -> Bool {
    let titles = [
        "background items", "background item",
        "app background activity", "background activity",
    ]
    return titles.contains(where: { n.contains($0) })
}

func isBackgroundItemsInformational(_ text: String) -> Bool {
    let n = norm(text)
    if hasBackgroundActivityBodyPair(n) { return true }
    if !hasBackgroundActivityTitle(n) { return false }
    return n.contains("can run in the background") || n.contains("login items")
}

func isPermissionPrompt(_ text: String) -> Bool {
    if isBackgroundItemsInformational(text) { return false }
    let n = norm(text)
    let markers = [
        "would like", "wants to", "wants access", "requesting access",
        "grant access", "allow access", "full disk access", "accessibility access",
        "automation", "screen recording", "microphone", "camera", "contacts",
        "calendars", "reminders", "photos", "input monitoring",
        "don't allow", "do not allow", "not now", "open system settings",
        "privacy & security", "privacy and security",
    ]
    for m in markers where n.contains(m) { return true }
    if n.contains("allow") && !hasBackgroundActivityBodyPair(n) { return true }
    return false
}

enum NoticeKind { case backgroundItems, permission, unknown }

func classifyOCR(_ lines: [String]) -> NoticeKind {
    if lines.isEmpty { return .unknown }
    let combined = lines.joined(separator: "\n")
    if isBackgroundItemsInformational(combined) { return .backgroundItems }
    if isPermissionPrompt(combined) { return .permission }
    return .unknown
}

let front = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? "?"
out("frontmost_bundle=\(front)")
if front == "com.apple.loginwindow" {
    out("FAIL: Mac appears locked (loginwindow is frontmost). Unlock and log in, then re-run verify.")
    exit(10)
}

if CGDisplayIsAsleep(CGMainDisplayID()) != 0 {
    out("FAIL: display is asleep — wake the Mac and re-run verify.")
    exit(12)
}

let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] ?? []
struct WinInfo { let id: Int; let owner: String; let layer: Int; let onscreen: Bool }
var notif: [WinInfo] = []
for w in windows {
    let owner = (w["kCGWindowOwnerName"] as? String) ?? ""
    let layer = w["kCGWindowLayer"] as? Int ?? -1
    let onscreen = (w["kCGWindowIsOnscreen"] as? Int ?? 0) == 1
    guard let id = w["kCGWindowNumber"] as? Int else { continue }
    let ownerLow = owner.lowercased()
    if ownerLow.contains("usernotificationcenter")
        || ownerLow.contains("notification centre")
        || ownerLow.contains("notification center") {
        if layer >= 0 && layer <= 25 && onscreen {
            notif.append(WinInfo(id: id, owner: owner, layer: layer, onscreen: onscreen))
        }
    }
}

func ocrLines(_ winId: Int) -> [String] {
    let path = "/tmp/hearth-preflight-win.png"
    try? FileManager.default.removeItem(atPath: path)
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    p.arguments = ["-x", "-o", "-l", String(winId), path]
    try? p.run()
    p.waitUntilExit()
    guard let img = NSImage(contentsOfFile: path),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return [] }
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    try? VNImageRequestHandler(cgImage: cg).perform([req])
    return (req.results ?? []).compactMap { $0.topCandidates(1).first?.string }
}

guard !notif.isEmpty else {
    out("PREFLIGHT=OK")
    exit(0)
}

out("permission_dialog_detected=true count=\(notif.count)")
var sawBackgroundOnly = false
var sawBlocking = false
for w in notif {
    out("dialog owner=\(w.owner) layer=\(w.layer) win_id=\(w.id)")
    let lines = ocrLines(w.id)
    if !lines.isEmpty {
        out("--- ocr ---")
        for line in lines.prefix(20) {
            out("  \(line.prefix(200))")
        }
    } else {
        out("--- ocr unavailable (Screen Recording permission may be missing) ---")
    }
    switch classifyOCR(lines) {
    case .backgroundItems:
        sawBackgroundOnly = true
        out(backgroundWarn)
    case .permission:
        sawBlocking = true
    case .unknown:
        sawBlocking = true
    }
}

if sawBlocking {
    out("FAIL: Dismiss or complete the macOS permission prompt, then re-run verify. (Do not automate clicking it.)")
    exit(11)
}

if sawBackgroundOnly {
    out("PREFLIGHT=OK (informational notification only)")
    exit(0)
}

out("FAIL: Dismiss or complete the macOS permission prompt, then re-run verify. (Do not automate clicking it.)")
exit(11)