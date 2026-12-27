import SwiftUI

struct PageTitle: View {
    let title: String, sub: String
    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title).font(.serif(28, .largeTitle)).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            Text(sub).font(.footnote).foregroundStyle(Color.inkMute)
        }
        .padding(.horizontal, 16).padding(.top, 6)
    }
}

struct TodosView: View {
    @Environment(Store.self) private var store
    @State private var filter = 0

    var body: some View {
        let open = store.openTodos, all = store.todos.count
        let shown = store.todos.filter { filter == 1 || $0.todo.done == (filter == 2) }
        let groups = Dictionary(grouping: shown, by: \.rec.date).sorted { $0.key > $1.key }
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                PageTitle(title: "待办", sub: "从录音里自动提取，点左边圆圈打勾")
                Chips(items: [(0, "未完成 \(open)", nil), (1, "全部 \(all)", nil), (2, "已完成 \(all - open)", nil)], selection: $filter)
                if shown.isEmpty { EmptyNote(text: filter == 2 ? "还没有完成的待办" : "没有未完成的待办") }
                ForEach(groups, id: \.key) { date, items in
                    let h = Fmt.heading(date)
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(h.0).font(.serif(19)).foregroundStyle(Color.ink)
                        Text("\(h.1) · \(items.count) 条").font(.footnote).foregroundStyle(Color.inkMute)
                    }
                    .padding(.horizontal, 16).padding(.top, 4)
                    VStack(spacing: 0) {
                        ForEach(items) { it in
                            if it.id != items.first?.id { Divider().padding(.leading, 48) }
                            TodoRow(item: it, showSource: true)
                        }
                    }
                    .card(4).padding(.horizontal, 16)
                }
            }
            .padding(.bottom, 20)
        }
        .toolbar(.hidden, for: .navigationBar)
    }
}

struct TodoRow: View {
    let item: TodoItem
    let showSource: Bool
    @Environment(Store.self) private var store

    var body: some View {
        let t = item.todo
        HStack(alignment: .top, spacing: 0) {
            Button { withAnimation(.easeOut(duration: 0.2)) { store.setTodo(item, done: !t.done) } } label: {
                Image(systemName: t.done ? "checkmark.circle.fill" : "circle").font(.title3)
                    .foregroundStyle(t.done ? Tone.ok.dot : Color.inkMute).frame(width: 44, height: 44).contentShape(.rect)
            }
            .buttonStyle(.plain).accessibilityLabel(t.done ? "标为未完成" : "标为完成")
            let label = VStack(alignment: .leading, spacing: 5) {
                Text(t.text).font(.callout).strikethrough(t.done).foregroundStyle(t.done ? Color.inkMute : Color.ink).multilineTextAlignment(.leading)
                if showSource {
                    HStack(spacing: 5) {
                        Circle().fill(Tone.of(item.rec.category).dot).frame(width: 7, height: 7)
                        Text("\(Fmt.clock(item.rec.ts)) · \(item.rec.displayTitle)").lineLimit(1)
                    }
                    .font(.caption).foregroundStyle(Color.inkMute)
                }
            }
            .padding(.vertical, 11).padding(.trailing, 12).frame(maxWidth: .infinity, alignment: .leading).contentShape(.rect)
            if showSource { NavigationLink(value: item.rec.name) { label }.buttonStyle(.plain) } else { label }
        }
    }
}

struct DiaryView: View {
    @Environment(Store.self) private var store
    @State private var tab = 0
    @State private var opened: Set<String> = []

    private struct Entry: Identifiable { let title, body: String; var id: String { title } }

    /// 「## 2026年12月17日」一天一段，最新的排前面
    private var entries: [Entry] {
        var out: [Entry] = [], title = "", buf: [Substring] = []
        func flush() { if !title.isEmpty { out.append(Entry(title: title, body: buf.joined(separator: "\n"))) }; buf = [] }
        for l in (store.payload?.diary ?? "").split(separator: "\n", omittingEmptySubsequences: false) {
            if l.hasPrefix("## ") { flush(); title = String(l.dropFirst(3)) } else if l.hasPrefix("# ") { flush(); title = "" } else { buf.append(l) }
        }
        flush()
        return out.reversed()
    }

    var body: some View {
        let list = entries
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                PageTitle(title: store.diaryName, sub: (store.payload?.diaryDays ?? 0) == 0 ? "还没有日记" : "已写 \(store.payload!.diaryDays) 天，最新 \(store.payload!.lastDiary)" + (store.payload!.lastMemory.isEmpty ? "" : "；记忆更新于 \(store.payload!.lastMemory)"))
                Chips(items: [(0, "日记", nil), (1, "长期记忆", nil)], selection: $tab)
                if tab == 0 {
                    ForEach(list) { e in
                        let on = opened.contains(e.id) || (opened.isEmpty && e.id == list.first?.id)
                        VStack(alignment: .leading, spacing: 12) {
                            Button {
                                if opened.isEmpty, let f = list.first { opened = [f.id] }
                                withAnimation(.easeOut(duration: 0.2)) { if on { opened.remove(e.id); opened.insert("") } else { opened.insert(e.id) } }
                            } label: {
                                HStack {
                                    Text(e.title).font(.serif(18)).foregroundStyle(Color.ink)
                                    Spacer()
                                    Image(systemName: "chevron.down").font(.footnote.weight(.bold)).foregroundStyle(Color.inkMute).rotationEffect(.degrees(on ? 180 : 0))
                                }
                                .frame(minHeight: 30).contentShape(.rect)
                            }
                            .buttonStyle(.plain).accessibilityValue(on ? "已展开" : "已收起")
                            if on { MarkdownView(e.body) }
                        }
                        .card().padding(.horizontal, 16)
                    }
                } else {
                    MarkdownView(store.payload?.memory ?? "").card().padding(.horizontal, 16)
                }
            }
            .padding(.bottom, 20)
        }
        .toolbar(.hidden, for: .navigationBar)
    }
}

