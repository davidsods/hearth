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
    var onlyModelMissing = false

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

    func canFinishOnboarding(deferred: Bool, enabled: Bool = MacPreflightService.qwenEnabled) -> Bool {
        state == .working || (enabled && deferred && onlyModelMissing)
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
        let checks = json["checks"] as? [String: [String: Any]]
        let onlyModelMissing = state == .needsAttention && !crashLoop
            && checks?["model"]?["ok"] as? Bool == false
            && ["daemon_process", "ollama", "telegram"].allSatisfy { checks?[$0]?["ok"] as? Bool == true }
        return HearthStatusSnapshot(
            state: state,
            summary: summary,
            fixAction: fixAction,
            fixLabel: fixLabel,
            crashLoop: crashLoop,
            onlyModelMissing: onlyModelMissing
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
