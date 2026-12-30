import Foundation
import Network
import Observation

/// A dashboard found on the local network over Bonjour (`_effort._tcp`).
struct DiscoveredServer: Identifiable, Hashable {
    var id: String { name }
    var name: String
    var url: URL?
}

@MainActor
@Observable
final class ServiceBrowser {
    private(set) var found: [DiscoveredServer] = []
    private(set) var state: String = "Searching…"
    private var browser: NWBrowser?
    private var resolvers: [String: NWConnection] = [:]

    func start() {
        guard browser == nil else { return }
        let browser = NWBrowser(for: .bonjourWithTXTRecord(type: "_effort._tcp", domain: "local."), using: .tcp)
        browser.stateUpdateHandler = { [weak self] state in
            Task { @MainActor in
                switch state {
                case .ready: self?.state = "Searching…"
                case .failed(let error), .waiting(let error):
                    self?.state = "Local network unavailable (\(error.localizedDescription)). Allow Local Network for Effort in Settings, or add the address by hand."
                default: break
                }
            }
        }
        browser.browseResultsChangedHandler = { [weak self] results, _ in
            Task { @MainActor in self?.update(results) }
        }
        browser.start(queue: .main)
        self.browser = browser
    }

    func stop() {
        browser?.cancel()
        browser = nil
        resolvers.values.forEach { $0.cancel() }
        resolvers = [:]
    }

    private func update(_ results: Set<NWBrowser.Result>) {
        var next: [DiscoveredServer] = []
        for result in results {
            guard case let .service(name, _, _, _) = result.endpoint else { continue }
            // Prefer the stable Bonjour host name the server publishes; it survives DHCP changes and
            // avoids link-local addresses (169.254.x) from cable interfaces that a phone can't reach.
            if case let .bonjour(txt) = result.metadata, let host = txt["host"], let port = txt["port"],
               let url = URL(string: "http://\(host):\(port)/") {
                next.append(DiscoveredServer(name: name, url: url))
                continue
            }
            let existing = found.first { $0.name == name }
            next.append(DiscoveredServer(name: name, url: existing?.url))
            if existing?.url == nil { resolve(name: name, endpoint: result.endpoint) }
        }
        found = next.sorted { $0.name < $1.name }
    }

    /// Connects briefly to learn the service's IPv4 address and port, then builds http://ip:port/.
    private func resolve(name: String, endpoint: NWEndpoint) {
        guard resolvers[name] == nil else { return }
        let parameters = NWParameters.tcp
        if let ip = parameters.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options { ip.version = .v4 }
        let connection = NWConnection(to: endpoint, using: parameters)
        resolvers[name] = connection
        connection.stateUpdateHandler = { [weak self] state in
            Task { @MainActor in
                guard let self else { return }
                switch state {
                case .ready:
                    if case let .hostPort(host, port) = connection.currentPath?.remoteEndpoint,
                       let url = Self.url(host: host, port: port),
                       let index = self.found.firstIndex(where: { $0.name == name }) {
                        self.found[index].url = url
                    }
                    connection.cancel()
                    self.resolvers[name] = nil
                case .failed, .cancelled:
                    self.resolvers[name] = nil
                default: break
                }
            }
        }
        connection.start(queue: .main)
    }

    private static func url(host: NWEndpoint.Host, port: NWEndpoint.Port) -> URL? {
        let address: String
        switch host {
        case .ipv4(let v4): address = "\(v4)".components(separatedBy: "%").first ?? "\(v4)"
        case .name(let name, _): address = name
        case .ipv6(let v6): address = "[\("\(v6)".components(separatedBy: "%").first ?? "\(v6)")]"
        @unknown default: return nil
        }
        return URL(string: "http://\(address):\(port.rawValue)/")
    }
}
