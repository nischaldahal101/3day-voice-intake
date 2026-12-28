import AVFoundation
import UIKit
import UserNotifications

// iOS chunk C: the native background recorder (engine + on-disk store).
//
// The plugin (VoiceRecorderPlugin.swift) is the only caller. Everything here runs on the main
// thread except RecordingStore's finalize/pending work, which runs on RecordingStore.queue.
//
// Layout on disk (Application Support/Recordings, excluded from iCloud backup):
//   <id>/meta.json       RecordingMeta (state recording|stopped|uploaded, segments, durations)
//   <id>/customer.json   the customer snapshot JS passed to start() (opaque JSON)
//   <id>/seg-000.aac ... one ADTS AAC file per segment (new segment every 10 min + after every interruption)
//   <id>/recording.m4a   the stitched file, written on stop (or on recovery after a crash)
// Audio is only ever deleted by RecordingStore.discard (the plugin's discard()).

enum RecorderError: Error {
    case micDenied, busy, notRecording, notInterrupted, startFailed, resumeFailed
    case notFound, stitchFailed, empty, active, badArgs, submitted
    case uploadHTTP(Int), uploadNetwork, uploadCancelled

    var code: String {
        switch self {
        case .micDenied: return "MIC_DENIED"
        case .busy: return "BUSY"
        case .notRecording: return "NOT_RECORDING"
        case .notInterrupted: return "NOT_INTERRUPTED"
        case .startFailed: return "START_FAILED"
        case .resumeFailed: return "RESUME_FAILED"
        case .notFound: return "NOT_FOUND"
        case .stitchFailed: return "STITCH_FAILED"
        case .empty: return "EMPTY"
        case .active: return "ACTIVE"
        case .badArgs: return "BAD_ARGS"
        case .submitted: return "SUBMITTED"
        case .uploadHTTP: return "UPLOAD_HTTP"
        case .uploadNetwork: return "UPLOAD_NETWORK"
        case .uploadCancelled: return "UPLOAD_CANCELLED"
        }
    }

    var message: String {
        switch self {
        case .micDenied: return "Microphone access is off for VoiceConsult."
        case .busy: return "A recording is already in progress."
        case .notRecording: return "Nothing is being recorded."
        case .notInterrupted: return "The recording is not paused."
        case .startFailed: return "The recording couldn't start."
        case .resumeFailed: return "The recording couldn't resume yet."
        case .notFound: return "That recording is not on this phone."
        case .stitchFailed: return "The recording couldn't be saved as one file."
        case .empty: return "That recording has no audio."
        case .active: return "That recording is still in progress."
        case .badArgs: return "Missing or invalid arguments."
        case .submitted: return "This recording was already sent."
        case .uploadHTTP(let status): return "The upload was refused (HTTP \(status))."
        case .uploadNetwork: return "The upload couldn't reach the server."
        case .uploadCancelled: return "The upload was cancelled."
        }
    }

    var data: [String: Any]? {
        if case .uploadHTTP(let status) = self { return ["status": status] }
        return nil
    }
}

struct RecordingMeta: Codable {
    struct Segment: Codable {
        var file: String
        var durationSec: Double?   // nil = still being written (or the app died while it was)
    }
    var id: String
    var createdAt: String
    var state: String             // recording | stopped | uploaded | submitted
    var segments: [Segment]
    var interruptions: Int
    var durationSec: Double?      // of recording.m4a, set when stitched
    var size: Int64?
    var finalFile: String?
    var stopReason: String?       // user | auto_4h | recovered
    var lostSegments: Int?        // segments that were unreadable when stitched (app killed mid-segment)
    var uploadedAt: String?
    var submittedJobId: String?   // F-185: set right after the job was created, before discard
}

enum RecordingStore {
    static let queue = DispatchQueue(label: "app.voiceconsult.recordings")
    static let finalName = "recording.m4a"

    // The recording the engine is writing right now (thread-safe). Set in create(), cleared by
    // the engine after its own stop/stitch. Nobody else may stitch it (see finalizeSync).
    private static let liveLock = NSLock()
    private static var _liveId: String?
    static var liveId: String? {
        get { liveLock.lock(); defer { liveLock.unlock() }; return _liveId }
        set { liveLock.lock(); _liveId = newValue; liveLock.unlock() }
    }

