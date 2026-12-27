import AVFoundation
import BackgroundTasks
import Observation
import UIKit
import UserNotifications

/// 让 App 在后台一直醒着：循环放一段无声音频，跟别的 App 混着放，不打断它们。
/// iOS 不给“每隔多久叫醒一次”的权限，只有正在放声音的 App 不会被挂起。
@MainActor final class Alive {
    private var p: AVAudioPlayer?
    private var on = false
    private var seen: [NSObjectProtocol] = []
    /// 正在放录音，声音设置归播放器管
    var inUse: () -> Bool = { false }

    /// 10 秒无声的 WAV：8000 Hz、16 位、单声道
    private static let silence: Data = {
        let rate = 8000, bytes = rate * 10 * 2
        var d = Data()
        func put(_ s: String) { d.append(contentsOf: Array(s.utf8)) }
        func put(_ v: Int, _ size: Int) { for i in 0..<size { d.append(UInt8(v >> (8 * i) & 255)) } }
        put("RIFF"); put(36 + bytes, 4); put("WAVEfmt "); put(16, 4)
        put(1, 2); put(1, 2); put(rate, 4); put(rate * 2, 4); put(2, 2); put(16, 2)
        put("data"); put(bytes, 4)
        d.append(Data(count: bytes))
        return d
    }()

    func start() {
        on = true
        if seen.isEmpty {
            func on(_ n: Notification.Name, _ f: @escaping @MainActor (Alive) -> Void) {
                seen.append(NotificationCenter.default.addObserver(forName: n, object: nil, queue: .main) { [weak self] _ in MainActor.assumeIsolated { if let self { f(self) } } })
            }
            on(AVAudioSession.interruptionNotification) { $0.retry() }      // 电话、别的 App 放歌，开始和结束都会来
            on(AVAudioSession.routeChangeNotification) { $0.retry() }
            on(AVAudioSession.mediaServicesWereResetNotification) { $0.p = nil; $0.retry() }
        }
        keep()
    }

    func stop() {
        on = false
        p?.stop()
        if !inUse() { try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation) }
    }

    /// 没在放就接着放
    @discardableResult func keep() -> Bool {
        guard on, p?.isPlaying != true else { return on }
        let s = AVAudioSession.sharedInstance()
        if !inUse() {
            do {
                try s.setCategory(.playback, options: .mixWithOthers)
                try s.setActive(true)
            } catch { return false }     // 正在打电话之类，等会儿再试
        }
        if p == nil { p = try? AVAudioPlayer(data: Self.silence); p?.numberOfLoops = -1 }
        return p?.play() ?? false
    }

    var playing: Bool { p?.isPlaying == true }

    /// 播放器要把声音还给别的 App，先让一下
    func yield() { p?.pause() }

    private func retry() {
        guard on else { return }
        let bg = UIApplication.shared.beginBackgroundTask()
        Task {
            for s in [0.5, 2, 5, 10] {
                try? await Task.sleep(for: .seconds(s))
                if keep() { break }
            }
            UIApplication.shared.endBackgroundTask(bg)
        }
    }
}

/// 后台自动同步：隔一阵连一次手环，拉完就放开，再跟 Mac 同步。
/// 不一直占着手环：连着的时候它不往自己闪存里录。每连一次，正在录的那段也会从那儿断开，所以不能太勤。
@MainActor @Observable
final class AutoSync {
    struct Run: Codable { let at: Date, ok: Bool, back: Bool, text: String }
    static let choices = [30, 60, 120]
    static let taskID = (Bundle.main.bundleIdentifier ?? "") + ".refresh"

    private(set) var on = UserDefaults.standard.bool(forKey: "auto")
    private(set) var every = { $0 > 0 ? $0 : 60 }(UserDefaults.standard.integer(forKey: "autoEvery"))
    private(set) var next: Date?
    private(set) var running = false
    private(set) var runs: [Run] = UserDefaults.standard.data(forKey: "autoRuns").flatMap { try? JSONDecoder().decode([Run].self, from: $0) } ?? []
    /// 没给通知权限，停了没法提醒
    private(set) var mute = false
    /// 数据和录音都读进来了
    private(set) var ready = false

    @ObservationIgnored private let store: Store
    @ObservationIgnored private let band: Band
    @ObservationIgnored private let mac: MacSync
    @ObservationIgnored private let alive: Alive?
    @ObservationIgnored private var booting: Task<Void, Never>?
    @ObservationIgnored private var loop: Task<Void, Never>?
    /// 测试时把一分钟缩短
    @ObservationIgnored var minute = 60.0

