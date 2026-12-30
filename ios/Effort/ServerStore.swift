import Foundation
import Observation

/// A dashboard the user has connected to before.
struct SavedServer: Codable, Identifiable, Hashable {
    var id: String { url.absoluteString }
    var name: String
    var url: URL
}

enum ServerCheckError: LocalizedError {
    case badURL, notEffort, unreachable(String)
    var errorDescription: String? {
        switch self {
        case .badURL: "Enter an address like http://192.0.2.20:8769"
        case .notEffort: "That address answered, but it isn't an effort registry dashboard."
        case .unreachable(let reason): "Couldn't reach it: \(reason)"
        }
    }
}

@MainActor
@Observable
final class ServerStore {
    private(set) var servers: [SavedServer] = []
    private let key = "effort.servers"

    init() {
        if let data = UserDefaults.standard.data(forKey: key),
           let saved = try? JSONDecoder().decode([SavedServer].self, from: data) {
            servers = saved
        }
    }

    func save(_ server: SavedServer) {
        servers.removeAll { $0.url == server.url }
        servers.insert(server, at: 0)
        persist()
    }

    func remove(_ server: SavedServer) {
        servers.removeAll { $0.url == server.url }
        persist()
    }

    private func persist() {
        if let data = try? JSONEncoder().encode(servers) { UserDefaults.standard.set(data, forKey: key) }
    }

    /// Normalizes typed input to http://host:port/ (default port 8769).
    static func normalize(_ text: String) -> URL? {
        var raw = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { return nil }
        if !raw.contains("://") { raw = "http://" + raw }
        guard var parts = URLComponents(string: raw), let host = parts.host, !host.isEmpty,
              parts.scheme == "http" || parts.scheme == "https" else { return nil }
        if parts.port == nil { parts.port = 8769 }
        parts.path = "/"
        parts.query = nil
        parts.fragment = nil
        return parts.url
    }

    /// Confirms the address is an effort dashboard by reading /api/session.
    static func check(_ url: URL) async throws {
        var request = URLRequest(url: url.appending(path: "api/session"), timeoutInterval: 6)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let data: Data
        let response: URLResponse
        do { (data, response) = try await URLSession.shared.data(for: request) }
        catch { throw ServerCheckError.unreachable(error.localizedDescription) }
        guard let http = response as? HTTPURLResponse, http.statusCode == 200,
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              json["role"] is String else { throw ServerCheckError.notEffort }
    }
}