    // F-192: created + excluded from iCloud backup once per launch (static let = lazy, thread-safe).
    static let root: URL = {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        var dir = base.appendingPathComponent("Recordings", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? dir.setResourceValues(values)
        return dir
    }()

    static func folder(_ id: String) -> URL { root.appendingPathComponent(id, isDirectory: true) }

    // Ids are generated here; anything else (e.g. "../x") is refused before touching the disk.
    static func isValidId(_ id: String) -> Bool {
        id.range(of: "^rec-[0-9a-f-]{36}$", options: .regularExpression) != nil
    }

    static func iso(_ date: Date = Date()) -> String {
        ISO8601DateFormatter().string(from: date)
    }

    private static let encoder: JSONEncoder = {
        let e = JSONEncoder()
        e.keyEncodingStrategy = .convertToSnakeCase
        return e
    }()
    private static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }()

    static func create(customer: [String: Any]?) throws -> RecordingMeta {
        let id = "rec-" + UUID().uuidString.lowercased()
        liveId = id     // before the folder exists, so pending() can never "recover" it
        try FileManager.default.createDirectory(at: folder(id), withIntermediateDirectories: true)
        if let customer = customer, JSONSerialization.isValidJSONObject(customer) {
            let data = try JSONSerialization.data(withJSONObject: customer)
            try data.write(to: folder(id).appendingPathComponent("customer.json"), options: .atomic)
        }
        let meta = RecordingMeta(id: id, createdAt: iso(), state: "recording", segments: [], interruptions: 0,
                                 durationSec: nil, size: nil, finalFile: nil, stopReason: nil,
                                 lostSegments: nil, uploadedAt: nil, submittedJobId: nil)
        try save(meta)
        return meta
    }

    static func load(_ id: String) -> RecordingMeta? {
        guard isValidId(id),
              let data = try? Data(contentsOf: folder(id).appendingPathComponent("meta.json")) else { return nil }
        return try? decoder.decode(RecordingMeta.self, from: data)
    }

    static func save(_ meta: RecordingMeta) throws {
        let data = try encoder.encode(meta)
        try data.write(to: folder(meta.id).appendingPathComponent("meta.json"), options: .atomic)
    }

    static func customer(_ id: String) -> Any? {
        guard let data = try? Data(contentsOf: folder(id).appendingPathComponent("customer.json")) else { return nil }
        return try? JSONSerialization.jsonObject(with: data)
    }

