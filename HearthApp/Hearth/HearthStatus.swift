import Foundation

enum HearthMenuState: String, Equatable {
    case off
    case starting
    case working
    case needsAttention = "needs_attention"
}

struct HearthStatusSnapshot: Equatable {
    let state: HearthMenuState
    let summary: String
    let fixAction: String
    let fixLabel: String
    let crashLoop: Bool

    static let unknown = HearthStatusSnapshot(
        state: .starting,
        summary: "Checking Hearth…",
        fixAction: "none",
        fixLabel: "",
        crashLoop: false
    )

    var statusColor: String {
        switch state {
        case .working: return "green"
        case .starting: return "yellow"
        case .needsAttention: return "orange"
        case .off: return "gray"
        }
    }

    var titleLine: String {
        switch state {
        case .working: return "Working"
        case .starting: return "Starting"
        case .needsAttention: return "Needs attention"
        case .off: return "Off"
        }
    }

    static func parse(jsonData: Data) -> HearthStatusSnapshot? {
        guard let json = try? JSONSerialization.jsonObject(with: jsonData) as? [String: Any],
              let stateRaw = json["state"] as? String,
              let state = HearthMenuState(rawValue: stateRaw),
              let summary = json["summary"] as? String else {
            return nil
        }
        let fixAction = json["fix_action"] as? String ?? "none"
        let fixLabel = json["fix_label"] as? String ?? ""
        let crashLoop = json["crash_loop"] as? Bool ?? false
        return HearthStatusSnapshot(
            state: state,
            summary: summary,
            fixAction: fixAction,
            fixLabel: fixLabel,
            crashLoop: crashLoop
        )
    }
}

enum HearthSelfHeal {
    static func startOllamaOnce() {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/bash")
        proc.arguments = ["-lc", "command -v brew >/dev/null && brew services start ollama"]
        try? proc.run()
    }
}