import Foundation
import Observation

/// 跟手环的一条连接。真机走 EALink，测试里换成模拟手环。
@MainActor protocol BandLink: AnyObject {
    var onBytes: ((BandChannel, [UInt8]) -> Void)? { get set }
    var onClose: ((String) -> Void)? { get set }
    func send(_ ch: BandChannel, _ bytes: [UInt8])
    /// 只关一个通道，别的照常
    func shut(_ ch: BandChannel)
    /// 下载通道先不收了；放开后，攒着的照样收得到
    func hold(_ on: Bool)
    func close()
}

struct BandError: LocalizedError {
    let message: String
    var pickable = false          // 可以让用户从系统列表里手动选手环
    var errorDescription: String? { message }
}

@MainActor @Observable
final class Band {
    enum Phase: Equatable { case idle, connecting, checking, pulling, failed(String, pickable: Bool) }
    struct Status {
        var battery: Int?
        var charging = false
        var recording: Bool?
        var longRecord: Bool?
        var blockers = 0
        var storageFull = false
        var firmware = ""
        var quiet: (from: Int, to: Int)?   // 免打扰时段，从零点算的秒数
        /// 手环现在不录的原因；2 和 8 的含义是在 Mac 端实测出来的
        var why: String? {
            if storageFull { return "手环存满了，拉走录音才能接着录" }
            if longRecord == false { return nil }
            if inQuiet { return "现在是免打扰时段，手环不录" }
            if charging == true { return "手环在充电，充电时不录" }
            return nil
        }
        private var inQuiet: Bool {
            guard let q = quiet else { return blockers & 2 != 0 }
            let c = Calendar.current.dateComponents([.hour, .minute], from: Date()), s = (c.hour ?? 0) * 3600 + (c.minute ?? 0) * 60
            return q.from <= q.to ? (q.from..<q.to).contains(s) : (s >= q.from || s < q.to)
        }
    }
    struct Progress { var index = 1, bytes = 0, total = 0, fraction = 0.0, perSecond = 0.0, info: SegmentInfo? }

    private(set) var phase = Phase.idle
    private(set) var status = Status()
    private(set) var progress = Progress()
    private(set) var pulled: [PulledMeta] = []
    private(set) var result: String?
    private(set) var logs: [String] = []
    private(set) var liveSeconds = 0.0
    /// 已经断开，正在等手环说这段还在不在
    private(set) var confirming = false

    /// 想要的长录音状态。每次连上手环都照这个对一遍，被别的 App 关掉也会自己改回来
    private(set) var wantLong = UserDefaults.standard.object(forKey: "longRecord") as? Bool ?? true

    /// 给官方 App 留一份：快拉完时断开，手环就不删。手环只从最早一段开始给，所以一次只能拿一段
    private(set) var keepOnBand = UserDefaults.standard.bool(forKey: "keepOnBand")

    func setKeep(_ on: Bool) {
        keepOnBand = on
        let ud = UserDefaults.standard
        ud.set(on, forKey: "keepOnBand")
        if on, ud.integer(forKey: "keepWay") == Way.none.rawValue { ud.removeObject(forKey: "keepWay") }   // 重新打开，从头再试
    }

    /// 上次读到手环状态、上次拉取的时间，报给 Mac 看
    private(set) var statusAt: Date?
    private(set) var lastPull: (at: Date, text: String)? = {
        let u = UserDefaults.standard
        return (u.object(forKey: "pullAt") as? Date).map { ($0, u.string(forKey: "pullText") ?? "") }
    }()
    /// 手环没连上时问一声 Mac：它占着就让它放开（返回 true）；它正在传录音就抛错说明
    @ObservationIgnored var freeBand: () async throws -> Bool = { false }

    var connected: Bool { link != nil }
    var busy: Bool { [.connecting, .checking, .pulling].contains(phase) }

    @ObservationIgnored var onChange: () -> Void = {}
    @ObservationIgnored private let open: (@escaping (String) -> Void) async throws -> BandLink
    /// 测试时调小，等待时间按比例缩短
    @ObservationIgnored private let scale: Double

