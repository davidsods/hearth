// tg-drive: drive the Telegram macOS app when its window is invisible to Accessibility.
// modes: probe | ocr | send "text".  Verifies the open chat is the Hearth bot via OCR before any input.
import AppKit
import ApplicationServices
import Vision
import CoreGraphics

let TG = "ru.keepcoder.Telegram"
let args = CommandLine.arguments
let mode = args.count > 1 ? args[1] : "probe"
func out(_ s: String) { print(s); fflush(stdout) }

guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: TG).first else { out("ERR no-telegram-process"); exit(10) }
let pid = app.processIdentifier
let axEl = AXUIElementCreateApplication(pid)

func tgWindow() -> (id: Int, rect: CGRect, onscreen: Bool)? {
    guard let l = CGWindowListCopyWindowInfo([.optionAll], kCGNullWindowID) as? [[String: Any]] else { return nil }
    var best: (Int, CGRect, Bool)? = nil
    for w in l where (w["kCGWindowOwnerPID"] as? Int32) == pid && (w["kCGWindowLayer"] as? Int) == 0 {
        guard let b = w["kCGWindowBounds"] as? [String: Any],
              let x = b["X"] as? CGFloat, let y = b["Y"] as? CGFloat, let ww = b["Width"] as? CGFloat, let hh = b["Height"] as? CGFloat,
              ww > 250, hh > 250 else { continue }
        let on = (w["kCGWindowIsOnscreen"] as? Int ?? 0) == 1
        if best == nil || (on && !best!.2) { best = (w["kCGWindowNumber"] as! Int, CGRect(x: x, y: y, width: ww, height: hh), on) }
    }
    return best
}
struct Line { let text: String; let x: CGFloat; let y: CGFloat }  // normalized, y from bottom
func ocrWindow(_ id: Int) -> [Line]? {
    let path = "/tmp/tg-drive-win.png"; try? FileManager.default.removeItem(atPath: path)
    let p = Process(); p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture"); p.arguments = ["-x", "-o", "-l", String(id), path]
    try? p.run(); p.waitUntilExit()
    guard let img = NSImage(contentsOfFile: path), let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return nil }
    let req = VNRecognizeTextRequest(); req.recognitionLevel = .accurate; req.usesLanguageCorrection = false
    try? VNImageRequestHandler(cgImage: cg).perform([req])
    return (req.results ?? []).compactMap { o in o.topCandidates(1).first.map { Line(text: $0.string, x: o.boundingBox.midX, y: o.boundingBox.midY) } }
}
func frontBundle() -> String { NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? "?" }

// 1. accessibility exposure
out("ax_trusted=\(AXIsProcessTrusted())")
for a in ["AXEnhancedUserInterface", "AXManualAccessibility"] { out("set \(a) -> \(AXUIElementSetAttributeValue(axEl, a as CFString, kCFBooleanTrue).rawValue)") }
Thread.sleep(forTimeInterval: 1.5)
var v: CFTypeRef?
let e = AXUIElementCopyAttributeValue(axEl, "AXWindows" as CFString, &v)
out("ax_windows err=\(e.rawValue) count=\((v as? [Any])?.count ?? -1)")

// 2. window + OCR
guard let win = tgWindow() else { out("ERR no-cg-window"); exit(11) }
out("cg_window id=\(win.id) onscreen=\(win.onscreen) rect=\(win.rect)")
guard let lines = ocrWindow(win.id), !lines.isEmpty else { out("ERR ocr-empty (Screen Recording permission missing, or window blank)"); exit(12) }
let header = lines.filter { $0.y > 0.86 }
let headerText = header.map { $0.text }.joined(separator: " | ")
let hearthHeader = headerText.range(of: "hearth", options: .caseInsensitive) != nil
let composer = lines.first { $0.text.lowercased().contains("write a message") || $0.text.lowercased().contains("message") && $0.y < 0.12 }
out("header_text=\(headerText.prefix(160))")
out("hearth_in_header=\(hearthHeader) composer_found=\(composer != nil)")
let ok = hearthHeader && composer != nil
if mode == "probe" || mode == "ocr" {
    if mode == "ocr" || !ok {
        let body = lines.filter { $0.y <= 0.86 && $0.y > 0.10 }.sorted { $0.y > $1.y }
        for l in (ok ? body.suffix(12) : Array(body.prefix(8))) { out("  ocr y=\(String(format: "%.2f", l.y)) \(l.text.prefix(110))") }
    }
    out(ok ? "VERDICT=OK" : "VERDICT=NOT_HEARTH_CHAT")
    exit(ok ? 0 : 4)
}
guard mode == "send", args.count > 2, ok, let comp = composer else { out("VERDICT=NOT_HEARTH_CHAT (refusing to send)"); exit(4) }
let text = args[2]

// 3. bring to front, verify, click composer, type
app.unhide()
for _ in 0..<6 { app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps]); Thread.sleep(forTimeInterval: 0.7); if frontBundle() == TG { break } }
guard frontBundle() == TG else { out("ERR cannot-bring-telegram-to-front frontmost=\(frontBundle())"); exit(20) }
guard let w2 = tgWindow(), w2.onscreen else { out("ERR window-not-onscreen"); exit(21) }
// confirm again after activation (chat could have changed)
guard let l2 = ocrWindow(w2.id), l2.filter({ $0.y > 0.86 }).map({ $0.text }).joined().range(of: "hearth", options: .caseInsensitive) != nil,
      let comp2 = l2.first(where: { $0.text.lowercased().contains("write a message") || $0.text.lowercased().contains("message") && $0.y < 0.12 }) else { out("ERR chat-changed-before-send"); exit(4) }
_ = comp
let px = w2.rect.minX + max(comp2.x, 0.3) * w2.rect.width * 0.6 + w2.rect.width * 0.1
let py = w2.rect.minY + (1 - comp2.y) * w2.rect.height
let pt = CGPoint(x: min(px, w2.rect.maxX - 40), y: py)
out("click composer at \(Int(pt.x)),\(Int(pt.y))")
for t in [CGEventType.leftMouseDown, .leftMouseUp] { CGEvent(mouseEventSource: nil, mouseType: t, mouseCursorPosition: pt, mouseButton: .left)?.post(tap: .cghidEventTap); usleep(80000) }
Thread.sleep(forTimeInterval: 0.6)
guard frontBundle() == TG else { out("ERR lost-focus-after-click frontmost=\(frontBundle())"); exit(22) }
for u in text.utf16 {
    var c = u
    for down in [true, false] { let ev = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: down)!; ev.keyboardSetUnicodeString(stringLength: 1, unicodeString: &c); ev.post(tap: .cghidEventTap); usleep(12000) }
}
Thread.sleep(forTimeInterval: 0.5)
guard frontBundle() == TG else { out("ERR lost-focus-before-return frontmost=\(frontBundle())"); exit(22) }
for down in [true, false] { CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: down)?.post(tap: .cghidEventTap); usleep(40000) }
out("SENT")