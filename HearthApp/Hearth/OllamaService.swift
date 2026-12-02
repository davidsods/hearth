import Foundation

enum OllamaService {
    static func isReachable(timeout: TimeInterval = 3) async -> Bool {
        guard let url = URL(string: "http://127.0.0.1:11434/api/tags") else { return false }
        var request = URLRequest(url: url, timeoutInterval: timeout)
        request.httpMethod = "GET"
        do {
            let (_, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { return false }
            return (200 ..< 300).contains(http.statusCode)
        } catch {
            return false
        }
    }

    static func isModelAvailable(_ modelName: String, timeout: TimeInterval = 5) async -> Bool {
        let needle = modelName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !needle.isEmpty, let url = URL(string: "http://127.0.0.1:11434/api/tags") else { return false }
        var request = URLRequest(url: url, timeoutInterval: timeout)
        request.httpMethod = "GET"
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse, (200 ..< 300).contains(http.statusCode) else {
                return false
            }
            guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let models = json["models"] as? [[String: Any]] else { return false }
            for entry in models {
                guard let name = entry["name"] as? String else { continue }
                let lowered = name.lowercased()
                if lowered == needle || lowered.hasPrefix(needle + ":") || needle.hasPrefix(lowered + ":") {
                    return true
                }
            }
            return false
        } catch {
            return false
        }
    }
}