    @ObservationIgnored private var link: BandLink?
    @ObservationIgnored private var gm = GMParser()
    @ObservationIgnored private var replies: [UInt8: GM] = [:]
    @ObservationIgnored private var ev: UInt8 = 0
    @ObservationIgnored private var work: Task<Void, Never>?
    @ObservationIgnored private var keepAlive: Task<Void, Never>?
    @ObservationIgnored private var stopping = false
    @ObservationIgnored private var note: String?

    // 正在传的离线段
    @ObservationIgnored private var receiving = false
    @ObservationIgnored private var offFile: FileHandle?
    @ObservationIgnored private var offBytes = 0
    @ObservationIgnored private var offLast = Date.distantPast
    @ObservationIgnored private var offDone = false
    @ObservationIgnored private var doneAt = Date.distantPast
    @ObservationIgnored private var offInfo: SegmentInfo?
    @ObservationIgnored private var offError: Error?
    @ObservationIgnored private var keeping = false        // 这次拉取要不要留一份
    @ObservationIgnored private var offRatio = 1.026
    @ObservationIgnored private var cut: Cut?
    @ObservationIgnored private var cutTime = Date.distantPast
    @ObservationIgnored private var cutBytes = 0
    /// 到该断的地方了；这段以前拿过；手环没说多大，断开重来
    private enum Cut { case tail, had, blind }
    /// 让手环停下又不删的办法。暂停命令它不理（真机试过），只能把传输弄断：断在半路时，手环会留着整段。
    /// shut 关掉下载通道；starve 不收数据也不发心跳，等它自己中断；none 两种都没留住
    private enum Way: Int { case shut, starve, none }
    @ObservationIgnored private var way = Way.shut
    @ObservationIgnored private var muted = false          // 不发心跳
    @ObservationIgnored private var stuck: SegmentInfo?    // 断开以后，手环报的停在哪
    @ObservationIgnored private var stuckAt = Date.distantPast
    @ObservationIgnored private var refused = false        // 手环自己说传输中断了
    @ObservationIgnored private var refusedAt = Date.distantPast
    @ObservationIgnored private var sure = false           // 手环亲口说了还留着
    @ObservationIgnored private var offFirst: Date?
    @ObservationIgnored private var lostSec = 0.0
    /// 手环报过的各段大小。通知是单独发的，会迟到，也会在刚连上时就提前到，按开始时间对回去
    @ObservationIgnored private var infos: [SegmentInfo] = []
    @ObservationIgnored private var seen: Set<Int> = []
    @ObservationIgnored private var offHead: [UInt8] = []
    @ObservationIgnored private var offStart: Int?

    // 连着蓝牙时手环直接推过来的实时语音
    @ObservationIgnored private var liveBuf: [UInt8] = []
    @ObservationIgnored private var liveSize: Int?
    @ObservationIgnored private var liveFile: FileHandle?
    @ObservationIgnored private var liveURL: URL?
    @ObservationIgnored private var liveFrames = 0
    @ObservationIgnored private var liveLast = Date.distantPast

    init(scale: Double = 1, open: @escaping (@escaping (String) -> Void) async throws -> BandLink) {
        self.scale = scale
        self.open = open
    }

    func log(_ s: String) {
        let c = Calendar.current.dateComponents([.hour, .minute, .second], from: Date())
        logs.append(String(format: "%02d:%02d:%02d ", c.hour!, c.minute!, c.second!) + s)
        if logs.count > 300 { logs.removeFirst(logs.count - 300) }
    }

    /// App 启动时调一次
    func restore() async {
        do { try BandFiles.prepare() } catch { log("建不了录音文件夹：\(error.localizedDescription)") }
        let n = await Task.detached { BandFiles.recover() }.value
        if n > 0 { log("捡回上次没传完的录音 \(n) 段") }
        reload()
    }

    func reload() {
        pulled = BandFiles.list()
        onChange()
    }

    // MARK: 按钮

    func startPull() {
        guard work == nil else { return }
        work = Task {
            await pullAll()
            work = nil
        }
    }

    /// 后台定时拉。没连上手环是常事，不当错误摆在页面上
    func autoPull() async -> (ok: Bool, text: String) {
        guard work == nil else { return (true, "正好在拉，这次跳过。") }
        let old = result
        startPull()
        await settle()
        guard case .failed(let m, _) = phase else { return (true, result ?? "") }
        phase = .idle
        result = old
        return (false, m)
    }

