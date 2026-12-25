import Foundation

/// Shared app objects wired from SwiftUI and AppKit (status item + delegate).
enum HearthServices {
    @MainActor static let appState = AppState()
    @MainActor static let statusBar = StatusBarController()
    /// Shared by the window and the notification handler, so updates arrive with the window closed.
    @MainActor static let chats = WorkspaceChats()
}