import Combine
import Foundation
import SwiftUI

/// The only Companion locations StudioOS is permitted to press. Hidden
/// sequence buttons, archive, camera and audio endpoints are deliberately
/// absent from this type. `noCameraArm` is an ARM-only test location.
enum VisiblePage4Control: String, CaseIterable {
    case arm = "4/0/2"
    case record = "4/1/0"
    case stop = "4/1/1"
    case noCameraArm = "4/2/2"

    var title: String {
        switch self {
        case .arm: "ARM"
        case .record: "RECORD"
        case .stop: "STOP"
        case .noCameraArm: "ARM: NO CAMERA"
        }
    }
}

enum StudioControlEngineState: Equatable {
    case checking
    case available
    case unavailable(String)

    var title: String {
        switch self {
        case .checking: "CHECKING CONTROL ENGINE"
        case .available: "CONTROL ENGINE AVAILABLE"
        case .unavailable: "CONTROL ENGINE OFFLINE"
        }
    }

    var tint: Color {
        switch self {
        case .available: .green
        case .checking: .orange
        case .unavailable: .red
        }
    }

    var detail: String {
        switch self {
        case .checking:
            "StudioOS is checking the local Companion service. No control has been sent."
        case .available:
            "Companion answered a read-only local availability check."
        case .unavailable(let reason):
            "Companion did not answer its local check: " + reason + ". RECORD and STOP are disabled."
        }
    }
}

struct StudioControlDispatch: Equatable {
    let control: VisiblePage4Control
    let sentAt: Date
    let releaseConfirmed: Bool
    let detail: String
}

enum LocalServiceState: Equatable {
    case checking
    case available
    case unavailable

    var label: String {
        switch self {
        case .checking: "CHECKING"
        case .available: "AVAILABLE"
        case .unavailable: "OFFLINE"
        }
    }

    var tint: Color {
        switch self {
        case .checking: .orange
        case .available: .green
        case .unavailable: .red
        }
    }
}

/// This is operator-entered evidence from the RØDECaster screen or its
/// supported app. StudioOS never reads, mounts, records to, or otherwise
/// controls the RØDECaster while showing or confirming this status.
struct RodecasterCapacity: Decodable, Equatable {
    let state: String
    let status: String
    let gateOpen: Bool
    let message: String
    let requiredMinutes: Double
    let remainingMinutes: Double?
    let source: String?
    let confirmedAt: String?

    static let unavailable = RodecasterCapacity(
        state: "unavailable",
        status: "unavailable",
        gateOpen: false,
        message: "RØDECaster capacity has not been checked yet.",
        requiredMinutes: 0,
        remainingMinutes: nil,
        source: nil,
        confirmedAt: nil
    )

    var title: String {
        switch state {
        case "confirmed": return "RØDE CONFIRMED"
        case "override": return "AMBER OVERRIDE"
        default: return state.replacingOccurrences(of: "-", with: " ").uppercased()
        }
    }

    var tint: Color {
        switch state {
        case "confirmed": return .green
        case "override", "below-threshold", "attention": return .orange
        default: return .red
        }
    }

    var projectedTime: String {
        guard let remainingMinutes else { return "No projected recording time" }
        return "\(Self.hoursText(fromMinutes: remainingMinutes)) projected remaining"
    }

    var requiredTime: String {
        Self.hoursText(fromMinutes: requiredMinutes) + " required"
    }

    var displayMessage: String {
        guard let remainingMinutes else { return message }
        if gateOpen {
            return "Projected \(Self.hoursText(fromMinutes: remainingMinutes)) remaining from operator baseline."
        }
        return "Projected \(Self.hoursText(fromMinutes: remainingMinutes)) remaining; \(Self.hoursText(fromMinutes: requiredMinutes)) required."
    }

    private static func hoursText(fromMinutes minutes: Double) -> String {
        let hours = minutes / 60
        let value = hours.rounded() == hours ? String(format: "%.0f", hours) : String(format: "%.1f", hours)
        return value + " hours"
    }
}

private struct V4StatusResponse: Decodable {
    let recording: Bool
    let apiReachable: Bool?
    let storageReport: StorageReport
    let noCameraRecord: NoCameraRecordStatus?
    let recordingHealth: RecordingHealthStatus?
    let postRecord: PostRecordProgressStatus?
    let email: V4EmailStatus?
    let studioOrchestrator: StudioOrchestratorStatus?
}

struct StudioOrchestratorStatus: Decodable, Equatable {
    let enabled: Bool
    let state: String
    let phase: String?
    let detail: String?
    let error: String?
    let skipCameras: Bool?
    let rodecasterMidiActive: Bool?

    static let disabled = StudioOrchestratorStatus(
        enabled: false,
        state: "standby",
        phase: "standby",
        detail: nil,
        error: nil,
        skipCameras: false,
        rodecasterMidiActive: false
    )
}

struct V4EmailStatus: Decodable, Equatable {
    let enabled: Bool?
    let provider: String?
}

struct StudioSSDStatus: Equatable {
    let label: String
    let status: String
    let freeBytes: Double?
    let estimatedHours: Double?
    let message: String

    static let unavailable = StudioSSDStatus(
        label: "Internal Studio SSD",
        status: "unavailable",
        freeBytes: nil,
        estimatedHours: nil,
        message: "Storage status unavailable"
    )

    var tint: Color {
        switch status {
        case "ready": return .green
        case "warning", "stale": return .orange
        default: return .red
        }
    }

    var summaryText: String {
        guard let freeBytes else { return message }
        let tb = freeBytes / 1_000_000_000_000.0
        let sizeText = tb >= 1.0
            ? String(format: "%.2f TB free", tb)
            : String(format: "%.0f GB free", freeBytes / 1_000_000_000.0)
        if let hours = estimatedHours {
            return "\(sizeText) · \(String(format: "%.1f", hours)) hrs"
        }
        return sizeText
    }
}

struct PostRecordProgressStatus: Decodable, Equatable {
    let state: String
    let jobId: String?
    let completedFiles: Int?
    let totalFiles: Int?
    let bytesCopied: Double?
    let bytesTotal: Double?
    let currentFile: String?
    let error: String?
    let proxyTiming: ProxyTimingInfo?

    static let idle = PostRecordProgressStatus(
        state: "idle",
        jobId: nil,
        completedFiles: nil,
        totalFiles: nil,
        bytesCopied: nil,
        bytesTotal: nil,
        currentFile: nil,
        error: nil,
        proxyTiming: nil
    )

    var isActive: Bool {
        ["queued", "waiting_for_files", "backing_up", "creating_proxies", "copying_proxies", "copying_audio", "copying_masters", "cancelling"].contains(state)
    }

    var stageLabel: String {
        switch state {
        case "idle": return "Idle"
        case "queued": return "Queued"
        case "waiting_for_files": return "Waiting for files to close"
        case "backing_up": return "Copying local backup"
        case "creating_proxies": return "Creating 1080p proxies (3x parallel)"
        case "copying_proxies": return "Uploading proxies to LucidLink"
        case "copying_audio": return "Uploading 24-bit audio stems"
        case "copying_masters": return "Uploading 4K masters to LucidLink"
        case "cancelling": return "Cancelling safely…"
        case "complete": return "Verified on LucidLink"
        case "attention": return "Needs attention"
        case "failed": return "Failed"
        case "cancelled": return "Cancelled"
        default: return state.replacingOccurrences(of: "_", with: " ").capitalized
        }
    }

    var progressFraction: Double? {
        if let bytesTotal, bytesTotal > 0, let bytesCopied {
            return min(max(bytesCopied / bytesTotal, 0), 1)
        }
        if let totalFiles, totalFiles > 0, let completedFiles {
            return min(max(Double(completedFiles) / Double(totalFiles), 0), 1)
        }
        return nil
    }

    var stageIndex: Int {
        switch state {
        case "queued", "waiting_for_files", "creating_proxies": return 0
        case "copying_proxies": return 1
        case "copying_audio": return 2
        case "backing_up", "copying_masters": return 3
        case "complete": return 4
        default: return -1
        }
    }
}

