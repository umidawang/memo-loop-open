import AVFoundation
import CryptoKit
import Foundation

// 手环功能测试。用法见 run.sh
struct Ref: Codable { struct R: Codable { let base, sha: String; let dur: Double; let levels: [Double] }; let dir: String; let ref: [R]; let caps: [[String]] }
let work = URL(filePath: CommandLine.arguments[1])
let ref = try JSONDecoder().decode(Ref.self, from: Data(contentsOf: work.appending(path: "ref.json")))
nonisolated(unsafe) var failed = 0
func check(_ ok: Bool, _ what: String) { print(ok ? "  通过" : "  ❌ 失败", what); if !ok { failed += 1 } }
func bin(_ b: String) -> [UInt8] { [UInt8](try! Data(contentsOf: URL(filePath: "\(ref.dir)/\(b).bin"))) }
func hex(_ s: String) -> [UInt8] { stride(from: 0, to: s.count, by: 2).map { i in let a = s.index(s.startIndex, offsetBy: i); return UInt8(s[a..<s.index(a, offsetBy: 2)], radix: 16)! } }

@MainActor func scene(_ name: String, _ sim: SimBand, run: (Band) async -> Void) async -> Band {
    print("—", name)
    BandFiles.dir = work.appending(path: "out/" + UUID().uuidString)
    let b = Band(scale: 0.03) { _ in sim.reopen(); return sim }
    await b.restore()
    await run(b)
    return b
}
func sha(_ u: URL) -> String { SHA256.hash(data: try! Data(contentsOf: u)).map { String(format: "%02x", $0) }.joined() }

func codecTests() {
    print("— 命令流随机切碎再解析")
    for (n, cap) in ref.caps.enumerated() {
        let all = cap.flatMap(hex)
        var p = GMParser(), got: [GM] = [], i = 0, r = SystemRandomNumberGenerator()
        while i < all.count { let k = min(all.count - i, Int.random(in: 1...300, using: &r)); got += p.feed(Array(all[i..<i + k])); i += k }
        let used = got.reduce(0) { s, g in s + g.payload.count + 9 + (g.payload.count > 503 ? 9 : 0) }
        let cfg = got.filter { $0.svc == 1 && $0.cmd == 6 }
        check(used == all.count, "第 \(n + 1) 份：\(got.count) 条命令，\(all.count) 字节全部认出，没有剩余")
        check(!cfg.isEmpty && cfg.allSatisfy { $0.json?["bat"] != nil && $0.json?["wear_tone"] != nil }, "分片的配置回复 \(cfg.count) 条都拼完整，电量 \(cfg.first?.json?["bat"] ?? "?")%")
    }
    check(GM.frame(2, 0x0E, 0x31, GM.int8(1) + GM.int8(1)) == hex("FA000013020E3108000001010800000101") + [0x01, 0x62], "下载命令跟协议文档里的示例逐字节一致")

    print("— \(ref.ref.count) 份合成录音解码，跟 Python 端比对")
    let lock = NSLock(); nonisolated(unsafe) var bad: [String] = [], worst = 0.0, n = 0
    DispatchQueue.concurrentPerform(iterations: ref.ref.count) { k in
        let r = ref.ref[k], b = bin(r.base)
        let a = r.base.hasPrefix("live") ? AudioParser.live(b, recordSize: nil) : { let o = AudioParser.offline(b); return o.frames.isEmpty ? AudioParser.live(b, recordSize: nil) : o }()
        guard let c = CAF.build(a.frames) else { lock.withLock { bad.append(r.base + " 解不出") }; return }
        let h = SHA256.hash(data: c.data).map { String(format: "%02x", $0) }.joined()
        var diff = 0.0
        if k % 6 == 0, r.levels.count == 72 {
            let u = work.appending(path: "w\(k).caf"); try! c.data.write(to: u)
            let w = Wave.analyze(u); try? FileManager.default.removeItem(at: u)
            diff = zip(w.levels, r.levels).map { abs($0 - $1) }.reduce(0, +) / 72
        }
        lock.withLock { n += 1; if h != r.sha { bad.append(r.base) }; worst = max(worst, diff) }
    }
    check(bad.isEmpty, "\(n) 份全部逐字节一致 \(bad.prefix(6))")
    check(worst < 4, "波形跟 Python 端平均相差最多 \(String(format: "%.1f", worst)) 格（满分 100）")
}

