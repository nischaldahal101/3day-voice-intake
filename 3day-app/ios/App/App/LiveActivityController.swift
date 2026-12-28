import ActivityKit
import Foundation

// iOS chunk C2: the recorder's Live Activity, driven ONLY by RecordingEngine state changes.
// Every update carries a stale date `staleSeconds` ahead; the engine refreshes it every
// `refreshSeconds` while live, so if the app dies (and is not reopened) iOS marks the activity
// stale and the widget stops showing a running "Recording" timer (F-194).
// Best effort: Live Activities off / unavailable (iOS < 16.1) / any ActivityKit error never
// affects recording. Callable from iOS 16.0 (everything is gated inside). Main thread.
enum LiveActivityController {
    static let staleSeconds: TimeInterval = 900
    static let refreshSeconds: TimeInterval = 300

    /// Show / update the activity for the live recording; phase nil = end it.
    /// phase: recording | paused | interrupted | saving.
    static func sync(recordingId: String?, customerName: String, phase: String?, elapsedSec: Double) {
        guard #available(iOS 16.1, *) else { return }
        LiveActivityImpl.shared.sync(recordingId: recordingId, customerName: customerName,
                                     phase: phase, elapsedSec: elapsedSec)
    }

    /// True while a recording activity is on screen (then the F-190 "paused" notification is not needed).
    static var isShowing: Bool {
        guard #available(iOS 16.1, *) else { return false }
        return LiveActivityImpl.shared.isShowing
    }

    /// Ends every recorder activity except the live recording's (app launch after a kill, recovery,
    /// discard). `keep` = the live recording id, if any.
    static func endStale(keep: String?) {
        guard #available(iOS 16.1, *) else { return }
        LiveActivityImpl.shared.endAll(except: keep)
    }
}

@available(iOS 16.1, *)
private final class LiveActivityImpl {
    static let shared = LiveActivityImpl()
    private var current: Activity<RecordingActivityAttributes>?
    // F-197: updates and ends run one after another, in the order they were asked for
    // (each waits for the previous one), so a quick Pause then Resume can't land out of order.
    private var tail: Task<Void, Never>?

    private func enqueue(_ op: @escaping () async -> Void) {
        let previous = tail
        tail = Task {
            await previous?.value
            await op()
        }
    }

    var isShowing: Bool {
        guard let a = current else { return false }
        return a.activityState == .active
    }

    func sync(recordingId: String?, customerName: String, phase: String?, elapsedSec: Double) {
        guard let id = recordingId, let phase = phase else { endCurrent(); return }
        let state = RecordingActivityAttributes.ContentState(
            phase: phase, timerStart: Date().addingTimeInterval(-elapsedSec), elapsedSec: elapsedSec)
        let stale = Date().addingTimeInterval(LiveActivityController.staleSeconds)
        if let a = current, a.attributes.recordingId == id, a.activityState == .active {
            enqueue {
                if #available(iOS 16.2, *) {
                    await a.update(ActivityContent(state: state, staleDate: stale))
                } else {
                    await a.update(using: state)
                }
            }
            return
        }
        endCurrent()
        guard ActivityAuthorizationInfo().areActivitiesEnabled else {
            NSLog("VoiceRecorder: Live Activities are off; recording without one")
            return
        }
        let attributes = RecordingActivityAttributes(recordingId: id, customerName: customerName)
        do {
            if #available(iOS 16.2, *) {
                current = try Activity.request(attributes: attributes,
                                               content: ActivityContent(state: state, staleDate: stale))
            } else {
                current = try Activity.request(attributes: attributes, contentState: state)
            }
            NSLog("VoiceRecorder: live activity started")
        } catch {
            NSLog("VoiceRecorder: live activity not started: %@", String(describing: error))
        }
    }

    private func endCurrent() {
        guard let a = current else { return }
        current = nil
        end(a)
    }

    func endAll(except keep: String?) {
        for a in Activity<RecordingActivityAttributes>.activities where a.attributes.recordingId != keep {
            if a.id == current?.id { current = nil }
            end(a)
        }
    }

    private func end(_ a: Activity<RecordingActivityAttributes>) {
        enqueue {
            if #available(iOS 16.2, *) {
                await a.end(nil, dismissalPolicy: .immediate)
            } else {
                await a.end(using: nil, dismissalPolicy: .immediate)
            }
            NSLog("VoiceRecorder: live activity ended")
        }
    }
}
