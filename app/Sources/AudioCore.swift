import AVFoundation
import Combine
import CoreAudio
import Foundation
import os

// macOS 27 deprecated AVAudio's connect, installTap and play, which raise on failure, for ones that throw: these call the new ones there.
// ponytail: compiler(>=6.4) stands in for "the macOS 27 SDK" (they came together); an older SDK has only the old calls
extension AVAudioEngine {
    func link(_ a: AVAudioNode, to b: AVAudioNode, format f: AVAudioFormat?) throws {
        #if compiler(>=6.4)
        if #available(macOS 27, *) { try connectNode(a, to: b, format: f) } else { connect(a, to: b, format: f) }
        #else
        connect(a, to: b, format: f)
        #endif
    }
}
extension AVAudioNode {
    func tap(onBus bus: AVAudioNodeBus, bufferSize n: AVAudioFrameCount, format f: AVAudioFormat?, block: @escaping AVAudioNodeTapBlock) throws {
        #if compiler(>=6.4)
        if #available(macOS 27, *) { try __installTap(onBus: bus, bufferSize: n, format: f, error: (), block: block) }  // (): the NSError** the importer turned into throws
        else { installTap(onBus: bus, bufferSize: n, format: f, block: block) }
        #else
        installTap(onBus: bus, bufferSize: n, format: f, block: block)
        #endif
    }
}
extension AVAudioPlayerNode {
    func start() throws {
        #if compiler(>=6.4)
        if #available(macOS 27, *) { try playAudio() } else { play() }
        #else
        play()
        #endif
    }
}

/// One buffer in another format (rate, channels, sample type): the mic to 16 kHz mono for recognition, speech to the player's.
/// whole: b is all there is (a line from Kokoro/ElevenLabs), so flush the resampler's tail instead of holding it for the next call.
func convert(_ b: AVAudioPCMBuffer, _ c: AVAudioConverter, _ to: AVAudioFormat, whole: Bool = false) -> AVAudioPCMBuffer? {
    defer { if whole { c.reset() } }
    guard let out = AVAudioPCMBuffer(pcmFormat: to, frameCapacity: AVAudioFrameCount(Double(b.frameLength) * to.sampleRate / b.format.sampleRate) + 32) else { return nil }
    var fed = false, err: NSError?
    c.convert(to: out, error: &err) { _, status in
        if fed { status.pointee = whole ? .endOfStream : .noDataNow; return nil }
        fed = true; status.pointee = .haveData; return b
    }
    return err == nil && out.frameLength > 0 ? out : nil
}

/// 16-bit mono PCM as a WAV file, for AVAudioPlayer (Settings' voice test).
func wav(_ pcm: Data, rate: UInt32) -> Data {
    var d = Data()
    func put<T: FixedWidthInteger>(_ v: T) { withUnsafeBytes(of: v.littleEndian) { d.append(contentsOf: $0) } }
    d += Data("RIFF".utf8); put(UInt32(36 + pcm.count)); d += Data("WAVEfmt ".utf8)
    put(UInt32(16)); put(UInt16(1)); put(UInt16(1)); put(rate); put(rate * 2); put(UInt16(2)); put(UInt16(16))
    d += Data("data".utf8); put(UInt32(pcm.count)); d += pcm
    return d
}

/// A buffer's loudness, 0…1 (−50 dB…−5 dB), for the waveforms.
func level(_ b: AVAudioPCMBuffer, channel: Int = 0) -> Float {
    guard let ch = b.floatChannelData, b.frameLength > 0 else { return 0 }
    let idx = max(0, min(channel, Int(b.format.channelCount) - 1))
    var sum: Float = 0
    for i in 0..<Int(b.frameLength) { sum += ch[idx][i] * ch[idx][i] }
    return max(0, min(1, (20 * log10(max(sqrt(sum / Float(b.frameLength)), 1e-6)) + 50) / 45))
}

/// The waveforms' levels, apart from Voice so 40 updates a second redraw only the bars.
final class Meter: ObservableObject {
    @Published var you = [Float](repeating: 0, count: 48)
    @Published var chief = [Float](repeating: 0, count: 48)
}


