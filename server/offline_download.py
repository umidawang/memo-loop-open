#!/usr/bin/env python3
"""XGIMI Memo Loop 手环的线上格式：命令帧、离线录音包、Ogg 封装。协议说明见 docs/PROTOCOL.md。

单独运行：
  python3 offline_download.py --decode <录音.bin>    把原始数据转成 .ogg / .wav
  python3 offline_download.py --selftest            解析器自检
"""
import argparse
import os
import struct
import subprocess
from typing import List, Optional, Tuple

REC_CH = 4      # 0x2024 wq_record_v2 通道（iAP2 protocol01，需协商 52 12 01 激活会话）
CMD_CH = 5      # 0x7033 GM 命令通道
OFFLINE_CH = 7  # 0x2026 wq_offline_record 离线录音通道


# ---------- GM 协议帧构造与解析 ----------

def gm_frame(event_id: int, service: int, command: int, tlvs: bytes = b"") -> bytes:
    body = bytes([event_id & 0xFF, service & 0xFF, command & 0xFF]) + tlvs
    total_len = len(body) + 6
    prefix = bytes([0xFA]) + total_len.to_bytes(3, "big") + body
    cksum = sum(prefix) & 0xFFFF
    return prefix + cksum.to_bytes(2, "big")


def tlv_int8(val: int) -> bytes:
    return bytes([0x08, 0x00, 0x00, 0x01, val & 0xFF])


def parse_gm_frames(buf: bytes) -> List[dict]:
    """从字节流中解析所有完整 GM 帧。"""
    frames = []
    i = 0
    while i + 9 <= len(buf):
        if buf[i] != 0xFA:
            i += 1
            continue
        length = int.from_bytes(buf[i + 1:i + 4], "big")
        if length < 9 or i + length > len(buf):
            break
        raw = buf[i:i + length]
        ev, svc, cmd = raw[4], raw[5], raw[6]
        tlv_bytes = raw[7:-2]
        tlvs = []
        j = 0
        while j + 4 <= len(tlv_bytes):
            t_type = tlv_bytes[j]
            t_len = int.from_bytes(tlv_bytes[j + 1:j + 4], "big")
            if j + 4 + t_len > len(tlv_bytes):
                break
            t_val = tlv_bytes[j + 4:j + 4 + t_len]
            tlvs.append((t_type, t_val))
            j += 4 + t_len
        frames.append({
            "event": ev,
            "service": svc,
            "command": cmd,
            "tlvs": tlvs,
            "raw": raw,
        })
        i += length
    return frames


def decode_recording_info(tlvs: List[Tuple[int, bytes]]) -> Optional[dict]:
    """解析 0x0E / 0x30 的 OfflineRecordingInfo (5~6 个整数 TLV)。"""
    if len(tlvs) < 5:
        return None
    vals = [int.from_bytes(v, "big") for _, v in tlvs[:6]]
    type_names = {1: "phone (通话录音)", 2: "vad (长录音/语音备忘)", 3: "all"}
    info = {
        "type": vals[0],
        "type_name": type_names.get(vals[0], f"unknown({vals[0]})"),
        "start_ts": vals[1],
        "end_ts": vals[2],
        "duration_sec": max(0, vals[2] - vals[1]),
        "file_size": vals[3],
        "offset": vals[4],
    }
    if len(vals) >= 6:
        info["flag"] = vals[5]
    return info


# ---------- wq_offline_record (0x52 0x32) 解析 ----------

