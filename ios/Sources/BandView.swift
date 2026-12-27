import SwiftUI

struct BandView: View {
    @Environment(Band.self) private var band
    @Environment(Store.self) private var store
    @Environment(MacSync.self) private var mac
    @Environment(AutoSync.self) private var auto
    @State private var showLog = false

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                PageTitle(title: "手环", sub: "拉到手机，传给 Mac 识别")
                panel.padding(.horizontal, 16)
                autoCard.padding(.horizontal, 16)
                longCard.padding(.horizontal, 16)
                keepCard.padding(.horizontal, 16)
                macCard.padding(.horizontal, 16)
                pulledList
                if !band.logs.isEmpty { log.padding(.horizontal, 16) }
                Text(Self.version).font(.footnote).foregroundStyle(Color.inkMute).frame(maxWidth: .infinity).padding(.top, 4)
            }
            .padding(.bottom, 20)
        }
        .toolbar(.hidden, for: .navigationBar)
        .onChange(of: band.busy, initial: true) { _, on in UIApplication.shared.isIdleTimerDisabled = on }
    }

    private static let version: String = {
        let i = Bundle.main.infoDictionary
        return "行动 \(i?["CFBundleShortVersionString"] as? String ?? "?") 版（\(i?["CFBundleVersion"] as? String ?? "?")）"
    }()

    // MARK: 状态和按钮

    private var headline: String {
        switch band.phase {
        case .idle: band.result ?? "还没连接"
        case .connecting: "正在找手环"
        case .checking: "连上了，正在读状态"
        case .pulling: band.confirming ? "拿到了，正在等手环确认它还留着" : band.progress.bytes > 0 ? "正在拉第 \(band.progress.index) 段" : "正在问手环有没有录音"
        case .failed(let m, _): m
        }
    }

    private var panel: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 8) {
                if band.busy { ProgressView().controlSize(.small) }
                Text(headline).font(.headline).foregroundStyle(failed ? Tone.bad.text : Color.ink).fixedSize(horizontal: false, vertical: true)
            }
            if band.phase == .pulling, band.progress.bytes > 0 { progress }
            if band.status.battery != nil { facts }
            if band.liveSeconds > 0 {
                Text("手环正在推实时语音，已存 \(Fmt.dur(band.liveSeconds))").font(.footnote).foregroundStyle(Color.inkDim)
            }
            buttons
            Text(band.busy ? (auto.on ? "手机放在手环旁边就行，可以锁屏。" : "手机放在手环旁边，别锁屏、别切走。") : band.keepOnBand ? "手环不删，拉完可以再去官方 App 同步。" : "整段拉完后，手环会删掉它自己那份。手机上的留到 Mac 识别完再过 24 小时。")
                .font(.footnote).foregroundStyle(Color.inkMute).fixedSize(horizontal: false, vertical: true)
        }
        .card()
    }

    private var failed: Bool { if case .failed = band.phase { true } else { false } }

    private var progress: some View {
        let p = band.progress
        func mb(_ n: Int) -> String { (Double(n) / 1_048_576).formatted(.number.precision(.fractionLength(1))) }
        return VStack(alignment: .leading, spacing: 6) {
            ProgressView(value: p.fraction).tint(Color.charcoal)
            HStack {
                if let i = p.info { Text("\(Fmt.clock(Double(i.start))) 开始，\(Fmt.human(Double(max(0, i.end - i.start))))") }
                Spacer()
                Text(p.total > 0 ? "\(Int(p.fraction * 100))% · \(mb(p.bytes)) MB · \(Int(p.perSecond / 1024)) KB/s" : "\(mb(p.bytes)) MB")
            }
            .font(.caption.monospacedDigit()).foregroundStyle(Color.inkDim)
        }
    }

    private var facts: some View {
        let s = band.status
        return Flow {
            if let b = s.battery { Pill("电量 \(b)%\(s.charging ? "，充电中" : "")", b <= 15 && !s.charging ? .bad : .mute) }
            if s.recording == true, band.connected { Pill("正在录音", .ok) }
            if s.storageFull { Pill("手环存满了", .bad) }
        }
    }

    @ViewBuilder private var buttons: some View {
        if band.busy {
            big("停止", filled: false) { band.stop() }
        } else {
            big(band.keepOnBand ? "拉最早一段，手环留一份" : "拉取录音", filled: true) { band.startPull() }
            HStack(spacing: 10) {
                if case .failed(_, pickable: true) = band.phase {
                    big("从列表里选手环", filled: false) { Task { await EALink.pick(); band.startCheck() } }
                }
                big("只试连接", filled: false) { band.startCheck() }
            }
        }
    }

    private func big(_ t: String, filled: Bool, _ act: @escaping () -> Void) -> some View {
        Button(action: act) {
            Text(t).font(.subheadline.weight(.semibold)).foregroundStyle(filled ? .white : Color.ink)
                .frame(maxWidth: .infinity, minHeight: 48)
                .background(filled ? Color.charcoal : Color.surface, in: .rect(cornerRadius: 14))
                .overlay { RoundedRectangle(cornerRadius: 14).strokeBorder(filled ? .clear : Color.line) }
                .contentShape(.rect)
        }
        .buttonStyle(.plain)
    }

    // MARK: 长录音

    private static func hm(_ s: Int) -> String { String(format: "%02d:%02d", s / 3600 % 24, s / 60 % 60) }

    private var longCard: some View {
        let s = band.status
        let note: (String, Bool) = switch s.longRecord {
        case nil: ("连上手环时会按这个开关设好。", false)
        case band.wantLong?: (s.longRecord == true ? (s.why ?? "手环上已开启。") : "手环上已关闭，不会自动录音。", s.longRecord == true && s.why != nil)
        default: ("手环上还没改过来，连上时会再设一次。", true)
        }
        return VStack(alignment: .leading, spacing: 6) {
            Toggle("离线长录音", isOn: .init(get: { band.wantLong }, set: { band.setLong($0) }))
                .font(.headline).foregroundStyle(Color.ink).tint(Tone.ok.dot).disabled(band.busy)
            Text("开着时，手环不连手机也会自己录，拉取时一起拿走。").font(.footnote).foregroundStyle(Color.inkDim)
            Text(note.0).font(.footnote).foregroundStyle(note.1 ? Tone.warn.text : Color.inkMute)
            if band.wantLong, let q = s.quiet {
                Text("每天 \(Self.hm(q.from))–\(Self.hm(q.to)) 免打扰，手环不录。").font(.footnote).foregroundStyle(Color.inkMute)
            }
        }
        .card()
    }

    // MARK: 自动同步

    private var autoCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Toggle("自动同步", isOn: .init(get: { auto.on }, set: { auto.set(on: $0) }))
                .font(.headline).foregroundStyle(Color.ink).tint(Tone.ok.dot)
            Text("App 一直待在后台，隔一阵连一次手环，拉完传给 Mac。会多费些电。").font(.footnote).foregroundStyle(Color.inkDim)
            if auto.on {
                Picker("多久一次", selection: .init(get: { auto.every }, set: { auto.set(every: $0) })) {
                    ForEach(AutoSync.choices, id: \.self) { Text($0 < 60 ? "\($0) 分钟" : "\($0 / 60) 小时").tag($0) }
                }
                .pickerStyle(.segmented).padding(.vertical, 2)
                Text("每连一次，手环正在录的那段会从中间断开，太勤了录音会碎。").font(.footnote).foregroundStyle(Color.inkMute)
                if let r = auto.runs.last {
                    Text("上次 \(Self.when(r.at))：\(r.text)").font(.footnote).foregroundStyle(r.ok ? Color.inkDim : Tone.warn.text).lineLimit(5)
                }
                if auto.running { Text("正在同步").font(.footnote).foregroundStyle(Color.inkDim) }
                else if let n = auto.next { Text("下次 \(Self.when(n)) 左右").font(.footnote.monospacedDigit()).foregroundStyle(Color.inkDim) }
                Text(band.keepOnBand ? "开着「给官方 App 留一份」，每次只能拿到最早一段，后面的要等官方 App 同步走。想全自动就关掉它。" : "官方 App 要划掉，两个一起开会抢手环。")
                    .font(.footnote).foregroundStyle(Tone.warn.text)
                Text("别从后台把「行动」划掉，划掉就停了。").font(.footnote).foregroundStyle(Tone.warn.text)
                if auto.mute { Text("没开通知权限，自动同步停了没法提醒你。").font(.footnote).foregroundStyle(Tone.warn.text) }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
        .card()
    }

    private static func when(_ d: Date) -> String {
        let t = d.timeIntervalSince1970
        return (Fmt.day(t) == Fmt.day(Date().timeIntervalSince1970) ? "" : String(Fmt.day(t).suffix(5)) + " ") + Fmt.clock(t)
    }

    private var keepCard: some View {
        VStack(alignment: .leading, spacing: 6) {
            Toggle("给官方 App 留一份", isOn: .init(get: { band.keepOnBand }, set: { band.setKeep($0) }))
                .font(.headline).foregroundStyle(Color.ink).tint(Tone.ok.dot).disabled(band.busy)
            Text("快拉完时断开，手环就不删，官方 App 还能同步。手机上这份末尾会少几秒，头一次十几秒。").font(.footnote).foregroundStyle(Color.inkDim)
            Text("一次只拿得到最早的一段，后面的要等官方 App 同步完。十秒以内的短录音留不住，会直接取走。")
                .font(.footnote).foregroundStyle(band.keepOnBand ? Tone.warn.text : Color.inkMute)
        }
        .fixedSize(horizontal: false, vertical: true)
        .card()
    }

    // MARK: Mac

    private var macCard: some View {
        let (title, bad): (String, Bool) = switch mac.phase {
        case .idle: (mac.linked ? "还没同步" : "还没连，录音先留在手机上", false)
        case .running(let s): (s, false)
        case .ok(let d, let direct): ("\(Fmt.clock(d.timeIntervalSince1970)) 同步过，\(direct ? "直连" : "走域名")", false)
        case .failed(let s): (s, true)
        }
        let busy = if case .running = mac.phase { true } else { false }
        return VStack(alignment: .leading, spacing: 10) {
            macLine(title, bad: bad, busy: busy)
            if mac.linked {
                DisclosureGroup("换一台 Mac") { linkHelp.padding(.top, 6) }
                    .font(.footnote.weight(.semibold)).tint(Color.inkDim).foregroundStyle(Color.inkDim)
            } else { linkHelp }
        }
        .card()
    }

    private var linkHelp: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("在 Mac 的网页里打开「手环同步」，点「连接手机」，用 iPhone 相机扫那个码。也可以复制连接码，到这里粘贴。")
                .font(.footnote).foregroundStyle(Color.inkDim).fixedSize(horizontal: false, vertical: true)
            big("粘贴连接码", filled: !mac.linked) { mac.read(code: UIPasteboard.general.string ?? "") }
        }
    }

    private func macLine(_ title: String, bad: Bool, busy: Bool) -> some View {
        HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 4) {
                Text("Mac").font(.headline).foregroundStyle(Color.ink)
                Text(title).font(.footnote).foregroundStyle(bad ? Tone.bad.text : Color.inkMute).fixedSize(horizontal: false, vertical: true)
                if let n = mac.macNote { Text(n).font(.footnote).foregroundStyle(Tone.warn.text).fixedSize(horizontal: false, vertical: true) }
            }
            Spacer(minLength: 0)
            if busy { ProgressView().controlSize(.small).frame(width: 44, height: 44) } else if mac.linked {
                Button("立即同步") { Task { await mac.sync() } }.font(.subheadline.weight(.semibold)).foregroundStyle(Color.ink).frame(minHeight: 44)
            }
        }
    }

    // MARK: 拉下来的

    @ViewBuilder private var pulledList: some View {
        let wait = band.pulled.filter { $0.doneAt == nil }, done = band.pulled.filter { $0.doneAt != nil }
        HStack {
            Text("等 Mac 识别").font(.serif(19)).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
            Text("\(wait.count) 段").font(.footnote).foregroundStyle(Color.inkMute)
            Spacer()
            if !band.pulled.isEmpty {
                ShareLink(items: band.pulled.map { BandFiles.url($0.base, "bin") }) {
                    Label("导出", systemImage: "square.and.arrow.up").font(.footnote.weight(.semibold))
                }
                .foregroundStyle(Color.inkDim).frame(minHeight: 44)
            }
        }
        .padding(.horizontal, 16).padding(.top, 4)
        if wait.isEmpty { EmptyNote(text: "没有等着识别的录音。\n识别完的看「纪要」。") }
        ForEach(wait, id: \.base) { m in row(m).padding(.horizontal, 16) }
        if !done.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Text("还在手机上的声音").font(.serif(19)).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader)
                    Text("\(done.count) 段").font(.footnote).foregroundStyle(Color.inkMute)
                }
                Text("点星标就一直留着，没点的 24 小时后删声音，纪要还在。").font(.footnote).foregroundStyle(Color.inkDim)
            }
            .padding(.horizontal, 16).padding(.top, 4)
            ForEach(done, id: \.base) { m in row(m).padding(.horizontal, 16) }
        }
    }

    private func row(_ m: PulledMeta) -> some View {
        let r = store.rec(m) ?? Recording(m)
        return HStack(spacing: 8) {
            PlayButton(rec: r)
            NavigationLink(value: r.name) {
                VStack(alignment: .leading, spacing: 5) {
                    Text(r.displayTitle).font(.subheadline.weight(.semibold)).foregroundStyle(Color.ink).lineLimit(1)
                    Text("\(r.date.dropFirst(5)) \(r.timeRange) · \(Fmt.human(r.dur))").font(.caption.monospacedDigit()).foregroundStyle(Color.inkMute).lineLimit(1)
                    Text(step(m, r).0).font(.caption).foregroundStyle(step(m, r).1 ? Tone.bad.text : Color.inkDim).lineLimit(2).multilineTextAlignment(.leading)
                }
                .frame(maxWidth: .infinity, alignment: .leading).contentShape(.rect)
            }
            .buttonStyle(.plain).disabled(store.rec(m) == nil)
            if !m.complete { Pill("半截", .warn) } else if m.kept == true { Pill("手环留了一份", .mute) }
            if store.rec(r.name) != nil { StarButton(rec: r) }
        }
        .card(8)
    }

    /// 这段录音走到哪一步了
    private func step(_ m: PulledMeta, _ r: Recording) -> (String, Bool) {
        if let p = mac.problems[m.base] { return (p, true) }
        if mac.uploading == m.base { return ("正在传给 Mac", false) }
        if let t = m.until { return (r.starred ? "已收藏，下次同步挪到收藏里" : "\(Fmt.left(t))删掉声音", false) }
        guard m.remote != nil else { return ("等着传给 Mac", false) }
        switch r.status {
        case "running": return ("Mac 正在识别", false)
        case "error": return ("Mac 识别失败，到 Mac 上看原因", true)
        default: return ("已传到 Mac，排队识别", false)
        }
    }

    private var log: some View {
        DisclosureGroup("连接日志", isExpanded: $showLog) {
            VStack(alignment: .leading, spacing: 10) {
                Text(band.logs.joined(separator: "\n")).font(.caption.monospaced()).foregroundStyle(Color.inkDim)
                    .frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled)
                ShareLink("导出日志", item: band.logs.joined(separator: "\n")).font(.footnote.weight(.semibold))
            }
            .padding(.top, 8)
        }
        .font(.subheadline.weight(.semibold)).tint(Color.inkDim).card()
    }
}
