import AVFoundation
import Foundation

/// 手机上拉下来的一段录音。.bin 是手环原始数据（跟 Mac 上存的格式一样），.caf 能直接播放，.json 是说明。
struct PulledMeta: Codable, Sendable {
    let base: String
    let live: Bool
    let start, end: Int
    let seconds: Double
    let wireBytes, fileSize: Int
    let complete: Bool
    let createdAt: Int
    let levels: [Double]
    let voiced: [Int]
    let voicedSec: Double
    var remote: String?      // 传到 Mac 后的名字
    var kept: Bool?          // 只拉到约 99%，手环里留了一份
    var doneAt: Int?         // 什么时候看到 Mac 识别完的，从这时起算 24 小时

    /// 没收藏的话，声音留到什么时候
    var until: Date? { doneAt.map { Date(timeIntervalSince1970: Double($0) + BandFiles.grace) } }
}

enum BandFiles {
    /// 识别完以后，没收藏的声音再留 24 小时
    nonisolated(unsafe) static var grace = 86400.0

    /// 刚拉下来的，和识别完还没到 24 小时的
    static var dir: URL = .documentsDirectory.appending(path: "手环录音")
    /// 收藏的，长期留在手机
    static var keepDir: URL { dir.deletingLastPathComponent().appending(path: "收藏录音") }

    static func prepare() throws { for d in [dir, keepDir] { try FileManager.default.createDirectory(at: d, withIntermediateDirectories: true) } }

    static func kept() -> Set<String> { Set(((try? FileManager.default.contentsOfDirectory(atPath: keepDir.path)) ?? []).filter { $0.hasSuffix(".caf") }) }

    static func keep(_ base: String, as audio: String) throws {
        try prepare()
        let to = keepDir.appending(path: audio)
        if !FileManager.default.fileExists(atPath: to.path) { try FileManager.default.moveItem(at: url(base, "caf"), to: to) }
    }

    static func remove(_ base: String) { for e in ["json", "caf", "bin"] { try? FileManager.default.removeItem(at: url(base, e)) } }

    static func setRemote(_ base: String, _ name: String?) throws { try update(base) { $0.remote = name; $0.doneAt = nil } }

    static func update(_ base: String, _ change: (inout PulledMeta) -> Void) throws {
        var m = try JSONDecoder().decode(PulledMeta.self, from: Data(contentsOf: url(base, "json")))
        change(&m)
        try JSONEncoder().encode(m).write(to: url(base, "json"), options: .atomic)
    }

    static func url(_ base: String, _ ext: String) -> URL { dir.appending(path: "\(base).\(ext)") }