    /// 只连上看看状态，不动手环里的录音
    func startCheck() {
        guard work == nil else { return }
        work = Task {
            if await connect() {
                result = note ?? "连得上手环，录音没动。"
                await release()
            }
            work = nil
        }
    }

    func setLong(_ on: Bool) {
        wantLong = on
        UserDefaults.standard.set(on, forKey: "longRecord")
        startCheck()
    }

    func stop() {
        stopping = true
        log("正在停止")
    }

    /// 用完就放开。连着的时候手环不往自己闪存里录，只把实时语音推给手机，不能一直占着。
    private func release() async {
        if let l = link {
            l.onClose = nil
            l.close()
            link = nil
            log("已放开手环")
        }
        keepAlive?.cancel()
        await flushLive()
        if case .failed = phase {} else { phase = .idle }
    }

    /// 测试用：等当前动作做完
    func settle() async { await work?.value }

    // MARK: 连接

    private func pause(_ sec: Double) async { try? await Task.sleep(for: .seconds(sec * scale)) }
    private func since(_ d: Date) -> Double { Date().timeIntervalSince(d) / scale }

    private func nextEv() -> UInt8 { ev = ev >= 240 ? 1 : ev + 1; return ev }

    @discardableResult private func send(_ svc: UInt8, _ cmd: UInt8, _ tlvs: [UInt8] = []) -> UInt8 {
        let e = nextEv()
        replies[e] = nil
        link?.send(.cmd, GM.frame(e, svc, cmd, tlvs))
        return e
    }

    private func ask(_ svc: UInt8, _ cmd: UInt8, _ tlvs: [UInt8] = [], wait: Double = 2) async -> GM? {
        let e = send(svc, cmd, tlvs), t = Date()
        while link != nil, since(t) < wait {
            if let g = replies[e], g.svc == svc, g.cmd == cmd { replies[e] = nil; return g }
            await pause(0.05)
        }
        return nil
    }

    private func connect() async -> Bool {
        if link != nil { return true }
        phase = .connecting
        result = nil
        do {
            let l: BandLink
            do { l = try await open { [weak self] in self?.log($0) } } catch let e as BandError where e.pickable {
                log("问一下 Mac 是不是占着手环")
                guard try await freeBand() else { throw e }
                log("Mac 刚放开手环，再连一次")
                await pause(3)
                l = try await open { [weak self] in self?.log($0) }
            }
            gm = GMParser()
            replies = [:]
            liveBuf = []
            liveSize = nil
            infos = []
            muted = false
            link = l
            l.onBytes = { [weak self] in self?.receive($0, $1) }
            l.onClose = { [weak self] in self?.closed($0) }
            guard await ask(0x01, 0x01, wait: 4) != nil else { throw BandError(message: "通道打开了，但手环没回应。把手环从充电盒拿出来，等几秒再试。") }
            _ = await ask(0x01, 0x03, GM.timeSync(UInt32(Date().timeIntervalSince1970)))
            let unlock = await ask(0x01, 0x7B, GM.int8(1))
            l.send(.live, [0x52, 0x12, 0x01])
            log("握手完成，解锁回复 \(unlock?.ints.first.map(String.init) ?? "无")")
            phase = .checking
            await readStatus()
            await matchLong()
            guard link != nil else { throw BandError(message: "刚连上就断开了。先彻底关掉官方 MemoMind App 再试。") }
            startKeepAlive()
            return true
        } catch {
            await release()
            log("连接失败：\(error.localizedDescription)")
            phase = .failed(error.localizedDescription, pickable: (error as? BandError)?.pickable ?? false)
            return false
        }
    }

