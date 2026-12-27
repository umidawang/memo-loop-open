import CryptoKit
import Foundation
import Observation
import UIKit

struct SyncConfig: Codable, Sendable {
    let token, certSha256, host, `public`: String
    let port: Int
    var lan: [String]? = nil    // 出码那一刻 Mac 的局域网地址，第一次连接时有个起点
}

extension SyncConfig {
    /// 存在 App 自己的目录里，「文件」App 看不到，也不进备份
    static let file = URL.applicationSupportDirectory.appending(path: "mac.json")

    /// 认 Mac 网页给的连接码：memoloop://link?c=…。内容不对就当没有，不往下用
    init?(code: String) {
        guard let u = URLComponents(string: code.trimmingCharacters(in: .whitespacesAndNewlines)), u.scheme?.lowercased() == "memoloop", u.host == "link",
              var b = u.queryItems?.first(where: { $0.name == "c" })?.value else { return nil }
        b = b.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
        b += String(repeating: "=", count: (4 - b.count % 4) % 4)
        guard let d = Data(base64Encoded: b), let c = try? JSONDecoder().decode(SyncConfig.self, from: d), c.valid else { return nil }
        self = c
    }

    var valid: Bool {
        func ok(_ s: String, _ re: String) -> Bool { s.range(of: "^(?:\(re))$", options: .regularExpression) != nil }
        return ok(token, "[A-Za-z0-9_-]{32,128}") && ok(certSha256, "[0-9a-f]{64}") && ok(host, "[A-Za-z0-9.-]{1,253}") && (1...65535).contains(port)
            && (`public`.isEmpty || ok(`public`, "https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?"))
            && (lan ?? []).allSatisfy { ok($0, "[0-9]{1,3}(\\.[0-9]{1,3}){3}") }
    }

    func save() throws {
        try FileManager.default.createDirectory(at: .applicationSupportDirectory, withIntermediateDirectories: true)
        try JSONEncoder().encode(self).write(to: Self.file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        var f = Self.file, v = URLResourceValues()
        v.isExcludedFromBackup = true
        try f.setResourceValues(v)
    }
}

/// 跟 Mac 通话。直连用自签证书、只认连接码里写的那张；走域名按系统规则验证书。两条路都要带密钥。
final class MacLink: NSObject, URLSessionDelegate, @unchecked Sendable {
    struct Failure: LocalizedError { let errorDescription: String? }
    let conf: SyncConfig
    private var direct: URLSession!
    private var remote: URLSession!

    init(_ conf: SyncConfig) {
        self.conf = conf
        super.init()
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 45
        c.waitsForConnectivity = false
        remote = URLSession(configuration: c)
        c.connectionProxyDictionary = [:]   // 直连不走手机上的代理
        direct = URLSession(configuration: c, delegate: self, delegateQueue: nil)
    }

    func urlSession(_ s: URLSession, didReceive ch: URLAuthenticationChallenge) async -> (URLSession.AuthChallengeDisposition, URLCredential?) {
        guard let t = ch.protectionSpace.serverTrust, let chain = SecTrustCopyCertificateChain(t) as? [SecCertificate], let leaf = chain.first,
              Self.hex(SHA256.hash(data: SecCertificateCopyData(leaf) as Data)) == conf.certSha256 else { return (.cancelAuthenticationChallenge, nil) }
        return (.useCredential, URLCredential(trust: t))
    }

    static func hex<D: Sequence>(_ d: D) -> String where D.Element == UInt8 { d.map { String(format: "%02x", $0) }.joined() }

    func request(_ base: String, _ path: String, _ q: [String: String] = [:], timeout: Double = 45) -> URLRequest {
        var u = URLComponents(string: base + path)!
        if !q.isEmpty { u.queryItems = q.map { URLQueryItem(name: $0.key, value: $0.value) } }
        var r = URLRequest(url: u.url!, timeoutInterval: timeout)
        r.setValue("Bearer \(conf.token)", forHTTPHeaderField: "Authorization")
        return r
    }

    func send(_ r: URLRequest, file: URL? = nil) async throws -> (Data, HTTPURLResponse) {
        let s: URLSession = r.url!.absoluteString.hasPrefix(conf.public + "/") ? remote : direct
        let (d, resp) = file == nil ? try await s.data(for: r) : try await s.upload(for: r, fromFile: file!)
        guard let h = resp as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        if h.statusCode >= 400 {
            let why = (try? JSONSerialization.jsonObject(with: d) as? [String: Any])?["error"] as? String
            throw Failure(errorDescription: why.map { "Mac 说：\($0)" } ?? "Mac 没接受（\(h.statusCode)）")
        }
        return (d, h)
    }

