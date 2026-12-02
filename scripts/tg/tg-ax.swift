import AppKit
import ApplicationServices
let pid = NSRunningApplication.runningApplications(withBundleIdentifier: "ru.keepcoder.Telegram").first!.processIdentifier
let app = AXUIElementCreateApplication(pid)
func attr(_ e: AXUIElement, _ a: String) -> CFTypeRef? { var v: CFTypeRef?; return AXUIElementCopyAttributeValue(e, a as CFString, &v) == .success ? v : nil }
func s(_ e: AXUIElement, _ a: String) -> String { (attr(e, a) as? String) ?? "" }
var n = 0
func walk(_ e: AXUIElement, _ d: Int) {
    if d > 14 || n > 120 { return }
    let role = s(e, "AXRole"), title = s(e, "AXTitle"), desc = s(e, "AXDescription"), ph = s(e, "AXPlaceholderValue")
    var val = ""; if let v = attr(e, "AXValue") { val = role.contains("Text") && (role == "AXTextArea" || role == "AXTextField") ? "<\(String(describing: v).count) chars>" : String(describing: v).replacingOccurrences(of: "\n", with: " ") }
    if !(title + desc + val + ph).isEmpty || role == "AXButton" || role == "AXTextArea" || role == "AXTextField" {
        n += 1; print(String(repeating: " ", count: min(d, 10)) + "\(role) t=\(title.prefix(60)) d=\(desc.prefix(60)) ph=\(ph.prefix(40)) v=\(val.prefix(70))")
    }
    for c in (attr(e, "AXChildren") as? [AXUIElement]) ?? [] { walk(c, d + 1) }
}
var w: CFTypeRef?
let err = AXUIElementCopyAttributeValue(app, "AXWindows" as CFString, &w)
let wins = (w as? [AXUIElement]) ?? []
print("AXWindows err=\(err.rawValue) count=\(wins.count)")
for win in wins { print("== window title=\(s(win, "AXTitle")) minimized=\(String(describing: attr(win, "AXMinimized")))"); walk(win, 0) }