    static func allIds() -> [String] {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: root.path)) ?? []
        return names.filter(isValidId)
    }

    static func discard(_ id: String) throws {
        guard isValidId(id) else { throw RecorderError.badArgs }
        let dir = folder(id)
        guard FileManager.default.fileExists(atPath: dir.path) else { throw RecorderError.notFound }
        try FileManager.default.removeItem(at: dir)
    }

    static func markUploaded(_ id: String) {
        queue.async {
            guard var meta = load(id) else { return }
            if meta.state == "stopped" { meta.state = "uploaded" }
            meta.uploadedAt = iso()
            try? save(meta)
        }
    }

    /// F-185: the job for this recording exists. It is never offered as unsent again; pending()
    /// deletes it (discard normally does that right away). MUST run on `queue`.
    static func markSubmittedSync(_ id: String, jobId: String) -> Result<Void, RecorderError> {
        if id == liveId { return .failure(.active) }
        guard var meta = load(id) else { return .failure(.notFound) }
        meta.state = "submitted"
        meta.submittedJobId = jobId
        do { try save(meta) } catch { return .failure(.notFound) }
        return .success(())
    }

    /// JS-facing summary of a recording on disk.
    static func summary(_ meta: RecordingMeta) -> [String: Any] {
        [
            "id": meta.id,
            "created_at": meta.createdAt,
            "customer": customer(meta.id) ?? NSNull(),
            "durationSec": meta.durationSec ?? 0,
            "size": meta.size ?? 0,
            "state": meta.state,
            "lostSegments": meta.lostSegments ?? 0,
        ]
    }

    /// Stitch the segments into recording.m4a (idempotent: an already stitched recording is
    /// returned as is). MUST run on `queue`. Segments are ADTS AAC (.aac): every frame carries its
    /// own header, so the segment that was being written when the app was killed is still read
    /// up to its last complete frame. The complete frames of every segment are concatenated into
    /// one ADTS stream and remuxed WITHOUT re-encoding (passthrough) into recording.m4a.
    /// Segments with no complete frame count in lostSegments. The segments are kept.
    /// Only the engine (byEngine: true) may stitch the live recording; anyone else gets .active.
    static func finalizeSync(_ id: String, reason: String, byEngine: Bool = false) -> Result<RecordingMeta, RecorderError> {
        if !byEngine && id == liveId { return .failure(.active) }
        guard var meta = load(id) else { return .failure(.notFound) }
        let dir = folder(id)
        let fm = FileManager.default
        if meta.state != "recording", let final = meta.finalFile,
           fm.fileExists(atPath: dir.appendingPathComponent(final).path) {
            return .success(meta)
        }
        let joinedURL = dir.appendingPathComponent("recording.tmp.aac")
        let tmpURL = dir.appendingPathComponent("recording.tmp.m4a")
        let finalURL = dir.appendingPathComponent(finalName)
        try? fm.removeItem(at: joinedURL)
        try? fm.removeItem(at: tmpURL)
        guard fm.createFile(atPath: joinedURL.path, contents: nil),
              let out = try? FileHandle(forWritingTo: joinedURL) else { return .failure(.stitchFailed) }
        var lost = 0
        var frames = 0
        for index in meta.segments.indices {
            let url = dir.appendingPathComponent(meta.segments[index].file)
            guard let data = try? Data(contentsOf: url, options: .mappedIfSafe) else {
                lost += 1; meta.segments[index].durationSec = 0; continue
            }
            let walk = adtsWalk(data)
            if walk.frames == 0 { lost += 1; meta.segments[index].durationSec = 0; continue }
            out.write(data.prefix(walk.bytes))
            frames += walk.frames
            meta.segments[index].durationSec = Double(walk.frames) * 1024 / walk.sampleRate
        }
        try? out.close()
        meta.lostSegments = lost
        defer { try? fm.removeItem(at: joinedURL) }   // a derived copy; the segments stay

        if frames == 0 {
            // Nothing readable: keep the folder (only discard deletes), report 0 s / 0 bytes.
            meta.state = "stopped"
            meta.finalFile = nil
            meta.durationSec = 0
            meta.size = 0
            meta.stopReason = meta.stopReason ?? reason
            try? save(meta)
            return .success(meta)
        }
        guard remux(joinedURL, to: tmpURL) else { return .failure(.stitchFailed) }
        do {
            if fm.fileExists(atPath: finalURL.path) {
                _ = try fm.replaceItemAt(finalURL, withItemAt: tmpURL)
            } else {
                try fm.moveItem(at: tmpURL, to: finalURL)
            }
        } catch {
            return .failure(.stitchFailed)
        }
        let attrs = try? fm.attributesOfItem(atPath: finalURL.path)
        meta.durationSec = AVURLAsset(url: finalURL).duration.seconds
        meta.size = (attrs?[.size] as? NSNumber)?.int64Value ?? 0
        meta.finalFile = finalName
        meta.state = "stopped"
        meta.stopReason = meta.stopReason ?? reason
        do { try save(meta) } catch { return .failure(.stitchFailed) }
        return .success(meta)
    }

    /// Walks ADTS frames from the start: bytes of complete frames, AAC frames (1024 samples
    /// each) and the sample rate. Stops at the first incomplete or invalid frame.
    static func adtsWalk(_ data: Data) -> (bytes: Int, frames: Int, sampleRate: Double) {
        let rates: [Double] = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
        var offset = 0
        var frames = 0
        var rate: Double = 44_100
        data.withUnsafeBytes { (b: UnsafeRawBufferPointer) in
            while offset + 7 <= b.count {
                // syncword 0xFFF + layer 00
                guard b[offset] == 0xFF, b[offset + 1] & 0xF6 == 0xF0 else { break }
                let length = (Int(b[offset + 3] & 0x03) << 11) | (Int(b[offset + 4]) << 3) | (Int(b[offset + 5]) >> 5)
                guard length > 7, offset + length <= b.count else { break }
                let rateIndex = Int((b[offset + 2] >> 2) & 0x0F)
                if rateIndex < rates.count { rate = rates[rateIndex] }
                frames += Int(b[offset + 6] & 0x03) + 1
                offset += length
            }
        }
        return (offset, frames, rate)
    }

    // ADTS -> .m4a, passthrough (no re-encode: the file stays ~64 kbps). AppleM4A only as a
    // fallback (re-encodes, bigger file). Blocks the caller (queue).
    private static func remux(_ source: URL, to url: URL) -> Bool {
        let asset = AVURLAsset(url: source)
        for preset in [AVAssetExportPresetPassthrough, AVAssetExportPresetAppleM4A] {
            try? FileManager.default.removeItem(at: url)
            guard let session = AVAssetExportSession(asset: asset, presetName: preset),
                  session.supportedFileTypes.contains(.m4a) else { continue }
            session.outputURL = url
            session.outputFileType = .m4a
            let done = DispatchSemaphore(value: 0)
            session.exportAsynchronously { done.signal() }
            done.wait()
            if session.status == .completed { return true }
            NSLog("VoiceRecorder: export with %@ failed: %@", preset, String(describing: session.error))
        }
        return false
    }
}