    private func readStatus() async {
        if let j = await ask(0x01, 0x02)?.json { status.firmware = j["ver"] as? String ?? "" }
        if let j = await ask(0x01, 0x06, wait: 3)?.json {
            status.battery = (j["bat"] as? NSNumber)?.intValue
            status.charging = (j["charging"] as? NSNumber)?.boolValue ?? false
            status.longRecord = (j["long_record"] as? NSNumber)?.boolValue
        }
        if let j = await ask(0x01, 0x9C)?.json { apply(blockers: j) }
        if let v = await ask(0x01, 0x9F)?.ints.first { status.recording = v != 0 }
        if let j = await ask(0x01, 0x9A)?.json {
            let s = (j["slots"] as? [[String: Any]])?.first
            status.quiet = (j["enabled"] as? NSNumber)?.boolValue == true ? (s?["s"] as? Int).flatMap { a in (s?["e"] as? Int).map { (a, $0) } } : nil
        }
        statusAt = Date()
        log("电量 \(status.battery.map { "\($0)%" } ?? "未知")，长录音\(status.longRecord == false ? "关" : "开")，拦截码 \(status.blockers)")
    }

    /// 手环上的长录音跟开关不一致就改过来，再读一次确认真改了
    private func matchLong() async {
        note = nil
        guard let now = status.longRecord, now != wantLong else { return }
        _ = await ask(0x01, 0x32, GM.int8(wantLong ? 1 : 0))
        await pause(0.3)
        if let j = await ask(0x01, 0x06, wait: 3)?.json { status.longRecord = (j["long_record"] as? NSNumber)?.boolValue }
        if let j = await ask(0x01, 0x9C)?.json { apply(blockers: j) }
        if let v = await ask(0x01, 0x9F)?.ints.first { status.recording = v != 0 }
        let ok = status.longRecord == wantLong, word = wantLong ? "打开" : "关掉"
        note = ok ? "长录音已\(word)。" : "长录音没能\(word)，再点一次开关试试。"
        log(note!)
    }

    private func apply(blockers j: [String: Any]) {
        status.blockers = (j["blockers"] as? NSNumber)?.intValue ?? 0
        status.storageFull = (j["storage_full"] as? NSNumber)?.boolValue ?? false
    }

    private func startKeepAlive() {
        keepAlive?.cancel()
        keepAlive = Task { [weak self] in
            var beat = Date()
            while !Task.isCancelled {
                guard let self, self.link != nil else { return }
                // 传输时心跳要更密：实测手环约 10 秒收不到心跳就会中断下载
                if !self.muted, self.since(beat) >= (self.phase == .pulling ? 4.5 : 12) { self.send(0x01, 0x01); beat = Date() }
                if self.liveFrames >= 45000 { await self.flushLive() }
                else if self.liveFrames > 0, self.since(self.liveLast) >= 75 { await self.flushLive() }
                await self.pause(0.5)
            }
        }
    }

    private func closed(_ why: String, hangUp: Bool = false) {
        guard let l = link else { return }
        if hangUp { l.onClose = nil; l.close() }
        link = nil
        keepAlive?.cancel()
        log(why)
    }

    // MARK: 收数据

    private func receive(_ ch: BandChannel, _ bytes: [UInt8]) {
        switch ch {
        case .cmd: for g in gm.feed(bytes) { handle(g) }
        case .offline:
            guard receiving else { return }
            do { try offFile?.write(contentsOf: bytes) } catch { offError = error; stopping = true }
            offBytes += bytes.count
            offLast = Date()
            if offFirst == nil { offFirst = offLast }
            if offStart == nil, offHead.count < 16384 {
                offHead += bytes
                offStart = AudioParser.offline(offHead).firstTs
                if offStart != nil { matchInfo() }
            }
            if keeping { watch() }   // 收到就判断，不等下一轮循环：晚一点手环可能就传完删掉了
        case .live: receiveLive(bytes)
        }
    }

    private func matchInfo() {
        guard let t = offStart else { return }
        if offInfo.map({ abs($0.start - t) > 5 }) ?? true { offInfo = infos.last { abs($0.start - t) <= 5 } }
    }