/// Whether the output the voice plays on (the picked one, else the default) is muted (then a preview isn't worth a session).
func outputMuted() -> Bool {
    guard let dev = AudioPick.output.connected ?? systemAudioDevice(.output) else { return false }
    var m = UInt32(0), size = UInt32(MemoryLayout<UInt32>.size)
    var a = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyMute, mScope: kAudioDevicePropertyScopeOutput, mElement: kAudioObjectPropertyElementMain)
    return AudioObjectGetPropertyData(dev, &a, 0, nil, &size, &m) == noErr && m != 0
}

// MARK: Audio devices (Settings › Chat & voice › Microphone & speakers)

/// A Core Audio device the voice can use: its UID (stable across unplugging; what's saved) and its name.
struct AudioDevice: Hashable { let uid: String, name: String }

/// The mic and the speakers picked in Settings: `ud` holds the device's UID ("" or unset: the system default) and the name it had,
/// so a pick that's unplugged still reads as itself. Never the Mac's own default: that's left alone.
enum AudioPick: String {
    case input = "audioIn", output = "audioOut"
    var scope: AudioObjectPropertyScope { self == .input ? kAudioDevicePropertyScopeInput : kAudioDevicePropertyScopeOutput }
    var uid: String { ud.string(forKey: rawValue) ?? "" }
    var name: String { ud.string(forKey: rawValue + "Name") ?? "" }
    func set(_ d: AudioDevice?) { ud.set(d?.uid ?? "", forKey: rawValue); ud.set(d?.name ?? "", forKey: rawValue + "Name") }
    /// The picked device's ID while it's connected; nil with no pick or when it's gone.
    var connected: AudioObjectID? { uid.isEmpty ? nil : coreAudioDevices(scope).first { $0.1.uid == uid }?.0 }
}

/// What a pick comes to with these devices connected: the system default (no pick), the pick, or the default standing in for a
/// pick that isn't connected.
enum AudioRoute: String { case system, picked, missing }
func audioRoute(_ uid: String, _ present: [AudioDevice]) -> AudioRoute { uid.isEmpty ? .system : present.contains { $0.uid == uid } ? .picked : .missing }

/// The devices with channels in this scope, as Settings lists them. --unittest and --uitest get `AudioDevices.fake` instead: no
/// real names in a screenshot, and a CI Mac with no audio hardware still has a list.
func coreAudioDevices(_ scope: AudioObjectPropertyScope) -> [(AudioObjectID, AudioDevice)] {
    if let fake = AudioDevices.fake { return (scope == kAudioDevicePropertyScopeInput ? fake.0 : fake.1).enumerated().map { (AudioObjectID(9000 + $0.offset), $0.element) } }
    let sys = AudioObjectID(kAudioObjectSystemObject)
    var a = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDevices, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var size = UInt32(0)
    guard AudioObjectGetPropertyDataSize(sys, &a, 0, nil, &size) == noErr, size > 0 else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(sys, &a, 0, nil, &size, &ids) == noErr else { return [] }
    return ids.compactMap { id in
        // Voice processing's own aggregate (VPAUAggregateAudioDevice), the system's and ours (duplexDevice), and other hidden devices
        // aren't anything to pick
        guard audioChannels(id, scope) > 0, audioUInt(id, kAudioDevicePropertyIsHidden) == 0,
              let uid = audioString(id, kAudioDevicePropertyDeviceUID), !uid.isEmpty, !uid.hasPrefix("VPAUAggregate"), !uid.hasPrefix("CADefaultDeviceAggregate"), !uid.hasPrefix("dev.greenlight.voice."),
              let name = audioString(id, kAudioObjectPropertyName) else { return nil }
        return (id, AudioDevice(uid: uid, name: name))
    }
}

