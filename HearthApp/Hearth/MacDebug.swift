#if DEBUG
import AppKit
import SwiftUI

/// The development Debug destination (HEA-510). It only reads, and shows only the fields listed here.
/// `mac-debug` sends numbers, times and fixed words; a missing value is "Unknown", and no answer at all is "Unavailable".
struct MacDebugReport: Decodable {
    enum Value: Decodable {
        case text(String)
        init(from decoder: Decoder) throws {
            let value = try decoder.singleValueContainer()
            if let number = try? value.decode(Int.self) { self = .text(String(number)) } else { self = .text(try value.decode(String.self)) }
        }
    }
    struct Event: Decodable, Hashable {
        let at, run, step, outcome: String
        let attempts: Int
        let reason: String?
        var line: String {
            "\(at)  \(run)  \(step) \(outcome)" + (attempts > 1 ? "  attempts=\(attempts)" : "") + (reason.map { "  reason=\($0)" } ?? "")
        }
    }
    typealias Fields = [String: Value?]
    let runtime, model, access, delivery: Fields
    let checks: [Fields]
    let events: [Event]
}

struct MacDebugContent {
    enum Section: String, CaseIterable { case runtime = "Runtime", model = "Model", access = "Access", checks = "Checks", delivery = "Delivery", events = "Event Log" }
    struct Row: Hashable { let label, value: String }
    static let fields: [Section: [String]] = [
        .runtime: ["App version", "Source revision", "Service version", "Platform", "Launch state", "Process", "Last heartbeat", "Restarts", "Last exit code",
                   "Recent errors", "Storage location", "Storage health", "Disk available", "Hearth browser"],
        .model: ["Provider", "Endpoint", "Model", "Context window", "Last call", "Last duration", "Tokens in / out", "Last tool", "Last error"],
        .access: ["Calendar permission", "Mail permission", "Files permission", "Notification permission",
                  "Calendar scope", "Mail scope", "Files scope", "Pending approvals"],
        .checks: ["Chat", "Check", "State", "Schedule", "Time zone", "Condition", "Next run", "Last run", "Run ID", "Last result",
                  "Retries in last run", "Missed runs", "Duplicates stopped"],
        .delivery: ["Last update", "Run ID", "Chat write", "Chat write retries", "Chat write failure", "Notification", "Notification retries",
                    "Notification failure", "Backlog", "Telegram"],
    ]
    var report: MacDebugReport?
    /// What only the app knows: its version and revision, macOS permissions and the Telegram link.
    var app: [String: String] = [:]

    /// One group of rows, or one per check.
    func groups(_ section: Section) -> [[Row]] {
        let sources: [MacDebugReport.Fields?] = switch section {
        case .runtime: [report?.runtime]
        case .model: [report?.model]
        case .access: [report?.access]
        case .delivery: [report?.delivery]
        case .checks: report.map { $0.checks.map(Optional.some) } ?? [nil]
        case .events: []
        }
        return sources.map { source in
            Self.fields[section, default: []].map { label in
                if let own = app[label] { return Row(label: label, value: own) }
                guard let source else { return Row(label: label, value: "Unavailable") }
                if case let .text(value)?? = source[label] { return Row(label: label, value: value) }
                return Row(label: label, value: "Unknown")
            }
        }
    }

    func log(run: String? = nil) -> [String] {
        guard let report else { return ["Unavailable"] }
        let lines = report.events.filter { run == nil || $0.run == run }.map(\.line)
        return lines.isEmpty ? ["No runs recorded"] : lines
    }

    var runs: [String] { (report?.events ?? []).reversed().reduce(into: []) { if !$0.contains($1.run) { $0.append($1.run) } } }

    func lines(_ section: Section) -> [String] {
        if section == .events { return log() }
        let groups = groups(section)
        return groups.isEmpty ? ["No checks"] : groups.flatMap { $0.map { "\($0.label): \($0.value)" } }
    }

    /// Copied diagnostics: exactly what the panel shows.
    var text: String { Section.allCases.map { ([$0.rawValue] + lines($0)).joined(separator: "\n") }.joined(separator: "\n\n") }

    @MainActor static func load(support: URL, status: FirstLaunchFlow.Permission, report: () async throws -> Data) async -> Self {
        var content = Self(report: try? JSONDecoder().decode(MacDebugReport.self, from: await report()))
        let info = Bundle.main.infoDictionary
        content.app["App version"] = (info?["CFBundleShortVersionString"] as? String).map { "\($0) (\(info?["CFBundleVersion"] as? String ?? "?")) · development" } ?? "Unknown"
        let revision = Bundle.main.url(forResource: "source-revision", withExtension: "txt")
            .flatMap { try? String(contentsOf: $0, encoding: .utf8) }?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        content.app["Source revision"] = revision.isEmpty ? "Not stamped" : revision
        for (connection, label) in [(FirstLaunchConnection.calendar, "Calendar"), (.email, "Mail"), (.files, "Files"), (.notifications, "Notification")] {
            content.app["\(label) permission"] = await status(connection, false).rawValue
        }
        content.app["Telegram"] = TelegramConnection.enabled(in: support)
            ? TelegramLinkStore(support: support).state?.chatId == nil ? "Not linked" : "Linked" : "Off"
        return content
    }
}

struct MacDebug: View {
    let support: URL
    let status: FirstLaunchFlow.Permission
    var report: () async throws -> Data = { try await DaemonManager.shared.macDebug() }
    @State private var content: MacDebugContent?
    @State private var section = MacDebugContent.Section.runtime
    @State private var run: String?
    @State private var refreshes = 0

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("Debug").font(.title2.weight(.semibold)).accessibilityAddTraits(.isHeader)
                Spacer()
                Button("Refresh") { refreshes += 1 }
                Button("Copy Diagnostics") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(content?.text ?? "", forType: .string)
                }
                .disabled(content == nil)
            }
            Text("Message text, titles, account names, credentials and tokens are left out.").font(.callout)
            Picker("Debug category", selection: $section) {
                ForEach(MacDebugContent.Section.allCases, id: \.self) { Text($0.rawValue) }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            Divider()
            if let content { ScrollView { detail(content) } } else { ProgressView("Reading diagnostics…") }
        }
        .frame(maxWidth: 680)
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .accessibilityIdentifier("workspace-debug")
        .task(id: refreshes) { content = await .load(support: support, status: status, report: report) }
    }

    @ViewBuilder private func detail(_ content: MacDebugContent) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            if section == .events {
                Picker("Run", selection: $run) {
                    Text("All runs").tag(String?.none)
                    ForEach(content.runs, id: \.self) { Text($0).tag(String?.some($0)) }
                }
                .frame(maxWidth: 260)
                Text(content.log(run: run).joined(separator: "\n")).font(.system(.callout, design: .monospaced))
            } else {
                let groups = content.groups(section)
                if groups.isEmpty { Text("No checks") }
                ForEach(Array(groups.enumerated()), id: \.offset) { index, rows in
                    if index > 0 { Divider() }
                    ForEach(rows, id: \.self) { row in
                        HStack(alignment: .firstTextBaseline) {
                            Text(row.label).frame(width: 170, alignment: .leading)
                            Text(row.value).fontWeight(.medium)
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
            }
        }
        .textSelection(.enabled)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}
#endif
