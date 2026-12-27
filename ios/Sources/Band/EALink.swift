import CoreBluetooth
@preconcurrency import ExternalAccessory
import Foundation
import UIKit

/// iPhone 上跟手环的真实连接：苹果配件通道（iAP2）。经典蓝牙串口 iOS 不给普通 App 用，只能走这条。
@MainActor
final class EALink: NSObject, BandLink, StreamDelegate {
    var onBytes: ((BandChannel, [UInt8]) -> Void)?
    var onClose: ((String) -> Void)?

    /// 实测（固件 1.0.1.264）：手环声明的是 jd.iap2.protocol00~03，
    /// 02 走命令、03 走离线下载、01 走实时语音。ql 那组留着防固件换名。
    private static let names: [[BandChannel: String]] = [
        [.cmd: "jd.iap2.protocol02", .offline: "jd.iap2.protocol03", .live: "jd.iap2.protocol01"],
        [.cmd: "ql.iap2.protocol01", .offline: "ql.iap2.protocol03", .live: "ql.iap2.protocol02"],
    ]

    private final class Pipe {
        let session: EASession
        var out: [UInt8] = []
        init(_ s: EASession) { session = s }
    }
    private var pipes: [BandChannel: Pipe] = [:]
    private var observer: NSObjectProtocol?
    private var dead = false
    private var held = false

    static func find() -> EAAccessory? {
        let known = Set(names.flatMap(\.values))
        return EAAccessoryManager.shared().connectedAccessories.first { !known.isDisjoint(with: $0.protocolStrings) }
    }

    static func open(_ log: @escaping (String) -> Void) async throws -> BandLink {
        EAAccessoryManager.shared().registerForLocalNotifications()
        var acc = find()
        if acc == nil {
            for a in EAAccessoryManager.shared().connectedAccessories { log("系统里连着的配件：\(a.name) \(a.protocolStrings)") }
            log("手环没连着，试着用低功耗蓝牙唤醒")
            let woke = await Waker().wake(log)
            for _ in 0..<(woke ? 40 : 10) where acc == nil {
                try? await Task.sleep(for: .milliseconds(200))
                acc = find()
            }
        }
        guard let acc else {
            throw BandError(message: "手机没连上手环。确认手环在身边、没放在充电盒里，再到系统设置 › 蓝牙里点一下手环，或者直接从列表里选。", pickable: true)
        }
        log("找到 \(acc.name)，型号 \(acc.modelNumber)，固件 \(acc.firmwareRevision)")
        log("通道 \(acc.protocolStrings.joined(separator: " "))")
        return try await EALink(acc, log)
    }

    static func pick() async {
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            EAAccessoryManager.shared().showBluetoothAccessoryPicker(withNameFilter: nil) { _ in c.resume() }
        }
    }

    private init(_ acc: EAAccessory, _ log: (String) -> Void) async throws {
        super.init()
        guard let map = Self.names.first(where: { acc.protocolStrings.contains($0[.cmd]!) }) else {
            throw BandError(message: "这个配件没有命令通道，可能是固件更新改了名字。把连接日志发给我。")
        }
        // 顺序跟官方 App 一致：命令、下载、实时
        for ch in [BandChannel.cmd, .offline, .live] {
            var made = EASession(accessory: acc, forProtocol: map[ch]!)
            for _ in 0..<4 where made == nil {   // 刚放开又连，系统可能还没收拾完上一次
                try? await Task.sleep(for: .milliseconds(400))
                made = EASession(accessory: acc, forProtocol: map[ch]!)
            }
            guard let s = made, let i = s.inputStream, let o = s.outputStream else {
                if ch == .live { log("实时语音通道没打开"); continue }
                shut()
                throw BandError(message: "手环的通道被占着。先彻底关掉官方 MemoMind App（从后台划掉），再试一次。")
            }
            pipes[ch] = Pipe(s)
            for st in [i, o] as [Stream] {
                st.delegate = self
                st.schedule(in: .main, forMode: .common)
                st.open()
            }
            for _ in 0..<50 where i.streamStatus.rawValue < 2 || o.streamStatus.rawValue < 2 { try? await Task.sleep(for: .milliseconds(100)) }
            log("\(map[ch]!) \(i.streamStatus.rawValue >= 2 && i.streamStatus != .error ? "已打开" : "没打开")")
        }
        let mine = acc.connectionID
        observer = NotificationCenter.default.addObserver(forName: .EAAccessoryDidDisconnect, object: nil, queue: .main) { [weak self] n in
            let id = (n.userInfo?[EAAccessoryKey] as? EAAccessory)?.connectionID
            MainActor.assumeIsolated { if id == mine { self?.die("手环蓝牙断开了") } }
        }
    }

    func send(_ ch: BandChannel, _ bytes: [UInt8]) {
        guard let p = pipes[ch] else { return }
        p.out += bytes
        drain(p)
    }

    private func drain(_ p: Pipe) {
        guard let o = p.session.outputStream else { return }
        while !p.out.isEmpty, o.hasSpaceAvailable {
            let n = o.write(p.out, maxLength: p.out.count)
            guard n > 0 else { return }
            p.out.removeFirst(n)
        }
    }

    nonisolated func stream(_ s: Stream, handle e: Stream.Event) {
        MainActor.assumeIsolated {
            guard let (ch, p) = pipes.first(where: { $0.value.session.inputStream === s || $0.value.session.outputStream === s }) else { return }
            switch e {
            case .hasBytesAvailable:
                if let i = s as? InputStream { read(ch, i) }
            case .hasSpaceAvailable: drain(p)
            case .endEncountered, .errorOccurred: die("\(ch.rawValue) 通道断了\(s.streamError.map { "：\($0.localizedDescription)" } ?? "")")
            default: break
            }
        }
    }

    private func read(_ ch: BandChannel, _ i: InputStream) {
        var buf = [UInt8](repeating: 0, count: 8192)
        // 收着收着可能就决定关掉或先不收了，每次都要看一眼
        while pipes[ch] != nil, !(held && ch == .offline), i.hasBytesAvailable {
            let n = i.read(&buf, maxLength: buf.count)
            guard n > 0 else { break }
            onBytes?(ch, Array(buf[..<n]))
        }
    }

    func hold(_ on: Bool) {
        guard held != on else { return }
        held = on
        if !on, let i = pipes[.offline]?.session.inputStream { read(.offline, i) }   // 攒着的不会再有通知，自己去取
    }

    /// 系统会告诉手环这个通道关了；会话对象放掉才算真关
    func shut(_ ch: BandChannel) {
        autoreleasepool { if let p = pipes.removeValue(forKey: ch) { Self.close(p) } }
    }

    private static func close(_ p: Pipe) {
        for st in [p.session.inputStream, p.session.outputStream] as [Stream?] {
            st?.delegate = nil
            st?.close()
            st?.remove(from: .main, forMode: .common)
        }
    }

    private func die(_ why: String) {
        guard !dead else { return }
        shut()
        onClose?(why)
    }

    private func shut() {
        dead = true
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil
        pipes.values.forEach(Self.close)
        pipes = [:]
    }

    func close() { shut() }
}

