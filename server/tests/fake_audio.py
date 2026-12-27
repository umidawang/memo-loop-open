"""合成测试素材：不用真手环、不含任何人的录音。用 ffmpeg 现编一段声音，再按手环的格式包好。"""
import os
import struct
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from ogg2caf import ogg_packets  # noqa: E402

START = 1767225600          # 2026-01-01 00:00 UTC


def frames(seconds: float, tone: int = 220) -> list:
    """16k 单声道、20 毫秒一帧、每帧 40 字节的 Opus，跟手环录的一样。一秒响一秒静。"""
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "a.ogg")
        src = f"aevalsrc='0.3*sin({tone}*2*PI*t)*lt(mod(t,2),1)+0.002*(random(0)-0.5)':s=16000:d={seconds}"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-ac", "1", "-c:a", "libopus", "-b:a", "16k",
                        "-vbr", "off", "-frame_duration", "20", "-application", "lowdelay", "-cutoff", "8000", p], check=True)
        with open(p, "rb") as f:
            out = [x for x in ogg_packets(f.read())[2:] if len(x) == 40 and x[0] == 0xB8]
    assert len(out) >= seconds * 50 - 3, f"这个 ffmpeg 编出来的帧不对：{len(out)}"
    return out


def offline(fr: list, start: int = START, meta: bool = True) -> bytes:
    """离线录音包 52 32。meta 是带 9 字节前缀的 49 字节帧。"""
    out, n = [], 0
    for i in range(0, len(fr), 8):
        part = fr[i:i + 8]
        body = b"".join((struct.pack("<H", 49) + bytes(9) if meta else struct.pack("<H", 40)) + x for x in part)
        out.append(b"\x52\x32" + struct.pack(">HHBIB", len(body), n & 0xFFFF, len(part), start + i // 50, 0xFF) + body)
        n += 1
    return b"".join(out)


def live(fr: list, start: int = START, meta: bool = True, per: int = 5) -> bytes:
    """实时录音包 52 90~94"""
    out = []
    for i in range(0, len(fr), per):
        part = fr[i:i + per]
        cmd = 0x90 if i == 0 else 0x92 if i + per >= len(fr) else 0x91
        out.append(bytes([0x52, cmd, 0, 0, 0, 0, len(part)]) + struct.pack("<I", start + i // 50) + b"\xff"
                   + b"".join((b"\0\0\0\0\x28\0\0\0\0" if meta else b"") + x for x in part))
    return b"".join(out)