struct ProxyTimingInfo: Decodable, Equatable {
    let elapsedSeconds: Double?
    let sourceCount: Int?
}

struct RecordingHealthStatus: Decodable, Equatable {
    let ok: Bool
    let state: String
    let alerts: [String]
    let detectedAt: String?
    let backupNote: String?

    static let idle = RecordingHealthStatus(ok: true, state: "idle", alerts: [], detectedAt: nil, backupNote: nil)
}

struct NoCameraRecordStatus: Decodable, Equatable {
    let state: String
    let action: String?
    let detail: String?
    let correlationId: String?
    let recorders: [String: NoCameraRecorderStatus]?
    let skippedDevices: [String]?

    init(state: String, action: String?, detail: String?, correlationId: String? = nil, recorders: [String: NoCameraRecorderStatus]? = nil, skippedDevices: [String]? = nil) {
        self.state = state
        self.action = action
        self.detail = detail
        self.correlationId = correlationId
        self.recorders = recorders
        self.skippedDevices = skippedDevices
    }
}

struct NoCameraRecorderStatus: Decodable, Equatable {
    let state: String
    let start: NoCameraActionStatus?
    let stop: NoCameraActionStatus?
}

struct NoCameraActionStatus: Decodable, Equatable {
    let state: String
    let error: String?
}

private struct V4RequestError: Decodable {
    let error: String
}

private struct FX30StatusResponse: Decodable {
    struct RecordState: Decodable {
        let recordActionRunning: Bool

        enum CodingKeys: String, CodingKey {
            case recordActionRunning = "record_action_running"
        }
    }

    struct CameraStatus: Decodable {
        let enabled: Bool
        let warmConnection: Bool
    }

    let state: RecordState
    let cameraStatus: [CameraStatus]
}

private struct StudioControlRequestError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

private struct StorageReport: Decodable {
    let surfaces: [StorageSurface]
}

private struct StorageSurface: Decodable {
    let key: String
    let label: String?
    let state: String?
    let status: String?
    let gateOpen: Bool?
    let message: String?
    let requiredMinutes: Double?
    let remainingMinutes: Double?
    let freeBytes: Double?
    let estimatedHours: Double?
    let source: String?
    let confirmedAt: String?
}

@MainActor
final class StudioControlMonitor: ObservableObject {
    @Published private(set) var engineState: StudioControlEngineState = .checking
    @Published private(set) var lastContact: Date?
    @Published private(set) var dispatch: StudioControlDispatch?
    @Published private(set) var dispatchError: String?
    @Published private(set) var actionInProgress = false
    @Published private(set) var activeControl: VisiblePage4Control?
    @Published private(set) var fx30BridgeState: LocalServiceState = .checking
    @Published private(set) var fx30State: LocalServiceState = .checking
    @Published private(set) var obsState: LocalServiceState = .checking
    @Published private(set) var noCameraTestUntil: Date?
    @Published private(set) var rodecasterCapacity = RodecasterCapacity.unavailable
    @Published private(set) var v4ServiceReachable = false
    @Published private(set) var v4Recording = false
    @Published private(set) var justInReachable = false
    @Published private(set) var ssdStatus = StudioSSDStatus.unavailable
    @Published private(set) var postRecordProgress = PostRecordProgressStatus.idle
    @Published private(set) var emailEnabled = false
    @Published private(set) var recordingHealth = RecordingHealthStatus.idle
    @Published private(set) var orchestrator = StudioOrchestratorStatus.disabled
    @Published private(set) var emergencyActionInProgress = false
    @Published private(set) var noCameraRecord = NoCameraRecordStatus(state: "idle", action: nil, detail: nil)
    @Published private(set) var noCameraRecordInProgress = false
    @Published private(set) var noCameraAcknowledgementInProgress = false
    @Published private(set) var noCameraRecordMessage: String?
    @Published private(set) var noCameraRecordError: String?
    @Published private(set) var capacityConfirmationInProgress = false
    @Published private(set) var capacityConfirmationError: String?

    private let companionBaseURL: URL
    private var pollingTask: Task<Void, Never>?

    init(companionBaseURL: URL = URL(string: "http://127.0.0.1:8000")!) {
        self.companionBaseURL = companionBaseURL
    }

    var canDispatch: Bool {
        if orchestrator.enabled {
            return v4ServiceReachable && !actionInProgress
        }
        if case .available = engineState { return !actionInProgress }
        return false
    }

    private var isOrchestratorBusy: Bool {
        ["arming", "starting", "recording", "stopping", "shutting_down"].contains(orchestrator.state)
    }

    var canRecordWithoutFX30s: Bool {
        v4ServiceReachable
            && !v4Recording
            && !actionInProgress
            && !emergencyActionInProgress
            && !isOrchestratorBusy
            && !postRecordProgress.isActive
            && rodecasterCapacity.gateOpen
            && justInReachable
    }

    var canPowerOffCameras: Bool {
        orchestrator.enabled
            && v4ServiceReachable
            && !v4Recording
            && !actionInProgress
            && !emergencyActionInProgress
            && !isOrchestratorBusy
    }

    func canPress(_ control: VisiblePage4Control, watchdog: WatchdogStatus) -> Bool {
        if control == .stop && orchestrator.state == "recording" && v4ServiceReachable && !actionInProgress {
            return true
        }
        guard canDispatch else { return false }
        // STOP stays available whenever the active control plane is healthy.
        guard control != .stop else { return true }
        // ARM owns service launch. It must remain available when OBS, V4, the
        // FX30 bridge, or a camera is offline; the guarded ARM coordinator
        // opens what it owns and then reports the real readiness failure.
        if control == .arm || control == .noCameraArm {
            return !v4Recording && !isOrchestratorBusy
        }
        // RECORD stays fail-closed on required live readiness gates (OBS is optional).
        guard rodecasterCapacity.gateOpen else { return false }
        return fx30State == .available && !watchdog.isWarning
    }

