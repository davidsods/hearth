import XCTest

final class WorkspaceUITests: XCTestCase {
    private struct Configuration: Decodable {
        let app: String
        let arguments: [String]
        let fixture: String
    }

    private struct Fixture: Decodable {
        let messages: [String]
        let replyPrefix: String
        let history: [Message]

        struct Message: Decodable { let content: String }
    }

    @MainActor func testChatsRelaunchInTheirOriginalThreads() throws {
        continueAfterFailure = false
        let env = ProcessInfo.processInfo.environment
        let data = Data(try XCTUnwrap(env["HEA506_CONFIGURATION"]).utf8)
        let decoder = JSONDecoder()
        let config = try decoder.decode(Configuration.self, from: data)
        let fixture = try decoder.decode(Fixture.self, from: Data(contentsOf: URL(fileURLWithPath: config.fixture)))
        let app = XCUIApplication(url: URL(fileURLWithPath: config.app))
        app.launchArguments = config.arguments
        app.launch()
        defer { app.terminate() }

        let window = app.windows["Workspace Fixture"]
        let sidebar = window.descendants(matching: .any).matching(identifier: "workspace-sidebar").firstMatch
        let buttons = sidebar.buttons
        func button(_ title: String) -> XCUIElement {
            buttons.matching(NSPredicate(format: "label == %@", title)).firstMatch
        }
        let newChat = button("New Chat")
        XCTAssertTrue(newChat.waitForExistence(timeout: 5))
        let legacy = try XCTUnwrap(fixture.history.first?.content)
        XCTAssertEqual(buttons.allElementsBoundByIndex.map(\.label), ["New Chat", legacy, "Connections", "Debug"])
        let legacyReply = try XCTUnwrap(fixture.history.last?.content)
        button(legacy).click()
        XCTAssertTrue(label(containing: legacyReply, in: window).exists)
        button("Connections").click()
        XCTAssertFalse(app.descendants(matching: .any)["Routines"].exists)

        for message in fixture.messages {
            newChat.click()
            app.typeText(message + "\r")
            XCTAssertTrue(label(containing: fixture.replyPrefix + message, in: window).waitForExistence(timeout: 8))
        }

        app.terminate()
        app.launch()
        XCTAssertTrue(newChat.waitForExistence(timeout: 5))
        for message in fixture.messages {
            let chat = button(message)
            XCTAssertTrue(chat.exists)
            chat.click()
            XCTAssertTrue(label(containing: fixture.replyPrefix + message, in: window).exists)
            for other in fixture.messages where other != message {
                XCTAssertFalse(label(containing: fixture.replyPrefix + other, in: window).exists)
            }
        }
        button(legacy).click()
        XCTAssertTrue(label(containing: legacyReply, in: window).exists)
    }

    @MainActor private func label(containing text: String, in window: XCUIElement) -> XCUIElement {
        window.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", text)).firstMatch
    }

    @MainActor func testNativeFirstLaunchAndChatWithoutTelegram() throws {
        let env = ProcessInfo.processInfo.environment
        let config = try JSONDecoder().decode(Configuration.self, from: Data(try XCTUnwrap(env["HEA506_CONFIGURATION"]).utf8))
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: URL(fileURLWithPath: config.fixture)))
        let support = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let data = support.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: support) }
        try Data("HEARTH_NB_TELEGRAM_PAIRING=1\n".utf8).write(to: support.appendingPathComponent(".env"))
        try Data(#"{"botId":991111,"username":"synthetic_hearth_bot"}"#.utf8)
            .write(to: data.appendingPathComponent("telegram-link-bot.json"))
        var arguments = config.arguments
        arguments[2] = support.path
        let app = XCUIApplication(url: URL(fileURLWithPath: config.app))
        app.launchArguments = arguments + ["synthetic-first-launch"]
        app.launch()
        defer { app.terminate() }
        let window = app.windows["Workspace Fixture"]
        let newChat = window.buttons["New Chat"]
        XCTAssertTrue(newChat.waitForExistence(timeout: 8))
        newChat.click()
        let prompt = try XCTUnwrap(fixture.messages.first)
        app.typeText(prompt + "\r")
        XCTAssertTrue(label(containing: fixture.replyPrefix + prompt, in: window).waitForExistence(timeout: 8))
        window.buttons["Connections"].click()
        XCTAssertTrue(window.buttons["Link Telegram"].waitForExistence(timeout: 5))
        XCTAssertTrue(label(containing: "Hearth’s model runs on this Mac. Telegram carries the messages", in: window).exists)
        XCTAssertFalse(FileManager.default.fileExists(atPath: data.appendingPathComponent("telegram-link.json").path))
    }
}
