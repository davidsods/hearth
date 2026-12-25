import SwiftUI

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

    private enum Destination: Hashable { case chat(URL), connections, debug }

    @State private var store: WorkspaceChats
    @State private var destination: Destination?
    @State private var focusNewChat: URL?
    @FocusState private var composerFocused: Bool
    private let connectionStatus: FirstLaunchFlow.Permission

    init(store: WorkspaceChats, connectionStatus: @escaping FirstLaunchFlow.Permission = FirstLaunchMac.permission) {
        _store = State(initialValue: store)
        self.connectionStatus = connectionStatus
    }

    var body: some View {
        HStack(spacing: 0) {
            rail
            Divider()
            detail.frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .frame(minWidth: 660, minHeight: 420)
        .background(WorkspacePalette.salt)
        .foregroundStyle(WorkspacePalette.ink)
        .tint(WorkspacePalette.cobalt)
        .preferredColorScheme(.light)
        .task {
            store.load()
            if destination == nil, let chat = store.chats.last { destination = .chat(chat.id) }
        }
    }

    private var rail: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label {
                Text("Hearth").font(.headline)
            } icon: {
                RoundedRectangle(cornerRadius: 3).strokeBorder(lineWidth: 1.5)
                    .frame(width: 15, height: 15).accessibilityHidden(true)
            }
            .padding(.vertical, 4)
            Button(action: newChat) { Label("New Chat", systemImage: "plus") }
                .buttonStyle(.borderedProminent)
                .tint(WorkspacePalette.cobalt)
                .keyboardShortcut("n", modifiers: .command)
            if let error = store.error { Text(error).font(.callout) }
            ScrollView {
                VStack(spacing: 2) {
                    ForEach(store.chats.reversed()) { chat in
                        row(chat.title, icon: "bubble", target: .chat(chat.id))
                    }
                }
            }
            Divider()
            row("Connections", icon: "link", target: .connections)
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

    private func row(_ title: String, icon: String, target: Destination) -> some View {
        let selected = destination == target
        return Button {
            destination = target
        } label: {
            Label(title, systemImage: icon)
                .lineLimit(1)
                .padding(.horizontal, 8)
                .padding(.vertical, 6)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
        }
        .buttonStyle(.borderless)
        .foregroundStyle(selected ? WorkspacePalette.salt : WorkspacePalette.ink)
        .background(selected ? WorkspacePalette.cobalt : .clear, in: RoundedRectangle(cornerRadius: 6))
        .accessibilityLabel(title)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    @ViewBuilder private var detail: some View {
        switch destination {
        case let .chat(id):
            if let chat = store.chats.first(where: { $0.id == id }) { conversation(chat) }
        case .connections:
            WorkspaceConnections(status: connectionStatus)
        case .debug:
            Text("Debug").font(.title2).accessibilityAddTraits(.isHeader)
        case nil:
            ContentUnavailableView("Start a chat", systemImage: "bubble",
                                   description: Text("Choose New Chat to message Hearth."))
        }
    }

    private func conversation(_ chat: WorkspaceChats.Chat) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(chat.title).font(.title2.weight(.semibold)).lineLimit(1)
                .accessibilityAddTraits(.isHeader)
                .padding(.vertical, 16)
            Divider()
            ScrollViewReader { reader in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 18) {
                        ForEach(Array(chat.messages.enumerated()), id: \.offset) { _, message in
                            VStack(alignment: .leading, spacing: 5) {
                                Text(message.role == "user" ? "You" : "Hearth").font(.callout.weight(.semibold))
                                Text(message.content).textSelection(.enabled)
                            }
                            .accessibilityElement(children: .combine)
                        }
                        Color.clear.frame(height: 1).id("latest").accessibilityHidden(true)
                    }
                    .padding(.vertical, 18)
                }
                .onChange(of: chat.messages.count, initial: true) { _, _ in reader.scrollTo("latest", anchor: .bottom) }
            }
            .id(chat.id)
            if let error = chat.error { Text(error).font(.callout).padding(.bottom, 8) }
            if chat.readable {
                HStack {
                    TextField("Message Hearth", text: Binding(
                        get: { store.chats.first(where: { $0.id == chat.id })?.draft ?? "" },
                        set: { store.setDraft($0, in: chat.id) }
                    ))
                    .textFieldStyle(.plain)
                    .focused($composerFocused)
                    .onChange(of: chat.id, initial: true) { _, id in
                        if focusNewChat == id {
                            composerFocused = true
                            focusNewChat = nil
                        }
                    }
                    .disabled(chat.sending)
                    .onSubmit { send(chat.id) }
                    Button(chat.sending ? "Replying…" : "Send") { send(chat.id) }
                        .buttonStyle(.borderedProminent)
                        .tint(WorkspacePalette.cobalt)
                        .disabled(!chat.canSend)
                }
                .padding(10)
                .background(WorkspacePalette.slate, in: RoundedRectangle(cornerRadius: 9))
                .padding(.bottom, 16)
            }
        }
        .frame(maxWidth: 680)
        .padding(.horizontal, 24)
        .frame(maxWidth: .infinity)
    }

    private func newChat() {
        guard let id = store.create() else { return }
        focusNewChat = id
        destination = .chat(id)
    }

    private func send(_ id: URL) {
        Task {
            await store.send(in: id)
            if destination == .chat(id) { composerFocused = true }
        }
    }
}

private struct WorkspaceConnections: View {
    let status: FirstLaunchFlow.Permission
    @State private var outcomes: [FirstLaunchConnection: FirstLaunchOutcome] = [:]

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Connections").font(.title2.weight(.semibold)).accessibilityAddTraits(.isHeader)
            Divider()
            ForEach(FirstLaunchConnection.allCases) { connection in
                let label = outcomes[connection].map { $0 == .pending ? "Disconnected" : $0.rawValue } ?? "Checking…"
                LabeledContent(connection.title, value: label)
            }
        }
        .frame(maxWidth: 440)
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .task {
            for connection in FirstLaunchConnection.allCases {
                outcomes[connection] = await status(connection, false)
            }
        }
    }
}