    func start() {
        guard pollingTask == nil else { return }
        pollingTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(for: .seconds(3))
            }
        }
    }

    func stopPolling() {
        pollingTask?.cancel()
        pollingTask = nil
    }

    /// This request is read-only. Companion does not implement GET on button
    /// locations, so the local root is the availability probe. It never
    /// presses a location. All four local service probes run concurrently.
    func refresh() async {
        async let companionProbe: Void = refreshCompanion()
        async let v4Probe: Void = refreshV4()
        async let fx30Probe: Void = refreshFX30()
        async let obsProbe: Void = refreshOBS()
        _ = await (companionProbe, v4Probe, fx30Probe, obsProbe)
    }

    private func refreshCompanion() async {
        let checkURL = companionBaseURL
        do {
            var request = URLRequest(url: checkURL)
            request.httpMethod = "GET"
            request.cachePolicy = .reloadIgnoringLocalCacheData
            request.timeoutInterval = 2
            let (_, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
                throw URLError(.badServerResponse)
            }
            engineState = .available
            lastContact = Date()
        } catch {
            engineState = .unavailable(error.localizedDescription)
        }
    }

    /// Sends a press to one of the three visible Page 4 locations. This must
    /// never be reused for hidden Companion locations or direct device APIs.
    func press(_ control: VisiblePage4Control, watchdog: WatchdogStatus) async {
        guard canPress(control, watchdog: watchdog) else {
            if control == .stop {
                dispatchError = "Companion is unavailable, so StudioOS did not send STOP. Use the physical/shared Page 4 control if available."
            } else if (control == .arm || control == .noCameraArm) && v4Recording {
                dispatchError = control.title + " is disabled while V4 confirms a recording is active."
            } else if !rodecasterCapacity.gateOpen {
                dispatchError = "RØDECaster capacity is blocking " + control.title + ": " + rodecasterCapacity.message
            } else if control == .record && fx30State != .available {
                dispatchError = "RECORD is disabled because no physical FX30 camera has a verified Sony control connection. Run ARM after connecting the camera."
            } else {
                dispatchError = control.title + " is disabled until Companion, V4, and FX30 cameras are all available."
            }
            return
        }

        actionInProgress = true
        activeControl = control
        dispatchError = nil
        defer {
            actionInProgress = false
            activeControl = nil
        }

        if control == .noCameraArm {
            await armNoCameraProfile()
            return
        }

        // Direct V4 Studio Orchestrator path (Phase 3): bypasses Companion ping-pong
        // whenever orchestrator.enabled is true, or when stopping an orchestrator-started take.
        if orchestrator.enabled || (control == .stop && orchestrator.state == "recording") {
            let endpoint: String
            switch control {
            case .arm: endpoint = "http://127.0.0.1:3060/studio/arm"
            case .record: endpoint = "http://127.0.0.1:3060/studio/record"
            case .stop: endpoint = "http://127.0.0.1:3060/studio/stop"
            case .noCameraArm: endpoint = "http://127.0.0.1:3060/studio/arm"
            }
            await postOrchestrator(urlString: endpoint, body: [:], control: control)
            return
        }

        let locationURL = companionBaseURL
            .appendingPathComponent("api")
            .appendingPathComponent("location")
            .appendingPathComponent(control.rawValue)

        do {
            try await send(method: "POST", to: locationURL.appendingPathComponent("down"), timeout: 5)
        } catch {
            dispatchError = control.title + " was not sent to Companion: " + error.localizedDescription
            await refresh()
            return
        }

        try? await Task.sleep(for: .milliseconds(750))

        do {
            try await send(method: "POST", to: locationURL.appendingPathComponent("up"), timeout: 5)
            dispatch = StudioControlDispatch(
                control: control,
                sentAt: Date(),
                releaseConfirmed: true,
                detail: control == .noCameraArm
                    ? "ARM: NO CAMERA was accepted by Companion. It is an ARM-only test and does not start recording or enable no-camera RECORD. Check its separate receipt for the real readiness result."
                    : control.title + " press and release were accepted by Companion. This is control evidence, not recording or media proof."
            )
            if control == .noCameraArm {
                noCameraTestUntil = Date().addingTimeInterval(15 * 60)
            }
        } catch {
            dispatch = StudioControlDispatch(
                control: control,
                sentAt: Date(),
                releaseConfirmed: false,
                detail: control.title + " press was accepted, but Companion did not confirm release. Check the normal Page 4 state and the recorders."
            )
            dispatchError = dispatch?.detail
        }
        await refresh()
    }

    func recordWithoutFX30s() async {
        guard canRecordWithoutFX30s else {
            dispatchError = "Record Without FX30s requires Just In open and RØDECaster capacity confirmed."
            return
        }
        emergencyActionInProgress = true
        dispatchError = nil
        defer { emergencyActionInProgress = false }
        await postOrchestrator(
            urlString: "http://127.0.0.1:3060/studio/record",
            body: ["skipCameras": true],
            control: .record
        )
    }

    func powerOffCameras() async {
        guard canPowerOffCameras else { return }
        emergencyActionInProgress = true
        dispatchError = nil
        defer { emergencyActionInProgress = false }
        await postOrchestrator(
            urlString: "http://127.0.0.1:3060/studio/cams-off",
            body: [:],
            control: .stop
        )
    }

    private func postOrchestrator(urlString: String, body: [String: Any], control: VisiblePage4Control) async {
        do {
            var request = URLRequest(url: URL(string: urlString)!)
            request.httpMethod = "POST"
            request.timeoutInterval = 30
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
            guard (200...299).contains(http.statusCode) else {
                let message = (try? JSONDecoder().decode(V4RequestError.self, from: data))?.error ?? "V4 studio orchestrator rejected request."
                throw StudioControlRequestError(message)
            }
            dispatch = StudioControlDispatch(
                control: control,
                sentAt: Date(),
                releaseConfirmed: true,
                detail: "Direct V4 orchestrator accepted " + control.title + "."
            )
        } catch {
            dispatchError = control.title + " failed: " + error.localizedDescription
        }
        await refresh()
    }

    func clearNoCameraTestSession() {
        noCameraTestUntil = nil
    }

    func clearNoCameraMessages() {
        noCameraRecordMessage = nil
        noCameraRecordError = nil
    }

    var canStartNoCameraRecord: Bool {
        guard !actionInProgress, !noCameraRecordInProgress, !v4Recording else { return false }
        guard noCameraTestUntil.map({ $0 > Date() }) == true else { return false }
        // The selected profile, not the current availability of the Sony
        // bridge, decides whether cameras are used. Offline Sony cameras are
        // expected here and an online bridge must not change this profile.
        // Recorder availability is reported per target. OBS or Just In being
        // offline must not prevent the other no-camera targets from starting.
        guard rodecasterCapacity.gateOpen, v4ServiceReachable else { return false }
        if case .available = engineState {
            return noCameraRecord.state != "starting"
        }
        return false
    }

    var canStopNoCameraRecord: Bool {
        guard !noCameraRecordInProgress else { return false }
        return v4Recording && noCameraRecord.state != "stopping"
    }

    /// V4 starts the reviewed local coordinator. StudioOS never calls its
    /// hidden Companion route or recorder controls itself.
    func startNoCameraRecord() async {
        guard canStartNoCameraRecord else {
            noCameraRecordError = "RECORD: NO CAMERA needs a fresh successful ARM: NO CAMERA check, V4/Companion availability, and confirmed RØDECaster capacity. Offline recorders are reported per device; Sony cameras are intentionally skipped."
            return
        }
        await requestNoCameraCoordinator(path: "/v4/record/no-camera/start", success: "No-camera profile dispatched. Review the V4 per-recorder state below; a button acknowledgement is not recorder proof.")
    }

    func stopNoCameraRecord() async {
        guard canStopNoCameraRecord else {
            noCameraRecordError = "STOP: NO CAMERA is only available while V4 confirms the no-camera test is recording."
            return
        }
        await requestNoCameraCoordinator(path: "/v4/record/no-camera/stop", success: "No-camera STOP dispatched only to recorders started by this profile. Wait for V4 finalisation.")
    }

    func acknowledgeNoCameraAttention() async {
        guard noCameraRecord.state == "attention", !v4Recording else {
            noCameraRecordError = "No-camera attention can only be acknowledged after V4 confirms recording has ended."
            return
        }
        noCameraAcknowledgementInProgress = true
        noCameraRecordError = nil
        noCameraRecordMessage = nil
        defer { noCameraAcknowledgementInProgress = false }
        do {
            let url = URL(string: "http://127.0.0.1:3060/v4/record/no-camera/acknowledge")!
            var request = URLRequest(url: url)
            request.httpMethod = "POST"
            request.timeoutInterval = 5
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
            guard (200...299).contains(http.statusCode) else {
                let message = (try? JSONDecoder().decode(V4RequestError.self, from: data))?.error ?? "V4 did not accept this acknowledgement."
                throw StudioControlRequestError(message)
            }
            noCameraRecordMessage = "No-camera attention receipt archived. No recorder controls were sent."
        } catch {
            noCameraRecordError = "No-camera attention was not acknowledged: " + error.localizedDescription
        }
        await refresh()
    }

    private func requestNoCameraCoordinator(path: String, success: String) async {
        noCameraRecordInProgress = true
        noCameraRecordError = nil
        noCameraRecordMessage = nil
        defer { noCameraRecordInProgress = false }
        do {
            let url = URL(string: "http://127.0.0.1:3060" + path)!
            var request = URLRequest(url: url)
            request.httpMethod = "POST"
            request.timeoutInterval = 30
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
            guard (200...299).contains(http.statusCode) else {
                let message = (try? JSONDecoder().decode(V4RequestError.self, from: data))?.error ?? "V4 did not accept this guarded request."
                throw StudioControlRequestError(message)
            }
            noCameraRecordMessage = success
        } catch {
            noCameraRecordError = "No-camera control was not sent: " + error.localizedDescription
        }
        await refresh()
    }

    /// Arms the explicit no-camera profile in V4. Unlike the legacy
    /// Companion ARM button, this does not run the strict Just In/Sony gate.
    private func armNoCameraProfile() async {
        do {
            let url = URL(string: "http://127.0.0.1:3060/v4/record/no-camera/arm")!
            var request = URLRequest(url: url)
            request.httpMethod = "POST"
            request.timeoutInterval = 10
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
            guard (200...299).contains(http.statusCode) else {
                let message = (try? JSONDecoder().decode(V4RequestError.self, from: data))?.error ?? "V4 did not arm the no-camera profile."
                throw StudioControlRequestError(message)
            }
            noCameraTestUntil = Date().addingTimeInterval(15 * 60)
            dispatch = StudioControlDispatch(
                control: .noCameraArm,
                sentAt: Date(),
                releaseConfirmed: true,
                detail: "V4 armed the NO CAMERAS profile. Sony cameras are intentionally skipped; unavailable enabled recorders will be reported individually and will not block independent targets."
            )
        } catch {
            dispatchError = "ARM: NO CAMERA failed: " + error.localizedDescription
        }
        await refresh()
    }

    /// Saves an operator reading from the RØDECaster screen/app in the V4
    /// capacity guardian. It does not issue a RØDECaster, recorder, OBS or
    /// camera command. The operator must press this control deliberately.
    func confirmRodecasterCapacity(remainingHours: String, source: String) async {
        guard !v4Recording else {
            capacityConfirmationError = "Capacity cannot be changed during a recording. Stop and verify the take first."
            return
        }
        guard let hours = Double(remainingHours.trimmingCharacters(in: .whitespacesAndNewlines)), hours >= 0 else {
            capacityConfirmationError = "Enter the remaining recording time as zero or more hours."
            return
        }
        guard !source.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            capacityConfirmationError = "Say where you read the time, for example RØDECaster device screen."
            return
        }

        capacityConfirmationInProgress = true
        capacityConfirmationError = nil
        defer { capacityConfirmationInProgress = false }
        do {
            let url = URL(string: "http://127.0.0.1:3060/v4/capacity/confirm")!
            var request = URLRequest(url: url)
            request.httpMethod = "POST"
            request.timeoutInterval = 5
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: [
                "remainingMinutes": hours * 60,
                "source": source.trimmingCharacters(in: .whitespacesAndNewlines)
            ])
            let (_, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
                throw URLError(.badServerResponse)
            }
            await refreshV4()
        } catch {
            capacityConfirmationError = "StudioOS could not save the RØDECaster capacity check: " + error.localizedDescription
        }
    }

    private func send(method: String, to url: URL, timeout: TimeInterval) async throws {
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = timeout
        let (_, response) = try await URLSession.shared.data(for: request)
        guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
            throw URLError(.badServerResponse)
        }
    }

    /// Reads the V4 storage report only. The report includes the same
    /// RØDECaster capacity gate used by guarded ARM/RECORD.
    private func refreshV4() async {
        do {
            var request = URLRequest(url: URL(string: "http://127.0.0.1:3060/v4/status")!)
            request.httpMethod = "GET"
            request.timeoutInterval = 2
            request.cachePolicy = .reloadIgnoringLocalCacheData
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
                throw URLError(.badServerResponse)
            }
            let status = try JSONDecoder().decode(V4StatusResponse.self, from: data)
            v4ServiceReachable = true
            v4Recording = status.recording
            justInReachable = status.apiReachable ?? false
            recordingHealth = status.recordingHealth ?? .idle
            postRecordProgress = status.postRecord ?? .idle
            emailEnabled = status.email?.enabled ?? false
            orchestrator = status.studioOrchestrator ?? .disabled
            if let ssd = status.storageReport.surfaces.first(where: { $0.key == "extreme-ssd" }) {
                ssdStatus = StudioSSDStatus(
                    label: ssd.label ?? "Internal Studio SSD",
                    status: ssd.status ?? "unavailable",
                    freeBytes: ssd.freeBytes,
                    estimatedHours: ssd.estimatedHours,
                    message: ssd.message ?? "Storage status unavailable"
                )
            } else {
                ssdStatus = .unavailable
            }
            noCameraRecord = status.noCameraRecord ?? NoCameraRecordStatus(state: "unavailable", action: nil, detail: "This V4 service has not yet been updated for guarded no-camera RECORD.")
            guard let surface = status.storageReport.surfaces.first(where: { $0.key == "rodecaster-capacity" }) else {
                rodecasterCapacity = .unavailable
                return
            }
            rodecasterCapacity = RodecasterCapacity(
                state: surface.state ?? "unavailable",
                status: surface.status ?? "unavailable",
                gateOpen: surface.gateOpen ?? false,
                message: surface.message ?? "RØDECaster capacity status is unavailable.",
                requiredMinutes: surface.requiredMinutes ?? 0,
                remainingMinutes: surface.remainingMinutes,
                source: surface.source,
                confirmedAt: surface.confirmedAt
            )
        } catch {
            v4ServiceReachable = false
            v4Recording = false
            justInReachable = false
            ssdStatus = .unavailable
            postRecordProgress = .idle
            emailEnabled = false
            orchestrator = .disabled
            recordingHealth = .idle
            noCameraRecord = NoCameraRecordStatus(state: "unavailable", action: nil, detail: "V4 status is unavailable.")
            rodecasterCapacity = .unavailable
        }
    }

    private func refreshFX30() async {
        do {
            var request = URLRequest(url: URL(string: "http://127.0.0.1:3030/record/status")!)
            request.httpMethod = "GET"
            request.timeoutInterval = 2
            request.cachePolicy = .reloadIgnoringLocalCacheData
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
                throw URLError(.badServerResponse)
            }
            let status = try JSONDecoder().decode(FX30StatusResponse.self, from: data)
            fx30BridgeState = .available
            let cameras = status.cameraStatus.filter(\.enabled)
            fx30State = !status.state.recordActionRunning && !cameras.isEmpty && cameras.allSatisfy(\.warmConnection)
                ? .available
                : .unavailable
        } catch {
            fx30BridgeState = .unavailable
            fx30State = .unavailable
        }
    }

    /// OBS WebSocket sends its Hello first, so receiving that first message is
    /// a read-only service check. StudioOS does not authenticate, configure or
    /// command OBS from this probe.
    private func refreshOBS() async {
        guard let url = URL(string: "ws://127.0.0.1:4455") else {
            obsState = .unavailable
            return
        }
        let task = URLSession.shared.webSocketTask(with: url)
        task.resume()
        do {
            _ = try await withThrowingTaskGroup(of: URLSessionWebSocketTask.Message.self) { group in
                group.addTask { try await task.receive() }
                group.addTask {
                    try await Task.sleep(for: .seconds(2))
                    throw URLError(.timedOut)
                }
                guard let result = try await group.next() else { throw URLError(.unknown) }
                group.cancelAll()
                return result
            }
            obsState = .available
        } catch {
            obsState = .unavailable
        }
        task.cancel(with: .normalClosure, reason: nil)
    }
}

