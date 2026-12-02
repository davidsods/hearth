import Foundation

/// Shared app objects wired from SwiftUI and AppKit (status item + delegate).
enum HearthServices {
    @MainActor static let appState = AppState()
    @MainActor static let statusBar = StatusBarController()
}