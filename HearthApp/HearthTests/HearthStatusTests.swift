#if os(macOS)
import XCTest

@testable import Hearth

final class HearthStatusTests: XCTestCase {
    func testParseWorkingStatus() throws {
        let json = """
        {
          "state": "working",
          "summary": "Hearth is working.",
          "fix_action": "none",
          "fix_label": "",
          "crash_loop": false
        }
        """.data(using: .utf8)!
        let snap = try XCTUnwrap(HearthStatusSnapshot.parse(jsonData: json))
        XCTAssertEqual(snap.state, .working)
        XCTAssertEqual(snap.titleLine, "Working")
        XCTAssertEqual(snap.fixAction, "none")
    }

    func testParseNeedsAttention() throws {
        let json = """
        {
          "state": "needs_attention",
          "summary": "Cannot reach local Ollama.",
          "fix_action": "start_ollama",
          "fix_label": "Start Ollama",
          "crash_loop": true
        }
        """.data(using: .utf8)!
        let snap = try XCTUnwrap(HearthStatusSnapshot.parse(jsonData: json))
        XCTAssertEqual(snap.state, .needsAttention)
        XCTAssertEqual(snap.fixLabel, "Start Ollama")
        XCTAssertTrue(snap.crashLoop)
    }
}
#endif