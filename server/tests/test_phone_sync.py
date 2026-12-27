"""手机同步入口的端到端测试：在临时目录里起一套真服务，用现编的声音当素材，不碰正式数据。"""
import base64
import gzip
import hashlib
import http.client
import json
import os
import queue
import shutil
import ssl
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer

import temp_home  # noqa: E402,F401
from fake_audio import START, frames, live, offline  # noqa: E402
import band_service  # noqa: E402
import memo_store  # noqa: E402
import phone_sync  # noqa: E402


class FakeASR:
    def __init__(self):
        self.queued = []

    def enqueue(self, names, force=False):
        self.queued += names
        return names


def isolate(d):
    """把所有会写盘的位置都指到临时目录"""
    for m in (band_service, memo_store):
        for k, v in (("OUT_DIR", d), ("META_FILE", d + "/.recordings_meta.json"), ("WAVEFORM_CACHE_FILE", d + "/wf.json")):
            if hasattr(m, k):
                setattr(m, k, v)


class PhoneSyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.saved = {(m, k): getattr(m, k) for m in (band_service, memo_store)
                     for k in ("OUT_DIR", "META_FILE", "WAVEFORM_CACHE_FILE") if hasattr(m, k)}
        isolate(cls.d)
        cls.asr, cls.logs, cls.pings = FakeASR(), [], []
        cls.store = memo_store.MemoStore(db_path=cls.d + "/t.db")
        import web_app
        cls.old_store, web_app.STORE = web_app.STORE, cls.store
        web_app.get_cached_vokie_status = lambda force=False: {}
        cls.web = ThreadingHTTPServer(("127.0.0.1", 0), web_app.ConsoleHandler)
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()
        cls.srv = phone_sync.start_phone_sync(cls.store, cls.asr, cls.logs.append, cls.web.server_port, host="127.0.0.1",
                                              port=0, key_dir=cls.d + "/keys", on_ingest=lambda: cls.pings.append(1),
                                              mac_info=lambda: {"vokie": True})
        with open(cls.d + "/keys/app.json") as f:
            cls.conf = json.load(f)
        fr = frames(60)
        cls.off, cls.live = offline(fr), live(fr[:1510], start=START + 9000)

    @classmethod
    def tearDownClass(cls):
        import web_app
        web_app.STORE = cls.old_store
        cls.srv.shutdown(); cls.web.shutdown(); cls.srv.server_close(); cls.web.server_close()
        for (m, k), v in cls.saved.items():
            setattr(m, k, v)
        shutil.rmtree(cls.d)

    def files(self):
        """数据库的 -wal/-shm 会自己来去，不算"""
        return sorted(f for f in os.listdir(self.d) if not f.startswith("t.db-"))

    def req(self, method, path, body=None, token=None, **h):
        ctx = ssl._create_unverified_context()
        c = http.client.HTTPSConnection("127.0.0.1", self.srv.server_port, context=ctx, timeout=30)
        c.request(method, path, body, {"Authorization": f"Bearer {token or self.conf['token']}", **h})
        r = c.getresponse()
        data = r.read()
        pin = hashlib.sha256(c.sock.getpeercert(True)).hexdigest() if c.sock else None
        c.close()
        return r, data, pin

    def post(self, raw, **q):
        q.setdefault("sha256", hashlib.sha256(raw).hexdigest())
        r, d, _ = self.req("POST", "/v1/recordings?" + "&".join(f"{k}={v}" for k, v in q.items()), raw)
        return r.status, json.loads(d)

    def memo(self):
        return json.loads(gzip.decompress(self.req("GET", "/v1/memo")[1]))

    def test_1_auth_and_pin(self):
        r, d, _ = self.req("GET", "/v1/hello", token="wrong")
        self.assertEqual((r.status, d), (404, b""))
        r, d, _ = self.req("GET", "/v1/hello")
        self.assertEqual(r.status, 200)
        self.assertNotIn("127.0.0.1", json.loads(d)["lan"])
        c = ssl.get_server_certificate(("127.0.0.1", self.srv.server_port))
        self.assertEqual(hashlib.sha256(ssl.PEM_cert_to_DER_cert(c)).hexdigest(), self.conf["certSha256"])
        for f in ("key.pem", "app.json"):
            self.assertEqual(os.stat(f"{self.d}/keys/{f}").st_mode & 0o077, 0)

    def test_11_link_code(self):
        def ask(**h):
            c = http.client.HTTPConnection("127.0.0.1", self.web.server_port, timeout=10)
            c.request("POST", "/api/phone/link", b"{}", h)
            r = c.getresponse()
            return r.status, json.loads(r.read())
        import web_app
        old, web_app.PHONE = web_app.PHONE, None
        try:
            self.assertEqual(ask()[0], 503)
            web_app.PHONE = self.srv.sync
            st, d = ask()
            self.assertEqual(st, 200)
            raw = urllib.parse.parse_qs(urllib.parse.urlparse(d["code"]).query)["c"][0]
            got = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            self.assertEqual({k: got[k] for k in self.conf}, self.conf)
            self.assertIsInstance(got["lan"], list)
            self.assertIn("viewBox", d["qr"])       # 没有它，网页缩放时码会被裁掉
            st, d = ask(Origin="https://evil.example")
            self.assertEqual((st, "code" in d), (403, False))
        finally:
            web_app.PHONE = old

    def test_2_upload_partial_then_whole(self):
        start = START
        s, a = self.post(self.off[:len(self.off) // 2], live=0, start=start, complete=0)
        self.assertEqual((s, a["duplicate"]), (200, False))
        self.assertIn("_partial", a["name"])
        s, b = self.post(self.off, live=0, start=start, complete=1)
        self.assertEqual((s, b["duplicate"]), (200, False))
        s, c = self.post(self.off, live=0, start=start, complete=1)          # 断网重传
        self.assertEqual((s, c), (200, {"name": b["name"], "duplicate": True}))
        s, c = self.post(self.off[:9000], live=0, start=start, complete=0)   # 晚到的残片不能顶掉整段
        self.assertEqual(c["name"], b["name"])
        recs = {r["name"]: r for r in self.memo()["recordings"]}
        self.assertTrue(recs[a["name"]]["deleted"])
        self.assertFalse(recs[b["name"]]["deleted"])
        self.assertEqual(recs[b["name"]]["ts"], start)
        self.assertEqual(self.asr.queued, [a["name"], b["name"]])
        self.assertEqual(len(self.pings), 2)
        with open(f"{self.d}/{b['name'][:-4]}.bin", "rb") as f:
            self.assertEqual(f.read(), self.off)
        type(self).name = b["name"]

    def test_3_live_and_bad_data(self):
        s, a = self.post(self.live, live=1)
        self.assertEqual(s, 200)
        rec = {r["name"]: r for r in self.memo()["recordings"]}[a["name"]]
        self.assertEqual(rec["kind"], "realtime")
        self.assertAlmostEqual(rec["dur"], 30.2, delta=0.2)
        before = self.files()
        self.assertEqual(self.post(self.off, sha256="0" * 64)[0], 422)
        self.assertEqual(self.post(b"x" * 500, live=0)[0], 422)
        self.assertEqual(before, self.files())

    def test_4_audio(self):
        r, d, _ = self.req("GET", f"/v1/audio?name={self.name[:-4]}.caf")
        self.assertEqual((r.status, d[:4]), (200, b"caff"))
        self.assertEqual(self.req("GET", "/v1/audio?name=../keys/key.pem")[0].status, 404)

    def test_5_edits(self):
        self.store.update_recording(self.name, {"todos": [{"text": "买菜", "done": False}, {"text": "寄信", "done": False}]})
        e = {self.name: {"title": "新标题", "category": "生活", "starred": True, "todos": {"买菜": True}}, "没有这条.wav": {"starred": True}}
        r, d, _ = self.req("POST", "/v1/edits", json.dumps(e))
        self.assertEqual(sorted(json.loads(d)["applied"]), sorted(e))
        rec = {x["name"]: x for x in self.memo()["recordings"]}[self.name]
        self.assertEqual((rec["title"], rec["category"], rec["starred"]), ("新标题", "生活", True))
        self.assertEqual([t["done"] for t in rec["todos"]], [True, False])
        for want in (True, False):
            self.req("POST", "/v1/edits", json.dumps({self.name: {"deleted": want}}))
            self.assertEqual({x["name"]: x for x in self.memo()["recordings"]}[self.name]["deleted"], want)

    def test_6_etag(self):
        r, _, _ = self.req("GET", "/v1/memo")
        self.assertEqual(self.req("GET", "/v1/memo", **{"If-None-Match": r.getheader("ETag")})[0].status, 304)
        self.store.update_recording(self.name, {"title": "又改了"})
        self.assertEqual(self.req("GET", "/v1/memo", **{"If-None-Match": r.getheader("ETag")})[0].status, 200)

    UA = {"User-Agent": "MemoLoop/4 CFNetwork/3 Darwin/27"}

    def test_60_keep99(self):
        """99% 那份：标记对、重复拉不重新识别；之后拉到整段就换掉，收藏跟着走"""
        raw = self.off
        cut = raw[:int(len(raw) * 0.99)]
        start = 1790000000

        def up(b, **q):
            r, d, _ = self.req("POST", "/v1/recordings?" + urllib.parse.urlencode({
                "sha256": hashlib.sha256(b).hexdigest(), "live": 0, "start": start, "end": start + 99, "size": len(raw), "complete": 1, **q}), b, **self.UA)
            self.assertEqual(r.status, 200, d)
            return json.loads(d)

        a = up(cut, keep=1)
        self.assertTrue(a["name"].endswith("_keep99.wav"), a)
        m = band_service.load_meta()[a["name"]]
        self.assertEqual((m["mode"], m["retained_in_band"], m["incomplete"]), ("retain_99", True, False))
        self.assertTrue(self.store.get_recording(a["name"])["retained_in_band"])
        n = len(self.asr.queued)
        self.assertEqual(up(raw[:int(len(raw) * 0.995)], keep=1), {"name": a["name"], "duplicate": True})
        self.assertEqual(len(self.asr.queued), n)
        self.store.update_recording(a["name"], {"starred": True})
        b = up(raw)
        self.assertFalse(b["duplicate"])
        self.assertTrue(self.store.get_recording(b["name"])["starred"])
        self.assertTrue(self.store.get_recording(a["name"])["deleted"])
        self.assertEqual(up(cut, keep=1), {"name": b["name"], "duplicate": True})
        self.assertEqual(json.loads(self.req("POST", "/v1/status", json.dumps({"keepOnBand": True, "log": ["12:00:00 连上了", "x" * 999]}), **self.UA)[1])["vokie"], True)
        with open(self.d + "/keys/phone_log.txt", encoding="utf-8") as f:
            self.assertEqual([len(x) for x in f.read().split("\n")], [12, 300, 0])
        self.assertNotIn("log", self.srv.sync.snapshot())
        self.assertTrue(self.srv.sync.snapshot()["keepOnBand"])

    def test_61_report_and_steps(self):
        sync = self.srv.sync
        r, d, _ = self.req("POST", "/v1/status", json.dumps({
            "app": "1.3", "wantLong": True, "waiting": 2, "waitingSec": 90, "onPhone": 1, "kept": 3,
            "band": {"at": int(time.time()), "battery": 15, "charging": False, "longRecord": False, "quietFrom": 79200, "quietTo": 28800, "evil": 1},
            "pull": {"at": int(time.time()), "text": "拉到 2 段"}}), **self.UA)
        self.assertEqual((r.status, json.loads(d)), (200, {"vokie": True}))
        s = sync.snapshot()
        self.assertEqual((s["waiting"], s["kept"], s["route"], s["pull"]["text"]), (2, 3, "direct", "拉到 2 段"))
        self.assertNotIn("evil", s["band"])
        self.assertEqual([w["code"] for w in s and sync.warnings()], ["long_record_off", "low_battery"])
        self.assertEqual(self.req("POST", "/v1/status", "[1]", **self.UA)[0].status, 422)
        # 识别完 → 等手机取回 → 手机取走纪要后变成已回
        self.store.update_recording(self.name, {"transcript_status": "done", "transcribed_at": int(time.time()) - 5})
        one = lambda: next(x for x in sync.recent() if x["name"] == self.name)
        sync._recent = (0, []); self.assertFalse(one()["back"])
        self.memo(); sync._recent = (0, []); self.assertFalse(one()["back"])      # 本机脚本来取的不算
        self.req("GET", "/v1/memo", **self.UA); sync._recent = (0, []); self.assertTrue(one()["back"])
        self.req("GET", "/v1/hello", **{**self.UA, "Cf-Connecting-Ip": "1.2.3.4"})
        self.assertEqual(sync.seen["route"], "tunnel")
        again = phone_sync.PhoneSync(self.store, self.asr, print, 0, self.d + "/keys")   # 重启后还记得
        self.assertEqual(again.seen["kept"], 3)

    def test_62_mode(self):
        """归手机时 Mac 不主动碰手环；临时连着的，闲了就放开；手机来要就让，正在传就不让"""
        import web_app as w

        class Bt:
            alive, cut = True, 0
            def is_alive(self): return self.alive
            def disconnect(self): self.cut += 1; self.alive = False

        old = w.BT_SESSION, w.PHONE, w._LAST_OP_TS
        try:
            bt = w.BT_SESSION = Bt()
            w.PHONE = self.srv.sync
            self.assertTrue(w.band_is_phones())
            now = time.time()
            w._LAST_OP_TS = now - 30; w.phone_mode_tick(now); self.assertEqual(bt.cut, 0)
            w.STATE.busy = True; w._LAST_OP_TS = now - 999; w.phone_mode_tick(now); self.assertEqual(bt.cut, 0)
            self.assertEqual(w.release_band(True), {"held": True, "busy": True, "released": False})
            w.STATE.busy = False; w.phone_mode_tick(now); self.assertEqual(bt.cut, 1)
            self.assertEqual(w.release_band(True), {"held": False, "busy": False, "released": False})
            bt.alive = True
            self.assertEqual(w.release_band(True)["released"], True)
            self.assertGreater(w._PHONE_HOLD_UNTIL, now + 500)
            bt.alive = True
            port = self.web.server_port

            def post(body):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request("POST", "/api/ai_settings", json.dumps(body), {"Content-Type": "application/json"})
                st = c.getresponse().status; c.close(); return st

            self.assertEqual(post({"band_owner": "x"}), 400)
            self.assertEqual(post({"band_owner": "mac"}), 200); self.assertFalse(w.band_is_phones())
            self.assertTrue(bt.alive)
            self.assertEqual(post({"band_owner": "phone"}), 200)
            for _ in range(50):
                if not bt.alive: break
                time.sleep(0.02)
            self.assertFalse(bt.alive)                          # 切回手机，立刻放开
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=20); c.request("GET", "/api/state")
            s = json.loads(c.getresponse().read()); c.close()
            self.assertEqual((s["ai_settings"]["band_owner"], s["phone"]["kept"]), ("phone", 3))
        finally:
            w.BT_SESSION, w.PHONE, w._LAST_OP_TS = old
            w.STATE.busy = False

    def test_63_auto_loop_leaves_band_alone(self):
        """跑真的后台循环：两个自动开关都开着，归手机时也不扫描、不排任务；归 Mac 时才会"""
        import web_app as w
        calls = []
        old = w._ble_peek_subprocess, w.time.sleep, w.notify_band_not_synced, w.distill_memory, w.BT_QUEUE, w._LAST_BT_DONE_TS, w._PHONE_HOLD_UNTIL

        class Stop(BaseException):
            pass

        def run(owner):
            calls.clear()
            self.store.save_settings({"band_owner": owner, "auto_sync_on_discover": True, "auto_sync_when_connected": True, "diary_auto": False})
            w.BT_QUEUE = queue.Queue(); w._LAST_BT_DONE_TS = 0; w._PHONE_HOLD_UNTIL = 0; w.STATE.busy = w.STATE.bt_connected = False
            n = [0]

            def tick(_):
                n[0] += 1
                if n[0] > 2: raise Stop
            w.time = types.SimpleNamespace(sleep=tick, time=time.time, localtime=time.localtime, strftime=time.strftime)
            try:
                w.auto_sync_watcher_loop()
            except Stop:
                pass
            finally:
                w.time = time
            return len(calls), w.BT_QUEUE.qsize()
        try:
            w._ble_peek_subprocess = lambda: calls.append(1) or True
            w.notify_band_not_synced = lambda *a, **k: False
            self.assertEqual(run("phone"), (0, 0))
            self.assertEqual(run("mac"), (1, 1))
        finally:
            w._ble_peek_subprocess, _, w.notify_band_not_synced, w.distill_memory, w.BT_QUEUE, w._LAST_BT_DONE_TS, w._PHONE_HOLD_UNTIL = old
            w.STATE.busy = False
            self.store.save_settings({"band_owner": "phone"})

    def test_7_silent_client_does_not_block(self):
        import socket
        s = socket.create_connection(("127.0.0.1", self.srv.server_port))
        t = time.time()
        self.assertEqual(self.req("GET", "/v1/hello")[0].status, 200)
        self.assertLess(time.time() - t, 2)
        s.close()


if __name__ == "__main__":
    unittest.main()
