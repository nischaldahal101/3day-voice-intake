import ActivityKit
import SwiftUI
import WidgetKit

// iOS chunk C2/C2b: lock screen + Dynamic Island UI for a running recording. The views live in
// Shared/RecordingActivity.swift (also compiled into the app for the DEBUG card renderer). Content =
// the state the app writes; the timer runs on its own (Text(timerInterval:)), so no pushes.

/// iOS 16.2+: true once the app stopped refreshing the activity (e.g. it was killed).
private func isStale(_ context: ActivityViewContext<RecordingActivityAttributes>) -> Bool {
    if #available(iOS 16.2, *) { return context.isStale }
    return false
}

struct RecordingLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: RecordingActivityAttributes.self) { context in
            RecordingCard(state: context.state, customerName: context.attributes.customerName,
                          stale: isStale(context))
                .activityBackgroundTint(Color(.systemBackground).opacity(0.9))
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    HStack(spacing: 6) {
                        RecordingMicIcon(phase: context.state.phase)
                        Text(recordingLabel(context.state.phase)).font(.caption.weight(.semibold))
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    RecordingTimerText(state: context.state, stale: isStale(context))
                        .font(.title3.weight(.semibold))
                        .frame(maxWidth: 90, alignment: .trailing)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    HStack(alignment: .center) {
                        Text(context.attributes.customerName).font(.subheadline).lineLimit(1)
                        Spacer(minLength: 8)
                        if !isStale(context) { RecordingControls(phase: context.state.phase) }
                    }
                }
            } compactLeading: {
                RecordingMicIcon(phase: context.state.phase)
            } compactTrailing: {
                RecordingTimerText(state: context.state, stale: isStale(context))
                    .frame(maxWidth: 52).font(.caption2.weight(.semibold))
            } minimal: {
                RecordingMicIcon(phase: context.state.phase)
            }
            .keylineTint(recordingAccent)
        }
    }
}