def parse_wq_offline_record(buf: bytes) -> Tuple[List[bytes], List[int], int]:
    """解析 0x52 0x32 离线录音包。

    返回: (opus_frames, offsets, skipped_bytes)
    """
    opus_frames: List[bytes] = []
    offsets: List[int] = []
    skipped = 0
    i = 0
    n = len(buf)

    while i < n:
        # 寻找包头 0x52 0x32 (需要至少 14 字节: 12 字节头 + 至少 2 字节帧长)
        if buf[i] != 0x52 or (i + 1 < n and buf[i + 1] != 0x32):
            i += 1
            skipped += 1
            continue
        if i + 14 > n:
            break

        body_len = int.from_bytes(buf[i + 2:i + 4], "big")
        frame_cnt = buf[i + 6]
        next_offset = int.from_bytes(buf[i + 7:i + 11], "big")

        # 校验包头 (42 <= body_len <= 4096, frame_cnt > 0,
        # 且 frame_cnt * 42 <= body_len <= frame_cnt * 51)
        if not (42 <= body_len <= 4096) or frame_cnt <= 0:
            i += 1
            skipped += 1
            continue
        if not (frame_cnt * 42 <= body_len <= frame_cnt * 51):
            i += 1
            skipped += 1
            continue

        pkt_end = i + 12 + body_len
        if pkt_end > n:
            # 半包尚未收完
            break

        body = buf[i + 12:pkt_end]
        pos = 0
        valid = True
        pkt_frames: List[bytes] = []
        expected_flen: Optional[int] = None

        for _ in range(frame_cnt):
            if pos + 2 > len(body):
                valid = False
                break
            flen_le = int.from_bytes(body[pos:pos + 2], "little")
            flen_be = int.from_bytes(body[pos:pos + 2], "big")
            flen = flen_le if flen_le in (40, 49) else flen_be
            if flen not in (40, 49):
                valid = False
                break
            if expected_flen is None:
                expected_flen = flen
            elif flen != expected_flen:
                valid = False
                break
            if pos + 2 + flen > len(body):
                valid = False
                break
            meta_skip = 9 if flen == 49 else 0
            opus_start = pos + 2 + meta_skip
            pkt_frames.append(body[opus_start:opus_start + 40])
            pos += 2 + flen

        if not valid or pos != len(body):
            i += 1
            skipped += 1
            continue

        opus_frames.extend(pkt_frames)
        offsets.append(next_offset)
        i = pkt_end

    return opus_frames, offsets, skipped


# ---------- Ogg Opus 封装与 WAV 转换 ----------

def _crc_table() -> List[int]:
    table = []
    for n in range(256):
        c = n << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) if (c & 0x80000000) else (c << 1)
        table.append(c & 0xFFFFFFFF)
    return table


CRC = _crc_table()


def ogg_crc(data: bytes) -> int:
    c = 0
    for b in data:
        c = ((c << 8) ^ CRC[((c >> 24) ^ b) & 0xFF]) & 0xFFFFFFFF
    return c


def ogg_page(payload: bytes, granule: int, serial: int, seq: int, flags: int) -> bytes:
    segs = [255] * (len(payload) // 255) + [len(payload) % 255]
    hdr = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, serial, seq, 0, len(segs)) + bytes(segs)
    page = bytearray(hdr + payload)
    page[22:26] = struct.pack("<I", ogg_crc(bytes(page)))
    return bytes(page)


def opus_samples_48k(pkt: bytes) -> int:
    toc = pkt[0]
    cfg = toc >> 3
    if cfg < 12:
        ms = [10, 20, 40, 60][cfg % 4]
    elif cfg < 16:
        ms = [10, 20][cfg % 2]
    else:
        ms = [2.5, 5, 10, 20][cfg % 4]
    code = toc & 3
    frames = 1 if code == 0 else 2 if code in (1, 2) else (pkt[1] & 0x3F if len(pkt) > 1 else 1)
    return int(48 * ms * frames)


def write_ogg_and_wav(packets: List[bytes], base_path: str, input_rate: int = 16000) -> Tuple[str, Optional[str], float]:
    ogg_path = base_path + ".ogg"
    wav_path = base_path + ".wav"
    serial, seq, granule, pre_skip = 0x4D454D4F, 0, 0, 312
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, pre_skip, input_rate, 0, 0)
    vendor = b"offline_download.py"
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    with open(ogg_path, "wb") as f:
        f.write(ogg_page(head, 0, serial, seq, 0x02))
        seq += 1
        f.write(ogg_page(tags, 0, serial, seq, 0x00))
        seq += 1
        for n, pkt in enumerate(packets):
            granule += opus_samples_48k(pkt)
            last = n == len(packets) - 1
            f.write(ogg_page(pkt, granule, serial, seq, 0x04 if last else 0x00))
            seq += 1
    duration = max(0.0, (granule - pre_skip) / 48000.0)

    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", ogg_path, "-ar", str(input_rate), wav_path],
        capture_output=True,
        text=True,
    )
    if r.returncode == 0 and os.path.exists(wav_path):
        return ogg_path, wav_path, duration
    return ogg_path, None, duration


