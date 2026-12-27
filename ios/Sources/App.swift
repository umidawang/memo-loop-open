import SwiftUI

@main
struct MemoLoopApp: App {
    @State private var store: Store
    @State private var player: Player
    @State private var band: Band
    @State private var mac: MacSync
    @State private var auto: AutoSync

    init() {
        let s = Store(), p = Player(), b = Band { try await EALink.open($0) }
        let m = MacSync(store: s, band: b), keep = Alive()
        let a = AutoSync(store: s, band: b, mac: m, alive: keep)
        keep.inUse = { p.isPlaying }
        p.alive = keep
        Player.purgeTemp()
        p.fetch = { try await m.audio($0) }
        m.onRename = { p.renamed($0, to: $1) }
        _store = State(initialValue: s)
        _player = State(initialValue: p)
        _band = State(initialValue: b)
        _mac = State(initialValue: m)
        _auto = State(initialValue: a)
    }

    var body: some Scene {
        WindowGroup {
            RootView()
                .onOpenURL { mac.read(code: $0.absoluteString) }
                .alert("连到这台 Mac？", isPresented: .init(get: { mac.offer != nil }, set: { if !$0 { mac.offer = nil } }), presenting: mac.offer) { c in
                    Button("连接") { Task { await mac.connect(c) } }
                    Button("取消", role: .cancel) {}
                } message: { c in
                    Text("\(c.host)\(c.public.isEmpty ? "" : "\n\(c.public)")\n\n录音会传到这台 Mac。不是你自己的就点取消。")
                }
                .environment(store)
                .environment(player)
                .environment(band)
                .environment(mac)
                .environment(auto)
                .preferredColorScheme(.light)
                .tint(Color.ink)
                .environment(\.locale, Locale(identifier: "zh-Hans"))
        }
        .backgroundTask(.appRefresh(AutoSync.taskID)) { [auto] in await auto.woken() }
    }
}

enum AppTab: String { case daily, todos, band, diary, library }

struct RootView: View {
    @Environment(Store.self) private var store
    @Environment(Band.self) private var band
    @Environment(MacSync.self) private var mac
    @Environment(AutoSync.self) private var auto
    @Environment(\.scenePhase) private var scene
    @State private var tab: AppTab

    init(tab: AppTab = .daily) { _tab = State(initialValue: tab) }

    var body: some View {
        if !store.loaded {
            VStack(spacing: 14) {
                Text("行动").font(.serif(34, .largeTitle)).foregroundStyle(Color.ink)
                ProgressView()
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity).background(Color.bg)
            .task {
                await auto.boot()
            }
        } else if let e = store.loadError {
            EmptyNote(text: e).frame(maxHeight: .infinity).background(Color.bg)
        } else {
            TabView(selection: $tab) {
                Screen { DailyView() }.tabItem { Label("纪要", systemImage: "calendar") }.tag(AppTab.daily)
                Screen { TodosView() }.tabItem { Label("待办", systemImage: "checklist") }.tag(AppTab.todos)
                Screen { BandView() }.tabItem { Label("手环", systemImage: "dot.radiowaves.left.and.right") }.tag(AppTab.band)
                if store.diaryOn { Screen { DiaryView() }.tabItem { Label(store.diaryName, systemImage: "book.closed") }.tag(AppTab.diary) }
                Screen { LibraryView() }.tabItem { Label("全部录音", systemImage: "waveform") }.tag(AppTab.library)
            }
            .onChange(of: store.diaryOn) { _, on in if !on, tab == .diary { tab = .daily } }
            .id(store.payload?.tabs?.map(\.color).joined())      // 换了颜色，整页重画一遍
            .onChange(of: band.busy) { _, on in if !on { mac.poke() } }   // 拉完就传
            .task(id: scene == .active && auto.ready) {
                // App 开着的时候自动同步：有东西在等 Mac 就 15 秒看一次，否则一分半
                guard scene == .active, auto.ready, mac.auto else { return }
                while !Task.isCancelled {
                    if !band.busy { await mac.sync() }
                    try? await Task.sleep(for: .seconds(mac.waiting ? 15 : 90))
                }
            }
        }
    }
}

/// 每个标签页共用的外壳：导航、详情跳转、底部播放条
struct Screen<Content: View>: View {
    @ViewBuilder let content: Content
    @Environment(Store.self) private var store
    @Environment(Player.self) private var player

