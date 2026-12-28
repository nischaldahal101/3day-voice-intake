import Foundation

// iOS chunk C: PUT a finished recording to a presigned URL with a BACKGROUND URLSession, so the
// upload keeps going while the app is suspended. The JS call waits on `completion`; if the app
// was killed meanwhile the waiter is gone and the recording simply stays pending (a successful
// orphan upload only marks the metadata; JS still has to submit the job).
final class BackgroundUploader: NSObject, URLSessionDataDelegate {
    static let shared = BackgroundUploader()
    static let identifier = "app.voiceconsult.ios.upload"

    private struct Waiter {
        let id: String
        let progress: (Double) -> Void
        let completion: (Result<Int, RecorderError>) -> Void
    }

    private let lock = NSLock()
    private var waiters: [Int: Waiter] = [:]
    private var backgroundCompletion: (() -> Void)?

    private lazy var session: URLSession = {
        let config = URLSessionConfiguration.background(withIdentifier: Self.identifier)
        config.sessionSendsLaunchEvents = true
        config.isDiscretionary = false
        config.allowsCellularAccess = true
        // Presigned URLs live 15 min (S4). A task that can't finish within an hour fails and JS
        // retries with a fresh URL, instead of the session retrying an expired URL for days.
        config.timeoutIntervalForResource = 3600
        let queue = OperationQueue()
        queue.maxConcurrentOperationCount = 1
        return URLSession(configuration: config, delegate: self, delegateQueue: queue)
    }()

    /// Called from AppDelegate when iOS relaunches the app for this session's events.
    func reconnect(completionHandler: @escaping () -> Void) {
        lock.lock(); backgroundCompletion = completionHandler; lock.unlock()
        _ = session
    }

    func upload(id: String, file: URL, to url: URL, contentType: String,
                progress: @escaping (Double) -> Void,
                completion: @escaping (Result<Int, RecorderError>) -> Void) {
        cancel(id: id) {
            var request = URLRequest(url: url)
            request.httpMethod = "PUT"
            request.setValue(contentType, forHTTPHeaderField: "Content-Type")
            let task = self.session.uploadTask(with: request, fromFile: file)
            task.taskDescription = id
            self.lock.lock()
            self.waiters[task.taskIdentifier] = Waiter(id: id, progress: progress, completion: completion)
            self.lock.unlock()
            task.resume()
        }
    }

    /// Cancels every running upload of this recording (a newer upload or a discard replaces it).
    func cancel(id: String, then: (() -> Void)? = nil) {
        session.getAllTasks { tasks in
            for task in tasks where task.taskDescription == id { task.cancel() }
            then?()
        }
    }

    // MARK: URLSession delegate (serial delegate queue)

    func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64,
                    totalBytesSent: Int64, totalBytesExpectedToSend: Int64) {
        guard totalBytesExpectedToSend > 0 else { return }
        lock.lock(); let waiter = waiters[task.taskIdentifier]; lock.unlock()
        waiter?.progress(min(1, Double(totalBytesSent) / Double(totalBytesExpectedToSend)))
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        lock.lock(); let waiter = waiters.removeValue(forKey: task.taskIdentifier); lock.unlock()
        let status = (task.response as? HTTPURLResponse)?.statusCode ?? 0
        let result: Result<Int, RecorderError>
        if let error = error as NSError? {
            result = .failure(error.code == NSURLErrorCancelled ? .uploadCancelled : .uploadNetwork)
        } else if (200..<300).contains(status) {
            result = .success(status)
        } else {
            result = .failure(.uploadHTTP(status))
        }
        if case .success = result, let id = waiter?.id ?? task.taskDescription {
            RecordingStore.markUploaded(id)
        }
        waiter?.completion(result)
    }

    func urlSessionDidFinishEvents(forBackgroundURLSession session: URLSession) {
        lock.lock(); let done = backgroundCompletion; backgroundCompletion = nil; lock.unlock()
        DispatchQueue.main.async { done?() }
    }
}
