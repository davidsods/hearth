// mapkit-directions: JSON stdin/stdout helper for hearth-nb travel tools (HEA-93).
import CoreLocation
import Foundation
import MapKit

@main
struct MapDirectionsCLI {
    private static let finished = DispatchSemaphore(value: 0)

    static func main() {
        let input = FileHandle.standardInput.readDataToEndOfFile()
        guard let req = try? JSONDecoder().decode(MapDirectionsRequest.self, from: input) else {
            emit(MapDirectionsResponse(status: "error", message: "invalid request JSON"))
            return
        }
        switch req.op {
        case .travel:
            runTravel(req)
        case .nearby:
            runNearby(req)
        }
        // Callbacks from CLGeocoder/MapKit arrive on the main queue, which finished.wait() would block.
        RunLoop.main.run()
    }

    static func runTravel(_ req: MapDirectionsRequest) {
        let dest = (req.destination ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !dest.isEmpty else {
            emit(MapDirectionsResponse(status: "error", message: "destination required"))
            return
        }
        let mode = (req.mode ?? "driving").lowercased()
        geocode(dest) { destItem in
            guard let destItem else {
                emit(MapDirectionsResponse(status: "unknown_place"))
                return
            }
            let destPlacemark = MKPlacemark(placemark: destItem)
            finishTravel(origin: req.origin, destPlacemark: destPlacemark, destLabel: dest, mode: mode)
        }
    }

    static func finishTravel(origin: String?, destPlacemark: MKPlacemark, destLabel: String, mode: String) {
        let request = MKDirections.Request()
        request.destination = MKMapItem(placemark: destPlacemark)
        request.transportType = transport(mode: mode)
        if let origin, !origin.isEmpty {
            geocode(origin) { originItem in
                if let originItem {
                    request.source = MKMapItem(placemark: MKPlacemark(placemark: originItem))
                }
                calculate(request: request, destLabel: destLabel)
            }
        } else {
            calculate(request: request, destLabel: destLabel)
        }
    }

    static func calculate(request: MKDirections.Request, destLabel: String) {
        MKDirections(request: request).calculate { response, error in
            guard let route = response?.routes.first, error == nil else {
                emit(MapDirectionsResponse(status: "error", message: "directions unavailable"))
                return
            }
            let miles = route.distance / 1609.34
            let minutes = Int(ceil(route.expectedTravelTime / 60.0))
            let summary = route.name.isEmpty ? "via Apple Maps" : route.name
            emit(
                MapDirectionsResponse(
                    status: "ok",
                    etaMinutes: minutes,
                    distanceMiles: miles,
                    routeSummary: summary,
                    placeLabel: destLabel
                )
            )
        }
    }

    static func runNearby(_ req: MapDirectionsRequest) {
        let category = (req.category ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let origin = (req.origin ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !category.isEmpty, !origin.isEmpty else {
            emit(MapDirectionsResponse(status: "error", message: "category and origin required"))
            return
        }
        geocode(origin) { originItem in
            guard let originLoc = originItem?.location else {
                emit(MapDirectionsResponse(status: "unknown_place"))
                return
            }
            let request = MKLocalSearch.Request()
            request.naturalLanguageQuery = category
            request.region = MKCoordinateRegion(
                center: originLoc.coordinate,
                latitudinalMeters: 8000,
                longitudinalMeters: 8000
            )
            MKLocalSearch(request: request).start { response, error in
                guard let item = response?.mapItems.first, error == nil else {
                    emit(MapDirectionsResponse(status: "unknown_place"))
                    return
                }
                let name = item.name ?? category
                let meters = item.placemark.location?.distance(from: originLoc) ?? 0
                let miles = meters / 1609.34
                emit(
                    MapDirectionsResponse(
                        status: "ok",
                        distanceMiles: miles,
                        name: name,
                        summary: String(format: "%.1f mi away", miles)
                    )
                )
            }
        }
    }

    static func geocode(_ query: String, completion: @escaping (CLPlacemark?) -> Void) {
        CLGeocoder().geocodeAddressString(query) { placemarks, _ in
            if let first = placemarks?.first {
                completion(first)
                return
            }
            // CLGeocoder returns no result for some place names and POIs (e.g. "SFO"); try MapKit search.
            let request = MKLocalSearch.Request()
            request.naturalLanguageQuery = query
            MKLocalSearch(request: request).start { response, _ in
                completion(matchingPlacemark(for: query, in: response?.mapItems ?? []))
            }
        }
    }

    private static func matchingPlacemark(for query: String, in items: [MKMapItem]) -> MKPlacemark? {
        let queryWords = placeWords(query)
        guard !queryWords.isEmpty else { return nil }
        let queryWordSet = Set(queryWords)
        let queryPhrase = " " + queryWords.joined(separator: " ") + " "
        // MapKit may return the airport's full name without its IATA code.
        let airportName = queryWords == ["sfo"] ? placeWords("San Francisco International Airport") : nil
        var matches: [(placemark: MKPlacemark, location: CLLocation)] = []

        for item in items {
            let placemark = item.placemark
            guard let name = item.name, let location = placemark.location else { continue }
            let nameWords = placeWords(name)
            guard !nameWords.isEmpty else { continue }
            if nameWords == queryWords || nameWords == airportName {
                return placemark
            }
            let leftoverWords = queryWordSet.subtracting(nameWords)
            if !leftoverWords.isEmpty {
                let namePhrase = " " + nameWords.joined(separator: " ") + " "
                guard nameWords.count > 1, queryPhrase.contains(namePhrase) else { continue }
                let placemarkFields = [
                    placemark.locality, placemark.subLocality, placemark.administrativeArea,
                    placemark.subAdministrativeArea, placemark.country, placemark.name,
                ]
                let placemarkWords = Set(placemarkFields.compactMap { $0 }.flatMap(placeWords))
                guard leftoverWords.isSubset(of: placemarkWords) else { continue }
            }
            matches.append((placemark, location))
        }

        for (index, match) in matches.enumerated() {
            if matches.prefix(index).contains(where: { match.location.distance(from: $0.location) > 5_000 }) {
                return nil
            }
        }
        return matches.first?.placemark
    }

    private static func placeWords(_ name: String) -> [String] {
        name.lowercased().split { !$0.isLetter && !$0.isNumber }.map(String.init)
    }

    static func transport(mode: String) -> MKDirectionsTransportType {
        switch mode {
        case "walking", "walk": return .walking
        case "transit": return .transit
        default: return .automobile
        }
    }

    static func emit(_ payload: MapDirectionsResponse) {
        let data = (try? JSONEncoder().encode(payload)) ?? Data()
        FileHandle.standardOutput.write(data)
        fflush(stdout)
        finished.signal()
        exit(0)
    }
}
