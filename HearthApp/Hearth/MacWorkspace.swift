import AppKit
import EventKit
import OSAKit
import SwiftUI
import UniformTypeIdentifiers
import UserNotifications

enum WorkspacePalette {
    static let salt = color(0xF1F1F0)
    static let slate = color(0xDADBE2)
    static let ink = color(0x222438)
    static let cobalt = color(0x384BDF)

    private static func color(_ hex: UInt32) -> Color {
        Color(.sRGB, red: Double(hex >> 16) / 255, green: Double((hex >> 8) & 255) / 255,
              blue: Double(hex & 255) / 255)
    }
}

struct MacWorkspace: View {
    static let flag = "hearth.macWorkspace.enabled"
    static let windowID = "mac-workspace"
    static var enabled: Bool { UserDefaults.standard.bool(forKey: flag) }
    static let sidebarIconFlag = "hearth.macWorkspace.sidebarIcon.enabled"
    private static let sidebarIcon = Bundle.main.url(forResource: "AppIcon", withExtension: "icns")
        .flatMap { NSImage(contentsOf: $0) }

    static let connectFilesFlag = "hearth.macWorkspace.connectFiles.enabled"
    static let startConnectionsEngineFlag = "hearth.macWorkspace.startEngineFromConnections.enabled"
    static let connectPersonalSourcesFlag = "hearth.macWorkspace.connectContactsAndNotes.enabled"
    static let connectNotificationsFlag = "hearth.macWorkspace.connectNotifications.enabled"
    static let sleepNoticeFlag = "hearth.macWorkspace.sleepNotice.enabled"

    @AppStorage("hearth.macWorkspace.whatLeftYourMac.enabled") private var privacyHistoryEnabled = false
    @AppStorage("hearth.macWorkspace.starterPreview.enabled") private var starterPreviewEnabled = true
    @State private var connectionOrigin: URL?
    @State private var preferredConnection: FirstLaunchConnection?
    @State private var starterPreview: (chat: URL, response: DaemonManager.MacCheckReply)?
    @State private var activatingStarter = false
    @State private var starterError: String?
    @State private var ideaScopeRevision = UUID()
    @State private var dayOneIdeas: (request: DayOneRequest, ideas: [DaemonManager.MacDayOneIdea])?
    private let ideasDaemon: DaemonManager

    private struct DayOneRequest: Equatable {
        let chat: URL
        let calendar: ConnectionScopes.Calendar?
        let email: ConnectionScopes.Mailbox?
        let revision: UUID
    }

    private enum Destination: Hashable { case chat(URL), connections, activity, privacyHistory, debug }

    @State private var locked = AppLock.requiredAtLaunch
    @State private var store: WorkspaceChats
    @State private var destination: Destination?
    @State private var showArchived = false
    @State private var archivePrompt: WorkspaceChats.ArchiveActiveCheckPrompt?
    @State private var renaming = false
    @State private var renameTarget: URL?
    @State private var renameDraft = ""
    @State private var finding = false
    @State private var jump: SearchHit?
    @State private var passage: SearchHit?
    @AccessibilityFocusState private var focusedHit: SearchHit.ID?
    @State private var focusNewChat: URL?
    @FocusState private var composerFocused: Bool
    @State private var composerAnchor = ComposerAnchor()
    private static let composerContentType = NSTextContentType(rawValue: "hearth.chatMessage")
    private static let composerLabel = "Message Hearth"
    private static let composerHelp = "Shift-Return adds a new line. Return sends the message."

    private static func composerField(in view: NSView) -> NSTextField? {
        if let field = view as? NSTextField, field.contentType == composerContentType { return field }
        return view.subviews.lazy.compactMap { composerField(in: $0) }.first
    }

    // Resolve the field editor in this workspace only, without a global event monitor.
    private struct ComposerAnchor: NSViewRepresentable {
        final class Reference { weak var view: NSView? }
        let reference = Reference()

        func makeNSView(context: Context) -> NSView {
            let view = NSView()
            reference.view = view
            return view
        }
        func updateNSView(_ view: NSView, context: Context) { reference.view = view }
    }
    typealias PersonalPermission = @MainActor (PersonalConnection) async -> FirstLaunchOutcome
    @State private var connectingPersonalSource = false
    private let requestPersonalPermission: PersonalPermission

    typealias CalendarCatalog = @MainActor () -> [ConnectionScopes.Calendar]
    private let listCalendars: CalendarCatalog

    @MainActor static func eventKitCalendars() -> [ConnectionScopes.Calendar] {
        EKEventStore().calendars(for: .event).map {
            .init(id: $0.calendarIdentifier, label: "\($0.title) · \($0.source.title)")
        }
    }

    typealias FolderChooser = @MainActor () async -> [URL]?
    private let chooseFolders: FolderChooser
    private let connectionStatus: FirstLaunchFlow.Permission

    @State private var failedCopy: SearchHit.ID?
    var writeReply: (String) -> Bool = { text in
        let board = NSPasteboard.general
        board.prepareForNewContents(with: .currentHostOnly)
        return board.setString(text, forType: .string)
    }

    private let navigation: SettingsNavigation?
    private let authenticate: AppLock.Authenticate
    private let screenLockCenter: NotificationCenter

    init(store: WorkspaceChats, navigation: SettingsNavigation? = nil,
         authenticate: @escaping AppLock.Authenticate = {
             await AppLock.authenticate(reason: "Unlock your Hearth workspace")
         },
         screenLockCenter: NotificationCenter = DistributedNotificationCenter.default(),
         chooseFolders: @escaping FolderChooser = MacWorkspace.openFolderChooser,
         requestPersonalPermission: @escaping PersonalPermission = FirstLaunchMac.requestPersonalConnection,
         listCalendars: @escaping CalendarCatalog = MacWorkspace.eventKitCalendars,
         connectionStatus: @escaping FirstLaunchFlow.Permission = FirstLaunchMac.permission) {
        _store = State(initialValue: store)
        ideasDaemon = DaemonManager(paths: HearthPaths(support: store.support))
        self.navigation = navigation
        self.authenticate = authenticate
        self.screenLockCenter = screenLockCenter
        self.connectionStatus = connectionStatus
        self.listCalendars = listCalendars
        self.requestPersonalPermission = requestPersonalPermission
        self.chooseFolders = chooseFolders
    }

    @MainActor static func openFolderChooser() async -> [URL]? {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = true
        return await panel.begin() == .OK ? panel.urls : nil
    }