struct StudioControlView: View {
    @ObservedObject var monitor: StudioControlMonitor
    @ObservedObject var watchdog: WatchdogStatusMonitor
    @ObservedObject var folders: RecordingFolderAccessStore
    @ObservedObject var evidence: RecordingEvidenceStore
    @StateObject private var audioMeters = LiveAudioMeterMonitor()
    // Ten hours is the normal starting value, not automatic capacity proof.
    // The operator must still read the device/app and deliberately confirm it.
    @State private var rodecasterHours = "10"
    @State private var rodecasterSource = "RØDECaster device screen"
    @State private var physicalRodecasterConfirmedOff = false
    @State private var showNoCameraTools = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack(alignment: .top) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("Studio Control").font(.largeTitle.bold())
                        Text("Live meters, guarded recording controls, and LucidLink delivery status.")
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("Refresh", systemImage: "arrow.clockwise") { Task { await monitor.refresh() } }
                }

                if monitor.recordingHealth.state == "alert" {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 10) {
                            Image(systemName: "exclamationmark.octagon.fill")
                                .font(.title2)
                                .foregroundStyle(.white)
                            Text("RECORDING INTERRUPTED — ACTION NEEDED")
                                .font(.headline.bold())
                                .foregroundStyle(.white)
                        }
                        ForEach(monitor.recordingHealth.alerts, id: \.self) { alert in
                            Text("• " + alert)
                                .font(.subheadline.weight(.semibold))
                                .foregroundStyle(.white)
                        }
                        if let note = monitor.recordingHealth.backupNote, !note.isEmpty {
                            Text(note)
                                .font(.caption)
                                .foregroundStyle(.white.opacity(0.9))
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(14)
                    .background(Color.red.gradient, in: RoundedRectangle(cornerRadius: 12))
                }

                StudioReadinessStrip(monitor: monitor)

                GroupBox("Studio Recording Controls") {
                    VStack(alignment: .leading, spacing: 12) {
                        HStack(spacing: 8) {
                            StatusPill(
                                text: monitor.orchestrator.enabled ? "DIRECT V4 ORCHESTRATOR" : "COMPANION PAGE 4",
                                color: monitor.orchestrator.enabled ? .green : .blue
                            )
                            if let detail = monitor.orchestrator.detail,
                               monitor.orchestrator.enabled || monitor.orchestrator.state != "standby" {
                                Text(detail)
                                    .font(.caption)
                                    .foregroundStyle(monitor.orchestrator.state == "arm_failed" ? .red : .secondary)
                                    .lineLimit(2)
                            }
                        }
                        HStack(spacing: 12) {
                            ControlButton(control: .arm, monitor: monitor, watchdog: watchdog.status, tint: .orange) {
                                await monitor.press(.arm, watchdog: watchdog.status)
                            }
                            ControlButton(control: .record, monitor: monitor, watchdog: watchdog.status, tint: .red) {
                                evidence.captureBaseline(using: folders)
                                await monitor.press(.record, watchdog: watchdog.status)
                            }
                            ControlButton(control: .stop, monitor: monitor, watchdog: watchdog.status, tint: .red) {
                                await monitor.press(.stop, watchdog: watchdog.status)
                            }
                        }
                        HStack(spacing: 10) {
                            Button(
                                monitor.emergencyActionInProgress ? "Starting…" : "Record Without FX30s (Emergency)",
                                systemImage: "bolt.shield.fill"
                            ) {
                                evidence.captureBaseline(using: folders)
                                Task { await monitor.recordWithoutFX30s() }
                            }
                            .buttonStyle(.bordered)
                            .tint(.orange)
                            .disabled(!monitor.canRecordWithoutFX30s)

                            if monitor.orchestrator.enabled {
                                Button("Shut Down Studio", systemImage: "power") {
                                    Task { await monitor.powerOffCameras() }
                                }
                                .buttonStyle(.bordered)
                                .disabled(!monitor.canPowerOffCameras)
                            }
                        }
                        if let error = monitor.dispatchError {
                            Text(error)
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(.orange)
                        }
                        Text(monitor.orchestrator.enabled
                             ? "One-button ARM powers cameras & lights, warms FX30s, opens Just In, and confirms RØDECaster. Shut Down Studio powers off cameras & lights while LucidLink continues uploading."
                             : "Guarded Page 4 controls: ARM 4/0/2, RECORD 4/1/0, STOP 4/1/1. Emergency Record starts Just In + CoreAudio + RØDECaster directly via V4.")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    .padding(4)
                }

                LiveAudioMetersCard(meters: audioMeters)

                PostRecordDeliveryCard(progress: monitor.postRecordProgress, watchdog: watchdog.status)

                GroupBox("RØDECaster recording space") {
                    VStack(alignment: .leading, spacing: 10) {
                        HStack(alignment: .firstTextBaseline, spacing: 10) {
                            StatusPill(text: monitor.rodecasterCapacity.title, color: monitor.rodecasterCapacity.tint)
                            Text(monitor.rodecasterCapacity.gateOpen ? "ARM and RECORD capacity check passed" : "BLOCKING ARM AND RECORD")
                                .font(.headline)
                                .foregroundStyle(monitor.rodecasterCapacity.gateOpen ? Color.secondary : Color.red)
                        }
                        Text(monitor.rodecasterCapacity.projectedTime + " · " + monitor.rodecasterCapacity.requiredTime)
                            .font(.title3.weight(.semibold))
                        Text(monitor.rodecasterCapacity.displayMessage)
                            .foregroundStyle(.secondary)
                        if let source = monitor.rodecasterCapacity.source, !source.isEmpty {
                            Text("Last read from: " + source)
                                .font(.caption).foregroundStyle(.secondary)
                        }

                        Divider()

                        Text("Default: 10 hours. Read the remaining time on the RØDECaster screen or official app and adjust it if needed, then confirm it here. This saves your manual check as the V4 capacity gate. It does not send a recording, camera, OBS or RØDECaster command.")
                            .font(.caption).foregroundStyle(.secondary)
                        HStack {
                            TextField("Hours remaining", text: $rodecasterHours)
                                .frame(width: 145)
                            Text("hours")
                                .foregroundStyle(.secondary)
                            TextField("Where you read it", text: $rodecasterSource)
                                .frame(minWidth: 230)
                        }
                        Button(monitor.capacityConfirmationInProgress ? "Saving capacity check…" : "Confirm RØDECaster time", systemImage: "checkmark.shield") {
                            Task {
                                await monitor.confirmRodecasterCapacity(
                                    remainingHours: rodecasterHours,
                                    source: rodecasterSource
                                )
                            }
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(monitor.capacityConfirmationInProgress || monitor.v4Recording)
                        if monitor.v4Recording {
                            Text("Capacity confirmation is locked while a recording is active.")
                                .font(.caption).foregroundStyle(.orange)
                        }
                        if let error = monitor.capacityConfirmationError {
                            Text(error).font(.caption.weight(.semibold)).foregroundStyle(.orange)
                        }
                    }
                    .padding(4)
                }

                GroupBox("Service state") {
                    VStack(alignment: .leading, spacing: 9) {
                        ServiceStateRow(name: "V4", state: watchdog.status.state == "unknown" ? .unavailable : .available, detail: watchdog.status.headline)
                        ServiceStateRow(name: "FX30 bridge", state: monitor.fx30BridgeState, detail: "Read-only check: local bridge /record/status")
                        ServiceStateRow(name: "FX30 camera", state: monitor.fx30State, detail: "Requires an enabled camera with a verified warm Sony control connection")
                        ServiceStateRow(name: "OBS", state: monitor.obsState, detail: "Optional audio backup (does not block RECORD)")
                        ServiceStateRow(name: "Companion", state: monitor.engineState == .available ? .available : .unavailable, detail: monitor.engineState.title)
                    }
                    .padding(4)
                }

                GroupBox {
                    DisclosureGroup("No-camera test tools", isExpanded: $showNoCameraTools) {
                        VStack(alignment: .leading, spacing: 10) {
                            Text("This is an explicit No Cameras recording profile. Sony cameras are intentionally skipped; V4 reports each enabled recorder separately and will never claim a Companion acknowledgement is recorder proof.")
                                .font(.caption).foregroundStyle(.secondary)
                                .padding(.top, 6)
                        ControlButton(control: .noCameraArm, monitor: monitor, watchdog: watchdog.status, tint: .orange) {
                            await monitor.press(.noCameraArm, watchdog: watchdog.status)
                        }
                        if let until = monitor.noCameraTestUntil, until > Date() {
                            Text("No-camera ARM session expires at " + until.formatted(date: .omitted, time: .shortened) + ". You can make one guarded no-camera record request before it expires.")
                                .font(.caption).foregroundStyle(.orange)
                        } else {
                            Text("ARM: NO CAMERA is a test-only readiness check. It is not production ARM and does not bypass recording safeguards.")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        HStack(spacing: 12) {
                            Button(monitor.noCameraRecordInProgress && monitor.noCameraRecord.state == "starting" ? "Starting no-camera RECORD…" : "RECORD: NO CAMERA") {
                                Task { await monitor.startNoCameraRecord() }
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.red)
                            .disabled(!monitor.canStartNoCameraRecord)

                            Button(monitor.noCameraRecordInProgress && monitor.noCameraRecord.state == "stopping" ? "Stopping no-camera RECORD…" : "STOP: NO CAMERA") {
                                Task { await monitor.stopNoCameraRecord() }
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.red)
                            .disabled(!monitor.canStopNoCameraRecord)
                        }
                        Text("Sony cameras: intentionally skipped. A request being accepted is not proof of a recording. For STOP, press once only, then wait for V4 to show stopped before checking the recorded files.")
                            .font(.caption).foregroundStyle(.secondary)
                        if let recorders = monitor.noCameraRecord.recorders {
                            VStack(alignment: .leading, spacing: 3) {
                                ForEach(recorders.keys.sorted(), id: \.self) { name in
                                    if let recorder = recorders[name] {
                                        Text(name.replacingOccurrences(of: "-", with: " ").uppercased() + ": " + recorder.state.replacingOccurrences(of: "-", with: " ").uppercased())
                                            .font(.caption.monospaced())
                                            .foregroundStyle(recorder.state == "failed" || recorder.state == "unknown" ? Color.orange : Color.secondary)
                                    }
                                }
                                if let correlationID = monitor.noCameraRecord.correlationId {
                                    Text("Session: " + correlationID).font(.caption2.monospaced()).foregroundStyle(.secondary)
                                }
                            }
                        }
                        if let detail = monitor.noCameraRecord.detail, !detail.isEmpty {
                            Text("Guard status: " + detail)
                                .font(.caption).foregroundStyle(monitor.noCameraRecord.state == "attention" ? Color.orange : Color.secondary)
                        }
                        if monitor.noCameraRecord.state == "attention" {
                            Text("Acknowledging archives this no-camera session receipt and returns the profile to idle. It does not send any recorder, camera, OBS, RØDECaster, or archive control.")
                                .font(.caption).foregroundStyle(.secondary)
                            Button(monitor.noCameraAcknowledgementInProgress ? "Acknowledging no-camera attention…" : "Acknowledge no-camera attention", systemImage: "checkmark.circle") {
                                Task { await monitor.acknowledgeNoCameraAttention() }
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.orange)
                            .disabled(monitor.noCameraAcknowledgementInProgress || monitor.v4Recording)
                        }
                        if let message = monitor.noCameraRecordMessage {
                            Text(message).font(.caption.weight(.semibold)).foregroundStyle(.green)
                        }
                        if let error = monitor.noCameraRecordError {
                            Text(error).font(.caption.weight(.semibold)).foregroundStyle(.orange)
                        }
                        if monitor.noCameraRecordMessage != nil || monitor.noCameraRecordError != nil {
                            Button("Clear no-camera message") {
                                monitor.clearNoCameraMessages()
                            }
                            .buttonStyle(.borderless)
                        }
                        }
                    }
                    .padding(4)
                }

                GroupBox("Current state") {
                    VStack(alignment: .leading, spacing: 5) {
                        Text(currentStateLabel).font(.title2.bold())
                        Text(watchdog.status.headline).font(.headline)
                        Text(watchdog.status.message).foregroundStyle(.secondary)
                        Text("This is V4 status evidence. It is not inferred from the button colour or the Companion reply.")
                            .font(.caption).foregroundStyle(.secondary)
                        if watchdog.canRecoverFailedStop {
                            Divider()
                            Text("Recover from failed STOP")
                                .font(.headline)
                            Text("V4 still has a stale recording/session flag, while all requested Just In channels report stopped. This does not send STOP, toggle MIDI, control OBS, cameras or media. V4 will re-check Just In, OBS and (when cameras are in use) FX30 before it can clear the stale state.")
                                .font(.callout)
                                .foregroundStyle(.secondary)
                            Toggle("I have checked that the physical RØDECaster REC light and timer are off", isOn: $physicalRodecasterConfirmedOff)
                            Button(watchdog.failedStopRecoveryInProgress ? "Recovering failed STOP…" : "Recover from failed STOP", systemImage: "checkmark.shield") {
                                Task {
                                    await watchdog.recoverFailedStop(physicalRodecasterConfirmedOff: physicalRodecasterConfirmedOff)
                                    await monitor.refresh()
                                }
                            }
                            .buttonStyle(.borderedProminent)
                            .disabled(!physicalRodecasterConfirmedOff || watchdog.failedStopRecoveryInProgress)
                            if watchdog.failedStopRecoveryInProgress {
                                ProgressView("Checking recorder stop state…")
                                    .controlSize(.small)
                            }
                            if let message = watchdog.failedStopRecoveryMessage {
                                Text(message).foregroundStyle(.green)
                            }
                            if let error = watchdog.failedStopRecoveryError {
                                Text(error).foregroundStyle(.red)
                            }
                        }
                        if watchdog.canAcknowledgeHistoricalPostRecord {
                            Divider()
                            Text("Finished testing this old warning?")
                                .font(.headline)
                            Text("This clears the old test warning so StudioOS can return to normal standby. It does not delete or change any media, and V4 refuses it if recording or post-record checks are active.")
                                .font(.callout)
                                .foregroundStyle(.secondary)
                            Button("Clear old test warning", systemImage: "checkmark.circle") {
                                Task { await watchdog.acknowledgeHistoricalPostRecord() }
                            }
                            .buttonStyle(.borderedProminent)
                            .disabled(watchdog.acknowledgementInProgress)
                        }
                        if watchdog.acknowledgementInProgress {
                            ProgressView("Clearing old test warning…")
                                .controlSize(.small)
                        }
                        if let message = watchdog.acknowledgementMessage {
                            Text(message).foregroundStyle(.green)
                        }
                        if let error = watchdog.acknowledgementError {
                            Text(error).foregroundStyle(.red)
                        }
                    }
                    .padding(4)
                }

                if let dispatch = monitor.dispatch {
                    GroupBox("Latest control receipt") {
                        VStack(alignment: .leading, spacing: 5) {
                            Text(dispatch.control.title + " · " + dispatch.sentAt.formatted(date: .abbreviated, time: .standard)).font(.headline)
                            Text(dispatch.detail).foregroundStyle(dispatch.releaseConfirmed ? Color.secondary : Color.orange)
                        }
                        .padding(4)
                    }
                }

                if let error = monitor.dispatchError {
                    Text(error).foregroundStyle(.orange).font(.callout.weight(.semibold))
                }

            }
            .padding(28)
        }
        .onAppear { audioMeters.start() }
        .onDisappear { audioMeters.stop() }
    }

    private var currentStateLabel: String {
        if monitor.activeControl == .stop { return "STOPPING" }
        if monitor.activeControl == .record { return "STARTING RECORD" }
        if monitor.activeControl == .arm { return "ARMING" }
        if monitor.activeControl == .noCameraArm { return "ARMING: NO CAMERA" }
        if monitor.noCameraRecordInProgress && monitor.noCameraRecord.state == "starting" { return "STARTING: NO CAMERA" }
        if monitor.noCameraRecordInProgress && monitor.noCameraRecord.state == "stopping" { return "STOPPING: NO CAMERA" }
        switch watchdog.status.state {
        case "recording": return "RECORDING"
        case "checking": return "POST-RECORD"
        case "green": return "COMPLETE"
        case "ready": return "NOT ARMED"
        default: return "ATTENTION"
        }
    }
}

