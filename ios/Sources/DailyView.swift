import SwiftUI

struct DailyView: View {
    @Environment(Store.self) private var store
    @State private var date = ""
    @State private var month = DateComponents(year: 2026, month: 12)
    @State private var domain = "全部"
    @State private var query = ""
    @State private var hits: [Hit]?
    @State private var showInfo = false

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                header
                searchField
                if let hits {
                    results(hits)
                } else {
                    CalendarCard(month: $month, date: $date).padding(.horizontal, 16)
                    if let day = store.dayMap[date] { dayContent(day) } else { EmptyNote(text: "这天没有录音") }
                }
            }
            .padding(.bottom, 20)
        }
        .scrollDismissesKeyboard(.immediately)
        .toolbar(.hidden, for: .navigationBar)
        .sheet(isPresented: $showInfo) { InfoView() }
        .onAppear { if date.isEmpty, let d = store.days.first { go(d.date) } }
        .task(id: query) {
            guard !query.trimmingCharacters(in: .whitespaces).isEmpty else { hits = nil; return }
            try? await Task.sleep(for: .milliseconds(220))
            let found = await store.searchAsync(query)
            if !Task.isCancelled { hits = found }
        }
    }

    private func go(_ d: String) {
        date = d
        let p = d.split(separator: "-").compactMap { Int($0) }
        month = DateComponents(year: p[0], month: p[1])
    }

    private var header: some View {
        HStack(alignment: .firstTextBaseline) {
            Text("行动").font(.serif(32, .largeTitle)).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            Text("\(store.active.count) 篇纪要").font(.footnote).foregroundStyle(Color.inkMute)
            Spacer()
            Button { showInfo = true } label: {
                Image(systemName: "gearshape").font(.title3).foregroundStyle(Color.inkDim).frame(width: 44, height: 44)
            }
            .accessibilityLabel("设置")
        }
        .padding(.horizontal, 16)
    }

    private var searchField: some View {
        HStack(spacing: 8) {
            Image(systemName: "magnifyingglass").foregroundStyle(Color.inkMute)
            TextField("搜关键词、人名、逐字稿", text: $query)
                .autocorrectionDisabled().textInputAutocapitalization(.never).submitLabel(.search)
            if !query.isEmpty {
                Button { query = "" } label: { Image(systemName: "xmark.circle.fill").foregroundStyle(Color.inkMute).frame(width: 32, height: 32) }
                    .buttonStyle(.plain).accessibilityLabel("清空搜索")
            }
        }
        .padding(.leading, 14).padding(.trailing, 8).frame(minHeight: 46)
        .background(Color.surface, in: .rect(cornerRadius: 14))
        .overlay { RoundedRectangle(cornerRadius: 14).strokeBorder(Color.line) }
        .padding(.horizontal, 16)
    }

    @ViewBuilder private func results(_ hits: [Hit]) -> some View {
        Text("命中 \(hits.count) 条，点句子从那一秒开始放").font(.footnote).foregroundStyle(Color.inkMute).padding(.horizontal, 16)
        if hits.isEmpty { EmptyNote(text: "没找到「\(query)」") }
        ForEach(hits) { HitCard(hit: $0, query: query).padding(.horizontal, 16) }
    }

    @ViewBuilder private func dayContent(_ day: Day) -> some View {
        let (title, sub) = Fmt.heading(day.date)
        let i = store.days.firstIndex { $0.date == day.date } ?? 0
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(title).font(.serif(25, .title)).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            Text(sub).font(.footnote).foregroundStyle(Color.inkMute)
            Spacer()
            step("chevron.left", "前一个有录音的日子", i + 1)
            step("chevron.right", "后一个有录音的日子", i - 1)
        }
        .padding(.horizontal, 16).padding(.top, 4)

        VStack(alignment: .leading, spacing: 14) {
            Ribbon(recs: day.recs)
            Text("\(day.recs.count) 段 · 已转写 \(day.done) 段 · 总时长 \(Fmt.dur(day.total))").font(.footnote).foregroundStyle(Color.inkMute)
            if let md = store.payload?.digests[day.date] { DigestBox(md: md).id(day.date) }
        }
        .card().padding(.horizontal, 16)

        let counts = Dictionary(grouping: day.recs, by: \.category).mapValues(\.count)
        let cats = store.categories.filter { counts[$0] != nil }
        let sel = cats.contains(domain) ? domain : "全部"
        Chips(items: [("全部", "全部 \(day.recs.count)", nil)] + cats.map { ($0, "\($0) \(counts[$0]!)", Tone.of($0).dot) },
              selection: .init(get: { sel }, set: { domain = $0 }))
        ForEach(day.recs.filter { sel == "全部" || $0.category == sel }) { MemoCard(rec: $0).padding(.horizontal, 16) }
    }

    private func step(_ icon: String, _ label: String, _ i: Int) -> some View {
        Button { go(store.days[i].date) } label: { Image(systemName: icon).font(.footnote.weight(.bold)).frame(width: 40, height: 40) }
            .foregroundStyle(Color.inkDim).disabled(!store.days.indices.contains(i))
            .opacity(store.days.indices.contains(i) ? 1 : 0.3).accessibilityLabel(label)
    }
}