    private struct Hello: Codable { let lan: [String] }

    /// 同时试几个直连地址，谁先应声用谁
    private func race(_ bases: [String]) async -> (String, [String])? {
        await withTaskGroup(of: (String, [String])?.self) { g in
            for b in bases {
                g.addTask {
                    guard let (d, _) = try? await self.send(self.request(b, "/v1/hello", timeout: 3)), let h = try? JSONDecoder().decode(Hello.self, from: d) else { return nil }
                    return (b, h.lan)
                }
            }
            for await r in g { if let r { g.cancelAll(); return r } }
            return nil
        }
    }

    /// 返回能用的地址，以及是不是直连
    func route() async throws -> (base: String, direct: Bool) {
        let ud = UserDefaults.standard
        func url(_ h: String) -> String { "https://\(h):\(conf.port)" }
        let known = ([conf.host] + (ud.stringArray(forKey: "macLan") ?? conf.lan ?? [])).map(url)
        if let (b, lan) = await race(known) { ud.set(lan, forKey: "macLan"); return (b, true) }
        guard !conf.public.isEmpty else { throw URLError(.cannotConnectToHost) }     // 没填外网地址，只能在同一个网络里用
        // 直连不通就走域名；顺便问 Mac 现在的局域网地址，换了网络也能再连一次直的
        let (d, _) = try await send(request(conf.public, "/v1/hello", timeout: 12))
        let lan = try JSONDecoder().decode(Hello.self, from: d).lan
        ud.set(lan, forKey: "macLan")
        let fresh = lan.map(url).filter { !known.contains($0) }
        if !fresh.isEmpty, let (b, _) = await race(fresh) { return (b, true) }
        return (conf.public, false)
    }
}

/// 手机和 Mac 的同步：录音传过去识别，纪要取回来；识别完的声音从手机删掉，收藏的留下。
@MainActor @Observable
final class MacSync {
    enum Phase: Equatable { case idle, running(String), ok(Date, direct: Bool), failed(String) }
    private(set) var phase = Phase.idle
    private(set) var uploading: String?
    private(set) var problems: [String: String] = [:]
    /// Mac 那边识别有没有卡住
    private(set) var macNote: String?

    @ObservationIgnored private let store: Store
    @ObservationIgnored private let band: Band
    private var link: MacLink?
    /// 扫码或粘贴来的，等用户点头才换
    var offer: SyncConfig?
    var linked: Bool { link != nil }
    @ObservationIgnored private var running: Task<Void, Never>?
    @ObservationIgnored private var again = false
    @ObservationIgnored private var delayed: Task<Void, Never>?
    @ObservationIgnored private var base: String?

    init(store: Store, band: Band, config: URL = SyncConfig.file) {
        self.store = store
        self.band = band
        link = (try? JSONDecoder().decode(SyncConfig.self, from: Data(contentsOf: config))).flatMap { $0.valid ? MacLink($0) : nil }
        store.onEdit = { [weak self] in self?.poke() }
        band.freeBand = { [weak self] in try await self?.freeBand() ?? false }
    }

    @ObservationIgnored var onRename: (String, Recording?) -> Void = { _, _ in }
    /// 自检时关掉自动同步，免得打乱步骤
    @ObservationIgnored var auto = true

    /// 看懂了就先问一声，不直接换：换了以后录音会传到那台 Mac
    func read(code: String) {
        if let c = SyncConfig(code: code) { offer = c } else { phase = .failed("这不是连接码。在 Mac 网页的「手环同步」里点「连接手机」，再扫码或复制。") }
    }

    func connect(_ c: SyncConfig) async {
        await running?.value      // 正在传的让它传完，别传到一半换地方
        do { try c.save() } catch { phase = .failed("连接信息没存上：\(error.localizedDescription)"); return }
        UserDefaults.standard.removeObject(forKey: "macLan")
        link = MacLink(c)
        base = nil
        await sync()
    }

    /// 还有东西在等 Mac，就勤快点看
    var waiting: Bool { band.pulled.contains { $0.doneAt == nil } || !store.pendingEdits.isEmpty }

    /// 有改动，攒两秒一起传
    func poke() {
        guard auto else { return }
        delayed?.cancel()
        delayed = Task {
            try? await Task.sleep(for: .seconds(2))
            if !Task.isCancelled { await sync() }
        }
    }

    func sync() async {
        if let running { again = true; await running.value; return }
        let t = Task {
            let bg = UIApplication.shared.beginBackgroundTask()   // 切走以后还能把手头这段传完
            repeat { again = false; await once() } while again
            UIApplication.shared.endBackgroundTask(bg)
            running = nil
        }
        running = t
        await t.value
    }

