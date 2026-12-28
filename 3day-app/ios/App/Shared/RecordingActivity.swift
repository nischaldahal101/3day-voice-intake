import ActivityKit
import AppIntents
import Foundation

// iOS chunk C2: shared by the App target and the VoiceConsultLive widget extension.
//
// The Live Activity's content comes only from ActivityKit content state written by the app
// (LiveActivityController), and the buttons are LiveActivityIntents whose perform() runs in the
// APP process. Nothing is shared through files, so no App Group is needed.

@available(iOS 16.1, *)
struct RecordingActivityAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        /// recording | paused | interrupted | saving
        var phase: String
        /// Wall time minus the RECORDED seconds at the last update: while recording, a timer counting
        /// up from here shows the true recorded time (pauses / calls are not counted).
        var timerStart: Date
        /// Recorded seconds at the last update (shown frozen when not recording).
        var elapsedSec: Double
    }

    var recordingId: String
    var customerName: String
}

/// Set by the app at launch (AppDelegate). The intents call it; it is nil in the widget extension,
/// where perform() never runs (LiveActivityIntent runs in the app's process).
enum RecorderControl {
    /// "pause" | "resume" | "stop"; returns when the engine has handled it (stop: after saving).
    static var handler: ((String) async -> Void)?
}

@available(iOS 17.0, *)
struct PauseRecordingIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "Pause recording"
    static var isDiscoverable: Bool = false
    init() {}
    func perform() async throws -> some IntentResult {
        await RecorderControl.handler?("pause")
        return .result()
    }
}

@available(iOS 17.0, *)
struct ResumeRecordingIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "Resume recording"
    static var isDiscoverable: Bool = false
    init() {}
    func perform() async throws -> some IntentResult {
        await RecorderControl.handler?("resume")
        return .result()
    }
}

@available(iOS 17.0, *)
struct StopRecordingIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "Stop recording"
    static var isDiscoverable: Bool = false
    init() {}
    func perform() async throws -> some IntentResult {
        await RecorderControl.handler?("stop")
        return .result()
    }
}