/// The live recorder. One recording at a time. Main thread only.
final class RecordingEngine: NSObject, AVAudioRecorderDelegate {
    static let shared = RecordingEngine()

    /// paused = by the user (in the app or from the Live Activity); never auto-resumed.
    enum State: String { case idle, recording, paused, interrupted, stopping }

    static let segmentSeconds: TimeInterval = 600       // a new segment every 10 min
    static let maxSeconds: TimeInterval = 4 * 3600      // auto-stop at 4 h

    // C2: every state change updates (or ends) the Live Activity.
    private(set) var state: State = .idle { didSet { syncLive() } }
    private var liveName = ""
    private var lastLiveSync = Date.distantPast
    // C2b drift re-sync: the start date the Live Activity's timer counts from (now − recorded
    // seconds at the last sync). While recording, tick() re-syncs when wall time since this anchor
    // and the engine's recorded time drift apart by more than `driftTolerance`.
    private var liveAnchor: Date?
    static let driftTolerance: TimeInterval = 1.5
    // C2b stall watchdog: recorder.currentTime must keep advancing while recording.
    static let stallSeconds: TimeInterval = 4
    static let maxStallRestarts = 3
    private var lastRecorderTime: TimeInterval = 0
    private var lastAdvanceAt = Date()
    private var stallRestarts = 0
    private(set) var activeId: String?
    private var meta: RecordingMeta?
    private var recorder: AVAudioRecorder?
    private var closedSeconds: TimeInterval = 0
    private var ticker: Timer?
    private var lastAutoStopped: String?
    private var segmentLength: TimeInterval = RecordingEngine.segmentSeconds

    // F-190: automatic resume after an interruption. While interrupted, resume is retried every
    // `resumeRetrySeconds` from tick() once the interruption has ended (or `endWaitSeconds` after it
    // began, in case iOS never sends "ended"), and whenever the app becomes active. The first failed
    // automatic resume posts ONE local notification per interruption.
    static let resumeRetrySeconds: TimeInterval = 5
    static let endWaitSeconds: TimeInterval = 30
    static let pausedNotificationId = "voiceconsult.recording-paused"
    private var awaitingEnd = false
    private var interruptedAt = Date.distantPast
    private var lastResumeTry = Date.distantPast
    private var pauseNotified = false
    private var askedNotifications = false
    #if DEBUG
    var debugFailResumes = 0          // simulator test hook: the next N resume() calls fail
    var debugStallSegments = 0        // simulator test hook: the next N segments look stalled to the watchdog
    #endif

