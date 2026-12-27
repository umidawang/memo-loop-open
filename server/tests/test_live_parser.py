"""实时录音包解析测试，素材是现编的。"""
import random
import unittest

import temp_home  # noqa: F401
from fake_audio import frames, live
from band_service import parse_wq_live_record  # noqa: E402  fake_audio 已把 server/ 放进路径

REPLY_40 = bytes.fromhex("52 13 01 31 28 00")  # 手环真实回复：说自己用 40，其实多半还是推 49
PKT_40, PKT_49 = 12 + 8 * 40, 12 + 8 * 49
FR = frames(32)


def pack(fr, meta):
    return live(fr, meta=meta, per=8)


A, B, C = FR[:63 * 8], FR[63 * 8:64 * 8], FR[64 * 8:180 * 8]
MIXED = pack(A, True) + REPLY_40 + pack(B, True) + pack(C, False)      # 49 → 协商回复 → 49 → 40
_bad = list(FR[:160 * 8])
_bad[65 * 8 + 3] = _bad[65 * 8 + 3][:10] + b"\x52\x13\x01\x31\x28\x00" + _bad[65 * 8 + 3][16:]   # 声音里碰巧有 52 13
BROKEN = pack(_bad, True)


def cut(raw, size):
    """已知整段都是同一种帧长时，按固定位置直接切，不经过被测函数。"""
    step, skip = 12 + 8 * size, size - 40
    assert len(raw) % step == 0
    return [raw[p + 12 + k * size + skip:p + 12 + (k + 1) * size] for p in range(0, len(raw), step) for k in range(8)]


def stream(chunks, state=None):
    """照 bt_session._poll_live_rec 的方式喂数据：留半包，收到协商回复后一直带着协商值。"""
    state = {} if state is None else state
    buf, frames = bytearray(), []
    for chunk in chunks:
        buf += chunk
        got, _, _, consumed, size, _ = parse_wq_live_record(bytes(buf), record_size=state.get("size"))
        state["size"] = size or state.get("size")
        frames += got
        del buf[:consumed]
    return frames, bytes(buf)


class LiveParserTest(unittest.TestCase):
    def assertOpus(self, frames):
        self.assertTrue(frames)
        self.assertTrue(all(len(f) == 40 and f[0] == 0xB8 for f in frames))

    def test_49_stream_after_reply_says_40(self):
        raw = BROKEN[:70 * PKT_49]
        frames, _, _, consumed, size, cmd = parse_wq_live_record(REPLY_40 + raw)
        self.assertEqual(frames, cut(raw, 49))
        self.assertOpus(frames)
        self.assertEqual((consumed, size, cmd), (6 + len(raw), 40, 0x91))

    def test_49_stream_when_session_already_holds_40(self):
        raw = BROKEN
        frames, _, _, consumed, size, _ = parse_wq_live_record(raw, record_size=40)
        self.assertEqual(frames, cut(raw, 49))
        self.assertEqual(consumed, len(raw))
        self.assertIsNone(size)  # 声音里的 52 13 不能当成协商回复

    def test_mixed_sizes(self):
        raw = MIXED
        a = 63 * PKT_49
        b = a + 6 + PKT_49
        self.assertEqual(raw[a:a + 6], REPLY_40)
        want = cut(raw[:a], 49) + cut(raw[a + 6:b], 49) + cut(raw[b:], 40)
        for record_size in (None, 40, 49):
            frames, _, _, consumed, size, _ = parse_wq_live_record(raw, record_size=record_size)
            self.assertEqual(frames, want)
            self.assertEqual((consumed, size), (len(raw), 40))
        self.assertOpus(want)

    def test_half_packet_cut_at_every_byte(self):
        raw = MIXED
        a = 62 * PKT_49
        part = raw[a:a + PKT_49 + 6 + PKT_49 + PKT_40]  # 49 包、协商回复、49 包、40 包
        ends = [0, PKT_49, PKT_49 + 6, 2 * PKT_49 + 6, len(part)]
        want = parse_wq_live_record(part)[0]
        self.assertEqual(len(want), 24)
        for pos in range(len(part) + 1):
            head, _, _, consumed, _, _ = parse_wq_live_record(part[:pos])
            self.assertEqual(consumed, max(e for e in ends if e <= pos), pos)
            self.assertEqual(head, want[:len(head)], pos)
            frames, rest = stream([part[:pos], part[pos:]])
            self.assertEqual((frames, rest), (want, b""), pos)

    def test_unknown_structure_falls_back_to_negotiated(self):
        for size in (40, 49):
            pkt = bytes([0x52, 0x91, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0xFF]) + bytes(size)
            frames, _, _, consumed, _, _ = parse_wq_live_record(pkt, record_size=size)
            self.assertEqual((frames, consumed), ([bytes(40)], len(pkt)))

    def test_all_recordings_stream_equals_one_shot(self):
        raws = {"mixed": MIXED, "broken": BROKEN, "short": pack(FR[:24], False)}
        for seed in range(3):
            rnd, state = random.Random(seed), {}  # 同一次连接里的几段，协商值一路带下去
            for name, raw in raws.items():
                chunks, pos = [], 0
                while pos < len(raw):
                    step = rnd.choice([1, 21, 100, 333, 990, 2000])
                    chunks.append(raw[pos:pos + step])
                    pos += step
                frames, rest = stream(chunks, state)
                with self.subTest(name=name, seed=seed):
                    self.assertEqual(frames, parse_wq_live_record(raw)[0])
                    self.assertEqual(rest, b"")
                    self.assertOpus(frames)


if __name__ == "__main__":
    unittest.main()