    /// 识别完满 24 小时、没收藏的，声音从手机上删掉。不用连着 Mac
    func expire() {
        let now = Date()
        let old = band.pulled.filter { m in
            guard let t = m.until, t <= now else { return false }
            return m.remote.flatMap(store.rec).map { !$0.starred || $0.deleted } ?? true
        }
        guard !old.isEmpty else { return }
        old.forEach { BandFiles.remove($0.base) }
        band.reload()
    }

    private func once() async {
        expire()
        guard let link else { phase = .idle; return }
        if case .running = phase {} else { phase = .running("正在找 Mac") }
        do {
            let r = try await link.route()
            base = r.base
            try await upload(link, r.base)
            phase = .running("正在取回纪要")
            try await exchange(link, r.base)
            await tidy(link, r.base)
            await report(link, r.base)
            phase = .ok(Date(), direct: r.direct)
        } catch {
            base = nil
            uploading = nil
            phase = .failed(error is MacLink.Failure ? error.localizedDescription
                : "连不上 Mac。手机和 Mac 要连同一个 Wi-Fi 或热点" + (link.conf.public.isEmpty ? "。" : "；出门时 Mac 要开着机、联着网。"))
        }
    }

    private func upload(_ link: MacLink, _ base: String) async throws {
        let todo = band.pulled.filter { $0.remote == nil }.sorted { $0.start < $1.start }
        for (i, m) in todo.enumerated() {
            phase = .running("正在传第 \(i + 1)/\(todo.count) 段")
            uploading = m.base
            let bin = BandFiles.url(m.base, "bin")
            let sha = try await Task.detached { MacLink.hex(SHA256.hash(data: try Data(contentsOf: bin))) }.value
            var r = link.request(base, "/v1/recordings", ["sha256": sha, "live": m.live ? "1" : "0", "start": "\(m.start)", "end": "\(m.end)",
                                                           "size": "\(m.fileSize)", "complete": m.complete ? "1" : "0", "keep": m.kept == true ? "1" : "0"], timeout: 180)
            r.httpMethod = "POST"
            do {
                let (d, _) = try await link.send(r, file: bin)
                guard let name = (try JSONSerialization.jsonObject(with: d) as? [String: Any])?["name"] as? String else { throw URLError(.cannotParseResponse) }
                try BandFiles.setRemote(m.base, name)
                store.moveEdit(from: m.base, to: name)
                problems[m.base] = nil
                band.reload()
            } catch let e as MacLink.Failure {
                problems[m.base] = e.localizedDescription   // 这段有问题，别耽误后面的；文件留在手机上
            }
        }
        uploading = nil
    }

    private func exchange(_ link: MacLink, _ base: String) async throws {
        let mine = store.pendingEdits
        if !mine.isEmpty {
            var r = link.request(base, "/v1/edits")
            r.httpMethod = "POST"
            r.httpBody = try JSONEncoder().encode(mine)
            _ = try await link.send(r)
        }
        var r = link.request(base, "/v1/memo", timeout: 90)
        if let tag = store.payloadTag { r.setValue(tag, forHTTPHeaderField: "If-None-Match") }
        let (d, h) = try await link.send(r)
        if h.statusCode == 200 { try await store.replace(d, tag: h.value(forHTTPHeaderField: "ETag"), pushed: mine) } else { store.drop(mine) }
    }

    /// Mac 确认识别完才开始计时，24 小时后删；收藏的挪去长期存放。
    private func tidy(_ link: MacLink, _ base: String) async {
        for m in band.pulled {
            guard let name = m.remote else { continue }
            onRename(m.base, store.rec(name))
            guard let r = store.rec(name) else {
                // 还没识别 Mac 上就没有了：重新传，别让这段两头都没有。识别过的是在 Mac 上删掉或换成更完整的了，不能再传活
                if m.doneAt == nil { try? BandFiles.setRemote(m.base, nil) }
                continue
            }
            guard ["done", "empty"].contains(r.status) || r.deleted, let audio = r.audio else { continue }
            if r.starred, !r.deleted {
                do { try BandFiles.keep(m.base, as: audio) } catch { continue }   // 没挪成就先不删
                BandFiles.remove(m.base)
            } else if m.doneAt == nil {
                try? BandFiles.update(m.base) { $0.doneAt = Int(Date().timeIntervalSince1970) }
            }
        }
        band.reload()
        expire()
        let want = Set(store.recs.filter { $0.starred && !$0.deleted }.compactMap(\.audio))
        // 只清掉明确取消了收藏的；Mac 上对不上号的宁可留着，那可能是最后一份
        let dropped = Set(store.recs.filter { !$0.starred || $0.deleted }.compactMap(\.audio)).subtracting(want)
        for f in BandFiles.kept().intersection(dropped) { try? FileManager.default.removeItem(at: BandFiles.keepDir.appending(path: f)) }
        let missing = want.subtracting(BandFiles.kept()).subtracting(band.pulled.compactMap { $0.remote.flatMap(store.rec)?.audio })
        for (i, f) in missing.sorted().enumerated() {
            phase = .running("正在取收藏的录音 \(i + 1)/\(missing.count)")
            if let d = try? await fetch(link, base, f) {
                try? BandFiles.prepare()
                try? d.write(to: BandFiles.keepDir.appending(path: f), options: .atomic)
            }
        }
        store.refreshLocal()
    }

