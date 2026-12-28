import ActivityKit
import SwiftUI
import WidgetKit

// iOS chunk C2: lock screen + Dynamic Island UI for a running recording. Content = the state the app
// writes (RecordingActivityAttributes.ContentState); the timer runs on its own (Text(timerInterval:)),
// so no pushes are needed. Buttons (iOS 17+) are LiveActivityIntents handled by the app's engine.

private let accent = Color(red: 0.31, green: 0.27, blue: 0.90)   // #4F46E5 (the app's primary)

private func label(_ phase: String) -> String {
    switch phase {
    case "recording": return "Recording"
    case "paused": return "Paused"
    case "interrupted": return "Paused (call)"
    default: return "Saving…"
    }
}

private func clock(_ seconds: Double) -> String {
    let s = max(0, Int(seconds))
    let h = s / 3600, m = (s % 3600) / 60, ss = s % 60
    return h > 0 ? String(format: "%d:%02d:%02d", h, m, ss) : String(format: "%d:%02d", m, ss)
}

/// iOS 16.2+: true once the app stopped refreshing the activity (e.g. it was killed).
private func isStale(_ context: ActivityViewContext<RecordingActivityAttributes>) -> Bool {
    if #available(iOS 16.2, *) { return context.isStale }
    return false
}

private struct TimerText: View {
    let state: RecordingActivityAttributes.ContentState
    var stale = false
    var body: some View {
        if state.phase == "recording" && !stale {
            Text(timerInterval: state.timerStart...Date.distantFuture, countsDown: false)
                .monospacedDigit()
        } else {
            Text(clock(state.elapsedSec)).monospacedDigit()
        }
    }
}

private struct Controls: View {
    let phase: String
    var body: some View {
        if #available(iOS 17.0, *) {
            HStack(spacing: 12) {
                if phase == "recording" {
                    Button(intent: PauseRecordingIntent()) { Label("Pause", systemImage: "pause.fill") }
                        .tint(accent)
                } else if phase == "paused" || phase == "interrupted" {
                    Button(intent: ResumeRecordingIntent()) { Label("Resume", systemImage: "play.fill") }
                        .tint(accent)
                }
                if phase != "saving" {
                    Button(intent: StopRecordingIntent()) { Label("Stop", systemImage: "stop.fill") }
                        .tint(.red)
                }
            }
            .buttonStyle(.borderedProminent)
            .font(.subheadline.weight(.semibold))
        }
    }
}

private struct MicIcon: View {
    let phase: String
    var body: some View {
        Image(systemName: phase == "recording" ? "mic.fill" : "mic.slash.fill")
            .foregroundStyle(phase == "recording" ? .red : .orange)
    }
}

struct RecordingLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: RecordingActivityAttributes.self) { context in
            // Lock screen / banner
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .firstTextBaseline) {
                    MicIcon(phase: context.state.phase)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(isStale(context) ? "Not updating – open VoiceConsult" : label(context.state.phase))
                            .font(.headline)
                        Text(context.attributes.customerName).font(.subheadline).foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    Spacer()
                    TimerText(state: context.state, stale: isStale(context))
                        .font(.title2.weight(.semibold))
                        .frame(maxWidth: 110, alignment: .trailing)
                }
                if !isStale(context) { Controls(phase: context.state.phase) }
            }
            .padding(16)
            .activityBackgroundTint(Color(.systemBackground).opacity(0.9))
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    HStack(spacing: 6) {
                        MicIcon(phase: context.state.phase)
                        Text(label(context.state.phase)).font(.caption.weight(.semibold))
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    TimerText(state: context.state, stale: isStale(context)).font(.title3.weight(.semibold))
                        .frame(maxWidth: 90, alignment: .trailing)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(context.attributes.customerName).font(.subheadline).lineLimit(1)
                        Controls(phase: context.state.phase)
                    }
                }
            } compactLeading: {
                MicIcon(phase: context.state.phase)
            } compactTrailing: {
                TimerText(state: context.state, stale: isStale(context)).frame(maxWidth: 52).font(.caption2.weight(.semibold))
            } minimal: {
                MicIcon(phase: context.state.phase)
            }
            .keylineTint(accent)
        }
    }
}
