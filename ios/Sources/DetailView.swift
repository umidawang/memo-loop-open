import SwiftUI

struct DetailView: View {
    let name: String
    @Environment(Store.self) private var store
    @Environment(Player.self) private var player
    @State private var renaming = false
    @State private var draft = ""
    @State private var copied = false

    var body: some View {
        if let r = store.rec(name) { content(r) } else { EmptyNote(text: "找不到这条录音") }
    }

    private func content(_ r: Recording) -> some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                top(r)
                if !r.topics.isEmpty { topics(r) }
                if !r.todos.isEmpty {
                    section("待办") {
                        VStack(spacing: 0) {
                            ForEach(r.todos.indices, id: \.self) { TodoRow(item: TodoItem(rec: r, index: $0), showSource: false) }
                        }
                        .padding(.leading, -12)
                    }
                }
                transcript(r)
            }
            .padding(.horizontal, 16).padding(.bottom, 20)
        }
        .background(Color.bg.ignoresSafeArea())
        .navigationTitle("\(r.date.dropFirst(5)) \(Fmt.clock(r.ts))").navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItemGroup(placement: .primaryAction) {
                Button { store.edit(name) { $0.starred = !r.starred } } label: { Image(systemName: r.starred ? "star.fill" : "star") }
                    .accessibilityLabel(r.starred ? "取消收藏" : "收藏，声音留在手机")
                Menu {
                    Button("改标题", systemImage: "pencil") { draft = r.displayTitle; renaming = true }
                    if !r.text.isEmpty {
                        Button("复制逐字稿", systemImage: "doc.on.doc") { copy(r) }
                        ShareLink("分享文字", item: "\(r.displayTitle)\n\(r.date) \(r.timeRange)\n\n\(r.summary)\n\n\(r.text)")
                    }
                    if r.deleted {
                        Button("从回收站恢复", systemImage: "arrow.uturn.backward") { store.edit(name) { $0.deleted = false } }
                    } else {
                        Button("移入回收站", systemImage: "trash", role: .destructive) { store.edit(name) { $0.deleted = true } }
                    }
                } label: { Image(systemName: "ellipsis") }
                .accessibilityLabel("更多")
            }
        }
        .alert("改标题", isPresented: $renaming) {
            TextField("标题", text: $draft)
            Button("取消", role: .cancel) {}
            Button("保存") {
                let t = draft.trimmingCharacters(in: .whitespacesAndNewlines)
                if !t.isEmpty { store.edit(name) { $0.title = t } }
            }
        }
    }

    private func copy(_ r: Recording) {
        UIPasteboard.general.string = r.text
        copied = true
        Task { try? await Task.sleep(for: .seconds(1.6)); copied = false }
    }

    private func section<C: View>(_ title: String, @ViewBuilder _ c: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(title).font(.headline).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            c()
        }
        .card()
    }

    private func top(_ r: Recording) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(r.displayTitle).font(.serif(23, .title)).foregroundStyle(Color.ink).textSelection(.enabled)
            Text("\(r.date) \(r.timeRange) · \(Fmt.dur(r.dur))").font(.footnote.monospacedDigit()).foregroundStyle(Color.inkMute)
            Flow {
                Menu {
                    Picker("分类", selection: .init(get: { r.category }, set: { c in store.edit(name) { $0.category = c } })) {
                        ForEach(store.categories, id: \.self) { Text($0) }
                    }
                } label: { Pill("\(r.category) ▾", .of(r.category)) }
                .accessibilityLabel("分类：\(r.category)，点按修改")
                if r.deleted { Pill("在回收站", .bad) }
                StatusPill(rec: r)
                ForEach(r.tags, id: \.self) { Pill("#\($0)", .mute) }
            }
            if r.confirm {
                HStack {
                    Text("分类是 AI 猜的，拿不太准").font(.footnote).foregroundStyle(Tone.warn.text)
                    Spacer()
                    Button("没错") { store.edit(name) { $0.confirmed = true } }.font(.footnote.weight(.bold)).foregroundStyle(Tone.warn.text).frame(minHeight: 36)
                }
                .padding(.horizontal, 12).padding(.vertical, 2).background(Tone.warn.bg, in: .rect(cornerRadius: 10))
            }
            if r.audio != nil {
                HStack(alignment: .top, spacing: 8) { PlayButton(rec: r); Scrubber(rec: r, height: 40) }
                Text(r.local != nil ? (r.starred ? "已收藏，声音留在手机" : store.until(r).map { "声音在手机上，\(Fmt.left($0))删掉，收藏就一直留着" } ?? "声音在手机上，识别完再留 24 小时，收藏就一直留着") : "声音在 Mac 上，点播放现取；收藏就存到手机")
                    .font(.caption).foregroundStyle(Color.inkMute)
            }
            Text(r.summary.isEmpty ? "没有摘要" : r.summary).font(.callout).lineSpacing(4)
                .foregroundStyle(r.summary.isEmpty ? Color.inkMute : Color.ink).textSelection(.enabled)
        }
        .card()
    }

    private func topics(_ r: Recording) -> some View {
        section("话题分段") {
            ForEach(Array(r.topics.enumerated()), id: \.offset) { i, t in
                if i > 0 { Divider() }
                Button { player.play(r, at: t.start) } label: {
                    VStack(alignment: .leading, spacing: 5) {
                        HStack(spacing: 7) {
                            Text("\(Fmt.dur(t.start))–\(Fmt.dur(t.end))").font(.caption.monospacedDigit()).foregroundStyle(Color.inkMute)
                            Pill(t.category, .of(t.category))
                        }
                        Text(t.title.isEmpty ? t.category : t.title).font(.subheadline.weight(.semibold)).foregroundStyle(Color.ink)
                        if !t.summary.isEmpty { Text(t.summary).font(.subheadline).foregroundStyle(Color.inkDim).lineSpacing(3) }
                    }
                    .multilineTextAlignment(.leading).frame(maxWidth: .infinity, alignment: .leading).contentShape(.rect)
                }
                .buttonStyle(.plain).disabled(r.audio == nil)
            }
        }
    }

    @ViewBuilder private func transcript(_ r: Recording) -> some View {
        HStack {
            Text("逐字稿").font(.headline).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            if !r.segs.isEmpty { Text("\(r.segs.count) 句").font(.footnote).foregroundStyle(Color.inkMute) }
            Spacer()
            if !r.text.isEmpty {
                Button { copy(r) } label: { Label(copied ? "已复制" : "复制", systemImage: copied ? "checkmark" : "doc.on.doc").font(.footnote.weight(.semibold)) }
                    .foregroundStyle(Color.inkDim).frame(minHeight: 44)
            }
        }
        .padding(.top, 4)
        if r.segs.isEmpty {
            Text(r.text.isEmpty ? "这段还没识别，传到 Mac 后会自动识别" : r.text).font(.callout).lineSpacing(4)
                .foregroundStyle(r.text.isEmpty ? Color.inkMute : Color.ink).textSelection(.enabled).card()
        } else {
            ForEach(Array(r.segs.enumerated()), id: \.offset) { SegRow(rec: r, seg: $0.element) }
        }
    }
}

