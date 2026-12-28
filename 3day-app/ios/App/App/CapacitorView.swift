import SwiftUI
import Capacitor

public struct CapacitorView: UIViewControllerRepresentable {
    public func makeUIViewController(context: Context) -> CAPBridgeViewController {
        AppViewController()
    }

    public func updateUIViewController(_ vc: CAPBridgeViewController, context: Context) {}
}

// iOS chunk C: registers the app's own (local) plugins on the bridge. capacitorDidLoad runs in
// loadView, after the bridge exists and before the WebView loads the page, so the plugin's JS
// header is injected into every page load (window.Capacitor.PluginHeaders "VoiceRecorder").
class AppViewController: CAPBridgeViewController {
    override open func capacitorDidLoad() {
        bridge?.registerPluginInstance(VoiceRecorderPlugin())
    }
}
