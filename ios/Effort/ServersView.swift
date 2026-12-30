import SwiftUI

struct ServersView: View {
    @Environment(ServerStore.self) private var store
    @Environment(ServiceBrowser.self) private var browser
    @State private var path: [SavedServer] = []
    @State private var browserTarget: URL?
    @State private var adding = false
    @State private var connecting: String?
    @State private var error: String?
    @AppStorage("effort.lastServer") private var lastServer = ""
    @State private var didAutoOpen = false

    var body: some View {
        NavigationStack(path: $path) {
            List {
                Section {
                    if browser.found.isEmpty {
                        Label(browser.state, systemImage: "antenna.radiowaves.left.and.right")
                            .foregroundStyle(.secondary)
                            .font(.callout)
                    }
                    ForEach(browser.found) { server in
                        Button { Task { await connect(name: server.name, url: server.url) } } label: {
                            row(title: server.name, subtitle: server.url?.absoluteString ?? "Resolving…", icon: "desktopcomputer",
                                busy: connecting == server.name)
                        }
                        .disabled(server.url == nil || connecting != nil)
                    }
                } header: { Text("On this network") }

                let discoveredURLs = Set(browser.found.compactMap(\.url))
                let saved = store.servers.filter { !discoveredURLs.contains($0.url) }
                if !saved.isEmpty {
                    Section("Saved") {
                        ForEach(saved) { server in
                            Button { Task { await connect(name: server.name, url: server.url) } } label: {
                                row(title: server.name, subtitle: server.url.absoluteString, icon: "clock.arrow.circlepath",
                                    busy: connecting == server.name)
                            }
                            .disabled(connecting != nil)
                        }
                        .onDelete { offsets in offsets.map { saved[$0] }.forEach(store.remove) }
                    }
                }

                Section {
                    Text("On your Mac, open the dashboard at 127.0.0.1, choose Network & access, switch to Local network, then Pair a device to get a code.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
            }
            .navigationTitle("Effort")
            .toolbar {
                ToolbarItem(placement: .primaryAction) {
                    Button { adding = true } label: { Label("Add server", systemImage: "plus") }
                }
            }
            .navigationDestination(for: SavedServer.self) { server in
                DashboardView(server: server).id(server.url)
            }
            .sheet(isPresented: $adding) {
                AddServerView { server in
                    adding = false
                    open(server)
                }
            }
            .alert("Can't connect", isPresented: .init(get: { error != nil }, set: { if !$0 { error = nil } })) {
                Button("OK", role: .cancel) {}
            } message: { Text(error ?? "") }
            .refreshable { browser.stop(); browser.start() }
        }
        .onOpenURL(perform: openRecord)
        .alert("Open effort in browser?", isPresented: .init(get: { browserTarget != nil },
            set: { if !$0 { browserTarget = nil } }), presenting: browserTarget) { target in
            Button("Open browser") { UIApplication.shared.open(target) }
            Button("Cancel", role: .cancel) {}
        } message: { target in Text("\(target.absoluteString) is on a server you have not saved.") }
        .onAppear {
            browser.start()
            if !didAutoOpen, let last = store.servers.first(where: { $0.id == lastServer }) {
                didAutoOpen = true
                path = [last]
            }
        }
    }

    private func openRecord(_ link: URL) {
        guard let parts = URLComponents(url: link, resolvingAgainstBaseURL: false),
              parts.scheme == "effort", parts.host == "record", parts.port == nil,
              parts.user == nil, parts.password == nil, parts.fragment == nil,
              parts.percentEncodedPath.wholeMatch(of: /\/E-[0-9A-F]{10}/) != nil,
              let items = parts.queryItems, items.count == 1, items[0].name == "origin",
              let value = items[0].value, var target = origin(value) else { return }
        didAutoOpen = true
        adding = false
        let id = String(parts.percentEncodedPath.dropFirst())
        let server = store.servers.first { origin($0.url.absoluteString) == target }
        target.path = "/"
        target.fragment = id
        guard let url = target.url else { return }
        if let server {
            lastServer = server.id
            path = [SavedServer(name: server.name, url: url)]
        } else {
            browserTarget = url
        }
    }

    private func origin(_ value: String) -> URLComponents? {
        guard var parts = URLComponents(string: value), let scheme = parts.scheme?.lowercased(),
              ["http", "https"].contains(scheme), let host = parts.host,
              host.wholeMatch(of: /[a-zA-Z0-9._:\[\]-]+/) != nil, parts.percentEncodedHost == host,
              parts.user == nil, parts.password == nil, parts.fragment == nil, parts.query == nil,
              ["", "/"].contains(parts.percentEncodedPath),
              parts.port.map({ (1...65535).contains($0) }) ?? true else { return nil }
        parts.path = ""
        let authority = host + (parts.port.map { ":\($0)" } ?? "")
        guard parts.string == "\(parts.scheme ?? "")://\(authority)" else { return nil }
        parts.scheme = scheme
        parts.host = host.lowercased()
        if parts.port == (scheme == "http" ? 80 : 443) { parts.port = nil }
        return parts
    }

    private func row(title: String, subtitle: String, icon: String, busy: Bool) -> some View {
        HStack(spacing: 12) {
            Image(systemName: icon).foregroundStyle(.tint).frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).foregroundStyle(.primary)
                Text(subtitle).font(.caption.monospaced()).foregroundStyle(.secondary)
            }
            Spacer()
            if busy { ProgressView() } else { Image(systemName: "chevron.right").font(.caption).foregroundStyle(.tertiary) }
        }
    }

    private func connect(name: String, url: URL?) async {
        guard let url else { return }
        connecting = name
        defer { connecting = nil }
        do {
            try await ServerStore.check(url)
            open(SavedServer(name: name, url: url))
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func open(_ server: SavedServer) {
        store.save(server)
        lastServer = server.id
        path = [server]
    }
}

struct AddServerView: View {
    var onAdd: (SavedServer) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var address = ""
    @State private var name = ""
    @State private var checking = false
    @State private var error: String?
    @FocusState private var addressFocused: Bool

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("http://192.0.2.20:8769", text: $address)
                        .focused($addressFocused)
                        .onAppear { addressFocused = true }
                        .onSubmit { Task { await add() } }
                        .submitLabel(.go)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    TextField("Name (optional)", text: $name)
                } footer: {
                    Text("The address of the Mac running the dashboard. Port 8769 is assumed if you leave it out.")
                }
                if let error {
                    Section { Text(error).foregroundStyle(.red) }
                }
            }
            .navigationTitle("Add server")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    if checking { ProgressView() } else {
                        Button("Connect") { Task { await add() } }.disabled(address.isEmpty)
                    }
                }
            }
        }
    }

    private func add() async {
        guard let url = ServerStore.normalize(address) else { error = ServerCheckError.badURL.localizedDescription; return }
        checking = true
        defer { checking = false }
        do {
            try await ServerStore.check(url)
            let label = name.trimmingCharacters(in: .whitespaces)
            onAdd(SavedServer(name: label.isEmpty ? (url.host() ?? url.absoluteString) : label, url: url))
        } catch {
            self.error = error.localizedDescription
        }
    }
}
