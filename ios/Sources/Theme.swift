import SwiftUI
import UIKit

extension Color {
    init(hex: UInt32) {
        self.init(.sRGB, red: Double(hex >> 16 & 255) / 255, green: Double(hex >> 8 & 255) / 255, blue: Double(hex & 255) / 255)
    }
    static let bg = Color(hex: 0xf4f3ee), surface = Color.white, surfaceSoft = Color(hex: 0xfaf9f5), tint = Color(hex: 0xefede6)
    static let line = Color(hex: 0xe6e3da)
    static let ink = Color(hex: 0x1f1e1c), inkDim = Color(hex: 0x68655e), inkMute = Color(hex: 0x858177)
    static let charcoal = Color(hex: 0x252421)
}

struct Tone {
    let dot, text, bg, border: Color
    /// 分类颜色由用户定，文字和底色从那个颜色推出来
    @MainActor private static var custom: [String: Tone] = [:]
    @MainActor static func use(_ tabs: [Payload.Tab]) {
        custom = Dictionary(tabs.compactMap { t in UInt32(t.color.dropFirst(), radix: 16).map { (t.name, Tone(hex: $0)) } }, uniquingKeysWith: { a, _ in a })
    }
    @MainActor static func of(_ cat: String) -> Tone { custom[cat] ?? mute }

    private init(hex: UInt32) {
        func mix(_ k: Double, _ to: UInt32) -> Color {      // k 份原色，其余是 to
            func ch(_ s: UInt32) -> Double { (Double(hex >> s & 255) * k + Double(to >> s & 255) * (1 - k)) / 255 }
            return Color(.sRGB, red: ch(16), green: ch(8), blue: ch(0))
        }
        self.init(dot: Color(hex: hex), text: mix(0.3, 0x1f1e1c), bg: mix(0.22, 0xffffff), border: mix(0.75, 0xffffff))
    }
    private init(dot: Color, text: Color, bg: Color, border: Color) { (self.dot, self.text, self.bg, self.border) = (dot, text, bg, border) }
    static let mute = Tone(dot: .init(hex: 0xc5c1b6), text: .init(hex: 0x68655e), bg: .init(hex: 0xefede7), border: .init(hex: 0xdcd8cd))
    static let ok = Tone(dot: .init(hex: 0x2a8a56), text: .init(hex: 0x2a7a4d), bg: .init(hex: 0xeaf7ef), border: .init(hex: 0xbfe3cd))
    static let warn = Tone(dot: .init(hex: 0xc98316), text: .init(hex: 0x9a6410), bg: .init(hex: 0xfef7e8), border: .init(hex: 0xf3ddb0))
    static let bad = Tone(dot: .init(hex: 0xd14343), text: .init(hex: 0xb23434), bg: .init(hex: 0xfdf0f0), border: .init(hex: 0xf5c9c9))
}

extension Font {
    /// 跟网页端一样用宋体做标题
    private static let hasSongti = UIFont(name: "STSongti-SC-Bold", size: 12) != nil
    static func serif(_ size: CGFloat, _ style: Font.TextStyle = .title2) -> Font {
        // iPhone 上不一定有宋体；没有就用粗的系统字，别退成细苹方
        hasSongti ? .custom("STSongti-SC-Bold", size: size, relativeTo: style)
            : Font(UIFontMetrics(forTextStyle: style == .largeTitle ? .largeTitle : .title2).scaledFont(for: .systemFont(ofSize: size, weight: .bold)))
    }
}

struct Pill: View {
    let text: String
    let tone: Tone
    init(_ text: String, _ tone: Tone) { self.text = text; self.tone = tone }
    var body: some View {
        Text(text).font(.caption.weight(.semibold)).foregroundStyle(tone.text).lineLimit(1).fixedSize()
            .padding(.horizontal, 7).padding(.vertical, 3)
            .background(tone.bg, in: .rect(cornerRadius: 6))
            .overlay { RoundedRectangle(cornerRadius: 6).strokeBorder(tone.border) }
    }
}

struct StatusPill: View {
    let rec: Recording
    var body: some View {
        Pill(rec.statusLabel, rec.audio == nil ? .mute : rec.status == "done" ? .ok : rec.status == "error" ? .bad : .mute)
    }
}

struct Card: ViewModifier {
    var pad: CGFloat = 16
    func body(content: Content) -> some View {
        content.padding(pad).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.surface, in: .rect(cornerRadius: 18))
            .overlay { RoundedRectangle(cornerRadius: 18).strokeBorder(Color.line) }
    }
}
extension View {
    func card(_ pad: CGFloat = 16) -> some View { modifier(Card(pad: pad)) }
}

