"""Ogg Opus -> CAF Opus：只换容器、不重新编码，音质不变，iPhone 能直接播放。"""
import struct, sys
from collections import Counter

def ogg_packets(data):
    pos, cur, out = 0, b"", []
    while True:
        pos = data.find(b"OggS", pos)
        if pos < 0 or pos + 27 > len(data):
            break
        nseg = data[pos + 26]
        lacing = data[pos + 27:pos + 27 + nseg]
        p = pos + 27 + nseg
        for l in lacing:
            cur += data[p:p + l]
            p += l
            if l < 255:
                out.append(cur)
                cur = b""
        pos = p
    return out

def opus_frames48(pkt):
    """一个 Opus 包在 48k 下的采样数（RFC 6716 3.1）"""
    cfg, code = pkt[0] >> 3, pkt[0] & 3
    if cfg < 12: size = (480, 960, 1920, 2880)[cfg & 3]
    elif cfg < 16: size = (480, 960)[cfg & 1]
    else: size = (120, 240, 480, 960)[cfg & 3]
    n = 1 if code == 0 else 2 if code in (1, 2) else pkt[1] & 0x3F
    return size * n

def decodable(p):
    """按 RFC 6716 3.2 查包结构是否合法；不合法的包解码器会直接跳过。"""
    def size(i):
        if i >= len(p): return None, i
        if p[i] < 252: return p[i], i + 1
        return (p[i] + 4 * p[i + 1], i + 2) if i + 1 < len(p) else (None, i)
    code = p[0] & 3
    if code == 0: return True
    if code == 1: return len(p) % 2 == 1
    if code == 2:
        a, i = size(1)
        return a is not None and a <= len(p) - i
    if len(p) < 2 or not 0 < opus_frames48(p) <= 5760: return False
    m, i, end = p[1] & 63, 2, len(p)
    if p[1] & 0x40:
        while True:
            if i >= end: return False
            v = p[i]; i += 1; end -= 254 if v == 255 else v
            if v != 255: break
    if p[1] & 0x80:
        for _ in range(m - 1):
            a, i = size(i)
            if a is None: return False
            end -= a
        return end >= i
    return end >= i and (end - i) % m == 0

def varint(n):
    b = [n & 0x7F]
    n >>= 7
    while n:
        b.append((n & 0x7F) | 0x80)
        n >>= 7
    return bytes(reversed(b))

def convert(src, dst):
    pk = ogg_packets(open(src, "rb").read())
    assert pk[0].startswith(b"OpusHead"), src
    ch = pk[0][9]
    preskip = struct.unpack("<H", pk[0][10:12])[0]
    return write_caf([p for p in pk[2:] if p], dst, preskip, ch)

def write_caf(audio, dst, preskip=312, ch=1):
    # 蓝牙传坏的帧首字节对不上。网页端解码时，结构非法的直接跳过，凑巧合法的会解出一小段杂音。
    # 这里照同样的时长补静音，时间轴才跟逐字稿对得上，又不会听到杂音。
    toc = Counter(p[0] for p in audio).most_common(1)[0][0]
    fpp = opus_frames48(bytes([toc, 0]))
    packets, audio, debt, bad = audio, [], 0, 0
    for p in packets:
        if p[0] == toc:
            audio.append(p)
            continue
        bad += 1
        debt += opus_frames48(p) if decodable(p) else 0
        audio += [bytes([toc])] * (debt // fpp)
        debt %= fpp
    body = b"".join(audio)
    table = b"".join(varint(len(p)) for p in audio)
    total = fpp * len(audio)
    chunk = lambda t, b: t + struct.pack(">q", len(b)) + b
    with open(dst, "wb") as f:
        f.write(b"caff" + struct.pack(">HH", 1, 0))
        f.write(chunk(b"desc", struct.pack(">d4sIIIII", 48000.0, b"opus", 0, 0, fpp, ch, 0)))
        f.write(chunk(b"pakt", struct.pack(">qqii", len(audio), total - preskip, preskip, 0) + table))
        f.write(chunk(b"data", struct.pack(">I", 0) + body))
    return total / 48000, bad, len(audio)

if __name__ == "__main__":
    print(convert(sys.argv[1], sys.argv[2]))
