import Foundation
import Observation

struct Todo: Codable, Hashable { var text: String; var done: Bool }

struct Topic: Codable, Hashable {
    let title, category, summary: String
    let start, end, dur: Double
}

struct Segment: Codable, Hashable {
    let s, e: Double
    let t, p: String
}

struct Recording: Codable, Identifiable, Hashable {
    let name, date: String
    let ts: Double
    let dur: Double
    let kind: String
    let audio: String?
    var title, category: String
    let tags: [String]
    let summary, status, text: String
    var todos: [Todo]
    let topics: [Topic]
    let segs: [Segment]
    var starred, deleted, confirm: Bool
    let levels: [Double]
    let voiced: [Int]
    let voicedSec: Double

    /// 声音文件在手机上的位置；没有就是只在 Mac 上
    var local: URL?

    var id: String { name }
    static func == (a: Recording, b: Recording) -> Bool {
        a.name == b.name && a.title == b.title && a.category == b.category && a.todos == b.todos
            && a.starred == b.starred && a.deleted == b.deleted && a.confirm == b.confirm && a.status == b.status && a.local == b.local
    }
    func hash(into h: inout Hasher) { h.combine(name) }

    var start: Date { Date(timeIntervalSince1970: ts) }
    var displayTitle: String {
        if !title.isEmpty { return title }
        return status == "done" && !text.isEmpty ? String(text.prefix(24)) : name
    }
    var displaySummary: String {
        if !summary.isEmpty { return summary }
        return text.isEmpty ? "尚未转写" : String(text.prefix(90))
    }
    var timeRange: String { Fmt.clock(ts) + (dur > 0 ? "–" + Fmt.clock(ts + dur) : "") }
    var statusLabel: String {
        if audio == nil { return "外部导入" }
        switch status {
        case "done": return "已转写"
        case "empty": return "静音"
        case "error": return "转写失败"
        default: return "未转写"
        }
    }
}

extension Recording {
    init(_ m: PulledMeta) {
        let t = Double(m.start)
        self.init(name: m.base, date: Fmt.day(t), ts: t, dur: m.seconds, kind: m.live ? "realtime" : "offline",
                  audio: m.base + ".caf", title: (m.live ? "实时录音 " : "手环录音 ") + Fmt.clock(t), category: Store.none,
                  tags: [], summary: "", status: "none", text: "", todos: [], topics: [], segs: [],
                  starred: false, deleted: false, confirm: false, levels: m.levels, voiced: m.voiced, voicedSec: m.voicedSec,
                  local: BandFiles.url(m.base, "caf"))
    }
}

struct Payload: Codable {
    let exportedAt: Double
    let recordings: [Recording]
    let digests: [String: String]
    let diary, memory: String
    let diaryDays: Int
    let lastDiary, lastMemory: String
    // 用户在 Mac 网页里自己填的分类和日记名
    struct Tab: Codable, Equatable { let name, color: String }
    var tabs: [Tab]?
    var own: [String]?
    var diaryOn: Bool?
    var diaryName: String?
}

/// 手机上的改动先单独存着，传到 Mac 并取回来以后才清掉。
struct Edit: Codable, Equatable {
    var title: String?
    var category: String?
    var starred: Bool?
    var deleted: Bool?
    var confirmed: Bool?
    var todos: [String: Bool] = [:]
}

struct Day: Identifiable {
    let date: String
    let recs: [Recording]          // 时间倒序
    let durations: [(cat: String, sec: Double)]
    var id: String { date }
    var total: Double { recs.reduce(0) { $0 + $1.dur } }
    var done: Int { recs.filter { $0.status == "done" }.count }
}

struct TodoItem: Identifiable {
    let rec: Recording
    let index: Int
    var todo: Todo { rec.todos[index] }
    var id: String { "\(rec.name)#\(index)" }
}

struct Hit: Identifiable {
    let rec: Recording
    let segs: [Segment]
    var id: String { rec.name }
}

@MainActor @Observable
final class Store {
    nonisolated static let media = "媒体外放", silent = "静音/无内容", none = "未分类"
    /// 用户自己的分类；还没跟 Mac 同步过就是空的
    private(set) var mainDomains: [String] = []
    var categories: [String] { mainDomains + [Self.media, Self.silent, Self.none] }
    var diaryOn: Bool { payload?.diaryOn ?? false }
    var diaryName: String { payload?.diaryName ?? "日记" }