    var body: some View {
        NavigationStack {
            content
                .background(Color.bg.ignoresSafeArea())
                .navigationDestination(for: String.self) { DetailView(name: $0) }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) { MiniPlayer() }
        .alert("出了点问题", isPresented: .init(get: { player.error != nil }, set: { if !$0 { player.error = nil } })) {
            Button("知道了") {}
        } message: { Text(player.error ?? "") }
    }
}

struct MiniPlayer: View {
    @Environment(Player.self) private var player
    @Environment(Store.self) private var store

    private var voiceNote: String {
        guard let v = player.voice else { return "正在找人声" }
        if v.isEmpty { return "没找到人声，照常播放" }
        let s = Voice.seconds(v)
        return "人声 \(Fmt.dur(s))，跳过 \(Fmt.dur(max(0, player.duration - s)))"
    }

    var body: some View {
        if let c = player.current {
            let r = store.rec(c.name) ?? c
            VStack(spacing: 4) {
                HStack(spacing: 10) {
                    Button { player.toggle() } label: {
                        Image(systemName: player.isPlaying ? "pause.fill" : "play.fill")
                            .frame(width: 40, height: 40).background(Color.white.opacity(0.14), in: .circle)
                    }
                    .accessibilityLabel(player.isPlaying ? "暂停" : "播放")
                    Text(r.displayTitle).font(.subheadline.weight(.semibold)).lineLimit(1)
                    Spacer(minLength: 0)
                    if store.rec(c.name) != nil { StarButton(rec: r, dark: true) }
                    Button { player.close() } label: {
                        Image(systemName: "xmark").font(.footnote.weight(.bold)).frame(width: 36, height: 40)
                    }
                    .accessibilityLabel("关闭播放器")
                }
                Scrubber(rec: r, height: 30, dark: true).padding(.horizontal, 4)
                HStack(spacing: 8) {
                    Button { player.setVoiceOnly(!player.voiceOnly) } label: {
                        Label("只听人声", systemImage: player.voiceOnly ? "checkmark" : "person.wave.2").font(.footnote.weight(.semibold))
                            .padding(.horizontal, 12).frame(minHeight: 32)
                            .foregroundStyle(player.voiceOnly ? Color.charcoal : .white)
                            .background(player.voiceOnly ? Color(hex: 0xf2a65a) : .white.opacity(0.14), in: .capsule)
                            .frame(minHeight: 44).contentShape(.rect)
                    }
                    .accessibilityLabel("只听人声").accessibilityValue(player.voiceOnly ? "开" : "关")
                    if player.voiceOnly { Text(voiceNote).font(.caption.monospacedDigit()).foregroundStyle(.white.opacity(0.7)).lineLimit(1) }
                    Spacer(minLength: 0)
                    Button { player.cycleSpeed() } label: {
                        Text("\(player.speed.formatted())x").font(.footnote.weight(.semibold).monospacedDigit())
                            .frame(minWidth: 44, minHeight: 44)
                    }
                    .accessibilityLabel("播放速度 \(player.speed.formatted()) 倍")
                }
                .padding(.leading, 2)
            }
            .buttonStyle(.plain).foregroundStyle(.white)
            .padding(.horizontal, 12).padding(.top, 8).padding(.bottom, 2)
            .background(Color.charcoal, in: .rect(cornerRadius: 18))
            .padding(.horizontal, 12).padding(.bottom, 6)
        }
    }
}

struct PlayButton: View {
    let rec: Recording
    @Environment(Player.self) private var player
    var body: some View {
        let on = player.isCurrent(rec) && player.isPlaying
        Button { player.toggle(rec) } label: {
            Group {
                if player.loading == rec.name { ProgressView().controlSize(.small) } else { Image(systemName: on ? "pause.fill" : "play.fill").font(.footnote) }
            }
                .foregroundStyle(on ? .white : Color.ink)
                .frame(width: 36, height: 36)
                .background(on ? Color.charcoal : Color.surface, in: .circle)
                .overlay { Circle().strokeBorder(Color.line) }
                .frame(width: 44, height: 44).contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(on ? "暂停" : "播放 \(rec.displayTitle)")
    }
}
