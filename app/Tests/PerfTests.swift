import AppKit
import CoreAudio
import Foundation
import SwiftUI
import WebKit

// MARK: performance, caching, delta-stream, batching & cancellation unit tests

/// Deterministic offline unit tests for Phase 2 Swift performance improvements:
/// - `DashStreamState` (`GREENLIGHT_STREAM_DELTA=1`: full, heartbeat, partial delta, thumbs hydration/eviction, resync fallback)
/// - `TermFeedBatcher` (0ms idle echo, burst coalescing, max-byte flush, per-pane & per-webview clear)
/// - `SshMux.rpcArgs` (ControlMaster RPC argument shape)
/// - `sshHosts(configPath:)` mtime/ino/size cache hit & invalidation
/// - `PaletteModel.reset()` single-recompute guarantee + ASCII/Unicode fuzzy parity + single-pass group sorting
/// - `WSReader` cursor-based decoding & compaction + `wsFrame` masking round-trip
/// - `Core` cached `question(for:)` parity, revision counters (`questionsRev`/`approvalsRev`), and `ChromeLook` sync
/// - `App` cancelable RPC monotonic per-key token ordering & superseding cancellation
/// - `md(_:)` and `GreenlightMark.image(_:size:)` caching parity
func runPerfOfflineUnitTests(check: (String, Bool) -> Void) {
    // 1. DashStreamState: full snapshot -> heartbeat -> partial delta with omitted thumbs -> seq gap & missing hash resync -> cache eviction
    do {
        var st = DashStreamState()
        let thumbsPayload: [[String: Any]] = [["name": "dark.png", "data": "data:image/png;base64,AAAA"]]
        let fullFrame: [String: Any] = [
            "kind": "full",
            "seq": 1,
            "rev": "r1",
            "basement_rev": "b1",
            "ts": 100.0,
            "pucks": [[
                "name": "ws-a",
                "state": "needs",
                "mr": ["ref": "!1", "verify": ["thumbs_hash": "h1", "thumbs": thumbsPayload]],
            ]],
            "basement": ["trees": [["path": "/w/a", "branch": "main"]], "ts": 100.0],
        ]
        var fullOk = false
        if case let .update(snap, basement, snapChanged, basementChanged, basementFresh, _) = st.apply(fullFrame) {
            fullOk = snapChanged && basementChanged && basementFresh && snap != nil && basement != nil && st.lastSeq == 1
        }
        check("perf: DashStreamState applies initial full frame and tracks seq/rev", fullOk)

        // Heartbeat: seq == prev + 1, does not emit full update, propagates usage/hostMetrics/pane_events
        let hbFrame: [String: Any] = [
            "kind": "heartbeat",
            "seq": 2,
            "rev": 1,
            "basement_rev": 1,
            "ts": 105.0,
            "usage": [["agent": "claude", "pct": 42]],
            "hostMetrics": ["level": "ok", "cpu": ["pct": 12.0]],
            "pane_events": [["op": "split", "id": "p1"]],
        ]
        var hbOk = false
        if case let .heartbeat(usage, hm, pe, basementFresh) = st.apply(hbFrame) {
            hbOk = st.lastSeq == 2 && st.lastRev == "1" && st.lastBasementRev == "1"
                && basementFresh && usage?.count == 1 && hm != nil && pe?.count == 1
                && (st.lastSnap?["ts"] as? Double) == 105.0
                && (st.lastBasement?["ts"] as? Double) == 105.0
        }
        check("perf: DashStreamState heartbeat skips full rebuild while updating usage/hostMetrics/pane_events and int revs", hbOk)

        // Delta: omits `thumbs` (carries `thumbs_hash: "h1"`) and omits `basement`; hydrates thumbs and forwards top-level pane_events
        let deltaFrame: [String: Any] = [
            "kind": "delta",
            "seq": 3,
            "base_seq": 2,
            "rev": 2,
            "basement_rev": 1,
            "ts": 110.0,
            "scan_error": NSNull(),
            "pane_events": [["op": "split", "id": "p2"]],
            "pucks": [[
                "name": "ws-a",
                "state": "working",
                "mr": ["ref": "!1", "verify": ["thumbs_hash": "h1"]],
            ]],
        ]
        var deltaOk = false
        if case let .update(snap, basement, snapChanged, basementChanged, basementFresh, pe) = st.apply(deltaFrame) {
            let pucks = snap?["pucks"] as? [[String: Any]]
            let mr = pucks?.first?["mr"] as? [String: Any]
            let verify = mr?["verify"] as? [String: Any]
            let hydrated = verify?["thumbs"] as? [[String: Any]]
            deltaOk = snapChanged && !basementChanged && basementFresh && basement == nil && st.lastSeq == 3
                && st.lastRev == "2" && pe?.count == 1
                && pucks?.first?["state"] as? String == "working"
                && hydrated?.first?["name"] as? String == "dark.png"
        }
        check("perf: DashStreamState delta merges changed half, hydrates omitted thumbs, and preserves top-level pane_events", deltaOk)

        var retake = st
        _ = retake.apply(["kind": "delta", "seq": 4, "base_seq": 3, "ts": 115.0, "rev": 3,
                          "usage": [["pct": 19]], "hostMetrics": NSNull()])
        let restored = streamTreesToRetake(retake.lastBasement, fetched: true, fresh: true, listedAt: 114.0)
        check("perf: restoring the sidebar on a board-only delta keeps clocks and meters current",
              (st.lastBasement?["ts"] as? Double) == 110.0 && st.lastBasement?["hostMetrics"] != nil
                && (restored?["ts"] as? Double) == 115.0 && restored?["hostMetrics"] == nil
                && (restored?["usage"] as? [[String: Int]])?.first?["pct"] == 19
                && (restored?["trees"] as? [[String: Any]])?.first?["path"] as? String == "/w/a")

        // max_concurrent_agents survives mergeSnapshots and updates/clears across DashStreamState delta frames
        var capStream = DashStreamState()
        _ = capStream.apply(["kind": "full", "seq": 1, "rev": "c1", "ts": 100.0, "pucks": [], "max_concurrent_agents": 4])
        let capFull = (capStream.lastSnap?["max_concurrent_agents"] as? Int) == 4
        _ = capStream.apply(["kind": "delta", "seq": 2, "base_seq": 1, "rev": "c2", "ts": 105.0, "max_concurrent_agents": 6])
        let capUpdated = (capStream.lastSnap?["max_concurrent_agents"] as? Int) == 6
        _ = capStream.apply(["kind": "delta", "seq": 3, "base_seq": 2, "rev": "c3", "ts": 110.0, "max_concurrent_agents": NSNull()])
        let capCleared = capStream.lastSnap?["max_concurrent_agents"] == nil
        let mergedCap = mergeSnapshots(
            ["ts": 100, "scanned": 90, "pucks": [], "trees": [], "max_concurrent_agents": 5],
            ["ts": 100, "scanned": 90, "pucks": [], "trees": [], "max_concurrent_agents": 2],
            primaryHost: "srv", secondaryHost: "local"
        )
        let mergedFallbackCap = mergeSnapshots(
            ["ts": 100, "scanned": 90, "pucks": [], "trees": []],
            ["ts": 100, "scanned": 90, "pucks": [], "trees": [], "max_concurrent_agents": 3],
            primaryHost: "srv", secondaryHost: "local"
        )
        check("perf: max_concurrent_agents flows through DashStreamState deltas and mergeSnapshots",
              capFull && capUpdated && capCleared
                && (mergedCap?["max_concurrent_agents"] as? Int) == 7
                && (mergedFallbackCap?["max_concurrent_agents"] as? Int) == 3)

        var landed = DashStreamState()
        _ = landed.apply(["kind": "full", "seq": 1, "rev": "m1", "ts": 100.0, "pucks": []])
        _ = landed.apply(["kind": "delta", "seq": 2, "base_seq": 1, "rev": "m2", "ts": 105.0, "merged": [["name": "a"]]])
        let landedSet = (landed.lastSnap?["merged"] as? [[String: Any]])?.first?["name"] as? String == "a"
        _ = landed.apply(["kind": "delta", "seq": 3, "base_seq": 2, "rev": "m3", "ts": 110.0, "merged": NSNull()])
        check("perf: Runway's merged changes arrive, and go, in a delta frame", landedSet && landed.lastSnap?["merged"] == nil)
        _ = landed.apply(["kind": "delta", "seq": 4, "base_seq": 3, "rev": "m4", "ts": 115.0, "asked": [["id": "t1"]], "asked_rev": 1])
        let askedSet = (landed.lastSnap?["asked"] as? [[String: Any]])?.first?["id"] as? String == "t1"
            && (landed.lastSnap?["asked_rev"] as? Int) == 1
        _ = landed.apply(["kind": "delta", "seq": 5, "base_seq": 4, "rev": "m5", "ts": 120.0, "asked": NSNull(), "asked_rev": 2])
        check("perf: what you asked to be told arrives, and goes, in a delta frame with asked_rev",
              askedSet && landed.lastSnap?["asked"] == nil && (landed.lastSnap?["asked_rev"] as? Int) == 2)

        // Sequence gap on heartbeat or delta must trigger resyncNeeded
        let gapHb: [String: Any] = ["kind": "heartbeat", "seq": 9, "rev": "r2"]
        let gapDelta: [String: Any] = ["kind": "delta", "seq": 5, "base_seq": 4, "pucks": []]
        var gapOk = false
        if case .resyncNeeded = st.apply(gapHb), case .resyncNeeded = st.apply(gapDelta) { gapOk = true }
        check("perf: DashStreamState requests resync on heartbeat or delta sequence gap", gapOk)
        var boundary = DashStreamState()
        _ = boundary.apply(["kind": "full", "seq": Int.max, "pucks": []])
        var boundaryOk = false
        if case .resyncNeeded = boundary.apply(["kind": "heartbeat", "seq": 1]),
           case .resyncNeeded = st.apply(["kind": "delta", "base_seq": 3, "seq": 7, "pucks": []]) {
            boundaryOk = st.lastSeq == 3 && boundary.lastSeq == Int.max
        }
        check("perf: sequence overflow and a gap with a valid base do not advance the stream", boundaryOk)

        // Unknown thumbs_hash in delta must trigger resyncNeeded
        let missingHashDelta: [String: Any] = [
            "kind": "delta",
            "seq": 4,
            "base_seq": 3,
            "pucks": [[
                "name": "ws-a",
                "mr": ["verify": ["thumbs_hash": "never-seen"]],
            ]],
        ]
        var missingHashOk = false
        if case .resyncNeeded = st.apply(missingHashDelta) { missingHashOk = true }
        check("perf: DashStreamState requests resync on unknown thumbs_hash", missingHashOk)

        // Legacy full frame (no `kind` / no `seq`) stays 100% backward compatible
        // A bad delta can follow a good one inside the resync throttle. Neither half nor the cache may leak through.
        var transaction = DashStreamState()
        _ = transaction.apply(fullFrame)
        var bad = missingHashDelta
        bad["base_seq"] = 1
        bad["seq"] = 2
        bad["basement"] = ["trees": [], "marker": "untrusted"]
        let partial = ["mr": ["verify": ["thumbs_hash": "partial", "thumbs": thumbsPayload]]] as [String: Any]
        bad["pucks"] = [partial] + (bad["pucks"] as? [[String: Any]] ?? [])
        var rejected = false
        if case .resyncNeeded = transaction.apply(bad) { rejected = true }
        var isolated = false
        let retry: [String: Any] = ["kind": "delta", "base_seq": 1, "seq": 2,
                                    "pucks": [["mr": ["verify": ["thumbs_hash": "partial"]]]]]
        if case .resyncNeeded = transaction.apply(retry) { isolated = true }
        check("perf: a rejected delta commits neither a sidebar nor a partial thumbnail cache",
              rejected && isolated && transaction.lastSeq == 1 && transaction.lastBasement?["marker"] == nil)

        var legacy = DashStreamState()
        let legacyFrame: [String: Any] = [
            "ts": 200.0,
            "pucks": [["name": "old-ws"]],
            "basement": ["trees": []],
        ]
        var legacyOk = false
        if case let .update(snap, basement, snapChanged, basementChanged, basementFresh, _) = legacy.apply(legacyFrame) {
            legacyOk = snapChanged && basementChanged && basementFresh && snap != nil && basement != nil
        }
        check("perf: DashStreamState remains backward-compatible with legacy full frames without kind/seq", legacyOk)

        // Error frame, full frame without basement, and heartbeat/delta with basement_error:true must NOT mark basement fresh
        var errNoBasementOk = false
        if case let .error(_, errBasement) = st.apply(["error": "trees_payload failed"]) {
            errNoBasementOk = (errBasement == nil)
        }
        var errWithBasementOk = false
        if case let .error(_, errBasement) = st.apply(["error": "partial", "basement": ["trees": [], "ts": 120.0]]) {
            errWithBasementOk = (errBasement != nil)
        }
        var fullNoBasementOk = false
        if case let .update(_, basement, snapChanged, basementChanged, basementFresh, _) = legacy.apply(["ts": 205.0, "pucks": [["name": "old-ws"]]]) {
            fullNoBasementOk = snapChanged && !basementChanged && !basementFresh && basement == nil
        }
        var hbBasementErrOk = false
        if case let .heartbeat(_, _, _, basementFresh) = st.apply(["kind": "heartbeat", "seq": 4, "rev": 2, "basement_rev": 1, "basement_error": true]) {
            hbBasementErrOk = !basementFresh
        }
        var deltaBasementErrOk = false
        if case let .update(_, _, snapChanged, basementChanged, basementFresh, _) = st.apply([
            "kind": "delta", "seq": 5, "base_seq": 4, "rev": 3, "basement_rev": 1, "basement_error": true, "pucks": [["name": "ws-a"]],
        ]) {
            deltaBasementErrOk = snapChanged && !basementChanged && !basementFresh
        }
        check("perf: DashStreamState error/full frames without basement and basement_error frames never claim basementFresh",
              errNoBasementOk && errWithBasementOk && fullNoBasementOk && hbBasementErrOk && deltaBasementErrOk)

        // App.dashFrame end-to-end: error/full frames without basement and basement_error frames leave streamTreesAt stale,
        // while delta top-level pane_events are delivered to paneReplay.
        let streamApp = App()
        let firstLine = #"{"kind":"full","seq":1,"rev":1,"basement_rev":1,"ts":100,"pucks":[{"name":"ws-a"}],"basement":{"trees":[{"path":"/w/a"}],"ts":100,"pane_events":[{"op":"split","ts":9999999999999}]}}"#
        streamApp.dashFrame(firstLine, server: true)
        let staleDate = Date(timeIntervalSinceNow: -120)
        streamApp.streamTreesAt = staleDate
        // Drain held pane_events from initial frame
        _ = streamApp.paneReplay.takeHeld(for: 0, open: Set([0]))
        // Send an error frame with NO basement, a heartbeat with basement_error:true, and a delta with basement_error:true
        streamApp.dashFrame(#"{"error":"scan failed"}"#, server: true)
        let afterErrAt = streamApp.streamTreesAt
        streamApp.dashFrame(#"{"kind":"heartbeat","seq":2,"rev":1,"basement_rev":1,"basement_error":true,"ts":105}"#, server: true)
        let afterHbErrAt = streamApp.streamTreesAt
        check("perf: heartbeat invalidates encoded replay and keeps fresh complete state",
              streamApp.dashSnapJSON == nil && streamApp.dashSnapObj?["ts"] as? Int == 105 &&
              (streamApp.dashSnapObj?["pucks"] as? [[String: Any]])?.first?["name"] as? String == "ws-a")
        let clocks = mergedDashboardMetadata(["ts": 100, "rev": "a:1", "pucks": [["name": "a"]]],
                                             ["ts": 105, "rev": "b:2"], primaryHost: "remote", secondaryHost: "local")
        let heartbeatClocks = clocks["halves"] as? [[String: Any]]
        check("perf: merged heartbeat retains independent host clocks without rows",
              clocks["pucks"] == nil && clocks["trees"] == nil && clocks["ts"] as? Int == 105 &&
              heartbeatClocks?.compactMap { $0["ts"] as? Int } == [100, 105] && heartbeatClocks?.compactMap { $0["rev"] as? String } == ["a:1", "b:2"])
        streamApp.dashFrame(#"{"kind":"delta","seq":3,"base_seq":2,"rev":2,"basement_rev":1,"basement_error":true,"ts":110,"pucks":[{"name":"ws-a"}]}"#, server: true)
        let afterDeltaErrAt = streamApp.streamTreesAt
        // None of those may have re-held old pane_events for a new window
        let replayedEvents = streamApp.paneReplay.takeHeld(for: 1, open: Set([0, 1]))
        // Now a normal delta with top-level pane_events (basement unchanged) MUST deliver the event and refresh streamTreesAt
        streamApp.dashFrame(#"{"kind":"delta","seq":4,"base_seq":3,"rev":3,"basement_rev":1,"ts":115,"pucks":[{"name":"ws-a"}],"pane_events":[{"op":"split","id":"p-delta","ts":9999999999999}]}"#, server: true)
        let deltaEvents = streamApp.paneReplay.takeHeld(for: 2, open: Set([0, 1, 2]))
        let deltaDelivered = deltaEvents.count == 1 && (deltaEvents.first?["id"] as? String) == "p-delta"
            && streamApp.streamTreesAt > staleDate
        check("perf: App.dashFrame honors basement_error/missing basement without replaying events and delivers delta pane_events",
              afterErrAt == staleDate && afterHbErrAt == staleDate && afterDeltaErrAt == staleDate && replayedEvents.isEmpty && deltaDelivered)
        streamApp.dashFrame(#"{"kind":"delta","seq":5,"base_seq":4,"rev":3,"basement_rev":2,"ts":120,"usage":[{"used":7}],"hostMetrics":null,"basement":{"ts":120,"trees":[{"path":"/w/b"}]}}"#, server: true)
        check("perf: sidebar-only delta updates clocks and meters without rebuilding the board",
              streamApp.dashSnapJSON == nil && streamApp.dashSnapObj?["ts"] as? Int == 120 &&
              streamApp.dashSnapObj?["hostMetrics"] == nil &&
              (streamApp.dashSnapObj?["usage"] as? [[String: Any]])?.first?["used"] as? Int == 7 &&
              (streamApp.dashSnapObj?["pucks"] as? [[String: Any]])?.first?["name"] as? String == "ws-a" &&
              (streamApp.serverTreesObj?["trees"] as? [[String: Any]])?.first?["path"] as? String == "/w/b")

        // A one-off trees fetch that failed (listOk false) or answered while the stream only heartbeats: the next frame that says
        // its listing is unchanged puts the stream's listing back, unless the fetch listed after that frame (a new worktree).
        let rApp = App()
        rApp.dashFrame(#"{"kind":"full","seq":1,"rev":1,"basement_rev":1,"ts":100,"pucks":[],"basement":{"trees":[{"path":"/w/a"}],"listOk":true,"listedAt":100}}"#, server: true)
        rApp.serverTreesObj = afterFetch(rApp.serverTreesObj, got: nil, frameNewer: false)  // what fetchServerTrees does on a failed fetch
        rApp.serverTreesFetched = true
        let staled = rApp.serverTreesObj?["listOk"] as? Bool == false
        rApp.dashFrame(#"{"kind":"heartbeat","seq":2,"rev":1,"basement_rev":1,"ts":105,"listedAt":105}"#, server: true)
        let healed = rApp.serverTreesObj?["listOk"] as? Bool == true && (rApp.serverTreesObj?["trees"] as? [Any])?.count == 1 && !rApp.serverTreesFetched
        let newer: [String: Any] = ["trees": [["path": "/w/a"], ["path": "/w/b"]], "listOk": true, "listedAt": 112]
        rApp.serverTreesObj = afterFetch(rApp.serverTreesObj, got: newer, frameNewer: false)
        rApp.serverTreesFetched = true
        rApp.dashFrame(#"{"kind":"heartbeat","seq":3,"rev":1,"basement_rev":1,"ts":112,"listedAt":110}"#, server: true)
        let keptNewer = (rApp.serverTreesObj?["trees"] as? [Any])?.count == 2 && rApp.serverTreesFetched
        rApp.dashFrame(#"{"kind":"delta","seq":4,"base_seq":3,"rev":2,"basement_rev":1,"ts":116,"listedAt":115,"pucks":[]}"#, server: true)
        let laterFrameWins = (rApp.serverTreesObj?["trees"] as? [Any])?.count == 1 && !rApp.serverTreesFetched
        check("perf: a stream frame with an unchanged listing undoes a stale one-off trees fetch, never a newer one",
              staled && healed && keptNewer && laterFrameWins)

        // Two hosts: each half carries its host's string rev, so the page skips a re-render while neither board changed;
        // an older dash.py's integer rev is left out (the page then compares the whole snapshot)
        let halvesSnap = mergeSnapshots(["ts": 10, "scanned": 10, "rev": "a1.f:3", "pucks": [], "trees": []],
                                        ["ts": 12, "scanned": 12, "rev": 7, "pucks": [], "trees": []],
                                        primaryHost: "devbox", secondaryHost: "local")
        let halves = halvesSnap?["halves"] as? [[String: Any]] ?? []
        check("perf: merged halves carry each host's string rev, never an integer one",
              halves.count == 2 && halves[0]["rev"] as? String == "a1.f:3" && halves[1]["rev"] == nil)

        // Bounded thumbsCache eviction past DashStreamState.thumbsCacheLimit (200)
        var evictSt = DashStreamState()
        let count = DashStreamState.thumbsCacheLimit + 5
        let manyPucks: [[String: Any]] = (0..<count).map { i in
            ["name": "ws-\(i)", "mr": ["verify": ["thumbs_hash": "hash-\(i)", "thumbs": [["i": i]]]]]
        }
        _ = evictSt.apply(["kind": "full", "seq": 1, "pucks": manyPucks])
        // Oldest hash ("hash-0") was evicted -> resyncNeeded; newest ("hash-\(count-1)") still hydrates
        let newestDelta: [String: Any] = [
            "kind": "delta", "seq": 2, "base_seq": 1,
            "pucks": [["name": "ws-last", "mr": ["verify": ["thumbs_hash": "hash-\(count - 1)"]]]],
        ]
        let oldestDelta: [String: Any] = [
            "kind": "delta", "seq": 3, "base_seq": 2,
            "pucks": [["name": "ws-0", "mr": ["verify": ["thumbs_hash": "hash-0"]]]],
        ]
        var evictOk = false
        if case .update = evictSt.apply(newestDelta), case .resyncNeeded = evictSt.apply(oldestDelta) {
            evictOk = true
        }
        check("perf: DashStreamState thumbsCache stays bounded at \(DashStreamState.thumbsCacheLimit) entries and evicts oldest", evictOk)

        // LRU: a hash still on the board (hydrated every frame) outlives any number of newer hashes
        var lruSt = DashStreamState()
        _ = lruSt.apply(["kind": "full", "seq": 1, "pucks": [["name": "keep", "mr": ["verify": ["thumbs_hash": "keep", "thumbs": [["k": 1]]]]]]])
        var lruOk = true
        for i in 0...DashStreamState.thumbsCacheLimit + 5 {
            let frame: [String: Any] = ["kind": "delta", "seq": i + 2, "base_seq": i + 1, "pucks": [
                ["name": "keep", "mr": ["verify": ["thumbs_hash": "keep"]]],
                ["name": "new-\(i)", "mr": ["verify": ["thumbs_hash": "new-\(i)", "thumbs": [["i": i]]]]],
            ]]
            if case .update = lruSt.apply(frame) { continue }
            lruOk = false
            break
        }
        check("perf: DashStreamState thumbsCache keeps a hash the board still shows (LRU, no forced resync)", lruOk)
    }

    // 2. TermFeedBatcher: immediate idle echo, burst coalescing, max-byte flush, per-pane clear
    do {
        let web = WKWebView(frame: .zero)
        let batcher = TermFeedBatcher()
        var clock: TimeInterval = 10.0
        var batches = [[(Int, String)]]()
        batcher.now = { clock }
        batcher.dispatch = { _, chunks, done in batches.append(chunks); done() }

        // A wide pane's idle key echo dispatches immediately even when it spans several KiB.
        let redraw = Data(repeating: 0x61, count: 4096).base64EncodedString()
        batcher.enqueue(web: web, tid: 1, b64: redraw)
        let immediateOk = batches.count == 1 && batches[0].count == 1 && batches[0][0].0 == 1 && batches[0][0].1 == redraw

        // Rapid burst within 2ms -> buffered, not immediately dispatched, coalesced on flush
        clock += 0.002
        batcher.enqueue(web: web, tid: 1, b64: "MQ==")
        batcher.enqueue(web: web, tid: 2, b64: "Mg==")
        batcher.enqueue(web: web, tid: 1, b64: "Mw==")
        let bufferedBeforeFlush = batches.count == 1
        // Clear pane 2 before flush -> pane 2 dropped, pane 1 preserved in order
        batcher.clear(web: web, tid: 2)
        batcher.flush(web: web)
        let coalescedOk = bufferedBeforeFlush && batches.count == 2
            && batches[1].count == 2 && batches[1][0].0 == 1 && batches[1][0].1 == "MQ=="
            && batches[1][1].0 == 1 && batches[1][1].1 == "Mw=="

        // Exceeding maxBatchB64Bytes triggers immediate flush without waiting for timer
        clock += 0.001
        let big = String(repeating: "A", count: TermFeedBatcher.maxBatchB64Bytes)
        batcher.enqueue(web: web, tid: 3, b64: big)
        let maxByteFlushOk = batches.count == 3 && batches[2].count == 1 && batches[2][0].0 == 3

        batcher.clear(web: web)
        check("perf: TermFeedBatcher flushes idle echoes immediately, coalesces bursts, honors per-pane clear, and flushes at byte cap",
              immediateOk && coalescedOk && maxByteFlushOk)
    }

    // 2b. TermFeedBatcher: one batch with the page at a time, a pane that gets ahead is paused, a silent page is found
    do {
        let web = WKWebView(frame: .zero)
        let batcher = TermFeedBatcher()
        var clock: TimeInterval = 10.0
        var batches = [[(Int, String)]](), answers = [() -> Void](), pauses = [String]()
        batcher.now = { clock }
        batcher.dispatch = { _, chunks, done in batches.append(chunks); answers.append(done) }
        batcher.onPause = { _, tid, on in pauses.append("\(tid)\(on ? "+" : "-")") }
        func answer() { if !answers.isEmpty { answers.removeFirst()() } }

        let chunk = String(repeating: "A", count: TermFeedBatcher.maxBatchB64Bytes)
        batcher.enqueue(web: web, tid: 2, b64: "Mg==")
        let n = TermFeedBatcher.pauseB64Bytes / chunk.count + 1
        for _ in 0..<n { batcher.enqueue(web: web, tid: 1, b64: chunk) }
        check("feed: a flood waits here, not in WebKit, and pauses only the pane that floods", batches.count == 1 && pauses == ["1+"])
        while batches.count < 3 && !answers.isEmpty { answer() }
        let stillPaused = pauses == ["1+"]
        while !answers.isEmpty { answer() }
        check("feed: each answer sends one more batch, all of it arrives, and the pane goes on once",
              stillPaused && batches.count == n + 1 && batches.dropFirst().allSatisfy { $0.count == 1 } && pauses == ["1+", "1-"])

        // Per-pane flush drains only the exiting pane without dumping or unpausing a flooding sibling
        clock += 1; batches = []; pauses = []
        batcher.enqueue(web: web, tid: 2, b64: "Mg==")
        for _ in 0..<n { batcher.enqueue(web: web, tid: 1, b64: chunk) }
        batcher.enqueue(web: web, tid: 2, b64: "Mg==")
        batcher.flush(web: web, tid: 2)
        let siblingIsolated = batches.count == 2 && batches[1].count == 1 && batches[1][0].0 == 2 && pauses == ["1+"]
        while !answers.isEmpty { answer() }
        check("feed: per-pane flush sends only the exiting pane and keeps a flooding sibling paused",
              siblingIsolated && batches.count == n + 2 && pauses == ["1+", "1-"])

        // Per-pane clear unpauses a closed paused pane while keeping siblings untouched
        clock += 1; batches = []; pauses = []
        batcher.enqueue(web: web, tid: 3, b64: "Mw==")
        for _ in 0..<n { batcher.enqueue(web: web, tid: 1, b64: chunk) }
        batcher.clear(web: web, tid: 1)
        let clearUnpaused = pauses == ["1+", "1-"]
        while !answers.isEmpty { answer() }
        check("feed: per-pane clear unpauses a closed paused pane", clearUnpaused && batches.count == 1)

        clock += 1; pauses = []
        batcher.enqueue(web: web, tid: 2, b64: "Mg==")
        for _ in 0..<n { batcher.enqueue(web: web, tid: 1, b64: chunk) }
        batcher.clear(web: web)
        let late = answers; answers = []; batches = []
        batcher.enqueue(web: web, tid: 1, b64: chunk)
        batcher.enqueue(web: web, tid: 1, b64: chunk)
        late.forEach { $0() }
        check("feed: a reload lets a paused pane go on, and an answer from before it counts for nothing",
              pauses == ["1+", "1-"] && batches.count == 1)

        // Busy-page hang detection, idle-page hang detection, and silence reset when hidden/inactive
        let quiet = (0..<4).map { _ in batcher.silent(ticks: 3).count }
        while !answers.isEmpty { answer() }
        batches = []
        let idleQuiet = (0..<4).map { _ in batcher.silent(ticks: 3, watching: [web]).count }
        let sentIdleProbe = batches.count == 1 && batches[0].isEmpty
        while !answers.isEmpty { answer() }
        let after = (0..<9).map { _ in let r = batcher.silent(ticks: 3, watching: [web]).count; answer(); return r }
        // Hidden/inactive reset: 2 silent ticks, then hidden (watching: []) resets counter so return needs a full 3 ticks
        _ = batcher.silent(ticks: 3, watching: [web])  // probes idle page (inFlight=1)
        let beforeHide = [batcher.silent(ticks: 3, watching: [web]).count, batcher.silent(ticks: 3, watching: [web]).count]
        let whileHidden = batcher.silent(ticks: 3, watching: []).count
        let afterReturn = [batcher.silent(ticks: 3, watching: [web]).count, batcher.silent(ticks: 3, watching: [web]).count, batcher.silent(ticks: 3, watching: [web]).count]
        // Mid-interval resetSilent() (resign/sleep/wake between timer ticks) also requires a full 3 fresh ticks
        let beforeReset = [batcher.silent(ticks: 3, watching: [web]).count, batcher.silent(ticks: 3, watching: [web]).count]
        batcher.resetSilent()
        let afterReset = [batcher.silent(ticks: 3, watching: [web]).count, batcher.silent(ticks: 3, watching: [web]).count, batcher.silent(ticks: 3, watching: [web]).count]
        // A never-enqueued page (or one just cleared on reload) is still probed when passed in `watching`
        let freshWeb = WKWebView(frame: .zero)
        batches = []
        let freshQuiet = (0..<3).map { _ in batcher.silent(ticks: 2, watching: [freshWeb]).count }
        let freshProbed = batches.count == 1 && batches[0].isEmpty
        check("feed: silent detects busy, idle and fresh hung pages and resets across hidden/inactive/wake gaps",
              quiet == [0, 0, 0, 1] && idleQuiet == [0, 0, 0, 1] && sentIdleProbe && after.allSatisfy { $0 == 0 }
                && beforeHide == [0, 0] && whileHidden == 0 && afterReturn == [0, 0, 1]
                && beforeReset == [0, 0] && afterReset == [0, 0, 1]
                && freshQuiet == [0, 0, 1] && freshProbed)
    }

    // 2c. Real WKWebView.callJSTermFeedBatch(_:done:) and App pauseTermPane / checkTermPageHangs wiring
    MainActor.assumeIsolated {
        func pump(_ secs: Double, until done: () -> Bool) {
            let end = Date() + secs
            while !done(), Date() < end { RunLoop.main.run(until: Date() + 0.02) }
        }
        let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
        web.loadHTMLString("<!doctype html><script>window.got=[];window.term={feed:(t,d)=>got.push([t,d]),feedBatch:b=>got.push(...b)};window.ready=1;</script>", baseURL: nil)
        var loaded = false
        pump(5) {
            if !loaded { web.evaluateJavaScript("window.ready") { v, _ in if (v as? Int) == 1 { loaded = true } } }
            return loaded
        }
        var doneCount = 0
        web.callJSTermFeedBatch([]) { doneCount += 1 }
        web.callJSTermFeedBatch([(1, "!!!not-base64!!!")]) { doneCount += 1 }
        web.callJSTermFeedBatch([(1, "MQ==")]) { doneCount += 1 }
        web.callJSTermFeedBatch([(2, "Mg=="), (3, "Mw==")]) { doneCount += 1 }
        pump(5) { doneCount == 4 }
        var gotJSON: String?
        web.evaluateJavaScript("JSON.stringify(window.got)") { v, _ in gotJSON = v as? String }
        pump(5) { gotJSON != nil }
        check("feed: real callJSTermFeedBatch always invokes done (including empty/invalid probes) and delivers valid chunks",
              loaded && doneCount == 4 && gotJSON == #"[[1,"MQ=="],[2,"Mg=="],[3,"Mw=="]]"#)

        // Production App wiring: onPause routes to termBridge first, falls back to local Pty; checkTermPageHangs gates and falls back to reload
        let app = App()
        var bridgeMsgs = [[String: Any]]()
        app.termBridge.registerReadyBridgeForTesting(host: "local", primaryHost: "local") { bridgeMsgs.append($0) }
        _ = app.termBridge.open(id: "7:1", host: "local", session: "mc-p1", cwd: "/tmp", cols: 80, rows: 24, run: "", from: "",
                                hooks: TermBridgePool.PaneHooks(onOpened: { _ in }, onOutput: { _, _ in }, onExit: { _ in }))
        let win = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 100, height: 100), styleMask: [], backing: .buffered, defer: false)
        win.contentView = web
        app.termWins[7] = win
        let localPty = Pty(); localPty.start(cols: 80, rows: 24, cmd: "sleep 30")
        app.ptys["7:2"] = localPty
        bridgeMsgs = []
        app.pauseTermPane(web: web, tid: 1, on: true)
        app.pauseTermPane(web: web, tid: 1, on: false)
        app.pauseTermPane(web: web, tid: 2, on: true)
        let localPausedOn = localPty.paused
        app.pauseTermPane(web: web, tid: 2, on: false)
        let localPausedOff = !localPty.paused
        localPty.stop()
        app.termBridge.stopAll()
        let bridgePausedOk = bridgeMsgs.count == 2
            && bridgeMsgs[0]["op"] as? String == "pause" && bridgeMsgs[0]["id"] as? String == "7:1" && bridgeMsgs[0]["on"] as? Bool == true
            && bridgeMsgs[1]["op"] as? String == "pause" && bridgeMsgs[1]["id"] as? String == "7:1" && bridgeMsgs[1]["on"] as? Bool == false
        check("feed: App pauseTermPane routes bridged panes via termBridge and local panes via Pty",
              bridgePausedOk && localPausedOn && localPausedOff)

        var probes = 0, killed = [pid_t](), reloaded = 0
        app.termFeedBatcher.dispatch = { _, _, _ in probes += 1 }
        // Inactive / screen off / hidden window must neither probe nor restart
        app.checkTermPageHangs(ticks: 2, active: false, screenOn: true, isVisible: { _ in true }, webPid: { _ in 4242 }, killPid: { killed.append($0); return 0 }, reload: { _ in reloaded += 1 })
        app.checkTermPageHangs(ticks: 2, active: true, screenOn: false, isVisible: { _ in true }, webPid: { _ in 4242 }, killPid: { killed.append($0); return 0 }, reload: { _ in reloaded += 1 })
        app.checkTermPageHangs(ticks: 2, active: true, screenOn: true, isVisible: { _ in false }, webPid: { _ in 4242 }, killPid: { killed.append($0); return 0 }, reload: { _ in reloaded += 1 })
        let gatedQuiet = probes == 0 && killed.isEmpty && reloaded == 0
        // Visible hung page: valid PID + kill==0 kills without reload
        for _ in 0..<3 {
            app.checkTermPageHangs(ticks: 2, active: true, screenOn: true, isVisible: { _ in true }, webPid: { _ in 4242 }, killPid: { killed.append($0); return 0 }, reload: { _ in reloaded += 1 })
        }
        let killedOk = killed == [4242] && reloaded == 0
        // Failed kill (-1) or self-PID falls back to web.reload() and never kills self
        killed = []
        for _ in 0..<2 {
            app.checkTermPageHangs(ticks: 2, active: true, screenOn: true, isVisible: { _ in true }, webPid: { _ in 4242 }, killPid: { killed.append($0); return -1 }, reload: { _ in reloaded += 1 })
        }
        let failedKillReloaded = killed == [4242] && reloaded == 1
        killed = []
        for _ in 0..<2 {
            app.checkTermPageHangs(ticks: 2, active: true, screenOn: true, isVisible: { _ in true }, webPid: { _ in getpid() }, killPid: { killed.append($0); return 0 }, reload: { _ in reloaded += 1 })
        }
        let selfPidBlocked = killed.isEmpty && reloaded == 2
        app.termFeedBatcher.clear(web: web)
        check("feed: App checkTermPageHangs gates on visibility/screen/active and falls back to reload on kill failure or self-PID",
              gatedQuiet && killedOk && failedKillReloaded && selfPidBlocked)
    }

    // 3. SshMux.rpcArgs shape for ControlMaster RPC reuse
    do {
        let args = SshMux.rpcArgs(host: "devbox", sockPath: "/tmp/gl-mux.sock", devArgs: ["-p", "2222"], remoteCmd: "echo hi")
        let hasNoTty = args.contains("-T")
        let hasSock = args.contains("-S") && args.contains("/tmp/gl-mux.sock")
        let hasNoMaster = args.contains("ControlMaster=no") && args.contains("ControlPersist=no")
        let hasBatch = args.contains("BatchMode=yes")
        let endsWithHostCmd = args.suffix(3) == ["--", "devbox", "echo hi"]
        check("perf: SshMux.rpcArgs builds non-TTY ControlMaster-reusing ssh argv",
              hasNoTty && hasSock && hasNoMaster && hasBatch && endsWithHostCmd)
    }

    // 4. sshHosts(configPath:) stat-keyed cache hit & automatic invalidation on file update
    do {
        invalidateSshHostsCache()
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("gl-sshcache-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir); invalidateSshHostsCache() }
        let cfg = dir.appendingPathComponent("config")
        try? "Host alpha beta\nHost *.wild\n".write(to: cfg, atomically: true, encoding: .utf8)
        let first = sshHosts(configPath: cfg.path)
        let second = sshHosts(configPath: cfg.path)
        // Rewrite with different size & new inode (atomic write) -> must invalidate cache
        try? "Host alpha beta gamma\n".write(to: cfg, atomically: true, encoding: .utf8)
        let third = sshHosts(configPath: cfg.path)
        check("perf: sshHosts caches by file stat key and invalidates immediately on config change",
              first == ["alpha", "beta"] && second == ["alpha", "beta"] && third == ["alpha", "beta", "gamma"])
        // Include: a relative glob, a file that includes itself, quoted/escaped spaces, = syntax, mid-token #, comments, FIFO, multi-level globs
        let more = dir.appendingPathComponent("conf.d")
        let spaced = dir.appendingPathComponent("Work Hosts")
        let single = dir.appendingPathComponent("Single Hosts")
        let teamA = dir.appendingPathComponent("teams/a")
        let teamB = dir.appendingPathComponent("teams/b")
        for sub in [more, spaced, single, teamA] {
            try? FileManager.default.createDirectory(at: sub, withIntermediateDirectories: true)
        }
        _ = mkfifo(more.appendingPathComponent("pipe.conf").path, 0o600)
        try? "Host ignored\n".write(to: dir.appendingPathComponent("comment.conf"), atomically: true, encoding: .utf8)
        try? "Host spaced\n".write(to: spaced.appendingPathComponent("s.conf"), atomically: true, encoding: .utf8)
        try? "Host singled\n".write(to: single.appendingPathComponent("q.conf"), atomically: true, encoding: .utf8)
        try? "Host apostrophe\n".write(to: dir.appendingPathComponent("it's.conf"), atomically: true, encoding: .utf8)
        try? "Host bracketed\n".write(to: dir.appendingPathComponent("team[1].conf"), atomically: true, encoding: .utf8)
        try? "Host wrongglob\n".write(to: dir.appendingPathComponent("team1.conf"), atomically: true, encoding: .utf8)
        try? "Host escaped\n".write(to: dir.appendingPathComponent("a b.conf"), atomically: true, encoding: .utf8)
        try? "Host hashed\nHost web#1\n".write(to: dir.appendingPathComponent("team#1.conf"), atomically: true, encoding: .utf8)  // web#1 must stay whole and be filtered out, never truncated to "web"
        try? "Host =eqhost\n".write(to: dir.appendingPathComponent("eq.conf"), atomically: true, encoding: .utf8)
        try? "Host teamA1\n".write(to: teamA.appendingPathComponent("one.conf"), atomically: true, encoding: .utf8)
        try? """
            Include conf.d/*.conf "Work Hosts/*.conf" 'Single Hosts/*.conf' 'it\\'s.conf' 'team\\[1\\].conf' a\\ b.conf team#1.conf # comment.conf
            Include =eq.conf
            Include teams/*/*.conf
            Host alpha
            """.write(to: cfg, atomically: true, encoding: .utf8)
        try? "Include \"\(more.path)/a.conf\"\nHost devbox *.x # trailing\n".write(to: more.appendingPathComponent("a.conf"), atomically: true, encoding: .utf8)
        let included = sshHosts(configPath: cfg.path)
        try? "Host late\n".write(to: more.appendingPathComponent("b.conf"), atomically: true, encoding: .utf8)
        let afterFlat = sshHosts(configPath: cfg.path)
        try? "Host teamA2\n".write(to: teamA.appendingPathComponent("two.conf"), atomically: true, encoding: .utf8)
        let afterSubfile = sshHosts(configPath: cfg.path)
        try? FileManager.default.createDirectory(at: teamB, withIntermediateDirectories: true)
        try? "Host teamB1\n".write(to: teamB.appendingPathComponent("one.conf"), atomically: true, encoding: .utf8)
        let afterNewSubdir = sshHosts(configPath: cfg.path)
        check("sshHosts follows Include (quotes, escapes, =, mid-token #, comments, skips FIFO) and invalidates across nested globs",
              included == ["devbox", "spaced", "singled", "apostrophe", "bracketed", "escaped", "hashed", "eqhost", "teamA1", "alpha"]
              && afterFlat == ["devbox", "late", "spaced", "singled", "apostrophe", "bracketed", "escaped", "hashed", "eqhost", "teamA1", "alpha"]
              && afterSubfile == ["devbox", "late", "spaced", "singled", "apostrophe", "bracketed", "escaped", "hashed", "eqhost", "teamA1", "teamA2", "alpha"]
              && afterNewSubdir == ["devbox", "late", "spaced", "singled", "apostrophe", "bracketed", "escaped", "hashed", "eqhost", "teamA1", "teamA2", "teamB1", "alpha"])
    }

    // 5. PaletteModel.reset() single-recompute + ASCII/Unicode fuzzy parity + single-pass group sorting
    do {
        let a = PaletteItem(id: "a", kind: .host, group: "host", title: "devbox", subtitle: "", icon: "host",
                            statusLabel: nil, statusTone: nil, shortcut: "", sideNote: "",
                            searchFields: [PaletteField(label: "title", value: "devbox")], facts: [],
                            previewKind: "", previewTitle: "", previewText: "", previewIsCode: false,
                            target: .openHost(hostKey: "devbox", newSet: false, split: false), wsPath: "devbox",
                            mrURL: nil, mrRef: nil, ciPrompt: nil, centerName: nil, recency: 10)
        let b = PaletteItem(id: "b", kind: .tab, group: "tab", title: "Café Login", subtitle: "auth", icon: "terminal",
                            statusLabel: nil, statusTone: nil, shortcut: "", sideNote: "",
                            searchFields: [PaletteField(label: "title", value: "Café Login")], facts: [],
                            previewKind: "", previewTitle: "", previewText: "", previewIsCode: false,
                            target: .showTab(key: "1", split: false), wsPath: "/w/cafe",
                            mrURL: nil, mrRef: nil, ciPrompt: nil, centerName: nil, recency: 50)
        let c = PaletteItem(id: "c", kind: .tab, group: "tab", title: "Zeta", subtitle: "", icon: "terminal",
                            statusLabel: nil, statusTone: nil, shortcut: "", sideNote: "",
                            searchFields: [PaletteField(label: "title", value: "Zeta")], facts: [],
                            previewKind: "", previewTitle: "", previewText: "", previewIsCode: false,
                            target: .showTab(key: "2", split: false), wsPath: "/w/zeta",
                            mrURL: nil, mrRef: nil, ciPrompt: nil, centerName: nil, recency: 100)
        let model = PaletteModel()
        let before = model.recomputeCount
        model.reset(items: [a, b, c], actionsMode: false, showPreview: true)
        let singleRecompute = (model.recomputeCount - before) == 1
        // "tab" precedes "host" per PaletteBuilder.groupOrder, and within "tab" higher recency (c=100) precedes b=50
        let ids = model.ranked.map(\.item.id)
        let orderOk = ids == ["c", "b", "a"]
        // ASCII preLowered fast path matches default path exactly, and Unicode fallback matches "café"
        let f1 = paletteFuzzy("login", "fix-login")
        let f2 = paletteFuzzy("login", "fix-login", preLowered: true)
        let uni = paletteFuzzy("café", "Café Login")
        let fuzzyOk = f1 == f2 && f1 != nil && uni != nil && uni!.hits == [0, 1, 2, 3]
        check("perf: PaletteModel.reset recomputes once, preserves group+recency order, and keeps ASCII/Unicode fuzzy parity",
              singleRecompute && orderOk && fuzzyOk)
    }

    // 6. WSReader cursor decoding + compaction + wsFrame masking round-trip across varied payload lengths
    do {
        var reader = WSReader()
        let lengths = [0, 1, 3, 4, 7, 125, 126, 513]
        var stream = Data()
        for len in lengths {
            let payload = Data((0..<len).map { UInt8(($0 * 31 + 7) & 0xFF) })
            stream.append(wsFrame(0x2, payload, mask: [0x12, 0x34, 0x56, 0x78], fin: true))
        }
        // Feed in odd 13-byte slices to stress partial headers, masked frames, and cursor compaction
        var decoded = [Data]()
        var idx = 0
        while idx < stream.count {
            let end = min(stream.count, idx + 13)
            for msg in reader.feed(Data(stream[idx..<end])) {
                if case let .binary(d) = msg { decoded.append(d) }
            }
            idx = end
        }
        let roundTripOk = decoded.count == lengths.count && zip(lengths, decoded).allSatisfy { len, d in
            d == Data((0..<len).map { UInt8(($0 * 31 + 7) & 0xFF) })
        }
        check("perf: WSReader cursor decoding and wsFrame 4-byte XOR masking round-trip all payload sizes", roundTripOk && !reader.broken)
    }

    // 7. Core cached question(for:) lookup parity, revision counters, and ChromeLook synchronization
    do {
        let core = Core(session: -9901)
        let rev0 = core.questionsRev
        let q = Question(text: "Ship it?", options: ["Yes", "No"], ping: false, host: core.chatHost)
        let m = Msg(.greenlight, "Ship it?")
        m.options = ["Yes", "No"]
        core.questions = [q]
        core.msgs = [m]
        let foundByCache = core.question(for: m)?.id == q.id
        let revBumped = core.questionsRev > rev0
        let look0 = core.chromeLook.look
        core.look += 1
        let chromeSynced = core.chromeLook.look == look0 + 1
        try? FileManager.default.removeItem(at: core.transcriptFile)
        try? FileManager.default.removeItem(at: core.questionsURL)
        check("perf: Core caches question(for:) lookups, increments questionsRev, and syncs ChromeLook",
              foundByCache && revBumped && chromeSynced)
    }

    // 8. App cancelable RPC per-key monotonic token ordering (including transcript new vs older & per-path tree keys)
    do {
        let app = App()
        let tPage1 = app.beginCancelableRPC("1:page")
        let tStats1 = app.beginCancelableRPC("1:stats")
        // Starting an unrelated key ("1:stats") must NOT invalidate "1:page"
        let unrelatedSafe = app.isCurrentRPC("1:page", token: tPage1) && app.isCurrentRPC("1:stats", token: tStats1)
        // Superseding the same key invalidates the earlier token
        let tPage2 = app.beginCancelableRPC("1:page")
        let superseded = !app.isCurrentRPC("1:page", token: tPage1) && app.isCurrentRPC("1:page", token: tPage2)
        // Calling finishCancelableRPC before isCurrentRPC still reports current token as valid
        app.finishCancelableRPC("1:page", token: tPage2)
        let afterFinish = app.isCurrentRPC("1:page", token: tPage2)
        // Transcript newest-page poll and older-page cursor load use separate keys and never cancel each other
        let tNew = app.beginCancelableRPC("1:transcript:new")
        let tOlder = app.beginCancelableRPC("1:transcript:older:ws-a:ws-a:10")
        let transcriptSeparate = app.isCurrentRPC("1:transcript:new", token: tNew)
            && app.isCurrentRPC("1:transcript:older:ws-a:ws-a:10", token: tOlder)
        check("preview reads cannot supersede verification or service controls",
              cancelableTreeRead("preview", previewAction: "status") &&
              ["snap", "verify", "cancel", "open", "stop"].allSatisfy { !cancelableTreeRead("preview", previewAction: $0) })
        // Per-path tree keys: hovering/loading path B never cancels Delete/Diff for path A
        let tInfoA = app.beginCancelableRPC("term-tree:0:info:/w/a")
        let tInfoB = app.beginCancelableRPC("term-tree:0:info:/w/b")
        let tDiffA = app.beginCancelableRPC("1:tree:diff:/w/a")
        let tDiffB = app.beginCancelableRPC("1:tree:diff:/w/b")
        let perPathSeparate = app.isCurrentRPC("term-tree:0:info:/w/a", token: tInfoA)
            && app.isCurrentRPC("term-tree:0:info:/w/b", token: tInfoB)
            && app.isCurrentRPC("1:tree:diff:/w/a", token: tDiffA)
            && app.isCurrentRPC("1:tree:diff:/w/b", token: tDiffB)
        check("perf: cancelable RPC tokens stay isolated per key/path/cursor, invalidate superseded calls, and survive finish-before-check",
              unrelatedSafe && superseded && afterFinish && transcriptSeparate && perPathSeparate)
    }

    // 8b. Terminal layout writes land in order: a held (newer) save written on reload/quit lands after an older one still queued
    do {
        let app = App()
        app.termSaveImmediate = false
        let wid = 48_201
        let gate = DispatchSemaphore(value: 0)
        app.termSaveQ.async { gate.wait() }  // the queue is busy, so save A's write waits behind it
        app.saveTermState(wid: wid, state: ["v": "A"])
        let fireA = app.termSaveWork[wid]
        fireA?.perform()  // A's 0.15 s timer fires: its write is queued, not yet on disk
        fireA?.cancel()  // and never fires a second time from the real timer
        app.saveTermState(wid: wid, state: ["v": "B"])  // B is held
        DispatchQueue.global().asyncAfter(deadline: .now() + 0.05) { gate.signal() }
        let got = (app.termStateOnDisk(wid) as? [String: Any])?["v"] as? String
        try? FileManager.default.removeItem(at: app.termState(wid))
        check("perf: a held terminal layout write lands after an older queued one (got \(got ?? "nil"), want B)", got == "B")
    }

    // 9. App.tick() re-pushes bell & decisions when pushedBell/pushedDecisions are cleared on consecutive ticks
    do {
        let app = App()
        app.tick()
        let firstBell = app.pushedBell
        let firstDecisions = app.pushedDecisions
        // Simulate DashboardBridge `ready` / `answerPing` resetting pushedBell & pushedDecisions with unchanged questionsRev
        app.pushedBell = ""
        app.pushedDecisions = ""
        app.tick()
        let repushed = !firstBell.isEmpty && app.pushedBell == firstBell
            && !firstDecisions.isEmpty && app.pushedDecisions == firstDecisions
        // Repeat a second consecutive reset to ensure sig never latches
        app.pushedBell = ""
        app.pushedDecisions = ""
        app.tick()
        let repushedAgain = app.pushedBell == firstBell && app.pushedDecisions == firstDecisions
        app.timer?.invalidate()
        check("perf: App.tick always re-pushes mc.bell and mc.decisions after pushedBell/pushedDecisions reset",
              repushed && repushedAgain)
    }

    // 10. md(_:) and GreenlightMark.image caching parity + encodeJSONLiteral
    do {
        let s = "See **bold** and https://example.com/a/b"
        let a1 = md(s), a2 = md(s)
        let img1 = GreenlightMark.image(.idle, size: 18)
        let img2 = GreenlightMark.image(.idle, size: 18)
        let lit = encodeJSONLiteral(["ok": true, "n": 42])
        let deltaCmd = "\(pyCmd(on: "devbox", env: "GREENLIGHT_STREAM_DELTA=1"))/dash.py stream 5 --trees"
        let cmdOrderOk = deltaCmd.hasPrefix("GREENLIGHT_HOME=")
            && deltaCmd.contains("GREENLIGHT_TMUX_SOCKET=")
            && deltaCmd.contains("GREENLIGHT_STREAM_DELTA=1 python3 ")
            && deltaCmd.hasSuffix("dash.py stream 5 --trees")
        check("perf: md(_:) and GreenlightMark.image cache results cleanly, encodeJSONLiteral works, and pyCmd places extra env after GREENLIGHT_HOME/TMUX_SOCKET",
              a1 == a2 && img1 === img2 && lit != nil && lit!.text.contains("\"ok\":true") && cmdOrderOk)
    }

    // 11. The sidebar's trees: no fetch while a host's stream is live (a heartbeat's frame counts), a poke after an action, and the
    // fetch kept for a first load, a stream that's down or stale, and a poke no frame answered
    do {
        let now = Date(), ago = { (s: TimeInterval) in now.addingTimeInterval(-s) }
        let live = TreesHost(up: true, frameAt: ago(3), fetchAt: .distantPast)
        let liveOk = treesCall(.action, live, now: now) == .poke && treesCall(.visit, live, now: now) == .skip("live")
            && treesCall(.tick(every: 30), live, now: now) == .skip("live")
            && treesCall(.tick(every: 30), TreesHost(up: true, frameAt: ago(TreesPolicy.staleAfter - 0.5), fetchAt: .distantPast), now: now) == .skip("live")
        let stale = TreesHost(up: true, frameAt: ago(TreesPolicy.staleAfter + 1), fetchAt: ago(40))
        let down = TreesHost(up: false, frameAt: ago(2), fetchAt: ago(40))  // a frame 2 s ago, but the stream has ended: no more come
        let fallbackOk = treesCall(.action, stale, now: now) == .fetch("stale") && treesCall(.action, down, now: now) == .fetch("down")
            && treesCall(.tick(every: 30), stale, now: now) == .skip("fresh")  // the tick's fallback counts from the last frame or fetch
            && treesCall(.tick(every: 30), TreesHost(up: true, frameAt: ago(31), fetchAt: ago(40)), now: now) == .fetch("stale")
            && treesCall(.tick(every: 30), TreesHost(up: false, frameAt: .distantPast, fetchAt: ago(10)), now: now) == .skip("fresh")  // as before the stream: every 30 s
            && treesCall(.tick(every: .infinity), stale, now: now) == .skip("fresh")  // a dev copy with no window up: never
            && treesCall(.visit, stale, now: now) == .fetch("stale")
            && treesCall(.visit, TreesHost(up: false, frameAt: .distantPast, fetchAt: ago(2)), now: now) == .skip("fresh")
        let first = TreesHost(up: true, frameAt: .distantPast, fetchAt: ago(5), listed: false)
        var pending = first
        pending.firstRequestPending = true
        check("perf: startup ticks and visits share the pending first frame, while actions still refresh",
              treesCall(.tick(every: 30), pending, now: now) == .skip("waiting")
              && treesCall(.visit, pending, now: now) == .skip("waiting")
              && treesCall(.action, pending, now: now) == .fetch("first"))
        pending.firstRequestPending = false
        check("perf: an unanswered first frame falls back on either host",
              treesCall(.visit, pending, now: now) == .fetch("first")
              && treesCall(.visit, TreesHost(up: false, frameAt: .distantPast, fetchAt: .distantPast, listed: false), now: now) == .fetch("first"))
        let firstOk = treesCall(.tick(every: 30), first, now: now) == .skip("waiting")
            && treesCall(.tick(every: .infinity), TreesHost(up: true, frameAt: .distantPast, fetchAt: ago(11), listed: false), now: now) == .fetch("first")
            && treesCall(.visit, first, now: now) == .fetch("first") && treesCall(.action, first, now: now) == .fetch("first")
        // a host that never listed (an offline server) beside the other's list on show: the tick keeps to `every`, not firstRetry
        let unlisted = { (fetch: TimeInterval) in TreesHost(up: false, frameAt: .distantPast, fetchAt: ago(fetch), listed: false, shown: true) }
        let shownOk = treesCall(.tick(every: 30), unlisted(11), now: now) == .skip("fresh")
            && treesCall(.tick(every: 30), unlisted(31), now: now) == .fetch("down")
            && treesCall(.tick(every: .infinity), unlisted(3600), now: now) == .skip("fresh")  // no Basement page loaded: never
            && treesCall(.visit, unlisted(1), now: now) == .fetch("first") && treesCall(.action, unlisted(1), now: now) == .fetch("first")
        let unanswered = TreesHost(up: true, frameAt: ago(8), fetchAt: .distantPast, pokedAt: ago(TreesPolicy.pokeWait + 1))
        let pokeOk = treesCall(.tick(every: .infinity), unanswered, now: now) == .fetch("unanswered")
            && treesCall(.tick(every: 30), TreesHost(up: true, frameAt: ago(8), fetchAt: .distantPast, pokedAt: ago(2)), now: now) == .skip("live")  // not yet
            && treesCall(.tick(every: 30), TreesHost(up: true, frameAt: ago(1), fetchAt: .distantPast, pokedAt: ago(9)), now: now) == .skip("live")  // answered
            && treesCall(.tick(every: 30), TreesHost(up: true, frameAt: ago(12), fetchAt: ago(1), pokedAt: ago(9)), now: now) == .skip("live")  // fetched once
        let sideOk = treesSide(of: "local", macSide: true) == .mac && treesSide(of: "", macSide: true) == .mac
            && treesSide(of: "devbox", macSide: true) == .server && treesSide(of: "local", macSide: false) == .server
        let old = ago(60), new = ago(1)
        let freshOk = treesFresh(fetch: old, server: new, local: old, needsLocal: true, localFetch: new) == new  // the Mac's own fetch
            && treesFresh(fetch: old, server: new, local: old, needsLocal: true, localFetch: old) == old
            && treesFresh(fetch: new, server: old, local: old, needsLocal: true, localFetch: old) == old  // a server-only fetch: the Mac's still stale
        check("perf: treesCall fetches only for a first load, a stream down, stale or unanswered; a live stream is poked or left alone",
              liveOk && fallbackOk && firstOk && shownOk && pokeOk && sideOk && freshOk)

        // App: a heartbeat keeps the server's trees current; an action pokes the live stream (a line on its stdin, no fetch), and
        // fetches when there's no stream to poke; a poke no frame answers is fetched on the tick, once
        let saved = sshOverride
        defer { sshOverride = saved }
        var remotes = [String]()
        sshOverride = { remote, _, _, _, _ in remotes.append(remote); return Process() }  // never exits: the fetch stays in flight
        let app = App()
        app.dashFrame(#"{"kind":"full","seq":1,"rev":1,"basement_rev":1,"ts":100,"pucks":[],"basement":{"trees":[{"path":"/w/a"}],"ts":100}}"#, server: true)
        app.streamTreesAt = ago(60)
        app.dashFrame(#"{"kind":"heartbeat","seq":2,"rev":1,"basement_rev":1,"ts":105}"#, server: true)
        let heartbeatFresh = now.timeIntervalSince(app.streamTreesAt) < 5
        let cat = Process(), inPipe = Pipe(), outPipe = Pipe()
        cat.executableURL = URL(fileURLWithPath: "/bin/cat"); cat.standardInput = inPipe; cat.standardOutput = outPipe
        try? cat.run()
        app.dashProc = cat
        app.wantTrees(.action)
        let poked = outPipe.fileHandleForReading.readData(ofLength: 1) == Data([10])
        let pokedNoFetch = poked && remotes.isEmpty && app.treesProc == nil && now.timeIntervalSince(app.serverPokedAt) < 5
        app.wantTrees(.visit); app.wantTrees(.tick(every: 30))
        let liveNoFetch = remotes.isEmpty
        app.serverPokedAt = ago(TreesPolicy.pokeWait + 1); app.streamTreesAt = ago(TreesPolicy.pokeWait + 2)
        app.wantTrees(.tick(every: .infinity))
        let unansweredFetch = remotes.count == 1 && remotes.last?.hasSuffix("dash.py trees") == true
        // one in flight: the next ask is queued once (a fetch to come), then the same queued fetch (none new: the field's "busy")
        let queuedOnce = app.pushTrees(server: true, local: false).server && app.treesAgain && !app.pushTrees(server: true, local: false).server
            && remotes.count == 1
        app.treesAgain = false
        app.treesProc = nil
        app.wantTrees(.tick(every: .infinity))
        let fetchedOnce = remotes.count == 1
        cat.terminate(); cat.waitUntilExit()
        app.streamTreesAt = Date()
        app.wantTrees(.action)  // the stream ended: nothing to poke, a fetch
        let deadFetch = remotes.count == 2 && app.treesProc != nil
        app.treesProc = nil
        // a server that never listed (offline): the tick's 10 s retry only while the sidebar is empty, not beside a list on show
        app.serverTreesObj = nil; app.treesAt = ago(11); app.lastTreesObj = ["trees": []]
        app.wantTrees(.tick(every: .infinity), only: .server)
        let shownNoRetry = remotes.count == 2 && app.treesProc == nil
        app.lastTreesObj = nil
        app.wantTrees(.tick(every: .infinity), only: .server)
        let emptyRetry = remotes.count == 3 && app.treesProc != nil
        app.treesProc = nil
        app.timer?.invalidate()
        check("perf: App.wantTrees pokes a live stream after an action (no fetch), fetches an unanswered poke once and a dead stream",
              heartbeatFresh && pokedNoFetch && liveNoFetch && unansweredFetch && queuedOnce && fetchedOnce && deadFetch
              && shownNoRetry && emptyRetry)
    }

    do {
        // Quiet heartbeats still allow a newly free slot to start the next page in order.
        var queue = DashboardWork()
        let a: [String: Any] = ["name": "ws-a", "path": "/w/a", "sig": "a1", "built": false, "suggestion": NSNull()]
        let b: [String: Any] = ["name": "ws-b", "sig": "b1", "built": false, "suggestion": NSNull()]
        queue.replaceRows([a, b, ["name": "done", "sig": "d", "built": false, "state": "done"],
                           ["name": "unsafe;name", "sig": "x", "built": false]])
        let off = queue.startPages(limit: 0)
        let first = queue.startPages(limit: 1)
        let busy = queue.startPages(limit: 1)
        first.forEach { queue.finishPage($0) }
        let second = queue.startPages(limit: 2)
        second.forEach { queue.finishPage($0) }
        check("perf: page capacity, eligibility and signatures survive a quiet heartbeat",
              off.isEmpty && first.first?.path == "/w/a" && first.count == 1 && busy.isEmpty
                && second.map(\.name) == ["ws-b"] && queue.startPages(limit: 2).isEmpty)
        let changed = queue.shouldPublish(parallel: 2, force: false)
        let same = queue.shouldPublish(parallel: 2, force: false)
        let ready = queue.shouldPublish(parallel: 2, force: true)
        let resized = queue.shouldPublish(parallel: 1, force: false)
        check("perf: only a changed queue or new web view needs another builds message", changed && !same && ready && resized)

        let t = Date(timeIntervalSince1970: 1_000_000)
        _ = queue.suggesting.begin("ws-a")
        let pending = queue.dueSuggestions(now: t, limit: 2)
        _ = queue.suggesting.finish("ws-a")
        let next = queue.dueSuggestions(now: t, limit: 2)
        let due = queue.dueSuggestions(now: t.addingTimeInterval(suggestRetrySchedule[0]), limit: 2)
        check("perf: manual suggestions take capacity and retry clocks still advance",
              pending == ["ws-b"] && next == ["ws-a"] && due == ["ws-a", "ws-b"])
        var changedRow = b
        changedRow["sig"] = "b2"
        queue.replaceRows([changedRow])
        let page = queue.startPages(limit: 1)
        let newKey = queue.dueSuggestions(now: t)
        queue.replaceRows([])
        let cleared = queue.dueSuggestions(now: t.addingTimeInterval(suggestRetrySchedule[0]))
        check("perf: a changed signature opens a new attempt, and an empty board clears pending work",
              page.first?.signature == "b2" && newKey == ["ws-b"] && cleared.isEmpty)
    }
    // 9. backgroundSuggest: written under suggest_key (else sig), only for a step a card would show
    do {
        let base: [String: Any] = ["name": "ws-a", "sig": "s1", "suggest_key": "k1", "suggestion": NSNull(), "state": "raised",
                                   "agent": ["state": "done"], "advice": "", "moves": [Any]()]
        let with = { (k: String, v: Any) -> [String: Any] in var p = base; p[k] = v; return p }
        var old = base; old.removeValue(forKey: "suggest_key")
        let pick = backgroundSuggest(base)
        check("perf: backgroundSuggest keys a puck on suggest_key, an older host's on sig",
              pick?.name == "ws-a" && pick?.key == "k1" && backgroundSuggest(old)?.key == "s1")
        check("perf: backgroundSuggest skips a current suggestion, a done puck, a working or asking agent and a bad name",
              backgroundSuggest(with("suggestion", ["label": "x", "prompt": "y"])) == nil && backgroundSuggest(with("state", "done")) == nil
                && backgroundSuggest(with("agent", ["state": "working"])) == nil && backgroundSuggest(with("agent", ["state": "waiting"])) == nil
                && backgroundSuggest(with("name", "a b; rm")) == nil)
        var moved = with("moves", [["kind": "ci"]]); let movedPick = backgroundSuggest(moved)
        moved["advice"] = NSNull()
        check("perf: backgroundSuggest skips a puck whose move takes the button's place, unless the model writes its advice line",
              movedPick == nil && backgroundSuggest(moved)?.key == "k1")
    }
    do {
        var calls = SuggestFlights()
        let first = calls.begin("a"), joined = calls.begin("a", retry: "click"), passive = calls.begin("a")
        let other = calls.begin("b"), otherTicket = calls.finish("b"), ticket = calls.finish("a")
        check("suggest: one request per workspace and one explicit retry ticket per result",
              first && !joined && !passive && other && otherTicket.ticket.isEmpty && ticket.ticket == "click" && calls.count == 0)
        let started = calls.begin("a", retry: "first"), second = calls.begin("a", retry: "second")
        let result = calls.finish("a")
        check("suggest: tell displaced windows that their retry ended without permission to run",
              started && !second && result.ticket == "second" && result.displaced == ["first"])
    }
    // 10. suggestDue: a key not tried yet, or the same key again only after the retry wait (a failed run)
    do {
        let t0 = Date(timeIntervalSince1970: 1_000_000), tried = SuggestTry(key: "k1", at: t0)
        check("perf: suggestDue asks for a new key at once and retries the same key only after the first retry delay",
              suggestDue(nil, key: "k1", now: t0) && suggestDue(tried, key: "k2", now: t0.addingTimeInterval(1))
                && !suggestDue(tried, key: "k1", now: t0.addingTimeInterval(suggestRetrySchedule[0] - 1))
                && suggestDue(tried, key: "k1", now: t0.addingTimeInterval(suggestRetrySchedule[0])))
    }
    // 11. LocalTmux: binary resolution, shlex tokenization, direct-tmux argv, live server options-once & deaf guard (#201)
    do {
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("gl-localtmux-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmp) }

        // Binary resolution skips non-executable files & directories and finds the first executable `tmux` on PATH
        let d1 = tmp.appendingPathComponent("d1"), d2 = tmp.appendingPathComponent("d2")
        try? FileManager.default.createDirectory(at: d1.appendingPathComponent("tmux"), withIntermediateDirectories: true)
        try? FileManager.default.createDirectory(at: d2, withIntermediateDirectories: true)
        let fakeBin = d2.appendingPathComponent("tmux")
        try? "#!/bin/sh\n".write(to: fakeBin, atomically: true, encoding: .utf8)
        chmod(fakeBin.path, 0o755)
        let found = LocalTmux.findBinary(env: ["PATH": "\(d1.path):\(d2.path)"])
        check("perf: LocalTmux.findBinary skips directories and resolves executable tmux on PATH", found == fakeBin.path)

        // shlexSplit + splitTmuxCommands parses every App.tmuxOpts + paneRecorderHooks entry cleanly
        let allCmds = App.tmuxOpts + App.paneRecorderHooks(for: "local")
        let splitToks = LocalTmux.splitTmuxCommands(allCmds)
        let semiCount = splitToks.filter { $0 == ";" }.count
        check("perf: LocalTmux.splitTmuxCommands tokenizes all App.tmuxOpts and paneRecorderHooks",
              semiCount == allCmds.count && splitToks.contains("allow-passthrough") && splitToks.contains("mode-style"))

        // directSessionArgs execs tmux directly with -N (no /bin/sh, no repeated opts, never spawns rogue server) + tmux 3.7 cwd resilience
        let dirWithQuote = "/tmp/o'brien/ws#(x)"
        let dArgs = LocalTmux.directSessionArgs(socket: "gl-sock", session: "mc-abc123", cwd: dirWithQuote, shell: "/bin/zsh")
        let hasDirectFlags = Array(dArgs.prefix(8)) == ["-N", "-L", "gl-sock", "-f", "/dev/null", "new-session", "-A", "-s"]
            && dArgs.contains("GREENLIGHT_SESSION=mc-abc123")
            && dArgs.contains("GREENLIGHT_TMUX_SOCKET=gl-sock")
            && !dArgs.contains("start-server") && !dArgs.contains("status")
            && (dArgs.last?.contains("cd '/tmp/o'\\''brien/ws#(x)'") == true) && dArgs.contains("/tmp/o'brien/ws##(x)")
            && (dArgs.last?.contains("exec '/bin/zsh' -l") == true)
            && Array(dArgs.suffix(3).prefix(2)) == ["/bin/sh", "-c"]  // never a lone string, which tmux hands to $SHELL -c
        check("perf: LocalTmux.directSessionArgs builds direct tmux -N argv without shell wrapper or repeated server opts", hasDirectFlags)

        // containsTerminalInit distinguishes tmux ESC init from plain-text stderr failure
        let errB64 = Data("error connecting to /tmp/tmux (No such file)\n".utf8).base64EncodedString()
        let initB64 = Data("\u{1b}[?1000h\u{1b}[?1006h".utf8).base64EncodedString()
        check("perf: LocalTmux.containsTerminalInit rejects plain stderr and detects ESC terminal init",
              !LocalTmux.containsTerminalInit(base64: errB64) && LocalTmux.containsTerminalInit(base64: initB64))

        // runWithTimeout sends SIGKILL to a SIGTERM-ignoring process on timeout
        let tKill0 = Date()
        let sigkillRes = LocalTmux.runWithTimeout(exe: "/bin/sh", args: ["-c", "trap '' TERM; sleep 10"], env: Pty.ptyEnv(), timeout: 0.25)
        let sigkillElapsed = Date().timeIntervalSince(tKill0)
        check("perf: LocalTmux.runWithTimeout SIGKILLs SIGTERM-ignoring process promptly on timeout",
              sigkillRes.rc == -1 && sigkillElapsed < 2.5)

        // Pty.ptyEnv unsets TMUX so direct tmux execs never fail when Greenlight starts inside tmux
        let envCheck = Pty.ptyEnv()["TMUX"] == nil
        check("perf: Pty.ptyEnv unsets TMUX for direct tmux exec", envCheck)

        // Deaf server guard: ensure script exiting 3 marks server deaf, starts no tmux server, and stays deaf if ensure is skipped
        let deafScript = tmp.appendingPathComponent("deaf_ensure.py")
        try? "import sys\nsys.exit(3)\n".write(to: deafScript, atomically: true, encoding: .utf8)
        let pyBin = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"].first { FileManager.default.fileExists(atPath: $0) }
        if let realTmux = LocalTmux.findBinary(), let pyBin {
            let deafSock = "gl-deaf-test-\(getpid())"
            let ltDeaf = LocalTmux()
            let sigDeaf = LocalTmux.optsSignature(socket: deafSock, opts: ["set -g status off"], hooks: [])
            let okDeaf = ltDeaf.warmSync(socket: deafSock, opts: ["set -g status off"], hooks: [], sig: sigDeaf,
                                         ensureScript: deafScript.path, pyBin: pyBin, greenlightHome: tmp.path)
            // Re-running warmSync without ensure must NOT falsely clear serverDeaf
            let okAfterSkip = ltDeaf.warmSync(socket: deafSock, opts: ["set -g status off"], hooks: [], sig: sigDeaf,
                                              ensureScript: nil, pyBin: nil, greenlightHome: tmp.path)
            let serverCheck = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", deafSock, "list-sessions"], env: Pty.ptyEnv(), timeout: 3)
            // Direct -N args against missing socket must exit non-zero and never spawn a server
            let nRes = LocalTmux.runWithTimeout(exe: realTmux,
                                                args: LocalTmux.directSessionArgs(socket: deafSock, session: "mc-no-spawn", cwd: tmp.path, shell: "/bin/sh"),
                                                env: Pty.ptyEnv(), timeout: 3)
            let afterNCheck = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", deafSock, "list-sessions"], env: Pty.ptyEnv(), timeout: 3)
            check("perf: LocalTmux refuses deaf socket, preserves deaf flag without ensure, and -N never spawns a rogue server",
                  !okDeaf && !okAfterSkip && ltDeaf.isDeaf && ltDeaf.fastPathBinary(socket: deafSock, optsSig: sigDeaf) == nil
                    && serverCheck.rc != 0 && nRes.rc != 0 && afterNCheck.rc != 0)

            // Live scratch tmux server: warmSync configures options once onto a running server, hits fastPath while alive, invalidates on server exit
            let liveSock = "gl-live-test-\(getpid())"
            let ltLive = LocalTmux()
            let opts = App.tmuxOpts
            let sigLive = LocalTmux.optsSignature(socket: liveSock, opts: opts, hooks: [])
            // Empty socket: warmSync resolves tmux binary without leaving an empty server behind
            let coldOk = ltLive.warmSync(socket: liveSock, opts: opts, hooks: [], sig: sigLive,
                                         ensureScript: nil, pyBin: nil, greenlightHome: tmp.path)
            let coldCheck = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", liveSock, "list-panes", "-a"], env: Pty.ptyEnv(), timeout: 3)
            // Start one real session, then warmSync applies App.tmuxOpts once onto the live server
            _ = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", liveSock, "-f", "/dev/null", "new-session", "-d", "-s", "mc-seed", "/bin/sh"], env: Pty.ptyEnv(), timeout: 5)
            let okLive = ltLive.warmSync(socket: liveSock, opts: opts, hooks: [], sig: sigLive,
                                         ensureScript: nil, pyBin: nil, greenlightHome: tmp.path)
            let hitBefore = ltLive.fastPathBinary(socket: liveSock, optsSig: sigLive)
            let hitWrongSig = ltLive.fastPathBinary(socket: liveSock, optsSig: sigLive + "x")
            let modeStyle = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", liveSock, "show-option", "-gv", "mode-style"], env: Pty.ptyEnv(), timeout: 3)
            _ = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", liveSock, "kill-server"], env: Pty.ptyEnv(), timeout: 3)
            var hitAfterKill = ltLive.fastPathBinary(socket: liveSock, optsSig: sigLive)
            let killDeadline = Date().addingTimeInterval(2.0)
            while hitAfterKill != nil && Date() < killDeadline {
                usleep(20_000)
                hitAfterKill = ltLive.fastPathBinary(socket: liveSock, optsSig: sigLive)
            }
            check("perf: LocalTmux resolves binary without leaving empty server, configures live tmux opts once, and invalidates on exit",
                  !coldOk && coldCheck.rc != 0
                    && okLive && hitBefore == realTmux && hitWrongSig == nil
                    && modeStyle.stdout.contains("reverse") && hitAfterKill == nil)
        }
    }
    // 12. TermMetadataCache & sshHosts: off-main-thread cache + theme-file creation/override/edit invalidation (#201)
    do {
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("gl-termmeta-\(UUID().uuidString)")
        let gDir = tmp.appendingPathComponent(".config/ghostty")
        let tDir = gDir.appendingPathComponent("themes")
        let builtinDir = tmp.appendingPathComponent("builtin-themes")
        try? FileManager.default.createDirectory(at: tDir, withIntermediateDirectories: true)
        try? FileManager.default.createDirectory(at: builtinDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmp) }

        let themeFile = tDir.appendingPathComponent("MyTheme")
        let cfgFile = gDir.appendingPathComponent("config")
        // Config names lowercase `mytheme` before any file exists; verifies case-variant creation detection too
        try? "theme = mytheme\nfont-family = Menlo\n".write(to: cfgFile, atomically: true, encoding: .utf8)
        let cache = TermMetadataCache(builtinThemesDir: builtinDir.path)
        let beforeThemeCreated = cache.cachedGhosttyLook(home: tmp.path)
        let missingThemeOk = beforeThemeCreated["background"] == nil && beforeThemeCreated["font"] == "Menlo"

        // Ghostty takes a value quoted or not
        let quotedHome = tmp.appendingPathComponent("quoted"), quotedDir = quotedHome.appendingPathComponent(".config/ghostty")
        try? FileManager.default.createDirectory(at: quotedDir, withIntermediateDirectories: true)
        try? "font-family = \"JetBrains Mono\"\nbackground = \"#0a0b0c\"\n".write(to: quotedDir.appendingPathComponent("config"), atomically: true, encoding: .utf8)
        let quoted = TermMetadataCache.parseGhosttyLook(home: quotedHome.path, builtinThemesDir: builtinDir.path).val
        check("ghostty: quoted values are read without their quotes", quoted["font"] == "JetBrains Mono" && quoted["background"] == "#0a0b0c")

        // Creating a bundled theme first resolves from builtinDir
        usleep(20_000)
        try? "background = #010203\nforeground = #abcdef\n".write(to: builtinDir.appendingPathComponent("MyTheme"), atomically: true, encoding: .utf8)
        let fromBuiltin = cache.cachedGhosttyLook(home: tmp.path)
        let builtinOk = fromBuiltin["background"] == "#010203" && fromBuiltin["font"] == "Menlo"

        // Creating a user theme later shadows the bundled theme without editing config
        usleep(20_000)
        try? "background = #112233\nforeground = #ddeeff\n".write(to: themeFile, atomically: true, encoding: .utf8)
        let first = cache.cachedGhosttyLook(home: tmp.path)
        let firstOk = first["background"] == "#112233" && first["foreground"] == "#ddeeff" && first["font"] == "Menlo"

        // Mutate ONLY the referenced theme file (not config) and refresh off-main-thread
        usleep(20_000)
        try? "background = #445566\nforeground = #ffffff\n".write(to: themeFile, atomically: true, encoding: .utf8)
        let sem = DispatchSemaphore(value: 0)
        final class LookBox: @unchecked Sendable { var val: [String: String]? }
        let updated = LookBox()
        cache.refreshGhosttyLookAsync(home: tmp.path) { val in
            updated.val = val
            sem.signal()
        }
        _ = sem.wait(timeout: .now() + 3)
        let after = cache.cachedGhosttyLook(home: tmp.path)
        check("perf: TermMetadataCache detects case-variant creation, user override of bundled theme, and off-main edits",
              missingThemeOk && builtinOk && firstOk && updated.val?["background"] == "#445566" && after["background"] == "#445566")

        // sshHosts picks up in-app edits immediately via stat key and warmSshHostsAsync refreshes off-main-thread
        let sshCfg = tmp.appendingPathComponent("ssh_config")
        try? "Host alpha\n  HostName 10.0.0.1\n".write(to: sshCfg, atomically: true, encoding: .utf8)
        invalidateSshHostsCache()
        let h1 = sshHosts(configPath: sshCfg.path)
        usleep(20_000)
        try? "Host alpha\nHost beta\n".write(to: sshCfg, atomically: true, encoding: .utf8)
        let sem2 = DispatchSemaphore(value: 0)
        final class HostsBox: @unchecked Sendable { var val: [String]? }
        let refreshedHosts = HostsBox()
        warmSshHostsAsync(configPath: sshCfg.path) { hosts in
            refreshedHosts.val = hosts
            sem2.signal()
        }
        _ = sem2.wait(timeout: .now() + 3)
        let h2 = sshHosts(configPath: sshCfg.path)
        usleep(20_000)
        try? "Host alpha\nHost beta\nHost gamma\n".write(to: sshCfg, atomically: true, encoding: .utf8)
        let h3 = sshHosts(configPath: sshCfg.path)
        invalidateSshHostsCache()
        check("perf: sshHosts warms off-main-thread and reflects edits immediately without stale cache",
              h1 == ["alpha"] && refreshedHosts.val == ["alpha", "beta"] && h2 == ["alpha", "beta"] && h3 == ["alpha", "beta", "gamma"])
    }
    // 13. PreopenedPane & DirectTmuxGate: active tab leaf extraction, gate buffering/cap/handoff, live Pty buffer/cancel (#201 Tier 3)
    do {
        // DirectTmuxGate buffers pre-ESC chunks up to 4 KiB, flushes [TMUX_MARK] + held + ESC on first ESC, and preserves held chunks across handoff
        let gate = DirectTmuxGate()
        let pre1 = Data("pre1".utf8).base64EncodedString()
        let pre2 = Data("pre2".utf8).base64EncodedString()
        let oversized = String(repeating: "A", count: DirectTmuxGate.maxHeldBytes + 16)
        let escInit = Data("\u{1b}[?1000h".utf8).base64EncodedString()
        let after1 = Data("post".utf8).base64EncodedString()
        let r1 = gate.accept(pre1)
        let r2 = gate.accept(oversized)  // exceeds 4 KiB cap -> ignored without crashing
        let r3 = gate.accept(pre2)
        // Simulate handoff from PreopenedPane to openPane before ESC arrives
        let handoffPre = PreopenedPane(wid: 0, host: "local", session: "mc-gate001", ws: "/w/one", cols: 80, rows: 24, directGate: gate, pty: Pty())
        let adoptedGate = handoffPre.directGate
        let beforeAttach = adoptedGate?.attached == false
        let r4 = adoptedGate?.accept(escInit)
        let r5 = adoptedGate?.accept(after1)
        check("perf: DirectTmuxGate holds pre-ESC bytes with 4 KiB cap, preserves them across handoff, and flushes mark + held on ESC",
              r1 == nil && r2 == nil && r3 == nil && beforeAttach
                && adoptedGate?.attached == true
                && r4 == [LocalTmux.tmuxMarkBase64, pre1, pre2, escInit]
                && r5 == [after1])

        let saved: [String: Any] = [
            "cur": 1,
            "tabs": [
                ["ws": "/w/zero", "tree": ["s": "mc-zero0000"]],
                ["ws": "/w/one", "tree": ["col": false, "kids": [["s": "mc-first001"], ["s": "mc-second02"]]]],
            ],
        ]
        let pick = PreopenedPane.firstSavedPane(from: saved)
        let resumeSaved: [String: Any] = [
            "cur": 0,
            "tabs": [["ws": "/w/r", "tree": ["s": "mc-res0001", "agent": "claude"]]],
        ]
        let skipResume = PreopenedPane.firstSavedPane(from: resumeSaved)
        let pre = PreopenedPane(wid: 0, host: "local", session: "mc-first001", ws: "/w/one", cols: 80, rows: 24, directGate: DirectTmuxGate(), pty: Pty())
        let c1 = pre.appendChunk(LocalTmux.tmuxMarkBase64, realOutput: false)
        let c2 = pre.appendChunk("aGVsbG8=", realOutput: true)
        let beforeOverflow = pre.chunks.count == 2 && pre.gotRealOutput && !pre.overflowed && pre.host == "local"
        let huge = String(repeating: "A", count: PreopenedPane.maxBufferBytes + 16)
        let c3 = pre.appendChunk(huge, realOutput: true)
        // Real Pty pre-open + base64 buffering + clean cancelAndStop (verifies Pty.stop clears callbacks cleanly)
        let livePty = Pty()
        let livePre = PreopenedPane(wid: 9, host: "local", session: "mc-livepre1", ws: "/tmp", cols: 80, rows: 24, directGate: nil, pty: livePty)
        livePty.onOutputBase64 = { [weak livePre] b64 in livePre?.appendChunk(b64, realOutput: true) }
        livePty.start(cols: 80, rows: 24, exe: "/bin/sh", args: ["-c", "printf 'PREOPEN_OK\\n'; sleep 5"])
        let deadline = Date().addingTimeInterval(3.0)
        while !livePre.gotRealOutput && Date() < deadline {
            RunLoop.current.run(until: Date().addingTimeInterval(0.02))
        }
        let decoded = livePre.chunks.compactMap { Data(base64Encoded: $0) }.reduce(Data(), +)
        let sawOutput = String(decoding: decoded, as: UTF8.self).contains("PREOPEN_OK")
        livePre.cancelAndStop()
        check("perf: PreopenedPane extracts st.cur first leaf, buffers live Pty output safely, and enforces cap & clean stop",
              pick?.session == "mc-first001" && pick?.ws == "/w/one" && skipResume == nil
                && c1 && c2 && beforeOverflow && !c3 && pre.overflowed && pre.chunks.isEmpty
                && sawOutput && livePre.chunks.isEmpty && livePty.pid == 0 && livePty.onOutputBase64 == nil)
    }

    // 14. Visibility gating, stale stream restart/backoff, trees backoff, off-main publish, omitted thumbs,
    //     suggest backoff, standby/canvas eviction, warm shell replenishment, js_error ring buffer, and themeVars revision caching
    do {
        // 14a. Visibility gating policy + detached WKWebView + dirty marking on full/compact publishDashSnap & publishTrees
        let visPolicyOk =
            !DashboardStreamCoordinator.webVisible(hasWindow: false, windowVisible: true, occluded: false, screenOn: true, testMode: false)
            && !DashboardStreamCoordinator.webVisible(hasWindow: true, windowVisible: false, occluded: false, screenOn: true, testMode: false)
            && !DashboardStreamCoordinator.webVisible(hasWindow: true, windowVisible: true, occluded: true, screenOn: true, testMode: false)
            && !DashboardStreamCoordinator.webVisible(hasWindow: true, windowVisible: true, occluded: false, screenOn: false, testMode: false)
            && DashboardStreamCoordinator.webVisible(hasWindow: true, windowVisible: true, occluded: false, screenOn: true, testMode: false)
            && DashboardStreamCoordinator.webVisible(hasWindow: true, windowVisible: true, occluded: true, screenOn: false, testMode: true)
            && !DashboardStreamCoordinator.webVisible(hasWindow: false, windowVisible: true, occluded: false, screenOn: true, testMode: true)

        let visApp = App()
        let detachedWeb = WKWebView(frame: .zero)
        let detachedHidden = !visApp.dashStream.isWebVisible(detachedWeb)
        visApp.readyDash.insert(ObjectIdentifier(visApp.fluid))
        visApp.dashFrame(#"{"kind":"full","seq":1,"rev":"v1","basement_rev":"b1","ts":100,"pucks":[{"name":"ws-a"}],"basement":{"trees":[{"path":"/w/a"}],"ts":100}}"#, server: true)
        let fullMarkedDirty = visApp.dashStream.dirtyDashWebs.contains(ObjectIdentifier(visApp.fluid))
        let hiddenTermWin = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 400, height: 300), styleMask: [.titled], backing: .buffered, defer: false)
        let hiddenTermWeb = WKWebView(frame: .zero)
        hiddenTermWin.contentView = hiddenTermWeb
        visApp.termWins[99] = hiddenTermWin
        visApp.dashStream.publishTrees()
        let treesMarkedDirty = visApp.dashStream.dirtyTermWebs.contains(ObjectIdentifier(hiddenTermWeb))
        visApp.termWins[99] = nil
        check("perf: isWebVisible requires mounted visible unoccluded screen-on window and gates full publishDashSnap & publishTrees",
              visPolicyOk && detachedHidden && fullMarkedDirty && treesMarkedDirty)

        // 14b. StreamRestartBackoff (30s -> 60s -> 120s -> 300s) & restartSilentStreams screen-on gating
        let t0 = Date(timeIntervalSince1970: 2_000_000)
        var rb = StreamRestartBackoff()
        let notRunning = !rb.shouldRestart(frameAt: t0.addingTimeInterval(-60), running: false, now: t0)
        let freshFrame = !rb.shouldRestart(frameAt: t0.addingTimeInterval(-10), running: true, now: t0)
        let firstRestart = rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0)
        let blockedBefore30 = !rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(29))
        let secondRestart = rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(30))
        let blockedBefore60 = !rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(89))
        let thirdRestart = rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(90))
        let blockedBefore120 = !rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(209))
        let fourthRestart = rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(210))
        let blockedBefore300 = !rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(509))
        let fifthRestart = rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(510))
        rb.reset()
        let afterReset = rb.attempts == 0 && rb.shouldRestart(frameAt: t0.addingTimeInterval(-31), running: true, now: t0.addingTimeInterval(511))

        let sleepProc = Process()
        sleepProc.executableURL = URL(fileURLWithPath: "/bin/sleep")
        sleepProc.arguments = ["5"]
        try? sleepProc.run()
        let streamApp = App()
        streamApp.dashProc = sleepProc
        streamApp.dashStream.serverFrameAt = Date(timeIntervalSinceNow: -45)
        streamApp.dashStream.screenOnOverride = false
        let skippedOff = !streamApp.dashStream.restartSilentStreams(force: false).server && sleepProc.isRunning
        streamApp.dashStream.screenOnOverride = true
        let restartedOn = streamApp.dashStream.restartSilentStreams(force: false).server
        sleepProc.waitUntilExit()
        check("perf: StreamRestartBackoff enforces 30s->60s->120s->300s backoff and restartSilentStreams gates on screenOn",
              notRunning && freshFrame && firstRestart && blockedBefore30 && secondRestart && blockedBefore60
                && thirdRestart && blockedBefore120 && fourthRestart && blockedBefore300 && fifthRestart && afterReset
                && skippedOff && restartedOn && !sleepProc.isRunning)

        // 14c. Stale dash.py trees exponential backoff (30s -> 60s -> 300s) and reset on fresh frame/action
        let treesBackoffSchedule =
            staleTreesInterval(base: 30, consecutiveStaleFetches: 0) == 30
            && staleTreesInterval(base: 30, consecutiveStaleFetches: 1) == 60
            && staleTreesInterval(base: 30, consecutiveStaleFetches: 2) == 300
            && staleTreesInterval(base: 30, consecutiveStaleFetches: 5) == 300
            && staleTreesInterval(base: .infinity, consecutiveStaleFetches: 2).isInfinite
        let savedSsh = sshOverride
        defer { sshOverride = savedSsh }
        var treeRemotes = [String]()
        sshOverride = { remote, _, _, _, _ in treeRemotes.append(remote); return Process() }
        let btApp = App()
        btApp.dashFrame(#"{"kind":"full","seq":1,"rev":1,"basement_rev":1,"ts":100,"pucks":[],"basement":{"trees":[{"path":"/w/a"}],"ts":100}}"#, server: true)
        btApp.streamTreesAt = Date(timeIntervalSinceNow: -400)
        btApp.treesAt = Date(timeIntervalSinceNow: -40)
        btApp.wantTrees(.tick(every: 30), only: .server)  // stale fetch #1 (30s)
        let f1 = treeRemotes.count == 1 && btApp.dashStream.serverStaleFetches == 1
        btApp.treesProc = nil
        btApp.treesAt = Date(timeIntervalSinceNow: -45)  // < 60s backoff -> skip
        btApp.wantTrees(.tick(every: 30), only: .server)
        let skippedAt45 = treeRemotes.count == 1
        btApp.treesAt = Date(timeIntervalSinceNow: -65)  // >= 60s -> stale fetch #2
        btApp.wantTrees(.tick(every: 30), only: .server)
        let f2 = treeRemotes.count == 2 && btApp.dashStream.serverStaleFetches == 2
        btApp.treesProc = nil
        btApp.treesAt = Date(timeIntervalSinceNow: -120)  // < 300s backoff -> skip
        btApp.wantTrees(.tick(every: 30), only: .server)
        let skippedAt120 = treeRemotes.count == 2
        btApp.treesAt = Date(timeIntervalSinceNow: -310)  // >= 300s -> stale fetch #3
        btApp.wantTrees(.tick(every: 30), only: .server)
        let f3 = treeRemotes.count == 3 && btApp.dashStream.serverStaleFetches == 3
        btApp.treesProc = nil
        btApp.dashFrame(#"{"kind":"heartbeat","seq":2,"rev":1,"basement_rev":1,"ts":105}"#, server: true)
        let resetOnFrame = btApp.dashStream.serverStaleFetches == 0
        check("perf: stale dash.py trees fetches back off 30s->60s->300s and reset when stream frames resume",
              treesBackoffSchedule && f1 && skippedAt45 && f2 && skippedAt120 && f3 && resetOnFrame)

        // 14d. Off-main-thread async publishDashSnap & publishTrees on streamParseQ (incl. heartbeat supersede & one-shot pane_events preservation)
        let asyncApp = App()
        asyncApp.dashStream.asyncPublish = true
        asyncApp.dashFrame(#"{"kind":"full","seq":1,"rev":"a1","basement_rev":"b1","ts":500,"pucks":[{"name":"ws-async"}],"basement":{"trees":[{"path":"/w/async"}],"ts":500}}"#, server: true)
        let asyncDeadline = Date().addingTimeInterval(3.0)
        while (asyncApp.dashSnapJSON == nil || asyncApp.dashStream.lastTreesJSON == nil) && Date() < asyncDeadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        let asyncOk = (asyncApp.dashSnapObj?["pucks"] as? [[String: Any]])?.first?["name"] as? String == "ws-async"
            && asyncApp.dashSnapJSON?.text.contains("ws-async") == true
            && (asyncApp.lastTreesObj?["trees"] as? [[String: Any]])?.first?["path"] as? String == "/w/async"
            && asyncApp.dashStream.lastTreesJSON?.text.contains("async") == true
        // Superseding an in-flight full board delta with an immediate heartbeat must still publish the full pucks (never drop to compact)
        asyncApp.dashFrame(#"{"kind":"delta","seq":2,"base_seq":1,"rev":"a2","basement_rev":"b1","ts":505,"pucks":[{"name":"ws-after-hb"}]}"#, server: true)
        asyncApp.dashFrame(#"{"kind":"heartbeat","seq":3,"base_seq":2,"rev":"a2","basement_rev":"b1","ts":506}"#, server: true)
        let hbDeadline = Date().addingTimeInterval(3.0)
        while ((asyncApp.dashSnapObj?["pucks"] as? [[String: Any]])?.first?["name"] as? String != "ws-after-hb") && Date() < hbDeadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        let hbPreservedFull = (asyncApp.dashSnapObj?["pucks"] as? [[String: Any]])?.first?["name"] as? String == "ws-after-hb"
        // Superseding an in-flight publishTrees that carries one-shot pane_events must preserve those events on the winning publish
        asyncApp.dashStream.serverTreesObj = ["trees": [["path": "/w/ev"]], "ts": 510, "pane_events": [["kind": "bell", "session": "mc-ev"]]]
        asyncApp.dashStream.publishTrees()
        asyncApp.dashStream.serverTreesObj = ["trees": [["path": "/w/ev2"]], "ts": 511]
        asyncApp.dashStream.publishTrees()
        let evDeadline = Date().addingTimeInterval(3.0)
        while (asyncApp.dashStream.lastTreesJSON?.text.contains("/w/ev2") != true) && Date() < evDeadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        let preservedEvents = ((asyncApp.lastTreesObj?["pane_events"] as? [[String: Any]])?.first?["session"] as? String) == "mc-ev"
            && asyncApp.dashStream.lastTreesJSON?.text.contains("mc-ev") == true
        check("perf: asyncPublish offloads mergeSnapshots/treesToPublish + encodeJSONLiteral and preserves full updates & pane_events across supersedes",
              asyncOk && hbPreservedFull && preservedEvents)

        // 14e. DashStreamState accepts board snapshots omitting mr.verify.thumbs without triggering resync loops
        var noThumbsSt = DashStreamState()
        let noThumbsFull: [String: Any] = [
            "kind": "full", "seq": 1, "rev": "nt1", "ts": 100.0,
            "pucks": [["name": "ws-nt", "mr": ["ref": "!9", "verify": ["thumbs_hash": "h-omitted", "thumb_count": 2]]]],
        ]
        let noThumbsDelta: [String: Any] = [
            "kind": "delta", "seq": 2, "base_seq": 1, "rev": "nt2", "ts": 105.0,
            "pucks": [["name": "ws-nt", "state": "working", "mr": ["ref": "!9", "verify": ["thumbs_hash": "h-omitted-2", "thumb_count": 2]]]],
        ]
        var noThumbsOk = false
        if case .update = noThumbsSt.apply(noThumbsFull), case .update = noThumbsSt.apply(noThumbsDelta) {
            noThumbsOk = noThumbsSt.lastSeq == 2
        }
        check("perf: DashStreamState handles omitted mr.verify.thumbs cleanly on full and delta frames", noThumbsOk)

        // 14f. DashboardWork exponential suggest retry backoff (600s -> 1800s -> 7200s) & screen-off gating
        var sugWork = DashboardWork()
        let row1: [String: Any] = ["name": "ws-s", "sig": "k1", "suggest_key": "k1", "built": true, "suggestion": NSNull()]
        sugWork.replaceRows([row1])
        let s1 = sugWork.dueSuggestions(now: t0, limit: 3)
        let sWait1 = sugWork.dueSuggestions(now: t0.addingTimeInterval(599), limit: 3)
        let s2 = sugWork.dueSuggestions(now: t0.addingTimeInterval(600), limit: 3)
        let sWait2 = sugWork.dueSuggestions(now: t0.addingTimeInterval(600 + 1799), limit: 3)
        let s3 = sugWork.dueSuggestions(now: t0.addingTimeInterval(600 + 1800), limit: 3)
        let sWait3 = sugWork.dueSuggestions(now: t0.addingTimeInterval(600 + 1800 + 7199), limit: 3)
        let s4 = sugWork.dueSuggestions(now: t0.addingTimeInterval(600 + 1800 + 7200), limit: 3)
        var row2 = row1; row2["suggest_key"] = "k2"
        sugWork.replaceRows([row2])
        let sNewKey = sugWork.dueSuggestions(now: t0.addingTimeInterval(600 + 1800 + 7201), limit: 3)
        let bgApp = App()
        bgApp.dashStream.screenOnOverride = false
        let bgPausedOff = !bgApp.shouldRunBackgroundWork
        check("perf: DashboardWork backs off suggest retries 600s->1800s->7200s, resets on new key, and pauses when screen is off",
              suggestRetryDelay(attempts: 1) == 600 && suggestRetryDelay(attempts: 2) == 1800 && suggestRetryDelay(attempts: 3) == 7200
                && s1 == ["ws-s"] && sWait1.isEmpty && s2 == ["ws-s"] && sWait2.isEmpty
                && s3 == ["ws-s"] && sWait3.isEmpty && s4 == ["ws-s"] && sNewKey == ["ws-s"] && bgPausedOff)

        // 14g. standbyTermWeb eviction on memory pressure & ChatCanvas blank/restore lifecycle
        let memApp = App()
        let fakeStandby = memApp.makeTermWeb(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
        memApp.standbyTermWeb = fakeStandby
        memApp.standbyTermReady = true
        memApp.scheduleStandbyTermEviction(after: 60)
        let hadEvictWork = memApp.standbyTermEvictWork != nil
        memApp.handleMemoryPressure()
        let standbyEvicted = memApp.standbyTermWeb == nil && !memApp.standbyTermReady && memApp.standbyTermEvictWork == nil

        let canvas = Canvas()
        let savedCollapsed = ud.object(forKey: "canvasCollapsed")
        defer { if let savedCollapsed { ud.set(savedCollapsed, forKey: "canvasCollapsed") } else { ud.removeObject(forKey: "canvasCollapsed") } }
        canvas.collapsed = false
        canvas.draw("stage.text", ["md": "hello"])
        canvas.collapsed = true
        canvas.evictIfHidden()
        // Wait briefly for about:blank loadHTMLString("", baseURL: nil) to finish and confirm StageNav never marks blank ready
        RunLoop.main.run(until: Date().addingTimeInterval(0.15))
        let blankStaysNotReady = canvas.blanked && canvas.has && !canvas.markdown.isEmpty && !canvas.isStageReady && canvas.queued == 1
        canvas.collapsed = false
        let canvasRestored = !canvas.blanked && canvas.has
        canvas.reset()
        let canvasResetBlank = canvas.blanked && !canvas.has
        check("perf: memory pressure evicts standbyTermWeb and hidden/reset ChatCanvas blanks without marking about:blank ready",
              hadEvictWork && standbyEvicted && blankStaysNotReady && canvasRestored && canvasResetBlank)

        // 14h. TermBridgePool warm shell priming on ready and auto-replenishment after open()
        let readyLocal = TermBridgePool.readyWarmHint(hostKey: "local", primaryHost: "devbox", lastWarm: nil)
        let readyPrimary = TermBridgePool.readyWarmHint(hostKey: "devbox", primaryHost: "devbox", lastWarm: nil)
        let readyOther = TermBridgePool.readyWarmHint(hostKey: "other", primaryHost: "devbox", lastWarm: nil)
        let pool = TermBridgePool()
        var sentMsgs = [[String: Any]]()
        pool.registerReadyBridgeForTesting(host: "devbox", primaryHost: "devbox") { sentMsgs.append($0) }
        let primedOnReady = sentMsgs.count == 1 && sentMsgs[0]["op"] as? String == "warm"
        let hooks = TermBridgePool.PaneHooks(onOpened: { _ in }, onOutput: { _, _ in }, onExit: { _ in })
        let opened = pool.open(id: "0:1", host: "devbox", session: "mc-test01", cwd: "/w/repo", cols: 80, rows: 24, run: "", from: "mc-prev", nextSession: "mc-next02", hooks: hooks)
        let replenishedAfterOpen = opened && sentMsgs.count == 3
            && sentMsgs[1]["op"] as? String == "open"
            && sentMsgs[1]["next_session"] as? String == "mc-next02"
            && sentMsgs[2]["op"] as? String == "warm"
            && sentMsgs[2]["cwd"] as? String == "/w/repo"
            && sentMsgs[2]["from"] as? String == "mc-prev"
            && sentMsgs[2]["next_session"] as? String == "mc-next02"
        // Omitting nextSession preserves an unrelated cached reservation and clears it once that session is opened.
        let openedUnrelated = pool.open(id: "0:2", host: "devbox", session: "mc-other", cwd: "/w/repo", cols: 80, rows: 24, run: "", from: "", hooks: hooks)
        let preservedNext = openedUnrelated && sentMsgs.count == 5
            && sentMsgs[4]["op"] as? String == "warm"
            && sentMsgs[4]["next_session"] as? String == "mc-next02"
        let openedConsumed = pool.open(id: "0:3", host: "devbox", session: "mc-next02", cwd: "/w/repo", cols: 80, rows: 24, run: "", from: "", hooks: hooks)
        let clearedConsumedNext = openedConsumed && sentMsgs.count == 7
            && sentMsgs[6]["op"] as? String == "warm"
            && sentMsgs[6]["next_session"] == nil
        let decodedOpenNext: Bool = {
            if case .open(_, let s, _, _, _, _, _, _, let nxt) = TerminalCommand.decode(["cmd": "open", "id": 1, "session": "mc-test01", "ws": "/w/repo", "nextSession": "mc-next02"]) {
                return s == "mc-test01" && nxt == "mc-next02"
            }
            return false
        }()
        let decodedFocusNext: Bool = {
            if case .focusWs(let w, let s, let nxt) = TerminalCommand.decode(["cmd": "focusWs", "ws": "/w/repo", "session": "mc-test01", "nextSession": "mc-next02"]) {
                return w == "/w/repo" && s == "mc-test01" && nxt == "mc-next02"
            }
            return false
        }()
        let pauseOn = pool.pause(id: "0:1", true)
        let pauseOff = pool.pause(id: "0:1", false)
        let pauseMissing = !pool.pause(id: "0:99", true)
        let pauseSentOk = pauseOn && pauseOff && pauseMissing && sentMsgs.count == 9
            && sentMsgs[7]["op"] as? String == "pause" && sentMsgs[7]["id"] as? String == "0:1" && sentMsgs[7]["on"] as? Bool == true
            && sentMsgs[8]["op"] as? String == "pause" && sentMsgs[8]["id"] as? String == "0:1" && sentMsgs[8]["on"] as? Bool == false
        pool.stopAll()
        let pauseClosed = !pool.pause(id: "0:1", true)
        check("perf: TermBridgePool primes warm shell on ready for local/primary, replenishes after open(), and routes pause()",
              readyLocal?["op"] == "warm" && readyPrimary?["op"] == "warm" && readyOther == nil
                && primedOnReady && replenishedAfterOpen && preservedNext && clearedConsumedNext
                && decodedOpenNext && decodedFocusNext && pauseSentOk && pauseClosed)

        // 14i. Diag screen-off hang suppression & 200-entry in-memory js_error ring buffer
        let hangFilterOk =
            Diag.shouldReportHang(screenOnBefore: true, screenOnAfter: true)
            && !Diag.shouldReportHang(screenOnBefore: false, screenOnAfter: true)
            && !Diag.shouldReportHang(screenOnBefore: true, screenOnAfter: false)
            && !Diag.shouldReportHang(screenOnBefore: false, screenOnAfter: false)
        var ring = Diag.JsErrorRing()
        let seedText = (0..<210).map { #"{"kind":"js_error","page":"dashboard","line":\#($0)}"# }.joined(separator: "\n")
        let coldSnap = ring.snapshot { seedText }
        let warmSnap = ring.snapshot { "should-not-be-read" }
        let coldSeedOk = coldSnap.count == 200 && (coldSnap.first?["line"] as? Int) == 10
            && (coldSnap.last?["line"] as? Int) == 209 && warmSnap.count == 200 && ring.diskReads == 1
        ring.append(["kind": "js_error", "page": "terminal", "line": 999])
        let afterAppend = ring.snapshot { "never" }
        let ringEvictOk = afterAppend.count == 200 && (afterAppend.first?["line"] as? Int) == 11
            && (afterAppend.last?["line"] as? Int) == 999 && ring.diskReads == 1
        var ring2 = Diag.JsErrorRing()
        ring2.append(["kind": "js_error", "page": "dashboard", "line": 88, "ts": 200.0])
        let mergedSnap = ring2.snapshot { #"{"kind":"js_error","page":"dashboard","line":12,"ts":100.0}"# }
        let mergedSecond = ring2.snapshot { "never-read-twice" }
        let mergedOk = mergedSnap.count == 2 && (mergedSnap.first?["line"] as? Int) == 12
            && (mergedSnap.last?["line"] as? Int) == 88 && mergedSecond.count == 2 && ring2.diskReads == 1
        Diag.resetJsErrorRingForTesting()
        Diag.event("js_error", ["page": "dashboard", "line": 77, "col": 3])
        var liveRingCount = 0
        Diag.q.sync {
            _ = Diag.recentJsErrorsOnQueue()
            let errs = Diag.recentJsErrorsOnQueue()
            liveRingCount = errs.count
        }
        let liveDiskReads = Diag.jsErrorRingDiskReadsForTesting()
        check("perf: Diag suppresses screen-off hangs and serves js_error events from a 200-entry ring buffer without re-reading disk",
              hangFilterOk && coldSeedOk && ringEvictOk && mergedOk && liveRingCount >= 1 && liveDiskReads == 1)

        // 14j. themeVars() revision caching (zero rebuilds on steady-state ticks, immediate rebuild on theme/accent/color changes)
        let savedAccent = accentName, savedTheme = themeName, savedCustom = customColors
        defer { accentName = savedAccent; themeName = savedTheme; customColors = savedCustom; applyTheme() }
        let tvApp = App()
        let v1 = tvApp.themeVars()
        let r1 = tvApp.themeVarsRebuilds
        let v2 = tvApp.themeVars()
        let v3 = tvApp.themeVars()
        let r2 = tvApp.themeVarsRebuilds
        accentName = accentName == "teal" ? "signal" : "teal"
        let v4 = tvApp.themeVars()
        let r3 = tvApp.themeVarsRebuilds
        customColors["dark", default: [:]]["canvas"] = "123456"
        let v5 = tvApp.themeVars()
        let r4 = tvApp.themeVarsRebuilds
        check("perf: App.themeVars caches behind themeRevision with zero steady-state rebuilds and invalidates on edits",
              v1 == v2 && v2 == v3 && r1 == r2 && v4 != v1 && r3 == r2 + 1 && r4 == r3 + 1 && !v5.isEmpty)
    }

    do {
        // 14k. First open of Settings on General tab: no eager AudioDevices/LivePreview init,
        // no synchronous LaunchServices editor lookup, no synchronous RulesStore RPCs during layout,
        // fast CoreGraphics DSIcon rendering, and Chat & voice tab still initializes AudioDevices cleanly.
        let savedExec = defaultExecutor
        let savedFake = AudioDevices.fake
        let savedAudioIn = ud.object(forKey: "audioIn")
        let savedAudioInName = ud.object(forKey: "audioInName")
        defer {
            defaultExecutor = savedExec
            AudioDevices.fake = savedFake
            if let v = savedAudioIn { ud.set(v, forKey: "audioIn") } else { ud.removeObject(forKey: "audioIn") }
            if let v = savedAudioInName { ud.set(v, forKey: "audioInName") } else { ud.removeObject(forKey: "audioInName") }
            AudioDevices.resetForTesting()
            LivePreview.resetForTesting()
        }
        func pollMain(timeout: TimeInterval = 2.0, until ready: () -> Bool) -> Bool {
            let end = Date().addingTimeInterval(timeout)
            while !ready() && Date() < end {
                RunLoop.main.run(until: Date().addingTimeInterval(0.01))
            }
            return ready()
        }
        final class DoneFlag: @unchecked Sendable {
            let lock = NSLock()
            var value = false
        }
        @discardableResult
        func drainMainQueue() -> Bool {
            let flag = DoneFlag()
            DispatchQueue.main.async {
                flag.lock.lock(); flag.value = true; flag.lock.unlock()
            }
            return pollMain {
                flag.lock.lock(); let ok = flag.value; flag.lock.unlock()
                return ok
            }
        }
        let mockExec = MockExecutor { _, _, _ in
            RPCResult(stdout: "{}", stderrTail: "", exitCode: 0)
        }
        defaultExecutor = mockExec
        AudioDevices.resetForTesting()
        LivePreview.resetForTesting()
        let audioInitBefore = AudioDevices.isInitialized
        let previewInitBefore = LivePreview.isInitialized
        // Verify LivePreview.existing guards never lazily instantiate LivePreview
        LivePreview.existing?.stop()
        LivePreview.existing?.voiceModeEnded()
        LivePreview.existing?.keyChanged("openai", to: "sk-test")
        let previewAfterExistingGuards = LivePreview.isInitialized
        final class EditorProbe: @unchecked Sendable {
            let lock = NSLock()
            var calledOnMain = false
            var calls = 0
            let sample = [TermMetadataCache.EditorInfo(bid: "dev.zed.Zed", url: URL(fileURLWithPath: "/Applications/Zed.app"), name: "Zed")]
        }
        let probe = EditorProbe()
        let edCache = TermMetadataCache(editorResolver: {
            let onMain = Thread.isMainThread
            probe.lock.lock()
            probe.calls += 1
            if onMain { probe.calledOnMain = true }
            probe.lock.unlock()
            return probe.sample
        })
        let sCore = Core(session: -9041)
        sCore.settingsTab = "General"
        sCore.settingsOpen = true
        var customActions = SettingsActions()
        customActions.savedProjects = { [] }
        customActions.peekEditors = { onUpdate in edCache.peekEditors(onUpdate: onUpdate) }
        let sHost = NSHostingView(rootView: SettingsView(c: sCore, actions: customActions))
        sHost.sizingOptions = []
        let sWin = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 720),
                            styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
        sWin.contentView = sHost
        sWin.layoutIfNeeded()
        sHost.layoutSubtreeIfNeeded()
        let syncRPCsOnLayout = mockExec.calls.count
        let audioInitAfterGeneral = AudioDevices.isInitialized
        let previewInitAfterGeneral = LivePreview.isInitialized
        // Verify General tab itself triggered both deferred RulesStore RPCs and off-main editor discovery
        let generalSettled = pollMain {
            probe.lock.lock()
            let done = probe.calls == 1
            probe.lock.unlock()
            return done && mockExec.calls.count > 0 && edCache.peekEditors().loaded
        }
        let rpcsAfterTurn = mockExec.calls.count
        let hasTaskRPC = mockExec.calls.contains { $0.remote.contains("/dash.py task 'repos' '-'") }
        let thirdPeek = edCache.peekEditors()
        probe.lock.lock()
        let edCalls = probe.calls
        let edOnMain = probe.calledOnMain
        probe.lock.unlock()
        // Verify RulesStore.closed() cancels a pending deferred load before the next runloop turn (isolated executor)
        let cancelExec = MockExecutor { _, _, _ in
            RPCResult(stdout: "{}", stderrTail: "", exitCode: 0)
        }
        let noopHostSync = RepoHostSync(current: { [:] }, merge: { _ in }, update: { _, _, _ in }, remove: { _, _ in })
        let cancelStore = RulesStore(hostSync: noopHostSync, executor: cancelExec)
        cancelStore.scheduleLoad { true }
        cancelStore.closed()
        let cancelDrained = drainMainQueue()
        let cancelWorked = cancelDrained && cancelExec.calls.isEmpty
        // Verify background RulesStore reads (from deferred load) keep busy=true without blocking saving=false
        // so Save prompt / Save buttons stay enabled once their own pane is loaded
        final class SplitBusyExec: RemoteExecutor, @unchecked Sendable {
            var held: [(op: String, done: (RPCResult) -> Void)] = []
            var ops: [String] = []
            @discardableResult
            func run(_ remote: String, on h: String, stdin: String, mux: Bool,
                     onFinish: @escaping (RPCResult) -> Void) -> Process {
                let op = ["prompt-get", "prompt-agent-set", "prompt-set", "memory-list"].first { remote.contains("'\($0)'") } ?? "other"
                ops.append(op)
                if op == "prompt-get" {
                    let body = #"{"kind":"review","text":"","default":"d","own":false,"vars":[],"model":"claude-opus-5-5","effort":"high"}"#
                    onFinish(RPCResult(stdout: body, stderrTail: "", exitCode: 0))
                } else if op == "memory-list" || op == "prompt-agent-set" || op == "prompt-set" {
                    held.append((op, onFinish))
                } else {
                    onFinish(RPCResult(stdout: "{}", stderrTail: "", exitCode: 0))
                }
                return Process()
            }
            @discardableResult
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                onFinish(RPCResult(stdout: "", stderrTail: "", exitCode: 0))
                return Process()
            }
        }
        let splitExec = SplitBusyExec()
        let splitStore = RulesStore(hostSync: noopHostSync, executor: splitExec)
        splitStore.open("widgets", kind: "review")
        splitStore.scheduleLoad { true }
        _ = drainMainQueue()
        let busyNotSavingWhileLoading = splitStore.promptLoaded && splitStore.busy && !splitStore.saving
        splitStore.promptModel = "claude-haiku-5-5"
        splitStore.saveReview()
        let savingDuringAgentSet = splitStore.saving && splitStore.busy
        let agentCallbacks = splitExec.held.filter { $0.op == "prompt-agent-set" }
        splitExec.held.removeAll { $0.op == "prompt-agent-set" }
        agentCallbacks.forEach { $0.done(RPCResult(stdout: "{}", stderrTail: "", exitCode: 0)) }
        let savingDuringPromptSet = splitStore.saving && splitStore.busy
        let promptCallbacks = splitExec.held.filter { $0.op == "prompt-set" }
        splitExec.held.removeAll { $0.op == "prompt-set" }
        let savedBody = #"{"kind":"review","text":"","default":"d","own":false,"vars":[],"model":"claude-haiku-5-5","effort":"high"}"#
        promptCallbacks.forEach { $0.done(RPCResult(stdout: savedBody, stderrTail: "", exitCode: 0)) }
        let doneSavingWhileStillBusy = !splitStore.saving && splitStore.busy && splitStore.promptModel == "claude-haiku-5-5"
        // Also verify an error on prompt-agent-set clears saving cleanly while background reads remain in flight
        splitStore.saveReview()
        let savingBeforeErr = splitStore.saving
        let errCallbacks = splitExec.held.filter { $0.op == "prompt-agent-set" }
        splitExec.held.removeAll { $0.op == "prompt-agent-set" }
        errCallbacks.forEach { $0.done(RPCResult(stdout: #"{"error":"boom"}"#, stderrTail: "", exitCode: 0)) }
        let clearedAfterErr = savingBeforeErr && !splitStore.saving && splitStore.busy
        let memCallbacks = splitExec.held
        splitExec.held.removeAll()
        memCallbacks.forEach { $0.done(RPCResult(stdout: #"{"notes":[]}"#, stderrTail: "", exitCode: 0)) }
        let splitBusyOK = busyNotSavingWhileLoading && savingDuringAgentSet && savingDuringPromptSet
            && doneSavingWhileStillBusy && clearedAfterErr && !splitStore.busy && !splitStore.saving && splitExec.ops.contains("prompt-agent-set")
        // Verify devicePicker hint suppresses false "Not connected" flash while AudioDevices is still loading
        AudioPick.input.set(AudioDevice(uid: "test-usb", name: "USB Headset"))
        let loadingHintOK = SettingsView.pickHint(.input, [], "What it hears.", voiceOn: false, loaded: false) == "What it hears."
            && SettingsView.pickHint(.input, [], "What it hears.", voiceOn: false, loaded: true).contains("isn't connected")
        // Verify switching to Chat & voice initializes AudioDevices and populates currentList asynchronously via halQueue
        sCore.settingsTab = "Chat & voice"
        let audioLoadedAsync = pollMain {
            sWin.layoutIfNeeded()
            sHost.layoutSubtreeIfNeeded()
            return AudioDevices.isInitialized && AudioDevices.shared.loaded
        }
        let asyncInputs = AudioDevices.shared.currentList(.input).map(\.uid)
        let asyncOutputs = AudioDevices.shared.currentList(.output).map(\.uid)
        // Verify LivePreview.shared / existing / resetForTesting lifecycle
        let lp = LivePreview.shared
        let previewLiveOK = LivePreview.isInitialized && LivePreview.existing === lp
        LivePreview.resetForTesting()
        let previewResetOK = !LivePreview.isInitialized && LivePreview.existing == nil
        sCore.settingsOpen = false
        sWin.orderOut(nil)
        check("perf: first Settings open on General defers AudioDevices, LivePreview, editor discovery, and RulesStore RPCs off initial layout",
              !audioInitBefore && !audioInitAfterGeneral && !previewInitBefore && !previewAfterExistingGuards && !previewInitAfterGeneral
                && syncRPCsOnLayout == 0 && generalSettled && rpcsAfterTurn > 0 && hasTaskRPC && cancelWorked && splitBusyOK
                && !edOnMain && edCalls == 1 && thirdPeek.loaded && thirdPeek.editors == probe.sample
                && loadingHintOK && audioLoadedAsync && asyncInputs == ["test-mic", "test-usb"] && asyncOutputs.first == "test-spk"
                && previewLiveOK && previewResetOK)

        // 14l. TermMetadataCache.peekEditors coalesces concurrent waiters for both cold and stale-TTL caches
        final class CoalesceProbe: @unchecked Sendable {
            let lock = NSLock()
            var now = Date(timeIntervalSince1970: 1_000)
            var calls = 0
            var nextResult: [TermMetadataCache.EditorInfo] = []
            var w1: [TermMetadataCache.EditorInfo]?
            var w2: [TermMetadataCache.EditorInfo]?
            var returning = true
            var firedSync = false
        }
        let cp = CoalesceProbe()
        cp.nextResult = probe.sample
        let coldGate = DispatchSemaphore(value: 0)
        let coalescedCache = TermMetadataCache(
            editorResolver: {
                cp.lock.lock()
                cp.calls += 1
                let out = cp.nextResult
                cp.lock.unlock()
                _ = coldGate.wait(timeout: .now() + 2.0)
                return out
            },
            now: {
                cp.lock.lock()
                let t = cp.now
                cp.lock.unlock()
                return t
            }
        )
        let sem1 = DispatchSemaphore(value: 0), sem2 = DispatchSemaphore(value: 0)
        let p1 = coalescedCache.peekEditors { found in
            cp.lock.lock(); if cp.returning { cp.firedSync = true }; cp.w1 = found; cp.lock.unlock()
            sem1.signal()
        }
        let p2 = coalescedCache.peekEditors { found in
            cp.lock.lock(); if cp.returning { cp.firedSync = true }; cp.w2 = found; cp.lock.unlock()
            sem2.signal()
        }
        cp.lock.lock(); cp.returning = false; cp.lock.unlock()
        coldGate.signal()
        let coldWaitersDone = sem1.wait(timeout: .now() + 2.0) == .success && sem2.wait(timeout: .now() + 2.0) == .success
        cp.lock.lock()
        let coldCoalesceOK = !p1.loaded && !p2.loaded && coldWaitersDone && !cp.firedSync && cp.calls == 1
            && cp.w1 == probe.sample && cp.w2 == probe.sample
        // Advance clock past TTL and verify stale-cache branch coalesces two waiters and delivers refreshed (empty) result
        cp.now = Date(timeIntervalSince1970: 1_000 + TermMetadataCache.editorTTL + 5)
        cp.nextResult = []
        cp.w1 = nil; cp.w2 = nil; cp.returning = true; cp.firedSync = false
        cp.lock.unlock()
        let sem3 = DispatchSemaphore(value: 0), sem4 = DispatchSemaphore(value: 0)
        let s1 = coalescedCache.peekEditors { found in
            cp.lock.lock(); if cp.returning { cp.firedSync = true }; cp.w1 = found; cp.lock.unlock()
            sem3.signal()
        }
        let s2 = coalescedCache.peekEditors { found in
            cp.lock.lock(); if cp.returning { cp.firedSync = true }; cp.w2 = found; cp.lock.unlock()
            sem4.signal()
        }
        cp.lock.lock(); cp.returning = false; cp.lock.unlock()
        coldGate.signal()
        let staleWaitersDone = sem3.wait(timeout: .now() + 2.0) == .success && sem4.wait(timeout: .now() + 2.0) == .success
        cp.lock.lock()
        let staleCoalesceOK = s1.loaded && s1.editors == probe.sample && s2.loaded && s2.editors == probe.sample
            && staleWaitersDone && !cp.firedSync && cp.calls == 2 && cp.w1 == [] && cp.w2 == []
        cp.lock.unlock()
        check("perf: TermMetadataCache.peekEditors coalesces cold and stale-TTL concurrent waiters off main thread",
              coldCoalesceOK && staleCoalesceOK)

        // 14m. AudioDevices HAL listener lifecycle: registration ordering, callbacks, superseded listChanged, stale-snapshot guard, and teardown
        final class MockHALBox: @unchecked Sendable {
            let lock = NSLock()
            var events: [String] = []
            var inputs: [AudioDevice] = [AudioDevice(uid: "old-mic", name: "Old Mic")]
            var outputs: [AudioDevice] = [AudioDevice(uid: "old-spk", name: "Old Speakers")]
            var added: [(AudioObjectPropertyAddress, AudioObjectPropertyListenerBlock)] = []
            var removedSelectors: [AudioObjectPropertySelector] = []
            var pausedOnce = false
        }
        // (a) Deterministic stale-snapshot guard: pause initial HAL enum AFTER capturing old devices, run refresh() with fresh devices, release, drain
        let staleBox = MockHALBox()
        let initEnumCaptured = DispatchSemaphore(value: 0)
        let pauseAfterInitEnum = DispatchSemaphore(value: 0)
        let staleDev = AudioDevices(hal: AudioDevices.HALOps(
            enumerate: { scope in
                staleBox.lock.lock()
                let isInitThread = !Thread.isMainThread
                let list = scope == kAudioDevicePropertyScopeInput ? staleBox.inputs : staleBox.outputs
                let shouldPause = isInitThread && scope == kAudioDevicePropertyScopeOutput && !staleBox.pausedOnce
                if shouldPause { staleBox.pausedOnce = true }
                staleBox.lock.unlock()
                if shouldPause {
                    initEnumCaptured.signal()
                    _ = pauseAfterInitEnum.wait(timeout: .now() + 2.0)
                }
                return list
            },
            addListener: { _, _, _ in true },
            removeListener: { _, _, _ in },
            listen: { false }
        ))
        let oldCaptured = initEnumCaptured.wait(timeout: .now() + 2.0) == .success
        staleBox.lock.lock()
        staleBox.inputs = [AudioDevice(uid: "fresh-mic", name: "Fresh Mic")]
        staleBox.outputs = [AudioDevice(uid: "fresh-spk", name: "Fresh Speakers")]
        staleBox.lock.unlock()
        staleDev.refresh()
        pauseAfterInitEnum.signal()
        staleDev.drainHALForTesting()
        let staleDrained = drainMainQueue()
        let staleGuardOK = oldCaptured && staleDrained
            && staleDev.currentList(.input).map(\.uid) == ["fresh-mic"]
            && staleDev.currentList(.output).map(\.uid) == ["fresh-spk"]
        staleDev.invalidate()

        // (b) Listener registration before enumeration, devBlock/defBlock callbacks, back-to-back coalescing, superseded listChanged, and invalidate() removal/suppression
        let halBox = MockHALBox()
        let halDev = AudioDevices(hal: AudioDevices.HALOps(
            enumerate: { scope in
                halBox.lock.lock()
                halBox.events.append("enum:\(scope == kAudioDevicePropertyScopeInput ? "in" : "out")")
                let list = scope == kAudioDevicePropertyScopeInput ? halBox.inputs : halBox.outputs
                halBox.lock.unlock()
                return list
            },
            addListener: { addr, _, block in
                halBox.lock.lock()
                halBox.events.append("add:\(addr.mSelector)")
                halBox.added.append((addr, block))
                halBox.lock.unlock()
                return true
            },
            removeListener: { addr, _, _ in
                halBox.lock.lock()
                halBox.removedSelectors.append(addr.mSelector)
                halBox.added.removeAll { $0.0.mSelector == addr.mSelector }
                halBox.lock.unlock()
            },
            listen: { true }
        ))
        halDev.drainHALForTesting()
        let halInitDrained = drainMainQueue()
        halBox.lock.lock()
        let firstEnumIdx = halBox.events.firstIndex { $0.hasPrefix("enum:") } ?? -1
        let lastAddIdx = halBox.events.lastIndex { $0.hasPrefix("add:") } ?? Int.max
        let addedListeners = halBox.added
        halBox.lock.unlock()
        let registeredBeforeEnum = halInitDrained && addedListeners.count == 3 && firstEnumIdx > lastAddIdx
        final class NoteCounts: @unchecked Sendable {
            let lock = NSLock()
            var list = 0
            var seenInputsOnListChanged: [[String]] = []
            var defIn = 0
            var defOut = 0
        }
        let counts = NoteCounts()
        let listTok = NotificationCenter.default.addObserver(forName: AudioDevices.listChanged, object: nil, queue: nil) { _ in
            let snap = halDev.currentList(.input).map(\.uid)
            counts.lock.lock()
            counts.list += 1
            counts.seenInputsOnListChanged.append(snap)
            counts.lock.unlock()
        }
        let defTok = NotificationCenter.default.addObserver(forName: AudioDevices.defaultsChanged, object: nil, queue: nil) { note in
            let isIn = (note.userInfo?["input"] as? Bool) == true
            counts.lock.lock()
            if isIn { counts.defIn += 1 } else { counts.defOut += 1 }
            counts.lock.unlock()
        }
        defer {
            NotificationCenter.default.removeObserver(listTok)
            NotificationCenter.default.removeObserver(defTok)
        }
        // Trigger device change callback + verify list update & listChanged post
        halBox.lock.lock()
        halBox.inputs = [AudioDevice(uid: "usb-mic", name: "USB Mic")]
        halBox.outputs = [AudioDevice(uid: "usb-spk", name: "USB Speakers")]
        halBox.lock.unlock()
        if let devEntry = addedListeners.first(where: { $0.0.mSelector == kAudioHardwarePropertyDevices }) {
            var a = devEntry.0
            devEntry.1(1, &a)
            _ = drainMainQueue()
        }
        counts.lock.lock(); let listAfterDev = counts.list; counts.lock.unlock()
        let devCallbackOK = halDev.currentList(.input).map(\.uid) == ["usb-mic"] && listAfterDev == 1
        // Two back-to-back HAL callbacks before main drains: the superseded first callback must NOT post listChanged against stale arrays
        if let devEntry = addedListeners.first(where: { $0.0.mSelector == kAudioHardwarePropertyDevices }) {
            halBox.lock.lock(); halBox.inputs = [AudioDevice(uid: "dev-a", name: "Dev A")]; halBox.lock.unlock()
            var a1 = devEntry.0
            devEntry.1(1, &a1)
            halBox.lock.lock(); halBox.inputs = [AudioDevice(uid: "dev-b", name: "Dev B")]; halBox.lock.unlock()
            var a2 = devEntry.0
            devEntry.1(1, &a2)
        }
        let burstDrained = drainMainQueue()
        counts.lock.lock()
        let listAfterBurst = counts.list
        let lastSeenOnBurst = counts.seenInputsOnListChanged.last
        counts.lock.unlock()
        let backToBackOK = burstDrained && listAfterBurst == 2 && lastSeenOnBurst == ["dev-b"]
            && halDev.currentList(.input).map(\.uid) == ["dev-b"]
        // Trigger devBlock, immediately supersede with refresh(), verify newer refresh wins AND listChanged still posts
        halBox.lock.lock()
        halBox.inputs = [AudioDevice(uid: "older-hotplug", name: "Older")]
        halBox.lock.unlock()
        if let devEntry = addedListeners.first(where: { $0.0.mSelector == kAudioHardwarePropertyDevices }) {
            var a = devEntry.0
            devEntry.1(1, &a)  // queues main.async update with "older-hotplug"
        }
        halBox.lock.lock()
        halBox.inputs = [AudioDevice(uid: "newer-refresh", name: "Newer")]
        halBox.lock.unlock()
        halDev.refresh()
        let supersededDrained = drainMainQueue()
        counts.lock.lock()
        let listAfterSuperseded = counts.list
        let lastSeenOnSuperseded = counts.seenInputsOnListChanged.last
        counts.lock.unlock()
        let supersededNotifiesOK = supersededDrained && halDev.currentList(.input).map(\.uid) == ["newer-refresh"]
            && listAfterSuperseded == 3 && lastSeenOnSuperseded == ["newer-refresh"]
        // Interleaving A -> refresh -> B before main drains: only B publishes and posts listChanged (no premature post from A)
        if let devEntry = addedListeners.first(where: { $0.0.mSelector == kAudioHardwarePropertyDevices }) {
            halBox.lock.lock(); halBox.inputs = [AudioDevice(uid: "seq-a", name: "Seq A")]; halBox.lock.unlock()
            var a = devEntry.0
            devEntry.1(1, &a)
            halBox.lock.lock(); halBox.inputs = [AudioDevice(uid: "seq-refresh", name: "Seq Refresh")]; halBox.lock.unlock()
            halDev.refresh()
            halBox.lock.lock(); halBox.inputs = [AudioDevice(uid: "seq-b", name: "Seq B")]; halBox.lock.unlock()
            var b = devEntry.0
            devEntry.1(1, &b)
        }
        let seqDrained = drainMainQueue()
        counts.lock.lock()
        let listAfterSeq = counts.list
        let lastSeenOnSeq = counts.seenInputsOnListChanged.last
        counts.lock.unlock()
        let seqInterleaveOK = seqDrained && listAfterSeq == 4 && lastSeenOnSeq == ["seq-b"]
            && halDev.currentList(.input).map(\.uid) == ["seq-b"]
        // Trigger default input & output callbacks
        for entry in addedListeners where entry.0.mSelector != kAudioHardwarePropertyDevices {
            var a = entry.0
            entry.1(1, &a)
        }
        let defDrained = drainMainQueue()
        counts.lock.lock()
        let defaultsCallbackOK = defDrained && counts.defIn == 1 && counts.defOut == 1
        counts.lock.unlock()
        // Invalidate: removes all 3 listeners and suppresses subsequent callbacks
        halDev.invalidate()
        for entry in addedListeners {
            var a = entry.0
            entry.1(1, &a)
        }
        let teardownDrained = drainMainQueue()
        halBox.lock.lock()
        let removedCount = halBox.removedSelectors.count
        let remainingAdded = halBox.added.count
        halBox.lock.unlock()
        counts.lock.lock()
        let teardownOK = teardownDrained && removedCount == 3 && remainingAdded == 0
            && counts.list == 4 && counts.defIn == 1 && counts.defOut == 1
        counts.lock.unlock()

        // (c) Mid-registration invalidation triggers removeNow rollback without leaking listeners
        let raceBox = MockHALBox()
        let secondAddReached = DispatchSemaphore(value: 0)
        let pauseOnSecondAdd = DispatchSemaphore(value: 0)
        let raceDev = AudioDevices(hal: AudioDevices.HALOps(
            enumerate: { _ in [] },
            addListener: { addr, _, block in
                raceBox.lock.lock()
                raceBox.added.append((addr, block))
                let count = raceBox.added.count
                raceBox.lock.unlock()
                if count == 2 {
                    secondAddReached.signal()
                    _ = pauseOnSecondAdd.wait(timeout: .now() + 2.0)
                }
                return true
            },
            removeListener: { addr, _, _ in
                raceBox.lock.lock()
                raceBox.removedSelectors.append(addr.mSelector)
                raceBox.added.removeAll { $0.0.mSelector == addr.mSelector }
                raceBox.lock.unlock()
            },
            listen: { true }
        ))
        let reachedMidReg = secondAddReached.wait(timeout: .now() + 2.0) == .success
        raceDev.invalidate()
        pauseOnSecondAdd.signal()
        raceDev.drainHALForTesting()
        let raceDrained = drainMainQueue()
        raceBox.lock.lock()
        let raceRollbackOK = reachedMidReg && raceDrained && raceBox.removedSelectors.count == 3 && raceBox.added.isEmpty && !raceDev.loaded
        raceBox.lock.unlock()
        check("perf: AudioDevices HAL listener lifecycle, ordering, stale-snapshot guard, and teardown",
              staleGuardOK && registeredBeforeEnum && devCallbackOK && backToBackOK && supersededNotifiesOK && seqInterleaveOK && defaultsCallbackOK && teardownOK && raceRollbackOK)

        // 14n. CoreGraphics DSIcon rendering: memory-safe bitmap inspection across stroked, filled, even-odd, dashed, medium, scaled, invalid, and fallback icons
        func iconInk(_ img: NSImage, px: Int = 32) -> (nonZero: Int, alphaSum: Int, total: Int, innerTransparent: Bool) {
            let total = px * px
            guard let ctx = CGContext(
                data: nil, width: px, height: px, bitsPerComponent: 8, bytesPerRow: px * 4,
                space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ) else { return (0, 0, total, false) }
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = NSGraphicsContext(cgContext: ctx, flipped: false)
            img.draw(in: NSRect(x: 0, y: 0, width: px, height: px))
            NSGraphicsContext.restoreGraphicsState()
            return withExtendedLifetime(ctx) {
                guard let raw = ctx.data else { return (0, 0, total, false) }
                let bytes = UnsafeRawBufferPointer(start: raw, count: total * 4)
                var nonZero = 0, alphaSum = 0, innerTransparent = false
                let center = Double(px) / 2.0, innerR2 = pow(Double(px) * 0.25, 2)
                for y in 0..<px {
                    for x in 0..<px {
                        let a = bytes[(y * px + x) * 4 + 3]
                        if a > 0 {
                            nonZero += 1
                            alphaSum += Int(a)
                        } else {
                            let dx = Double(x) + 0.5 - center, dy = Double(y) + 0.5 - center
                            if dx * dx + dy * dy <= innerR2 { innerTransparent = true }
                        }
                    }
                }
                return (nonZero, alphaSum, total, innerTransparent)
            }
        }
        let sidebarIcons = (SettingsView.mac + SettingsView.gl).map(\.1) + ["search"]
        let allIconsValid = sidebarIcons.allSatisfy { name in
            let img = DSIcon.image(name, size: 16)
            let ink = iconInk(img)
            return img.isTemplate && ink.nonZero > 0 && ink.nonZero < ink.total
        }
        let filledInk = iconInk(DSIcon.image("claude", size: 16))
        let evenOddInk = iconInk(DSIcon.image("done-fill", size: 16))
        let ringInk = iconInk(DSIcon.image("ring", size: 16))
        let dashedInk = iconInk(DSIcon.image("queued", size: 16))
        let regularInk = iconInk(DSIcon.image("settings", size: 16, medium: false))
        let mediumInk = iconInk(DSIcon.image("settings", size: 16, medium: true))
        let smallInk = iconInk(DSIcon.image("sliders", size: 12), px: 24)
        let largeInk = iconInk(DSIcon.image("sliders", size: 24), px: 48)
        let zeroImg = DSIcon.image("settings", size: 0)
        let nanImg = DSIcon.image("settings", size: .nan)
        let fallbackInk = iconInk(DSIcon.image("no-such-icon-14k", size: 16))
        let questionInk = iconInk(DSIcon.image("question", size: 16))
        // Unsupported command must not close subpath; even-odd cutout leaves transparent interior inside done-fill; queued dash has less ink than solid ring
        let openPath = DSIcon.path("M0 0L10 0L10 10X")
        let closedPath = DSIcon.path("M0 0L10 0L10 10Z")
        let pathNoImplicitClose = !openPath.isEmpty && openPath != closedPath
        let iconVariantsOK = filledInk.nonZero > 0 && filledInk.nonZero < filledInk.total
            && evenOddInk.nonZero > 0 && evenOddInk.nonZero < evenOddInk.total && evenOddInk.innerTransparent
            && dashedInk.nonZero > 0 && dashedInk.alphaSum < ringInk.alphaSum
            && mediumInk.alphaSum > regularInk.alphaSum
            && smallInk.nonZero > 0 && largeInk.nonZero > 0
            && zeroImg.isTemplate && zeroImg.size == .zero && nanImg.isTemplate && nanImg.size == .zero
            && fallbackInk.nonZero == questionInk.nonZero && fallbackInk.alphaSum == questionInk.alphaSum
            && pathNoImplicitClose
        check("perf: DSIcon CoreGraphics template rendering covers stroked, filled, even-odd, dashed, medium, scaled, invalid, and fallback icons",
              allIconsValid && iconVariantsOK)
    }
}