/// The Mac's default input or output device.
func systemAudioDevice(_ p: AudioPick) -> AudioObjectID? {
    let id = audioUInt(AudioObjectID(kAudioObjectSystemObject), p == .input ? kAudioHardwarePropertyDefaultInputDevice : kAudioHardwarePropertyDefaultOutputDevice)
    return id.flatMap { $0 == 0 ? nil : $0 }
}

/// Points an I/O unit's `element` at the picked device: element 0 of an input-only or output-only engine's unit, or one side of the
/// voice-processing unit (1 the mic, 0 the output). With no pick, a unit still on the default is left alone, so it keeps following the
/// system default as before, and one pinned earlier (a pick since cleared) goes back to the default. A pick that isn't connected, or
/// one the unit refuses (gone between the listing and the set), gets the system default. Returns the route it took (the tests read it).
@discardableResult func pinAudio(_ unit: AudioUnit?, _ p: AudioPick, element: AudioUnitElement = 0) -> AudioRoute {
    guard let unit else { return p.uid.isEmpty ? .system : .missing }
    let size = UInt32(MemoryLayout<AudioDeviceID>.size), picked = p.connected
    func set(_ id: AudioObjectID) -> Bool { var id = id; return AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, element, &id, size) == noErr }
    if p.uid.isEmpty {
        var cur = AudioDeviceID(0), n = size
        if let def = systemAudioDevice(p), AudioUnitGetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, element, &cur, &n) == noErr, cur != def { _ = set(def) }
        return .system
    }
    if let picked, set(picked) { return .picked }
    if picked != nil { liveLog.error("voice: couldn't set the \(p.rawValue, privacy: .public) device") }
    if let def = systemAudioDevice(p) { _ = set(def) }
    return .missing
}

/// A private device (this process only) of a mic and an output, for voice mode without voice processing: macOS runs an engine's
/// input and output on one unit, so one device has to carry both (as the system's own default aggregate does). The output's clock
/// leads and the mic's drift is corrected. Destroy it with AudioHardwareDestroyAggregateDevice once the engine is off it.
func duplexDevice(_ mic: AudioObjectID, _ out: AudioObjectID) -> AudioObjectID? {
    guard let m = audioString(mic, kAudioDevicePropertyDeviceUID), let o = audioString(out, kAudioDevicePropertyDeviceUID) else { return nil }
    let d: [String: Any] = [kAudioAggregateDeviceUIDKey: "dev.greenlight.voice.\(UUID().uuidString)", kAudioAggregateDeviceNameKey: "Greenlight voice",
                            kAudioAggregateDeviceIsPrivateKey: 1, kAudioAggregateDeviceMainSubDeviceKey: o,
                            kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: o], [kAudioSubDeviceUIDKey: m, kAudioSubDeviceDriftCompensationKey: 1]]]
    var id = AudioObjectID(0)
    return AudioHardwareCreateAggregateDevice(d as CFDictionary, &id) == noErr && id != 0 ? id : nil
}

extension AVAudioIONode {
    /// The node's I/O unit. macOS 27 lends it through withAudioUnit and deprecated `audioUnit` (see `link`'s note).
    func withUnit<R>(_ body: (AudioUnit?) -> R) -> R {
        #if compiler(>=6.4)
        if #available(macOS 27, *) { return withAudioUnit { u in body(u) } } else { return body(audioUnit) }
        #else
        return body(audioUnit)
        #endif
    }
    /// pinAudio on this node's unit.
    @discardableResult func pin(_ p: AudioPick, element: AudioUnitElement = 0) -> AudioRoute { withUnit { pinAudio($0, p, element: element) } }
}

