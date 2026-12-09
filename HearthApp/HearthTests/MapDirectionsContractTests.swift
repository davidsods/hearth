import XCTest

final class MapDirectionsContractTests: XCTestCase {
    func testAppleMapsLinkDriving() {
        let url = AppleMapsLink.directionsURL(
            destination: "SFO",
            origin: "123 Home St",
            mode: "driving"
        )
        XCTAssertTrue(url.hasPrefix("https://maps.apple.com/"))
        XCTAssertTrue(url.contains("daddr=SFO"))
        XCTAssertTrue(url.contains("saddr=123"))
        XCTAssertTrue(url.contains("dirflg=d"))
    }

    func testRequestJSONRoundTrip() throws {
        let json = """
        {"op":"travel","origin":"home","destination":"SFO","mode":"driving","depart_at":"2026-01-01T15:00:00"}
        """.data(using: .utf8)!
        let req = try JSONDecoder().decode(MapDirectionsRequest.self, from: json)
        XCTAssertEqual(req.op, .travel)
        XCTAssertEqual(req.destination, "SFO")
        XCTAssertEqual(req.departAt, "2026-01-01T15:00:00")
    }
}