    /// 留一份：离末尾还剩一点就断。断早了手机上少一截，断晚了手环已经发完，会删
    private func watch() {
        guard cut == nil, way != .none else { return }
        let ud = UserDefaults.standard
        if let t = offStart, abs(t - ud.integer(forKey: "keptStart")) <= 5 {
            if way == .shut { ud.set(true, forKey: "keepProven") }   // 同一段又给了一遍，上次真留住了
            return halt(.had)
        }
        guard let first = offFirst else { return }
        guard let size = offInfo?.size, size > 0 else {
            // 不知道多大就不知道在哪断。确定断开能留住才敢断了重来，不然老实拉完
            if way == .shut, ud.bool(forKey: "keepProven"), offBytes >= 48 * 1024, since(first) > 3 { halt(.blind) }
            return
        }
        if size < Self.short { return }     // 一眨眼就发完了，断不及，老实收完整
        let left = Double(size) * offRatio - Double(offBytes)
        if left <= Double(min(tail, size / 2)) * offRatio { return halt(.tail) }
        // 手环约 10 秒收不到心跳就中断下载；提前一点停发，免得它在中断前就传完了
        if way == .starve, !muted, since(first) > 1, left / (Double(offBytes) / since(first)) <= 11 { muted = true; log("不再发心跳，等手环自己中断") }
    }

    /// 不到这么多字节（约 11 秒）的录音留不住
    private static let short = 24 * 1024

    /// 末尾留多少字节不取。头一次留宽些，之后照手环多发了多少来收
    private var tail: Int { let t = UserDefaults.standard.integer(forKey: "keepTail"); return t > 0 ? t : 32 * 1024 }

    private func halt(_ why: Cut) {
        cut = why
        cutBytes = offBytes
        cutTime = Date()
        muted = true
        confirming = why == .tail
        if way == .starve { link?.hold(true) } else { link?.shut(.offline) }
        log("收到 \(offBytes) 字节，\(way == .starve ? "先不收了" : "关掉下载通道")")
    }

    /// 断开以后等手环表态：报了停在哪就是还留着，报传完就是已经删了
    private func verdict() -> One? {
        if cut == .had { return since(cutTime) >= 1 ? .had : nil }
        if cut == .blind { return since(cutTime) >= 1 ? .blind : nil }
        if offDone {
            guard way == .starve else { return .slipped }
            link?.hold(false)      // 没拦住，把攒着的收完，手机上这份就是完整的
            return since(max(offLast, doneAt)) > 1.5 ? .whole : nil
        }
        sure = refused || stuck.map { $0.offset < $0.size - 512 && since(stuckAt) >= 3 } ?? false
        return sure || link == nil || stopping || since(cutTime) >= 24 ? .kept : nil
    }

    private func handle(_ g: GM) {
        defer { replies[g.ev] = g }
        switch (g.svc, g.cmd) {
        case (0x0E, 0x30):
            guard let i = SegmentInfo(g) else { return log("看不懂的大小通知：\(hex(g))") }
            infos.append(i)
            if receiving { if offStart == nil { offInfo = i } else { matchInfo() } }
            if cut != nil || muted, i.offset > 0, offStart.map({ abs(i.start - $0) <= 5 }) ?? true {
                stuck = i
                stuckAt = Date()
                log("手环停在 \(i.offset) / \(i.size) 字节，这段还在")
            } else { log("手环要传：\(BandFiles.stamp(i.start)) 起，\(max(0, i.end - i.start) / 60) 分钟，\(i.size / 1024) KB") }
        case (0x0E, 0x32):
            if g.ints.first == 0 { offDone = true; doneAt = Date(); log("手环说这段传完了") } else { refused = true; refusedAt = Date(); log("手环中断传输，状态 \(g.ints.first ?? -1)") }
        case (0x0E, 0x31): if let v = g.ints.first, v != 0 { log("下载请求被拒，状态 \(v)") }
        case (0x01, 0x14):
            if let j = g.json {
                status.battery = (j["bat"] as? NSNumber)?.intValue ?? status.battery
                status.charging = (j["charging"] as? NSNumber)?.boolValue ?? status.charging
            }
        case (0x01, 0x9D): if let j = g.json { apply(blockers: j) }
        case (0x01, 0x3C): if let v = g.ints.first { status.recording = v != 0 }
        // 没见过的通知各记一次，查问题用
        default:
            if replies[g.ev] == nil || g.svc == 0x0E, seen.insert(Int(g.svc) << 8 | Int(g.cmd)).inserted { log("手环通知 \(hex(g))") }
        }
    }

    private func hex(_ g: GM) -> String {
        String(format: "%02X/%02X ", g.svc, g.cmd) + g.payload.prefix(48).map { String(format: "%02x", $0) }.joined()
    }