    private override init() {
        super.init()
        let nc = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        nc.addObserver(self, selector: #selector(onInterruption(_:)),
                       name: AVAudioSession.interruptionNotification, object: session)
        nc.addObserver(self, selector: #selector(onRouteChange(_:)),
                       name: AVAudioSession.routeChangeNotification, object: session)
        nc.addObserver(self, selector: #selector(onMediaServicesReset(_:)),
                       name: AVAudioSession.mediaServicesWereResetNotification, object: session)
        nc.addObserver(self, selector: #selector(onWillTerminate(_:)),
                       name: UIApplication.willTerminateNotification, object: nil)
        // App back in front: SwiftUI scene apps don't reliably post the app-level notification,
        // so the scene ones are observed too (autoResume is a no-op unless interrupted).
        for name in [UIApplication.didBecomeActiveNotification, UIApplication.willEnterForegroundNotification,
                     UIScene.didActivateNotification, UIScene.willEnterForegroundNotification] {
            nc.addObserver(self, selector: #selector(onDidBecomeActive(_:)), name: name, object: nil)
        }
    }

    var elapsed: TimeInterval { closedSeconds + (recorder?.currentTime ?? 0) }

    func status() -> [String: Any] {
        var out: [String: Any] = ["state": state.rawValue, "elapsedSec": activeId == nil ? 0 : elapsed]
        out["id"] = activeId ?? NSNull()
        if let id = activeId { out["customer"] = RecordingStore.customer(id) ?? NSNull() }
        if let auto = lastAutoStopped { out["autoStoppedId"] = auto }
        return out
    }

    // MARK: start / stop / resume

    /// `debugSegmentSeconds` only has an effect in DEBUG builds (simulator test of segment
    /// rotation + stitching without waiting 10 minutes); Release always uses 10 min.
    func start(customer: [String: Any]?, debugSegmentSeconds: Double? = nil,
               completion: @escaping (Result<String, RecorderError>) -> Void) {
        guard state == .idle else { completion(.failure(.busy)); return }
        segmentLength = Self.segmentSeconds
        #if DEBUG
        if let s = debugSegmentSeconds, s >= 5 { segmentLength = s }
        #endif
        Self.requestMic { granted in
            guard granted else { completion(.failure(.micDenied)); return }
            guard self.state == .idle else { completion(.failure(.busy)); return }
            do {
                let meta = try RecordingStore.create(customer: customer)
                self.meta = meta
                self.activeId = meta.id
                self.closedSeconds = 0
                self.lastAutoStopped = nil
                self.liveName = Self.displayName(customer)
                try self.startSegment()
                self.state = .recording
                self.startTicker()
                self.askNotificationPermissionOnce()
                completion(.success(meta.id))
            } catch {
                // Keep the (empty) folder: it shows up in pending() and only discard deletes it.
                RecordingStore.liveId = nil
                self.reset()
                completion(.failure(.startFailed))
            }
        }
    }

    /// User pause (C2): closes the segment like an interruption, but the state is .paused and no
    /// automatic resume ever runs for it. Only from .recording.
    func pause() throws {
        guard state == .recording else { throw RecorderError.notRecording }
        closeSegment()
        awaitingEnd = false
        state = .paused
    }

    /// Starts a new segment after an interruption or a user pause. Only from .interrupted / .paused
    /// (main thread), so retries can never double-start the recorder; a failed start leaves no
    /// segment behind (startSegment).
    func resume() throws {
        guard state == .interrupted || state == .paused else { throw RecorderError.notInterrupted }
        #if DEBUG
        if debugFailResumes > 0 { debugFailResumes -= 1; throw RecorderError.resumeFailed }
        #endif
        do {
            try startSegment()
            state = .recording
            clearPause()
        } catch {
            throw RecorderError.resumeFailed
        }
    }

    private func enterInterrupted(awaitingEnd: Bool) {
        state = .interrupted
        self.awaitingEnd = awaitingEnd
        interruptedAt = Date()
        lastResumeTry = Date()
    }

    /// One automatic resume attempt (ended notification, tick retry, app became active).
    private func autoResume() {
        guard state == .interrupted else { return }
        lastResumeTry = Date()
        do {
            try resume()
            NSLog("VoiceRecorder: auto-resume ok")
        } catch {
            NSLog("VoiceRecorder: auto-resume failed")
            if !pauseNotified {
                pauseNotified = true
                // C2: the Live Activity already says "Paused (call)" + Resume; the notification is the
                // fallback when Live Activities are off / unavailable.
                if LiveActivityController.isShowing {
                    NSLog("VoiceRecorder: paused shown on the live activity (no notification)")
                } else {
                    postPausedNotification()
                }
            }
        }
    }

    private func clearPause() {
        awaitingEnd = false
        if pauseNotified {
            pauseNotified = false
            UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: [Self.pausedNotificationId])
            UNUserNotificationCenter.current().removePendingNotificationRequests(withIdentifiers: [Self.pausedNotificationId])
        }
    }

