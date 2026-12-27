import AVFoundation
import MediaPlayer
import Observation

@MainActor @Observable
final class Player: NSObject, AVAudioPlayerDelegate {
    static let speeds: [Float] = [1, 1.25, 1.5, 2]

    private(set) var current: Recording?
    private(set) var isPlaying = false
    private(set) var time: Double = 0
    private(set) var duration: Double = 0
    private(set) var speed: Float = 1
    var error: String?
    /// 正在从 Mac 取声音的那条
    private(set) var loading: String?
    struct Wave120 { let levels: [Double]; var voiced: [Int] }
    /// 当前这段的细波形，拖进度条用
    private(set) var wave: Wave120?
    @ObservationIgnored var fetch: ((Recording) async throws -> URL)?
    /// 后台常驻的无声音频；关播放器时别把它也关了
    @ObservationIgnored var alive: Alive?

    /// 只听人声：没人说话的地方跳过去
    private(set) var voiceOnly = UserDefaults.standard.bool(forKey: "voiceOnly")
    /// 当前这段哪儿有人说话；nil 是还在找
    private(set) var voice: [Voice.Span]?
    @ObservationIgnored private var finding: Task<Void, Never>?

    private var audio: AVAudioPlayer?
    private var timer: Timer?

    override init() {
        super.init()
        let c = MPRemoteCommandCenter.shared()
        c.playCommand.addTarget { [weak self] _ in self?.remote { $0.resume() } ?? .commandFailed }
        c.pauseCommand.addTarget { [weak self] _ in self?.remote { $0.pause() } ?? .commandFailed }
        c.togglePlayPauseCommand.addTarget { [weak self] _ in self?.remote { $0.toggle() } ?? .commandFailed }
        c.skipForwardCommand.preferredIntervals = [15]
        c.skipBackwardCommand.preferredIntervals = [15]
        c.skipForwardCommand.addTarget { [weak self] _ in self?.remote { $0.step(15) } ?? .commandFailed }
        c.skipBackwardCommand.addTarget { [weak self] _ in self?.remote { $0.step(-15) } ?? .commandFailed }
        c.changePlaybackPositionCommand.addTarget { [weak self] e in
            let t = (e as? MPChangePlaybackPositionCommandEvent)?.positionTime ?? 0
            return self?.remote { $0.seek(t) } ?? .commandFailed
        }
        NotificationCenter.default.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] n in
            let raw = n.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
            let opt = n.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
            MainActor.assumeIsolated {
                if raw == AVAudioSession.InterruptionType.began.rawValue {
                    self?.pause()
                } else if AVAudioSession.InterruptionOptions(rawValue: opt).contains(.shouldResume) {
                    self?.resume()
                }
            }
        }
        // 拔耳机就停，免得录音突然外放
        NotificationCenter.default.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] n in
            let raw = n.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt
            guard raw == AVAudioSession.RouteChangeReason.oldDeviceUnavailable.rawValue else { return }
            MainActor.assumeIsolated { self?.pause() }
        }
    }

    nonisolated private func remote(_ f: @escaping @MainActor (Player) -> Void) -> MPRemoteCommandHandlerStatus {
        Task { @MainActor in f(self) }
        return .success
    }

    /// 正在放的这段传到 Mac 后换了名字，接着认它
    func renamed(_ from: String, to r: Recording?) {
        guard let c = current, c.name == from || c.name == r?.name, let r else { return }
        let more = r.segs.count != c.segs.count
        current = r
        if more, let u = audio?.url { findVoice(u) }     // 刚识别完，有逐句时间就能判得更准
    }

    func isCurrent(_ r: Recording) -> Bool { current?.name == r.name }
    func fraction(_ r: Recording) -> Double { isCurrent(r) && duration > 0 ? time / duration : 0 }

    /// 点播放键：同一段就暂停/继续，换一段就从头放
    func toggle(_ r: Recording) { isCurrent(r) && audio != nil ? toggle() : play(r) }

    func play(_ r: Recording, at t: Double = 0) {
        guard r.audio != nil else { return }
        error = nil
        loading = nil
        if isCurrent(r), audio != nil { seek(t); resume(); return }
        if let u = r.local { open(r, u, at: t); return }
        guard let fetch else { return }
        loading = r.name
        Task {
            do {
                let u = try await fetch(r)
                if loading == r.name { open(r, u, at: t) }
            } catch { if loading == r.name { self.error = error.localizedDescription } }
            if loading == r.name { loading = nil }
        }
    }

    private func open(_ r: Recording, _ url: URL, at t: Double) {
        do {
            let a = try AVAudioPlayer(contentsOf: url)
            a.enableRate = true
            a.delegate = self
            a.prepareToPlay()
            audio?.stop()
            if let old = audio?.url, old != url, Self.isTemp(old) { try? FileManager.default.removeItem(at: old) }
            audio = a
            current = r
            duration = a.duration
            wave = nil
            voice = nil
            Task {
                let w = await Task.detached { Wave.analyze(url, bins: 120) }.value
                if audio === a, !w.levels.isEmpty { wave = Wave120(levels: w.levels, voiced: w.voiced); paint() }
            }
            findVoice(url)
        } catch {
            self.error = "这段放不了：\(error.localizedDescription)"
            return
        }
        seek(t)
        resume()
    }

    private func findVoice(_ url: URL) {
        guard let a = audio, let segs = current?.segs else { return }
        let total = a.duration
        finding?.cancel()
        if !segs.isEmpty { voice = Voice.spans([], segs, total: total) }     // 有逐句时间的先用着，不用干等
        finding = Task {
            let v = await Task.detached(priority: .userInitiated) { () -> [Voice.Span]? in
                let p = Voice.cached(url)
                return p.isEmpty ? nil : Voice.spans(p, segs, total: total)
            }.value
            guard !Task.isCancelled, audio === a else { return }
            voice = v ?? voice ?? []
            paint()
        }
    }

    /// 进度条的橙色也按找到的人声来画，比只看音量准
    private func paint() {
        guard let v = voice, !v.isEmpty, let n = wave?.levels.count, n > 0, duration > 0 else { return }
        let w = duration / Double(n)
        wave?.voiced = (0..<n).map { i in
            let a = Double(i) * w, b = a + w
            return v.reduce(0) { $0 + max(0, min(b, $1.upperBound) - max(a, $1.lowerBound)) } >= w * 0.2 ? 1 : 0
        }
    }

    func setVoiceOnly(_ on: Bool) {
        voiceOnly = on
        UserDefaults.standard.set(on, forKey: "voiceOnly")
        tick()
    }

    /// 从 Mac 现取来听的，不长留
    private static func isTemp(_ u: URL) -> Bool { u.path.hasPrefix(FileManager.default.temporaryDirectory.path) }
    static func purgeTemp() {
        let d = FileManager.default.temporaryDirectory
        for f in (try? FileManager.default.contentsOfDirectory(atPath: d.path)) ?? [] where f.hasSuffix(".caf") { try? FileManager.default.removeItem(at: d.appending(path: f)) }
    }

    func resume() {
        guard let audio else { return }
        do {
            try AVAudioSession.sharedInstance().setCategory(.playback, mode: .spokenAudio)
            try AVAudioSession.sharedInstance().setActive(true)
        } catch {
            self.error = "声音打不开：\(error.localizedDescription)"
        }
        audio.rate = speed
        isPlaying = audio.play()
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
        nowPlaying()
    }

    func pause() {
        audio?.pause()
        isPlaying = false
        timer?.invalidate()
        tick()
        nowPlaying()
    }

    func toggle() { isPlaying ? pause() : resume() }

    func seek(_ t: Double) {
        guard let audio else { return }
        audio.currentTime = min(max(0, t), max(0, audio.duration - 0.05))
        tick()
        nowPlaying()
    }

    /// 前进后退。只听人声时按人声的时长算，不然退 15 秒会被弹回来
    func step(_ d: Double) {
        if voiceOnly, let v = voice, !v.isEmpty { seek(Voice.move(time, by: d, in: v)) } else { seek(time + d) }
    }

    func cycleSpeed() {
        let i = Self.speeds.firstIndex(of: speed) ?? 0
        speed = Self.speeds[(i + 1) % Self.speeds.count]
        audio?.rate = speed
        nowPlaying()
    }

    func close() {
        audio?.stop()
        audio = nil
        timer?.invalidate()
        current = nil
        wave = nil
        voice = nil
        finding?.cancel()
        loading = nil
        isPlaying = false
        time = 0
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
        alive?.yield()
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        alive?.keep()
    }

    private func tick() {
        time = audio?.currentTime ?? 0
        guard voiceOnly, isPlaying, let audio, let v = voice, !v.isEmpty, !v.contains(where: { $0.contains(time) }) else { return }
        if let next = v.first(where: { $0.lowerBound > time }) {
            audio.currentTime = next.lowerBound
            time = next.lowerBound
        } else {            // 后面没人说话了，算放完
            audio.pause()
            audio.currentTime = 0
            isPlaying = false
            timer?.invalidate()
            time = 0
        }
        nowPlaying()
    }

    private func nowPlaying() {
        guard let current else { return }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = [
            MPMediaItemPropertyTitle: current.displayTitle,
            MPMediaItemPropertyArtist: "\(current.date) \(Fmt.clock(current.ts)) · \(current.category)",
            MPMediaItemPropertyPlaybackDuration: duration,
            MPNowPlayingInfoPropertyElapsedPlaybackTime: time,
            MPNowPlayingInfoPropertyPlaybackRate: isPlaying ? Double(speed) : 0,
        ]
    }

    nonisolated func audioPlayerDidFinishPlaying(_ p: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor in
            guard p === self.audio else { return }
            self.isPlaying = false
            self.timer?.invalidate()
            self.time = 0
            self.nowPlaying()
        }
    }
}
