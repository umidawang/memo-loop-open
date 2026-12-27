import AVFoundation
import SoundAnalysis

/// 一段录音里哪儿有人说话。
/// 识别过的以逐句时间为准，再用系统自带的声音分类补漏、去掉长句里的空白；没识别的只靠声音分类。
/// 规则是拿 Mac 上 36 段真实录音（11 小时）对着逐句时间比出来的，改数字要重测。
enum Voice {
    typealias Span = ClosedRange<Double>
    static let hop = 0.1

    private final class Ear: NSObject, SNResultsObserving {
        var p: [Float]
        init(_ n: Int) { p = .init(repeating: 0, count: n) }
        func request(_ request: SNRequest, didProduce result: SNResult) {
            guard let c = result as? SNClassificationResult, !p.isEmpty else { return }
            let v = ["speech", "whispering", "shout"].reduce(Float(0)) { $0 + Float(c.classification(forIdentifier: $1)?.confidence ?? 0) }
            let a = Int(c.timeRange.start.seconds / hop), b = Int(c.timeRange.end.seconds / hop)
            for i in max(0, a)...max(0, b) where i < p.count { p[i] = max(p[i], v) }
        }
    }

    /// 每 0.1 秒像不像人说话，0 到 1。空的就是分析不了
    static func listen(_ url: URL) -> [Float] {
        guard let f = try? AVAudioFile(forReading: url), f.length > 0,
              let q = try? SNClassifySoundRequest(classifierIdentifier: .version1), let a = try? SNAudioFileAnalyzer(url: url) else { return [] }
        q.windowDuration = CMTime(seconds: 1, preferredTimescale: 48000)
        q.overlapFactor = 0.5
        let ear = Ear(Int(Double(f.length) / f.processingFormat.sampleRate / hop) + 1)
        guard (try? a.add(q, withObserver: ear)) != nil else { return [] }
        a.analyze()
        return ear.p
    }

    /// 听过的记下来，下次打开不用再等
    static func cached(_ url: URL) -> [Float] {
        let dir = URL.cachesDirectory.appending(path: "voice"), at = dir.appending(path: url.deletingPathExtension().lastPathComponent + ".p")
        if let d = try? Data(contentsOf: at), !d.isEmpty { return d.map { Float($0) / 255 } }
        let p = listen(url)
        if !p.isEmpty {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            try? Data(p.map { UInt8(min(1, max(0, $0)) * 255) }).write(to: at, options: .atomic)
        }
        return p
    }

    static func spans(_ p: [Float], _ segs: [Segment], total: Double) -> [Span] {
        let n = max(p.count, Int(total / hop) + 1)
        var on = [Bool](repeating: false, count: n)
        func like(_ i: Int) -> Float { i < p.count ? p[i] : 0 }
        for i in 0..<n where like(i) > (segs.isEmpty ? 0.1 : 0.35) { on[i] = true }
        for s in segs where s.e > s.s {
            // 又长又没几个字的“一句”，里面多半是空白，只留听着像人声的
            let solid = p.isEmpty || s.e - s.s < 20 && Double(s.t.count) / (s.e - s.s) >= 1.5
            for i in max(0, Int(s.s / hop))..<max(1, Int((s.e / hop).rounded(.up))) where i < n && (solid || like(i) > 0.1) { on[i] = true }
        }
        // 停顿不到 1 秒算连着，零碎的不要，两头各留 0.3 秒
        var runs: [(Int, Int)] = [], i = 0
        while i < n {
            guard on[i] else { i += 1; continue }
            var j = i
            while j < n, on[j] { j += 1 }
            if let l = runs.last, i - l.1 <= 10 { runs[runs.count - 1].1 = j } else { runs.append((i, j)) }
            i = j
        }
        var out: [Span] = []
        for (a, b) in runs where b - a >= 2 {
            let lo = max(0, Double(a - 3) * hop), hi = min(total, Double(b + 3) * hop)
            guard hi > lo else { continue }
            if let l = out.last, lo <= l.upperBound { out[out.count - 1] = l.lowerBound...max(l.upperBound, hi) } else { out.append(lo...hi) }
        }
        return out
    }

    static func seconds(_ v: [Span]) -> Double { v.reduce(0) { $0 + $1.upperBound - $1.lowerBound } }

    /// 按人声的时间往前、往后挪，中间没人说话的不算
    static func move(_ t: Double, by d: Double, in v: [Span]) -> Double {
        var want = max(0, v.reduce(0) { $0 + min(max(0, t - $1.lowerBound), $1.upperBound - $1.lowerBound) } + d)
        for s in v {
            let len = s.upperBound - s.lowerBound
            if want < len { return s.lowerBound + want }
            want -= len
        }
        return max(0, (v.last?.upperBound ?? 0) - 0.1)
    }
}
