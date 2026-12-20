// HEA-270: unit tests for the MapKit search fallback matcher in mapkit-directions.swift.
// Built and run by hearth-nb/tests/test_hea270_mapkit_fallback_ambiguity.py (swiftc, no XCTest).
import CoreLocation
import Foundation
import MapKit

@main
struct MapKitFallbackMatchTests {
    static var failures = 0

    static func item(_ name: String, _ lat: Double, _ lon: Double) -> MKMapItem {
        let item = MKMapItem(placemark: MKPlacemark(coordinate: CLLocationCoordinate2D(latitude: lat, longitude: lon)))
        item.name = name
        return item
    }

    static func expect(_ label: String, query: String, items: [MKMapItem], picks expected: String?) {
        let got = MapDirectionsCLI.matchingPlacemark(for: query, in: items)?.name
        if got != expected {
            failures += 1
            print("FAIL \(label): expected \(expected ?? "nil"), got \(got ?? "nil")")
        } else {
            print("PASS \(label)")
        }
    }

    static func main() {
        let parking = item("SFO Airport Parking", 37.6155, -122.3890)
        let airport = item("San Francisco International Airport (SFO)", 37.6213, -122.3790)
        let airportFull = item("San Francisco International Airport", 37.6213, -122.3790)
        let meters = parking.placemark.location!.distance(from: airport.placemark.location!)
        if meters >= 5_000 {
            failures += 1
            print("FAIL fixture: parking and airport should be within 5 km (\(meters) m)")
        }

        // Case 1: parking listed before the airport, both within 5 km -> ambiguous.
        expect("parking-before-airport", query: "SFO", items: [parking, airport], picks: nil)
        expect("airport-before-parking", query: "SFO", items: [airport, parking], picks: nil)
        expect("parking-only", query: "SFO", items: [parking], picks: "SFO Airport Parking")

        // Case 2: exact-name hits with the same name far apart -> ambiguous.
        let springfieldIL = item("Springfield", 39.7817, -89.6501)
        let springfieldMO = item("Springfield", 37.2090, -93.2923)
        let springfieldNear = item("Springfield", 39.7900, -89.6440)
        expect("same-name-far-apart", query: "Springfield", items: [springfieldIL, springfieldMO], picks: nil)
        expect("same-name-far-apart-reversed", query: "Springfield", items: [springfieldMO, springfieldIL], picks: nil)
        expect("same-name-nearby", query: "Springfield", items: [springfieldIL, springfieldNear], picks: "Springfield")
        expect("exact-single", query: "Springfield", items: [springfieldIL], picks: "Springfield")

        // Unambiguous SFO fallbacks keep working.
        expect("sfo-airport-full-name", query: "SFO", items: [airportFull], picks: "San Francisco International Airport")
        expect("sfo-airport-with-code", query: "SFO", items: [airport], picks: "San Francisco International Airport (SFO)")
        expect(
            "sfo-exact-beats-nearby-parking", query: "SFO", items: [parking, airportFull],
            picks: "San Francisco International Airport"
        )
        expect("sfo-duplicate-airport", query: "SFO", items: [airport, airport], picks: "San Francisco International Airport (SFO)")
        let airportAlt = item("SFO - San Francisco International Airport", 37.6213, -122.3790)
        expect("sfo-same-airport-different-labels", query: "SFO", items: [airport, airportAlt], picks: "San Francisco International Airport (SFO)")
        expect(
            "sfo-full-name-and-coded-label", query: "SFO", items: [airportFull, airport],
            picks: "San Francisco International Airport"
        )
        expect("sfo-alt-label-before-parking", query: "SFO", items: [airportAlt, parking], picks: nil)
        let airportIntl = item("San Francisco Intl Airport (SFO)", 37.6213, -122.3790)
        expect("sfo-intl-abbreviation-label", query: "SFO", items: [airport, airportIntl], picks: "San Francisco International Airport (SFO)")
        let airportIntlStraight = item("San Francisco Int'l Airport (SFO)", 37.6213, -122.3790)
        let airportIntlCurly = item("San Francisco Int’l Airport (SFO)", 37.6213, -122.3790)
        expect("sfo-intl-straight-apostrophe-label", query: "SFO", items: [airport, airportIntlStraight], picks: "San Francisco International Airport (SFO)")
        expect("sfo-intl-curly-apostrophe-label", query: "SFO", items: [airport, airportIntlCurly], picks: "San Francisco International Airport (SFO)")
        expect("sfo-apostrophe-label-before-parking", query: "SFO", items: [parking, airportIntlCurly], picks: nil)
        expect("no-results", query: "SFO", items: [], picks: nil)

        if failures > 0 {
            print("\(failures) failure(s)")
            exit(1)
        }
        print("all MapKit fallback matcher tests passed")
    }
}
