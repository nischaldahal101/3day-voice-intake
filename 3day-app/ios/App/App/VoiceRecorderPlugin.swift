import Capacitor
import Foundation
import SwiftUI

// iOS chunk C: the "VoiceRecorder" Capacitor plugin, local to the App target. Registered by
// AppViewController.capacitorDidLoad (CapacitorView.swift). The ONLY JS caller is
// 3day-app/src/lib/nativeRecorder.js. Methods:
//   start({customer}) -> {id}          stop() -> {id, durationSec, size}       pause()   resume()
//   status() -> {state idle|recording|paused|interrupted|stopping, id, elapsedSec, customer?, autoStoppedId?}
//   pending() -> {recordings: [{id, created_at, customer, durationSec, size, state, lostSegments}]}
//   upload({id, url, contentType}) -> {status}   (+ "uploadProgress" events {id, fraction})
//   markSubmitted({id, jobId})   discard({id})   (DEBUG only: debugInterrupt({failResumes, end}))
// Every rejection carries a fixed code (RecorderError.code).
@objc(VoiceRecorderPlugin)
public class VoiceRecorderPlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "VoiceRecorderPlugin"
    public let jsName = "VoiceRecorder"
    public let pluginMethods: [CAPPluginMethod] = {
        var methods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "markSubmitted", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "start", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "stop", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "resume", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "pause", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "status", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "pending", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "upload", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "discard", returnType: CAPPluginReturnPromise),
        ]
        #if DEBUG
        methods.append(CAPPluginMethod(name: "debugInterrupt", returnType: CAPPluginReturnPromise))
        methods.append(CAPPluginMethod(name: "debugLive", returnType: CAPPluginReturnPromise))
        methods.append(CAPPluginMethod(name: "debugStall", returnType: CAPPluginReturnPromise))
        methods.append(CAPPluginMethod(name: "debugSkewLive", returnType: CAPPluginReturnPromise))
        methods.append(CAPPluginMethod(name: "debugRenderCard", returnType: CAPPluginReturnPromise))
        #endif
        return methods
    }()

    private var engine: RecordingEngine { RecordingEngine.shared }

    private func fail(_ call: CAPPluginCall, _ error: RecorderError) {
        call.reject(error.message, error.code, nil, error.data)
    }

    @objc func start(_ call: CAPPluginCall) {
        let customer = call.getObject("customer").map { $0 as [String: Any] }
        let debugSegment = call.getDouble("debugSegmentSeconds")   // DEBUG builds only (see engine)
        DispatchQueue.main.async {
            self.engine.start(customer: customer, debugSegmentSeconds: debugSegment) { result in
                switch result {
                case .success(let id): call.resolve(["id": id])
                case .failure(let error): self.fail(call, error)
                }
            }
        }
    }

    @objc func stop(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            self.engine.stop { result in
                switch result {
                case .success(let meta):
                    call.resolve(["id": meta.id, "durationSec": meta.durationSec ?? 0, "size": meta.size ?? 0])
                case .failure(let error): self.fail(call, error)
                }
            }
        }
    }

    @objc func resume(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            do {
                try self.engine.resume()
                call.resolve(self.engine.status())
            } catch let error as RecorderError {
                self.fail(call, error)
            } catch {
                self.fail(call, .resumeFailed)
            }
        }
    }

    /// C2: user pause (status "paused"; never auto-resumed). Resume with resume().
    @objc func pause(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            do {
                try self.engine.pause()
                call.resolve(self.engine.status())
            } catch let error as RecorderError {
                self.fail(call, error)
            } catch {
                self.fail(call, .notRecording)
            }
        }
    }

    @objc func status(_ call: CAPPluginCall) {
        DispatchQueue.main.async { call.resolve(self.engine.status()) }
    }

    @objc func pending(_ call: CAPPluginCall) {
        RecordingStore.queue.async {
            var out: [[String: Any]] = []
            // liveId is re-read per item (thread-safe): a start() racing this call is never touched.
            for id in RecordingStore.allIds() where id != RecordingStore.liveId {
                guard var meta = RecordingStore.load(id) else { continue }
                if meta.state == "submitted" {
                    // F-185: its job exists; finish the discard that didn't happen. Never listed.
                    try? RecordingStore.discard(id)
                    continue
                }
                if meta.state == "recording" {
                    // Found "recording" with no live engine: the app died. Stitch what exists.
                    switch RecordingStore.finalizeSync(id, reason: "recovered") {
                    case .success(let fixed): meta = fixed
                    case .failure(.active): continue
                    case .failure: break     // listed as is; the next pending()/upload retries
                    }
                }
                out.append(RecordingStore.summary(meta))
            }
            out.sort { ($0["created_at"] as? String ?? "") > ($1["created_at"] as? String ?? "") }
            // C2: an activity left by a killed app (or any non-live one) never stays on screen.
            DispatchQueue.main.async { LiveActivityController.endStale(keep: RecordingStore.liveId) }
            call.resolve(["recordings": out])
        }
    }

    @objc func upload(_ call: CAPPluginCall) {
        guard let id = call.getString("id"), RecordingStore.isValidId(id),
              let urlString = call.getString("url"), let url = URL(string: urlString),
              let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http",
              let contentType = call.getString("contentType"), !contentType.isEmpty else {
            fail(call, .badArgs); return
        }
        DispatchQueue.main.async {
            if self.engine.activeId == id { self.fail(call, .active); return }
            RecordingStore.queue.async {
                switch RecordingStore.finalizeSync(id, reason: "recovered") {
                case .failure(let error):
                    self.fail(call, error)
                case .success(let meta):
                    if meta.state == "submitted" { self.fail(call, .submitted); return }
                    guard let final = meta.finalFile, (meta.size ?? 0) > 0 else { self.fail(call, .empty); return }
                    let file = RecordingStore.folder(id).appendingPathComponent(final)
                    BackgroundUploader.shared.upload(id: id, file: file, to: url, contentType: contentType,
                        progress: { [weak self] fraction in
                            self?.notifyListeners("uploadProgress", data: ["id": id, "fraction": fraction])
                        },
                        completion: { result in
                            switch result {
                            case .success(let status): call.resolve(["status": status])
                            case .failure(let error): self.fail(call, error)
                            }
                        })
                }
            }
        }
    }

    /// F-185: called by JS right after the job was created, before discard().
    @objc func markSubmitted(_ call: CAPPluginCall) {
        guard let id = call.getString("id"), RecordingStore.isValidId(id) else { fail(call, .badArgs); return }
        let jobId = call.getString("jobId") ?? ""
        RecordingStore.queue.async {
            switch RecordingStore.markSubmittedSync(id, jobId: jobId) {
            case .success: call.resolve()
            case .failure(let error): self.fail(call, error)
            }
        }
    }

    #if DEBUG
    /// Simulator test hook: runs a Live Activity button's action through the SAME path the
    /// LiveActivityIntents use (RecorderControl.handler, set in AppDelegate).
    @objc func debugLive(_ call: CAPPluginCall) {
        let action = call.getString("action") ?? ""
        Task {
            await RecorderControl.handler?(action)
            call.resolve(await MainActor.run { self.engine.status() })
        }
    }

    /// Simulator evidence (C2b): renders the SAME RecordingCard view the widget uses into PNGs
    /// (recording / paused / interrupted × light / dark) under tmp/cards; resolves with the paths.
    @objc func debugRenderCard(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            guard #available(iOS 16.1, *) else { call.resolve(["paths": []]); return }
            let dir = FileManager.default.temporaryDirectory.appendingPathComponent("cards", isDirectory: true)
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            var paths: [String] = []
            for phase in ["recording", "paused", "interrupted"] {
                for dark in [false, true] {
                    let state = RecordingActivityAttributes.ContentState(
                        phase: phase, timerStart: Date().addingTimeInterval(-1925), elapsedSec: 1925)
                    let view = RecordingCard(state: state, customerName: "Jane Rodriguez")
                        .frame(width: 360)
                        .background(dark ? Color(white: 0.13) : Color(white: 0.96))
                        .environment(\.colorScheme, dark ? .dark : .light)
                    let renderer = ImageRenderer(content: view)
                    renderer.scale = 3
                    if let image = renderer.uiImage, let png = image.pngData() {
                        let url = dir.appendingPathComponent("card-\(phase)-\(dark ? "dark" : "light").png")
                        try? png.write(to: url)
                        paths.append(url.path)
                    }
                }
            }
            call.resolve(["paths": paths])
        }
    }

    @objc func debugStall(_ call: CAPPluginCall) {
        let n = call.getInt("segments") ?? 1
        DispatchQueue.main.async { self.engine.debugStall(segments: n); call.resolve() }
    }

    @objc func debugSkewLive(_ call: CAPPluginCall) {
        let seconds = call.getDouble("seconds") ?? 12
        DispatchQueue.main.async { self.engine.debugSkewLive(seconds: seconds); call.resolve() }
    }

    @objc func debugInterrupt(_ call: CAPPluginCall) {
        let fails = call.getInt("failResumes") ?? 0
        let end = call.getBool("end") ?? true
        DispatchQueue.main.async {
            self.engine.debugInterrupt(failResumes: fails, end: end)
            call.resolve()
        }
    }
    #endif

    @objc func discard(_ call: CAPPluginCall) {
        guard let id = call.getString("id"), RecordingStore.isValidId(id) else { fail(call, .badArgs); return }
        DispatchQueue.main.async {
            if self.engine.activeId == id { self.fail(call, .active); return }
            BackgroundUploader.shared.cancel(id: id) {
                RecordingStore.queue.async {
                    do {
                        try RecordingStore.discard(id)
                        DispatchQueue.main.async { LiveActivityController.endStale(keep: RecordingStore.liveId) }
                        call.resolve()
                    } catch let error as RecorderError {
                        self.fail(call, error)
                    } catch {
                        self.fail(call, .notFound)
                    }
                }
            }
        }
    }
}
