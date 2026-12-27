"""准备手环测试素材：现编几段声音，用 Python 端转成标准答案，给 Swift 端比对。输出目录由参数给。"""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "..", "server", "tests"))
out = os.path.abspath(sys.argv[1])
os.environ["MEMOLOOP_HOME"] = out + "/home"
from fake_audio import frames, live, offline  # noqa: E402  它会把 server/ 放进路径
from band_service import analyze_wav_timeline  # noqa: E402
from offline_download import write_ogg_and_wav  # noqa: E402
from ogg2caf import write_caf  # noqa: E402

fr = frames(1400)          # 长段和短段都从里面切；长短照真实的比例，太长或太短会碰上测试里的计时
ref = []
for name, a, n, kind in (("offline_a", 1, 3, offline), ("offline_b", 100, 330, offline), ("offline_c", 200, 750, offline), ("offline_d", 300, 800, offline),
                         ("offline_e", 400, 850, offline), ("offline_f", 0, 1398, offline), ("live_1", 500, 120, live)):
    part = fr[a * 50:(a + n) * 50]
    base = os.path.join(out, name)
    with open(base + ".bin", "wb") as f:
        f.write(kind(part, 1767225600 + a))
    dur = write_caf(part, base + ".caf")[0]
    with open(base + ".caf", "rb") as f:
        h = hashlib.sha256(f.read()).hexdigest()
    write_ogg_and_wav(part, base)
    ref.append(dict(base=name, sha=h, dur=dur, levels=analyze_wav_timeline(base + ".wav")["levels"]))

cfg = json.dumps({"bat": 97, "charging": 0, "long_record": 1, "wear_tone": 1, "pad": "x" * 700}, separators=(",", ":")).encode()


def gm(ev, svc, cmd, payload):
    """总长超过 512 就分片，每片都写总长"""
    total, res = len(payload) + 9, b""
    while True:
        part, payload = payload[:503], payload[503:]
        f = b"\xfa" + total.to_bytes(3, "big") + bytes([ev, svc, cmd]) + part
        res += f + (sum(f) & 0xFFFF).to_bytes(2, "big")
        if not payload:
            return res


cap = b"".join(gm(i & 255, 1, 1, b"\6\0\0\1\0") + gm(i & 255, 1, 6, b"\5\0" + len(cfg).to_bytes(2, "big") + cfg) for i in range(40))
with open(out + "/ref.json", "w") as f:
    json.dump(dict(dir=out, ref=ref, caps=[[cap.hex()]]), f)
print(len(ref), "段素材")