    private(set) var loaded = false
    private(set) var loadError: String?
    private(set) var payload: Payload?
    private(set) var recs: [Recording] = []
    private(set) var days: [Day] = []
    private(set) var dayMap: [String: Day] = [:]
    private(set) var todos: [TodoItem] = []
    private(set) var saveError: String?
    private var edits: [String: Edit] = [:]
    private var pulled: [PulledMeta] = []
    private var twins: [String: String] = [:]
    private var kept: Set<String> = []
    private(set) var payloadTag: String?
    @ObservationIgnored var onEdit: () -> Void = {}
    /// 等着传给 Mac 的改动；还没传过去的录音，它的改动也先等着
    var pendingEdits: [String: Edit] { let waiting = Set(pulled.map(\.base)); return edits.filter { !waiting.contains($0.key) } }

    var active: [Recording] { recs.filter { !$0.deleted } }
    var editCount: Int { edits.count }
    var openTodos: Int { todos.filter { !$0.todo.done }.count }

    private static let editsURL = URL.applicationSupportDirectory.appending(path: "edits.json")
    nonisolated private static let memoURL = URL.applicationSupportDirectory.appending(path: "memo.json")

    /// 换上 Mac 给的最新内容；已经传过去的改动同时清掉，画面不会闪回旧的
    func replace(_ data: Data, tag: String?, pushed: [String: Edit]) async throws {
        let p = try await Task.detached(priority: .userInitiated) {
            let p = try JSONDecoder().decode(Payload.self, from: data)
            try FileManager.default.createDirectory(at: .applicationSupportDirectory, withIntermediateDirectories: true)
            try data.write(to: Self.memoURL, options: .atomic)
            return p
        }.value
        payload = p
        payloadTag = tag
        UserDefaults.standard.set(tag, forKey: "memoTag")
        drop(pushed)
    }

    /// 传的过程中又改过的不清，下次再传
    func drop(_ pushed: [String: Edit]) {
        for (k, e) in pushed where edits[k] == e { edits[k] = nil }
        if !pushed.isEmpty { persist() }
        rebuild()
    }

    func moveEdit(from: String, to: String) {
        guard let e = edits.removeValue(forKey: from) else { return }
        edits[to] = e
        persist()
    }

    func refreshLocal() {
        kept = BandFiles.kept()
        rebuild()
    }

    func load() async {
        guard !loaded else { return }
        do {
            // 上次从 Mac 取回来的那份；第一次用、或者坏了，就等同步
            if let p = await Task.detached(priority: .userInitiated, operation: { (try? Data(contentsOf: Self.memoURL)).flatMap { try? JSONDecoder().decode(Payload.self, from: $0) } }).value {
                payload = p
                payloadTag = UserDefaults.standard.string(forKey: "memoTag")
            }
            kept = BandFiles.kept()
            if FileManager.default.fileExists(atPath: Self.editsURL.path) {
                edits = try JSONDecoder().decode([String: Edit].self, from: Data(contentsOf: Self.editsURL))
            }
        } catch {
            loadError = "数据读取失败：\(error.localizedDescription)"
        }
        rebuild()
        loaded = true
    }

    func rec(_ name: String) -> Recording? { recs.first { $0.name == name } }
    func rec(_ m: PulledMeta) -> Recording? { rec(twins[m.base] ?? m.base) }
    /// 手机上这份声音什么时候删；nil 是不会自己删，或者还没识别完
    func until(_ r: Recording) -> Date? { r.starred && !r.deleted ? nil : pulled.first { twins[$0.base] == r.name }?.until }

    /// 手机上拉下来的录音并进来
    func setPulled(_ list: [PulledMeta]) {
        pulled = list
        rebuild()
    }

    func edit(_ name: String, _ change: (inout Edit) -> Void) {
        var e = edits[name] ?? Edit()
        change(&e)
        edits[name] = e
        persist()
        rebuild()
        onEdit()
    }

    func setTodo(_ item: TodoItem, done: Bool) { edit(item.rec.name) { $0.todos[item.todo.text] = done } }

    func clearEdits() {
        edits = [:]
        persist()
        rebuild()
    }

    private func persist() {
        do {
            try FileManager.default.createDirectory(at: .applicationSupportDirectory, withIntermediateDirectories: true)
            try JSONEncoder().encode(edits).write(to: Self.editsURL, options: .atomic)
            saveError = nil
        } catch {
            saveError = "改动没存上：\(error.localizedDescription)"
        }
    }

