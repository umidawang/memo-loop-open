import SwiftUI
import UIKit

/// 人声进度条：橙色有人声，灰色没声音。点一下或左右拖，松手从那儿放。
struct Scrubber: View {
    let rec: Recording
    var height: CGFloat = 26
    var dark = false
    @Environment(Player.self) private var player
    @State private var drag: Double?

    private var levels: [Double] { fine?.levels ?? rec.levels }
    private var voiced: [Int] { fine?.voiced ?? rec.voiced }
    private var fine: Player.Wave120? { player.isCurrent(rec) ? player.wave : nil }
    private var total: Double { player.isCurrent(rec) && player.duration > 0 ? player.duration : rec.dur }
    private var frac: Double { drag ?? player.fraction(rec) }

    private func hasVoice(_ f: Double) -> Bool {
        if player.isCurrent(rec), let v = player.voice, !v.isEmpty { return v.contains { $0.contains(f * total) } }
        let v = voiced
        return !v.isEmpty && v[min(v.count - 1, max(0, Int(f * Double(v.count))))] == 1
    }

    var body: some View {
        VStack(spacing: 4) {
            Canvas { ctx, size in
                let lv = levels, vo = voiced, n = lv.count
                guard n > 0 else { return }
                let step = size.width / CGFloat(n), at = frac
                for i in 0..<n {
                    let v = i < vo.count && vo[i] == 1, passed = at > 0 && Double(i) / Double(n) <= at
                    let pct = v ? max(26, lv[i]) : 10
                    let h = max(2, size.height * CGFloat(min(100, pct)) / 100)
                    let c: Color = v ? (passed ? (dark ? .init(hex: 0xf2a65a) : .init(hex: 0xd9822b)) : (dark ? .init(hex: 0x8a6f55) : .init(hex: 0xf2c493)))
                        : (dark ? .init(hex: passed ? 0x77736a : 0x4a4843) : .init(hex: passed ? 0xaaa69b : 0xdcd8cd))
                    ctx.fill(Path(roundedRect: CGRect(x: CGFloat(i) * step, y: (size.height - h) / 2, width: max(1, step - 1.2), height: h), cornerRadius: 1), with: .color(c))
                }
                if at > 0 {
                    ctx.fill(Path(roundedRect: CGRect(x: min(size.width - 2, max(0, size.width * at - 1)), y: 0, width: 2, height: size.height), cornerRadius: 1),
                             with: .color(dark ? .white : .charcoal))
                }
            }
            .frame(height: height)
            .padding(.vertical, 5).contentShape(.rect)
            .overlay { ScrubPad(tap: go, move: { drag = $0 }, end: { if $0, let d = drag { go(d) }; drag = nil }) }
            HStack {
                if let d = drag {
                    Text("\(Fmt.dur(total * d)) · \(hasVoice(d) ? "有人声" : "没声音")").fontWeight(.semibold).foregroundStyle(dark ? .white : Color.ink)
                } else if player.isCurrent(rec) {
                    Text(Fmt.dur(player.time))
                } else {
                    Text(rec.voicedSec > 0 ? "有声 \(Fmt.dur(rec.voicedSec))" : "静音")
                }
                Spacer()
                Text(Fmt.dur(total))
            }
            .font(.caption2.monospacedDigit()).foregroundStyle(dark ? .white.opacity(0.7) : Color.inkMute)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("播放进度").accessibilityValue("\(Fmt.dur(frac * total))，共 \(Fmt.dur(total))")
        .accessibilityAdjustableAction { player.isCurrent(rec) ? player.step($0 == .increment ? 15 : -15) : player.play(rec) }
    }

    private func go(_ f: Double) {
        let t = total * min(1, max(0, f))
        player.isCurrent(rec) ? player.seek(t) : player.play(rec, at: t)
    }
}

/// 只认横着拖。竖着滑的让给列表翻页，也不会触发右滑返回。
private struct ScrubPad: UIViewRepresentable {
    let tap: (Double) -> Void, move: (Double) -> Void, end: (Bool) -> Void

    func makeUIView(context: Context) -> UIView {
        let v = UIView(), c = context.coordinator
        v.backgroundColor = .clear
        let pan = UIPanGestureRecognizer(target: c, action: #selector(Pad.pan))
        pan.delegate = c
        pan.maximumNumberOfTouches = 1
        v.addGestureRecognizer(pan)
        v.addGestureRecognizer(UITapGestureRecognizer(target: c, action: #selector(Pad.tap)))
        return v
    }
    func updateUIView(_ v: UIView, context: Context) { context.coordinator.pad = self }
    func makeCoordinator() -> Pad { Pad(self) }

    final class Pad: NSObject, UIGestureRecognizerDelegate {
        var pad: ScrubPad
        init(_ p: ScrubPad) { pad = p }
        private func at(_ g: UIGestureRecognizer) -> Double { Double(min(1, max(0, g.location(in: g.view).x / max(1, g.view?.bounds.width ?? 1)))) }

        @objc func tap(_ g: UITapGestureRecognizer) { pad.tap(at(g)) }
        @objc func pan(_ g: UIPanGestureRecognizer) {
            switch g.state {
            case .began, .changed: pad.move(at(g))
            case .ended: pad.end(true)
            default: pad.end(false)
            }
        }
        func gestureRecognizerShouldBegin(_ g: UIGestureRecognizer) -> Bool {
            guard let p = g as? UIPanGestureRecognizer else { return true }
            let v = p.velocity(in: p.view)
            return abs(v.x) > abs(v.y)
        }
        func gestureRecognizer(_ g: UIGestureRecognizer, shouldBeRequiredToFailBy other: UIGestureRecognizer) -> Bool {
            g is UIPanGestureRecognizer && other is UIPanGestureRecognizer
        }
    }
}

/// 收藏：声音留在手机上；没收藏的，识别完过 24 小时只剩文字
struct StarButton: View {
    let rec: Recording
    var dark = false
    @Environment(Store.self) private var store
    var body: some View {
        Button { store.edit(rec.name) { $0.starred = !rec.starred } } label: {
            Image(systemName: rec.starred ? "star.fill" : "star").font(.subheadline)
                .foregroundStyle(rec.starred ? Tone.warn.dot : dark ? .white.opacity(0.7) : Color.inkMute)
                .frame(width: 40, height: 44).contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(rec.starred ? "取消收藏" : "收藏，声音留在手机")
    }
}
