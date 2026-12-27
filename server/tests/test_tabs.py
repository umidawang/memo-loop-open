"""分类由用户自己填：存、改名、删，网页和手机都跟着变；别的网站不能借浏览器改东西。"""
import http.client
import json
import os
import sys
import threading
import unittest
import wave
from http.server import ThreadingHTTPServer

from temp_home import TMP  # noqa: E402
import ai_engine  # noqa: E402
import config  # noqa: E402
import diary  # noqa: E402
import memo_store  # noqa: E402
import tabs  # noqa: E402
import web_app  # noqa: E402


def cat(name, color="#112233", **k):
    return {"name": name, "color": color, "desc": "", "keywords": "", **k}


class TabsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert config.HOME_DIR == os.path.abspath(TMP) == os.path.dirname(memo_store.DB_PATH)
        web_app.get_cached_vokie_status = lambda force=False: {}
        cls.store = web_app.STORE
        cls.web = ThreadingHTTPServer(("127.0.0.1", 0), web_app.ConsoleHandler)
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.web.shutdown()
        cls.web.server_close()

    def setUp(self):
        if os.path.exists(tabs.PATH):
            os.remove(tabs.PATH)

    def req(self, method, path, body=None, **h):
        c = http.client.HTTPConnection("127.0.0.1", self.web.server_port, timeout=10)
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        d = json.loads(r.read())
        c.close()
        return r.status, d

    def add(self, name, **k):
        with wave.open(os.path.join(config.REC_DIR, name), "wb") as w:
            w.setparams((1, 2, 16000, 0, "NONE", ""))
            w.writeframes(bytes(32000))
        self.store.get_recording(name)
        with self.store._conn() as con:
            con.execute("UPDATE recordings SET category=?, topics_json=?, decision_json=? WHERE filename=?",
                        (k["category"], json.dumps(k.get("topics", [])), json.dumps(k.get("decision", {})), name))

    def test_defaults_are_generic_and_offline(self):
        s = self.store.get_settings(mask_secret=False)
        self.assertEqual((s["llm_provider"], s["llm_api_key"], s["vertex_project"], s["band_mac"], s["decision_model_enabled"]), ("local", "", "", "", False))
        self.assertFalse(ai_engine.is_llm_configured(s))

    def test_save_rename_swap_delete(self):
        self.add("a.wav", category="工作", topics=[{"title": "x", "category": "生活"}], decision={"category": "工作"})
        self.add("b.wav", category="学习")
        st, d = self.req("POST", "/api/tabs", {"categories": [cat("生活", was="工作"), cat("工作", was="生活")], "fallback": "工作", "diary": {"enabled": False}})
        self.assertEqual((st, d.get("renamed")), (200, 1), d)
        a, b = self.store.get_recording("a.wav"), self.store.get_recording("b.wav")
        self.assertEqual((a["category"], a["topics"][0]["category"]), ("生活", "工作"))          # 互换名字
        self.assertEqual(b["category"], tabs.NONE)                                             # 删掉的分类
        self.req("POST", "/api/tabs", {"categories": [cat("学习"), cat("生活")]})
        self.assertEqual(self.store.get_recording("b.wav")["category"], "学习")                 # 加回来就恢复

    def test_reject_bad(self):
        for cats in ([], [cat("")], [cat("一样"), cat("一样")], [cat(tabs.MEDIA)], [cat('坏"名')], [cat("a", "red")], [cat(str(i)) for i in range(9)]):
            st, d = self.req("POST", "/api/tabs", {"categories": cats})
            self.assertEqual(st, 400, cats)
            self.assertTrue(d["error"])
        self.assertFalse(os.path.exists(tabs.PATH))
        self.assertEqual(self.req("POST", "/api/ai_settings", {"band_mac": "abc"})[0], 400)

    def test_custom_tabs_reach_rules_and_prompts(self):
        self.req("POST", "/api/tabs", {"categories": [cat("种菜", keywords="番茄，浇水", desc="菜园里的事"), cat("其他")], "fallback": "其他",
                                       "diary": {"enabled": True, "category": "种菜", "name": "菜园日记"}})
        got = memo_store.summarize_recording({"name": "x.wav"}, "今天给番茄浇水，番茄长得不错，明天记得买肥料。", [], self.store.get_settings(mask_secret=False))
        self.assertEqual(got["category"], "种菜")
        seen = {}
        old = ai_engine.call_decision_model
        ai_engine.call_decision_model = lambda content, questions, **k: seen.update(questions) or {"answers": {}}
        try:
            ai_engine.decide_block("今天给番茄浇水，长得不错，明天还要去买肥料和竹竿，把架子搭起来。", {"decision_model_enabled": True, "llm_provider": "gemini", "llm_api_key": "test"})
        finally:
            ai_engine.call_decision_model = old
        self.assertEqual(list(seen["category"]["criteria"]), ["种菜", "其他", tabs.MEDIA])
        self.assertIn("菜园里的事", seen["is_diary"]["instructions"])

    def test_diary_local(self):
        folder = os.path.join(TMP, "日记")
        self.req("POST", "/api/tabs", {"categories": [cat("种菜"), cat("其他")], "diary": {"enabled": True, "category": "种菜", "name": "菜园日记", "dir": folder, "glossary": "番切=番茄"}})
        base = {"duration_sec": 60, "transcript_status": "done", "start_ts": 1767240000, "deleted": False}
        recs = [{**base, "name": "a.wav", "category": "种菜", "transcript_text": "今天给番切浇水，长得不错，明天再去看看。"},
                {**base, "name": "b.wav", "category": "其他", "transcript_text": "这句不该写进日记，只是随便聊聊天气。"}]
        res = diary.generate_daily_diary("2026-01-01", recs, self.store.get_settings(mask_secret=False))
        self.assertTrue(res["written"], res)
        with open(os.path.join(folder, "日记.md"), encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("番茄浇水", txt)
        self.assertNotIn("天气", txt)
        s = self.req("GET", "/api/diary")[1]
        self.assertEqual((s["name"], s["total_diary_days"]), ("菜园日记", 1))

    def test_other_sites_are_blocked(self):
        me = f"127.0.0.1:{self.web.server_port}"
        self.assertEqual(self.req("GET", "/api/tabs", Origin=f"http://{me}")[0], 200)
        for h in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "evil.example:8765"}, {"Host": f"{me}.evil.example"}):
            self.assertEqual(self.req("GET", "/api/tabs", **h)[0], 403, h)
            self.assertEqual(self.req("POST", "/api/tabs", {"categories": [cat("黑")]}, **h)[0], 403, h)
        self.assertFalse(os.path.exists(tabs.PATH))

    def test_own_asr_command(self):
        p = os.path.join(TMP, "asr.py")
        with open(p, "w", encoding="utf-8") as f:
            f.write('import json,sys\nprint(json.dumps({"text": sys.argv[1][-5:] + sys.argv[2], "segments": []}))')
        os.environ["ASR_COMMAND"] = f'"{sys.executable}" "{p}"'
        try:
            self.assertTrue(memo_store.check_vokie_status()["available"])
            self.assertEqual(memo_store._asr_command(os.environ["ASR_COMMAND"], "/x/a.wav", "zh", 20)["text"], "a.wavzh")
        finally:
            del os.environ["ASR_COMMAND"]


if __name__ == "__main__":
    unittest.main()