    private func rebuild() {
        mainDomains = payload?.own ?? []
        Tone.use(payload?.tabs ?? [])
        let base = payload?.recordings ?? []
        // 同一段后来从 Mac 带过来了（有逐字稿的那份），就不再重复列手机拉的
        twins = [:]
        let names = Set(base.map(\.name))
        for m in pulled { if let r = m.remote, names.contains(r) { twins[m.base] = r } }
        let extra = pulled.map { Recording($0) }.filter { p in
            if twins[p.name] != nil { return false }
            guard let t = base.first(where: { $0.audio != nil && $0.kind == p.kind && abs($0.ts - p.ts) <= 5 && $0.dur >= p.dur - 2 }) else { return true }
            twins[p.name] = t.name
            return false
        }
        let onPhone = Dictionary(twins.map { ($0.value, $0.key) }, uniquingKeysWith: { a, _ in a })
        recs = (base + extra).sorted { $0.ts > $1.ts }.map { r in
            var r = r
            if let b = onPhone[r.name] { r.local = BandFiles.url(b, "caf") }
            else if let a = r.audio, kept.contains(a) { r.local = BandFiles.keepDir.appending(path: a) }
            guard let e = edits[r.name] else { return r }
            if let v = e.title { r.title = v }
            if let v = e.category { r.category = v; r.confirm = false }
            if e.confirmed == true { r.confirm = false }
            if let v = e.starred { r.starred = v }
            if let v = e.deleted { r.deleted = v }
            for i in r.todos.indices { if let d = e.todos[r.todos[i].text] { r.todos[i].done = d } }
            return r
        }
        days = Dictionary(grouping: active, by: \.date).map { date, list in
            var w: [String: Double] = [:]
            for r in list {
                if r.topics.isEmpty {
                    w[r.category, default: 0] += max(30, r.dur)
                } else {
                    for t in r.topics { w[t.category, default: 0] += max(1, t.dur) }
                }
            }
            let durs = w.filter { mainDomains.contains($0.key) }.sorted { $0.value > $1.value }
            return Day(date: date, recs: list.sorted { $0.ts > $1.ts }, durations: durs.map { ($0.key, $0.value) })
        }.sorted { $0.date > $1.date }
        dayMap = Dictionary(uniqueKeysWithValues: days.map { ($0.date, $0) })
        todos = days.flatMap(\.recs).filter { $0.category != Self.media }.flatMap { r in
            r.todos.indices.filter { !r.todos[$0].text.isEmpty }.map { TodoItem(rec: r, index: $0) }
        }
    }

    /// 全文搜索放后台跑，打字不卡
    func searchAsync(_ q: String) async -> [Hit] {
        let list = active
        return await Task.detached(priority: .userInitiated) { Self.search(q, in: list) }.value
    }

    nonisolated static func search(_ q: String, in list: [Recording]) -> [Hit] {
        let q = q.trimmingCharacters(in: .whitespaces)
        guard !q.isEmpty else { return [] }
        func has(_ s: String) -> Bool { (s as NSString).range(of: q, options: [.caseInsensitive, .literal]).location != NSNotFound }
        return list.compactMap { r in
            let segs = r.segs.filter { has($0.t) }
            let hit = !segs.isEmpty || has(r.title) || has(r.category) || has(r.summary) || has(r.text)
                || r.tags.contains(where: has) || has(r.name)
            return hit ? Hit(rec: r, segs: segs) : nil
        }
    }
}

enum Fmt {
    private static func df(_ f: String) -> DateFormatter {
        let d = DateFormatter()
        d.locale = Locale(identifier: "zh_CN")
        // 按手机所在的时区显示；手机和 Mac 时区不一样时，半夜的录音日期可能差一天
        d.timeZone = TimeZone.current
        d.dateFormat = f
        return d
    }
    private static let hm = df("HH:mm"), ymd = df("yyyy-MM-dd"), wd = df("EEEE"), full = df("yyyy年M月d日 HH:mm")

    static func day(_ ts: Double) -> String { ymd.string(from: Date(timeIntervalSince1970: ts)) }
    static func clock(_ ts: Double) -> String { hm.string(from: Date(timeIntervalSince1970: ts)) }
    static func full(_ ts: Double) -> String { full.string(from: Date(timeIntervalSince1970: ts)) }
    static func minutes(_ ts: Double) -> Int {
        let p = clock(ts).split(separator: ":").compactMap { Int($0) }
        return p[0] * 60 + p[1]
    }
    static func heading(_ date: String) -> (String, String) {
        let p = date.split(separator: "-").compactMap { Int($0) }
        guard p.count == 3, let d = ymd.date(from: date) else { return (date, "") }
        let today = ymd.string(from: Date()) == date
        return ("\(p[1])月\(p[2])日", (today ? "今天" : "\(p[0])年") + " · " + wd.string(from: d))
    }
    static func dur(_ sec: Double) -> String {
        let s = max(0, Int(sec))
        return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
            : String(format: "%02d:%02d", s / 60, s % 60)
    }
    static func left(_ d: Date) -> String {
        let s = d.timeIntervalSinceNow
        return s >= 3600 ? "\(Int((s / 3600).rounded())) 小时后" : s >= 60 ? "\(Int(s / 60)) 分钟后" : "马上"
    }
    static func human(_ sec: Double) -> String {
        sec < 60 ? "\(max(1, Int(sec.rounded())))秒" : "\(Int((sec / 60).rounded()))分钟"
    }
}
