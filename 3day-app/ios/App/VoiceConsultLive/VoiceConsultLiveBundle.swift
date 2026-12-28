import SwiftUI
import WidgetKit

// iOS chunk C2: the widget extension only hosts the recorder's Live Activity (no home-screen widgets).
@main
struct VoiceConsultLiveBundle: WidgetBundle {
    var body: some Widget {
        RecordingLiveActivity()
    }
}