    // Best effort: asked once at the first recording start; denied / undetermined = no notification.
    private func askNotificationPermissionOnce() {
        guard !askedNotifications else { return }
        askedNotifications = true
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    private func postPausedNotification() {
        let center = UNUserNotificationCenter.current()
        center.getNotificationSettings { settings in
            guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else {
                NSLog("VoiceRecorder: paused notification skipped (not allowed)")
                return
            }
            let content = UNMutableNotificationContent()
            content.body = "Recording paused. Open VoiceConsult to keep recording."
            content.sound = .default
            let request = UNNotificationRequest(identifier: Self.pausedNotificationId, content: content, trigger: nil)
            center.add(request) { error in
                NSLog("VoiceRecorder: paused notification posted (error: %@)", String(describing: error))
            }
        }
    }

    func stop(reason: String = "user", completion: @escaping (Result<RecordingMeta, RecorderError>) -> Void) {
        guard let id = activeId, state == .recording || state == .interrupted || state == .paused else {
            completion(.failure(state == .stopping ? .busy : .notRecording)); return
        }
        closeSegment()
        state = .stopping
        ticker?.invalidate(); ticker = nil
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        var task: UIBackgroundTaskIdentifier = .invalid
        task = UIApplication.shared.beginBackgroundTask(withName: "VoiceRecorder.stitch") {
            UIApplication.shared.endBackgroundTask(task); task = .invalid
        }
        RecordingStore.queue.async {
            let result = RecordingStore.finalizeSync(id, reason: reason, byEngine: true)
            DispatchQueue.main.async {
                self.reset()
                if task != .invalid { UIApplication.shared.endBackgroundTask(task) }
                completion(result)
            }
        }
    }

    /// Pause / Resume / Stop from the Live Activity (LiveActivityIntent.perform, app process) and the
    /// DEBUG hook. A stop from outside the app is reported as status().autoStoppedId, so the app's
    /// screen lands on "Recording ready" (or the Unsent list) when it comes back.
    func control(_ action: String, done: @escaping () -> Void) {
        switch action {
        case "pause": try? pause(); done()
        case "resume": try? resume(); done()
        case "stop":
            let id = activeId
            stop(reason: "live_activity") { [weak self] result in
                // F-198: only a stop that actually ran here counts as "stopped outside the app".
                if case .success = result, let id = id { self?.lastAutoStopped = id }
                done()
            }
        default: done()
        }
    }

    private func syncLive() {
        let phase: String?
        switch state {
        case .recording: phase = "recording"
        case .paused: phase = "paused"
        case .interrupted: phase = "interrupted"
        case .stopping: phase = "saving"
        case .idle: phase = nil
        }
        lastLiveSync = Date()
        liveAnchor = (state == .recording && activeId != nil) ? Date().addingTimeInterval(-elapsed) : nil
        LiveActivityController.sync(recordingId: activeId, customerName: liveName,
                                    phase: activeId == nil ? nil : phase, elapsedSec: elapsed)
    }

    static func displayName(_ customer: [String: Any]?) -> String {
        if let name = customer?["display_name"] as? String, !name.trimmingCharacters(in: .whitespaces).isEmpty {
            return name
        }
        let first = customer?["first_name"] as? String ?? ""
        let last = customer?["last_name"] as? String ?? ""
        let both = "\(first) \(last)".trimmingCharacters(in: .whitespaces)
        return both.isEmpty ? "Consultation" : both
    }

    private func reset() {
        if RecordingStore.liveId == activeId { RecordingStore.liveId = nil }
        clearPause()
        recorder = nil
        meta = nil
        activeId = nil
        closedSeconds = 0
        state = .idle
        ticker?.invalidate(); ticker = nil
    }

    // MARK: segments

    // .record (not .playAndRecord): we never play audio while recording, .record silences other
    // apps' playback so it isn't mixed into the room recording, and it is non-mixable, so a phone
    // call / Siri reaches us as a normal interruption. No .allowBluetooth: the input stays the
    // phone's own mic (AirPods connecting or disconnecting never moves the recording).
    private func startSegment() throws {
        guard var meta = meta else { throw RecorderError.notRecording }
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.record, mode: .default, options: [])
        try session.setActive(true)
        preferBuiltInMic()
        let name = String(format: "seg-%03d.aac", meta.segments.count)   // ADTS (see finalizeSync)
        let url = RecordingStore.folder(meta.id).appendingPathComponent(name)
        let settings: [String: Any] = [
            AVFormatIDKey: Int(kAudioFormatMPEG4AAC),
            AVSampleRateKey: 44_100,
            AVNumberOfChannelsKey: 1,
            AVEncoderBitRateKey: 64_000,
            AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue,
        ]
        let rec = try AVAudioRecorder(url: url, settings: settings)
        rec.delegate = self
        // Listed before recording starts, so a crash mid-segment still knows the file.
        meta.segments.append(.init(file: name, durationSec: nil))
        try RecordingStore.save(meta)
        self.meta = meta
        lastRecorderTime = 0
        lastAdvanceAt = Date()
        guard rec.record() else {
            // F-190: a failed (re)start leaves no empty segment behind.
            rec.deleteRecording()
            meta.segments.removeLast()
            try? RecordingStore.save(meta)
            self.meta = meta
            throw RecorderError.startFailed
        }
        recorder = rec
    }