# ---------- 离线文件解码与自检 ----------

def decode_bin_file(bin_path: str) -> None:
    raw = open(bin_path, "rb").read()
    frames, offsets, skipped = parse_wq_offline_record(raw)
    print(f"读取 {bin_path}: {len(raw)} 字节")
    print(f"解析出 0x52 0x32 离线包: {len(offsets)} 个包, {len(frames)} 个 Opus 帧, 跳过 {skipped} 字节")
    if not frames:
        from band_service import parse_wq_live_record
        frames = parse_wq_live_record(raw)[0]
        print(f"没有离线包，按实时格式解析出 {len(frames)} 帧")

    if not frames:
        raise SystemExit("未能从二进制文件中提取出任何 Opus 音频帧。")

    base = os.path.splitext(bin_path)[0]
    ogg_path, wav_path, dur = write_ogg_and_wav(frames, base)
    print(f"已输出 Ogg Opus: {ogg_path} ({dur:.1f} 秒)")
    if wav_path:
        print(f"已输出 WAV 音频: {wav_path}")


def run_selftest() -> None:
    """用合成的 0x52 0x32 离线录音包验证解析器与 Ogg 封装。"""
    # 构造 2 个 0x52 0x32 包，第 1 个包用 40 字节帧，第 2 个包用 49 字节帧
    dummy_opus = bytes([0xB8]) + bytes(range(1, 40))  # 40 字节 Opus 帧 (TOC=0xB8: 16kHz SILK WB 20ms)
    # 包 1: 3 帧 x (2 + 40) = 126 字节 body
    body1 = b"".join(struct.pack(">H", 40) + dummy_opus for _ in range(3))
    hdr1 = struct.pack(">BBHHBIb", 0x52, 0x32, len(body1), 0x0001, 3, 126, -1)
    # 包 2: 2 帧 x (2 + 9 + 40) = 102 字节 body
    body2 = b"".join(struct.pack(">H", 49) + (b"\x00" * 9) + dummy_opus for _ in range(2))
    hdr2 = struct.pack(">BBHHBIb", 0x52, 0x32, len(body2), 0x0002, 2, 228, -1)

    stream = hdr1 + body1 + hdr2 + body2
    frames, offsets, skipped = parse_wq_offline_record(stream)
    assert len(frames) == 5, f"expected 5 frames, got {len(frames)}"
    assert offsets == [126, 228], f"unexpected offsets: {offsets}"
    assert skipped == 0, f"unexpected skipped: {skipped}"
    assert all(f == dummy_opus for f in frames)

    # 校验 0x0E / 0x31 起始下载帧校验和
    start_cmd = gm_frame(2, 0x0E, 0x31, tlv_int8(1) + tlv_int8(1))
    assert start_cmd.hex(" ").upper() == "FA 00 00 13 02 0E 31 08 00 00 01 01 08 00 00 01 01 01 62"
    pause_cmd = gm_frame(2, 0x0E, 0x31, tlv_int8(0))
    assert pause_cmd.hex(" ").upper() == "FA 00 00 0E 02 0E 31 08 00 00 01 00 01 52"
    print("自检通过：0x0E/0x30..0x32 命令编码与 wq_offline_record (0x52 0x32) 40/49 字节帧解析正确")


BLE_NAME_CHAR = "00009201-0000-1000-8000-00805f9b34fb"


def main() -> None:
    parser = argparse.ArgumentParser(description="Memo Loop 录音解码")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--decode", metavar="BIN", help="把 .bin 转成 .ogg / .wav")
    g.add_argument("--selftest", action="store_true", help="解析器自检")
    args = parser.parse_args()
    run_selftest() if args.selftest else decode_bin_file(args.decode)


if __name__ == "__main__":
    main()