/// 手环闲久了不响应经典蓝牙，但还在发低功耗广播；连一下、读一次名字就能叫醒（Mac 端实测有效）。
@MainActor
private final class Waker: NSObject, CBCentralManagerDelegate, CBPeripheralDelegate {
    private var central: CBCentralManager!
    private var band: CBPeripheral?
    private var woke = false
    private var denied = false
    private let svc = CBUUID(string: "9200"), chr = CBUUID(string: "9201")
    /// 上次连过的手环。App 在后台时系统不让随便扫描，只能直接找认识的
    private static var known: UUID? {
        get { UserDefaults.standard.string(forKey: "bandBLE").flatMap(UUID.init) }
        set { UserDefaults.standard.set(newValue?.uuidString, forKey: "bandBLE") }
    }
    /// 这个型号的手环广播里，厂商数据都以「0P01」开头，后面才是各自的地址和序列号
    private static let mark = Data("0P01".utf8)

    func wake(_ log: (String) -> Void) async -> Bool {
        central = CBCentralManager(delegate: self, queue: .main)
        for _ in 0..<80 where !woke && !denied { try? await Task.sleep(for: .milliseconds(100)) }
        let found = band != nil
        if central.state == .poweredOn { central.stopScan() }
        if let band { central.cancelPeripheralConnection(band) }
        log(denied ? "蓝牙没开，或者没给 App 蓝牙权限" : woke ? "已唤醒手环" : found ? "认得手环，但这会儿连不上" : "没扫到手环广播")
        return woke
    }

    nonisolated func centralManagerDidUpdateState(_ c: CBCentralManager) {
        MainActor.assumeIsolated {
            switch c.state {
            case .poweredOn:
                if let id = Self.known, let p = c.retrievePeripherals(withIdentifiers: [id]).first { join(c, p) }
                // 广播里不一定带服务号，扫全部再认；后台只准按服务号扫
                c.scanForPeripherals(withServices: UIApplication.shared.applicationState == .background ? [svc] : nil)
            case .poweredOff, .unauthorized, .unsupported: denied = true
            default: break
            }
        }
    }
    nonisolated func centralManager(_ c: CBCentralManager, didDiscover p: CBPeripheral, advertisementData: [String: Any], rssi: NSNumber) {
        MainActor.assumeIsolated {
            let mark = advertisementData[CBAdvertisementDataManufacturerDataKey] as? Data ?? Data()
            let ids = advertisementData[CBAdvertisementDataServiceUUIDsKey] as? [CBUUID] ?? []
            guard !woke, band?.identifier != p.identifier, ids.contains(svc) || mark.starts(with: Self.mark) else { return }
            c.stopScan()
            if let old = band { c.cancelPeripheralConnection(old) }
            join(c, p)
        }
    }
    private func join(_ c: CBCentralManager, _ p: CBPeripheral) {
        band = p
        p.delegate = self
        c.connect(p)
    }
    nonisolated func centralManager(_ c: CBCentralManager, didConnect p: CBPeripheral) {
        MainActor.assumeIsolated {
            Self.known = p.identifier
            p.discoverServices([svc])
        }
    }
    nonisolated func peripheral(_ p: CBPeripheral, didDiscoverServices error: Error?) {
        MainActor.assumeIsolated {
            // 建连本身就能叫醒，读不到名字也算成功
            guard let s = p.services?.first else { woke = true; return }
            p.discoverCharacteristics([chr], for: s)
        }
    }
    nonisolated func peripheral(_ p: CBPeripheral, didDiscoverCharacteristicsFor s: CBService, error: Error?) {
        MainActor.assumeIsolated {
            guard let c = s.characteristics?.first else { woke = true; return }
            p.readValue(for: c)
        }
    }
    nonisolated func peripheral(_ p: CBPeripheral, didUpdateValueFor c: CBCharacteristic, error: Error?) {
        MainActor.assumeIsolated { woke = true }
    }
}