struct DigestBox: View {
    let md: String
    @State private var open = false
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Divider()
            if open {
                MarkdownView(md)
            } else {
                MarkdownView(md).fixedSize(horizontal: false, vertical: true).frame(maxHeight: 190, alignment: .top).clipped()
                    .mask { LinearGradient(stops: [.init(color: .black, location: 0.65), .init(color: .clear, location: 1)], startPoint: .top, endPoint: .bottom) }
            }
            Button(open ? "收起" : "展开当日摘要") { withAnimation(.easeOut(duration: 0.2)) { open.toggle() } }
                .font(.subheadline.weight(.semibold)).foregroundStyle(Color.ink).frame(maxWidth: .infinity, minHeight: 36)
        }
    }
}

struct CalendarCard: View {
    @Binding var month: DateComponents
    @Binding var date: String
    @Environment(Store.self) private var store

    private var cal: Calendar { var c = Calendar(identifier: .gregorian); c.firstWeekday = 2; return c }

    private var cells: [Int?] {
        let first = cal.date(from: month)!
        let lead = (cal.component(.weekday, from: first) + 5) % 7
        return Array(repeating: nil, count: lead) + cal.range(of: .day, in: .month, for: first)!.map { $0 }
    }

    private func shift(_ n: Int) {
        let d = cal.date(byAdding: .month, value: n, to: cal.date(from: month)!)!
        month = cal.dateComponents([.year, .month], from: d)
    }

    var body: some View {
        VStack(spacing: 10) {
            HStack {
                Text(verbatim: "\(month.year!) 年 \(month.month!) 月").font(.serif(20)).foregroundStyle(Color.ink)
                Spacer()
                Button { shift(-1) } label: { Image(systemName: "chevron.left").frame(width: 44, height: 40) }.accessibilityLabel("上个月")
                Button { shift(1) } label: { Image(systemName: "chevron.right").frame(width: 44, height: 40) }.accessibilityLabel("下个月")
            }
            .font(.footnote.weight(.bold)).foregroundStyle(Color.inkDim)
            HStack(spacing: 2) {
                ForEach(["一", "二", "三", "四", "五", "六", "日"], id: \.self) {
                    Text($0).font(.caption).foregroundStyle(Color.inkMute).frame(maxWidth: .infinity)
                }
            }
            let cells = cells
            VStack(spacing: 4) {
                ForEach(0..<(cells.count + 6) / 7, id: \.self) { week in
                    HStack(spacing: 2) {
                        ForEach(week * 7..<week * 7 + 7, id: \.self) { i in
                            if i < cells.count, let d = cells[i] { cell(d) } else { Color.clear.frame(maxWidth: .infinity, maxHeight: 1) }
                        }
                    }
                }
            }
            Divider()
            HStack {
                ForEach(store.mainDomains, id: \.self) { c in
                    HStack(spacing: 5) {
                        Circle().fill(Tone.of(c).dot).frame(width: 8, height: 8)
                        Text(c).font(.caption).foregroundStyle(Color.inkDim)
                    }
                    if c != store.mainDomains.last { Spacer() }
                }
            }
        }
        .card(14)
    }