private struct ControlButton: View {
    let control: VisiblePage4Control
    @ObservedObject var monitor: StudioControlMonitor
    let watchdog: WatchdogStatus
    let tint: Color
    let onPress: () async -> Void

    var body: some View {
        Button {
            Task { await onPress() }
        } label: {
            VStack(spacing: 5) {
                Text(control.title).font(.title3.bold())
                Text(control.rawValue).font(.caption.monospaced())
            }
            .frame(maxWidth: .infinity, minHeight: 58)
        }
        .buttonStyle(.borderedProminent)
        .tint(tint)
        .disabled(!monitor.canPress(control, watchdog: watchdog))
        .accessibilityLabel(control.title + " visible Page 4 control")
    }
}

private struct ServiceStateRow: View {
    let name: String
    let state: LocalServiceState
    let detail: String

    var body: some View {
        HStack {
            Text(name).font(.headline).frame(width: 95, alignment: .leading)
            StatusPill(text: state.label, color: state.tint)
            Text(detail).font(.caption).foregroundStyle(.secondary)
            Spacer()
        }
    }
}

struct AudioMeterChannel: Decodable, Identifiable, Equatable {
    let key: String
    let label: String
    let channelIndex: Int
    let peakDb: Double
    let rmsDb: Double
    let clipping: Bool