/// 胶囊形筛选条，跟网页端的标签一致
struct Chips<T: Hashable>: View {
    let items: [(T, String, Color?)]
    @Binding var selection: T
    var body: some View {
        ScrollView(.horizontal) {
            HStack(spacing: 8) {
                ForEach(items, id: \.0) { value, label, dot in
                    let on = selection == value
                    Button { selection = value } label: {
                        HStack(spacing: 6) {
                            if let dot { Circle().fill(dot).frame(width: 8, height: 8) }
                            Text(label).font(.subheadline.weight(.semibold))
                        }
                        .foregroundStyle(on ? .white : Color.ink)
                        .padding(.horizontal, 13).frame(minHeight: 36)
                        .background(on ? Color.charcoal : Color.surface, in: .capsule)
                        .overlay { Capsule().strokeBorder(on ? .clear : Color.line) }
                        .contentShape(.rect)
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(on ? .isSelected : [])
                }
            }
            .padding(.horizontal, 16)
        }
        .scrollIndicators(.hidden)
    }
}

/// 自动换行的横排
struct Flow: Layout {
    var spacing: CGFloat = 6
    private func rows(_ width: CGFloat, _ subs: Subviews) -> (pts: [CGPoint], size: CGSize) {
        var pts: [CGPoint] = [], x: CGFloat = 0, y: CGFloat = 0, h: CGFloat = 0, maxX: CGFloat = 0
        for s in subs {
            let z = s.sizeThatFits(.unspecified)
            if x > 0, x + z.width > width { x = 0; y += h + spacing; h = 0 }
            pts.append(CGPoint(x: x, y: y))
            x += z.width + spacing
            h = max(h, z.height)
            maxX = max(maxX, x - spacing)
        }
        return (pts, CGSize(width: maxX, height: y + h))
    }
    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        rows(proposal.width ?? .infinity, subviews).size
    }
    func placeSubviews(in b: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        for (s, p) in zip(subviews, rows(b.width, subviews).pts) {
            s.place(at: CGPoint(x: b.minX + p.x, y: b.minY + p.y), proposal: .unspecified)
        }
    }
}

/// 摘要、日记用的简单 Markdown：标题、列表、引用、分隔线、行内加粗和链接
struct MarkdownView: View {
    private enum Block { case h(Int, String), item(Int, String, String), quote(String), rule, p(String) }
    private let blocks: [Block]

    init(_ md: String) {
        blocks = md.split(separator: "\n").compactMap { raw in
            let l = raw.trimmingCharacters(in: .whitespaces)
            let level = raw.prefix { $0 == " " }.count >= 2 ? 1 : 0
            if l.isEmpty { return nil }
            if l.allSatisfy({ $0 == "-" }), l.count >= 3 { return .rule }
            if let m = l.firstMatch(of: /^(#{1,6})\s+(.+)$/) { return .h(m.1.count, String(m.2)) }
            if let m = l.firstMatch(of: /^[-*]\s+(.+)$/) { return .item(level, "•", String(m.1)) }
            if let m = l.firstMatch(of: /^(\d+)\.\s+(.+)$/) { return .item(level, "\(m.1).", String(m.2)) }
            if l.hasPrefix(">") { return .quote(l.dropFirst().trimmingCharacters(in: .whitespaces)) }
            return .p(l)
        }
    }

    private func inline(_ s: String) -> AttributedString {
        (try? AttributedString(markdown: s, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace))) ?? AttributedString(s)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { i, b in
                switch b {
                case .h(let n, let s):
                    Text(inline(s)).font(n <= 2 ? .serif(20) : .headline).foregroundStyle(Color.ink)
                        .padding(.top, i == 0 ? 0 : 8).accessibilityAddTraits(.isHeader)
                case .item(let level, let mark, let s):
                    HStack(alignment: .firstTextBaseline, spacing: 7) {
                        Text(mark).foregroundStyle(Color.inkMute).monospacedDigit()
                        Text(inline(s))
                    }
                    .padding(.leading, CGFloat(level) * 16)
                case .quote(let s):
                    Text(inline(s)).font(.subheadline).foregroundStyle(Color.inkDim)
                case .rule: Divider()
                case .p(let s): Text(inline(s))
                }
            }
        }
        .font(.callout).lineSpacing(4).foregroundStyle(Color.ink)
        .tint(Color(hex: 0x35617d))
        .frame(maxWidth: .infinity, alignment: .leading)
        .textSelection(.enabled)
    }
}

struct EmptyNote: View {
    let text: String
    var body: some View {
        Text(text).font(.subheadline).foregroundStyle(Color.inkMute).multilineTextAlignment(.center)
            .frame(maxWidth: .infinity).padding(.vertical, 36)
    }
}