    private func cell(_ d: Int) -> some View {
        let key = String(format: "%04d-%02d-%02d", month.year!, month.month!, d)
        let day = store.dayMap[key], on = key == date
        return Button { date = key } label: {
            VStack(spacing: 3) {
                Text("\(d)").font(.serif(16, .body)).foregroundStyle(on ? .white : day == nil ? Color.inkMute.opacity(0.7) : Color.ink)
                HStack(spacing: 1.5) {
                    if let day {
                        if day.durations.isEmpty { Circle().fill(Tone.of(Store.media).dot).frame(width: 7, height: 7) }
                        // 圆点大小按当天时长占比，跟网页日历一致
                        ForEach(day.durations.prefix(4), id: \.cat) { x in
                            let s = (5 + x.sec / day.durations[0].sec * 5).rounded()
                            Circle().fill(Tone.of(x.cat).dot).frame(width: s, height: s)
                        }
                    }
                }
                .frame(height: 11)
                Text(day.map { "\($0.recs.count)篇" } ?? " ").font(.system(size: 10)).foregroundStyle(on ? .white.opacity(0.75) : Color.inkMute)
            }
            .frame(maxWidth: .infinity).padding(.vertical, 6)
            .background(on ? Color.charcoal : .clear, in: .rect(cornerRadius: 11))
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(month.month!)月\(d)日，\(day.map { "\($0.recs.count)篇" } ?? "没有录音")")
        .accessibilityAddTraits(on ? .isSelected : [])
    }
}

/// 08:00–22:00 当天活动色带
struct Ribbon: View {
    let recs: [Recording]
    var body: some View {
        VStack(spacing: 4) {
            Canvas { ctx, size in
                ctx.fill(Path(CGRect(origin: .zero, size: size)), with: .color(.tint))
                for r in recs.reversed() {
                    let a = Double(Fmt.minutes(r.ts) - 480), b = a + max(8, r.dur / 60)
                    let x0 = max(0, a) / 840, x1 = min(840, b) / 840
                    guard x1 > x0 else { continue }
                    ctx.fill(Path(CGRect(x: size.width * x0, y: 0, width: size.width * (x1 - x0), height: size.height)), with: .color(Tone.of(r.category).dot))
                }
            }
            .frame(height: 10).clipShape(.capsule)
            HStack {
                ForEach(["08:00", "12:00", "15:00", "18:00", "22:00"], id: \.self) { t in
                    Text(t)
                    if t != "22:00" { Spacer() }
                }
            }
            .font(.system(size: 10).monospacedDigit()).foregroundStyle(Color.inkMute)
        }
        .accessibilityHidden(true)
    }
}

struct MemoCard: View {
    let rec: Recording
    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            NavigationLink(value: rec.name) {
                VStack(alignment: .leading, spacing: 9) {
                    Text(rec.displayTitle).font(.headline).foregroundStyle(Color.ink).multilineTextAlignment(.leading)
                        .padding(.trailing, rec.audio == nil ? 0 : 34)
                    HStack(spacing: 6) {
                        Circle().fill(Tone.of(rec.category).dot).frame(width: 7, height: 7)
                        Text("\(rec.timeRange) · \(Fmt.human(rec.dur))").font(.footnote.monospacedDigit()).foregroundStyle(Color.inkDim)
                    }
                    Flow {
                        Pill(rec.category, .of(rec.category))
                        if rec.confirm { Pill("待确认", .warn) }
                        if rec.topics.count > 1 { Pill("\(rec.topics.count) 话题", .mute) }
                        StatusPill(rec: rec)
                    }
                    Text(rec.displaySummary).font(.subheadline).foregroundStyle(Color.inkDim).lineSpacing(3).lineLimit(3)
                        .multilineTextAlignment(.leading)
                }
                .frame(maxWidth: .infinity, alignment: .leading).contentShape(.rect)
            }
            .buttonStyle(.plain)
            if rec.audio != nil {
                HStack(alignment: .top, spacing: 8) { PlayButton(rec: rec); Scrubber(rec: rec) }
            }
        }
        .card(15)
        .overlay(alignment: .topTrailing) { if rec.audio != nil { StarButton(rec: rec).padding(4) } }
    }
}

struct HitCard: View {
    let hit: Hit
    let query: String
    @Environment(Player.self) private var player

    private func marked(_ s: String) -> AttributedString {
        var a = AttributedString(s)
        var from = a.startIndex
        while let r = a[from...].range(of: query.trimmingCharacters(in: .whitespaces), options: .caseInsensitive) {
            a[r].backgroundColor = Color(hex: 0xfcd5ae)
            from = r.upperBound
        }
        return a
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            NavigationLink(value: hit.rec.name) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(marked(hit.rec.displayTitle)).font(.headline).foregroundStyle(Color.ink).multilineTextAlignment(.leading)
                    HStack(spacing: 6) {
                        Circle().fill(Tone.of(hit.rec.category).dot).frame(width: 7, height: 7)
                        Text("\(hit.rec.date) \(Fmt.clock(hit.rec.ts)) · \(hit.rec.category)").font(.footnote.monospacedDigit()).foregroundStyle(Color.inkMute)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading).contentShape(.rect)
            }
            .buttonStyle(.plain)
            ForEach(Array(hit.segs.prefix(3).enumerated()), id: \.offset) { _, s in
                Button { player.play(hit.rec, at: s.s) } label: {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(Fmt.dur(s.s)).font(.caption.monospacedDigit()).foregroundStyle(Color.inkMute)
                        Text(marked(s.t)).font(.subheadline).foregroundStyle(Color.inkDim).multilineTextAlignment(.leading)
                    }
                    .frame(maxWidth: .infinity, minHeight: 32, alignment: .leading).contentShape(.rect)
                }
                .buttonStyle(.plain).disabled(hit.rec.audio == nil)
            }
            if hit.segs.count > 3 { Text("还有 \(hit.segs.count - 3) 句").font(.caption).foregroundStyle(Color.inkMute) }
        }
        .card(15)
    }
}
