import Foundation

/// 手环协议编解码。说明见 docs/PROTOCOL.md；不依赖蓝牙，可以单独测。
enum BandChannel: String, CaseIterable, Sendable { case cmd, offline, live }

struct GM: Sendable {
    let ev, svc, cmd: UInt8
    let payload: [UInt8]

    var tlvs: [[UInt8]] {
        var out: [[UInt8]] = [], j = 0
        while j + 4 <= payload.count {
            let n = Int(payload[j + 1]) << 16 | Int(payload[j + 2]) << 8 | Int(payload[j + 3])
            guard j + 4 + n <= payload.count else { break }
            out.append(Array(payload[j + 4..<j + 4 + n]))
            j += 4 + n
        }
        return out
    }
    var ints: [Int] { tlvs.map { $0.prefix(8).reduce(0) { $0 << 8 | Int($1) } } }
    var json: [String: Any]? {
        guard let a = payload.firstIndex(of: UInt8(ascii: "{")), let b = payload.lastIndex(of: UInt8(ascii: "}")), a < b else { return nil }
        return try? JSONSerialization.jsonObject(with: Data(payload[a...b])) as? [String: Any]
    }

    static func frame(_ ev: UInt8, _ svc: UInt8, _ cmd: UInt8, _ tlvs: [UInt8] = []) -> [UInt8] {
        let n = tlvs.count + 9
        var f: [UInt8] = [0xFA, UInt8(n >> 16 & 255), UInt8(n >> 8 & 255), UInt8(n & 255), ev, svc, cmd] + tlvs
        let sum = f.reduce(0) { $0 + Int($1) }
        f += [UInt8(sum >> 8 & 255), UInt8(sum & 255)]
        return f
    }
    static func int8(_ v: UInt8) -> [UInt8] { [0x08, 0, 0, 1, v] }
    static func timeSync(_ now: UInt32) -> [UInt8] {
        [0x04, 0, 0, 4] + withUnsafeBytes(of: now.bigEndian, Array.init) + int8(1) + int8(0) + int8(0)
            + [0x07, 0, 0, 2, 0x04, 0xB0] + [0x02, 0, 0, 0x0B] + Array("ios-V1.0.5".utf8) + [0]
    }
}

/// 命令通道拆帧。超过 512 字节的回复会分片：每片都重复包头，长度字段写的是合并后的总长。
struct GMParser {
    private var buf: [UInt8] = []
    private var partial: (key: [UInt8], total: Int, body: [UInt8])?

    mutating func feed(_ bytes: [UInt8]) -> [GM] {
        buf += bytes
        var out: [GM] = [], i = 0
        while i + 9 <= buf.count {
            guard buf[i] == 0xFA else { i += 1; continue }
            let total = Int(buf[i + 1]) << 16 | Int(buf[i + 2]) << 8 | Int(buf[i + 3])
            guard total >= 9, total <= 65536 else { i += 1; continue }
            let key = Array(buf[i + 4..<i + 7])
            let have = partial.flatMap { $0.key == key && $0.total == total ? $0.body : nil } ?? []
            let size = min(512, total - have.count)
            guard i + size <= buf.count else { break }
            let sum = buf[i..<i + size - 2].reduce(0) { $0 + Int($1) } & 0xFFFF
            guard sum == Int(buf[i + size - 2]) << 8 | Int(buf[i + size - 1]) else { i += 1; continue }
            let body = have + buf[i + 7..<i + size - 2]
            if body.count + 9 >= total {
                out.append(GM(ev: key[0], svc: key[1], cmd: key[2], payload: body))
                partial = nil
            } else {
                partial = (key, total, body)
            }
            i += size
        }
        buf.removeFirst(i)
        return out
    }
}

/// 0E/30：手环说明接下来要传的这段录音
struct SegmentInfo: Sendable, Equatable {
    let type, start, end, size, offset: Int
    init?(_ g: GM) {
        let v = g.ints
        guard v.count >= 5 else { return nil }
        (type, start, end, size, offset) = (v[0], v[1], v[2], v[3], v[4])
    }
}