    var id: String { key }

    enum CodingKeys: String, CodingKey {
        case key, label, clipping
        case channelIndex = "channel_index"
        case peakDb = "peak_db"
        case rmsDb = "rms_db"
    }
}

struct LiveAudioLevels: Decodable, Equatable {
    let recording: Bool
    let monitoring: Bool
    let mode: String
    let deviceFound: Bool
    let deviceName: String?
    let elapsedSec: Double
    let bytes: Int64
    let droppedFrames: Int
    let silenceAlert: Bool
    let processCrashed: Bool
    let lastError: String?
    let stale: Bool
    let meters: [AudioMeterChannel]

    enum CodingKeys: String, CodingKey {
        case recording, monitoring, mode, bytes, stale, meters
        case deviceFound = "device_found"
        case deviceName = "device_name"
        case elapsedSec = "elapsed_sec"
        case droppedFrames = "dropped_frames"
        case silenceAlert = "silence_alert"
        case processCrashed = "process_crashed"
        case lastError = "last_error"
    }
}

@MainActor
final class LiveAudioMeterMonitor: ObservableObject {
    @Published var levels: LiveAudioLevels?
    @Published var idleMonitorEnabled = true
    @Published var peakHoldDb: [String: Double] = [:]
    @Published var endpointNotice: String?

