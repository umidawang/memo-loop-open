#!/usr/bin/env python3
"""XGIMI Memo Loop (MP001) 蓝牙控制与离线录音同步服务层。

面向 macOS LaunchAgent 常驻服务设计：
- 经典蓝牙链路仅在执行操作时按需建立，完成后立即释放，避免占用手环导致手机 App 连不上；
- 自动处理休眠 BLE 唤醒（兼容加密/鉴权读取报错）、0xE00002BC/2D6 重试及手机抢连诊断提示；
- 内置 99% 断点保留模式与 100% 完整导出模式。
"""
import asyncio
import json
import math
import os
import struct
import time
import warnings
import wave
from array import array
from typing import Callable, Dict, List, Optional, Tuple

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    try:
        import audioop as _audioop
    except ImportError:
        _audioop = None

from config import HOME_DIR, REC_DIR
from offline_download import (
    BLE_NAME_CHAR,
    CMD_CH,
    OFFLINE_CH,
    REC_CH,
    decode_recording_info,
    gm_frame,
    parse_gm_frames,
    parse_wq_offline_record,
    tlv_int8,
    write_ogg_and_wav,
)

OUT_DIR = REC_DIR
META_FILE = os.path.join(OUT_DIR, ".recordings_meta.json")
WAVEFORM_CACHE_FILE = os.path.join(HOME_DIR, "waveform_cache.json")
WIRE_TO_FLASH_RATIO = 52.33 / 42.0


def _rms_chunk(raw: bytes, sampwidth: int) -> int:
    if _audioop is not None:
        return _audioop.rms(raw, sampwidth)
    if sampwidth != 2 or len(raw) < 2:
        return 0
    samples = array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if not samples:
        return 0
    return int(math.sqrt(sum(s * s for s in samples) / len(samples)))


