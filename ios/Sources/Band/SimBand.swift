#if DEBUG
import Foundation

/// 模拟手环：按真实协议应答，数据用合成的声音
@MainActor final class SimBand: BandLink {
    enum Fault { case stall(Double), drop(Double), noDone, silent }
    var onBytes: ((BandChannel, [UInt8]) -> Void)?
    var onClose: ((String) -> Void)?
    var queue: [[UInt8]]
    var faults: [Fault]
    var beats = 0, sent: [String] = [], alive = true, live: [[UInt8]] = []
    var noInfo = 0       // 头几次不报这段的大小
    var early = false    // 大小在刚连上时就报了，拉取时不再报
    // 暂停命令真手环不理，这里也不理。下载通道关掉以后：
    var fifo = 6000      // 还会从自己缓冲里发出去多少字节才停
    var careless = false // 不管通道关没关，照样当成发完
    var mum = false      // 停住以后不报停在哪
    var refuses = false  // 停住以后只说一声“中断了”。真手环就是这样回的
    var second = 0.03    // 手环的一秒，跟测试的时间比例一致
    var beatAt = Date(), hears = false   // hears = 10 秒收不到心跳就中断下载
    private(set) var shutOff = false, holding = false
    private var stash: [UInt8] = []
    func shut(_ ch: BandChannel) { if ch == .offline { shutOff = true } }
    func hold(_ on: Bool) { holding = on; if !on, !stash.isEmpty { let s = stash; stash = []; onBytes?(.offline, s) } }
    private var gen = 0   // 重新连上以后，上一次没发完的就作废
    func reopen() { gen += 1; alive = true; shutOff = false; holding = false; stash = []; beatAt = Date() }
    func info(_ b: [UInt8], at i: Int = 0) {
        let a = AudioParser.offline(b)
        onBytes?(.cmd, GM.frame(9, 0x0E, 0x30, GM.int8(2) + int32(a.firstTs!) + int32(a.lastTs!) + int32(Int(Double(b.count) / 1.026)) + int32(Int(Double(i) / 1.026))))
    }
    var pace = 1     // 每发几包歇多少毫秒，截图时放慢
    let config: [UInt8]
    var long: Bool?, stubborn = false     // 长录音状态；stubborn = 收了命令但不改
    init(_ q: [[UInt8]], faults: [Fault] = [], config: [UInt8]) { queue = q; self.faults = faults; self.config = config }

    func reply(_ g: GM, _ payload: [UInt8]) {
        // 照真手环：总长超过 512 就分片
        let total = payload.count + 9
        var rest = payload, out: [[UInt8]] = []
        repeat {
            let n = min(503, rest.count)
            var f: [UInt8] = [0xFA, UInt8(total >> 16), UInt8(total >> 8 & 255), UInt8(total & 255), g.ev, g.svc, g.cmd] + rest.prefix(n)
            let s = f.reduce(0) { $0 + Int($1) }
            f += [UInt8(s >> 8 & 255), UInt8(s & 255)]
            out.append(f); rest.removeFirst(n)
        } while !rest.isEmpty
        let all = out.flatMap { $0 }
        Task { // 故意在半路切开
            guard alive else { return }
            onBytes?(.cmd, Array(all.prefix(all.count / 2)))
            try? await Task.sleep(for: .milliseconds(1))
            onBytes?(.cmd, Array(all.dropFirst(all.count / 2)))
        }
    }
    func str(_ s: String) -> [UInt8] { [5, 0, 0, UInt8(s.utf8.count)] + s.utf8 }
    func int32(_ v: Int) -> [UInt8] { [4, 0, 0, 4, UInt8(v >> 24 & 255), UInt8(v >> 16 & 255), UInt8(v >> 8 & 255), UInt8(v & 255)] }
    var parser = GMParser()

    func send(_ ch: BandChannel, _ bytes: [UInt8]) {
        guard alive else { return }
        if ch == .live {
            if bytes == [0x52, 0x12, 0x01] { onBytes?(.live, [0x52, 0x13, 0x01, 0x31, 0x28, 0x00]); let l = live; Task { for c in l { onBytes?(.live, c); await Task.yield() } } }
            return
        }
        for g in parser.feed(bytes) {
            sent.append(String(format: "%02X/%02X", g.svc, g.cmd))
            if case .silent? = faults.first { continue }
            switch (g.svc, g.cmd) {
            case (1, 1): beats += 1; beatAt = Date(); reply(g, [6, 0, 0, 1, 0])
            case (1, 2): reply(g, str(#"{"pver":2,"model":"MP001","ver":"1.0.1.264"}"#))
            case (1, 6):
                let s = String(decoding: config.dropFirst(4), as: UTF8.self)
                if let long, let r = s.range(of: #""long_record":[01]"#, options: .regularExpression) {
                    reply(g, config.prefix(4) + Array(s.replacingCharacters(in: r, with: #""long_record":\#(long ? 1 : 0)"#).utf8))
                } else { reply(g, config) }
            case (1, 0x32):
                if !stubborn { long = g.ints.first == 1 }
                reply(g, [6, 0, 0, 1, 0])
            case (1, 0x9A): reply(g, str(#"{"enabled":1,"slots":[{"w":127,"s":79200,"e":28800}]}"#))
            case (1, 0x9C): reply(g, str(#"{"blockers":2,"storage_full":0}"#))
            case (1, 0x9F): reply(g, GM.int8(1))
            case (0x0E, 0x31):
                reply(g, [6, 0, 0, 1, 0])
                if g.ints.first != 0, !queue.isEmpty { Task { await stream() } }
            case (1, 0x7B): reply(g, [6, 0, 0, 1, 0]); if early, let b = queue.last { info(b); info(queue[0]) }
            default: reply(g, [6, 0, 0, 1, 0])
            }
        }
    }
    func stream() async {
        let b = queue[0], me = gen
        if noInfo > 0 { noInfo -= 1 } else if !early { info(b) }
        let fault = faults.isEmpty ? nil : faults.removeFirst()
        var i = 0, left = fifo
        while i < b.count, alive, me == gen, !shutOff || careless || left > 0 {
            if case .stall(let f)? = fault, Double(i) > Double(b.count) * f { return }
            if case .drop(let f)? = fault, Double(i) > Double(b.count) * f { alive = false; onClose?("模拟断连"); return }
            if hears, Date().timeIntervalSince(beatAt) > 10 * second { break }
            var n = min(b.count - i, 4000 + i % 977)
            if shutOff, !careless { n = min(n, left); left -= n }
            let chunk = Array(b[i..<i + n])
            if holding { stash += chunk } else if !shutOff { onBytes?(.offline, chunk) }
            i += n
            if pace > 1 || i % 5 == 0 { try? await Task.sleep(for: .milliseconds(pace)) }
        }
        if refuses, shutOff, alive, me == gen, i < b.count { onBytes?(.cmd, GM.frame(10, 0x0E, 0x32, GM.int8(1))); return }
        // 没发完就停了：真手环每 6 秒报一次停在哪，直到断开
        while alive, me == gen, i < b.count, !mum { try? await Task.sleep(for: .seconds(6 * second)); if alive, me == gen { info(b, at: i) } }
        guard alive, me == gen, i >= b.count else { return }
        queue.removeFirst()     // 真手环：整段发完就出队删除
        if case .noDone? = fault { return }
        onBytes?(.cmd, GM.frame(10, 0x0E, 0x32, GM.int8(0)))
    }
    func close() { alive = false }
}
#endif