@MainActor func engineTests() async {
    let cfg = { var p = GMParser(); return p.feed(ref.caps[0].flatMap(hex)).first { $0.svc == 1 && $0.cmd == 6 }!.payload }()
    let off = ref.ref.filter { $0.base.hasPrefix("offline") }.sorted { $0.dur < $1.dur }
    let (s1, s2, big) = (off[off.count / 4], off[off.count / 3], off.last!)
    func caf(_ b: Band, _ r: Ref.R) -> Bool { b.pulled.contains { sha(BandFiles.url($0.base, "caf")) == r.sha && $0.complete } }
    func bins(_ b: Band, _ r: Ref.R) -> Bool { b.pulled.contains { [UInt8](try! Data(contentsOf: BandFiles.url($0.base, "bin"))) == bin(r.base) } }

    var sim = SimBand([bin(s1.base), bin(big.base), bin(s2.base)], config: cfg)
    var b = await scene("正常连拉三段（最长 \(Int(big.dur / 60)) 分钟）", sim) { $0.startPull(); await $0.settle() }
    check(b.pulled.count == 3 && [s1, big, s2].allSatisfy { caf(b, $0) && bins(b, $0) }, "三段都存下，原始数据和声音跟 Mac 上的逐字节一致")
    check(sim.queue.isEmpty && b.phase == .idle && !b.connected && !sim.alive, "手环队列清空，拉完放开了手环：\(b.result ?? "")")
    check(b.status.battery == 97 && b.status.blockers == 2 && b.status.recording == true && b.status.firmware == "1.0.1.264", "电量、拦截码、录音状态、固件都读到")
    check(Array(sim.sent.prefix(3)) == ["01/01", "01/03", "01/7B"], "握手顺序正确")

    sim = SimBand([], config: cfg)
    b = await scene("手环里没录音", sim) { $0.startPull(); await $0.settle() }
    check(b.pulled.isEmpty && (b.result ?? "").hasSuffix("手环里没有新录音。"), b.result ?? "")

    sim = SimBand([bin(s1.base), bin(s2.base)], faults: [.stall(0.4)], config: cfg)
    b = await scene("传到四成卡死，自动重试", sim) { $0.startPull(); await $0.settle() }
    check(b.pulled.count == 2 && caf(b, s1) && caf(b, s2), "重试后两段完整，半截的已被完整版替换：\(b.result ?? "")")

    sim = SimBand([bin(s1.base)], faults: [.stall(0.3), .stall(0.5), .stall(0.2)], config: cfg)
    b = await scene("一直卡死", sim) { $0.startPull(); await $0.settle() }
    check(b.pulled.count == 1 && !b.pulled[0].complete && sim.queue.count == 1, "留下最长的半截，整段还在手环：\(b.result ?? "")")
    check(abs(b.pulled[0].seconds - s1.dur * 0.5) < s1.dur * 0.1, "留的是 50% 那份")

    sim = SimBand([bin(s1.base), bin(big.base)], faults: [.noDone, .drop(0.5)], config: cfg)
    b = await scene("第一段没收到完成通知，第二段蓝牙断开", sim) { $0.startPull(); await $0.settle() }
    check(caf(b, s1) && b.pulled.count == 2 && b.pulled.contains { !$0.complete } && !b.connected, b.result ?? "")
    let sim2 = SimBand([bin(big.base)], config: cfg)
    let dir = BandFiles.dir, b2 = Band(scale: 0.03) { _ in sim2 }
    await b2.restore(); b2.startPull(); await b2.settle()
    check(BandFiles.dir == dir && b2.pulled.count == 2 && caf(b2, big) && b2.pulled.allSatisfy(\.complete), "重新连上再拉，半截换成整段")

    sim = SimBand([bin(big.base)], config: cfg)
    b = await scene("传到一半点停止", sim) { b in b.startPull(); while b.progress.fraction < 0.2 { try? await Task.sleep(for: .milliseconds(2)) }; b.stop(); await b.settle() }
    try? await Task.sleep(for: .milliseconds(300))
    check(sim.queue.count == 1 && b.phase == .idle && !sim.alive, "手环不理会暂停，断开后录音没丢：\(b.result ?? "")")
    sim = SimBand([bin(big.base), bin(s1.base)], config: cfg)
    b = await scene("快传完了才点停止", sim) { b in b.startPull(); while b.progress.fraction < 0.93 { try? await Task.sleep(for: .milliseconds(1)) }; b.stop(); await b.settle() }
    check(sim.queue.count == 1 && b.pulled.count == 1 && caf(b, big), "这段收完整了才停，后一段没动：\(b.result ?? "")")

    sim = SimBand([bin(s1.base)], config: cfg)
    b = await scene("还在连接就点停止", sim) { b in b.startPull(); while !b.connected { await Task.yield() }; b.stop(); await b.settle() }
    check(!sim.sent.contains("0E/31") && sim.queue.count == 1 && b.pulled.isEmpty && !b.connected, "没发下载命令，录音没动：\(b.result ?? "")")

    sim = SimBand([], faults: [.silent], config: cfg)
    b = await scene("手环不应答", sim) { $0.startPull(); await $0.settle() }
    if case .failed(let m, _) = b.phase { check(!b.connected, m) } else { check(false, "应该报错") }

    let lv = ref.ref.first { $0.base == "live_1" }!, lb = bin(lv.base)
    sim = SimBand([bin(s1.base)], config: cfg)
    sim.live = stride(from: 0, to: lb.count, by: 4093).map { Array(lb[$0..<min(lb.count, $0 + 4093)]) }
    sim.queue = [bin(big.base)]
    b = await scene("拉取的同时手环在推实时语音", sim) { $0.startPull(); await $0.settle() }
    // 实时语音可能还在后台存盘，等它存完再数；真丢了等多久都不会有
    for _ in 0..<250 where !b.pulled.contains(where: \.live) { try? await Task.sleep(for: .milliseconds(20)) }
    let lives = b.pulled.filter(\.live)
    check(caf(b, big), "离线那段完整")
    check(abs(lives.reduce(0) { $0 + $1.seconds } - lv.dur) < 0.2, "实时语音 \(Int(lv.dur)) 秒一帧没丢，存成 \(lives.count) 段")
    if lives.isEmpty { print("    日志：", b.logs.joined(separator: "\n          "), "\n    文件：", (try? FileManager.default.contentsOfDirectory(atPath: BandFiles.dir.path)) ?? []) }
    check(lives.count == 1 && sha(BandFiles.url(lives[0].base, "caf")) == lv.sha, "手环协商说 40、实际推 49，声音仍跟标准答案逐字节一致")

    sim = SimBand([bin(s1.base)], config: cfg)
    b = await scene("只连一下看状态", sim) { $0.startCheck(); await $0.settle() }
    check(b.phase == .idle && !b.connected && sim.queue.count == 1 && !sim.sent.contains("0E/31") && b.status.battery == 97, "读到电量，没发下载命令，录音没动：\(b.result ?? "")")

    sim = SimBand([bin(s1.base)], config: cfg); sim.long = false
    b = await scene("手环长录音被关了，开关是开的，拉取时顺手改回来", sim) { $0.setLong(true); await $0.settle(); sim.alive = true; $0.startPull(); await $0.settle() }
    check(sim.long == true && b.status.longRecord == true && sim.sent.filter { $0 == "01/32" }.count == 1, "改过来并回读确认，只发了一次：\(b.logs.first { $0.contains("长录音已") } ?? "")")
    check(caf(b, s1) && b.status.quiet?.from == 79200, "不影响拉取，免打扰时段也读到")
    sim.alive = true; sim.sent = []
    b = await scene("在手机上关掉长录音", sim) { $0.setLong(false); await $0.settle() }
    check(sim.long == false && b.result == "长录音已关掉。" && !sim.sent.contains("0E/31"), b.result ?? "")
    sim = SimBand([], config: cfg); sim.long = false; sim.stubborn = true
    b = await scene("手环收了命令但没改", sim) { $0.setLong(true); await $0.settle() }
    check(b.status.longRecord == false && (b.result ?? "").contains("没能打开"), b.result ?? "")
    UserDefaults.standard.removeObject(forKey: "longRecord")

    // 给官方 App 留一份。模拟手环跟真的一样不理会暂停
    let ud = UserDefaults.standard, keys = ["keptStart", "keepTail", "keepWay", "keepProven", "keepFloor"]
    func fresh(proven: Bool = false) { for x in keys { ud.removeObject(forKey: x) }; if proven { ud.set(true, forKey: "keepProven") } }
    func again(_ b: Band) async { b.startPull(); await b.settle(); try? await Task.sleep(for: .milliseconds(150)) }
    func whole(_ b: Band, _ r: Ref.R) -> Bool { bin(r.base).starts(with: [UInt8](try! Data(contentsOf: BandFiles.url(b.pulled[0].base, "bin")))) }
    func pct(_ b: Band, _ r: Ref.R) -> Double { Double(b.pulled.first?.wireBytes ?? 0) / Double(bin(r.base).count) }
    fresh()
    sim = SimBand([bin(big.base), bin(s1.base), bin(s2.base)], config: cfg)
    b = await scene("留一份：手环里有三段", sim) { $0.setKeep(true); await again($0) }
    let k = b.pulled.first
    check(sim.queue.count == 3 && !b.connected && (b.result ?? "").contains("手环说这段还留着"), "手环里三段都还在：\(b.result ?? "")")
    check(b.pulled.count == 1 && k?.kept == true && k!.base.hasSuffix("_keep99") && pct(b, big) > 0.985 && pct(b, big) < 1 && whole(b, big),
          "拿到最早一段的 \(String(format: "%.2f", pct(b, big) * 100))%，跟原始数据逐字节一致，末尾实际少 \(String(format: "%.1f", big.dur - (k?.seconds ?? 0))) 秒")
    check((8 * 1024...20 * 1024).contains(ud.integer(forKey: "keepTail")) && ud.bool(forKey: "keepProven"), "量出手环断开后还会多发多少，下次末尾只留 \(ud.integer(forKey: "keepTail") / 1024) KB")
    await again(b)
    check(sim.queue.count == 3 && b.pulled.count == 1 && b.pulled[0].base == k!.base, "再拉一次不重复下载：\(b.result ?? "")")
    ud.removeObject(forKey: "keptStart"); let t1 = b.pulled[0].wireBytes
    await again(b)
    check(sim.queue.count == 3 && b.pulled.count == 1 && b.pulled[0].wireBytes > t1 && whole(b, big), "照学到的再拉，末尾只少 \(String(format: "%.1f", big.dur - b.pulled[0].seconds)) 秒，手环里还在")
    b.setKeep(false); await again(b)
    check(sim.queue.isEmpty && b.pulled.count == 3 && [big, s1, s2].allSatisfy { caf(b, $0) } && b.pulled.allSatisfy { $0.kept == nil }, "关掉开关再拉：三段完整，99% 那份换成整段：\(b.result ?? "")")
    b.setKeep(true)

    fresh()
    sim = SimBand([bin(big.base), bin(s1.base)], config: cfg); sim.refuses = true
    b = await scene("留一份：手环只说中断了，不报停在哪（真手环就是这样）", sim) { await again($0) }
    let r1 = b.pulled.first?.wireBytes ?? 0, tail1 = ud.integer(forKey: "keepTail")
    check(sim.queue.count == 2 && b.pulled.first?.kept == true && whole(b, big) && (b.result ?? "").contains("手环说这段还留着"), b.result ?? "")
    check((12 * 1024...32 * 1024).contains(tail1) && ud.bool(forKey: "keepProven"), "下次末尾从 32 KB 缩到 \(tail1 / 1024) KB")
    ud.removeObject(forKey: "keptStart"); await again(b)
    check(sim.queue.count == 2 && b.pulled.first?.kept == true && (b.pulled.first?.wireBytes ?? 0) > r1 && whole(b, big), "再拿一次，末尾只少 \(String(format: "%.1f", big.dur - b.pulled[0].seconds)) 秒")
    check(ud.integer(forKey: "keepTail") <= tail1, "留住了就只会往小收：\(ud.integer(forKey: "keepTail") / 1024) KB")
    ud.removeObject(forKey: "keptStart"); sim.fifo = 60_000; await again(b)
    let tail2 = ud.integer(forKey: "keepTail")
    check(sim.queue.count == 1 && tail2 == ud.integer(forKey: "keepFloor") && tail2 >= tail1, "有一次断晚了，末尾放宽到 \(tail2 / 1024) KB：\(b.result ?? "")")
    sim.fifo = 2000; sim.queue = [bin(big.base), bin(s2.base)]; BandFiles.dir = work.appending(path: "out/" + UUID().uuidString); await b.restore(); await again(b)
    check(sim.queue.count == 2 && ud.integer(forKey: "keepTail") >= tail2, "以后留住了也不再缩回去，免得又断晚：\(ud.integer(forKey: "keepTail") / 1024) KB")

    fresh()
    sim = SimBand([bin(big.base), bin(s1.base), bin(s2.base)], config: cfg); sim.careless = true
    b = await scene("留一份：关掉下载通道手环也不当回事，照样删", sim) { await again($0) }
    check(sim.queue.count == 2 && b.pulled.count == 1 && whole(b, big) && pct(b, big) > 0.985, "收到的 \(String(format: "%.1f", pct(b, big) * 100))% 留下了，如实说：\(b.result ?? "")")
    sim.hears = true; sim.pace = 10;      // 再快就卡在时间边界上，结果时好时坏
    sim.queue = [bin(big.base), bin(s2.base)]; BandFiles.dir = work.appending(path: "out/" + UUID().uuidString)
    await b.restore(); await again(b)
    check(sim.queue.count == 2 && b.pulled.first?.kept == true && whole(b, big) && pct(b, big) > 0.7, "第二次换成停发心跳，留住了，拿到 \(String(format: "%.0f", pct(b, big) * 100))%：\(b.result ?? "")")
    fresh(); ud.set(1, forKey: "keepWay"); sim.hears = false; sim.pace = 1; sim.queue = [bin(big.base), bin(s2.base)]; BandFiles.dir = work.appending(path: "out/" + UUID().uuidString)
    await b.restore(); await again(b)
    check(sim.queue.count == 1 && b.pulled.count == 1 && caf(b, big) && b.pulled[0].kept == nil, "停心跳也没用：手机上这份是完整的：\(b.result ?? "")")
    await again(b)
    check(sim.queue.count == 1 && b.pulled.count == 1, "两种都不行就不拉了：\(b.result ?? "")")
    b.setKeep(false); b.setKeep(true)
    check(ud.integer(forKey: "keepWay") == 0, "关了再开，从头再试")

    fresh(proven: true); ud.set(8 * 1024, forKey: "keepTail")
    sim = SimBand([bin(big.base), bin(s1.base)], config: cfg); sim.fifo = 60_000
    b = await scene("留一份：以前留住过，这次断晚了", sim) { await again($0) }
    check(sim.queue.count == 1 && whole(b, big) && ud.integer(forKey: "keepTail") == 16 * 1024 && ud.integer(forKey: "keepWay") == 0, b.result ?? "")
    fresh()
    sim = SimBand([bin(s1.base)], config: cfg); sim.mum = true
    b = await scene("留一份：断开后手环一声不吭", sim) { await again($0) }
    check(sim.queue.count == 1 && b.pulled.first?.kept == true && (b.result ?? "").contains("多半还留着"), b.result ?? "")
    if let tiny = off.first(where: { $0.dur > 2 && bin($0.base).count < 40_000 }) {
        fresh()
        sim = SimBand([bin(tiny.base), bin(s1.base), bin(s2.base)], config: cfg)
        b = await scene("留一份：最早一段只有 \(Int(tiny.dur)) 秒", sim) { await again($0) }
        check(sim.queue.count == 2 && b.pulled.count == 2 && caf(b, tiny) && b.pulled.contains { $0.kept == true } && ud.integer(forKey: "keepWay") == 0, "短的完整取走，接着留住下一段：\(b.result ?? "")")
    }
    fresh()
    sim = SimBand([bin(big.base), bin(s1.base)], config: cfg); sim.noInfo = 99
    b = await scene("留一份：没报大小，也还不确定断开能留住", sim) { await again($0) }
    check(sim.queue.count == 1 && caf(b, big), "不冒险，整段拉完，一个字节不丢：\(b.result ?? "")")
    fresh(proven: true)
    sim = SimBand([bin(big.base)], config: cfg); sim.noInfo = 99
    b = await scene("留一份：确定能留住，但一直不报大小", sim) { await again($0) }
    check(sim.queue.count == 1 && b.pulled.count == 1 && !b.pulled[0].complete && whole(b, big), "收到的半截也没扔：\(b.result ?? "")")
    fresh(proven: true)
    sim = SimBand([bin(big.base)], config: cfg); sim.noInfo = 2
    b = await scene("留一份：前两次没报大小，第三次才报", sim) { await again($0) }
    check(sim.queue.count == 1 && b.pulled.count == 1 && b.pulled[0].kept == true && pct(b, big) > 0.985, b.result ?? "")
    fresh()
    sim = SimBand([bin(big.base), bin(s1.base)], config: cfg); sim.early = true
    b = await scene("留一份：大小在刚连上时就报了，还混着别的段", sim) { await again($0) }
    check(sim.queue.count == 2 && b.pulled.first?.kept == true && pct(b, big) > 0.985, "按开始时间对上了：\(b.result ?? "")")
    fresh()
    sim = SimBand([bin(big.base)], faults: [.stall(0.3)], config: cfg)
    b = await scene("留一份：中途卡死", sim) { await again($0) }
    check(sim.queue.count == 1 && b.pulled.count == 1 && b.pulled[0].kept == true && pct(b, big) > 0.985, "重试后照样停在末尾")
    fresh()
    b.setKeep(false)
    sim = SimBand([bin(s1.base), bin(big.base)], config: cfg); sim.early = true
    b = await scene("普通拉取：大小在刚连上时就报了", sim) { $0.startPull(); await $0.settle() }
    check(sim.queue.isEmpty && caf(b, s1) && caf(b, big) && b.pulled.allSatisfy { $0.fileSize > 0 }, "两段完整，大小也没丢")

    for (name, answer) in [("Mac 占着手环，手机要用，Mac 放开后自动连上", 0), ("Mac 没占着，照常报没连上", 1), ("Mac 正在传录音，不打断", 2)] {
        print("—", name)
        BandFiles.dir = work.appending(path: "out/" + UUID().uuidString)
        let s = SimBand([bin(s1.base)], config: cfg); s.long = true
        var held = true, asked = 0
        let b = Band(scale: 0.03) { _ in if held { throw BandError(message: "手机没连上手环", pickable: true) }; return s }
        b.freeBand = { asked += 1; if answer == 2 { throw BandError(message: "Mac 正在从手环拉录音，等它拉完再试。") }; if answer == 0 { held = false }; return answer == 0 }
        await b.restore(); b.startPull(); await b.settle()
        switch answer {
        case 0: check(asked == 1 && caf(b, s1) && b.lastPull?.text == b.result && b.statusAt != nil, b.result ?? "")
        case 1: check(asked == 1 && b.phase == .failed("手机没连上手环", pickable: true) && b.pulled.isEmpty, "\(b.phase)")
        default: check(b.phase == .failed("Mac 正在从手环拉录音，等它拉完再试。", pickable: false), "\(b.phase)")
        }
    }

    print("— App 传到一半被系统杀掉")
    try? await Task.sleep(for: .milliseconds(500))      // 目录是共用的，等前面几段都存完
    BandFiles.dir = work.appending(path: "out/kill"); try! BandFiles.prepare()
    let full = bin(s1.base)
    try! Data(full.prefix(full.count / 2)).write(to: BandFiles.dir.appending(path: "offline_dead.part"))
    let b3 = Band(scale: 0.03) { _ in SimBand([], config: cfg) }
    await b3.restore()
    check(b3.pulled.count == 1 && !b3.pulled[0].complete && b3.pulled[0].seconds > s1.dur * 0.45, "重开后捡回半截 \(Int(b3.pulled.first?.seconds ?? 0)) 秒")
}

let part = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "all"
if part != "engine" { codecTests() }
if part != "codec" { await engineTests() }
print(failed == 0 ? "全部通过" : "\(failed) 项失败")
exit(failed == 0 ? 0 : 1)