def analyze_wav_timeline(wav_path: str, bins: int = 72) -> dict:
    """计算 WAV 的分段能量包络与自适应有声/无声时间轴。"""
    with wave.open(wav_path, "rb") as w:
        sr = w.getframerate() or 16000
        nf = w.getnframes()
        sw = w.getsampwidth() or 2
        dur = nf / float(sr)
        if nf <= 0:
            return {"bins": bins, "voiced_pct": 0, "voiced_sec": 0.0, "seg_count": 0, "levels": [0] * bins, "voiced": [0] * bins}

        # 短音频保证至少有 bins 个微窗，长音频固定 ~0.2s 窗口以兼顾短发言检出与速度
        sub_frames = max(max(160, sr // 20), min(int(sr * 0.2), nf // bins)) if nf >= bins * 160 else max(1, nf // bins)
        subs: List[float] = []
        while True:
            raw = w.readframes(sub_frames)
            if not raw:
                break
            rms = _rms_chunk(raw, sw)
            subs.append(20.0 * math.log10(max(1, rms) / 32768.0))

    if not subs:
        return {"bins": bins, "voiced_pct": 0, "voiced_sec": 0.0, "seg_count": 0, "levels": [0] * bins, "voiced": [0] * bins}

    s_sorted = sorted(subs)
    floor = s_sorted[int(len(s_sorted) * 0.15)]
    thresh = max(-52.0, min(-34.0, floor + 9.0))
    sub_dur = dur / float(len(subs))
    voiced_sub_cnt = sum(1 for x in subs if x >= thresh)

    levels: List[int] = []
    voiced_bins: List[int] = []
    n_subs = len(subs)
    for b in range(bins):
        i0 = int(b * n_subs / bins)
        i1 = max(i0 + 1, int((b + 1) * n_subs / bins))
        seg = subs[i0:min(n_subs, i1)]
        peak_db = max(seg) if seg else -70.0
        lvl = int(round((peak_db + 66.0) / 50.0 * 100.0))
        levels.append(max(6, min(100, lvl)))
        voiced_bins.append(1 if peak_db >= thresh else 0)

    seg_count = 0
    prev = 0
    for v in voiced_bins:
        if v and not prev:
            seg_count += 1
        prev = v

    return {
        "bins": bins,
        "voiced_pct": int(round(100.0 * voiced_sub_cnt / n_subs)),
        "voiced_sec": round(voiced_sub_cnt * sub_dur, 1),
        "seg_count": seg_count,
        "levels": levels,
        "voiced": voiced_bins,
    }


def parse_wq_live_record(
    raw: bytes,
    record_size: Optional[int] = None,
) -> Tuple[List[bytes], Optional[int], Optional[int], int, Optional[int], Optional[int]]:
    """增量解析 RFCOMM 通道 4 (wq_record_v2) 推送的 0x52 0x90~0x94 实时 VAD 录音包。

    返回: (opus_frames, first_ts, last_ts, consumed_bytes, negotiated_record_size, last_stream_cmd)
    - 若缓冲区末尾有尚未收齐的半包，consumed_bytes 会停在半包起始位置，方便流式调用方保留尾部续接；
    - 遇到 0x52 0x13 协商回复帧时，返回 negotiated_record_size (40 或 49)；
    - 每包帧长按包内首帧的结构判断，record_size / 协商值只在认不出结构时兜底。
    """
    frames: List[bytes] = []
    first_ts: Optional[int] = None
    last_ts: Optional[int] = None
    negotiated_size: Optional[int] = None
    last_cmd: Optional[int] = None
    cur_size = record_size if record_size in (40, 49) else 40

    i = 0
    n = len(raw)
    while i < n:
        if raw[i] != 0x52:
            i += 1
            continue
        if i + 2 > n:
            break
        cmd = raw[i + 1]
        if cmd in (0x11, 0x13):
            if i + 6 > n:
                break
            if cmd == 0x13:
                negotiated_size = 40 if raw[i + 2] == 1 else 49
                cur_size = negotiated_size
            i += 6
            continue
        if 0x90 <= cmd <= 0x94:
            if i + 12 > n:
                break
            count = raw[i + 6]
            if raw[i + 2:i + 4] != b"\x00\x00" or raw[i + 11] != 0xFF or not (1 <= count <= 8):
                i += 1
                continue
            # 帧长看包本身，不信协商值：手环回复说 40，实测多半推 49（9B 附加信息 + 40B Opus），两种还会混着来。
            # 切错会把剩下的声音数据当信令扫，碰巧出现的 52 13 又会改掉帧长。
            if i + 22 > n:
                break
            if raw[i + 12] == 0xB8:
                pkt_rec_size = 40
            elif raw[i + 16] == 0x28 and raw[i + 21] == 0xB8:
                pkt_rec_size = 49
            else:
                pkt_rec_size = cur_size
            end = i + 12 + count * pkt_rec_size
            if end > n:
                break
            ts = int.from_bytes(raw[i + 7:i + 11], "little")
            if ts > 1700000000:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
            body = raw[i + 12:end]
            for k in range(count):
                rec = body[k * pkt_rec_size:(k + 1) * pkt_rec_size]
                frames.append(rec[9:49] if pkt_rec_size == 49 else rec[:40])
            last_cmd = cmd
            i = end
            continue
        i += 1

    return frames, first_ts, last_ts, i, negotiated_size, last_cmd


def save_live_vad_segment(
    raw_bytes: bytes,
    frames: List[bytes],
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    stream_cmd: int = 0x91,
    log: Callable[[str], None] = print,
) -> Optional[dict]:
    """将 CH4 在线实时 VAD 长录音流落盘为 live_YYYYMMDD_HHMMSS.{bin,ogg,wav} 并写入元数据。"""
    if not frames:
        return None
    ts_str = time.strftime("%Y%m%d_%H%M%S", time.localtime(start_ts)) if (start_ts and start_ts > 1700000000) else time.strftime("%Y%m%d_%H%M%S")
    base_name = f"live_{ts_str}"
    base_path = os.path.join(OUT_DIR, base_name)
    seq = 1
    while os.path.exists(base_path + ".bin") or os.path.exists(base_path + ".wav") or os.path.exists(base_path + ".ogg"):
        base_name = f"live_{ts_str}_{seq}"
        base_path = os.path.join(OUT_DIR, base_name)
        seq += 1

    bin_path = base_path + ".bin"
    with open(bin_path, "wb") as f:
        f.write(raw_bytes)

    ogg_path, wav_path, dur = write_ogg_and_wav(frames, base_path)
    t_start, t_end, _ = extract_bin_timerange(bin_path)
    final_start = int(start_ts or t_start or int(time.time() - dur))
    final_end = int(end_ts or t_end or int(final_start + dur))

    item = {
        "wav_name": os.path.basename(wav_path) if wav_path else os.path.basename(ogg_path),
        "bin_name": os.path.basename(bin_path),
        "ogg_name": os.path.basename(ogg_path),
        "mode": "live_vad",
        "stream_cmd": f"0x{stream_cmd:02X}",
        "retained_in_band": False,
        "incomplete": False,
        "duration_sec": round(dur, 1),
        "wire_bytes": len(raw_bytes),
        "file_size": len(raw_bytes),
        "start_ts": final_start,
        "end_ts": final_end,
        "superseded_names": [],
        "created_at": int(time.time()),
    }
    save_meta_entry(item["wav_name"], item)
    log(f"[在线长录音] 已自动分段保存：{item['wav_name']} ({dur:.1f} 秒, CH4 0x{stream_cmd:02X})")
    return item


def rebuild_wav_from_bin(bin_path: str) -> Optional[str]:
    """当 .wav 已被清理释放空间时，从永久保留的 .bin 原始数据按需重新解码出 .ogg/.wav（兼容离线 0x32 与在线 0x9x）。"""
    if not os.path.isfile(bin_path):
        return None
    base_path = os.path.splitext(bin_path)[0]
    try:
        with open(bin_path, "rb") as f:
            raw = f.read()
        frames, _, _ = parse_wq_offline_record(raw)
        if not frames:
            frames, _, _, _, _, _ = parse_wq_live_record(raw)
        if not frames:
            return None
        _ogg_path, wav_path, _dur = write_ogg_and_wav(frames, base_path)
        return wav_path
    except Exception:
        return None


def load_waveform_cache() -> dict:
    try:
        with open(WAVEFORM_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_waveform_cache(cache: dict) -> None:
    tmp = WAVEFORM_CACHE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, WAVEFORM_CACHE_FILE)
    except Exception:
        pass


def tlv_str(data: bytes) -> bytes:
    return bytes([0x05]) + len(data).to_bytes(3, "big") + data


def make_time_sync(ev: int) -> bytes:
    """构造 01/03 时间同步帧（标准 UTC 秒时间戳）。"""
    now = int(time.time())
    tlvs = (
        bytes([0x04, 0x00, 0x00, 0x04]) + struct.pack(">I", now)
        + tlv_int8(1)
        + tlv_int8(0)
        + tlv_int8(0)
        + bytes([0x07, 0x00, 0x00, 0x02]) + struct.pack(">H", 1200)
        + bytes([0x02, 0x00, 0x00, 0x0B]) + b"ios-V1.0.5\x00"
    )
    return gm_frame(ev, 0x01, 0x03, tlvs)


def load_meta() -> Dict[str, dict]:
    if not os.path.exists(META_FILE):
        return {}
    try:
        with open(META_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_meta_entry(wav_name: str, entry: dict) -> None:
    meta = load_meta()
    meta[wav_name] = entry
    with open(META_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def extract_bin_timerange(bin_path: str) -> Tuple[Optional[int], Optional[int], int]:
    """从 .bin 文件的 0x52 0x32 / 0x52 0x9x 包头里解析首尾时间戳与帧数。"""
    if not os.path.exists(bin_path):
        return None, None, 0
    try:
        raw = open(bin_path, "rb").read()
    except OSError:
        return None, None, 0

    first_ts: Optional[int] = None
    last_ts: Optional[int] = None
    frames = 0
    i = 0
    n = len(raw)
    while i + 12 <= n:
        if raw[i] != 0x52:
            i += 1
            continue
        cmd = raw[i + 1]
        if cmd == 0x32:
            blen = int.from_bytes(raw[i + 2:i + 4], "big")
            cnt = raw[i + 6]
            ts = int.from_bytes(raw[i + 7:i + 11], "big")
            if 42 <= blen <= 4096 and cnt > 0 and i + 12 + blen <= n:
                if first_ts is None and ts > 1700000000:
                    first_ts = ts
                if ts > 1700000000:
                    last_ts = ts
                frames += cnt
                i += 12 + blen
                continue
        elif 0x90 <= cmd <= 0x94:
            cnt = raw[i + 6]
            if raw[i + 2:i + 4] == b"\x00\x00" and raw[i + 11] == 0xFF and 1 <= cnt <= 8:
                ts = int.from_bytes(raw[i + 7:i + 11], "little")
                if first_ts is None and ts > 1700000000:
                    first_ts = ts
                if ts > 1700000000:
                    last_ts = ts
                frames += cnt
                rec_sz = 49 if (i + 17 <= n and raw[i + 16] == 0x28) else 40
                if i + 12 + cnt * rec_sz <= n:
                    i += 12 + cnt * rec_sz
                    continue
        i += 1
    return first_ts, last_ts, frames


def parse_fragmented_json(raw_frames: bytes, target_ev: int, target_svc: int, target_cmd: int) -> Optional[dict]:
    """拼接像 01/06 这样跨多个 520B GM 分片的 JSON 响应。"""
    chunks = []
    i = 0
    n = len(raw_frames)
    while i + 9 <= n:
        if raw_frames[i] != 0xFA:
            i += 1
            continue
        nxt = raw_frames.find(b"\xFA\x00", i + 4)
        seg_end = nxt if nxt >= 0 else n
        seg = raw_frames[i:seg_end]
        if len(seg) >= 11 and seg[4] == target_ev and seg[5] == target_svc and seg[6] == target_cmd:
            body = seg[7:-2]
            if body.startswith(b"\x02\x00"):
                chunks.append(body[4:])
            else:
                chunks.append(body)
        i = seg_end
    if not chunks:
        return None
    joined = b"".join(chunks).decode("utf-8", "replace").rstrip("\x00 ")
    start = joined.find("{")
    end = joined.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(joined[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


BAND_NAMES = ("memo loop", "mp001")


def band_adv(adv, addr: str = "") -> bool:
    """这条 BLE 广播是不是手环。给了地址就认那一只（地址在厂商数据里倒着放），没给就认型号。"""
    data = adv.manufacturer_data or {}
    if addr:
        rev = bytes.fromhex(addr.replace(":", "").replace("-", ""))[::-1]
        if any(rev in v for v in data.values()):
            return True
        if data.get(0x5030):         # 是同型号的手环，但不是这一只
            return False
    return bool(data.get(0x5030)) or any("9200" in u.lower()[:8] for u in (adv.service_uuids or []))


def resolve_addr(addr: str = "") -> str:
    """没填地址就从系统已配对的蓝牙设备里按名字找。"""
    if addr:
        return addr.replace("-", ":").upper()
    from IOBluetooth import IOBluetoothDevice

    for d in IOBluetoothDevice.pairedDevices() or []:
        if any(n in str(d.name() or "").lower() for n in BAND_NAMES):
            return str(d.addressString()).replace("-", ":").upper()
    raise RuntimeError("没找到已配对的手环。先在「系统设置 → 蓝牙」里跟 XGIMI Memo Loop 配对，或在设置页填上手环的蓝牙地址。")


def ble_peek_present(addr: str = "", scan_seconds: float = 3.5) -> bool:
    """极低功耗被动探测：先查系统经典蓝牙是否已连着手环（已连时会停发 BLE 广播），否则被动扫描 BLE 广播。"""
    try:
        from IOBluetooth import IOBluetoothDevice

        addr = resolve_addr(addr)
        bt_dev = IOBluetoothDevice.deviceWithAddressString_(addr.replace(":", "-"))
        if bt_dev is not None and bt_dev.isConnected():
            return True
    except Exception:
        pass

    from bleak import BleakScanner

    def match(_dev, adv) -> bool:
        return band_adv(adv, addr)

    async def run() -> bool:
        dev = await BleakScanner.find_device_by_filter(match, timeout=scan_seconds)
        return dev is not None

    try:
        return bool(asyncio.run(run()))
    except Exception:
        return False


def robust_ble_wake(addr: str, log: Callable[[str], None], scan_seconds: float = 7.0) -> Tuple[bool, str]:
    """健壮 BLE 唤醒：只要建立 BLE GATT 连接即可唤醒经典蓝牙，忽略 0x9201 加密权限报错。

    返回: (woke_ok, reason)
      reason in {"ok", "not_found", "ble_error"}
    """
    from bleak import BleakClient, BleakScanner

    def match(_dev, adv) -> bool:
        return band_adv(adv, addr)

    async def run() -> Tuple[bool, str]:
        log(f"BLE 扫描手环广播（最长 {scan_seconds:.0f} 秒）...")
        dev = await BleakScanner.find_device_by_filter(match, timeout=scan_seconds)
        if dev is None:
            return False, "not_found"
        log(f"扫到手环 BLE 广播 ({dev.address})，正在连接唤醒...")
        for attempt in range(2):
            try:
                async with BleakClient(dev, timeout=12.0) as client:
                    try:
                        await client.read_gatt_char(BLE_NAME_CHAR)
                    except Exception:
                        pass  # 哪怕 Insufficient Encryption/Authentication，建连本身已触发唤醒
                    await asyncio.sleep(0.4)
                return True, "ok"
            except Exception as e:
                log(f"BLE 唤醒第 {attempt + 1} 次尝试遇到异常: {type(e).__name__}: {e}")
                await asyncio.sleep(0.6)
        return False, "ble_error"

    try:
        ok, reason = asyncio.run(run())
    except Exception as e:
        log(f"BLE 唤醒失败: {type(e).__name__}: {e}")
        return False, "ble_error"
    if ok:
        time.sleep(1.0)
    return ok, reason


_SESSION_SINK_CLS = None
_LAST_CLOSE_TS = 0.0


def _get_session_sink_cls():
    """PyObjC 类在同一个进程内只能向 Objective-C 运行时注册一次，否则会报 overriding existing class。"""
    global _SESSION_SINK_CLS
    if _SESSION_SINK_CLS is not None:
        return _SESSION_SINK_CLS

    import objc
    from Foundation import NSObject

    class SessionSink(NSObject):
        def initWithName_(self, name):
            self = objc.super(SessionSink, self).init()
            self.name = name
            self.buf = bytearray()
            self.last_rx = time.time()
            self.closed = False
            self.on_chunk = None
            return self

        def rfcommChannelData_data_length_(self, channel, data, length):
            try:
                chunk = bytes(data.as_buffer(length))
            except AttributeError:
                chunk = bytes(data[:length])
            self.buf += chunk
            self.last_rx = time.time()
            if self.on_chunk is not None:
                self.on_chunk(chunk)

        def rfcommChannelClosed_(self, channel):
            self.closed = True

    _SESSION_SINK_CLS = SessionSink
    return _SESSION_SINK_CLS


def _open_session(addr: str, log: Callable[[str], None]):
    """建立经典蓝牙 + 打开 7/5/4 通道（带 BLE 唤醒与重试），并执行 01/03 + 01/7B 解锁。"""
    from Foundation import NSDate, NSRunLoop
    from IOBluetooth import IOBluetoothDevice

    SessionSink = _get_session_sink_cls()

    def pump(sec: float) -> None:
        end = time.time() + sec
        while time.time() < end:
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.04))

    bt_addr = addr.replace(":", "-")
    dev = IOBluetoothDevice.deviceWithAddressString_(bt_addr)

    # 连续两次蓝牙操作之间留足底层 ACL 断连冷却窗口，避免碰上 0xE00002BC
    since_close = time.time() - _LAST_CLOSE_TS
    if _LAST_CLOSE_TS > 0 and since_close < 2.6:
        pump(2.6 - since_close)

    # 若之前遗留了半挂起状态，先干净断开
    if dev.isConnected():
        log("检测到残留连接，先释放后重建...")
        dev.closeConnection()
        pump(0.8)

    def try_connect(retries: int = 1) -> Tuple[int, dict, dict]:
        last_st = -1
        for i in range(retries):
            st = dev.openConnection()
            if st == 0 or dev.isConnected():
                chans, sinks = {}, {}
                ok = True
                for ch_id, label in [(OFFLINE_CH, "offline"), (CMD_CH, "cmd"), (REC_CH, "rec")]:
                    sink = SessionSink.alloc().initWithName_(label)
                    rc, ch = dev.openRFCOMMChannelSync_withChannelID_delegate_(None, ch_id, sink)
                    if rc != 0 or ch is None:
                        last_st = rc if rc != 0 else -1
                        ok = False
                        break
                    chans[ch_id] = ch
                    sinks[ch_id] = sink
                if ok:
                    return 0, chans, sinks
                for c in chans.values():
                    try:
                        c.closeChannel()
                    except Exception:
                        pass
                dev.closeConnection()
                pump(0.8)
            else:
                last_st = st
            if i + 1 < retries:
                log(f"经典蓝牙连接重试 ({i + 2}/{retries})...")
                time.sleep(0.8)
        return last_st, {}, {}

    st, chans, sinks = try_connect(retries=1)
    if st != 0:
        log(f"经典蓝牙直接呼叫超时/失败 (0x{st & 0xFFFFFFFF:08X})，开始 BLE 唤醒流程...")
        woke, reason = robust_ble_wake(addr, log)
        if woke:
            log("BLE 唤醒成功，重试建立经典蓝牙与 RFCOMM 通道...")
            st, chans, sinks = try_connect(retries=3)
        elif reason == "not_found":
            raise RuntimeError(
                "未扫到手环的 BLE 广播：手环当前可能正连在手机（iPhone）上，或不在蓝牙范围内/已放入充电盒深睡。"
                "请确认已关闭手机蓝牙并按一下手环侧键唤醒后再试。"
            )
    if st != 0:
        paired = bool(dev.isPaired())
        hint = "如果屏幕上弹出 macOS 蓝牙配对提示请点击「连接」。" if not paired else "请确认手机蓝牙已断开且手环在附近。"
        raise RuntimeError(f"打开蓝牙通道失败 (0x{st & 0xFFFFFFFF:08X})。{hint}")

    pump(0.5)
    cmd_ch = chans[CMD_CH]
    rec_ch = chans[REC_CH]

    # 解锁握手：01/01 -> 01/03 -> 01/7B + 52 12 01
    for f in (gm_frame(1, 0x01, 0x01), make_time_sync(2)):
        cmd_ch.writeSync_length_(f, len(f))
        pump(0.35)
    f7b = gm_frame(3, 0x01, 0x7B, tlv_int8(1))
    cmd_ch.writeSync_length_(f7b, len(f7b))
    rec_ch.writeSync_length_(b"\x52\x12\x01", 3)
    pump(0.8)
    log("已连上手环并完成安全绑定解锁")
    return dev, chans, sinks, pump


def _close_session(dev, chans: dict, pump: Optional[Callable[[float], None]] = None) -> None:
    global _LAST_CLOSE_TS
    for c in chans.values():
        try:
            c.setDelegate_(None)
        except Exception:
            pass
        try:
            c.closeChannel()
        except Exception:
            pass
    try:
        dev.closeConnection()
    except Exception:
        pass
    if pump is not None:
        try:
            pump(0.35)
        except Exception:
            pass
    _LAST_CLOSE_TS = time.time()


def _query_status_on_session(cmd_ch, cmd_sink, pump, addr: str, base_ev: int = 10) -> dict:
    """在已打开的蓝牙会话上读取手环电量、固件版本、长录音状态与勿扰时段。"""
    cmd_sink.buf.clear()
    ev_06 = base_ev + 1
    ev_map = [(base_ev, 0x02), (ev_06, 0x06), (base_ev + 2, 0x9C), (base_ev + 3, 0x9E), (base_ev + 4, 0x9A), (base_ev + 5, 0x9F)]
    for ev, c in ev_map:
        f = gm_frame(ev, 0x01, c)
        cmd_ch.writeSync_length_(f, len(f))
        if c == 0x06:
            deadline = time.time() + 1.8
            while time.time() < deadline:
                pump(0.1)
                if parse_fragmented_json(bytes(cmd_sink.buf), ev_06, 0x01, 0x06) is not None:
                    break
        else:
            pump(0.35)

    pump(0.45)

    raw = bytes(cmd_sink.buf)
    if not raw:
        raise RuntimeError("手环蓝牙通道已打开但未返回状态数据（可能刚完成断连/正在与手机切换），请等 3 秒后重试。")
    frames = parse_gm_frames(raw)

    result: dict = {
        "connected_at": int(time.time()),
        "mac": addr,
        "device": {},
        "battery": None,
        "charging": False,
        "long_record": None,
        "recording_active": None,
        "blockers": 0,
        "storage_full": False,
        "start_utc_sec": 0,
        "schedule": {},
    }

    cfg = parse_fragmented_json(raw, ev_06, 0x01, 0x06)
    if cfg:
        result["battery"] = cfg.get("bat")
        result["charging"] = bool(cfg.get("charging"))
        result["long_record"] = bool(cfg.get("long_record"))

    for g in frames:
        svc, c = g["service"], g["command"]
        if svc != 0x01 or not g["tlvs"]:
            continue
        val = g["tlvs"][0][1]
        if c == 0x02:
            try:
                result["device"] = json.loads(val.decode("utf-8", "replace").rstrip("\x00"))
            except Exception:
                pass
        elif c in (0x9C, 0x9D):
            try:
                d = json.loads(val.decode("utf-8", "replace"))
                result["blockers"] = d.get("blockers", 0)
                result["storage_full"] = bool(d.get("storage_full", 0))
            except Exception:
                pass
        elif c == 0x9E:
            try:
                d = json.loads(val.decode("utf-8", "replace"))
                result["start_utc_sec"] = d.get("start_utc_sec", 0)
            except Exception:
                pass
        elif c == 0x9A:
            try:
                result["schedule"] = json.loads(val.decode("utf-8", "replace"))
            except Exception:
                pass
        elif c in (0x3C, 0x9F):
            result["recording_active"] = bool(val[0])
    return result


def query_device_status(addr: str = "", log: Callable[[str], None] = print) -> dict:
    """查询手环电量、固件版本、长录音状态、阻塞原因与夜间免打扰设置。"""
    addr = resolve_addr(addr)
    dev, chans, sinks, pump = _open_session(addr, log)
    try:
        return _query_status_on_session(chans[CMD_CH], sinks[CMD_CH], pump, addr, base_ev=10)
    finally:
        _close_session(dev, chans, pump)


def _apply_settings_on_session(
    cmd_ch,
    cmd_sink,
    pump,
    addr: str,
    long_record: Optional[bool] = None,
    quiet_enabled: Optional[bool] = None,
    quiet_start_sec: int = 79200,
    quiet_end_sec: int = 28800,
    log: Callable[[str], None] = print,
) -> dict:
    ev = 10
    if quiet_enabled is not None:
        payload_obj = {
            "pver": 2,
            "enabled": 1 if quiet_enabled else 0,
            "slots": [{"w": 127, "s": int(quiet_start_sec), "e": int(quiet_end_sec)}] if quiet_enabled else [],
        }
        raw_json = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8") + b"\x00"
        f3b = gm_frame(ev, 0x01, 0x3B, tlv_str(raw_json))
        ev += 1
        cmd_ch.writeSync_length_(f3b, len(f3b))
        pump(0.5)
        log(f"已写入免打扰设置 (01/3B): enabled={1 if quiet_enabled else 0}")

    if long_record is not None:
        f32 = gm_frame(ev, 0x01, 0x32, tlv_int8(1 if long_record else 0))
        ev += 1
        cmd_ch.writeSync_length_(f32, len(f32))
        pump(0.8)
        log(f"已写入长录音开关 (01/32): {1 if long_record else 0}")

    return _query_status_on_session(cmd_ch, cmd_sink, pump, addr, base_ev=20)


def apply_device_settings(
    long_record: Optional[bool] = None,
    quiet_enabled: Optional[bool] = None,
    quiet_start_sec: int = 79200,
    quiet_end_sec: int = 28800,
    addr: str = "",
    log: Callable[[str], None] = print,
) -> dict:
    """修改手环长录音开关 (01/32) 与夜间免打扰暂停时段 (01/3B)，并在同一次连接内回读确认。"""
    addr = resolve_addr(addr)
    dev, chans, sinks, pump = _open_session(addr, log)
    try:
        return _apply_settings_on_session(
            chans[CMD_CH], sinks[CMD_CH], pump, addr,
            long_record=long_record,
            quiet_enabled=quiet_enabled,
            quiet_start_sec=quiet_start_sec,
            quiet_end_sec=quiet_end_sec,
            log=log,
        )
    finally:
        _close_session(dev, chans, pump)


def _sync_offline_on_session(
    cmd_ch,
    cmd_sink,
    off_sink,
    pump,
    mode: str = "retain_99",
    retain_pct: float = 99.0,
    loop_all: bool = False,
    on_progress: Optional[Callable[[dict], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
    log: Callable[[str], None] = print,
) -> List[dict]:
    """在已打开的蓝牙会话上执行离线录音拉取。"""
    exported: List[dict] = []
    ev = 10

    def emit(p: dict) -> None:
        if on_progress is not None:
            on_progress(p)

    try:
        stall_retries = 0
        max_stall_retries = 2 if mode != "retain_99" else 0
        while True:
            cmd_sink.buf.clear()
            off_sink.buf.clear()

            state = {
                "info": None,
                "done_event": False,
                "paused_early": False,
                "stalled": False,
                "wire_bytes": 0,
                "est_flash_bytes": 0,
                "total_flash_bytes": 0,
                "target_flash_bytes": 0,
                "wire_ratio": WIRE_TO_FLASH_RATIO,
            }
            parsed_cmd_len = 0

            def process_cmd() -> None:
                nonlocal parsed_cmd_len
                if len(cmd_sink.buf) <= parsed_cmd_len:
                    return
                chunk = bytes(cmd_sink.buf[parsed_cmd_len:])
                parsed_cmd_len = len(cmd_sink.buf)
                for g in parse_gm_frames(chunk):
                    svc, c = g["service"], g["command"]
                    if (svc, c) == (0x0E, 0x30):
                        info = decode_recording_info(g["tlvs"])
                        if info:
                            state["info"] = info
                            fsize = info.get("file_size", 0)
                            off = info.get("offset", 0)
                            st_ts = info.get("start_ts", 0)
                            en_ts = info.get("end_ts", 0)
                            state["total_flash_bytes"] = fsize
                            if mode == "retain_99" and fsize > 0:
                                # 预留 >=8KB 尾部安全缓冲（对抗固件 BT TX FIFO 预发，短片段按 ~50% 保守截断）
                                reserve = max(8192, int(fsize * max(0.01, (100.0 - retain_pct) / 100.0)))
                                if fsize <= 12288:
                                    state["target_flash_bytes"] = max(1024, int(fsize * 0.50))
                                else:
                                    state["target_flash_bytes"] = max(2048, fsize - reserve)
                            else:
                                state["target_flash_bytes"] = fsize
                            t_label = ""
                            if st_ts and st_ts > 1700000000:
                                t_label = f" | 时段 {time.strftime('%m-%d %H:%M:%S', time.localtime(st_ts))}"
                                if en_ts and en_ts > st_ts:
                                    t_label += f"~{time.strftime('%H:%M:%S', time.localtime(en_ts))}"
                            log(
                                f"发现离线片段：{info['type_name']}{t_label} | 总大小 {fsize:,} B (offset={off:,}, 已收wire={len(off_sink.buf):,}) | "
                                + (
                                    f"断点阈值 {state['target_flash_bytes']:,} B (留尾 {fsize - state['target_flash_bytes']:,} B)"
                                    if mode == "retain_99"
                                    else "100% 完整提取"
                                )
                            )
                    elif (svc, c) == (0x0E, 0x32):
                        st_val = g["tlvs"][0][1][0] if g["tlvs"] else -1
                        if st_val == 0:
                            state["done_event"] = True
                            log("手环通知 0E/32 (0)：当前片段已完成并出队")
                        else:
                            log(f"手环通知 0E/32 (status={st_val}) | 已收wire={len(off_sink.buf):,} B")
                    elif (svc, c) == (0x0E, 0x31):
                        st_val = g["tlvs"][0][1][0] if g["tlvs"] else -1
                        if st_val != 0:
                            log(f"手环回复 0E/31 status={st_val}")
                    elif (svc, c) == (0x01, 0x3E):
                        raw_hex = g["raw"].hex(" ").upper()[:120]
                        log(f"[遥测 01/3E] {raw_hex}")
                    elif svc == 0x0E:
                        log(f"[离线控制 {svc:02X}/{c:02X}] {g['raw'].hex(' ').upper()}")

            def on_off_chunk(chunk: bytes) -> None:
                state["wire_bytes"] = len(off_sink.buf)
                state["est_flash_bytes"] = int(state["wire_bytes"] / state["wire_ratio"])
                target = state["target_flash_bytes"]
                if mode == "retain_99" and target > 0 and state["est_flash_bytes"] >= target and not state["paused_early"]:
                    state["paused_early"] = True
                    pause_f = gm_frame(ev + 1, 0x0E, 0x31, tlv_int8(0))
                    try:
                        cmd_ch.writeSync_length_(pause_f, len(pause_f))
                    except Exception:
                        pass

            cmd_sink.on_chunk = lambda _chunk: process_cmd()
            off_sink.on_chunk = on_off_chunk

            got_any_data = False
            # 优先使用官方 App 同款 type=1（40B 紧凑帧，无线流量减少 22.5%），其次回退 2 / 0
            for idx, ft in enumerate((1, 2, 0)):
                state["done_event"] = False
                state["stalled"] = False
                state["wire_ratio"] = 1.026 if ft == 1 else WIRE_TO_FLASH_RATIO
                dl_f = gm_frame(ev, 0x0E, 0x31, tlv_int8(1) + tlv_int8(ft))
                ev = (ev % 240) + 1
                cmd_ch.writeSync_length_(dl_f, len(dl_f))
                log(f"请求离线队列 (0E/31, type={ft})...")

                t0 = time.time()
                last_hb = time.time()
                last_emit = 0.0
                wait_empty = 4.5 if idx < 2 else 6.0

                while not off_sink.closed:
                    pump(0.1)
                    process_cmd()
                    now_t = time.time()

                    if should_abort is not None and should_abort():
                        if len(off_sink.buf) > 0:
                            pause_f = gm_frame(ev, 0x0E, 0x31, tlv_int8(0))
                            ev = (ev % 240) + 1
                            cmd_ch.writeSync_length_(pause_f, len(pause_f))
                        log("已按要求停止当前传输")
                        break

                    if state["paused_early"]:
                        pump(0.25)
                        log(
                            f"已在 {state['est_flash_bytes']:,} / {state['total_flash_bytes']:,} B 处暂停并断开，"
                            "尽力保留文件在手环中"
                        )
                        break

                    # 离线高速传输期间必须每 5 秒发一次 01/01 心跳保活（实测手环固件约 10 秒收不到心跳会主动中断下载）
                    if now_t - last_hb >= 5.0 and not state["paused_early"]:
                        hb_f = gm_frame(ev, 0x01, 0x01)
                        ev = (ev % 240) + 1
                        cmd_ch.writeSync_length_(hb_f, len(hb_f))
                        last_hb = now_t

                    if now_t - last_emit >= 0.25:
                        last_emit = now_t
                        total = state["total_flash_bytes"]
                        pct = (
                            min(99.9 if mode == "retain_99" else 100.0, state["est_flash_bytes"] * 100.0 / total)
                            if total > 0
                            else 0.0
                        )
                        emit({
                            "wire_bytes": len(off_sink.buf),
                            "est_flash_bytes": state["est_flash_bytes"],
                            "total_flash_bytes": total,
                            "percent": round(pct, 1),
                            "segment_index": len(exported) + 1,
                        })

                    if len(off_sink.buf) > 0:
                        if state["done_event"] and (now_t - off_sink.last_rx) > 1.2:
                            break
                        # 大文件 (>=500KB) 传完 100% 后手环擦除 NOR Flash 发送 0E/32(0) 可能需要 15~25 秒，给予足够等待
                        near_complete = (
                            (state["total_flash_bytes"] > 0 and state["est_flash_bytes"] >= state["total_flash_bytes"] * 0.96)
                            or (state["total_flash_bytes"] == 0 and len(off_sink.buf) >= 500_000)
                        )
                        idle_timeout = 32.0 if near_complete else 12.0
                        if (now_t - off_sink.last_rx) > idle_timeout:
                            if near_complete:
                                log(f"离线数据已收齐 ({len(off_sink.buf):,} B)，等待 0E/32 超时，直接保存完整音频...")
                            else:
                                state["stalled"] = True
                                log("离线通道连续 12 秒无新数据，发送 0E/31(0) 复位手环下载状态机...")
                                try:
                                    pause_f = gm_frame(ev, 0x0E, 0x31, tlv_int8(0))
                                    ev = (ev % 240) + 1
                                    cmd_ch.writeSync_length_(pause_f, len(pause_f))
                                    pump(0.6)
                                except Exception:
                                    pass
                            break
                    else:
                        if (now_t - t0) >= wait_empty:
                            break

                if len(off_sink.buf) > 0 or (should_abort is not None and should_abort()):
                    got_any_data = len(off_sink.buf) > 0
                    break

            if not got_any_data:
                if not exported:
                    log("当前手环离线闪存队列为空，暂无可提取的录音。")
                break

            # 严禁丢弃已接近完整 (>=96% 或 >500KB 且未知总长) 的数据！只有明确半途断流才重试
            near_complete_final = (
                state["done_event"]
                or (state["total_flash_bytes"] > 0 and state["est_flash_bytes"] >= state["total_flash_bytes"] * 0.96)
                or (state["total_flash_bytes"] == 0 and len(off_sink.buf) >= 500_000)
            )
            is_incomplete = (mode != "retain_99" and not near_complete_final and state["stalled"])
            if is_incomplete and stall_retries < max_stall_retries and not (should_abort is not None and should_abort()):
                stall_retries += 1
                pct_done = (
                    round(state["est_flash_bytes"] * 100.0 / state["total_flash_bytes"], 1)
                    if state["total_flash_bytes"] > 0
                    else 0.0
                )
                log(f"⚠️ 传输在 {pct_done}% 处中断（未出队），冷却 2.5 秒后自动第 {stall_retries}/{max_stall_retries} 次重试...")
                pump(2.5)
                continue

            raw_bytes = bytes(off_sink.buf)
            frames, _, skipped = parse_wq_offline_record(raw_bytes)
            if frames:
                ts_str = time.strftime("%Y%m%d_%H%M%S")
                suffix = f"_keep{int(retain_pct)}" if mode == "retain_99" and not state["done_event"] else ("_partial" if is_incomplete else "")
                base_name = f"offline_{ts_str}{suffix}"
                base_path = os.path.join(OUT_DIR, base_name)
                bin_path = base_path + ".bin"

                # 同一 start_ts 唯一身份去重：
                # 无论是否 partial，以手环 start_ts (±5s) 为唯一身份，只保留最完整的一份；
                # 若本地已有更完整版本则跳过；若本次更完整，则记录 superseded_names 交由上层自动移入回收站。
                t_start_probe = (state["info"] or {}).get("start_ts") or 0
                skip_dup = False
                superseded_names: List[str] = []
                if t_start_probe and t_start_probe > 1700000000:
                    old_meta = load_meta()
                    for prev_key, prev_item in old_meta.items():
                        prev_st = int(prev_item.get("start_ts") or 0)
                        if prev_st and abs(prev_st - int(t_start_probe)) <= 5:
                            prev_wb = int(prev_item.get("wire_bytes") or 0)
                            if prev_wb >= len(raw_bytes):
                                skip_dup = True
                                break
                            else:
                                superseded_names.append(prev_key)

                if skip_dup:
                    log(f"⚠️ 同一时段录音已存在更完整版本（{len(raw_bytes):,} B），已跳过重复写入。")
                else:
                    with open(bin_path, "wb") as f:
                        f.write(raw_bytes)

                    ogg_path, wav_path, dur = write_ogg_and_wav(frames, base_path)
                    t_start, t_end, _ = extract_bin_timerange(bin_path)
                    info = state["info"] or {}
                    item = {
                        "wav_name": os.path.basename(wav_path) if wav_path else os.path.basename(ogg_path),
                        "bin_name": os.path.basename(bin_path),
                        "ogg_name": os.path.basename(ogg_path),
                        "mode": "retain_99" if (mode == "retain_99" and not state["done_event"]) else ("partial" if is_incomplete else "full"),
                        "retained_in_band": bool((mode == "retain_99" and not state["done_event"]) or is_incomplete),
                        "incomplete": bool(is_incomplete),
                        "duration_sec": round(dur, 1),
                        "wire_bytes": len(raw_bytes),
                        "file_size": state["total_flash_bytes"],
                        "start_ts": info.get("start_ts") or t_start,
                        "end_ts": info.get("end_ts") or t_end,
                        "superseded_names": superseded_names,
                        "created_at": int(time.time()),
                    }
                    save_meta_entry(item["wav_name"], item)
                    if superseded_names:
                        log(f"♻️ 同一时段已拉取更完整版本（{dur:.1f} 秒），旧残片 {superseded_names} 将自动移入回收站。")
                    exported.append(item)
                    if is_incomplete:
                        pct_done = round(state["est_flash_bytes"] * 100.0 / state["total_flash_bytes"], 1) if state["total_flash_bytes"] > 0 else 0.0
                        log(f"⚠️ 片段传输中断（仅收到 {pct_done}%，{dur:.1f} 秒，仍在手环队列中未清除），请检查手环状态或稍后重试。")
                    else:
                        stall_retries = 0
                        log(f"成功导出：{item['wav_name']} ({dur:.1f} 秒)")
            else:
                log(f"收到 {len(raw_bytes)} 字节但未能解析出有效 Opus 帧")

            if mode == "retain_99" or not loop_all or (should_abort is not None and should_abort()):
                break
            if not near_complete_final:
                break
            # 段间冷却 1.8 秒，留足手环固件清理上一轮闪存与 RFCOMM TX 缓冲的时间，防止第 2 段撞卡
            log("段间冷却 1.8 秒，准备拉取下一段...")
            pump(1.8)
    finally:
        cmd_sink.on_chunk = None
        off_sink.on_chunk = None

    return exported


def sync_offline_audio(
    mode: str = "retain_99",
    retain_pct: float = 99.0,
    loop_all: bool = False,
    addr: str = "",
    on_progress: Optional[Callable[[dict], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
    log: Callable[[str], None] = print,
) -> List[dict]:
    """同步离线录音到本地（单次短连接版本）。"""
    addr = resolve_addr(addr)
    dev, chans, sinks, pump = _open_session(addr, log)
    try:
        return _sync_offline_on_session(
            chans[CMD_CH], sinks[CMD_CH], sinks[OFFLINE_CH], pump,
            mode=mode,
            retain_pct=retain_pct,
            loop_all=loop_all,
            on_progress=on_progress,
            should_abort=should_abort,
            log=log,
        )
    finally:
        _close_session(dev, chans, pump)
