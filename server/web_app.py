#!/usr/bin/env python3
"""XGIMI Memo Loop 本地常驻 Web 控制台服务。

- HTTP 服务 (127.0.0.1:8765) 运行在后台线程，支持 Range 音频流播放；
- 只听本机，没有密码；手机走 phone_sync.py 的加密端口；
- 蓝牙工作队列运行在 macOS 主线程，确保 IOBluetooth / CoreBluetooth (bleak) 原生事件循环稳定无冲突。
"""
import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(APP_DIR, "web")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import tabs  # noqa: E402
from band_service import OUT_DIR, rebuild_wav_from_bin  # noqa: E402
from ai_engine import decide_block, get_ai_engine_status  # noqa: E402
from env_guard import (  # noqa: E402
    check_sync_environment,
    notify_band_not_synced,
    notify_long_record_restored,
    notify_queue_stuck,
)
from memo_store import (  # noqa: E402
    MemoStore,
    TranscribeWorker,
    call_llm_json,
    check_vokie_status,
    generate_daily_digest,
    summarize_recording,
)
from diary import (  # noqa: E402
    diary_path,
    distill_memory,
    folder as diary_folder,
    generate_daily_diary,
    get_diary_status,
    memory_path,
)


class AppState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.busy = False
        self.bt_connected = False
        self.phase = "idle"  # idle | connecting | syncing | saving | done | error
        self.action = ""
        self.error = ""
        self.abort_flag = False
        self.device_status: Dict[str, Any] = {}
        self.progress: Dict[str, Any] = {
            "wire_bytes": 0,
            "est_flash_bytes": 0,
            "total_flash_bytes": 0,
            "percent": 0.0,
            "segment_index": 0,
        }
        self.last_exported: List[dict] = []
        self.logs: List[str] = []

    def add_log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 120:
                self.logs = self.logs[-120:]

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "busy": self.busy,
                "bt_connected": self.bt_connected,
                "phase": self.phase,
                "action": self.action,
                "error": self.error,
                "device_status": self.device_status,
                "progress": dict(self.progress),
                "last_exported": list(self.last_exported),
                "logs": list(self.logs[-40:]),
            }


STATE = AppState()
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
BT_QUEUE: "queue.Queue[dict]" = queue.Queue()
STORE = MemoStore()
ASR_WORKER = TranscribeWorker(STORE, STATE.add_log)
_LAST_SYNC_TS = 0.0
PHONE: Any = None              # phone_sync.PhoneSync，手机同步起来以后才有
_PHONE_HOLD_UNTIL = 0.0        # 手机刚要走手环，这之前 Mac 不自动去连
_LAST_OP_TS = 0.0              # Mac 上一次用完手环的时间
PHONE_MODE_IDLE_SEC = 120.0    # 归手机时，Mac 临时连着最多闲置这么久就放开


def band_is_phones(cfg: Optional[Dict[str, Any]] = None) -> bool:
    return (cfg or STORE.get_settings(mask_secret=False)).get("band_owner", "phone") == "phone"


_VOKIE_CACHE: Dict[str, Any] = {"ts": 0.0, "data": {"available": False, "message": "检测中..."}}
_VOKIE_LOCK = threading.Lock()
_STATIC_CACHE: Dict[str, bytes] = {}
for _fn in ("index.html", "app.js", "style.css"):
    _p = os.path.join(WEB_DIR, _fn)
    if os.path.isfile(_p):
        try:
            with open(_p, "rb") as _f:
                _STATIC_CACHE[_p] = _f.read()
        except OSError:
            pass