private func audioUInt(_ id: AudioObjectID, _ sel: AudioObjectPropertySelector) -> UInt32? {
    var a = AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var v = UInt32(0), size = UInt32(MemoryLayout<UInt32>.size)
    return AudioObjectGetPropertyData(id, &a, 0, nil, &size, &v) == noErr ? v : nil
}
private func audioString(_ id: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String? {
    var a = AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    var s: Unmanaged<CFString>?
    let err = withUnsafeMutablePointer(to: &s) { AudioObjectGetPropertyData(id, &a, 0, nil, &size, $0) }
    return err == noErr ? s?.takeRetainedValue() as String? : nil
}
func audioChannels(_ id: AudioObjectID, _ scope: AudioObjectPropertyScope) -> Int {
    var a = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyStreamConfiguration, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    var size = UInt32(0)
    guard AudioObjectGetPropertyDataSize(id, &a, 0, nil, &size) == noErr, size > 0 else { return 0 }
    let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
    defer { raw.deallocate() }
    guard AudioObjectGetPropertyData(id, &a, 0, nil, &size, raw) == noErr else { return 0 }
    return UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self)).reduce(0) { $0 + Int($1.mNumberChannels) }
}

/// The connected mics and outputs for Settings' pickers, kept current as devices come and go.
final class AudioDevices: ObservableObject, @unchecked Sendable {  // inputs/outputs are mutated on the main queue only
    private nonisolated(unsafe) static var _shared: AudioDevices?
    /// Whether the singleton has been initialized (used by tests to verify lazy Settings tabs).
    static var isInitialized: Bool { _shared != nil }
    static func resetForTesting() { _shared = nil }
    static var shared: AudioDevices {
        if let existing = _shared { return existing }
        let created = AudioDevices()
        _shared = created
        return created
    }
    /// (inputs, outputs) under --unittest and --uitest, in place of the real ones.
    static var fake: ([AudioDevice], [AudioDevice])? = unittest || uitest
        ? ([AudioDevice(uid: "test-mic", name: "Built-in Microphone"), AudioDevice(uid: "test-usb", name: "USB Headset")],
           [AudioDevice(uid: "test-spk", name: "Built-in Speakers"), AudioDevice(uid: "test-usb", name: "USB Headset")]) : nil
    @Published private(set) var inputs = [AudioDevice]()
    @Published private(set) var outputs = [AudioDevice]()
    private var loaded = false
    /// Posted (on the main queue) when the Mac's default input or output changes; userInfo["input"] says which.
    static let defaultsChanged = Notification.Name("greenlightAudioDefaultsChanged")
    /// Posted (on the main queue, after the lists are current) when a device comes or goes.
    static let listChanged = Notification.Name("greenlightAudioDevicesChanged")
    private let halQueue = DispatchQueue(label: "greenlight.audio.devices", qos: .userInitiated)
    private init() {
        // Keep initial CoreAudio HAL device enumeration and property listener registration off the main thread.
        let q = halQueue
        q.async { [weak self] in
            let ins = coreAudioDevices(kAudioDevicePropertyScopeInput).map(\.1)
            let outs = coreAudioDevices(kAudioDevicePropertyScopeOutput).map(\.1)
            DispatchQueue.main.async {
                guard let self else { return }
                self.inputs = ins
                self.outputs = outs
                self.loaded = true
            }
            let sys = AudioObjectID(kAudioObjectSystemObject)
            var a = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDevices, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
            AudioObjectAddPropertyListenerBlock(sys, &a, q) { [weak self] _, _ in
                let nextIns = coreAudioDevices(kAudioDevicePropertyScopeInput).map(\.1)
                let nextOuts = coreAudioDevices(kAudioDevicePropertyScopeOutput).map(\.1)
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.inputs = nextIns
                    self.outputs = nextOuts
                    self.loaded = true
                    NotificationCenter.default.post(name: AudioDevices.listChanged, object: nil)
                }
            }
            for sel in [kAudioHardwarePropertyDefaultInputDevice, kAudioHardwarePropertyDefaultOutputDevice] {
                var d = AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
                let input = sel == kAudioHardwarePropertyDefaultInputDevice
                AudioObjectAddPropertyListenerBlock(sys, &d, .main) { _, _ in NotificationCenter.default.post(name: AudioDevices.defaultsChanged, object: nil, userInfo: ["input": input]) }
            }
        }
    }
    func refresh() {
        inputs = coreAudioDevices(kAudioDevicePropertyScopeInput).map(\.1)
        outputs = coreAudioDevices(kAudioDevicePropertyScopeOutput).map(\.1)
        loaded = true
    }
    /// Non-blocking snapshot of the published device list for UI pickers.
    func currentList(_ p: AudioPick) -> [AudioDevice] { p == .input ? inputs : outputs }
    func list(_ p: AudioPick) -> [AudioDevice] {
        if !loaded { refresh() }
        return currentList(p)
    }
}

