// hearth-preflight: block mac-verify when the Mac is locked or a permission banner is up.
// Prints human-readable lines to stdout; exit 10 = locked, 11 = permission dialog visible.
import AppKit
import ApplicationServices
import CoreGraphics
import Vision

func out(_ s: String) { print(s); fflush(stdout) }

let front = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? "?"
out("frontmost_bundle=\(front)")
if front == "com.apple.loginwindow" {
    out("FAIL: Mac appears locked (loginwindow is frontmost). Unlock and log in, then re-run verify.")
    exit(10)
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

if !notif.isEmpty {
    out("permission_dialog_detected=true count=\(notif.count)")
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
    }
    out("FAIL: Dismiss or complete the macOS permission prompt, then re-run verify. (Do not automate clicking it.)")
    exit(11)
}

out("PREFLIGHT=OK")
exit(0)