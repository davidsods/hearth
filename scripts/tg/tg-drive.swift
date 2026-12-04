// tg-drive: drive the Telegram macOS app when its window is invisible to Accessibility.
// modes: probe | ocr | send "text" | raise.  Verifies the open chat is the Hearth bot via OCR before any input.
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
        let area = ww * hh
        if let cur = best {
            let curArea = cur.1.width * cur.1.height
            let prefer = (on && !cur.2) || (on == cur.2 && area > curArea)
            if prefer { best = (w["kCGWindowNumber"] as! Int, CGRect(x: x, y: y, width: ww, height: hh), on) }
        } else {
            best = (w["kCGWindowNumber"] as! Int, CGRect(x: x, y: y, width: ww, height: hh), on)
        }
    }
    return best
}

func raiseTelegramOnCurrentSpace() {
    app.unhide()
    app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
    Thread.sleep(forTimeInterval: 0.4)
    var w: CFTypeRef?
    if AXUIElementCopyAttributeValue(axEl, "AXWindows" as CFString, &w) == .success, let wins = w as? [AXUIElement] {
        for win in wins {
            AXUIElementSetAttributeValue(win, "AXMinimized" as CFString, kCFBooleanFalse)
            AXUIElementPerformAction(win, "AXRaise" as CFString)
        }
    }
    for _ in 0..<4 {
        app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
        Thread.sleep(forTimeInterval: 0.35)
    }
}

if mode == "raise" {
    raiseTelegramOnCurrentSpace()
    if let win = tgWindow() {
        out("cg_window id=\(win.id) onscreen=\(win.onscreen) rect=\(win.rect)")
        exit(win.onscreen ? 0 : 21)
    }
    out("ERR no-cg-window-after-raise")
    exit(11)
}

struct Line { let text: String; let x: CGFloat; let y: CGFloat }  // normalized, y from bottom

func imageMostlyBlack(_ cg: CGImage) -> Bool {
    let w = cg.width, h = cg.height
    guard w > 0, h > 0 else { return true }
    let pts = [(w / 2, h / 2), (w / 8, h / 8), (7 * w / 8, h / 8), (w / 8, 7 * h / 8), (7 * w / 8, 7 * h / 8)]
    var dark = 0
    for (x, y) in pts {
        guard let data = cg.dataProvider?.data, let ptr = CFDataGetBytePtr(data) else { continue }
        let bpr = cg.bytesPerRow
        let bpp = cg.bitsPerPixel / 8
        let off = y * bpr + x * bpp
        guard off + 2 < CFDataGetLength(data) else { continue }
        let r = Int(ptr[off]), g = Int(ptr[off + 1]), b = Int(ptr[off + 2])
        if r < 18 && g < 18 && b < 18 { dark += 1 }
    }
    return dark >= 4
}

enum OcrCapture { case noImage, mostlyBlack, lines([Line]) }

func ocrWindow(_ id: Int) -> OcrCapture {
    let path = "/tmp/tg-drive-win.png"; try? FileManager.default.removeItem(atPath: path)
    let p = Process(); p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture"); p.arguments = ["-x", "-o", "-l", String(id), path]
    try? p.run(); p.waitUntilExit()
    guard FileManager.default.fileExists(atPath: path),
          let img = NSImage(contentsOfFile: path),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        return .noImage
    }
    if imageMostlyBlack(cg) { return .mostlyBlack }
    let req = VNRecognizeTextRequest(); req.recognitionLevel = .accurate; req.usesLanguageCorrection = false
    try? VNImageRequestHandler(cgImage: cg).perform([req])
    let lines = (req.results ?? []).compactMap { o in o.topCandidates(1).first.map { Line(text: $0.string, x: o.boundingBox.midX, y: o.boundingBox.midY) } }
    return .lines(lines)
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
if !win.onscreen { out("WARN telegram-window-offscreen") }

let capture = ocrWindow(win.id)
let lines: [Line]
switch capture {
case .noImage:
    out("ERR capture-no-image (grant Screen Recording for Terminal or tg-drive)")
    exit(13)
case .mostlyBlack:
    out("ERR capture-all-black-offscreen")
    exit(12)
case .lines(let lns):
    guard !lns.isEmpty else {
        if !win.onscreen {
            out("ERR ocr-empty-offscreen")
        } else {
            out("ERR ocr-empty (chat header not readable — focus the Hearth bot chat)")
        }
        exit(12)
    }
    lines = lns
}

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
let sendCapture = ocrWindow(w2.id)
guard case .lines(let l2) = sendCapture, !l2.isEmpty,
      l2.filter({ $0.y > 0.86 }).map({ $0.text }).joined().range(of: "hearth", options: .caseInsensitive) != nil,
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