    var body: some View {
        Group {
            if locked {
                WorkspaceUnlockScreen(authenticate: authenticate) { locked = false }
            } else {
                workspace
            }
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.willSleepNotification)) { _ in
            locked = AppLock.requiredAtLaunch
        }
        .onReceive(screenLockCenter.publisher(for: .init("com.apple.screenIsLocked"))) { _ in
            locked = AppLock.requiredAtLaunch
        }
    }

    private var workspace: some View {
        HStack(spacing: 0) {
            rail
            Divider()
            detail.frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .frame(minWidth: 660, minHeight: 420)
        .background(composerAnchor.allowsHitTesting(false).accessibilityHidden(true))
        .background(WorkspacePalette.salt)
        .foregroundStyle(WorkspacePalette.ink)
        .tint(WorkspacePalette.cobalt)
        .preferredColorScheme(.light)
        .task {
            store.load()
            if destination == nil, let chat = store.activeChats.last { destination = .chat(chat.id) }
        }
        .onChange(of: store.target, initial: true) { _, target in
            guard let target else { return }
            finding = false
            jump = nil
            passage = nil
            destination = .chat(target.chat)
        }
        .onChange(of: destination) { _, next in
            failedCopy = nil
            dayOneIdeas = nil
            if let passage, next != .chat(passage.id.chat) { self.passage = nil }
            if case let .chat(id) = next, store.archivedChats.contains(where: { $0.id == id }) {
                showArchived = true
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: ConnectionScopes.ideaSourcesChanged)) { change in
            guard change.object as? URL == store.support else { return }
            ideaScopeRevision = UUID()
            dayOneIdeas = nil
        }
        .onDisappear { dayOneIdeas = nil }
        .onChange(of: privacyHistoryEnabled) { _, enabled in
            if !enabled, destination == .privacyHistory {
                destination = store.activeChats.last.map { .chat($0.id) }
            }
        }
        .onChange(of: navigation?.request, initial: true) { _, request in
            navigation?.consume(request) { openConnections() }
        }
        .alert(WorkspaceChats.ArchiveActiveCheckPrompt.title, isPresented: Binding(
            get: { archivePrompt != nil },
            set: { if !$0 { archivePrompt = nil } }
        ), presenting: archivePrompt) { prompt in
            ForEach(prompt.actions, id: \.title) { action in
                Button(action.title, role: action.isCancel ? .cancel : nil, action: action.perform)
            }
        } message: { prompt in
            Text(prompt.message)
        }
        .alert("Rename Chat", isPresented: $renaming, presenting: renameTarget) { id in
            TextField("Chat name", text: $renameDraft)
            Button("Cancel", role: .cancel) { renameDraft = "" }
            Button("Save") {
                let name = renameDraft
                renameDraft = ""
                Task { await store.rename(name, in: id) }
            }
        }
    }

    struct SidebarPosition: Equatable {
        let index: Int
        let total: Int

        var marker: String { "\(index)/\(total)" }
        func spokenTitle(_ title: String) -> String { "\(title), \(index) of \(total)" }
    }

    private static func displayTitle(_ chat: WorkspaceChats.Chat) -> String {
        chat.readable ? chat.title : "Unavailable Chat"
    }

    // Count oldest first so appending a namesake preserves the earlier rows’ numbers.
    static func duplicatePositions(in chats: [WorkspaceChats.Chat]) -> [URL: SidebarPosition] {
        var positions: [URL: SidebarPosition] = [:]
        for group in Dictionary(grouping: chats, by: displayTitle).values where group.count > 1 {
            for (offset, chat) in group.enumerated() {
                positions[chat.id] = SidebarPosition(index: offset + 1, total: group.count)
            }
        }
        return positions
    }

    // Search only saved names and readable history.
    struct SavedTranscript {
        let id: URL
        let title: String
        let customTitle: String?
        // Resolve the visible text once per snapshot, not on each keystroke.
        // Retain the original row for exact stale-result checks.
        let messages: [(source: FirstLocalChatMessage, displayed: String)]

        @MainActor static func readable(in chats: [WorkspaceChats.Chat]) -> [Self] {
            let positions = duplicatePositions(in: chats)
            return chats.reversed().compactMap { chat in
                guard chat.readable else { return nil }
                return Self(id: chat.id, title: positions[chat.id]?.spokenTitle(chat.title) ?? chat.title,
                            customTitle: chat.customTitle,
                            messages: chat.messages.map { row in
                                (row, ReplyText(row)?.bodyText.string ?? row.content)
                            })
            }
        }
    }

    struct SearchHit: Identifiable, Equatable {
        struct ID: Hashable { let chat: URL; let offset: Int }

        let id: ID
        let title, role, content: String
        let update: String?
        let excerpt: String
        let range: NSRange
        var isTitleMatch: Bool { id.offset == -1 }

        func isCurrent(in chats: [WorkspaceChats.Chat]) -> Bool {
            guard let chat = chats.first(where: { $0.id == id.chat }), chat.readable else { return false }
            if isTitleMatch { return chat.customTitle == content }
            guard chat.messages.indices.contains(id.offset) else { return false }
            let row = chat.messages[id.offset]
            // The stored UTF-16 range requires identical source units even for
            // canonically equivalent Unicode strings.
            return row.role == role && row.content.utf16.elementsEqual(content.utf16) && row.update == update
        }

        // Match each query gap to one complete whitespace run. Keeping both
        // boundaries in the displayed string preserves its original UTF-16 span.
        private static func match(_ words: [String], in text: String) -> Range<String.Index>? {
            guard let first = words.first else { return nil }
            var start = text.startIndex
            while let candidate = text.range(of: first, options: [.caseInsensitive, .literal],
                                             range: start..<text.endIndex) {
                var end = candidate.upperBound
                var matched = true
                for word in words.dropFirst() {
                    let next = text[end...].drop(while: \.isWhitespace).startIndex
                    guard next > end, let part = text.range(of: word, options: [.caseInsensitive, .literal, .anchored],
                                                           range: next..<text.endIndex) else {
                        matched = false
                        break
                    }
                    end = part.upperBound
                }
                if matched { return candidate.lowerBound..<end }
                start = text.index(after: candidate.lowerBound)
            }
            return nil
        }

        static func matches(_ query: String, in chats: [SavedTranscript]) -> [Self] {
            let words = query.split(whereSeparator: \.isWhitespace).map(String.init)
            guard !words.isEmpty else { return [] }
            var hits: [Self] = []
            for chat in chats {
                if let name = chat.customTitle, match(words, in: name) != nil {
                    hits.append(Self(id: ID(chat: chat.id, offset: -1), title: chat.title, role: "",
                                     content: name, update: nil, excerpt: "", range: NSRange()))
                }
                for (offset, message) in chat.messages.enumerated() {
                    let (row, text) = message
                    guard row.role == "user" || row.role == "assistant",
                          let range = match(words, in: text) else { continue }
                    let start = text.index(range.lowerBound, offsetBy: -24, limitedBy: text.startIndex) ?? text.startIndex
                    let end = text.index(range.upperBound, offsetBy: 48, limitedBy: text.endIndex) ?? text.endIndex
                    let excerpt = (start == text.startIndex ? "" : "…") +
                        text[start..<end].split(whereSeparator: \.isWhitespace).joined(separator: " ") +
                        (end == text.endIndex ? "" : "…")
                    hits.append(Self(id: ID(chat: chat.id, offset: offset), title: chat.title, role: row.role,
                                     content: row.content, update: row.update, excerpt: excerpt, range: NSRange(range, in: text)))
                }
            }
            return hits
        }
    }

    // Use the sheet’s own AppKit field editor. A second SwiftUI TextField
    // can detach the composer's shared editor and discard its undo history.
    private struct QueryField: NSViewRepresentable {
        @Binding var text: String
        let move: (Int) -> Void
        let submit: (String) -> Void
        let cancel: () -> Void
        func makeCoordinator() -> Coordinator { Coordinator(self) }
        func makeNSView(context: Context) -> NSTextField {
            let field = NSTextField()
            let prompt = WorkspaceChats.readableTitlesEnabled ? "Search chat names and messages" : "Search saved messages"
            field.placeholderString = prompt
            field.setAccessibilityLabel(prompt)
            field.delegate = context.coordinator
            DispatchQueue.main.async { field.window?.makeFirstResponder(field) }
            return field
        }

        func updateNSView(_ field: NSTextField, context: Context) { context.coordinator.input = self }

        final class Coordinator: NSObject, NSTextFieldDelegate {
            var input: QueryField
            init(_ input: QueryField) { self.input = input }

            func controlTextDidChange(_ notification: Notification) {
                if let field = notification.object as? NSTextField { input.text = field.stringValue }
            }

            func control(_ control: NSControl, textView: NSTextView, doCommandBy command: Selector) -> Bool {
                switch command {
                case #selector(NSResponder.moveDown(_:)): input.move(1)
                case #selector(NSResponder.moveUp(_:)): input.move(-1)
                case #selector(NSResponder.insertNewline(_:)): input.submit(textView.string)
                case #selector(NSResponder.cancelOperation(_:)): input.cancel()
                default: return false
                }
                return true
            }
        }
    }

    private struct ChatSearch: View {
        let chats: [SavedTranscript]
        let open: (SearchHit) -> Void
        @Environment(\.dismiss) private var dismiss
        @State private var query = ""
        @State private var selection: SearchHit.ID?

        var body: some View {
            let phrase = query
            let hits = SearchHit.matches(phrase, in: chats)
            let index = hits.firstIndex { $0.id == selection } ?? 0
            let selected = hits.isEmpty ? nil : hits[index]
            VStack(alignment: .leading, spacing: 12) {
                Text("Find in Chats").font(.headline)
                QueryField(text: $query, move: { delta in
                    if !hits.isEmpty {
                        selection = hits[min(hits.count - 1, max(0, index + delta))].id
                    }
                }, submit: { text in
                    if text == phrase, let selected { open(selected) }
                }, cancel: { dismiss() })
                .onChange(of: query) { selection = nil }
                if hits.isEmpty {
                    Text(query.isEmpty
                         ? (WorkspaceChats.readableTitlesEnabled ? "Search chats saved on this Mac." : "Search messages saved on this Mac.")
                         : (WorkspaceChats.readableTitlesEnabled ? "No matching chats or messages" : "No matching messages"))
                        .foregroundStyle(.secondary)
                    Spacer()
                } else {
                    ScrollViewReader { reader in
                        ScrollView {
                            LazyVStack(spacing: 4) {
                                ForEach(hits) { hit in
                                    Button { open(hit) } label: {
                                        VStack(alignment: .leading) {
                                            Text(hit.title).font(.headline)
                                                .lineLimit(WorkspaceChats.readableTitlesEnabled ? nil : 1)
                                                .truncationMode(.middle)
                                            if !hit.isTitleMatch {
                                                Text("\(hit.role == "user" ? "You" : "Hearth") · Message \(hit.id.offset + 1)")
                                                    .font(.caption)
                                                Text(hit.excerpt).lineLimit(2)
                                            }
                                        }
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .padding(8)
                                        .background(hit.id == selected?.id ? Color.accentColor.opacity(0.14) : .clear,
                                                    in: RoundedRectangle(cornerRadius: 6))
                                        .contentShape(Rectangle())
                                    }
                                    .buttonStyle(.plain)
                                    .accessibilityAddTraits(hit.id == selected?.id ? .isSelected : [])
                                }
                            }
                        }
                        .onChange(of: selected?.id) { _, id in
                            if let id { reader.scrollTo(id) }
                        }
                    }
                }
                HStack {
                    Spacer()
                    Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                    Button("Open") { if let selected { open(selected) } }
                        .disabled(selected == nil)
                        .buttonStyle(.borderedProminent)
                }
            }
            .padding(20)
            .frame(width: 460, height: 340)
        }
    }

    private var rail: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label {
                Text("Hearth").font(.headline)
            } icon: {
                Group {
                    if UserDefaults.standard.object(forKey: Self.sidebarIconFlag) as? Bool ?? true, let icon = Self.sidebarIcon {
                        Image(nsImage: icon)
                            .resizable()
                            .interpolation(.high)
                            .scaledToFit()
                    } else {
                        Color.clear
                    }
                }
                .frame(width: 15, height: 15)
                .accessibilityHidden(true)
            }
            .padding(.vertical, 4)
            HStack {
                Button(action: newChat) { Label("New Chat", systemImage: "plus") }
                    .buttonStyle(.borderedProminent)
                    .tint(WorkspacePalette.cobalt)
                    .keyboardShortcut("n", modifiers: .command)
                Spacer()
                Button("Find in Chats", systemImage: "magnifyingglass") { finding = true }
                    .labelStyle(.iconOnly)
                    .keyboardShortcut("f", modifiers: .command)
                    .help("Find in Chats (⌘F)")
            }
            .sheet(isPresented: $finding) {
                ChatSearch(chats: SavedTranscript.readable(in: store.chats)) { hit in
                    guard finding, store.target == nil, hit.isCurrent(in: store.chats) else { return }
                    finding = false
                    destination = .chat(hit.id.chat)
                    if hit.isTitleMatch { passage = nil }
                    jump = hit
                }
            }
            if let error = store.error { Text(error).font(.callout) }
            ScrollViewReader { reader in
                ScrollView {
                    VStack(spacing: 2) {
                        let positions = Self.duplicatePositions(in: store.chats)
                        chatRows(store.activeChats, positions: positions)
                        if !store.archivedChats.isEmpty {
                            DisclosureGroup("Archived Chats", isExpanded: $showArchived) {
                                chatRows(store.archivedChats, positions: positions)
                            }
                            .padding(.top, 8)
                        }
                    }
                }
                .onChange(of: store.activeChats.last?.id) { _, id in
                    guard let id, destination == .chat(id) else { return }
                    reader.scrollTo(id, anchor: .top)
                }
                .onChange(of: jump?.id.chat) { _, id in
                    guard let id, destination == .chat(id), store.target == nil else { return }
                    reader.scrollTo(id)
                }
            }
            Divider()
            row("Connections", icon: "link", target: .connections)
            row("Activity", icon: "clock", target: .activity)
            if privacyHistoryEnabled {
                row(PrivacyHistory.title, icon: "network", target: .privacyHistory)
            }
            #if DEBUG
            row("Debug", icon: "ladybug", target: .debug)
            #endif
        }
        .padding(14)
        .frame(width: 206)
        .frame(maxHeight: .infinity, alignment: .topLeading)
        .background(WorkspacePalette.slate)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Chat sidebar")
        .accessibilityIdentifier("workspace-sidebar")
    }

    private func chatRows(_ chats: [WorkspaceChats.Chat], positions: [URL: SidebarPosition]) -> some View {
        ForEach(chats.reversed()) { chat in
            row(Self.displayTitle(chat), icon: chat.readable ? "bubble" : "exclamationmark.triangle",
                target: .chat(chat.id), position: positions[chat.id], working: chat.sending,
                draft: chat.canSend, wrapsTitle: WorkspaceChats.readableTitlesEnabled)
                .contextMenu {
                    if WorkspaceChats.readableTitlesEnabled, chat.readable {
                        Button("Rename Chat") {
                            renameTarget = chat.id
                            renameDraft = chat.title
                            renaming = true
                        }
                    }
                }
        }
    }

    private func row(_ title: String, icon: String, target: Destination,
                     position: SidebarPosition? = nil, working: Bool = false, draft: Bool = false,
                     wrapsTitle: Bool = false) -> some View {
        let selected = destination == target
        let name = position?.spokenTitle(title) ?? title
        return Button {
            if target == .connections { openConnections() }
            else { destination = target }
        } label: {
            HStack(spacing: 6) {
                Label(title, systemImage: working ? "hourglass" : draft ? "pencil" : icon)
                    .truncationMode(.middle)
                    .lineLimit(wrapsTitle ? nil : 1)
                    .fixedSize(horizontal: false, vertical: wrapsTitle)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if let position {
                    Text(position.marker)
                        .font(.caption.monospacedDigit())
                        .fixedSize()
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            .contentShape(Rectangle())
        }
        .buttonStyle(.borderless)
        .foregroundStyle(selected ? WorkspacePalette.salt : WorkspacePalette.ink)
        .background(selected ? WorkspacePalette.cobalt : .clear, in: RoundedRectangle(cornerRadius: 6))
        .accessibilityLabel(working ? "\(name), Working" : draft ? "\(name), Draft" : name)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    @ViewBuilder private var detail: some View {
        switch destination {
        case let .chat(id):
            if let chat = store.chats.first(where: { $0.id == id }) { conversation(chat) }
        case .connections:
            let origin = starterPreviewEnabled && store.checksEnabled ? connectionOrigin : nil
            WorkspaceConnections(support: store.support, status: connectionStatus, chooseFolders: chooseFolders,
                                 requestPersonalPermission: requestPersonalPermission,
                                 listCalendars: listCalendars,
                                 connectingPersonalSource: $connectingPersonalSource,
                                 preferredConnection: preferredConnection,
                                 starterPreviewChat: origin.map(starterChatKey), navigation: navigation) {
                if let origin { loadStarterPreview(in: origin) }
            }
        case .activity:
            Activity(support: store.support, navigation: navigation)
        case .privacyHistory:
            if privacyHistoryEnabled { PrivacyHistory(support: store.support) }
        case .debug:
            #if DEBUG
            MacDebug(support: store.support, status: connectionStatus)
            #else
            EmptyView()
            #endif
        case nil:
            ContentUnavailableView("Start a chat", systemImage: "bubble",
                                   description: Text("Choose New Chat to message Hearth."))
        }
    }

    private struct Activity: View {
        let support: URL
        let navigation: SettingsNavigation?
        @State private var journal: Result<[HearthActivityEntry], Error>?
        @State private var reload = 0

        var body: some View {
            VStack(alignment: .leading, spacing: 16) {
                Text("Activity").font(.title2.weight(.semibold)).accessibilityAddTraits(.isHeader)
                switch journal {
                case nil:
                    ProgressView("Loading activity…")
                case .failure(let error):
                    let needsCurrentEngine = (error as? HearthActivityJournal.ReadError) == .currentEngineRequired
                    ContentUnavailableView {
                        Label(needsCurrentEngine ? "Activity appears once Hearth's current engine is running."
                              : "Hearth couldn't read its activity log.", systemImage: "exclamationmark.circle")
                    } actions: {
                        Button("Retry") {
                            journal = nil
                            reload += 1
                        }
                        if needsCurrentEngine, let navigation {
                            Button("Open Advanced Settings") { navigation.openAdvanced() }
                        }
                    }
                case .success(let entries) where entries.isEmpty:
                    ContentUnavailableView("Hearth hasn't done anything for you yet.", systemImage: "clock")
                case .success(let entries):
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 12) {
                            ForEach(entries) { entry in
                                VStack(alignment: .leading, spacing: 4) {
                                    Text(verbatim: entry.sentence)
                                    Text(entry.timestamp.formatted(date: .abbreviated, time: .shortened))
                                    Text(entry.approval)
                                }
                                .frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .padding(24)
            .task(id: reload) {
                let result = await Task.detached { Result { try HearthActivityJournal.read(in: support) } }.value
                if !Task.isCancelled { journal = result }
            }
        }
    }

    private struct PrivacyHistory: View {
        static let title = "What left your Mac"
        let support: URL

        private enum History {
            case loading, unavailable, ready([DaemonManager.PageFetchEntry])
        }

        @State private var history = History.loading

        var body: some View {
            VStack(alignment: .leading, spacing: 16) {
                Text(Self.title)
                    .font(.title2)
                    .accessibilityHeading(.h1)
                switch history {
                case .loading:
                    ProgressView("Loading privacy history…")
                case .unavailable:
                    Text("Privacy history is unavailable.")
                case .ready(let entries) where entries.isEmpty:
                    Text("Nothing has left your Mac yet.")
                case .ready(let entries):
                    let calendar = Calendar.current
                    let days = Dictionary(grouping: entries) { calendar.startOfDay(for: $0.timestamp) }
                    ScrollView {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(days.keys.sorted(by: >), id: \.self) { day in
                                Text(day.formatted(date: .abbreviated, time: .omitted))
                                    .font(.headline)
                                    .accessibilityHeading(.h2)
                                let rows = (days[day] ?? []).sorted { $0.timestamp > $1.timestamp }
                                ForEach(rows.indices, id: \.self) { index in
                                    let entry = rows[index]
                                    let time = entry.timestamp.formatted(date: .omitted, time: .shortened)
                                    HStack(alignment: .firstTextBaseline, spacing: 12) {
                                        Text(time).monospacedDigit()
                                        Text(entry.host)
                                        Text(entry.reason).foregroundStyle(.secondary)
                                    }
                                    .accessibilityElement(children: .ignore)
                                    .accessibilityLabel(Text(verbatim: "\(time), \(entry.host), \(entry.reason)"))
                                }
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .padding(24)
            .task {
                let entries = await DaemonManager(paths: HearthPaths(support: support)).pageFetchHistory()
                guard !Task.isCancelled else { return }
                history = entries.map(History.ready) ?? .unavailable
            }
        }
    }

    // A retained action must still refer to this exact displayed turn when activated.
    static func copyReply(_ message: FirstLocalChatMessage, at offset: Int, in chat: URL,
                          selected: URL?, chats: [WorkspaceChats.Chat], draft: String? = nil,
                          write: (String) -> Bool) -> Bool {
        guard selected == chat, let current = chats.first(where: { $0.id == chat }), current.readable,
              current.messages.indices.contains(offset) else { return false }
        let row = current.messages[offset]
        guard message.role == "assistant", row.role == message.role, row.update == message.update,
              row.content.utf8.elementsEqual(message.content.utf8) else { return false }
        return write(draft ?? ReplyText(row)?.bodyText.string ?? row.content)
    }

    private func copyButton(_ message: FirstLocalChatMessage, at offset: Int, in chat: URL,
                            draft: String? = nil) -> some View {
        let id = SearchHit.ID(chat: chat, offset: offset)
        let failed = failedCopy == id
        let title = draft == nil ? "Copy reply" : "Copy draft"
        let item = draft == nil ? "message" : "draft in message"
        return Button(failed ? "Copy failed · Retry" : title) {
            guard case let .chat(selected) = destination else { return }
            let copied = Self.copyReply(message, at: offset, in: chat, selected: selected,
                                        chats: store.chats, draft: draft, write: writeReply)
            failedCopy = copied ? nil : id
        }
        .buttonStyle(.borderless)
        .controlSize(.small)
        .accessibilityLabel(failed ? "Copy failed, retry \(item) \(offset + 1)" : "\(title), message \(offset + 1)")
    }

    @ViewBuilder
    private func draftText(_ text: String, literal: Bool = false, matching match: String?) -> some View {
        if !text.isEmpty {
            let row = FirstLocalChatMessage(role: "assistant", content: text)
            let formatted = literal ? nil : ReplyText(row)
            let visible = formatted?.bodyText.string ?? text
            if let match, let range = visible.range(of: match) {
                ReplyText(row, highlighting: NSRange(range, in: visible), literal: literal)
                    .accessibilityLabel(Text(verbatim: visible))
            } else if let formatted {
                formatted.accessibilityLabel(Text(verbatim: formatted.spoken))
            } else {
                Text(verbatim: text).textSelection(.enabled)
            }
        }
    }

    private struct TranscriptResize: ViewModifier {
        private struct Viewport: Equatable {
            let size: CGSize
            let atEnd: Bool
            let count: Int
        }

        let hasTarget: Bool
        let count: Int
        let isUpdate: Bool
        @State private var position = ScrollPosition()
        @State private var pending: CGSize?

        func body(content: Content) -> some View {
            content
                .scrollPosition($position)
                .transaction(value: count) { transaction in
                    // LazyVStack can shift an older row when it re-estimates heights after a resize.
                    if isUpdate, !hasTarget { transaction.scrollContentOffsetAdjustmentBehavior = .disabled }
                }
                .onScrollGeometryChange(for: Viewport.self) { geometry in
                    // The latest marker precedes 18 points of bottom padding.
                    Viewport(size: geometry.containerSize,
                             atEnd: geometry.visibleRect.maxY >= geometry.contentSize.height - 19, count: count)
                } action: { old, new in
                    // After insertion the old bottom can already be outside the new end threshold.
                    let update = isUpdate && old.count != new.count
                    guard old.size != new.size || update, !hasTarget, old.atEnd || pending != nil else { return }
                    pending = new.size
                }
                .onChange(of: hasTarget) { _, value in
                    if value { pending = nil }
                }
                .onScrollPhaseChange { _, phase in
                    if phase == .tracking || phase == .interacting { pending = nil }
                }
                .task(id: pending) {
                    guard pending != nil else { return }
                    // A resize can update height and reflow wrapped rows in separate passes.
                    try? await Task.sleep(for: .milliseconds(50))
                    guard !Task.isCancelled, pending != nil else { return }
                    pending = nil
                    position.scrollTo(edge: .bottom)
                }
        }
    }

    private func streamedReplyBubble(_ reply: WorkspaceChats.StreamedReply, stopped: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Text("Hearth").font(.callout.weight(.semibold))
                if stopped { Text("Stopped").font(.callout).foregroundStyle(.secondary) }
            }
            Text(verbatim: reply.text).textSelection(.enabled)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(stopped ? Text("Hearth, Stopped, \(reply.text)") : Text("Hearth, \(reply.text)"))
        .frame(maxWidth: .infinity, alignment: .leading)
        .id(reply.id)
    }

    private func conversation(_ chat: WorkspaceChats.Chat) -> some View {
        let request = dayOneRequest(in: chat.id)
        return VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(Self.displayTitle(chat)).font(.title2.weight(.semibold))
                    .lineLimit(WorkspaceChats.readableTitlesEnabled ? nil : 1)
                    .accessibilityAddTraits(.isHeader)
                if store.archiveEnabled {
                    Spacer()
                    if chat.archived {
                        Button("Restore Chat") { _ = store.setArchived(false, in: chat.id) }
                    } else if chat.readable, !chat.messages.isEmpty {
                        Button("Archive Chat") { requestArchive(chat) }
                        .disabled(chat.archiveIssue != nil)
                        .help(chat.archiveIssue ?? "Move this chat to Archived Chats.")
                    }
                }
            }
            .padding(.vertical, 16)
            Divider()
            ScrollViewReader { reader in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 18) {
                        if !chat.readable {
                            Text("Choose New Chat to start a separate conversation.")
                                .font(.callout)
                                .fixedSize(horizontal: false, vertical: true)
                        } else if chat.messages.isEmpty, chat.pendingMessage == nil, store.checksEnabled {
                            let question = "Why do leaves change color in autumn?"
                            VStack(alignment: .leading, spacing: 6) {
                                Text("Ask a question without connecting an account.").font(.callout)
                                Button(question) {
                                    guard canFillDraft(in: chat.id) else { return }
                                    store.setDraft(question, in: chat.id)
                                }
                                .disabled(chat.sending || !chat.draft.isEmpty)
                                .help("Use this question when the message field is empty.")
                            }
                            VStack(alignment: .leading, spacing: 6) {
                                Text("Meeting checks need Calendar access and a calendar selected in Connections. Review the check before turning it on.")
                                    .font(.callout)
                                    .fixedSize(horizontal: false, vertical: true)
                                Button(FirstLaunch.suggestion) {
                                    guard canFillDraft(in: chat.id) else { return }
                                    store.setDraft(FirstLaunch.suggestion, in: chat.id)
                                }
                                .disabled(chat.sending || !chat.draft.isEmpty)
                                .help("Use this suggestion when the message field is empty.")
                            }
                        } else if chat.messages.isEmpty, chat.draft.isEmpty,
                                  !chat.sending, chat.sendIssue == nil, chat.error == nil {
                            Text("Try asking “Why do leaves change color in autumn?”")
                                .font(.callout)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        if let request, let dayOneIdeas, dayOneIdeas.request == request, !dayOneIdeas.ideas.isEmpty {
                            dayOneSuggestions(dayOneIdeas.ideas, for: request, draftIsEmpty: chat.draft.isEmpty)
                        }
                        ForEach(Array(chat.messages.enumerated()), id: \.offset) { offset, message in
                            ForEach(chat.stoppedReplies[offset, default: []]) { reply in
                                streamedReplyBubble(reply, stopped: true)
                            }
                            let draft = chat.attachmentReplies[offset] == nil ? MessageDraft(message) : nil
                            VStack(alignment: .leading, spacing: 5) {
                                Text(message.role == "user" ? "You" : "Hearth").font(.callout.weight(.semibold))
                                if let localReply = chat.attachmentReplies[offset] {
                                    Text(verbatim: localReply).textSelection(.enabled)
                                } else if let draft {
                                    let match = passage.flatMap { hit -> String? in
                                        guard hit.id == SearchHit.ID(chat: chat.id, offset: offset),
                                              hit.isCurrent(in: store.chats) else { return nil }
                                        let visible = ReplyText(message)?.bodyText.string ?? message.content
                                        return Range(hit.range, in: visible).map { String(visible[$0]) }
                                    }
                                    draftText(draft.before, matching: match)
                                    GroupBox {
                                        VStack(alignment: .leading, spacing: 8) {
                                            draftText(draft.text, literal: true, matching: match)
                                            if chat.readable {
                                                copyButton(message, at: offset, in: chat.id, draft: draft.text)
                                            }
                                        }
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                    }
                                    draftText(draft.after, matching: match)
                                } else if let hit = passage, hit.id == SearchHit.ID(chat: chat.id, offset: offset),
                                   hit.isCurrent(in: store.chats) {
                                    let reply = ReplyText(message, highlighting: hit.range)
                                    reply
                                        .accessibilityElement(children: .ignore)
                                        .accessibilityLabel(Text(verbatim: "Match: \(hit.excerpt). \(reply.spoken)"))
                                } else if let reply = ReplyText(message) {
                                    reply.accessibilityElement(children: .ignore).accessibilityLabel(Text(verbatim: reply.spoken))
                                } else {
                                    Text(message.content).textSelection(.enabled)
                                }
                            }
                            .accessibilityElement(children: draft == nil ? .combine : .contain)
                            .accessibilityFocused($focusedHit, equals: SearchHit.ID(chat: chat.id, offset: offset))
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .overlay(alignment: .topTrailing) {
                                if draft == nil, chat.readable, message.role == "assistant",
                                   chat.attachmentReplies[offset] == nil {
                                    copyButton(message, at: offset, in: chat.id)
                                }
                            }
                            .id(message.update ?? "message-\(offset)")
                            if let offer = chat.connectionOffer, offer.replyOffset == offset, !chat.archived {
                                ViewThatFits(in: .horizontal) {
                                    HStack { connectionOfferButtons(offer, in: chat.id) }
                                    VStack(alignment: .leading) { connectionOfferButtons(offer, in: chat.id) }
                                }
                                .disabled(chat.sending)
                            }
                        }
                        if starterPreviewEnabled, store.checksEnabled,
                           let preview = starterPreview, preview.chat == chat.id {
                            GroupBox("Starter checks you could try") {
                                VStack(alignment: .leading, spacing: 8) {
                                    if let starter = preview.response.starter {
                                        Text(verbatim: starter.summary)
                                        Button(activatingStarter ? "Turning on…" : "Turn on early-meeting check") {
                                            activateStarter(starter, in: chat.id)
                                        }
                                        .disabled(activatingStarter || chat.sending)
                                    }
                                    if !preview.response.reply.isEmpty {
                                        Text("More ideas to try later").font(.callout)
                                        Text(verbatim: preview.response.reply)
                                    }
                                    if let starterError { Text(verbatim: starterError).font(.callout) }
                                    Button("Skip suggestions") { starterPreview = nil }
                                        .disabled(activatingStarter)
                                }
                                .frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                        if let pending = chat.pendingMessage {
                            VStack(alignment: .leading, spacing: 5) {
                                Text("You").font(.callout.weight(.semibold))
                                Text(verbatim: pending).textSelection(.enabled)
                            }
                            .accessibilityElement(children: .combine)
                        }
                        let preview = chat.streamedReply.flatMap { $0.text.isEmpty ? nil : $0 }
                        let tail = chat.stoppedReplies[chat.messages.count, default: []] + [preview].compactMap { $0 }
                        ForEach(tail) { reply in
                            streamedReplyBubble(reply, stopped: reply.id != preview?.id)
                        }
                        if preview == nil, chat.pendingMessage != nil, chat.modelLoadingStatus == nil {
                            Text("Replying…").font(.callout)
                        }
                        Color.clear.frame(height: 1).id("latest").accessibilityHidden(true)
                    }
                    .padding(.vertical, 18)
                }
                .modifier(TranscriptResize(hasTarget: store.target != nil || jump != nil,
                                           count: chat.messages.count, isUpdate: chat.messages.last?.update != nil))
                .onChange(of: chat.pendingMessage != nil) { _, pending in
                    if pending { reader.scrollTo("latest", anchor: .bottom) }
                }
                .onChange(of: chat.streamedReply?.text.isEmpty == false) { _, visible in
                    if visible, jump == nil, store.target == nil { reader.scrollTo("latest", anchor: .bottom) }
                }
                .onChange(of: chat.messages.count, initial: true) { old, new in
                    guard jump == nil, store.target == nil else { return }
                    // Initial display and the user's own exchanges still reveal the latest turn.
                    if old == new || chat.messages.last?.update == nil {
                        reader.scrollTo("latest", anchor: .bottom)
                    }
                }
                .onChange(of: starterPreview?.chat) { _, origin in
                    if origin == chat.id { reader.scrollTo("latest", anchor: .bottom) }
                }
                .background {
                    GeometryReader { viewport in
                        Color.clear.onChange(of: jump, initial: true) { _, hit in
                            guard let hit, hit.id.chat == chat.id else { return }
                            jump = nil
                            guard !hit.isTitleMatch, store.target == nil, hit.isCurrent(in: store.chats) else { return }
                            let reply = ReplyText(chat.messages[hit.id.offset], highlighting: hit.range)
                            let anchor = reply.anchor(for: hit.range, in: viewport.size)
                            passage = hit
                            reader.scrollTo(hit.update ?? "message-\(hit.id.offset)", anchor: anchor)
                            focusedHit = hit.id
                        }
                    }
                }
                .onChange(of: store.target, initial: true) { _, target in
                    guard let target, target.chat == chat.id else { return }
                    reader.scrollTo(target.update, anchor: .center)
                    store.opened()
                }
            }
            .id(chat.id)
            if let check = store.check(in: chat.id) { checkCard(check, in: chat) }
            if let error = chat.error { Text(error).font(.callout).padding(.bottom, 8) }
            if let status = chat.modelLoadingStatus {
                HStack(spacing: 8) {
                    ProgressView()
                        .controlSize(.small)
                        .accessibilityHidden(true)
                    Text(verbatim: status)
                }
                .font(.callout)
                .padding(.bottom, 8)
            }
            if chat.stopped { Text("Stopped").font(.callout).padding(.bottom, 8) }
            if !chat.sending, let issue = chat.sendIssue {
                Label(issue.rawValue, systemImage: "info.circle")
                    .font(.callout)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.bottom, 8)
            }
            if let issue = chat.attachmentIssue {
                Label(issue, systemImage: "info.circle")
                    .font(.callout)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let attachment = chat.attachment {
                HStack {
                    Text(verbatim: attachment.lastPathComponent)
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .help(attachment.lastPathComponent)
                    Button("Remove attachment", systemImage: "xmark.circle") {
                        store.setAttachment(nil, in: chat.id)
                    }
                    .labelStyle(.iconOnly)
                    .accessibilityLabel("Remove attachment")
                    .disabled(chat.sending)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .font(.callout)
            }
            if chat.readable {
                HStack {
                    if store.attachmentsEnabled {
                        Button("Attach", systemImage: "paperclip") { choosePDF(in: chat.id) }
                            .disabled(chat.archived || chat.sending || chat.attachment != nil)
                            .help("Attach one text-based PDF")
                    }
                    TextField(Self.composerLabel, text: Binding(
                        get: { store.chats.first(where: { $0.id == chat.id })?.draft ?? "" },
                        set: { store.setDraft($0, in: chat.id) }
                    ), axis: .vertical)
                    .lineLimit(1...5)
                    .textFieldStyle(.plain)
                    // An explicit chat type keeps macOS from inferring a one-time-code field.
                    .textContentType(Self.composerContentType)
                    // Reusing a field editor records chat navigation as an undoable text replacement.
                    .id(chat.id)
                    .focused($composerFocused)
                    .task(id: chat.id) {
                        // Configure the native control so AppKit copies this setting to its field editor.
                        if let content = composerAnchor.reference.view?.window?.contentView,
                           let field = Self.composerField(in: content) {
                            field.isAutomaticTextCompletionEnabled = false
                            field.setAccessibilityLabel(Self.composerLabel)
                            field.setAccessibilityHelp(Self.composerHelp)
                        }
                        guard focusNewChat == chat.id else { return }
                        focusNewChat = nil
                        // Let the previous field editor resign before focusing the new one.
                        composerFocused = false
                        await Task.yield()
                        guard !Task.isCancelled, destination == .chat(chat.id) else { return }
                        composerFocused = true
                    }
                    .disabled(chat.sending)
                    .accessibilityHint(Self.composerHelp)
                    .onKeyPress(.return, phases: [.down, .repeat]) { press in
                        guard press.modifiers.contains(.shift) else { return .ignored }
                        // Keep selection, undo and the draft binding in the same native editor.
                        if let editor = composerAnchor.reference.view?.window?.firstResponder as? NSTextView,
                           editor.isFieldEditor {
                            editor.insertText("\n", replacementRange: editor.selectedRange())
                        }
                        return .handled
                    }
                    .onSubmit { send(chat.id) }
                    if let task = chat.pendingText {
                        Button("Stop") {
                            guard destination == .chat(chat.id) else { return }
                            store.stopText(in: chat.id, task: task)
                            composerFocused = true
                        }
                        .keyboardShortcut(".", modifiers: .command)
                        // Rebind the keyboard action when switching between two pending replies.
                        .id(task)
                        .help(chat.streamedReply?.text.isEmpty == false
                              ? "Keep the visible reply and edit your message. The model may keep running."
                              : "Discard this reply and edit your message. The model may keep running.")
                        .accessibilityHint(chat.streamedReply?.text.isEmpty == false
                                           ? "Keeps the visible reply and restores editing. The model may keep running."
                                           : "Discards this reply and restores editing. The model may keep running.")
                    } else {
                        Button(chat.sending && chat.pendingMessage == nil ? "Replying…" : "Send") { send(chat.id) }
                            .buttonStyle(.borderedProminent)
                            .tint(WorkspacePalette.cobalt)
                            .disabled(!chat.canSend)
                    }
                }
                .padding(10)
                .background(WorkspacePalette.slate, in: RoundedRectangle(cornerRadius: 9))
                .padding(.bottom, 16)
            }
        }
        .frame(maxWidth: 680)
        .padding(.horizontal, 24)
        .frame(maxWidth: .infinity)
        .task(id: request) {
            guard let request, !Task.isCancelled, dayOneRequest(in: request.chat) == request,
                  let ideas = try? await ideasDaemon.macDayOneIdeas(),
                  !Task.isCancelled, dayOneRequest(in: request.chat) == request else { return }
            dayOneIdeas = (request, ideas)
        }
    }

    private func choosePDF(in id: URL) {
        guard let window = composerAnchor.reference.view?.window else { return }
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.pdf]
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.prompt = "Attach"
        panel.message = "Choose one text-based PDF."
        panel.beginSheetModal(for: window) { response in
            if response == .OK, let file = panel.url { store.setAttachment(file, in: id) }
        }
    }

    private func requestArchive(_ chat: WorkspaceChats.Chat) {
        archivePrompt = store.requestArchive(chat.id, chatTitle: Self.displayTitle(chat)) { [store, selection = $destination] in
            selection.wrappedValue = store.activeChats.last.map { .chat($0.id) }
        }
    }

    // Recheck the current draft in case typing or navigation preceded the button redraw.
    private func canFillDraft(in id: URL) -> Bool {
        guard destination == .chat(id), let current = store.chats.first(where: { $0.id == id }) else { return false }
        return current.readable && !current.sending && current.draft.isEmpty
    }

    private func dayOneRequest(in id: URL) -> DayOneRequest? {
        guard !locked, destination == .chat(id),
              let chat = store.chats.first(where: { $0.id == id }), chat.readable, !chat.archived,
              chat.messages.isEmpty, chat.pendingMessage == nil, !chat.sending,
              ideasDaemon.macDayOneIdeasEnabled else { return nil }
        let scopes = ConnectionScopes.load(in: store.support)
        guard scopes.calendar != nil || scopes.email != nil else { return nil }
        return DayOneRequest(chat: id, calendar: scopes.calendar, email: scopes.email, revision: ideaScopeRevision)
    }

    private func dayOneSuggestions(
        _ ideas: [DaemonManager.MacDayOneIdea], for request: DayOneRequest, draftIsEmpty: Bool
    ) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Ideas from your connections").font(.callout)
            ForEach(Array(ideas.enumerated()), id: \.offset) { _, idea in
                Button {
                    guard dayOneRequest(in: request.chat) == request, canFillDraft(in: request.chat) else { return }
                    store.setDraft(idea.draft, in: request.chat)
                } label: {
                    Text(verbatim: idea.text)
                }
                .disabled(!draftIsEmpty)
                .help("Use this suggestion when the message field is empty.")
            }
        }
    }

    private func checkCard(_ check: MacChecks.Check, in chat: WorkspaceChats.Chat) -> some View {
        let status = switch check.state {
        case .proposed: "Early-meeting check · Off until you turn it on"
        case .on: check.note.isEmpty && store.checksRunning ? "Early-meeting check · On" : "Early-meeting check · Can’t check right now"
        case .paused: "Early-meeting check · Paused"
        }
        return VStack(alignment: .leading, spacing: 6) {
            Text(status).font(.callout.weight(.semibold))
            Text(check.summary).font(.callout)
            if check.state == .proposed {
                CheckDestination(support: store.support, running: store.checksRunning, status: connectionStatus)
                    .font(.callout)
            }
            if check.state == .on, !store.checksRunning { Text(MacChecks.stopped).font(.callout) }
            if !check.note.isEmpty { Text(check.note).font(.callout) }
            if !check.next.isEmpty { Text("Next check: \(check.next)").font(.callout) }
            HStack {
                if check.state == .proposed {
                    Button("Turn On") { act(.approve, chat.id) }.buttonStyle(.borderedProminent)
                    Button("Leave It Off") { act(.decline, chat.id) }
                }
                if check.canResume { Button("Resume") { act(.resume, chat.id) } }
                if check.state == .on { Button("Pause") { act(.pause, chat.id) } }
                Button("Edit") {
                    guard canFillDraft(in: chat.id) else { return }
                    store.setDraft("Change the check to ", in: chat.id)
                    composerFocused = true
                }
                .disabled(!chat.readable || !chat.draft.isEmpty)
                .help("Edit this check when the message field is empty.")
            }
            .disabled(chat.sending)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .overlay(RoundedRectangle(cornerRadius: 9).strokeBorder(WorkspacePalette.cobalt.opacity(0.4)))
        .padding(.bottom, 10)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("check-card")
    }

    private struct CheckDestination: View {
        let support: URL
        let running: Bool
        let status: FirstLaunchFlow.Permission
        @Environment(\.scenePhase) private var phase
        @State private var permission: FirstLaunchOutcome?

        var body: some View {
            if !running {
                Text("This check can’t run until Hearth’s background service is available. Review Connections.")
            } else if !ConnectionScopes.load(in: support).notifications {
                Text("Updates appear in this chat. Mac notifications are off.")
            } else {
                Text(message)
                    .task(id: phase) {
                        permission = nil
                        let result = await status(.notifications, false)
                        guard !Task.isCancelled else { return }
                        permission = result
                    }
            }
        }

        private var message: String {
            switch permission {
            case nil:
                "Updates go to this chat. Checking Mac notification permission…"
            case .denied:
                "Updates go to this chat. Mac notifications are blocked. Review Notifications in System Settings."
            case .pending, .failed, .skipped:
                "Updates go to this chat. Mac notification permission is unconfirmed. Review Connections."
            case .connected:
                "Updates go to this chat. macOS may notify you only when Hearth is in the background."
            }
        }
    }

    @ViewBuilder private func connectionOfferButtons(_ offer: WorkspaceChats.ConnectionOffer, in chat: URL) -> some View {
        ForEach(offer.sources) { source in
            Button("Connect \(source.title)") { openConnections(at: source) }
        }
        Button("Skip for now") { store.skipConnectionOffer(offer, in: chat) }
    }

    private func openConnections(at source: FirstLaunchConnection? = nil) {
        preferredConnection = source
        if case let .chat(id) = destination,
           store.activeChats.contains(where: { $0.id == id && $0.readable }) {
            connectionOrigin = id
        } else if destination != .connections {
            connectionOrigin = nil
        }
        destination = .connections
    }

    private func starterChatKey(_ id: URL) -> String {
        id == store.support ? "first" : id.lastPathComponent
    }

    private func loadStarterPreview(in chat: URL) {
        let scopes = ConnectionScopes.load(in: store.support)
        Task {
            let payload = ["chat": starterChatKey(chat), "action": "starter_preview"]
            guard let response = try? await DaemonManager.shared.macStarter(payload),
                  !response.reply.isEmpty || response.starter != nil else { return }
            let current = ConnectionScopes.load(in: store.support)
            guard scopes.calendar == current.calendar, scopes.email == current.email else { return }
            starterError = nil
            starterPreview = (chat, response)
        }
    }

    private func activateStarter(_ starter: DaemonManager.MacCheckReply.Starter, in chat: URL) {
        guard starterPreviewEnabled, DaemonManager.shared.macChecksEnabled, !activatingStarter,
              destination == .chat(chat), starterPreview?.chat == chat,
              store.activeChats.contains(where: { $0.id == chat && $0.readable && !$0.sending }) else { return }
        activatingStarter = true
        starterError = nil
        Task {
            defer { activatingStarter = false }
            do {
                let result = try await DaemonManager.shared.macStarter([
                    "action": "starter_activate", "chat": starterChatKey(chat),
                    "suggestion": starter.suggestion, "calendar_id": starter.calendarID
                ])
                if result.outcome != nil {
                    await store.refreshChecks()
                    starterPreview = nil
                } else {
                    starterError = result.reply
                }
            } catch {
                starterError = "Hearth couldn't confirm the check. Try again."
            }
        }
    }

    private func act(_ action: MacChecks.Action, _ id: URL) {
        Task { await store.act(action, in: id) }
    }

    private func newChat() {
        guard let id = store.create() else { return }
        focusNewChat = id
        destination = .chat(id)
    }

    private func send(_ id: URL) {
        Task {
            guard await store.send(in: id) else { return }
            if destination == .chat(id) { composerFocused = true }
        }
    }
}

// A nearby draft introduction scopes the cue to one block. Skip entire code
// fences so a quoted passage or draft label inside a sample stays literal.
private struct MessageDraft {
    let before, text, after: String

    private static let introduction = #/
        (?:(?:here(?:'s|’s|\ is)|below\ is)\s+)?
        (?:(?:an?|the|one|my|your)\s+)?
        (?:
            (?:email|e-mail|text(?:\ message)?|sms)\s+draft
          | draft\s+(?:email|e-mail|text(?:\ message)?|sms)
          | (?:email|e-mail|text(?:\ message)?|sms)\s+you\ (?:can|could)\ send
        )\b
        (?:\s+(?:to|for|about|asking|saying)\b[^:]*)?:?
        /#

    init?(_ message: FirstLocalChatMessage) {
        guard message.role == "assistant" else { return nil }
        let lines = message.content.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline)
        var cursor = 0
        var context = false
        while cursor < lines.count {
            let start = cursor
            let line = lines[cursor]
            var draftLines: [Substring] = []
            if let marker = ["```", "~~~"].first(where: { line.hasPrefix($0) }) {
                let fence = line.prefix { $0 == marker.first }
                let tag = line.dropFirst(fence.count).trimmingCharacters(in: .whitespaces).lowercased()
                cursor += 1
                let bodyStart = cursor
                while cursor < lines.count,
                      lines[cursor].trimmingCharacters(in: .whitespaces) != fence {
                    cursor += 1
                }
                guard cursor < lines.count else { return nil }
                if ["draft", "email-draft", "text-draft", "sms-draft"].contains(tag) ||
                    (context && ["", "text", "plaintext", "email", "sms"].contains(tag)) {
                    draftLines = Array(lines[bodyStart..<cursor])
                }
                cursor += 1
            } else if line.hasPrefix(">") {
                while cursor < lines.count, lines[cursor].hasPrefix(">") {
                    let body = lines[cursor].dropFirst()
                    if context { draftLines.append(body.first == " " ? body.dropFirst() : body) }
                    cursor += 1
                }
            } else {
                cursor += 1
                if line.allSatisfy(\.isWhitespace) { continue }
                let cue = line.trimmingCharacters(in: .whitespaces)
                    .trimmingCharacters(in: CharacterSet(charactersIn: "*_# "))
                    .lowercased()
                context = cue.wholeMatch(of: Self.introduction) != nil
                continue
            }
            let payload = draftLines.joined(separator: "\n")
            if payload.contains(where: { !$0.isWhitespace }) {
                before = lines[..<start].joined(separator: "\n").trimmingCharacters(in: .newlines)
                text = payload
                after = lines[cursor...].joined(separator: "\n").trimmingCharacters(in: .newlines)
                return
            }
            context = false
        }
        return nil
    }
}

// Deliberately small display grammar. Build only text, fonts and paragraph
// attributes, never HTML, attachments, link actions or interpreted destinations.
struct ReplyText: NSViewRepresentable {
    private static let headingsFlag = "hearth.macChatMarkdownHeadings.enabled"
    let bodyText: NSAttributedString
    let spoken: String

    init(_ message: FirstLocalChatMessage, highlighting range: NSRange, literal: Bool = false) {
        let formatted = literal ? nil : ReplyText(message)
        let text = NSMutableAttributedString(attributedString: formatted?.bodyText ??
            NSAttributedString(string: message.content, attributes: [
                .font: NSFont.systemFont(ofSize: NSFont.systemFontSize),
                .foregroundColor: NSColor(WorkspacePalette.ink)
            ]))
        text.addAttribute(.backgroundColor, value: NSColor.findHighlightColor, range: range)
        bodyText = text
        spoken = formatted?.spoken ?? message.content
    }

    init?(_ message: FirstLocalChatMessage) {
        guard message.role == "assistant" else { return nil }
        let headingsEnabled = UserDefaults.standard.object(forKey: Self.headingsFlag) as? Bool ?? true
        guard message.content.contains(where: { "*_-+.)[`>".contains($0) || (headingsEnabled && "#~".contains($0)) })
        else { return nil }
        let lines = message.content.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline)
        let body = NSMutableAttributedString()
        var labels = [String]()
        var fence: String?
        var formatted = false
        let bodyFont = NSFont.systemFont(ofSize: NSFont.systemFontSize)
        let mono = NSFont.monospacedSystemFont(ofSize: bodyFont.pointSize, weight: .regular)
        for line in lines {
            let fenceMarker = fence ?? (headingsEnabled && line.hasPrefix("~~~") ? "~~~" : "```")
            if line.hasPrefix(fenceMarker) {
                let suffix = line.dropFirst(3)
                guard fence != nil ? suffix.isEmpty : suffix.allSatisfy({ $0.isLetter || $0.isNumber || "+#-".contains($0) })
                else { return nil }
                fence = fence == nil ? fenceMarker : nil
                formatted = true
                continue
            }
            let code = fence != nil
            if !labels.isEmpty { body.append(NSAttributedString(string: "\n")) }
            let start = body.length
            var text = line
            var font = bodyFont
            var marker = ""
            let quoted = !code && text.hasPrefix("> ")
            if quoted {
                text = text.dropFirst(2)
                formatted = true
            } else if !code, let token = text.firstIndex(where: { $0 == " " || $0 == "\t" }) {
                let prefix = text[..<token]
                let digits = prefix.dropLast()
                if ["*", "-", "+"].contains(String(prefix)) {
                    marker = "•"
                } else if (1...9).contains(digits.count), digits.allSatisfy(\.isNumber),
                          prefix.last == "." || prefix.last == ")" {
                    marker = String(prefix)
                }
                if !marker.isEmpty {
                    text = text[text.index(after: token)...]
                    body.append(NSAttributedString(string: marker + "\t"))
                    formatted = true
                }
            }
            if headingsEnabled, !code, !quoted, marker.isEmpty, text.first == "#" {
                let hashes = text.prefix { $0 == "#" }
                let remainder = text[hashes.endIndex...]
                let heading = remainder.drop(while: \.isWhitespace)
                if (1...3).contains(hashes.count), remainder.first?.isWhitespace == true, !heading.isEmpty {
                    let sizeIncrease: [CGFloat] = [7, 4, 2]
                    font = NSFont.boldSystemFont(ofSize: bodyFont.pointSize + sizeIncrease[hashes.count - 1])
                    text = heading
                    formatted = true
                }
            }
            let contentStart = body.length
            func append(_ value: Substring, _ face: NSFont) {
                body.append(NSAttributedString(string: String(value), attributes: [.font: face]))
            }
            if code {
                append(text, mono)
            } else {
                let plain = text
                while !text.isEmpty {
                    let run = text.prefix { !"`*_[<\\".contains($0) }
                    // Preserve literal URLs (including underscores and stars) verbatim.
                    if run.contains("://") {
                        append(text, font)
                        break
                    }
                    append(run, font)
                    text = text[run.endIndex...]
                    guard let first = text.first else { break }
                    if first == "[", let split = text.firstIndex(of: "]"),
                       text[split...].hasPrefix("]("), let end = text[split...].firstIndex(of: ")") {
                        append(text[..<split].dropFirst(), font)
                        append(" ", font)
                        append(text[split...end].dropFirst(), font)
                        text = text[text.index(after: end)...]
                        formatted = true
                        continue
                    }
                    let bold = text.hasPrefix("**") || text.hasPrefix("__")
                    let delimiter = text.prefix(bold ? 2 : 1)
                    let rest = text.dropFirst(delimiter.count)
                    // A spaced operator between numbers stays literal even if bold follows.
                    if delimiter == "**", run.last?.isWhitespace == true, rest.first?.isWhitespace == true,
                       run.last(where: { !$0.isWhitespace })?.isNumber == true,
                       rest.first(where: { !$0.isWhitespace })?.isNumber == true {
                        append(delimiter, font)
                        text = rest
                        continue
                    }
                    let end = "`*_".contains(first) ? rest.range(of: delimiter) : nil
                    let span = end.map { rest[..<$0.lowerBound] } ?? ""
                    let value = delimiter == "**" ? Substring(span.trimmingCharacters(in: .whitespaces)) : span
                    guard let end, value.first?.isWhitespace == false, value.last?.isWhitespace == false,
                          first != "_" || run.last?.isLetter != true else {
                        body.deleteCharacters(in: NSRange(location: contentStart, length: body.length - contentStart))
                        append(plain, font)
                        break
                    }
                    let face: NSFont
                    if first == "`" {
                        face = NSFontManager.shared.convert(mono, toSize: font.pointSize)
                    } else if bold {
                        face = NSFont.boldSystemFont(ofSize: font.pointSize)
                    } else {
                        face = NSFontManager.shared.convert(font, toHaveTrait: .italicFontMask)
                    }
                    append(value, face)
                    text = rest[end.upperBound...]
                    formatted = true
                }
            }
            let paragraph = NSMutableParagraphStyle()
            if quoted {
                paragraph.firstLineHeadIndent = 16
                paragraph.headIndent = paragraph.firstLineHeadIndent
            } else if !marker.isEmpty {
                let indent = ceil((marker as NSString).size(withAttributes: [.font: font]).width) + 9
                paragraph.headIndent = indent
                paragraph.tabStops = [NSTextTab(textAlignment: .left, location: indent)]
                body.addAttribute(.font, value: font, range: NSRange(location: start, length: contentStart - start))
            }
            let range = NSRange(location: start, length: body.length - start)
            body.addAttribute(.paragraphStyle, value: paragraph, range: range)
            let number = marker.isEmpty || marker == "•" ? "" : String(marker.dropLast()) + " "
            labels.append(number + body.mutableString.substring(from: contentStart))
        }
        guard fence == nil, formatted, body.length > 0 else { return nil }
        body.addAttribute(.foregroundColor, value: NSColor(WorkspacePalette.ink), range: NSRange(location: 0, length: body.length))
        bodyText = body
        spoken = labels.joined(separator: "\n")
    }

    func makeNSView(context: Context) -> NSTextView {
        let view = NSTextView()
        view.isEditable = false
        view.isSelectable = true
        view.importsGraphics = false
        view.isAutomaticLinkDetectionEnabled = false
        view.isAutomaticDataDetectionEnabled = false
        view.drawsBackground = false
        view.textContainerInset = .zero
        view.textContainer?.lineFragmentPadding = 0
        view.textContainer?.widthTracksTextView = true
        return view
    }

    func updateNSView(_ view: NSTextView, context: Context) {
        if view.textStorage?.isEqual(to: bodyText) != true { view.textStorage?.setAttributedString(bodyText) }
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: NSTextView, context: Context) -> CGSize? {
        guard let width = proposal.width, width.isFinite, width > 0 else { return nil }
        return CGSize(width: width, height: measure(width: width).height)
    }

    func anchor(for range: NSRange, in viewport: CGSize) -> UnitPoint {
        guard viewport.width > 0 else { return .center }
        let measured = measure(width: viewport.width, range: range)
        // Short messages still center as a whole. For oversized rows, align the
        // matching line with the same relative point in the viewport.
        guard measured.height > viewport.height - 24 else { return .center }
        // A proportional midpoint leaves part of the final line below the
        // viewport. Align the row end when the highlight reaches that line.
        if ceil(measured.match.maxY) >= measured.height { return .bottom }
        let fraction = measured.match.midY / max(1, measured.height)
        return UnitPoint(x: 0.5, y: min(1, max(0, fraction)))
    }

    private func measure(width: CGFloat, range: NSRange? = nil) -> (height: CGFloat, match: CGRect) {
        // Measure independently of the displayed text view. Its container tracks the
        // old frame during live resize and can report zero height for a new width.
        let storage = NSTextStorage(attributedString: bodyText)
        let layout = NSLayoutManager()
        let container = NSTextContainer(size: CGSize(width: width, height: .greatestFiniteMagnitude))
        container.lineFragmentPadding = 0
        storage.addLayoutManager(layout)
        layout.addTextContainer(container)
        layout.ensureLayout(for: container)
        let height = ceil(layout.usedRect(for: container).height)
        guard let range else { return (height, .zero) }
        let glyphs = layout.glyphRange(forCharacterRange: range, actualCharacterRange: nil)
        return (height, layout.boundingRect(forGlyphRange: glyphs, in: container))
    }
}

// True from a Connect press until its permission request and both saved-access checks finish.
@MainActor private final class ConnectNotificationsFlight: ObservableObject {
    static let shared = ConnectNotificationsFlight()
    @Published var active = false
    // Kept here, not in the pane, so a pane reopened during the request still shows the retry guidance.
    @Published var outcome: FirstLaunchOutcome?
    // A save error from a Connect that finished after its pane closed, so the reopened pane can explain it.
    @Published var saveError: String?
}

@MainActor final class MacBrowserInstallation: ObservableObject {
    static let flag = "hearth.macWorkspace.browserInstall.enabled"
    static var enabled: Bool { UserDefaults.standard.bool(forKey: flag) }
    static let shared = MacBrowserInstallation(daemon: .shared)

    enum State: Equatable {
        case checking, missing, installing, installed, failed, unavailable

        var status: String {
            switch self {
            case .checking: "Checking…"
            case .missing: "Not installed"
            case .installing: "Installing…"
            case .installed: "Installed"
            case .failed: "Hearth couldn’t install the browser. Check your connection and try again."
            case .unavailable: "Hearth couldn’t check the browser."
            }
        }

        var action: String? {
            switch self {
            case .missing: "Install Hearth Browser"
            case .failed: "Retry"
            default: nil
            }
        }

        var downloadSize: String? {
            guard self == .missing else { return nil }
            return "Approximate download size: \(MacBrowserInstallation.downloadMB) MB"
        }
    }

    // Playwright 1.49.1 CDN archive sizes, rounded in decimal MB. Includes
    // Chromium 1148, headless shell 1148 and FFmpeg 1010 for the bundled Python architecture.
    nonisolated private static var downloadMB: Int {
        #if arch(arm64)
        210
        #else
        220
        #endif
    }

    @Published private(set) var state: State = .checking
    private let daemon: DaemonManager
    private var checking = false

    init(daemon: DaemonManager) { self.daemon = daemon }

    func refresh() async {
        guard !checking, state != .installing else { return }
        checking = true
        defer { checking = false }
        let failed = state == .failed
        state = .checking
        do {
            state = try await daemon.browserIsInstalled() ? .installed : (failed ? .failed : .missing)
        } catch {
            state = failed ? .failed : .unavailable
        }
    }

    func install() async {
        guard Self.enabled, state == .missing || state == .failed else { return }
        state = .installing
        do {
            try await daemon.installBrowser()
            state = try await daemon.browserIsInstalled() ? .installed : .failed
        } catch {
            state = .failed
        }
    }
}

private struct BrowserConnection: View {
    @ObservedObject var installation: MacBrowserInstallation

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            LabeledContent("Hearth browser", value: installation.state.status)
            if let size = installation.state.downloadSize {
                Text(size)
                    .foregroundStyle(.secondary)
            }
            if installation.state == .installing {
                ProgressView()
                    .controlSize(.small)
                    .accessibilityLabel("Installing Hearth Browser")
            }
            if let action = installation.state.action {
                Button(action) { Task { await installation.install() } }
            }
        }
        .task { await installation.refresh() }
    }
}

private struct WorkspaceConnections: View {
    let support: URL
    let status: FirstLaunchFlow.Permission
    let chooseFolders: MacWorkspace.FolderChooser
    let requestPersonalPermission: MacWorkspace.PersonalPermission
    let listCalendars: MacWorkspace.CalendarCatalog
    @Binding var connectingPersonalSource: Bool
    let preferredConnection: FirstLaunchConnection?
    let starterPreviewChat: String?
    let navigation: SettingsNavigation?
    let onStarterConnection: () -> Void
    @State private var scopes = ConnectionScopes()
    @State private var outcomes: [FirstLaunchConnection: FirstLaunchOutcome] = [:]
    @State private var catalog = (calendars: [ConnectionScopes.Calendar](), mailboxes: [ConnectionScopes.Mailbox]())
    @State private var error: String?
    private enum EngineStart {
        case idle, starting
        case verifying(until: ContinuousClock.Instant)
        case failed(String)
    }

    @State private var scopeDatabase: String?
    @State private var engineReadiness: ConnectionEngineReadiness?
    @State private var engineStart: EngineStart = .idle
    @State private var readinessCheck = 0
    @State private var accessChoicesDeadline: ContinuousClock.Instant?
    @State private var accessChoicesTimedOut = false
    @AppStorage(MacWorkspace.startConnectionsEngineFlag) private var startEngineEnabled = false
    @AppStorage(MacWorkspace.connectFilesFlag) private var wholeServiceConnectionsEnabled = true
    @AppStorage(MacWorkspace.connectPersonalSourcesFlag) private var connectPersonalSourcesEnabled = true
    @State private var choosingCalendar = false
    @State private var serviceConnectionFailures: [FirstLaunchConnection: FirstLaunchOutcome] = [:]
    @State private var personalOutcomes: [PersonalConnection: FirstLaunchOutcome] = [:]
    @State private var choosingFolders = false
    @State private var connectingFiles = false
    @State private var folderSelectionOutcome: FirstLaunchOutcome?
    @State private var confirmedIndexDatabase: String?
    @State private var confirmingIndexClear = false
    @State private var clearingIndex = false
    @State private var indexClearStatus: String?
    @ObservedObject private var connectFlight = ConnectNotificationsFlight.shared
    private var connectOutcome: FirstLaunchOutcome? { connectFlight.outcome }

    private var enforced: Bool { scopeDatabase != nil }

    private var orderedConnections: [FirstLaunchConnection] {
        guard let preferredConnection else { return FirstLaunchConnection.allCases }
        return [preferredConnection] + FirstLaunchConnection.allCases.filter { $0 != preferredConnection }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Connections").font(.title2.weight(.semibold)).accessibilityAddTraits(.isHeader)
            Divider()
            if enforced { ScrollView { controls } }
            else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        browserConnection
                        engineRecovery
                        ForEach(orderedConnections) { connection in
                            let label = fallbackLabel(connection)
                            LabeledContent(connection.title, value: label)
                                .accessibilityElement(children: .ignore)
                                .accessibilityLabel(connection.title)
                                .accessibilityValue(label)
                                .accessibilityAddTraits(.isStaticText)
                        }
                        Link(destination: FirstLaunchConnection.calendar.settingsURL) {
                            Text("Review Privacy & Security").foregroundStyle(WorkspacePalette.cobalt)
                        }
                        .pointerStyle(.link)
                        Link(destination: FirstLaunchConnection.notifications.settingsURL) {
                            Text("Review Notifications").foregroundStyle(WorkspacePalette.cobalt)
                        }
                        .pointerStyle(.link)
                        telegramSetup
                    }
                }
            }
        }
        .frame(maxWidth: 440)
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .task(id: enforced) {
            if enforced { scopes = .load(in: support); await refresh(); return }
            for connection in FirstLaunchConnection.allCases {
                outcomes[connection] = await status(connection, false)
                if Task.isCancelled { return }
            }
        }
        .task(id: readinessCheck) {
            while !Task.isCancelled {
                let readiness = await DaemonManager.shared.connectionEngineReadiness()
                guard !Task.isCancelled else { return }
                engineReadiness = readiness
                let now = ContinuousClock.now
                var nextCheck = now + .seconds(3)
                if case .waitingForAccessChoices = readiness {
                    let deadline = accessChoicesDeadline ?? (now + .seconds(15))
                    accessChoicesDeadline = deadline
                    accessChoicesTimedOut = now >= deadline
                    if !accessChoicesTimedOut { nextCheck = min(nextCheck, deadline) }
                } else {
                    accessChoicesDeadline = nil
                    accessChoicesTimedOut = false
                }
                if case .starting = engineStart {
                    scopeDatabase = nil
                } else if case .ready(let database) = readiness {
                    scopeDatabase = database
                    if case .failed = engineStart { engineStart = .idle }
                    if case .verifying = engineStart { engineStart = .idle }
                } else {
                    scopeDatabase = nil
                    if case .verifying(let deadline) = engineStart, now >= deadline {
                        if case .waitingForAccessChoices = readiness {
                            engineStart = .idle
                        } else {
                            engineStart = .failed("Hearth ran out of time checking your saved access choices.")
                        }
                    }
                }
                try? await Task.sleep(until: nextCheck, clock: .continuous)
            }
        }
        .onChange(of: engineStatus) { _, status in
            AccessibilityNotification.Announcement(status).post()
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            if enforced { Task { await refresh() } }
        }
        .fileImporter(isPresented: $choosingFolders, allowedContentTypes: [.folder], allowsMultipleSelection: true) { result in
            guard enforced, let urls = try? result.get() else { return }
            let folders = urls.compactMap { ConnectionScopes.Folder($0) }
            guard folders.count == urls.count else { error = "A selected folder is unavailable."; return }
            save { $0.folders = folders }
        }
        .onChange(of: connectFlight.active) { _, active in
            // A Connect started by an earlier pane finished. Reload what it saved and recheck notifications without asking macOS.
            guard !active, enforced, UserDefaults.standard.bool(forKey: MacWorkspace.connectNotificationsFlag) else { return }
            scopes = .load(in: support)
            Task { outcomes[.notifications] = await status(.notifications, false) }
        }
        .onChange(of: connectingPersonalSource) { _, active in
            if !active && enforced { scopes = .load(in: support) }
        }
        .onChange(of: scopeDatabase) { _, _ in
            confirmingIndexClear = false
            indexClearStatus = nil
        }
        .alert("Clear Hearth’s local index?", isPresented: $confirmingIndexClear, presenting: confirmedIndexDatabase) { database in
            Button("Cancel", role: .cancel) { }
                .keyboardShortcut(.defaultAction)
            Button("Clear Local Index", role: .destructive) { clearIndex(confirmedDatabase: database) }
        } message: { _ in
            Text("This removes Hearth’s folder index entries and cached file contents on this Mac. Your original files, mail, calendar events, drafts, and connection choices stay in place.")
        }
    }
    private var engineStatus: String {
        if enforced { return "Saved access choices loaded." }
        if case .starting = engineStart { return "Starting Hearth’s engine…" }
        if case .legacyRunning = engineReadiness {
            return "Connections need Hearth's current engine, which isn't running on this Mac."
        }
        if accessChoicesTimedOut { return "Hearth couldn't load your access choices." }
        switch engineStart {
        case .verifying: return "Checking your saved access choices…"
        case .failed(let message): return message
        case .starting, .idle:
            switch engineReadiness {
            case .stopped: return "Hearth’s engine isn’t running."
            case .waitingForAccessChoices:
                return "Hearth’s engine is running and is still checking your saved access choices."
            default: return "Checking whether Hearth’s engine is running…"
            }
        }
    }

    @ViewBuilder
    private var engineRecovery: some View {
        Text(engineStatus)
        switch engineStart {
        case .starting:
            EmptyView()
        case .verifying:
            if case .legacyRunning = engineReadiness { advancedSettingsButton }
        case .idle, .failed:
            if case .legacyRunning = engineReadiness {
                if case .failed(let message) = engineStart { Text(message) }
                advancedSettingsButton
            }
            HStack {
                if canStartEngine {
                    Button("Start Hearth", action: startEngine)
                        .accessibilityLabel("Start Hearth")
                }
                Button("Retry") {
                    engineStart = .idle
                    readinessCheck += 1
                }
                .accessibilityLabel("Retry")
            }
        }
    }

    @ViewBuilder
    private var advancedSettingsButton: some View {
        if let navigation {
            Button("Open Advanced Settings", action: navigation.openAdvanced)
        }
    }

    private var canStartEngine: Bool {
        guard startEngineEnabled, DaemonManager.shared.activeEngineConfig().kind == .nb else { return false }
        switch engineReadiness {
        case .stopped, .legacyRunning: return true
        default: return false
        }
    }

    private func startEngine() {
        guard canStartEngine else { return }
        switch engineStart {
        case .starting, .verifying: return
        case .idle, .failed: break
        }
        engineStart = .starting
        Task {
            do {
                try await DaemonManager.shared.startConnectionsEngine()
                engineStart = .verifying(until: ContinuousClock.now + .seconds(15))
            } catch {
                engineStart = .failed("Hearth couldn’t start its engine.")
            }
            readinessCheck += 1
        }
    }

    private var filesRow: some View {
        let connected = !scopes.folders.isEmpty
        let label = connected ? "Connected" : "Disconnected"
        return Group {
            LabeledContent("Files", value: label)
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("Files")
                .accessibilityValue(label)
                .accessibilityAddTraits(.isStaticText)
            ForEach(scopes.folders, id: \.self) {
                LabeledContent($0.path, value: $0.available ? "Available" : "Unavailable")
            }
            if connected {
                Button("Disconnect Files") { save { $0.folders = [] } }
            } else {
                Button("Connect Files", action: connectFiles).disabled(connectingFiles)
            }
            if folderSelectionOutcome == .denied {
                Text("Allow Hearth to access the folder in System Settings, then try again.")
                Link("Open Files Access in System Settings", destination: FirstLaunchConnection.files.settingsURL)
            } else if folderSelectionOutcome == .skipped {
                Text("Folder selection was cancelled. Choose Connect Files to try again.")
            }
        }
    }

    private func serviceRow<Selection>(
        _ source: FirstLaunchConnection,
        choice: WritableKeyPath<ConnectionScopes, ConnectionScopes.ServiceChoice<Selection>?>
    ) -> some View {
        let connected = scopes[keyPath: choice]?.wholeServiceEnabled == true
        let label = connected ? "Connected" : "Disconnected"
        return Group {
            connectionLabel(source, label)
            if connected {
                Button("Disconnect \(source.title)") { save { $0[keyPath: choice] = nil } }
            } else {
                Button("Connect \(source.title)") {
                    connectService(source) { save { $0[keyPath: choice] = .wholeService(true) } }
                }
                .disabled(connectingPersonalSource)
                if let outcome = serviceConnectionFailures[source] {
                    serviceAccessGuidance(source, outcome)
                }
            }
        }
    }

    private func connectionLabel(_ source: FirstLaunchConnection, _ label: String) -> some View {
        LabeledContent(source.title, value: label)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(source.title)
            .accessibilityValue(label)
            .accessibilityAddTraits(.isStaticText)
    }

    private func serviceAccessGuidance(_ source: FirstLaunchConnection, _ outcome: FirstLaunchOutcome) -> some View {
        let settingsPane = source == .calendar ? "Calendars" : "Automation"
        let settingsURL = URL(string: source.settingsURL.absoluteString + "?Privacy_" + settingsPane)!
        let reason = outcome == .denied ? "macOS denied \(source.title) access." :
            outcome == .skipped ? "\(source.title) connection was cancelled." :
            "Hearth couldn’t connect to \(source.title)."
        return Group {
            Text("\(reason) Allow Hearth in Privacy & Security → \(settingsPane) in System Settings, then try again.")
            Link("Open \(source.title) Access in System Settings", destination: settingsURL)
        }
    }

    @ViewBuilder private var calendarRow: some View {
        let selected = scopes.calendar
        let legacy = scopes.calendarChoice?.wholeServiceEnabled == true
        let permission = outcomes[.calendar]
        connectionLabel(.calendar, selected?.label ?? "Disconnected")
        if legacy { Text("Choose a calendar to finish Calendar setup.") }
        if let failure = serviceConnectionFailures[.calendar] {
            serviceAccessGuidance(.calendar, failure)
        } else if permission == .denied || (selected != nil && permission != nil && permission != .connected) {
            serviceAccessGuidance(.calendar, permission ?? .pending)
        } else if let selected, permission == .connected, !catalog.calendars.contains(where: { $0.id == selected.id }) {
            Text("The saved calendar is unavailable. Choose another calendar to finish setup.")
        }

        if choosingCalendar && permission == .connected {
            if catalog.calendars.isEmpty {
                Text("No calendars are available. Add a calendar in Calendar, then try again.")
            } else {
                Text("Choose one calendar")
                ForEach(catalog.calendars, id: \.id) { calendar in
                    Button(calendar.label) { selectCalendar(calendar.id) }
                        .disabled(connectingPersonalSource)
                }
            }
            Button("Cancel") { choosingCalendar = false }
                .disabled(connectingPersonalSource)
        } else {
            Button(selected == nil ? "Connect Calendar" : "Change Calendar") {
                connectService(.calendar) {
                    catalog.calendars = listCalendars()
                    outcomes[.calendar] = .connected
                    choosingCalendar = true
                }
            }
            .disabled(connectingPersonalSource)
        }
        if selected != nil || legacy {
            Button("Disconnect Calendar") {
                if save({ $0.calendar = nil }) {
                    choosingCalendar = false
                    serviceConnectionFailures[.calendar] = nil
                }
            }
            .disabled(connectingPersonalSource)
        }
    }

    private func selectCalendar(_ id: String) {
        guard let database = scopeDatabase, !connectingPersonalSource else { return }
        connectingPersonalSource = true
        Task {
            defer { connectingPersonalSource = false }
            let permission = await status(.calendar, false)
            guard await verifyServiceConnection(database: database) else { return }
            guard permission == .connected else {
                outcomes[.calendar] = permission
                serviceConnectionFailures[.calendar] = permission
                choosingCalendar = false
                return
            }
            catalog.calendars = listCalendars()
            guard let calendar = catalog.calendars.first(where: { $0.id == id }) else {
                error = "That calendar is no longer available. Choose another calendar or add one in Calendar."
                return
            }
            if save({ $0.calendar = calendar }) { choosingCalendar = false }
        }
    }

    private func connectService(_ source: FirstLaunchConnection, onGranted: @escaping () -> Void) {
        guard let database = scopeDatabase, !connectingPersonalSource else { return }
        connectingPersonalSource = true
        serviceConnectionFailures[source] = nil
        error = nil
        Task {
            defer { connectingPersonalSource = false }
            guard await verifyServiceConnection(database: database) else { return }
            let outcome = await status(source, true)
            guard await verifyServiceConnection(database: database) else { return }
            if outcome == .connected {
                onGranted()
            } else {
                if source == .calendar { outcomes[.calendar] = outcome }
                serviceConnectionFailures[source] = outcome
            }
        }
    }

    private func verifyServiceConnection(database: String) async -> Bool {
        guard await DaemonManager.shared.connectionScopeDatabase() == database,
              scopeDatabase == database else {
            error = "Hearth couldn’t verify access controls. Reopen Connections and try again."
            return false
        }
        return UserDefaults.standard.object(forKey: MacWorkspace.connectFilesFlag) as? Bool ?? true
    }

    private func personalSourceRow(_ source: PersonalConnection, choice: WritableKeyPath<ConnectionScopes, Bool?>) -> some View {
        let connected = scopes[keyPath: choice] == true
        let label = connected ? "Connected" : "Disconnected"
        return Group {
            LabeledContent(source.title, value: label)
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(source.title)
                .accessibilityValue(label)
                .accessibilityAddTraits(.isStaticText)
            if connected {
                Button("Disconnect \(source.title)") {
                    save { $0[keyPath: choice] = nil }
                }
            } else {
                Button("Connect \(source.title)") { connectPersonalSource(source, choice: choice) }
                    .disabled(connectingPersonalSource)
                if personalOutcomes[source] == .denied {
                    Text("macOS denied access to \(source.title). Review Privacy & Security in System Settings, then try again.")
                } else if personalOutcomes[source] != nil {
                    Text("Hearth couldn’t connect to \(source.title). Press Connect \(source.title) to try again.")
                }
            }
        }
    }

    private func connectPersonalSource(_ source: PersonalConnection, choice: WritableKeyPath<ConnectionScopes, Bool?>) {
        guard let database = scopeDatabase, !connectingPersonalSource else { return }
        connectingPersonalSource = true
        personalOutcomes[source] = nil
        error = nil
        Task {
            defer { connectingPersonalSource = false }
            // Check the current service before asking and again before saving the choice.
            guard await DaemonManager.shared.connectionScopeDatabase() == database,
                  UserDefaults.standard.object(forKey: MacWorkspace.connectPersonalSourcesFlag) as? Bool ?? true else { return }
            let outcome = await requestPersonalPermission(source)
            guard await DaemonManager.shared.connectionScopeDatabase() == database,
                  UserDefaults.standard.object(forKey: MacWorkspace.connectPersonalSourcesFlag) as? Bool ?? true else { return }
            if outcome == .connected {
                save { $0[keyPath: choice] = true }
            } else {
                personalOutcomes[source] = outcome
            }
        }
    }

    private func connectFiles() {
        guard let database = scopeDatabase, !connectingFiles else { return }
        connectingFiles = true
        folderSelectionOutcome = nil
        error = nil
        Task {
            defer { connectingFiles = false }
            guard let urls = await chooseFolders(), !urls.isEmpty else {
                folderSelectionOutcome = .skipped
                return
            }
            guard await DaemonManager.shared.connectionScopeDatabase() == database else {
                error = "Hearth couldn’t verify access controls. Reopen Connections and try again."
                return
            }
            do {
                let folders = try urls.map { try ConnectionScopes.Folder(validating: $0) }
                save { $0.folders = folders }
            } catch let failure as POSIXError where failure.code == .EACCES || failure.code == .EPERM {
                folderSelectionOutcome = .denied
            } catch {
                self.error = "A selected folder is unavailable. Choose Connect Files to try again."
            }
        }
    }

    private func fallbackLabel(_ connection: FirstLaunchConnection) -> String {
        switch outcomes[connection] {
        case nil: return "Checking…"
        case .pending: return "Unconfirmed"
        case .failed: return "Check failed"
        case .skipped: return "Skipped"
        case .denied: return "Access denied"
        case .connected:
            switch connection {
            case .files: return "Setup folder readable"
            case .email: return "Mail automation allowed"
            case .calendar, .notifications: return "Mac permission granted"
            }
        }
    }

    @ViewBuilder private var browserConnection: some View {
        if MacBrowserInstallation.enabled {
            BrowserConnection(installation: .shared)
        }
    }

    @ViewBuilder private var telegramSetup: some View {
        if TelegramConnection.enabled(in: support) {
            if UserDefaults.standard.object(forKey: MacWorkspace.sleepNoticeFlag) as? Bool ?? true {
                Text("While this Mac is asleep, Hearth can’t reply on Telegram or run scheduled checks.")
            }
            TelegramConnection(store: .init(support: support))
        }
    }

    @ViewBuilder private var controls: some View {
        browserConnection
        ForEach(orderedConnections.filter { $0 != .notifications }) { connection in
            switch connection {
            case .calendar:
                if wholeServiceConnectionsEnabled { calendarRow }
                else { picker(.calendar, \.calendar, catalog.calendars, label: { $0.label }) }
            case .email:
                if wholeServiceConnectionsEnabled { serviceRow(.email, choice: \.emailChoice) }
                else { picker(.email, \.email, catalog.mailboxes, label: { $0.label + " · " + $0.displayPath }) }
            case .files:
                if wholeServiceConnectionsEnabled { filesRow }
                else {
                    LabeledContent("Files", value: scopes.folders.isEmpty ? "Disconnected" : "Selected folders")
                    ForEach(scopes.folders, id: \.self) { LabeledContent($0.path, value: $0.available ? "Available" : "Unavailable") }
                    Button("Change Folders") { choosingFolders = true }
                    if !scopes.folders.isEmpty { Button("Disconnect Files") { save { $0.folders = [] } } }
                }
            case .notifications: EmptyView()
            }
        }
        if wholeServiceConnectionsEnabled {
            Text("macOS grants full Calendar access and control of Mail. Choose one calendar for Hearth. Connect Mail to save your access choice. Mail handles sync. Sending requires approval.")
        } else {
            Text("macOS grants full Calendar access and control of Mail. Hearth reads your selections locally. Mail handles sync. Sending requires approval.")
        }
        if UserDefaults.standard.bool(forKey: MacWorkspace.connectNotificationsFlag) { notificationsRow }
        else {
            Toggle("Mac notifications", isOn: Binding(get: { scopes.notifications }, set: { enabled in
                if save({ $0.notifications = enabled }) && enabled { Task { await refresh(.notifications) } }
            }))
            if outcomes[.notifications] == .denied { Link("Notifications Access Denied", destination: FirstLaunchConnection.notifications.settingsURL) }
        }
        Text("Updates stay in chat. macOS controls notification delivery and previews.")
        if connectPersonalSourcesEnabled {
            personalSourceRow(.contacts, choice: \.contacts)
            personalSourceRow(.appleNotes, choice: \.appleNotes)
        }
        if let error = error ?? connectFlight.saveError { Text(error).foregroundStyle(.red) }
        Text(verbatim: engineStatus).foregroundStyle(.secondary)
        Divider()
        Text("Local Index").font(.headline).accessibilityAddTraits(.isHeader)
        Text("Hearth uses this index for local file search. Disconnecting stops future reads and keeps the index.")
        Button(clearingIndex ? "Clearing local index…" : "Clear Local Index") {
            confirmedIndexDatabase = scopeDatabase
            confirmingIndexClear = true
        }
        .disabled(clearingIndex)
        if let indexClearStatus { Text(indexClearStatus) }
        telegramSetup
    }

    // Pressing Connect is the only path that asks macOS for notification permission.
    @ViewBuilder private var notificationsRow: some View {
        let connected = scopes.notifications && outcomes[.notifications] == .connected
        let value = connected ? "Connected" : "Disconnected"
        LabeledContent("Notifications", value: value)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Notifications")
            .accessibilityValue(value)
            .accessibilityAddTraits(.isStaticText)
        if connected {
            Button("Disconnect Notifications") { save { $0.notifications = false } }
        } else {
            Button("Connect") { connectNotifications() }
                .accessibilityLabel("Connect Notifications")
                .disabled(connectFlight.active)
            // Revoked in macOS while Hearth still has the saved preference: keep a way to clear it.
            if scopes.notifications { Button("Turn Off Notifications") { save { $0.notifications = false } } }
            // The passive check keeps the denial known after the pane is reopened.
            // Keep the denial link after reopen, but drop it once the passive check sees permission granted.
            if outcomes[.notifications] == .denied || (connectOutcome == .denied && outcomes[.notifications] != .connected) {
                Text("macOS blocked notifications for Hearth. Allow Hearth in Notifications in System Settings, then come back and press Connect.")
                Link("Open Notifications in System Settings", destination: FirstLaunchConnection.notifications.settingsURL)
            } else if connectOutcome != nil && !(connectOutcome == .denied && outcomes[.notifications] == .connected) {
                Text("Notifications weren’t turned on. Press Connect to try again.")
            }
        }
    }

    private func connectNotifications() {
        // The in-flight flag lives outside the view, so leaving and reopening Connections cannot reset it
        // while the request or the second saved-access check is still running.
        guard enforced, !connectFlight.active, let database = scopeDatabase else { return }
        connectFlight.active = true
        connectFlight.outcome = nil
        connectFlight.saveError = nil
        Task {
            defer { connectFlight.active = false }
            // The last poll may be stale: only ask macOS while saved access is still verified.
            guard await DaemonManager.shared.connectionScopeDatabase() == database else { return }
            let outcome = await status(.notifications, true)
            // Keep the preference off if saved access was lost while macOS asked.
            // Stay in flight until this second check finishes, so a second press cannot overlap it.
            guard await DaemonManager.shared.connectionScopeDatabase() == database else { return }
            outcomes[.notifications] = outcome
            if outcome == .connected {
                if !save({ $0.notifications = true }) { connectFlight.saveError = "Hearth couldn’t save the connection change." }
            } else { connectFlight.outcome = outcome }
        }
    }

    private func clearIndex(confirmedDatabase: String) {
        guard scopeDatabase == confirmedDatabase, !clearingIndex else { return }
        clearingIndex = true
        indexClearStatus = nil
        Task {
            let result = try? await DaemonManager.shared.clearLocalIndex(confirmedDatabase: confirmedDatabase)
            clearingIndex = false
            if scopeDatabase == confirmedDatabase {
                indexClearStatus = result ?? "Hearth couldn’t clear its local index. Check Connections and try again."
            }
        }
    }
    private func picker<T: Hashable>(_ source: FirstLaunchConnection, _ key: WritableKeyPath<ConnectionScopes, T?>, _ choices: [T], label: @escaping (T) -> String) -> some View {
        let selected = scopes[keyPath: key]
        let permission = outcomes[source] ?? .pending
        let value = ConnectionScopes.message(selected: selected != nil, present: selected.map(choices.contains) ?? false, permission: permission)
        return Menu("\(source.title) · \(value)") {
            if let selected { Text(label(selected)) }
            ForEach(choices, id: \.self) { choice in
                Button(label(choice)) { save(offerStarter: permission == .connected) { $0[keyPath: key] = choice } }
            }
            if selected != nil { Button("Disconnect") { save { $0[keyPath: key] = nil } } }
            Button("Check Access") { Task { await refresh(source) } }
            if permission != .connected { Link("Open System Settings", destination: source.settingsURL) }
        }
    }
    @discardableResult
    private func save(offerStarter: Bool = false, _ change: (inout ConnectionScopes) -> Void) -> Bool {
        // Another Connections pane may have saved while this one was open, so apply the change to what is on disk now,
        // whatever the flag says. Only a missing file means no saved choices yet. Any other read or decode failure leaves the file alone.
        var next: ConnectionScopes
        do {
            next = try JSONDecoder().decode(ConnectionScopes.self, from: Data(contentsOf: ConnectionScopes.file(in: support)))
        } catch let failure as CocoaError where failure.code == .fileReadNoSuchFile || failure.code == .fileNoSuchFile {
            next = ConnectionScopes()
        } catch {
            self.error = "Hearth couldn’t save the connection change."
            return false
        }
        let previous = next
        change(&next)
        let starterChat = offerStarter && previous.starterPreviewChat == nil &&
            ((previous.calendar == nil && next.calendar != nil) || (previous.email == nil && next.email != nil))
            ? starterPreviewChat : nil
        if let starterChat { next.starterPreviewChat = starterChat }
        do {
            try next.save(in: support)
            scopes = next
            error = nil
            connectFlight.saveError = nil
            if starterChat != nil { onStarterConnection() }
            return true
        }
        catch { self.error = "Hearth couldn’t save the connection change."; return false }
    }
    private func refresh(_ request: FirstLaunchConnection? = nil) async {
        for connection in FirstLaunchConnection.allCases where connection != .files && enforced {
            if wholeServiceConnectionsEnabled && connection == .email { continue }
            outcomes[connection] = await status(connection, request == connection)
        }
        guard enforced else { return }
        let canListCalendars = outcomes[.calendar] == .connected &&
            (!wholeServiceConnectionsEnabled || scopes.calendar != nil || choosingCalendar)
        catalog.calendars = canListCalendars ? listCalendars() : []
        if outcomes[.calendar] != .connected { choosingCalendar = false }
        guard !wholeServiceConnectionsEnabled else { return }
        catalog.mailboxes = outcomes[.email] == .connected ? await Task.detached { Self.mailCatalog() }.value : []
    }
    nonisolated private static func mailCatalog() -> [ConnectionScopes.Mailbox] {
        let script = """
        const visit = (owner, account, label, prefix) => owner.mailboxes().flatMap(box => {
            const path = [...prefix, String(box.name())]; return [{account, label, path}, ...visit(box, account, label, path)]; });
        JSON.stringify(Application('com.apple.mail').accounts().filter(a => a.enabled()).flatMap(a =>
            visit(a, String(a.id()), a.name() + ' (' + a.emailAddresses().join(', ') + ')', [])));
        """
        guard let language = OSALanguage(forName: "JavaScript"),
              let result = OSAScript(source: script, language: language).executeAndReturnError(nil)?.stringValue,
              let rows = try? JSONDecoder().decode([ConnectionScopes.Mailbox].self, from: Data(result.utf8)) else { return [] }
        return Dictionary(grouping: rows) { [$0.account] + $0.path }.values.compactMap { $0.count == 1 ? $0.first : nil }
            .sorted { ($0.label, $0.displayPath, $0.account) < ($1.label, $1.displayPath, $1.account) }
    }
}
struct ConnectionScopes: Codable {
    static let ideaSourcesChanged = Notification.Name("HearthConnectionIdeaSourcesChanged")
    struct Calendar: Codable, Hashable { let id: String; let label: String }
    struct Mailbox: Codable, Hashable {
        let account, label: String
        let path: [String]
        var displayPath: String { path.joined(separator: " › ") }
    }
    struct Folder: Codable, Hashable {
        let path: String
        let device, inode: UInt64
        init?(_ url: URL) {
            try? self.init(validating: url)
        }
        init(validating url: URL) throws {
            let path = url.resolvingSymlinksInPath().path
            var info = stat()
            guard stat(path, &info) == 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
            guard info.st_mode & S_IFMT == S_IFDIR else { throw POSIXError(.ENOTDIR) }
            guard access(path, R_OK | X_OK) == 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
            (self.path, device, inode) = (path, UInt64(UInt32(bitPattern: info.st_dev)), info.st_ino)
        }
        var available: Bool { Self(URL(fileURLWithPath: path)) == self }
    }
    enum ServiceChoice<Selection: Codable>: Codable {
        case selected(Selection)
        case wholeService(Bool)

        var selection: Selection? {
            if case .selected(let value) = self { return value }
            return nil
        }

        var wholeServiceEnabled: Bool {
            if case .wholeService(true) = self { return true }
            return false
        }

        init(from decoder: Decoder) throws {
            let value = try decoder.singleValueContainer()
            if let enabled = try? value.decode(Bool.self) {
                self = .wholeService(enabled)
            } else {
                self = .selected(try value.decode(Selection.self))
            }
        }

        func encode(to encoder: Encoder) throws {
            var value = encoder.singleValueContainer()
            switch self {
            case .wholeService(let enabled): try value.encode(enabled)
            case .selected(let selection): try value.encode(selection)
            }
        }
    }

    var calendarChoice: ServiceChoice<Calendar>?
    var emailChoice: ServiceChoice<Mailbox>?
    var calendar: Calendar? {
        get { calendarChoice?.selection }
        set { calendarChoice = newValue.map(ServiceChoice.selected) }
    }
    var email: Mailbox? {
        get { emailChoice?.selection }
        set { emailChoice = newValue.map(ServiceChoice.selected) }
    }
    var folders: [Folder] = []
    var notifications = false
    var starterPreviewChat: String?
    var contacts: Bool?
    var appleNotes: Bool?

    init(calendar: Calendar? = nil, email: Mailbox? = nil, folders: [Folder] = [], notifications: Bool = false) {
        self.calendar = calendar
        self.email = email
        self.folders = folders
        self.notifications = notifications
    }

    private enum CodingKeys: String, CodingKey {
        case calendarChoice = "calendar"
        case emailChoice = "email"
        case folders, notifications, starterPreviewChat, contacts
        case appleNotes = "apple_notes"
    }

    static func file(in support: URL) -> URL { support.appendingPathComponent("data/connection-scopes.json") }
    static func load(in support: URL) -> Self {
        (try? JSONDecoder().decode(Self.self, from: Data(contentsOf: file(in: support)))) ?? Self()
    }
    func save(in support: URL) throws {
        let url = Self.file(in: support)
        let previous = Self.load(in: support)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try JSONEncoder().encode(self).write(to: url, options: .atomic)
        if previous.calendar != calendar || previous.email != email {
            NotificationCenter.default.post(name: Self.ideaSourcesChanged, object: support)
        }
    }
    static func message(selected: Bool, present: Bool, permission: FirstLaunchOutcome) -> String {
        if permission == .denied { return "Access denied" }
        if !selected { return "Disconnected" }
        return permission != .connected ? "Access unavailable" : present ? "Connected" : "Selection unavailable"
    }
    @MainActor @discardableResult
    static func notify(in support: URL, chat: String? = nil, update: String? = nil) async -> MacDelivery.Outcome {
        guard MacWorkspace.enabled, load(in: support).notifications else { return .off }
        guard !NSApplication.shared.isActive else { return .appActive }
        guard await DaemonManager.shared.connectionScopeDatabase() != nil else { return .serviceStopped }
        guard await FirstLaunchMac.permission(.notifications, request: false) == .connected else { return .notAllowed }
        let content = UNMutableNotificationContent()
        content.title = "Hearth"; content.body = "There’s an update in your chat."
        if let chat, let update { content.userInfo = ["chat": chat, "update": update] }
        do {
            try await UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: update ?? UUID().uuidString, content: content, trigger: nil))
            return .posted
        } catch { return .failed }
    }
}