    init(store: Store, band: Band, mac: MacSync, alive: Alive?) {
        (self.store, self.band, self.mac, self.alive) = (store, band, mac, alive)
    }

    /// 打开 App 和被系统在后台叫醒，都从这儿开始
    func boot() async {
        if booting == nil {
            booting = Task {
                await store.load()
                band.onChange = { [band, store] in store.setPulled(band.pulled) }
                await band.restore()
                ready = true
                start()
            }
        }
        await booting?.value
    }

    func set(on v: Bool) {
        on = v
        UserDefaults.standard.set(v, forKey: "auto")
        if v {
            next = Date()      // 打开就先来一次，马上看得到行不行
            start()
        } else {
            loop?.cancel()
            loop = nil
            next = nil
            alive?.stop()
            guard alive != nil else { return }
            BGTaskScheduler.shared.cancelAllTaskRequests()
            UNUserNotificationCenter.current().removePendingNotificationRequests(withIdentifiers: [Self.taskID])
        }
    }

    func set(every m: Int) {
        every = m
        UserDefaults.standard.set(m, forKey: "autoEvery")
        if on { plan(from: runs.last { $0.ok }?.at ?? Date()) }
    }

    func start() {
        guard on else { return }
        alive?.start()
        if next == nil { plan(from: runs.last?.at ?? .distantPast) }
        guard loop == nil else { return }
        loop = Task { [weak self] in
            while !Task.isCancelled {
                guard let self, self.on else { return }
                self.alive?.keep()
                if (self.next ?? .distantPast) <= Date() { await self.run() }
                let wait = min(self.minute / 2, max(self.minute / 600, self.next?.timeIntervalSinceNow ?? 1))
                try? await Task.sleep(for: .seconds(wait))
            }
        }
    }

    /// 系统偶尔会在后台叫醒 App，趁机把自动同步续上
    func woken() async {
        await boot()
        guard on else { return }
        band.log("系统在后台叫醒了 App")
        start()
        for _ in 0..<20 where running || (next ?? .distantFuture) <= Date() { try? await Task.sleep(for: .seconds(1)) }
    }

    private func plan(from t: Date, after m: Int? = nil) {
        next = max(Date(), t.addingTimeInterval(Double(m ?? every) * minute))
        guard alive != nil, let next else { return }
        let r = BGAppRefreshTaskRequest(identifier: Self.taskID)
        r.earliestBeginDate = next
        try? BGTaskScheduler.shared.submit(r)
        watch(next)
    }

    /// 自己给自己定个闹钟，每次同步就往后推。真响了，说明 App 被关掉了
    private func watch(_ next: Date) {
        let c = UNUserNotificationCenter.current(), m = UNMutableNotificationContent()
        m.title = "自动同步停了"
        m.body = "「行动」可能被系统关掉了，点开一次就接着来。"
        m.sound = .default
        let late = max(60, next.timeIntervalSinceNow + Double(every) * 60 + 1800)
        Task {
            mute = !((try? await c.requestAuthorization(options: [.alert, .sound])) ?? false)
            guard on else { return }
            try? await c.add(UNNotificationRequest(identifier: Self.taskID, content: m, trigger: UNTimeIntervalNotificationTrigger(timeInterval: late, repeats: false)))
        }
    }

    private func run() async {
        guard !band.busy else { next = Date().addingTimeInterval(minute); return }
        running = true
        defer { running = false }
        let back = UIApplication.shared.applicationState == .background
        band.log("自动同步开始\(back ? "，App 在后台" : "")\(runs.last.map { "，离上次 \(Int(Date().timeIntervalSince($0.at) / 60)) 分钟" } ?? "")")
        let (ok, text) = await band.autoPull()
        await mac.sync()         // 手环没连上也跟 Mac 同步，把识别完的取回来
        let sent = if case .failed = mac.phase { "没连上 Mac，下次再传。" } else { "" }
        runs = (runs + [Run(at: Date(), ok: ok, back: back, text: text + sent)]).suffix(20)
        UserDefaults.standard.set(try? JSONEncoder().encode(runs), forKey: "autoRuns")
        guard on else { return }
        plan(from: Date(), after: ok ? nil : min(every, 15))     // 没连上手环就早点再试
    }
}