    private var peakHoldAt: [String: Date] = [:]
    private var pollTask: Task<Void, Never>?

    func start() {
        guard pollTask == nil else { return }
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.fetchOnce()
                try? await Task.sleep(nanoseconds: 150_000_000)
            }
        }
    }

    func stop() {
        pollTask?.cancel()
        pollTask = nil
    }

    func setIdleMonitor(_ enabled: Bool) {
        idleMonitorEnabled = enabled
        Task {
            guard let url = URL(string: "http://127.0.0.1:3060/v4/audio/monitor") else { return }
            var request = URLRequest(url: url)
            request.httpMethod = "POST"
            request.timeoutInterval = 2
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(withJSONObject: ["enabled": enabled])
            _ = try? await URLSession.shared.data(for: request)
        }
    }

    private func fetchOnce() async {
        let query = idleMonitorEnabled ? "1" : "0"
        guard let url = URL(string: "http://127.0.0.1:3060/v4/audio/levels?monitor=\(query)") else { return }
        var request = URLRequest(url: url)
        request.timeoutInterval = 1.5
        request.cachePolicy = .reloadIgnoringLocalCacheData
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { return }
            if http.statusCode == 404 {
                endpointNotice = "V4 service needs commit 690a8cd+ for live VU meters."
                return
            }
            guard (200...299).contains(http.statusCode) else { return }
            let decoded = try JSONDecoder().decode(LiveAudioLevels.self, from: data)
            levels = decoded
            endpointNotice = nil
            let now = Date()
            for ch in decoded.meters {
                let db = decoded.stale ? -96.0 : ch.peakDb
                let prevDb = peakHoldDb[ch.key] ?? -96.0
                let prevAt = peakHoldAt[ch.key] ?? .distantPast
                if db >= prevDb || now.timeIntervalSince(prevAt) > 1.2 {
                    peakHoldDb[ch.key] = db
                    peakHoldAt[ch.key] = now
                }
            }
        } catch {
            if levels == nil {
                endpointNotice = "Waiting for local V4 service on port 3060."
            }
        }
    }
}

private struct LiveAudioMetersCard: View {
    @ObservedObject var meters: LiveAudioMeterMonitor

    var body: some View {
        GroupBox("RØDECaster live audio & VU meters") {
            VStack(alignment: .leading, spacing: 12) {
                HStack(alignment: .center, spacing: 10) {
                    StatusPill(text: badgeTitle, color: badgeColor)
                    Text(statusSummary)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Spacer()
                    Toggle("Idle meters", isOn: Binding(
                        get: { meters.idleMonitorEnabled },
                        set: { meters.setIdleMonitor($0) }
                    ))
                    .toggleStyle(.switch)
                    .controlSize(.small)
                }

                if let lv = meters.levels {
                    HStack(spacing: 16) {
                        Label(formatElapsed(lv.elapsedSec), systemImage: "timer")
                        Label(ByteCountFormatter.string(fromByteCount: lv.bytes, countStyle: .file), systemImage: "internaldrive")
                        Label("Dropped: \(lv.droppedFrames)", systemImage: lv.droppedFrames > 0 ? "exclamationmark.triangle.fill" : "checkmark.circle")
                            .foregroundStyle(lv.droppedFrames > 0 ? .red : .green)
                        if let name = lv.deviceName, !name.isEmpty {
                            Text(name).foregroundStyle(.secondary).lineLimit(1)
                        }
                    }
                    .font(.caption.monospacedDigit())

                    VStack(spacing: 7) {
                        ForEach(lv.meters) { ch in
                            let liveDb = lv.stale ? -96.0 : ch.peakDb
                            let holdDb = meters.peakHoldDb[ch.key] ?? -96.0
                            VUMeterRow(
                                label: ch.label,
                                peakDb: liveDb,
                                holdDb: holdDb,
                                clipping: !lv.stale && ch.clipping
                            )
                        }
                    }

                    HStack {
                        Spacer().frame(width: 66)
                        HStack {
                            Text("-60 dB")
                            Spacer()
                            Text("-36")
                            Spacer()
                            Text("-18")
                            Spacer()
                            Text("-12")
                            Spacer()
                            Text("-6")
                            Spacer()
                            Text("0 dB")
                        }
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                        Spacer().frame(width: 68)
                    }

                    if let err = lv.lastError, !err.isEmpty {
                        Text(err).font(.caption.weight(.semibold)).foregroundStyle(.red)
                    }
                } else if let notice = meters.endpointNotice {
                    Text(notice).font(.caption).foregroundStyle(.secondary)
                } else {
                    Text("Connecting to V4 live audio meters…").font(.caption).foregroundStyle(.secondary)
                }
            }
            .padding(4)
        }
    }

    private var badgeTitle: String {
        guard let lv = meters.levels else { return "CHECKING" }
        if lv.silenceAlert && lv.recording { return "SILENCE ALERT" }
        if lv.recording { return "RECORDING · 4 STEMS" }
        if lv.processCrashed || (lv.lastError != nil && !(lv.lastError ?? "").isEmpty) { return "AUDIO ATTENTION" }
        if lv.monitoring && !lv.stale { return "IDLE LIVE METERS" }
        return lv.deviceFound ? "STANDBY" : "NO DEVICE"
    }

    private var badgeColor: Color {
        guard let lv = meters.levels else { return .orange }
        if lv.silenceAlert && lv.recording { return .red }
        if lv.recording { return .red }
        if lv.processCrashed || (lv.lastError != nil && !(lv.lastError ?? "").isEmpty) { return .orange }
        if lv.monitoring && !lv.stale { return .blue }
        return lv.deviceFound ? .green : .orange
    }

    private var statusSummary: String {
        guard let lv = meters.levels else { return "Checking CoreAudio backup service" }
        if lv.silenceAlert && lv.recording { return "Digital silence detected during capture!" }
        if lv.recording { return "Writing 24-bit WAV stems to disk" }
        if lv.monitoring && !lv.stale { return "Live CoreAudio preview (not recording)" }
        return lv.deviceFound ? "Ready to record" : "Waiting for RØDECaster Pro II"
    }