struct ParsedAudio: Sendable {
    var frames: [[UInt8]] = []     // 每帧 40 字节 Opus，20 毫秒
    var firstTs: Int?
    var lastTs: Int?
    var consumed = 0
    var recordSize: Int?           // 实时通道协商结果 40 / 49
}

enum AudioParser {
    private static func validTs(_ v: Int) -> Int? { v > 1_700_000_000 ? v : nil }

    /// 离线通道：0x52 0x32 包
    static func offline(_ b: [UInt8]) -> ParsedAudio {
        var r = ParsedAudio(), i = 0
        let n = b.count
        b.withUnsafeBufferPointer { b in
            outer: while i < n {
                guard b[i] == 0x52, i + 1 >= n || b[i + 1] == 0x32 else { i += 1; continue }
                guard i + 14 <= n else { break }
                let len = Int(b[i + 2]) << 8 | Int(b[i + 3]), cnt = Int(b[i + 6])
                guard (42...4096).contains(len), cnt > 0, cnt * 42 <= len, len <= cnt * 51 else { i += 1; continue }
                guard i + 12 + len <= n else { break }
                var pos = i + 12, size: Int?, frames: [[UInt8]] = []
                let end = pos + len
                for _ in 0..<cnt {
                    guard pos + 2 <= end else { i += 1; continue outer }
                    let le = Int(b[pos]) | Int(b[pos + 1]) << 8, be = Int(b[pos]) << 8 | Int(b[pos + 1])
                    let f = le == 40 || le == 49 ? le : be
                    guard f == 40 || f == 49, size == nil || size == f, pos + 2 + f <= end else { i += 1; continue outer }
                    size = f
                    let s = pos + 2 + (f == 49 ? 9 : 0)
                    frames.append(Array(b[s..<s + 40]))
                    pos += 2 + f
                }
                guard pos == end else { i += 1; continue }
                if let t = validTs(Int(b[i + 7]) << 24 | Int(b[i + 8]) << 16 | Int(b[i + 9]) << 8 | Int(b[i + 10])) {
                    if r.firstTs == nil { r.firstTs = t }
                    r.lastTs = t
                }
                r.frames += frames
                i = end
            }
        }
        r.consumed = i
        return r
    }

    /// 实时通道：0x52 0x90~0x94 包；半包留给下次
    static func live(_ b: [UInt8], recordSize: Int?) -> ParsedAudio {
        var r = ParsedAudio(), i = 0, cur = recordSize ?? 40
        let n = b.count
        while i < n {
            guard b[i] == 0x52 else { i += 1; continue }
            guard i + 2 <= n else { break }
            let c = b[i + 1]
            if c == 0x11 || c == 0x13 {
                guard i + 6 <= n else { break }
                if c == 0x13 { cur = b[i + 2] == 1 ? 40 : 49; r.recordSize = cur }
                i += 6
                continue
            }
            guard (0x90...0x94).contains(c) else { i += 1; continue }
            guard i + 12 <= n else { break }
            let cnt = Int(b[i + 6])
            guard b[i + 2] == 0, b[i + 3] == 0, b[i + 11] == 0xFF, (1...8).contains(cnt) else { i += 1; continue }
            // 不信协商值：手环回复说 40，实测推过来的多半是 49（9 字节附加信息 + 40 字节声音），连上那几秒还会混着来。
            // 声音帧首字节固定 0xB8，看包本身就能分清。
            guard i + 22 <= n else { break }
            let size = b[i + 12] == 0xB8 ? 40 : b[i + 16] == 0x28 && b[i + 21] == 0xB8 ? 49 : cur
            let end = i + 12 + cnt * size
            guard end <= n else { break }
            if let t = validTs(Int(b[i + 7]) | Int(b[i + 8]) << 8 | Int(b[i + 9]) << 16 | Int(b[i + 10]) << 24) {
                if r.firstTs == nil { r.firstTs = t }
                r.lastTs = t
            }
            for k in 0..<cnt {
                let s = i + 12 + k * size + (size == 49 ? 9 : 0)
                r.frames.append(Array(b[s..<s + 40]))
            }
            i = end
        }
        r.consumed = i
        return r
    }
}

