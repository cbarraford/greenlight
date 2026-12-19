import Combine
import Foundation

/// App-wide live telemetry: host resource metrics, provider usage caps / local cooldowns, and discovered models.
/// Observed directly by `HostPill`, `ModelSelector`, and `SettingsView` so background heartbeats never invalidate
/// unrelated chat or chrome views on `Core`.
final class TelemetryStore: ObservableObject {
    static let shared = TelemetryStore()

    // MARK: Usage caps & local cooldowns

    /// Providers currently flagged at 100% in usage.py's snapshot or cooling down after a local limit error (for desktop helpers).
    @Published var usageSnapshot: [[String: Any]]?  // published: Settings' Subscriptions box lists each login's usage from it and redraws as it arrives
    private var usageSnapshotSig = ""
    var localLimitUntil = [String: Date]()

    func updateUsageCaps(_ usage: [[String: Any]]?) {
        let sig: String
        if let usage, JSONSerialization.isValidJSONObject(usage),
           let data = try? JSONSerialization.data(withJSONObject: usage, options: [.sortedKeys]),
           let s = String(data: data, encoding: .utf8) {
            sig = s
        } else {
            sig = usage == nil ? "nil" : UUID().uuidString
        }
        guard sig != usageSnapshotSig else { return }
        usageSnapshotSig = sig
        usageSnapshot = usage
    }

    func isLocallyCapped(_ harness: String, model: String? = nil, now: Date = Date()) -> Bool {
        if let until = localLimitUntil[harness], until > now { return true }
        if let model, let until = localLimitUntil["\(harness):\(model)"], until > now { return true }
        // agy's `pools` (usage.view) carry each pool's family, so a known model's caps are read per model, as harness_limits
        // does; the harness-wide check covers a model-less pick, other harnesses and older backends
        let t = now.timeIntervalSince1970
        let pooled = model != nil && (usageSnapshot?.contains { $0["id"] as? String == harness && $0["pools"] != nil } ?? false)
        return (!pooled && cappedHarnessesFromUsage(usageSnapshot, now: t).contains(harness))
            || usageCapsModel(usageSnapshot, harness: harness, model: model, now: t)
    }

    func recordLocalLimit(_ harness: String, model: String? = nil, now: Date = Date()) {
        localLimitUntil = localLimitUntil.filter { $0.value > now }
        localLimitUntil[model.map { "\(harness):\($0)" } ?? harness] = now.addingTimeInterval(300)
    }

    // MARK: Host resource metrics

    /// Live host resource readings keyed by host name (`"local"` or SSH host), from dash.py / term_bridge.py.
    @Published var hostMetrics: [String: HostMetricsSnapshot] = [:]

    func updateHostMetrics(_ raw: Any?, defaultHost: String = host) {
        let parsed = parseHostMetricsMap(raw, defaultHost: defaultHost)
        guard !parsed.isEmpty else { return }
        var next = hostMetrics
        var changed = false
        for (k, v) in parsed {
            if let old = next[k], old.sameReadings(as: v) { continue }
            next[k] = v
            changed = true
        }
        if changed { hostMetrics = next }
    }

    // MARK: Model discovery

    static let modelRefreshTTL: TimeInterval = 3600
    static let modelAppearDebounce: TimeInterval = 5
    var lastModelLoad: Date?
    var uitestCatalogInjected = false
    private var inFlightForce = false
    private var pendingForceRefresh = false
    private var pendingForceStamp: Date?
    var modelSources = [String: String]()
    @Published var availableModels: [(String, String)] = models
    @Published var modelDiscovery = ModelDiscovery.idle

    /// Refreshes models when a `ModelSelector` opens, debouncing sibling selectors mounted on the same pane
    /// while preserving `--uitest` injected catalogs.
    func refreshModelsOnAppear(now: Date? = nil, using executor: RemoteExecutor = defaultExecutor) {
        if uitestCatalogInjected { return }
        let checkNow = now ?? Date()
        if let last = lastModelLoad {
            let elapsed = checkNow.timeIntervalSince(last)
            if elapsed >= 0 && elapsed < Self.modelAppearDebounce { return }
        }
        loadModels(force: true, now: now, using: executor)
    }

    func loadModels(force: Bool = false, now: Date? = nil, using executor: RemoteExecutor = defaultExecutor) {
        if !force && uitestCatalogInjected { return }
        if modelDiscovery == .loading {
            if force && !inFlightForce {
                pendingForceRefresh = true
                pendingForceStamp = now
            }
            return
        }
        let checkNow = now ?? Date()
        if !force && modelDiscovery == .loaded {
            guard let last = lastModelLoad else { return }
            let elapsed = checkNow.timeIntervalSince(last)
            guard elapsed < 0 || elapsed >= Self.modelRefreshTTL else { return }
        }
        let hadLoaded = modelDiscovery == .loaded || lastModelLoad != nil
        inFlightForce = force
        pendingForceRefresh = false
        pendingForceStamp = nil
        modelDiscovery = .loading
        runModelDiscovery(force: force, hadLoaded: hadLoaded, stamped: now, using: executor)
    }

    private func runModelDiscovery(force: Bool, hadLoaded: Bool, stamped: Date?, using executor: RemoteExecutor) {
        let cmd = force ? "\(py)/harness.py models --refresh" : "\(py)/harness.py models"
        executor.run(cmd) { [weak self] result in
            if force && result.exitCode == 2 {
                // Older remote hosts don't recognize `models --refresh`; fall back to cached `models`.
                DispatchQueue.main.async {
                    self?.runModelDiscovery(force: false, hadLoaded: hadLoaded, stamped: stamped, using: executor)
                }
                return
            }
            let (parsed, sources) = Self.parseModelRows(result)
            DispatchQueue.main.async {
                guard let self else { return }
                self.inFlightForce = false
                if !parsed.isEmpty {
                    self.lastModelLoad = stamped ?? Date()
                    self.modelDiscovery = .loaded
                    self.modelSources = sources
                    self.availableModels = parsed
                } else {
                    self.modelDiscovery = hadLoaded ? .loaded : .failed
                }
                if self.pendingForceRefresh {
                    let queuedStamp = self.pendingForceStamp
                    self.pendingForceRefresh = false
                    self.pendingForceStamp = nil
                    self.loadModels(force: true, now: queuedStamp, using: executor)
                }
            }
        }
    }

    private static func parseModelRows(_ result: RPCResult) -> ([(String, String)], [String: String]) {
        guard result.succeeded, let rows = result.jsonArray() else { return ([], [:]) }
        let sources = rows.reduce(into: [String: String]()) { map, row in
            if let id = row["id"] as? String { map[id] = row["source"] as? String }
        }
        let parsed: [(String, String)] = rows.compactMap { r in
            guard let id = r["id"] as? String, !id.isEmpty, let name = r["name"] as? String, !name.isEmpty else { return nil }
            return (name, id)
        }
        return (parsed, sources)
    }

    func modelName(for id: String) -> String {
        availableModels.first { $0.1 == id }?.0 ?? models.first { $0.1 == id }?.0 ?? id
    }

    init() {}
}