    private struct MacInfo: Codable { let vokie: Bool, pending: Int, hold: String }

    /// 把手环和手机的情况报给 Mac 显示。报不上不影响同步
    private func report(_ link: MacLink, _ base: String) async {
        let s = band.status, wait = band.pulled.filter { $0.remote == nil }, fading = band.pulled.filter { $0.doneAt != nil }.count
        var d: [String: Any] = ["app": Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "", "wantLong": band.wantLong, "keepOnBand": band.keepOnBand, "auto": UserDefaults.standard.bool(forKey: "auto"),
                                "waiting": wait.count, "waitingSec": Int(wait.reduce(0) { $0 + $1.seconds }),
                                "onPhone": band.pulled.count - wait.count - fading, "fading": fading, "kept": BandFiles.kept().count]
        if let at = band.statusAt {
            var b: [String: Any] = ["at": Int(at.timeIntervalSince1970), "charging": s.charging, "storageFull": s.storageFull, "firmware": s.firmware]
            b["battery"] = s.battery
            b["longRecord"] = s.longRecord
            b["recording"] = s.recording
            b["quietFrom"] = s.quiet?.from
            b["quietTo"] = s.quiet?.to
            d["band"] = b
        }
        d["log"] = Array(band.logs.suffix(200))   // 连接日志也存一份到 Mac，出问题时好查
        if let p = band.lastPull { d["pull"] = ["at": Int(p.at.timeIntervalSince1970), "text": p.text] }
        var r = link.request(base, "/v1/status", timeout: 15)
        r.httpMethod = "POST"
        r.httpBody = try? JSONSerialization.data(withJSONObject: d)
        guard let (body, _) = try? await link.send(r), let m = try? JSONDecoder().decode(MacInfo.self, from: body) else { macNote = nil; return }
        let left = band.pulled.count - wait.count - fading
        macNote = left == 0 && m.pending == 0 ? nil : !m.vokie ? "Mac 上的识别服务没开，打开它才会识别" : m.hold.isEmpty ? nil : "Mac 识别暂停：\(m.hold)"
    }

    private struct Freed: Codable { let held, busy, released: Bool }

    /// 手环一次只连一台。手机连不上时让 Mac 放开；Mac 正在传录音就不打断
    private func freeBand() async throws -> Bool {
        guard let link, let base = try? await link.route().base else { return false }
        var r = link.request(base, "/v1/release-band", timeout: 15)
        r.httpMethod = "POST"
        guard let (d, _) = try? await link.send(r), let f = try? JSONDecoder().decode(Freed.self, from: d) else { return false }
        if f.busy { throw BandError(message: "Mac 正在从手环拉录音，等它拉完再试。") }
        return f.released
    }

    private func fetch(_ link: MacLink, _ base: String, _ audio: String) async throws -> Data {
        let (d, _) = try await link.send(link.request(base, "/v1/audio", ["name": audio], timeout: 120))
        guard d.starts(with: Array("caff".utf8)) else { throw URLError(.cannotDecodeContentData) }
        return d
    }

    /// 没收藏的声音在 Mac 上，点播放时现取，听完不留
    func audio(_ r: Recording) async throws -> URL {
        guard let link, let audio = r.audio else { throw MacLink.Failure(errorDescription: "这条没有声音") }
        let to = FileManager.default.temporaryDirectory.appending(path: audio)
        if FileManager.default.fileExists(atPath: to.path) { return to }
        do {
            if base == nil { base = try await link.route().base }
            try await fetch(link, base!, audio).write(to: to, options: .atomic)
            return to
        } catch let e as MacLink.Failure { throw e } catch {
            base = nil
            throw MacLink.Failure(errorDescription: "这段声音在 Mac 上，现在连不上。点星标收藏，连上时会存到手机。")
        }
    }
}