struct LibraryView: View {
    @Environment(Store.self) private var store
    @State private var filter = "全部"
    @State private var cat = "全部标签"

    private func match(_ r: Recording, _ f: String) -> Bool {
        if f == "回收站" { return r.deleted }
        if r.deleted { return false }
        switch f {
        case "收藏": return r.starred
        case "在手机上": return r.local != nil
        case "未转写": return !["done", "empty"].contains(r.status)
        case "待确认": return r.confirm
        default: return true
        }
    }

    var body: some View {
        let list = store.recs.filter { match($0, filter) && (cat == "全部标签" || $0.category == cat) }
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                HStack(alignment: .bottom) {
                    PageTitle(title: "全部录音", sub: "\(list.count) 条 · 共 \((list.reduce(0) { $0 + $1.dur } / 3600).formatted(.number.precision(.fractionLength(0...1)))) 小时")
                    Spacer()
                    Menu {
                        Picker("标签", selection: $cat) { ForEach(["全部标签"] + store.categories, id: \.self) { Text($0) } }
                    } label: {
                        HStack(spacing: 4) { Text(cat); Image(systemName: "chevron.up.chevron.down").font(.caption2) }
                            .font(.subheadline.weight(.semibold)).foregroundStyle(Color.ink).frame(minHeight: 44)
                    }
                    .padding(.trailing, 16)
                }
                Chips(items: ["全部", "收藏", "在手机上", "未转写", "待确认", "回收站"].map { f in
                    (f, "\(f) \(store.recs.filter { match($0, f) }.count)", nil)
                }, selection: $filter)
                if list.isEmpty { EmptyNote(text: "这个筛选下没有录音") }
                ForEach(list) { r in row(r).padding(.horizontal, 16) }
            }
            .padding(.bottom, 20)
        }
        .toolbar(.hidden, for: .navigationBar)
    }

    private func row(_ r: Recording) -> some View {
        HStack(spacing: 8) {
            if r.audio != nil { PlayButton(rec: r) } else {
                Image(systemName: "text.alignleft").font(.footnote).foregroundStyle(Color.inkMute).frame(width: 44, height: 44).accessibilityHidden(true)
            }
            NavigationLink(value: r.name) {
                VStack(alignment: .leading, spacing: 5) {
                    Text(r.displayTitle).font(.subheadline.weight(.semibold)).foregroundStyle(Color.ink).lineLimit(1)
                    HStack(spacing: 6) {
                        Circle().fill(Tone.of(r.category).dot).frame(width: 7, height: 7)
                        Text("\(r.date.dropFirst(5)) \(Fmt.clock(r.ts)) · \(r.category) · \(Fmt.human(r.dur))").lineLimit(1)
                    }
                    .font(.caption.monospacedDigit()).foregroundStyle(Color.inkMute)
                }
                .frame(maxWidth: .infinity, alignment: .leading).contentShape(.rect)
            }
            .buttonStyle(.plain)
            if r.deleted {
                Button("恢复") { store.edit(r.name) { $0.deleted = false } }
                    .font(.footnote.weight(.semibold)).buttonStyle(.bordered)
            } else if r.audio != nil {
                StarButton(rec: r)
            }
        }
        .card(8)
    }
}

struct InfoView: View {
    @Environment(Store.self) private var store
    @Environment(\.dismiss) private var dismiss
    @State private var asking = false

    var body: some View {
        let live = store.active.count
        NavigationStack {
            List {
                Section("内容") {
                    LabeledContent("更新到", value: store.payload.map { Fmt.full($0.exportedAt) } ?? "还没跟 Mac 同步过")
                    LabeledContent("纪要", value: "\(live) 篇，回收站 \(store.recs.count - live) 篇")
                    LabeledContent("声音在手机上", value: "\(store.recs.filter { $0.local != nil }.count) 段")
                    LabeledContent("逐字稿", value: "\(store.recs.reduce(0) { $0 + $1.segs.count }) 句")
                }
                Section {
                    LabeledContent("还没传到 Mac", value: "\(store.editCount) 条")
                    if let e = store.saveError { Text(e).foregroundStyle(Tone.bad.text) }
                    Button("撤销这些改动", role: .destructive) { asking = true }.disabled(store.editCount == 0)
                } header: { Text("手机上的改动") } footer: {
                    Text("打勾、改标题、改分类、收藏、移入回收站，连上 Mac 时会自动传过去。")
                }
                Section {
                    Text("从手环拉来的录音会传到 Mac 识别，识别完手机上的声音就删掉；点了星标的留在手机。没收藏的在 Mac 上，点播放会现取。").font(.subheadline).foregroundStyle(Color.inkDim)
                }
            }
            .navigationTitle("设置").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
            .confirmationDialog("撤销 \(store.editCount) 条录音上的改动？不能恢复。", isPresented: $asking, titleVisibility: .visible) {
                Button("撤销全部改动", role: .destructive) { store.clearEdits() }
            }
        }
    }
}