    private func formatElapsed(_ seconds: Double) -> String {
        let total = max(0, Int(seconds))
        return String(format: "%02d:%02d", total / 60, total % 60)
    }
}

private struct VUMeterRow: View {
    let label: String
    let peakDb: Double
    let holdDb: Double
    let clipping: Bool

    private func normalized(_ db: Double) -> CGFloat {
        if !db.isFinite || db <= -60 { return 0 }
        if db >= 0 { return 1 }
        return CGFloat((db + 60.0) / 60.0)
    }

    var body: some View {
        HStack(spacing: 10) {
            Text(label)
                .font(.caption.weight(.bold))
                .frame(width: 56, alignment: .leading)

            GeometryReader { geo in
                let fillWidth = max(0, geo.size.width * normalized(peakDb))
                let holdX = max(0, min(geo.size.width - 2, geo.size.width * normalized(holdDb)))
                ZStack(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 4)
                        .fill(Color.black.opacity(0.45))
                        .overlay(
                            RoundedRectangle(cornerRadius: 4)
                                .stroke(Color.white.opacity(0.12), lineWidth: 1)
                        )
                    LinearGradient(
                        stops: [
                            .init(color: Color(red: 0.18, green: 0.72, blue: 0.40), location: 0.0),
                            .init(color: Color(red: 0.38, green: 0.84, blue: 0.55), location: 0.68),
                            .init(color: Color(red: 1.00, green: 0.78, blue: 0.34), location: 0.84),
                            .init(color: Color(red: 1.00, green: 0.36, blue: 0.40), location: 0.95),
                            .init(color: Color(red: 1.00, green: 0.18, blue: 0.23), location: 1.0),
                        ],
                        startPoint: .leading,
                        endPoint: .trailing
                    )
                    .mask(
                        HStack(spacing: 0) {
                            Rectangle().frame(width: fillWidth)
                            Spacer(minLength: 0)
                        }
                    )
                    .clipShape(RoundedRectangle(cornerRadius: 4))
                    .animation(.linear(duration: 0.08), value: fillWidth)

                    if holdDb > -59 {
                        Rectangle()
                            .fill(Color.white.opacity(0.9))
                            .frame(width: 2)
                            .offset(x: holdX)
                    }
                }
            }
            .frame(height: 14)

            Text(dbText)
                .font(.caption.monospacedDigit().weight(.semibold))
                .foregroundStyle(clipping ? .red : (peakDb >= -12 ? .orange : .secondary))
                .frame(width: 62, alignment: .trailing)
        }
    }

    private var dbText: String {
        if peakDb <= -90 { return "-∞ dB" }
        if clipping { return "CLIP 0.0" }
        return String(format: "%.1f dB", peakDb)
    }
}

private struct StudioReadinessStrip: View {
    @ObservedObject var monitor: StudioControlMonitor

    private var justInLabel: String {
        if monitor.justInReachable {
            return monitor.v4Recording ? "Recording" : "Connected"
        }
        return monitor.v4Recording ? "Lost Signal!" : "Standby (opens on ARM)"
    }

    private var justInTint: Color {
        if monitor.justInReachable {
            return monitor.v4Recording ? .red : .green
        }
        return monitor.v4Recording ? .red : .blue
    }

    private var watchdogLabel: String {
        switch monitor.recordingHealth.state {
        case "alert": return "ALERT"
        case "healthy": return "Monitoring Take"
        default: return "Standby"
        }
    }

    private var watchdogTint: Color {
        switch monitor.recordingHealth.state {
        case "alert": return .red
        case "healthy": return .green
        default: return .secondary
        }
    }

    var body: some View {
        HStack(spacing: 10) {
            ReadinessTile(
                icon: "internaldrive.fill",
                title: monitor.ssdStatus.label,
                value: monitor.ssdStatus.summaryText,
                tint: monitor.ssdStatus.tint
            )
            ReadinessTile(
                icon: "video.fill",
                title: "Just In Mac",
                value: justInLabel,
                tint: justInTint
            )
            ReadinessTile(
                icon: "waveform.path.ecg",
                title: "Crash Watchdog",
                value: watchdogLabel,
                tint: watchdogTint
            )
            ReadinessTile(
                icon: "envelope.fill",
                title: "V4 Email Alerts",
                value: monitor.emailEnabled ? "Resend Active" : "Disabled",
                tint: monitor.emailEnabled ? .green : .secondary
            )
        }
    }
}

private struct ReadinessTile: View {
    let icon: String
    let title: String
    let value: String
    let tint: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 5) {
                Image(systemName: icon)
                    .font(.caption)
                    .foregroundStyle(tint)
                Text(title)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            Text(value)
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(tint == .secondary ? .primary : tint)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .background(.quaternary.opacity(0.45), in: RoundedRectangle(cornerRadius: 10))
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(tint.opacity(0.28), lineWidth: 1)
        )
    }
}

private struct PostRecordDeliveryCard: View {
    let progress: PostRecordProgressStatus
    let watchdog: WatchdogStatus
    private let stages = ["Proxies", "Upload Proxies", "Upload Audio", "Upload Masters", "Verified"]

    private func formatBytes(_ value: Double) -> String {
        if value >= 1_000_000_000 {
            return String(format: "%.2f GB", value / 1_000_000_000)
        }
        return String(format: "%.1f MB", value / 1_000_000)
    }

    var body: some View {
        GroupBox("Post-Record & LucidLink Delivery") {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    StatusPill(
                        text: progress.stageLabel.uppercased(),
                        color: progress.state == "complete" ? .green : (progress.isActive ? .blue : (progress.state == "attention" || progress.state == "failed" ? .red : .secondary))
                    )
                    if let jobId = progress.jobId, !jobId.isEmpty {
                        Text("Take \(jobId)")
                            .font(.caption.monospaced())
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    if let elapsed = progress.proxyTiming?.elapsedSeconds {
                        Text(String(format: "Proxies encoded in %.1fs", elapsed))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }

                HStack(spacing: 6) {
                    ForEach(Array(stages.enumerated()), id: \.offset) { index, label in
                        let completed = progress.stageIndex > index || progress.state == "complete"
                        let current = progress.isActive && progress.stageIndex == index
                        HStack(spacing: 4) {
                            Image(systemName: completed ? "checkmark.circle.fill" : (current ? "arrow.triangle.2.circlepath" : "circle"))
                                .font(.caption2)
                            Text(label)
                                .font(.caption2.weight(current || completed ? .semibold : .regular))
                                .lineLimit(1)
                        }
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .frame(maxWidth: .infinity)
                        .background(
                            (completed ? Color.green : (current ? Color.blue : Color.secondary)).opacity(completed || current ? 0.16 : 0.08),
                            in: RoundedRectangle(cornerRadius: 6)
                        )
                        .foregroundStyle(completed ? .green : (current ? .blue : .secondary))
                    }
                }

                if progress.isActive {
                    if let fraction = progress.progressFraction {
                        ProgressView(value: fraction)
                            .progressViewStyle(.linear)
                    } else {
                        ProgressView()
                            .progressViewStyle(.linear)
                    }
                    HStack(spacing: 12) {
                        if let done = progress.completedFiles, let total = progress.totalFiles, total > 0 {
                            Text("\(done) of \(total) files")
                                .font(.caption.monospacedDigit())
                        }
                        if let copied = progress.bytesCopied, let totalBytes = progress.bytesTotal, totalBytes > 0 {
                            Text("\(formatBytes(copied)) / \(formatBytes(totalBytes))")
                                .font(.caption.monospacedDigit())
                                .foregroundStyle(.secondary)
                        }
                        if let currentFile = progress.currentFile, !currentFile.isEmpty {
                            Text(currentFile)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                } else if let error = progress.error, !error.isEmpty {
                    Text(error)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.red)
                } else {
                    Text(watchdog.message)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .padding(4)
        }
    }
}