    private func receiveLive(_ bytes: [UInt8]) {
        liveBuf += bytes
        let a = AudioParser.live(liveBuf, recordSize: liveSize)
        if let s = a.recordSize { liveSize = s }
        guard a.consumed > 0 else { return }
        let raw = Array(liveBuf[..<a.consumed])
        liveBuf.removeFirst(a.consumed)
        guard !a.frames.isEmpty else { return }
        do {
            if liveFile == nil {
                let u = BandFiles.dir.appending(path: "live_\(UUID().uuidString.prefix(8)).part")
                try Data().write(to: u)
                liveFile = try FileHandle(forWritingTo: u)
                liveURL = u
                log("收到实时语音，正在存")
            }
            try liveFile?.write(contentsOf: raw)
            liveFrames += a.frames.count
            liveSeconds = Double(liveFrames) / 50
            liveLast = Date()
        } catch { log("实时语音写不进去：\(error.localizedDescription)") }
    }

    private func flushLive() async {
        guard let u = liveURL else { return }
        try? liveFile?.close()
        liveFile = nil; liveURL = nil; liveFrames = 0; liveSeconds = 0
        let size = liveSize
        let r = await Task.detached { Result { try BandFiles.finish(part: u, live: true, info: nil, complete: true, recordSize: size) } }.value
        switch r {
        case .success(.saved(let m)): log("实时语音存好一段，\(Int(m.seconds)) 秒"); reload()
        case .success: break
        case .failure(let e): log("实时语音没存好：\(e.localizedDescription)")
        }
    }

    // MARK: 拉取

    private enum One { case none, whole, broken, lost, stopped, kept, had, blind, slipped }

    private static func when(_ t: Int) -> String {
        let s = Array(BandFiles.stamp(t)), today = BandFiles.stamp(Int(Date().timeIntervalSince1970)).prefix(8)
        return (String(s[..<8]) == today ? "今天 " : "\(Int(String(s[4..<6]))!)月\(Int(String(s[6..<8]))!)日 ") + "\(String(s[9..<11])):\(String(s[11..<13]))"
    }

