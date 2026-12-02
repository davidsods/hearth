import SwiftUI

/// Keeps `LaunchWindowCoordinator` in the SwiftUI scene graph even when the Welcome window is suppressed.
struct InvisibleLifecycleHost: View {
    @EnvironmentObject private var appState: AppState

    var body: some View {
        LaunchWindowCoordinator()
            .environmentObject(appState)
            .frame(width: 0, height: 0)
            .background(HiddenWindowAccessor())
    }
}

private struct HiddenWindowAccessor: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        DispatchQueue.main.async {
            guard let window = view.window else { return }
            window.setIsVisible(false)
            window.setFrame(NSRect(x: 0, y: 0, width: 1, height: 1), display: false)
            window.level = .normal
            window.collectionBehavior = [.transient, .ignoresCycle]
        }
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {}
}