def get_cached_vokie_status(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    with _VOKIE_LOCK:
        if not force and (now - _VOKIE_CACHE["ts"]) < 12.0:
            return dict(_VOKIE_CACHE["data"])
    data = check_vokie_status()
    with _VOKIE_LOCK:
        _VOKIE_CACHE["ts"] = now
        _VOKIE_CACHE["data"] = data
    return dict(data)


def list_recordings(include_deleted: bool = False) -> List[dict]:
    items = STORE.sync_disk_recordings()
    if not include_deleted:
        items = [it for it in items if not it["deleted"]]
    return items


class ConsoleHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return  # 保持常驻日志干净，仅打印蓝牙关键事件

    def _send_json(self, code: int, obj: Any) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        ln = int(self.headers.get("Content-Length", "0") or 0)
        if ln <= 0:
            return {}
        return json.loads(self.rfile.read(ln).decode("utf-8"))

    def _serve_static(self, rel_path: str) -> None:
        safe = os.path.normpath(rel_path).lstrip("/")
        if safe in ("", "."):
            safe = "index.html"
        target = os.path.join(WEB_DIR, safe)
        if not os.path.abspath(target).startswith(os.path.abspath(WEB_DIR)) or not os.path.isfile(target):
            self.send_error(404)
            return
        ext = os.path.splitext(target)[1].lower()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
        }.get(ext, "application/octet-stream")
        data = None
        try:
            with open(target, "rb") as f:
                data = f.read()
            _STATIC_CACHE[target] = data
        except OSError:
            # 防止项目放在 iCloud「文稿」目录时，静态页面被回收为 dataless 导致 Errno 11 页面下线
            try:
                subprocess.run(
                    ["/usr/bin/brctl", "download", target],
                    timeout=5,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(0.5)
                with open(target, "rb") as f:
                    data = f.read()
                _STATIC_CACHE[target] = data
            except OSError:
                data = _STATIC_CACHE.get(target)
        if data is None:
            self.send_error(503, "Static file evicted by iCloud; please keep folder downloaded")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_audio(self, name: str, as_download: bool = False) -> None:
        clean = os.path.basename(urllib.parse.unquote(name))
        target = os.path.join(OUT_DIR, clean)
        if not clean.endswith((".wav", ".ogg", ".bin")):
            self.send_error(404)
            return
        if not os.path.isfile(target) and clean.endswith(".wav"):
            base = os.path.splitext(clean)[0]
            ogg_target = os.path.join(OUT_DIR, base + ".ogg")
            bin_target = os.path.join(OUT_DIR, base + ".bin")
            if not as_download and os.path.isfile(ogg_target):
                target = ogg_target
                clean = base + ".ogg"
            elif os.path.isfile(bin_target):
                rebuilt = rebuild_wav_from_bin(bin_target)
                if rebuilt and os.path.isfile(rebuilt):
                    target = rebuilt
        if not os.path.isfile(target):
            self.send_error(404)
            return
        fsize = os.path.getsize(target)
        ctype = "audio/wav" if clean.endswith(".wav") else "audio/ogg" if clean.endswith(".ogg") else "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, fsize - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else fsize - 1
                end = min(end, fsize - 1)
                if start <= end < fsize:
                    code = 206
                else:
                    self.send_error(416)
                    return

        length = max(0, end - start + 1)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{fsize}")
        if as_download:
            self.send_header("Content-Disposition", f'attachment; filename="{clean}"')
        self.end_headers()

        with open(target, "rb") as f:
            f.seek(start)
            rem = length
            while rem > 0:
                buf = f.read(min(65536, rem))
                if not buf:
                    break
                try:
                    self.wfile.write(buf)
                except BrokenPipeError:
                    break
                rem -= len(buf)

    def _mine(self) -> bool:
        """网页接口没有密码，只认本机网页来的：挡住别的网站借浏览器来改设置、删录音、读内容。"""
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        name, _, port = host.partition(":")
        ok = name in ALLOWED_HOSTS and (not port or port.isdigit()) and (origin is None or origin == f"http://{host}")
        if not ok:
            self.close_connection = True
            self._send_json(403, {"ok": False, "error": "只能从本机网页访问"})
        return ok

    def do_GET(self) -> None:
        if not self._mine():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if path == "/api/state":
            snap = STATE.snapshot()
            snap["asr"] = ASR_WORKER.status()
            snap["vokie"] = get_cached_vokie_status(force=qs.get("check_vokie") == ["1"])
            snap["ai_settings"] = STORE.get_settings(mask_secret=True)
            snap["phone"] = PHONE.snapshot() if PHONE else None
            if band_is_phones(snap["ai_settings"]) and not (snap["bt_connected"] or snap["busy"]):
                # Mac 没在用手环，本机的 Wi-Fi、蓝牙耳机都不相干，也省得一直探测
                snap["env"] = {"warnings": PHONE.warnings() if PHONE else []}
            else:
                snap["env"] = check_sync_environment(snap.get("device_status"), force=qs.get("check_env") == ["1"])
            self._send_json(200, snap)
        elif path == "/api/recordings":
            inc_del = qs.get("include_deleted") == ["1"]
            self._send_json(200, {
                "items": list_recordings(include_deleted=inc_del),
                "out_dir": OUT_DIR,
                "categories": tabs.all_names(),
            })
        elif path == "/api/tabs":
            self._send_json(200, {**tabs.load(), "all": tabs.colors(), "max": tabs.MAX_TABS, "diary_dir": diary_folder()})
        elif path == "/api/daily":
            self._send_json(200, {
                "days": STORE.list_daily_overview(),
                "categories": tabs.all_names(),
            })
        elif path == "/api/search":
            q = (qs.get("q") or [""])[0]
            self._send_json(200, {"query": q, "hits": STORE.search(q)})
        elif path == "/api/ai_settings":
            vp = None
            try:
                from media_detector import load_owner_profile
                p = load_owner_profile()
                if p:
                    vp = {
                        "enrolled": True,
                        "enrolled_at": p.get("enrolled_at"),
                        "duration_sec": p.get("duration_sec"),
                        "modes": p.get("mode_names") or [],
                        "f0_median_hz": (p.get("baseline") or {}).get("f0_median_hz"),
                    }
            except Exception:
                vp = None
            raw_settings = STORE.get_settings(mask_secret=False)
            self._send_json(200, {
                "settings": STORE.get_settings(mask_secret=True),
                "vokie": get_cached_vokie_status(force=True),
                "voiceprint": vp or {"enrolled": False},
                "engine_status": get_ai_engine_status(raw_settings),
                "decision_label_count": STORE.get_decision_label_count(),
            })
        elif path == "/api/diary":
            settings = STORE.get_settings(mask_secret=False)
            self._send_json(200, get_diary_status(settings))
        elif path.startswith("/audio/"):
            self._serve_audio(path[len("/audio/"):], as_download=qs.get("dl") == ["1"])
        else:
            self._serve_static(path)

    def do_POST(self) -> None:
        if not self._mine():
            return
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()

        if path == "/api/abort":
            with STATE.lock:
                STATE.abort_flag = True
            BT_SESSION.send_abort()
            STATE.add_log("收到中止传输指令，正在平滑暂停当前拉取...")
            self._send_json(200, {"ok": True})
            return

        if path == "/api/disconnect":
            threading.Thread(target=BT_SESSION.disconnect, daemon=True).start()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/phone/link":
            # 里面有连这台 Mac 的密钥：就算网页被开放到局域网，也只给本机看
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self._send_json(403, {"ok": False, "error": "只能在这台 Mac 上看连接码"})
                return
            if not PHONE:
                self._send_json(503, {"ok": False, "error": "手机同步没启动，看运行日志里的原因"})
                return
            code = PHONE.link_code()
            try:
                import segno
                qr = segno.make(code, error="l", micro=False).svg_inline(border=4, light="#fff", omitsize=True)
            except ImportError:      # 旧环境没装 segno，复制连接码照样能用
                qr = ""
            self._send_json(200, {"ok": True, "code": code, "qr": qr})
            return

        if path == "/api/open_folder":
            subprocess.Popen(["open", OUT_DIR])
            self._send_json(200, {"ok": True})
            return

        if path == "/api/diary/open":
            target = str(body.get("target") or "diary")
            p = diary_path() if target == "diary" else memory_path() if target == "memory" else diary_folder()
            if os.path.exists(p):
                subprocess.Popen(["open", p])
                self._send_json(200, {"ok": True, "path": p})
            else:
                self._send_json(404, {"ok": False, "error": f"文件不存在：{p}"})
            return

        if path == "/api/diary/config":
            patch: Dict[str, Any] = {}
            if "auto_enabled" in body:
                patch["diary_auto"] = bool(body["auto_enabled"])
            if "memory_period_days" in body:
                patch["diary_memory_period_days"] = max(1, min(30, int(body["memory_period_days"])))
            if patch:
                STORE.save_settings(patch)
            self._send_json(200, {"ok": True, "status": get_diary_status(STORE.get_settings(mask_secret=False))})
            return

        if path == "/api/diary/generate":
            d_str = str(body.get("date") or "").strip()
            if not d_str:
                self._send_json(400, {"ok": False, "error": "缺少 date 参数"})
                return
            try:
                settings = STORE.get_settings(mask_secret=False)
                day_recs = [r for r in list_recordings(include_deleted=False) if r["date_str"] == d_str]
                res = generate_daily_diary(d_str, day_recs, settings, log_fn=STATE.add_log)
                res["status"] = get_diary_status(settings)
                self._send_json(200, res)
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
            return

        if path == "/api/diary/distill":
            try:
                settings = STORE.get_settings(mask_secret=False)
                force = bool(body.get("force", True))
                res = distill_memory(settings, force=force, log_fn=STATE.add_log)
                if res.get("updated") and res.get("date_str"):
                    STORE.save_settings({"diary_last_memory_date": res["date_str"]})
                res["status"] = get_diary_status(STORE.get_settings(mask_secret=False))
                self._send_json(200, res)
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
            return

        if path == "/api/tabs":
            try:
                saved = tabs.save(body)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
                return
            renamed = {str(c.get("was") or ""): new["name"] for c, new in zip(body["categories"], saved["categories"])}
            n = STORE.rename_categories(renamed)
            if PHONE:
                PHONE.rev += 1
            self._send_json(200, {"ok": True, **saved, "all": tabs.colors(), "renamed": n})
            return

        if path == "/api/ai_settings":
            mac = str(body.get("band_mac") or "").strip()
            if mac and not re.fullmatch(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", mac):
                self._send_json(400, {"ok": False, "error": "手环蓝牙地址要写成 AA:BB:CC:DD:EE:FF"})
                return
            if body.get("band_owner") not in (None, "phone", "mac"):
                self._send_json(400, {"ok": False, "error": "band_owner 只能是 phone 或 mac"})
                return
            saved = STORE.save_settings(body)
            if body.get("band_owner") == "phone":
                STATE.add_log("手环改归手机 App，Mac 不再自动连接")
                threading.Thread(target=release_band, daemon=True).start()
            elif body.get("band_owner") == "mac":
                STATE.add_log("手环改归这台 Mac")
            self._send_json(200, {"ok": True, "settings": saved, "vokie": get_cached_vokie_status(force=True)})
            return

        if path == "/api/ai_settings/test":
            test_cfg = STORE.get_settings(mask_secret=False)
            for k in ("llm_provider", "llm_base_url", "llm_model", "vertex_project", "vertex_location", "decision_model_enabled", "custom_prompt"):
                if k in body and body[k] is not None:
                    test_cfg[k] = body[k]
            if body.get("llm_api_key"):
                test_cfg["llm_api_key"] = body["llm_api_key"]
            if test_cfg.get("llm_provider") == "local":
                self._send_json(200, {"ok": True, "message": "当前为本地规则引擎（无需 API Key），已就绪。"})
                return
            try:
                res = call_llm_json(
                    test_cfg,
                    '你是连接测试助手，请返回严格 JSON：{"status":"ok","reply":"连接成功"}',
                    "测试连接",
                )
                msg = f"生成模型连通成功（{test_cfg.get('llm_provider')}:{test_cfg.get('llm_model') or 'default'}）：{res.get('reply', 'ok')}"
                if test_cfg.get("decision_model_enabled", False):
                    dec = decide_block("今天上午开了项目会，明天记得把方案发给客户。", settings=test_cfg)
                    if dec:
                        msg += f" | Decision 1 正常（{dec['category']} {dec['confidence']:.0%}）"
                    else:
                        msg += " | Decision 1 未连通"
                self._send_json(200, {"ok": True, "message": msg})
            except Exception as e:
                self._send_json(400, {"ok": False, "error": f"连接测试失败：{e}"})
            return

        if path == "/api/transcribe":
            force = bool(body.get("force", False))
            if body.get("all"):
                targets = [it["name"] for it in list_recordings(include_deleted=False)]
            elif body.get("names") and isinstance(body["names"], list):
                targets = [str(n) for n in body["names"]]
            elif body.get("name"):
                targets = [str(body["name"])]
            else:
                self._send_json(400, {"ok": False, "error": "请指定要转写的音频或传 all=true"})
                return
            vokie = get_cached_vokie_status(force=True)
            if not vokie.get("available"):
                self._send_json(503, {"ok": False, "error": vokie.get("message") or "Vokie 未运行"})
                return
            queued = ASR_WORKER.enqueue(targets, force=force)
            self._send_json(200, {"ok": True, "queued": queued, "asr": ASR_WORKER.status()})
            return

        if path == "/api/summarize":
            settings = STORE.get_settings(mask_secret=False)
            try:
                if body.get("name"):
                    rec = STORE.get_recording(str(body["name"]))
                    if not rec:
                        self._send_json(404, {"ok": False, "error": "录音不存在"})
                        return
                    if not rec.get("transcript_text"):
                        self._send_json(400, {"ok": False, "error": "该录音尚未转写，请先转写后再生成总结"})
                        return
                    res = summarize_recording(rec, rec["transcript_text"], rec.get("segments") or [], settings)
                    updated = STORE.update_recording(rec["name"], {
                        "title": res["title"],
                        "category": res["category"],
                        "tags": res["tags"],
                        "summary": res["summary"],
                        "todos": res["todos"],
                        "topics": res.get("topics") or [],
                        "decision": res.get("decision") or {},
                        "needs_confirm": bool(res.get("needs_confirm")),
                        "summary_source": res["source"],
                    })
                    self._send_json(200, {"ok": True, "recording": updated})
                    return

                if body.get("date"):
                    d_str = str(body["date"])
                    day_recs = [r for r in list_recordings(include_deleted=False) if r["date_str"] == d_str]
                    digest = generate_daily_digest(d_str, day_recs, settings)
                    saved = STORE.save_daily_digest(d_str, digest)
                    self._send_json(200, {"ok": True, "digest": saved})
                    return

                self._send_json(400, {"ok": False, "error": "请提供 name 或 date 参数"})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
            return

        if path == "/api/recordings/update":
            name = str(body.get("name") or "")
            if not name:
                self._send_json(400, {"ok": False, "error": "缺少 name"})
                return
            prev = STORE.get_recording(name)
            if not prev:
                self._send_json(404, {"ok": False, "error": "录音不存在"})
                return
            patch = dict(body)
            # 若用户手动修改或确认分类，记录标注数据并消除待确认标记
            if "category" in patch or patch.get("confirm_category"):
                new_cat = str(patch.get("category") or prev.get("category") or "未分类")
                patch["needs_confirm"] = False
                dec = prev.get("decision") or {}
                STORE.record_decision_label(
                    filename=name,
                    new_category=new_cat,
                    old_category=str(prev.get("category") or ""),
                    topic_index=int(patch.get("topic_index", -1)),
                    confidence=float(dec.get("confidence") or 0.0),
                    probs=dec.get("probabilities") or {},
                    text_snippet=str(prev.get("transcript_text") or "")[:240],
                )
            updated = STORE.update_recording(name, patch)
            self._send_json(200, {"ok": True, "recording": updated, "decision_label_count": STORE.get_decision_label_count()})
            return

        if path == "/api/storage/cleanup_wav":
            res = STORE.cleanup_all_transcribed_wavs()
            STATE.add_log(f"[存储清理] 已清理 {res['removed_count']} 个已转写 WAV，释放 {res['freed_bytes'] / 1048576:.1f} MB")
            self._send_json(200, res)
            return

        if path == "/api/recordings/dedup":
            res = STORE.deduplicate_by_start_ts()
            STATE.add_log(f"[去重完成] 已自动将 {res['trashed_count']} 条重复短残片移入回收站")
            self._send_json(200, res)
            return

        if path == "/api/cloud/organize":
            from cloud_sync import organize_archive_by_date
            res = organize_archive_by_date(STORE)
            STATE.add_log(f"[归档整理] 已按日期整理 {res['days_count']} 天 / {res['md_written']} 篇纪要 / {res['audio_files_linked']} 个音频文件")
            self._send_json(200, res)
            return

        if path == "/api/cloud/sync":
            from cloud_sync import organize_archive_by_date, sync_archive_to_gcs
            settings = STORE.get_settings(mask_secret=False)
            bucket = str(body.get("bucket") or settings.get("gcs_bucket") or "").strip()
            project = str(body.get("project") or settings.get("vertex_project") or "").strip()
            try:
                org = organize_archive_by_date(STORE)
                sync_res = sync_archive_to_gcs(bucket, project=project, log_fn=STATE.add_log)
                self._send_json(200, {"ok": sync_res.get("ok", False), "organize": org, "sync": sync_res})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
            return

        if path == "/api/recordings/delete":
            name = str(body.get("name") or "")
            hard = bool(body.get("hard", False))
            if not name:
                self._send_json(400, {"ok": False, "error": "缺少 name"})
                return
            try:
                res = STORE.delete_recording(name, hard=hard)
                STATE.add_log(f"{'彻底删除' if hard else '移入回收站'}：{name}")
                self._send_json(200, res)
            except Exception as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            return

        if path == "/api/recordings/restore":
            name = str(body.get("name") or "")
            updated = STORE.update_recording(name, {"deleted": False})
            self._send_json(200, {"ok": True, "recording": updated})
            return

        if path in ("/api/connect_status", "/api/settings", "/api/sync"):
            with STATE.lock:
                if STATE.busy:
                    self._send_json(409, {"ok": False, "error": "当前已有蓝牙任务正在执行，请稍候"})
                    return
                STATE.busy = True
                STATE.abort_flag = False
                STATE.error = ""
                STATE.phase = "connecting"
                STATE.action = path.split("/")[-1]
                STATE.progress = {
                    "wire_bytes": 0,
                    "est_flash_bytes": 0,
                    "total_flash_bytes": 0,
                    "percent": 0.0,
                    "segment_index": 0,
                }
            BT_QUEUE.put({"op": path.split("/")[-1], "body": body})
            self._send_json(200, {"ok": True})
            return

        self.send_error(404)


WORKER_SCRIPT = os.path.join(APP_DIR, "bt_worker.py")
SESSION_SCRIPT = os.path.join(APP_DIR, "bt_session.py")
_LAST_BT_DONE_TS = 0.0


class BtSessionManager:
    """管理常驻蓝牙长连接子进程：连上后保持在线，直到用户主动点断开或手环离开范围。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None
        self.connect_evt: Optional[threading.Event] = None
        self.connect_err: str = ""
        self.init_status_evt: Optional[threading.Event] = None
        self.task_evt: Optional[threading.Event] = None
        self.task_result: Dict[str, Any] = {}
        self.task_err: str = ""
        self.req_seq = 0

    def is_alive(self) -> bool:
        with self.lock:
            return self.proc is not None and self.proc.poll() is None

    def _send_json_line(self, payload: dict) -> bool:
        with self.lock:
            p = self.proc
            if p is None or p.poll() is not None or p.stdin is None:
                return False
            try:
                p.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                p.stdin.flush()
                return True
            except Exception:
                return False

    def send_abort(self) -> None:
        self._send_json_line({"cmd": "abort"})

    def disconnect(self) -> None:
        global _LAST_BT_DONE_TS
        with self.lock:
            p = self.proc
        if p is None or p.poll() is not None:
            with STATE.lock:
                STATE.bt_connected = False
            STATE.add_log("当前未连接手环蓝牙。")
            return
        STATE.add_log("正在主动断开手环蓝牙连接...")
        self._send_json_line({"cmd": "disconnect"})
        try:
            p.wait(timeout=4.0)
        except subprocess.TimeoutExpired:
            try:
                p.terminate()
                p.wait(timeout=2.0)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        _LAST_BT_DONE_TS = time.time()
        with STATE.lock:
            STATE.bt_connected = False
            if not STATE.busy:
                STATE.phase = "idle"

    def _reader_loop(self, proc: subprocess.Popen) -> None:
        global _LAST_BT_DONE_TS
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if not line:
                continue
            if not line.startswith("__EVT__:"):
                STATE.add_log(line)
                continue
            try:
                evt = json.loads(line[len("__EVT__:"):])
            except Exception:
                continue
            kind = evt.get("type")
            data = evt.get("data")
            if kind == "log":
                STATE.add_log(str(data))
            elif kind == "connected":
                with STATE.lock:
                    STATE.bt_connected = True
                if self.connect_evt:
                    self.connect_evt.set()
            elif kind == "connect_error":
                self.connect_err = str(data)
                if self.connect_evt:
                    self.connect_evt.set()
            elif kind == "status" and isinstance(data, dict):
                with STATE.lock:
                    STATE.device_status = data
                if self.init_status_evt:
                    self.init_status_evt.set()
            elif kind == "battery_push" and isinstance(data, dict):
                with STATE.lock:
                    if isinstance(STATE.device_status, dict):
                        STATE.device_status["battery"] = data.get("battery")
                        STATE.device_status["charging"] = bool(data.get("charging"))
            elif kind == "rec_push" and isinstance(data, dict):
                with STATE.lock:
                    if isinstance(STATE.device_status, dict):
                        STATE.device_status["recording_active"] = bool(data.get("recording_active"))
            elif kind == "long_record_restored" and isinstance(data, dict):
                notify_long_record_restored(
                    ok=bool(data.get("ok")),
                    battery=data.get("battery"),
                    charging=bool(data.get("charging")),
                )
            elif kind == "live_exported" and isinstance(data, dict):
                threading.Thread(
                    target=self._handle_live_exported,
                    args=(data,),
                    daemon=True,
                ).start()
            elif kind == "progress" and isinstance(data, dict):
                with STATE.lock:
                    STATE.progress = data
            elif kind == "task_done" and isinstance(data, dict):
                self.task_result = data
                self.task_err = ""
                if self.task_evt:
                    self.task_evt.set()
            elif kind == "task_error" and isinstance(data, dict):
                self.task_err = str(data.get("error") or "未知蓝牙错误")
                if self.task_evt:
                    self.task_evt.set()
            elif kind == "disconnected":
                STATE.add_log(str(data or "蓝牙连接已断开"))

        proc.wait()
        _LAST_BT_DONE_TS = time.time()
        with self.lock:
            if self.proc is proc:
                self.proc = None
        with STATE.lock:
            STATE.bt_connected = False
        if self.connect_evt and not self.connect_evt.is_set():
            if not self.connect_err:
                self.connect_err = "蓝牙连接进程提前退出"
            self.connect_evt.set()
        if self.init_status_evt and not self.init_status_evt.is_set():
            self.init_status_evt.set()
        if self.task_evt and not self.task_evt.is_set():
            if not self.task_err and not self.task_result:
                self.task_err = "蓝牙连接已断开"
            self.task_evt.set()

    def _handle_live_exported(self, item: Dict[str, Any]) -> None:
        global _LAST_SYNC_TS
        fn = item.get("wav_name") or item.get("wav") or item.get("name")
        if not fn:
            return
        name = os.path.basename(str(fn))
        _LAST_SYNC_TS = time.time()
        try:
            STORE.sync_disk_recordings()
            cfg = STORE.get_settings(mask_secret=False)
            if cfg.get("auto_transcribe_after_sync", True):
                q = ASR_WORKER.enqueue([name], force=False)
                if q:
                    STATE.add_log(f"[在线长录音] 已自动加入 Vokie 转写队列：{name}")
        except Exception as e:
            STATE.add_log(f"[在线长录音] 入库/排队异常 ({name}): {e}")

    def ensure_connected(self, mac: str) -> bool:
        """若未连接则启动常驻会话子进程建连；返回 True 表示本次新建连接，False 表示复用现有连接。"""
        if self.is_alive():
            with STATE.lock:
                if STATE.bt_connected:
                    return False

        wait_cool = 2.5 - (time.time() - _LAST_BT_DONE_TS)
        if _LAST_BT_DONE_TS > 0 and wait_cool > 0:
            time.sleep(wait_cool)

        exe = sys.executable
        self.connect_evt = threading.Event()
        self.connect_err = ""
        self.init_status_evt = threading.Event()

        cmd_args = [exe, SESSION_SCRIPT, "--mac", mac]
        try:
            cfg = STORE.get_settings(mask_secret=False)
            # 归手机时听手机上的开关，别把用户在手机上关掉的长录音又打开
            wanted = not (band_is_phones(cfg) and PHONE and not PHONE.want_long)
            if cfg.get("auto_guard_long_record", True) and wanted:
                cmd_args.append("--guard-long-record")
        except Exception:
            cmd_args.append("--guard-long-record")

        proc = subprocess.Popen(
            cmd_args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=APP_DIR,
        )
        with self.lock:
            self.proc = proc
        threading.Thread(target=self._reader_loop, args=(proc,), daemon=True).start()

        if not self.connect_evt.wait(timeout=35.0):
            self.disconnect()
            raise RuntimeError("连接手环超时，请确认手环已唤醒且未被手机蓝牙占用。")
        if self.connect_err:
            raise RuntimeError(self.connect_err)
        self.init_status_evt.wait(timeout=6.0)
        return True

    def execute(self, op: str, body: dict) -> None:
        mac = body.get("mac") or STORE.get_settings(mask_secret=False).get("band_mac") or ""
        freshly_connected = self.ensure_connected(mac)

        if op == "connect_status" and freshly_connected and STATE.device_status.get("connected_at"):
            with STATE.lock:
                STATE.phase = "done"
            return

        if op == "sync":
            with STATE.lock:
                STATE.phase = "syncing"
                STATE.last_exported = []

        self.req_seq += 1
        req_id = f"r{self.req_seq}"
        self.task_evt = threading.Event()
        self.task_result = {}
        self.task_err = ""

        cmd_name = "status" if op == "connect_status" else op
        if not self._send_json_line({"cmd": cmd_name, "req_id": req_id, "body": body}):
            raise RuntimeError("蓝牙连接已断开，请重新连接。")

        self.task_evt.wait(timeout=900.0)
        if self.task_err:
            raise RuntimeError(self.task_err)

        res = self.task_result or {}
        exported_names = []
        superseded_all = []
        with STATE.lock:
            if "device_status" in res:
                STATE.device_status = res["device_status"]
            if "exported" in res:
                STATE.last_exported = res["exported"]
                for item in res["exported"]:
                    if isinstance(item, dict):
                        fn = item.get("wav_name") or item.get("wav") or item.get("name")
                        if fn:
                            exported_names.append(os.path.basename(fn))
                        for sup in (item.get("superseded_names") or []):
                            if sup:
                                superseded_all.append(os.path.basename(str(sup)))
            STATE.phase = "done"

        global _LAST_SYNC_TS
        if op == "sync":
            _LAST_SYNC_TS = time.time()

        if exported_names:
            STORE.sync_disk_recordings()
            for sup in superseded_all:
                STORE.update_recording(sup, {"deleted": True})
                STATE.add_log(f"[去重] 已将同一时段旧残片 {sup} 移入回收站")
            cfg = STORE.get_settings(mask_secret=False)
            if cfg.get("auto_transcribe_after_sync", True):
                # Vokie 没开也先排队：队列会自己等它恢复，不排的话之后没人会补
                q = ASR_WORKER.enqueue(exported_names, force=False)
                if q:
                    STATE.add_log(f"已自动将 {len(q)} 段新导出音频加入 Vokie 离线转写队列")


BT_SESSION = BtSessionManager()


def release_band(for_phone: bool = False) -> Dict[str, Any]:
    """放开手环。正在传录音时不打断，告诉对方等一等。"""
    global _PHONE_HOLD_UNTIL
    if for_phone:
        _PHONE_HOLD_UNTIL = time.time() + 600.0
    with STATE.lock:
        if STATE.busy:
            return {"held": True, "busy": True, "released": False}
    if not BT_SESSION.is_alive():
        return {"held": False, "busy": False, "released": False}
    STATE.add_log("手机要用手环，Mac 先放开" if for_phone else "放开手环，留给手机")
    BT_SESSION.disconnect()
    return {"held": True, "busy": False, "released": True}


def phone_mode_tick(now: float) -> None:
    """归手机时后台只做一件事：Mac 临时连着、又闲下来了，就放开。"""
    if BT_SESSION.is_alive() and not STATE.busy and BT_QUEUE.empty() and now - _LAST_OP_TS >= PHONE_MODE_IDLE_SEC:
        release_band()


def mac_info_for_phone() -> Dict[str, Any]:
    v, a = get_cached_vokie_status(), ASR_WORKER.status()
    return {"vokie": bool(v.get("available")), "vokieText": str(v.get("message") or ""), "pending": int(a.get("pending_count") or 0),
            "hold": str(a.get("hold_reason") or "")}


def bt_worker_loop() -> None:
    """运行在主线程：串行调度蓝牙长连接会话任务。"""
    global _LAST_OP_TS
    STATE.add_log("蓝牙常驻服务已就绪，等待界面指令...")
    while True:
        task = BT_QUEUE.get()
        op = task["op"]
        body = task["body"]
        try:
            BT_SESSION.execute(op, body)
        except Exception as e:
            STATE.add_log(f"操作失败: {e}")
            with STATE.lock:
                STATE.error = str(e)
                STATE.phase = "error"
        finally:
            _LAST_OP_TS = time.time()
            with STATE.lock:
                STATE.busy = False
            BT_QUEUE.task_done()
        if op == "sync" and band_is_phones():
            release_band()


def _ble_peek_subprocess() -> bool:
    """用独立短进程做 3.5 秒被动 BLE 广播探测，不影响主服务进程状态。"""
    exe = sys.executable
    try:
        res = subprocess.run(
            [exe, WORKER_SCRIPT, "--op", "ble_peek"],
            input=json.dumps({"mac": STORE.get_settings(mask_secret=False).get("band_mac") or "", "scan_seconds": 3.5}),
            capture_output=True,
            text=True,
            timeout=12,
            cwd=APP_DIR,
        )
        for line in (res.stdout or "").splitlines():
            if line.startswith("__EVT__:"):
                evt = json.loads(line[len("__EVT__:"):])
                if evt.get("type") == "result" and isinstance(evt.get("data"), dict):
                    return bool(evt["data"].get("present"))
    except Exception:
        pass
    return False


def auto_sync_watcher_loop() -> None:
    """后台守候线程（1、2 只在手环归 Mac 时做；归手机时 Mac 不主动碰手环）：
    1. 手环在线时每 15 分钟静默自动同步离线队列（防攒大文件，无弹窗不打扰）；
    2. 未连接且开启 auto_sync_on_discover 时，被动监听手环 BLE 广播并自动 100% 同步+转写；
    3. 每 30 分钟按周期自动检查要不要提炼日记的长期记忆。
    """
    last_auto_ts = 0.0
    last_mem_check_ts = 0.0
    while True:
        time.sleep(20.0)
        try:
            cfg = STORE.get_settings(mask_secret=False)
            now = time.time()

            # 0) 异常监控与 macOS 通知：转写队列卡住 > 1 小时 / 手环长时间未同步
            asr_st = ASR_WORKER.status()
            if asr_st.get("current") and float(asr_st.get("running_elapsed_sec") or 0.0) >= 3600.0:
                notify_queue_stuck(str(asr_st["current"]), int(float(asr_st["running_elapsed_sec"]) // 60))

            unsynced_limit_h = float(cfg.get("notify_unsynced_hours") or 12)
            cur_hour = time.localtime(now).tm_hour
            if unsynced_limit_h > 0 and 8 <= cur_hour <= 22:
                last_sync_ref = max(_LAST_SYNC_TS, PHONE.last_pull if PHONE else 0.0)
                if last_sync_ref <= 0:
                    # 服务刚启动时，以最近一条离线录音的 mtime 作为参考
                    try:
                        recs = STORE.sync_disk_recordings()
                        off_mtimes = [int(r.get("mtime") or 0) for r in recs if r.get("kind") in ("offline", "realtime") and not r.get("deleted")]
                        if off_mtimes:
                            last_sync_ref = float(max(off_mtimes))
                    except Exception:
                        pass
                if last_sync_ref > 0:
                    gap_h = (now - last_sync_ref) / 3600.0
                    if gap_h >= unsynced_limit_h:
                        notify_band_not_synced(gap_h, by_phone=band_is_phones(cfg))
            # 每 30 分钟检查一次要不要提炼长期记忆
            if cfg.get("diary_auto", True) and (now - last_mem_check_ts) >= 1800.0:
                last_mem_check_ts = now
                try:
                    mres = distill_memory(cfg, force=False, log_fn=STATE.add_log)
                    if mres.get("updated") and mres.get("date_str"):
                        STORE.save_settings({"diary_last_memory_date": mres["date_str"]})
                except Exception as e:
                    STATE.add_log(f"[日记] 提炼长期记忆失败: {e}")

            if band_is_phones(cfg):
                phone_mode_tick(now)
                continue

            # 1) 手环已连接在线：默认每 15 分钟静默同步一次，避免闪存积压超大单段
            if cfg.get("auto_sync_when_connected", True):
                interval_sec = float(cfg.get("auto_sync_interval_sec", 900) or 900)
                if (now - _LAST_SYNC_TS) >= interval_sec and (now - last_auto_ts) >= interval_sec:
                    trigger_online = False
                    with STATE.lock:
                        if STATE.bt_connected and not STATE.busy and BT_QUEUE.empty():
                            STATE.busy = True
                            STATE.abort_flag = False
                            STATE.error = ""
                            STATE.phase = "syncing"
                            STATE.action = "sync"
                            STATE.progress = {
                                "wire_bytes": 0,
                                "est_flash_bytes": 0,
                                "total_flash_bytes": 0,
                                "percent": 0.0,
                                "segment_index": 0,
                            }
                            trigger_online = True
                    if trigger_online:
                        last_auto_ts = time.time()
                        STATE.add_log("[后台静默同步] 手环在线定期检查离线队列...")
                        BT_QUEUE.put({"op": "sync", "body": {"mode": "full_consume", "retain_pct": 99, "loop_all": True}})
                        continue

            # 2) 手环未连接：开启 auto_sync_on_discover 后，外出回来扫到 BLE 广播自动连上同步
            if not cfg.get("auto_sync_on_discover", False):
                continue
            if (now - _LAST_BT_DONE_TS) < 120.0 or (now - last_auto_ts) < 120.0 or now < _PHONE_HOLD_UNTIL:
                continue
            with STATE.lock:
                if STATE.busy or STATE.bt_connected:
                    continue
            if not BT_QUEUE.empty():
                continue
            if not _ble_peek_subprocess():
                continue
            with STATE.lock:
                if STATE.busy or STATE.bt_connected:
                    continue
                STATE.busy = True
                STATE.abort_flag = False
                STATE.error = ""
                STATE.phase = "connecting"
                STATE.action = "sync"
                STATE.progress = {
                    "wire_bytes": 0,
                    "est_flash_bytes": 0,
                    "total_flash_bytes": 0,
                    "percent": 0.0,
                    "segment_index": 0,
                }
            last_auto_ts = time.time()
            STATE.add_log("[后台守候] 检测到手环 BLE 广播，自动开始 100% 离线同步...")
            BT_QUEUE.put({"op": "sync", "body": {"mode": "full_consume", "retain_pct": 99, "loop_all": True}})
        except Exception:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="XGIMI Memo Loop Web 控制台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if args.host not in ("0.0.0.0", "::"):
        ALLOWED_HOSTS.add(args.host)
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), ConsoleHandler)
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()
    watcher_thread = threading.Thread(target=auto_sync_watcher_loop, daemon=True)
    watcher_thread.start()
    threading.Thread(target=ASR_WORKER.resume_pending, daemon=True).start()
    try:
        from phone_sync import start_phone_sync

        def _phone_ingested() -> None:
            global _LAST_SYNC_TS
            _LAST_SYNC_TS = time.time()

        global PHONE
        PHONE = start_phone_sync(STORE, ASR_WORKER, STATE.add_log, args.port, on_ingest=_phone_ingested,
                                 release=lambda: release_band(for_phone=True), mac_info=mac_info_for_phone).sync
    except Exception as e:  # 手机同步起不来不能拖累网页和蓝牙
        STATE.add_log(f"[手机同步] 启动失败：{e}")
    print(f"Memo Loop Web 控制台已启动: http://{args.host}:{args.port}", flush=True)

    bt_worker_loop()


if __name__ == "__main__":
    main()