/// Dictation's recording: Settings' mic (else the default) into its own `url` (another window's may be recording or being transcribed) as 16 kHz mono 16-bit WAV, each buffer's level to `meter`.
/// An engine, not AVAudioRecorder: that one can't be pointed at a device. The engine stops itself when the devices change (the mic
/// unplugged, AirPods switching format as their mic opens): it starts again on the new format, the picked mic else the default, into
/// the same file. Only if it can't (or keeps changing) does `lost` say so, and what it heard until then is kept.
final class Dictation: @unchecked Sendable {  // `file` is under `lock`; the rest is touched on the main thread only
    let engine = AVAudioEngine()
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("greenlight-voice-\(UUID().uuidString).wav")
    private let lock = NSLock()
    private var file: AVAudioFile?  // the tap writes only while it's here; stop() takes it away first
    private var obs: NSObjectProtocol?
    private let meter: (Float) -> Void
    private var restarts = 0, lastChange = Date.distantPast  // a device that changes again on every start gets three, then `lost`

    init?(meter: @escaping (Float) -> Void, lost: @escaping () -> Void) {
        self.meter = meter
        let wav: [String: Any] = [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 16000, AVNumberOfChannelsKey: 1,
                                  AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false]
        guard let f = try? AVAudioFile(forWriting: url, settings: wav, commonFormat: .pcmFormatFloat32, interleaved: false) else { return nil }
        file = f
        guard run() else { try? FileManager.default.removeItem(at: url); return nil }
        // Apple: don't stop or free the engine inside its own configuration-change notification. Recover (or give up, which frees
        // it) on the next turn of the main queue.
        obs = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in DispatchQueue.main.async {
            guard let self, self.obs != nil else { return }  // stopped meanwhile
            self.engine.stop(); self.engine.inputNode.removeTap(onBus: 0)
            self.restarts = Date().timeIntervalSince(self.lastChange) < 5 ? self.restarts + 1 : 1  // only changes close together count
            self.lastChange = Date()
            if self.restarts > 3 || !self.run() { lost() }
        } }
    }

    /// Taps the mic in its current format and starts the engine; false when there's no mic or it won't start.
    private func run() -> Bool {
        let input = engine.inputNode
        if !AudioPick.input.uid.isEmpty { input.pin(.input) }  // nothing picked: the engine follows the default as AVAudioRecorder did
        lock.lock(); let fmt = file?.processingFormat; lock.unlock()
        let inF = input.outputFormat(forBus: 0)
        guard let fmt, inF.sampleRate > 0, inF.channelCount > 0,  // no mic: a tap would raise, not throw
              let conv = AVAudioConverter(from: inF, to: fmt) else { return false }
        if inF.channelCount > 1 { conv.channelMap = [0] }
        let meter = meter
        do {
            try input.tap(onBus: 0, bufferSize: 1024, format: inF) { [weak self] b, _ in
                guard let self, let m = convert(b, conv, fmt) else { return }
                self.lock.lock(); try? self.file?.write(from: m); self.lock.unlock()
                let l = level(m)
                DispatchQueue.main.async { meter(l) }
            }
            engine.prepare(); try engine.start()
            return true
        } catch { input.removeTap(onBus: 0); return false }
    }

    /// Stops recording and finishes the WAV: close() writes its header (on macOS 14, dropping the last reference to it does).
    func stop() {
        if let obs { NotificationCenter.default.removeObserver(obs) }
        obs = nil
        engine.stop(); engine.inputNode.removeTap(onBus: 0)
        lock.lock(); let f = file; file = nil; lock.unlock()
        if #available(macOS 15, *) { f?.close() }
    }
}

