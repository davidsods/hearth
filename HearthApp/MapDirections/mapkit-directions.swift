// mapkit-directions: JSON stdin/stdout helper for hearth-nb travel tools (HEA-93).
import Contacts
import CoreLocation
import Foundation
import MapKit

#if !HEA270_MATCH_TESTS
@main
#endif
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
                guard let originItem else {
                    // HEA-270: an explicit origin that cannot be resolved (including an ambiguous
                    // MapKit fallback match) must not silently fall back to the current location.
                    emit(MapDirectionsResponse(status: "unknown_place"))
                    return
                }
                request.source = MKMapItem(placemark: MKPlacemark(placemark: originItem))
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

    static func matchingPlacemark(for query: String, in items: [MKMapItem]) -> MKPlacemark? {
        let queryWords = placeWords(query)
        guard !queryWords.isEmpty else { return nil }
        let queryWordSet = Set(queryWords)
        let queryPhrase = " " + queryWords.joined(separator: " ") + " "
        // MapKit may return the airport's full name without its IATA code.
        let airportName = queryWords == ["sfo"] ? placeWords("San Francisco International Airport") : nil
        // Exact-name hits (the name is the query, or the SFO airport's full name) outrank looser hits.
        var exact: [(placemark: MKPlacemark, location: CLLocation, nameWords: [String])] = []
        var loose: [(placemark: MKPlacemark, location: CLLocation, nameWords: [String])] = []

        for item in items {
            let placemark = item.placemark
            guard let name = item.name, let location = placemark.location else { continue }
            let nameWords = placeWords(name)
            guard !nameWords.isEmpty else { continue }
            if nameWords == queryWords || nameWords == airportName {
                exact.append((placemark, location, nameWords))
                continue
            }
            let leftoverWords = queryWordSet.subtracting(nameWords)
            if !leftoverWords.isEmpty {
                let namePhrase = " " + nameWords.joined(separator: " ") + " "
                guard queryPhrase.contains(namePhrase) else { continue }
                let street = Set(streetWords(placemark))
                let neighborhood = Set(neighborhoodWords(placemark))
                func isBranchWord(_ word: String) -> Bool {
                    street.contains(normalizeStreetWord(word)) || neighborhood.contains(word)
                }
                let matchesBranch = leftoverWords.allSatisfy(isBranchWord)
                // A one-word business name can be qualified by a real address or
                // neighborhood, but not just by some word in a broader place label.
                guard nameWords.count > 1 || matchesBranch else { continue }
                let placemarkFields = [
                    placemark.locality, placemark.subLocality, placemark.administrativeArea,
                    placemark.subAdministrativeArea, placemark.country, placemark.name,
                ]
                let placemarkWords = Set(placemarkFields.compactMap { $0 }.flatMap(placeWords))
                guard leftoverWords.allSatisfy({ placemarkWords.contains($0) || isBranchWord($0) }) else { continue }
            }
            loose.append((placemark, location, nameWords))
        }

        // HEA-270: never return on the first exact hit; geographically distinct results with the
        // same name (e.g. two "Springfield"s) are ambiguous.
        if !exact.isEmpty {
            return allNearby(exact.map(\.location)) && compatibleBranches(exact.map(\.placemark))
                ? exact.first?.placemark : nil
        }
        guard let first = loose.first else { return nil }
        // HEA-270: loose hits must agree on both location (within 5 km) and name. Otherwise a related
        // but different place ("SFO Airport Parking" vs "San Francisco International Airport (SFO)")
        // could win just by MapKit's ordering. Ambiguous fallback matches return unknown_place.
        guard allNearby(loose.map(\.location)), compatibleBranches(loose.map(\.placemark)) else { return nil }
        // Same place under different labels (e.g. "San Francisco International Airport (SFO)" and
        // "SFO - San Francisco International Airport") differ only by query words; anything else
        // (e.g. "parking") names a different place.
        let firstNameSet = Set(first.nameWords)
        for match in loose.dropFirst() {
            let nameSet = Set(match.nameWords)
            guard nameSet == firstNameSet
                || nameSet.symmetricDifference(firstNameSet).isSubset(of: queryWordSet)
            else { return nil }
        }
        return first.placemark
    }

    // Nearby coordinates alone cannot distinguish branches of the same business.
    // Compare all known pairs so a result missing metadata cannot hide a conflict.
    private static func compatibleBranches(_ placemarks: [MKPlacemark]) -> Bool {
        let identities = placemarks.map { (street: streetWords($0), neighborhood: neighborhoodWords($0)) }
        for (index, current) in identities.enumerated() {
            for prior in identities.prefix(index) {
                let completeAddress = [current.street, prior.street].allSatisfy { words in
                    words.count > 1 && words.contains { $0.contains(where: \.isNumber) }
                }
                if completeAddress {
                    // Address is stronger evidence than a neighborhood label.
                    if current.street != prior.street { return false }
                } else if !current.neighborhood.isEmpty,
                          !prior.neighborhood.isEmpty,
                          current.neighborhood != prior.neighborhood {
                    return false
                }
            }
        }
        return true
    }

    private static func streetWords(_ placemark: MKPlacemark) -> [String] {
        let structured = [placemark.subThoroughfare, placemark.thoroughfare].compactMap { $0 }
        let postalStreet = placemark.postalAddress?.street ?? ""
        let street = structured.count == 2 || postalStreet.isEmpty
            ? structured.joined(separator: " ") : postalStreet
        return placeWords(street).map(normalizeStreetWord)
    }

    private static func neighborhoodWords(_ placemark: MKPlacemark) -> [String] {
        let neighborhood = placeWords(placemark.subLocality ?? "")
        return neighborhood.isEmpty ? placeWords(placemark.postalAddress?.subLocality ?? "") : neighborhood
    }

    private static func normalizeStreetWord(_ word: String) -> String {
        let abbreviations = ["st": "street", "ave": "avenue", "rd": "road",
                             "blvd": "boulevard", "dr": "drive", "ln": "lane"]
        return abbreviations[word] ?? word
    }

    private static func allNearby(_ locations: [CLLocation]) -> Bool {
        for (index, location) in locations.enumerated() {
            if locations.prefix(index).contains(where: { location.distance(from: $0) > 5_000 }) {
                return false
            }
        }
        return true
    }

    // HEA-270: "Intl" and "International" label the same place.
    private static let wordAbbreviations = ["intl": "international"]

    private static func placeWords(_ name: String) -> [String] {
        // HEA-270: drop apostrophes so "Int'l" / "Int’l" stay one word ("intl").
        let stripped = name.lowercased().filter { $0 != "'" && $0 != "’" && $0 != "‘" }
        return stripped.split { !$0.isLetter && !$0.isNumber }.map { wordAbbreviations[String($0)] ?? String($0) }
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
