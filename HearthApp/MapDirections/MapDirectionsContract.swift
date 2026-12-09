import Foundation

/// JSON contract shared by the mapkit-directions CLI and hearth-nb (HEA-93).
enum MapDirectionsOp: String, Codable {
    case travel
    case nearby
}

struct MapDirectionsRequest: Codable {
    var op: MapDirectionsOp
    var origin: String?
    var destination: String?
    var mode: String?
    var departAt: String?
    var category: String?

    enum CodingKeys: String, CodingKey {
        case op
        case origin
        case destination
        case mode
        case departAt = "depart_at"
        case category
    }
}

struct MapDirectionsResponse: Codable {
    var status: String
    var etaMinutes: Int?
    var distanceMiles: Double?
    var routeSummary: String?
    var placeLabel: String?
    var name: String?
    var summary: String?
    var message: String?

    enum CodingKeys: String, CodingKey {
        case status
        case etaMinutes = "eta_minutes"
        case distanceMiles = "distance_miles"
        case routeSummary = "route_summary"
        case placeLabel = "place_label"
        case name
        case summary
        case message
    }
}

enum AppleMapsLink {
    static func dirflg(mode: String) -> String {
        switch mode.lowercased() {
        case "walking", "walk", "w": return "w"
        case "transit", "r": return "r"
        default: return "d"
        }
    }

    static func directionsURL(destination: String, origin: String?, mode: String) -> String {
        var items: [URLQueryItem] = [
            URLQueryItem(name: "daddr", value: destination),
            URLQueryItem(name: "dirflg", value: dirflg(mode: mode)),
        ]
        if let origin, !origin.isEmpty {
            items.insert(URLQueryItem(name: "saddr", value: origin), at: 0)
        }
        var components = URLComponents()
        components.scheme = "https"
        components.host = "maps.apple.com"
        components.path = "/"
        components.queryItems = items
        return components.url?.absoluteString ?? "https://maps.apple.com/"
    }
}