    private func closeSegment() {
        guard let rec = recorder else { return }
        var duration = rec.currentTime
        let url = rec.url
        rec.stop()                         // flushes the last frames: the segment is complete
        recorder = nil
        // F-204: decide "empty" from the FILE, never from currentTime (a recorder the system already
        // stopped can report 0 while its file holds minutes of audio).
        let bytes = ((try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? NSNumber)?.intValue ?? 0
        let hasAudio = bytes >= 1024       // ~0.13 s at 64 kbps; an ADTS file with no frames is ~0 bytes
        if hasAudio && duration < 0.1 {
            // F-205: currentTime was lost; estimate from the size at the encoder bit rate
            // (only for the timer; the stitch re-reads the real frames).
            duration = Double(bytes) / (64_000.0 / 8.0)
        }
        closedSeconds += hasAudio ? duration : 0
        if var m = meta, !m.segments.isEmpty {
            if !hasAudio {
                // C2b: nothing was captured (e.g. a stalled restart): drop the empty file + entry.
                rec.deleteRecording()
                m.segments.removeLast()
            } else {
                m.segments[m.segments.count - 1].durationSec = duration
            }
            meta = m
            try? RecordingStore.save(m)
        }
    }

    private func preferBuiltInMic() {
        let session = AVAudioSession.sharedInstance()
        if let mic = session.availableInputs?.first(where: { $0.portType == .builtInMic }) {
            try? session.setPreferredInput(mic)
        }
    }

    private func startTicker() {
        ticker?.invalidate()
        let t = Timer(timeInterval: 1, repeats: true) { [weak self] _ in self?.tick() }
        RunLoop.main.add(t, forMode: .common)
        ticker = t
    }

    private func tick() {
        guard state == .recording || state == .interrupted || state == .paused else { return }
        // Keep the Live Activity's stale date ahead while we are alive (F-194).
        if Date().timeIntervalSince(lastLiveSync) >= LiveActivityController.refreshSeconds { syncLive() }
        if elapsed >= Self.maxSeconds {
            let id = activeId
            stop(reason: "auto_4h") { [weak self] result in if case .success = result { self?.lastAutoStopped = id } }
            return
        }
        if state == .interrupted {
            let now = Date()
            let ended = !awaitingEnd || now.timeIntervalSince(interruptedAt) >= Self.endWaitSeconds
            if ended && now.timeIntervalSince(lastResumeTry) >= Self.resumeRetrySeconds { autoResume() }
            return
        }
        guard let rec = recorder else { return }
        if checkStall(rec) { return }
        if rec.currentTime >= segmentLength {
            closeSegment()
            do { try startSegment() } catch { enterInterrupted(awaitingEnd: false) }
            return
        }
        // C2b: keep the Live Activity's timer equal to the recorded time (re-sync only on drift).
        if let anchor = liveAnchor, abs(Date().timeIntervalSince(anchor) - elapsed) > Self.driftTolerance {
            NSLog("VoiceRecorder: live activity re-synced (drift %.1f s)", Date().timeIntervalSince(anchor) - elapsed)
            syncLive()
        }
    }

    /// C2b stall watchdog (tick, main thread, state == .recording only, so it never runs during a
    /// pause, an interruption or a stop). recorder.currentTime must advance; after `stallSeconds`
    /// without progress (incl. a recorder that stopped recording), close the segment and start a new
    /// one, at most `maxStallRestarts` times in a row; then go to "interrupted" so the user sees it
    /// (Live Activity "Paused (call)", F-190 retries / notification) instead of a pretend timer.
    /// The 4 s grace lets a real interruption's notification arrive first. Returns true if it acted.
    private func checkStall(_ rec: AVAudioRecorder) -> Bool {
        var now = rec.currentTime
        #if DEBUG
        if debugStallSegments > 0 { now = lastRecorderTime }   // pretend this segment captures nothing
        #endif
        if now > lastRecorderTime + 0.05 {
            lastRecorderTime = now
            lastAdvanceAt = Date()
            if now > 2 { stallRestarts = 0 }                    // healthy again
            return false
        }
        guard Date().timeIntervalSince(lastAdvanceAt) >= Self.stallSeconds else { return false }
        #if DEBUG
        if debugStallSegments > 0 { debugStallSegments -= 1 }
        #endif
        closeSegment()
        if stallRestarts < Self.maxStallRestarts {
            stallRestarts += 1
            NSLog("VoiceRecorder: recorder stalled; restarting segment (%d/%d)", stallRestarts, Self.maxStallRestarts)
            do { try startSegment() } catch { enterInterrupted(awaitingEnd: false) }
        } else {
            NSLog("VoiceRecorder: recorder still stalled after %d restarts; paused", Self.maxStallRestarts)
            stallRestarts = 0
            enterInterrupted(awaitingEnd: false)
        }
        return true
    }

    // MARK: system events

    @objc private func onInterruption(_ note: Notification) {
        guard let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
        let optionsRaw = note.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
        DispatchQueue.main.async {
            switch type {
            case .began:
                guard self.state == .recording else { return }
                self.closeSegment()
                if var m = self.meta { m.interruptions += 1; self.meta = m; try? RecordingStore.save(m) }
                self.enterInterrupted(awaitingEnd: true)
            case .ended:
                guard self.state == .interrupted else { return }
                // F-190: resume whether or not iOS set .shouldResume (a consult recorder must keep
                // going); a failure is retried by tick() every 5 s and on didBecomeActive.
                _ = optionsRaw
                self.awaitingEnd = false
                self.autoResume()
            @unknown default:
                break
            }
        }
    }

    @objc private func onRouteChange(_ note: Notification) {
        DispatchQueue.main.async {
            guard self.state == .recording else { return }
            self.preferBuiltInMic()
            if let rec = self.recorder, !rec.isRecording {
                // The route change stopped the recorder: close what we have and carry on.
                self.closeSegment()
                do { try self.startSegment() } catch { self.enterInterrupted(awaitingEnd: false) }
            }
        }
    }

    @objc private func onMediaServicesReset(_ note: Notification) {
        DispatchQueue.main.async {
            guard self.state == .recording || self.state == .interrupted else { return }
            // Every audio object is invalid now: drop the recorder without touching it. Its
            // segment keeps durationSec nil and is probed (or counted lost) when stitched.
            if let rec = self.recorder {
                self.closedSeconds += rec.currentTime
                self.recorder = nil
            }
            self.enterInterrupted(awaitingEnd: false)
            self.autoResume()
        }
    }

    @objc private func onDidBecomeActive(_ note: Notification) {
        // The user opened the app: resume without waiting for a tap (F-190).
        DispatchQueue.main.async {
            guard self.state == .interrupted else { return }
            NSLog("VoiceRecorder: app in front (%@)", note.name.rawValue)
            // Several of these arrive together; one attempt per second is enough.
            if Date().timeIntervalSince(self.lastResumeTry) >= 1 { self.autoResume() }
        }
    }

    #if DEBUG
    /// Simulator test hook (DEBUG builds only): post a real interruption began (and, after 1 s,
    /// ended) through NotificationCenter, so the same handlers run; the next `failResumes` resumes fail.
    /// Simulator test hook (DEBUG): pretend the next `segments` segments capture nothing.
    func debugStall(segments: Int) { debugStallSegments = max(0, segments) }

    /// Simulator test hook (DEBUG): push the Live Activity's timer `seconds` ahead of the recorded
    /// time (as if the card had drifted); tick()'s drift check must pull it back.
    func debugSkewLive(seconds: Double) {
        guard state == .recording else { return }
        let skewed = elapsed + seconds
        LiveActivityController.sync(recordingId: activeId, customerName: liveName, phase: "recording", elapsedSec: skewed)
        liveAnchor = Date().addingTimeInterval(-skewed)
    }

    func debugInterrupt(failResumes: Int, end: Bool) {
        debugFailResumes = max(0, failResumes)
        let session = AVAudioSession.sharedInstance()
        NotificationCenter.default.post(name: AVAudioSession.interruptionNotification, object: session,
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue])
        guard end else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
            NotificationCenter.default.post(name: AVAudioSession.interruptionNotification, object: session,
                userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.ended.rawValue,
                           AVAudioSessionInterruptionOptionKey: UInt(0)])
        }
    }
    #endif

    @objc private func onWillTerminate(_ note: Notification) {
        // Finalize the open segment so a terminated app loses nothing; meta stays "recording"
        // and the next pending() stitches it.
        if Thread.isMainThread { closeSegment() } else { DispatchQueue.main.sync { closeSegment() } }
    }

    func audioRecorderEncodeErrorDidOccur(_ recorder: AVAudioRecorder, error: Error?) {
        NSLog("VoiceRecorder: encode error %@", String(describing: error))
    }

    // MARK: permission

    private static func requestMic(_ done: @escaping (Bool) -> Void) {
        let finish: (Bool) -> Void = { granted in DispatchQueue.main.async { done(granted) } }
        if #available(iOS 17.0, *) {
            switch AVAudioApplication.shared.recordPermission {
            case .granted: finish(true)
            case .denied: finish(false)
            default: AVAudioApplication.requestRecordPermission(completionHandler: finish)
            }
        } else {
            let session = AVAudioSession.sharedInstance()
            switch session.recordPermission {
            case .granted: finish(true)
            case .denied: finish(false)
            default: session.requestRecordPermission(finish)
            }
        }
    }
}
