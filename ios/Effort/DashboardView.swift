import SwiftUI
import WebKit

struct DashboardView: View {
    let server: SavedServer
    @State private var reloadToken = 0
    @State private var loadError: String?

    var body: some View {
        ZStack {
            WebDashboard(url: server.url, reloadToken: reloadToken, loadError: $loadError)
                .ignoresSafeArea(edges: .bottom)
            if let loadError {
                ContentUnavailableView {
                    Label("Can't reach \(server.name)", systemImage: "wifi.exclamationmark")
                } description: {
                    Text(loadError)
                } actions: {
                    Button("Try again") { self.loadError = nil; reloadToken += 1 }
                        .buttonStyle(.borderedProminent)
                }
                .background(.background)
            }
        }
        .navigationTitle(server.name)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .primaryAction) {
                Button { loadError = nil; reloadToken += 1 } label: { Label("Reload", systemImage: "arrow.clockwise") }
            }
        }
    }
}

/// The dashboard itself, in a web view whose cookies persist (the pairing token is an HttpOnly cookie).
struct WebDashboard: UIViewRepresentable {
    let url: URL
    let reloadToken: Int
    @Binding var loadError: String?

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeUIView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .default()
        let view = WKWebView(frame: .zero, configuration: configuration)
        view.navigationDelegate = context.coordinator
        view.uiDelegate = context.coordinator
        view.allowsBackForwardNavigationGestures = true
        view.isInspectable = true
        let refresh = UIRefreshControl()
        refresh.addTarget(context.coordinator, action: #selector(Coordinator.pulled(_:)), for: .valueChanged)
        view.scrollView.refreshControl = refresh
        view.load(URLRequest(url: url))
        context.coordinator.lastToken = reloadToken
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        context.coordinator.parent = self
        if context.coordinator.lastToken != reloadToken {
            context.coordinator.lastToken = reloadToken
            if view.url == nil { view.load(URLRequest(url: url)) } else { view.reload() }
        }
    }

    @MainActor
    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate {
        var parent: WebDashboard
        var lastToken = 0
        init(_ parent: WebDashboard) { self.parent = parent }

        @objc func pulled(_ control: UIRefreshControl) {
            (control.superview?.superview as? WKWebView)?.reload()
            control.endRefreshing()
        }

        /// Stay on the dashboard's own origin; hand everything else (claude://, codex://, PR links) to iOS.
        func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
            guard let target = action.request.url else { return .cancel }
            let sameOrigin = target.scheme == parent.url.scheme && target.host() == parent.url.host() && target.port == parent.url.port
            if sameOrigin || target.scheme == "about" { return .allow }
            await UIApplication.shared.open(target)
            return .cancel
        }

        /// target="_blank" links.
        func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                     for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
            if let target = action.request.url { UIApplication.shared.open(target) }
            return nil
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { parent.loadError = nil }

        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            let code = (error as NSError).code
            if code == NSURLErrorCancelled { return }
            parent.loadError = error.localizedDescription
        }

        // The dashboard uses window.confirm for board moves and device revocation.
        func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                     initiatedByFrame frame: WKFrameInfo) async -> Bool {
            await withCheckedContinuation { continuation in
                let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
                alert.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in continuation.resume(returning: false) })
                alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in continuation.resume(returning: true) })
                webView.window?.rootViewController?.topMost.present(alert, animated: true)
            }
        }

        func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                     initiatedByFrame frame: WKFrameInfo) async {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
                alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in continuation.resume() })
                webView.window?.rootViewController?.topMost.present(alert, animated: true)
            }
        }
    }
}

private extension UIViewController {
    var topMost: UIViewController { presentedViewController?.topMost ?? self }
}