struct SegRow: View {
    let rec: Recording
    let seg: Segment
    @Environment(Player.self) private var player

    private var speaker: String {
        guard seg.p.hasPrefix("SPEAKER_"), let n = Int(seg.p.dropFirst(8)) else { return seg.p }
        return "说话人 \(n + 1)"
    }

    var body: some View {
        let on = player.isCurrent(rec) && player.time >= seg.s && player.time <= seg.e + 0.35
        Button { player.play(rec, at: seg.s) } label: {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text(Fmt.dur(seg.s)).font(.caption.monospacedDigit()).foregroundStyle(Color.inkMute).frame(minWidth: 40, alignment: .leading)
                VStack(alignment: .leading, spacing: 2) {
                    if !seg.p.isEmpty { Text(speaker).font(.caption.weight(.semibold)).foregroundStyle(Color.inkMute) }
                    Text(seg.t).font(.callout).lineSpacing(4).foregroundStyle(Color.ink).multilineTextAlignment(.leading)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 12).padding(.vertical, 7)
            .background(on ? Color(hex: 0xfdeedd) : .clear, in: .rect(cornerRadius: 10))
            .contentShape(.rect)
        }
        .buttonStyle(.plain).disabled(rec.audio == nil).padding(.vertical, -4)
    }
}