/// Opus 裸帧 -> CAF，iPhone 直接能放。规则跟 server/ogg2caf.py 完全一致，测试里逐字节比对。
enum CAF {
    private static func samples(_ p: [UInt8]) -> Int {
        let cfg = Int(p[0] >> 3), code = p[0] & 3
        let size = cfg < 12 ? [480, 960, 1920, 2880][cfg & 3] : cfg < 16 ? [480, 960][cfg & 1] : [120, 240, 480, 960][cfg & 3]
        return size * (code == 0 ? 1 : code < 3 ? 2 : Int(p[1] & 0x3F))
    }

    private static func decodable(_ p: [UInt8]) -> Bool {
        func size(_ i: Int) -> (Int, Int)? {
            guard i < p.count else { return nil }
            if p[i] < 252 { return (Int(p[i]), i + 1) }
            return i + 1 < p.count ? (Int(p[i]) + 4 * Int(p[i + 1]), i + 2) : nil
        }
        switch p[0] & 3 {
        case 0: return true
        case 1: return p.count % 2 == 1
        case 2:
            guard let (a, i) = size(1) else { return false }
            return a <= p.count - i
        default:
            guard p.count >= 2, (1...5760).contains(samples(p)) else { return false }
            let m = Int(p[1] & 63)
            var i = 2, end = p.count
            if p[1] & 0x40 != 0 {
                while true {
                    guard i < end else { return false }
                    let v = Int(p[i]); i += 1
                    end -= v == 255 ? 254 : v
                    if v != 255 { break }
                }
            }
            if p[1] & 0x80 != 0 {
                for _ in 0..<(m - 1) {
                    guard let (a, j) = size(i) else { return false }
                    i = j; end -= a
                }
                return end >= i
            }
            return end >= i && (end - i) % m == 0
        }
    }

    /// 返回文件内容和时长（秒）
    static func build(_ frames: [[UInt8]]) -> (data: Data, seconds: Double)? {
        guard !frames.isEmpty else { return nil }
        var votes = [Int](repeating: 0, count: 256)
        for f in frames { votes[Int(f[0])] += 1 }
        let toc = UInt8(votes.indices.max { votes[$0] < votes[$1] }!)
        let per = samples([toc, 0]), preskip = 312
        guard per > 0 else { return nil }
        var body = Data(), sizes: [Int] = [], debt = 0
        body.reserveCapacity(frames.count * 40)
        for f in frames {
            if f[0] == toc { body.append(contentsOf: f); sizes.append(f.count); continue }
            debt += decodable(f) ? samples(f) : 0
            for _ in 0..<(debt / per) { body.append(toc); sizes.append(1) }
            debt %= per
        }
        func be<T: FixedWidthInteger>(_ v: T) -> Data { withUnsafeBytes(of: v.bigEndian) { Data($0) } }
        func chunk(_ t: String, _ b: Data) -> Data { Data(t.utf8) + be(Int64(b.count)) + b }
        let total = per * sizes.count
        var d = Data("caff".utf8) + be(UInt16(1)) + be(UInt16(0))
        d += chunk("desc", be(48000.0.bitPattern) + Data("opus".utf8) + be(UInt32(0)) + be(UInt32(0)) + be(UInt32(per)) + be(UInt32(1)) + be(UInt32(0)))
        let table = Data(sizes.map(UInt8.init))   // 每包都小于 128 字节，变长整数正好一字节
        d += chunk("pakt", be(Int64(sizes.count)) + be(Int64(total - preskip)) + be(Int32(preskip)) + be(Int32(0)) + table)
        d += chunk("data", be(UInt32(0)) + body)
        return (d, Double(total) / 48000)
    }
}