    private func pullAll() async {
        stopping = false
        keeping = keepOnBand
        way = Way(rawValue: UserDefaults.standard.integer(forKey: "keepWay")) ?? .shut
        result = nil
        if keeping, way == .none {
            result = "两种停法都试过，手环还是会删。怕删掉，这次没拉。要拉录音就先关掉「给官方 App 留一份」。"
            return log(result!)
        }
        guard await connect() else { return }
        guard BandFiles.freeBytes() > 200_000_000 else {
            result = "手机空间不到 200 MB，先腾点地方再拉。手环里的录音没动。"
            await release()
            return
        }
        phase = .pulling
        var saved: [PulledMeta] = [], retries = 0, blinds = 0, shorts = 0, end = One.none
        while true {
            if stopping { end = .stopped; break }
            progress = Progress(index: saved.filter(\.complete).count + 1)
            let (one, meta) = await pullOne()
            end = one
            if let meta { saved.removeAll { abs($0.start - meta.start) <= 5 }; saved.append(meta) }
            let brief = keeping && meta.map { $0.fileSize > 0 && $0.fileSize < Self.short } ?? false
            if one == .whole, !keeping || brief { retries = 0; shorts += brief ? 1 : 0; await pause(1.8); continue }
            if one == .broken, retries < 2, link != nil {
                retries += 1
                log("传输断了，歇一下重试第 \(retries) 次")
                await pause(2.5)
                continue
            }
            if one == .blind, blinds < 2 {
                blinds += 1
                log("手环没说这段有多大，断开重来第 \(blinds) 次")
                await release()
                await pause(2)
                guard await connect() else { return }
                phase = .pulling
                continue
            }
            break
        }
        let whole = saved.filter(\.complete), part = saved.count - whole.count
        let min = Int((whole.reduce(0) { $0 + $1.seconds } / 60).rounded())
        let got = whole.isEmpty ? "" : "拉到 \(whole.count) 段，共 \(Swift.max(1, min)) 分钟。"
        switch end {
        case .kept:
            let last = offInfo.map { "\(Self.when($0.end)) 以后录的不在里面。" } ?? ""
            result = (saved.last { $0.kept == true }.map { "拿到\(Self.when($0.start)) 开始的一段，共 \(Swift.max(1, Int(($0.seconds / 60).rounded()))) 分钟，末尾少 \(Swift.max(1, Int(lostSec.rounded(.up)))) 秒。" } ?? "这段手机上已经有了。")
                + (sure ? "手环说这段还留着，可以去官方 App 同步。" : "手环没回话，多半还留着，去官方 App 同步一下看看。") + last
        case .had:
            result = "最早这段（\(offInfo.map { Self.when($0.start) } ?? "")）已经拿过，还留在手环里。要拿后面的，先让官方 App 同步走，或者关掉「给官方 App 留一份」再拉。"
        case .blind: result = "手环一直没说这段有多大，不敢拉到底。录音还在手环里，过会儿再试。"
        case .slipped: result = got + "这段没留住，手环已经删了；手机上这份末尾少 \(Swift.max(1, Int(lostSec.rounded(.up)))) 秒。\(way == .shut ? "下次会早点断开。" : "下次换一种停法。")"
        case .whole where keeping: result = got + "这段没留住，手环已经删了；手机上这份是完整的。"
        case .none, .whole: result = whole.isEmpty ? "手环里没有新录音。" : got + "手环已清空。"
        case .stopped: result = offError.map { "存不进手机：\($0.localizedDescription)。" } ?? (got + "已停止，没传完的还在手环里。")
        case .broken: result = got + "有一段一直传不完，先留了半截；整段还在手环里，靠近点再拉一次。"
        case .lost: result = got + "蓝牙断了\(part > 0 ? "，这段先留了半截" : "")；没传完的还在手环里，重新拉就行。"
        }
        if shorts > 0 { result = (result ?? "") + "有 \(shorts) 段只有几秒，来不及留，直接取走了。" }
        if let note { result = note + (result ?? "") }
        lastPull = (Date(), result ?? "")
        UserDefaults.standard.set(lastPull?.at, forKey: "pullAt")
        UserDefaults.standard.set(lastPull?.text, forKey: "pullText")
        log(result ?? "")
        await release()
    }

