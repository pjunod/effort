import SwiftUI

@main
struct EffortApp: App {
    @State private var store = ServerStore()
    @State private var browser = ServiceBrowser()

    var body: some Scene {
        WindowGroup {
            ServersView()
                .environment(store)
                .environment(browser)
        }
    }
}