    static func freeBytes() -> Int64 {
        #if os(macOS)
        return .max
        #else
        return (try? dir.deletingLastPathComponent().resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]).volumeAvailableCapacityForImportantUsage) ?? .max
        #endif
    }

    static func list() -> [PulledMeta] {
        let files = (try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? []
        return files.filter { $0.pathExtension == "json" }
            .compactMap { try? JSONDecoder().decode(PulledMeta.self, from: Data(contentsOf: $0)) }
            .filter { FileManager.default.fileExists(atPath: url($0.base, "bin").path) }
            .sorted { $0.start > $1.start }
    }

    static func stamp(_ t: Int) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = .current
        f.dateFormat = "yyyyMMdd_HHmmss"
        return f.string(from: Date(timeIntervalSince1970: Double(t)))
    }

    enum Outcome: Sendable { case saved(PulledMeta), duplicate, tooShort, unreadable(Int) }

    /// 传输时边收边写的 .part 变成正式录音。同一段（开始时间相差 5 秒内）只留更完整的一份。
    static func finish(part: URL, live: Bool, info: SegmentInfo?, complete: Bool, kept: Bool = false, recordSize: Int? = nil) throws -> Outcome {
        let raw = [UInt8](try Data(contentsOf: part))
        let a = live ? AudioParser.live(raw, recordSize: recordSize) : AudioParser.offline(raw)
        if a.frames.isEmpty, raw.isEmpty || live {
            try FileManager.default.removeItem(at: part)
            return .tooShort
        }
        if live, a.frames.count < 75 {   // 不到 1.5 秒，跟 Mac 端一样当成误触
            try FileManager.default.removeItem(at: part)
            return .tooShort
        }
        let now = Int(Date().timeIntervalSince1970)
        guard let caf = CAF.build(a.frames) else {
            // 解不出来也不删，改个名留着，回头还能在电脑上救
            try FileManager.default.moveItem(at: part, to: unique("unreadable_\(stamp(now))", "bin"))
            return .unreadable(raw.count)
        }
        let start = (info?.start).flatMap { $0 > 1_700_000_000 ? $0 : nil } ?? a.firstTs ?? now - Int(caf.seconds)
        let twins = live ? [] : list().filter { !$0.live && abs($0.start - start) <= 5 }
        if twins.contains(where: { $0.wireBytes >= raw.count }) {
            try FileManager.default.removeItem(at: part)
            return .duplicate
        }
        let bin = unique((live ? "live_" : "offline_") + stamp(start) + (kept ? "_keep99" : complete ? "" : "_partial"), "bin")
        let base = bin.deletingPathExtension().lastPathComponent
        try FileManager.default.moveItem(at: part, to: bin)
        try caf.data.write(to: url(base, "caf"), options: .atomic)
        let w = Wave.analyze(url(base, "caf"))
        let m = PulledMeta(base: base, live: live, start: start, end: max(info?.end ?? 0, start + Int(caf.seconds)), seconds: caf.seconds,
                           wireBytes: raw.count, fileSize: info?.size ?? 0, complete: complete || kept, createdAt: now,
                           levels: w.levels, voiced: w.voiced, voicedSec: w.voicedSec, kept: kept ? true : nil)
        try JSONEncoder().encode(m).write(to: url(base, "json"), options: .atomic)
        for t in twins { remove(t.base) }
        return .saved(m)
    }

    private static func unique(_ base: String, _ ext: String) -> URL {
        var u = url(base, ext), n = 1
        while FileManager.default.fileExists(atPath: u.path) { u = url("\(base)_\(n)", ext); n += 1 }
        return u
    }

    /// 上次传到一半 App 被关掉，剩下的 .part 在这里捡回来
    static func recover() -> Int {
        let files = (try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? []
        return files.filter { $0.pathExtension == "part" }.reduce(0) { n, f in
            if case .saved = try? finish(part: f, live: f.lastPathComponent.hasPrefix("live"), info: nil, complete: false) { return n + 1 }
            return n
        }
    }
}

/// 72 格波形，算法照 Mac 端 analyze_wav_timeline
enum Wave {
    static func analyze(_ url: URL, bins: Int = 72) -> (levels: [Double], voiced: [Int], voicedSec: Double) {
        let none = ([Double](), [Int](), 0.0)
        guard let f = try? AVAudioFile(forReading: url), f.length > 0 else { return none }
        let sr = f.processingFormat.sampleRate, total = Double(f.length)
        let win = AVAudioFrameCount(max(sr / 20, min(sr * 0.2, total / Double(bins))))
        guard let buf = AVAudioPCMBuffer(pcmFormat: f.processingFormat, frameCapacity: win) else { return none }
        var db: [Double] = []
        while f.framePosition < f.length {
            guard (try? f.read(into: buf, frameCount: win)) != nil, buf.frameLength > 0, let p = buf.floatChannelData?[0] else { break }
            var s = 0.0
            for i in 0..<Int(buf.frameLength) { s += Double(p[i]) * Double(p[i]) }
            db.append(20 * log10(max(1 / 32768, (s / Double(buf.frameLength)).squareRoot())))
        }
        guard !db.isEmpty else { return none }
        let floor = db.sorted()[Int(Double(db.count) * 0.15)], th = max(-52, min(-34, floor + 9))
        var levels: [Double] = [], voiced: [Int] = []
        for b in 0..<bins {
            let i0 = min(db.count - 1, b * db.count / bins), i1 = min(db.count, max(i0 + 1, (b + 1) * db.count / bins))
            let peak = db[i0..<i1].max()!
            levels.append(max(6, min(100, ((peak + 66) / 50 * 100).rounded())))
            voiced.append(peak >= th ? 1 : 0)
        }
        return (levels, voiced, Double(db.filter { $0 >= th }.count) * total / sr / Double(db.count))
    }
}
