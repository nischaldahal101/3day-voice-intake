import ActivityKit
import AppIntents
import Foundation
import SwiftUI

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

// MARK: - Views shared by the widget and the app (C2b)

let recordingAccent = Color(red: 0.31, green: 0.27, blue: 0.90)   // #4F46E5 (the app's primary)

func recordingLabel(_ phase: String) -> String {
    switch phase {
    case "recording": return "Recording"
    case "paused": return "Paused"
    case "interrupted": return "Paused (call)"
    default: return "Saving…"
    }
}

func recordingClock(_ seconds: Double) -> String {
    let s = max(0, Int(seconds))
    let h = s / 3600, m = (s % 3600) / 60, ss = s % 60
    return h > 0 ? String(format: "%d:%02d:%02d", h, m, ss) : String(format: "%d:%02d", m, ss)
}

@available(iOS 16.1, *)
struct RecordingTimerText: View {
    let state: RecordingActivityAttributes.ContentState
    var stale = false
    var body: some View {
        if state.phase == "recording" && !stale {
            Text(timerInterval: state.timerStart...Date.distantFuture, countsDown: false)
                .monospacedDigit()
        } else {
            Text(recordingClock(state.elapsedSec)).monospacedDigit()
        }
    }
}

/// C2b: round icon buttons like the Clock timer's Live Activity (44 pt circles, SF Symbols),
/// text only as accessibility labels. Pause / Resume on the app's indigo, Stop on red; white glyphs
/// keep contrast on light and dark lock screens.
@available(iOS 16.1, *)
struct RecordingRoundButtonLabel: View {
    let symbol: String
    let fill: Color
    var body: some View {
        Image(systemName: symbol)
            .font(.system(size: 17, weight: .bold))
            .foregroundStyle(.white)
            .frame(width: 44, height: 44)
            .background(Circle().fill(fill))
            .contentShape(Circle())
    }
}

@available(iOS 16.1, *)
struct RecordingControls: View {
    let phase: String
    var body: some View {
        if #available(iOS 17.0, *) {
            HStack(spacing: 12) {
                if phase == "recording" {
                    Button(intent: PauseRecordingIntent()) { RecordingRoundButtonLabel(symbol: "pause.fill", fill: recordingAccent) }
                        .buttonStyle(.plain)
                        .accessibilityLabel("Pause recording")
                } else if phase == "paused" || phase == "interrupted" {
                    Button(intent: ResumeRecordingIntent()) { RecordingRoundButtonLabel(symbol: "play.fill", fill: recordingAccent) }
                        .buttonStyle(.plain)
                        .accessibilityLabel("Resume recording")
                }
                if phase != "saving" {
                    Button(intent: StopRecordingIntent()) { RecordingRoundButtonLabel(symbol: "stop.fill", fill: .red) }
                        .buttonStyle(.plain)
                        .accessibilityLabel("Stop recording")
                }
            }
        }
    }
}

@available(iOS 16.1, *)
struct RecordingMicIcon: View {
    let phase: String
    var body: some View {
        Image(systemName: phase == "recording" ? "mic.fill" : "mic.slash.fill")
            .foregroundStyle(phase == "recording" ? .red : .orange)
    }
}


/// C2b: the lock-screen card, shared by the widget and the DEBUG renderer in the app (so a
/// simulator screenshot of the card is the real layout). Mic + state, customer and round buttons on
/// the left; the big recorded-time timer on the right.
@available(iOS 16.1, *)
struct RecordingCard: View {
    let state: RecordingActivityAttributes.ContentState
    let customerName: String
    var stale = false
    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 6) {
                    RecordingMicIcon(phase: state.phase)
                    Text(stale ? "Not updating – open VoiceConsult" : recordingLabel(state.phase)).font(.headline)
                }
                Text(customerName).font(.subheadline).foregroundStyle(.secondary).lineLimit(1)
                if !stale { RecordingControls(phase: state.phase) }
            }
            Spacer(minLength: 8)
            RecordingTimerText(state: state, stale: stale)
                .font(.system(size: 40, weight: .semibold, design: .rounded))
                .minimumScaleFactor(0.6)
                .lineLimit(1)
                .frame(maxWidth: 150, alignment: .trailing)
        }
        .padding(16)
    }
}