    private func pullOne() async -> (One, PulledMeta?) {
        let part = BandFiles.dir.appending(path: "offline_\(UUID().uuidString.prefix(8)).part")
        do {
            try Data().write(to: part)
            offFile = try FileHandle(forWritingTo: part)
        } catch {
            offError = error
            return (.stopped, nil)
        }
        offBytes = 0; offDone = false; offInfo = nil; offError = nil; cut = nil
        offHead = []; offStart = nil; offFirst = nil; lostSec = 0
        muted = false; stuck = nil; refused = false; sure = false
        receiving = true
        var end = One.none

        // 官方 App 用 type 1（紧凑帧，快两成多），没反应再试 2 和 0
        var types: [UInt8] = [1, 2, 0]
        next: while !types.isEmpty {
            let type = types.removeFirst(), limit = type == 1 ? 8 : types.isEmpty ? 6 : 4.5     // 真手环头一次要 5 秒才应声
            offRatio = type == 1 ? 1.026 : 52.33 / 42
            send(0x0E, 0x31, GM.int8(1) + GM.int8(type))
            log("请求离线录音，类型 \(type)")
            let t0 = Date()
            while true {
                await pause(0.1)
                let total = offInfo?.size ?? 0, got = Int(Double(offBytes) / offRatio)
                if offBytes > 0 {
                    let secs = Swift.max(0.2, Date().timeIntervalSince(offFirst ?? t0))
                    progress = Progress(index: progress.index, bytes: offBytes, total: total,
                                        fraction: total > 0 ? Swift.min(1, Double(got) / Double(total)) : 0,
                                        perSecond: Double(offBytes) / secs, info: offInfo)
                }
                if cut != nil {
                    if let v = verdict() { end = v; break next }
                    continue
                }
                if link == nil { end = .lost; break next }
                if stopping, offError != nil || total == 0 || Double(got) < Double(total) * 0.9 {   // 只差一点就让它传完
                    closed("先断开手环", hangUp: true)   // 它不理会暂停，不断开会接着传，传完就删
                    end = .stopped
                    break next
                }
                if offBytes == 0 {
                    // 传完一段才算空；完成通知单独来、没有数据，说明队列里没东西
                    if since(t0) >= limit { continue next }
                    continue
                }
                if offDone, since(offLast) > 1.2 { end = .whole; break next }
                // 整段传完后手环擦闪存要十几秒才发完成通知，多等一会儿
                let near = total > 0 ? Double(got) >= Double(total) * 0.96 : offBytes >= 500_000
                if muted, since(offLast) > 3 { halt(.tail); continue }     // 停发心跳后它自己停了
                if since(offLast) > (near ? 32 : 12) {
                    if near { end = keeping && total > 0 ? .kept : .whole } else { send(0x0E, 0x31, GM.int8(0)); end = .broken }
                    break next
                }
            }
        }
        receiving = false
        confirming = false
        do {
            try offFile?.synchronize()
            try offFile?.close()
        } catch { offError = offError ?? error }
        offFile = nil

        if end == .had {      // 手机或 Mac 上已经有几乎整段，手环里也还在，这点开头不用存
            try? FileManager.default.removeItem(at: part)
            return (end, nil)
        }
        let info = offInfo, kept = end == .kept, whole = end == .whole || end == .slipped
        if keeping { learn(end) }
        let r = await Task.detached { Result { try BandFiles.finish(part: part, live: false, info: info, complete: whole, kept: kept) } }.value
        switch r {
        case .success(.saved(let m)):
            log("存好 \(m.base)，\(Int(m.seconds)) 秒")
            reload()
            return (end, m)
        case .success(.duplicate): log("这段手机上已有更完整的，跳过"); return (end, nil)
        case .success(.unreadable(let n)): log("收到 \(n) 字节但解不出声音，原始数据留在文件夹里"); return (end, nil)
        case .success(.tooShort): return (end, nil)
        case .failure(let e):
            offError = e
            log("没存好：\(e.localizedDescription)")
            return (.stopped, nil)
        }
    }
    /// 记下这次断得怎么样，下次断得更准
    private func learn(_ end: One) {
        let ud = UserDefaults.standard, size = offInfo?.size ?? 0
        if end == .kept || end == .slipped { lostSec = max(0, (Double(size) - Double(offBytes) / offRatio) / 2100) }
        switch end {
        case .kept:
            if let t = offInfo?.start ?? offStart { ud.set(t, forKey: "keptStart") }
            guard sure, way == .shut else { return }
            ud.set(true, forKey: "keepProven")
            // 断晚过一次，就不再缩到那么小
            let floor = Double(ud.integer(forKey: "keepFloor"))
            if let s = stuck {
                let over = max(0, Double(s.offset) - Double(cutBytes) / offRatio)
                ud.set(Int(min(64 * 1024, max(8 * 1024, floor, over * 2 + 4096))), forKey: "keepTail")
                log("断开后手环又发了 \(Int(over)) 字节，下次末尾留 \(tail / 1024) KB")
            } else if refused, let f = offFirst, cutTime > f {
                // 真手环只说中断了，不报停在哪。按它多久才停下来估最多多发了多少。这次留住了，说明现在这么宽够用，只会往小收，一次最多缩一半
                let over = Double(cutBytes) / offRatio / cutTime.timeIntervalSince(f) * max(0, refusedAt.timeIntervalSince(cutTime))
                ud.set(Int(min(Double(tail), max(12 * 1024, floor, Double(tail) / 2, over + 4096))), forKey: "keepTail")
                log("断开 \(String(format: "%.2f", refusedAt.timeIntervalSince(cutTime))) 秒后手环停下，下次末尾留 \(tail / 1024) KB")
            }
        case .slipped:
            // 以前留住过，说明只是断晚了；没留住过，就换一种停法
            if ud.bool(forKey: "keepProven") {
                ud.set(min(128 * 1024, tail * 2), forKey: "keepTail")
                ud.set(tail, forKey: "keepFloor")
            } else { way = .starve; ud.set(way.rawValue, forKey: "keepWay") }
        case .whole where cut != nil: ud.set(Way.none.rawValue, forKey: "keepWay")
        default: break
        }
    }
}
