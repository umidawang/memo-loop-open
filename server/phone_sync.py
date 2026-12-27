#!/usr/bin/env python3
"""给 iPhone「行动」App 用的同步入口。

手机从手环拉到录音后传到这里，按蓝牙同步同样的规则入库、去重、排队转写；手机再把纪要、收藏的声音取回去。
在一起时手机直连本机 8766 端口；出门走用户自己的 https 地址（例如 Cloudflare 隧道）转到同一个端口。
全程 TLS（自签证书，App 核对指纹）+ 256 位密钥。密钥和证书放在数据目录的 phone_sync/，不在代码里。
"""
import base64
import contextlib
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

import band_service
from ogg2caf import convert
import tabs
from config import HOME_DIR, env
from diary import get_diary_status

PORT = int(env("PHONE_PORT", "8766"))
PUBLIC_URL = env("PUBLIC_URL").rstrip("/")   # 出门也想同步时，填自己的 https 地址；不填就只在同一个网络里同步
TUNNEL_READY = env("TUNNEL_READY_URL")     # cloudflared 的健康检查地址，只用来在网页上显示通不通
KEY_DIR = os.path.join(HOME_DIR, "phone_sync")
MAX_BODY = 64 * 1024 * 1024


def ensure_keys(key_dir: str = KEY_DIR) -> Dict[str, Any]:
    """第一次运行时生成密钥和证书；返回手机要用的连接信息。"""
    os.makedirs(key_dir, mode=0o700, exist_ok=True)
    cert, key, conf = (os.path.join(key_dir, n) for n in ("cert.pem", "key.pem", "app.json"))
    if not (os.path.isfile(cert) and os.path.isfile(key)):
        subprocess.run(
            ["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
             "-subj", "/CN=memoloop-phone-sync", "-keyout", key, "-out", cert],
            check=True, capture_output=True,
        )
        os.chmod(key, 0o600)
    with open(cert, encoding="ascii") as f:
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(f.read())).hexdigest()
    try:
        with open(conf, encoding="utf-8") as f:
            token = json.load(f)["token"]
    except (OSError, ValueError, KeyError):
        token = secrets.token_urlsafe(32)
    data = {"token": token, "certSha256": pin, "port": PORT, "public": PUBLIC_URL,
            "host": (subprocess.run(["/usr/sbin/scutil", "--get", "LocalHostName"], capture_output=True, text=True).stdout.strip()
                     or socket.gethostname().split(".")[0]) + ".local"}
    fd = os.open(conf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return data


def lan_ips() -> List[str]:
    """本机在局域网/热点里的地址；跳过代理和 Tailscale 的虚拟网段。"""
    out = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True).stdout
    ips = re.findall(r"inet (\d+\.\d+\.\d+\.\d+) ", out)
    return [i for i in ips if re.match(r"(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)", i)]


class PhoneSync:
    def __init__(self, store: Any, asr: Any, log: Callable[[str], None], web_port: int, key_dir: str = KEY_DIR,
                 on_ingest: Callable[[], None] = lambda: None,
                 release: Callable[[], Dict[str, Any]] = lambda: {"held": False},
                 mac_info: Callable[[], Dict[str, Any]] = dict) -> None:
        self.store, self.asr, self.log, self.web_port, self.on_ingest = store, asr, log, web_port, on_ingest
        self.release, self.mac_info = release, mac_info
        self.conf = ensure_keys(key_dir)
        self.key_dir = key_dir
        self.lock = threading.Lock()
        self._memo = ("", b"")
        self.rev = 0                     # 手机带来新录音或改动就加一，网页据此刷新列表
        self._recent = (0.0, [])
        self._tunnel = (0.0, False)
        self.state_file = os.path.join(key_dir, "state.json")
        try:
            with open(self.state_file, encoding="utf-8") as f:
                self.seen: Dict[str, Any] = json.load(f)
        except (OSError, ValueError):
            self.seen = {}

    def link_code(self) -> str:
        """连接码：手机扫码或粘贴后就能连这台 Mac。里面有密钥，等于钥匙，只在本机网页上显示。"""
        raw = json.dumps({**self.conf, "lan": lan_ips()}, separators=(",", ":")).encode()
        return "memoloop://link?c=" + base64.urlsafe_b64encode(raw).decode().rstrip("=")

    # ---- 手机最近的情况，给网页看 ----

    def note(self, **kv: Any) -> None:
        with self.lock:
            self.seen.update(kv)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.seen, f, ensure_ascii=False)
            os.replace(tmp, self.state_file)

    def report(self, d: Dict[str, Any]) -> Dict[str, Any]:
        """手机每次同步完报一次：手环状态、最近一次拉取、手机上还剩什么。回给它 Mac 这边的识别情况。"""
        if not isinstance(d, dict):
            raise ValueError("格式不对")
        kv: Dict[str, Any] = {"app": str(d.get("app") or "")[:20], "wantLong": d.get("wantLong") is not False,
                              "keepOnBand": d.get("keepOnBand") is True}
        for k in ("waiting", "waitingSec", "onPhone", "fading", "kept"):
            kv[k] = max(0, int(d.get(k) or 0))
        band, pull = d.get("band"), d.get("pull")
        if isinstance(band, dict) and band.get("at"):
            kv["band"] = {k: band.get(k) for k in ("at", "battery", "charging", "longRecord", "recording", "storageFull", "quietFrom", "quietTo", "firmware")}
        if isinstance(pull, dict) and pull.get("at"):
            kv["pull"] = {"at": int(pull["at"]), "text": str(pull.get("text") or "")[:200]}
        lines = d.get("log")
        if isinstance(lines, list) and lines:      # 手机的连接日志，留着查问题，网页不显示
            with open(os.path.join(os.path.dirname(self.state_file), "phone_log.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(str(x)[:300] for x in lines[-200:]) + "\n")
        self.note(**kv)
        return self.mac_info()

    @property
    def want_long(self) -> bool:
        return self.seen.get("wantLong") is not False

    @property
    def last_pull(self) -> float:
        return float(max((self.seen.get("pull") or {}).get("at") or 0, self.seen.get("uploadAt") or 0))

    def tunnel_up(self) -> bool:
        now = time.time()
        if not TUNNEL_READY:
            return False
        if now - self._tunnel[0] > 20:
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(TUNNEL_READY, timeout=1) as r:
                    ok = json.loads(r.read()).get("readyConnections", 0) > 0
            except (OSError, ValueError):
                ok = False
            self._tunnel = (now, ok)
        return self._tunnel[1]

    def recent(self) -> List[Dict[str, Any]]:
        """最近从手机收到的录音，各走到哪一步"""
        now = time.time()
        if now - self._recent[0] < 2:
            return self._recent[1]
        got = [(int(m.get("created_at") or 0), n) for n, m in band_service.load_meta().items() if m.get("via") == "phone"]
        out, memo_at = [], float(self.seen.get("memoAt") or 0)
        got = sorted(got, reverse=True)[:60]
        rows: Dict[str, Dict[str, Any]] = {}
        if got:
            with self.store.lock, self.store._conn() as con:
                rows = {r["filename"]: dict(r) for r in con.execute(
                    "SELECT filename, title, start_ts, duration_sec, transcript_status, transcript_error, transcribed_at, starred, deleted "
                    f"FROM recordings WHERE filename IN ({','.join('?' * len(got))})", [n for _, n in got])}
        for at, name in got:
            r = rows.get(name)
            if not r or r["deleted"]:
                continue
            st = r.get("transcript_status") or "none"
            out.append({"name": name, "title": r.get("title") or "", "start": r.get("start_ts") or 0, "dur": r.get("duration_sec") or 0,
                        "at": at, "status": st, "starred": bool(r.get("starred")), "error": str(r.get("transcript_error") or "")[:120],
                        "back": st in ("done", "empty") and memo_at > float(r.get("transcribed_at") or 0) + 1})
        self._recent = (now, out)
        return out

    def warnings(self) -> List[Dict[str, str]]:
        b = self.seen.get("band") or {}
        if not b.get("at") or time.time() - float(b["at"]) > 24 * 3600:
            return []
        at, out = time.strftime("%H:%M", time.localtime(float(b["at"]))), []
        if b.get("storageFull"):
            out.append({"code": "storage_full", "level": "warn", "text": "手环存满了，录不进新的。在手机「行动」里点「拉取录音」。"})
        if b.get("longRecord") is False and self.want_long:
            out.append({"code": "long_record_off", "level": "warn", "text": f"手环的长录音是关着的（{at} 手机读到）。在手机「行动」的手环页再点一次「只试连接」。"})
        bat = b.get("battery")
        if isinstance(bat, (int, float)) and 0 <= bat <= 20 and not b.get("charging"):
            out.append({"code": "low_battery", "level": "warn", "text": f"手环电量偏低（{at} 时 {int(bat)}%），记得充电。"})
        return out

    def snapshot(self) -> Dict[str, Any]:
        rec = self.recent()
        day = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        today = [r for r in rec if r["at"] >= day]
        return {**self.seen, "rev": self.rev, "tunnel": self.tunnel_up(), "public": PUBLIC_URL.split("//")[-1], "tunnelKnown": bool(TUNNEL_READY), "recent": rec[:12],
                "today": len(today), "todaySec": sum(r["dur"] for r in today),
                "working": sum(r["status"] not in ("done", "empty", "error") for r in rec),
                "toReturn": sum(r["status"] in ("done", "empty") and not r["back"] for r in rec)}

    # ---- 手机要的全部内容 ----

    def payload(self) -> Dict[str, Any]:
        def read(p: str) -> str:
            try:
                with open(p, encoding="utf-8") as f:
                    return f.read()
            except (OSError, TypeError):
                return ""

        out = []
        for r in self.store.sync_disk_recordings():
            tl = r["timeline"] or {}
            out.append({
                "name": r["name"], "date": r["date_str"], "ts": r["start_ts"] or r["mtime"], "dur": r["duration_sec"],
                "kind": r["kind"], "audio": r["ogg_name"][:-4] + ".caf" if r["ogg_name"] else None,
                "title": r["title"], "category": r["category"], "tags": r["tags"], "summary": r["summary"],
                "status": r["transcript_status"], "text": r["transcript_text"],
                "todos": [{"text": t["text"], "done": t["done"]} for t in r["todos"]],
                "topics": [{"title": t["title"], "category": t["category"], "summary": t["summary"],
                            "start": t["start_sec"], "end": t["end_sec"], "dur": t["duration_sec"]} for t in r["topics"]],
                "segs": [{"s": s["startTime"], "e": s["endTime"], "t": s["text"], "p": s["speaker"]} for s in r["segments"]],
                "starred": r["starred"], "deleted": r["deleted"], "confirm": r["needs_confirm"],
                "levels": tl.get("levels") or [], "voiced": tl.get("voiced") or [], "voicedSec": tl.get("voiced_sec") or 0,
            })
        wd = get_diary_status(self.store.get_settings(mask_secret=False))
        return {
            "recordings": out,
            "digests": {d["date_str"]: d["digest"]["summary_md"] for d in self.store.list_daily_overview() if d["digest"]},
            "diary": read(wd["diary_path"]), "memory": read(wd["memory_path"]),
            "tabs": tabs.colors(), "own": tabs.names(), "diaryOn": wd["enabled"], "diaryName": wd["name"],
            "diaryDays": wd["total_diary_days"], "lastDiary": wd["last_diary_date"], "lastMemory": wd["last_memory_date"],
        }

    def memo(self) -> tuple:
        """(版本号, gzip 内容)。内容没变就不重复压缩，手机带着版本号来时也不重复下载。"""
        data = self.payload()
        tag = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]
        if self._memo[0] != tag:
            data["exportedAt"] = int(time.time())
            self._memo = (tag, gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), 6))
        return self._memo

    # ---- 收录音 ----

    def ingest(self, raw: bytes, q: Dict[str, str]) -> Dict[str, Any]:
        """返回 Mac 上的录音名。同一份重复传、或 Mac 上已有更完整的，都直接返回已有的那条。"""
        if hashlib.sha256(raw).hexdigest() != q.get("sha256"):
            raise ValueError("传输中数据损坏")
        live = q.get("live") == "1"
        frames = band_service.parse_wq_live_record(raw)[0] if live else band_service.parse_wq_offline_record(raw)[0]
        if not frames:
            raise ValueError("解不出声音")
        out = band_service.OUT_DIR
        with self.lock:
            tmp = os.path.join(out, f".phone_{q['sha256'][:12]}.tmp")
            with open(tmp, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            t0, t1, _ = band_service.extract_bin_timerange(tmp)
            start = int(q.get("start") or 0) or t0 or int(time.time())
            keep = q.get("keep") == "1"  # 手机只拉到约 99%，手环里留着一份给官方 App
            twins: Dict[str, int] = {}   # 同一段在 Mac 上已有的各份：名字 -> 字节数
            meta = band_service.load_meta()
            for name, m in meta.items():
                same_kind = name.startswith("live_") == live
                have = os.path.exists(os.path.join(out, str(m.get("bin_name") or "")))
                if same_kind and have and abs(int(m.get("start_ts") or 0) - start) <= 5:
                    twins[name] = int(m.get("wire_bytes") or 0)
            best = max(twins, key=twins.get, default=None)
            # 每次停的位置差一点点，别因为多几 KB 就重新识别一遍
            near = keep and best and not meta[best].get("incomplete") and twins[best] >= len(raw) * 0.97
            if best and (near or twins[best] >= len(raw)):
                os.remove(tmp)
                return {"name": best, "duplicate": True}
            older = [] if live else list(twins)
            complete = q.get("complete") != "0"
            stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(start))
            stem = f"{'live' if live else 'offline'}_{stamp}{'_keep99' if keep else '' if complete else '_partial'}"
            base, n = stem, 1
            while any(os.path.exists(os.path.join(out, base + e)) for e in (".bin", ".ogg", ".wav")):
                base, n = f"{stem}_{n}", n + 1
            path = os.path.join(out, base)
            os.replace(tmp, path + ".bin")
            ogg, wav, dur = band_service.write_ogg_and_wav(frames, path)
            if not wav:
                for e in (".bin", ".ogg"):
                    with contextlib.suppress(OSError):
                        os.remove(path + e)
                raise RuntimeError("Mac 解码失败，检查 ffmpeg")
            name = os.path.basename(wav)
            band_service.save_meta_entry(name, {
                "wav_name": name, "bin_name": base + ".bin", "ogg_name": os.path.basename(ogg),
                "mode": "live_vad" if live else "retain_99" if keep else ("full" if complete else "partial"),
                "retained_in_band": keep or not complete, "incomplete": not complete, "duration_sec": round(dur, 1),
                "wire_bytes": len(raw), "file_size": int(q.get("size") or 0) or len(raw),
                "start_ts": start, "end_ts": int(q.get("end") or 0) or t1, "superseded_names": older,
                "created_at": int(time.time()), "via": "phone",
            })
            self.store.sync_disk_recordings()
            olds = [r for r in (self.store.get_recording(o) for o in older) if r]
            if any(r["starred"] and not r["deleted"] for r in olds):
                self.store.update_recording(name, {"starred": True})     # 换成更完整的一份，收藏跟着走
            for o in older:
                self.store.update_recording(o, {"deleted": True})
        self.rev += 1
        self.note(uploadAt=int(time.time()))
        self.on_ingest()
        self.log(f"[手机同步] 收到 {name}（{dur / 60:.1f} 分钟）")
        if self.store.get_settings(mask_secret=False).get("auto_transcribe_after_sync", True):
            self.asr.enqueue([name], force=False)
        return {"name": name, "duplicate": False}

    # ---- 手机上的改动 ----

    def _web(self, path: str, body: Dict[str, Any]) -> None:
        """走网页同一个接口，改分类时的标注记录等逻辑保持一致"""
        req = urllib.request.Request(f"http://127.0.0.1:{self.web_port}{path}", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as r:
            r.read()

    def edits(self, items: Dict[str, Dict[str, Any]]) -> List[str]:
        done = []
        recs = {r["name"]: r for r in self.store.sync_disk_recordings()}
        for name, e in items.items():
            rec = recs.get(name)
            if rec:
                patch: Dict[str, Any] = {k: e[k] for k in ("title", "category", "starred") if e.get(k) is not None}
                if e.get("confirmed"):
                    patch["confirm_category"] = True
                if e.get("todos"):
                    patch["todos"] = [{**t, "done": bool(e["todos"].get(t["text"], t["done"]))} for t in rec["todos"]]
                if patch:
                    self._web("/api/recordings/update", {"name": name, **patch})
                if e.get("deleted") is not None and bool(e["deleted"]) != rec["deleted"]:
                    self._web("/api/recordings/delete" if e["deleted"] else "/api/recordings/restore", {"name": name})
            done.append(name)
        if done:
            self.rev += 1
        return done

    def caf(self, name: str) -> Optional[bytes]:
        """收藏或点播时要的声音：只换容器，不重新编码"""
        if not re.fullmatch(r"[\w\-]+\.caf", name):
            return None
        ogg = os.path.join(band_service.OUT_DIR, name[:-4] + ".ogg")
        if not os.path.isfile(ogg):
            return None
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.caf")
            convert(ogg, p)
            with open(p, "rb") as f:
                return f.read()


def make_handler(sync: PhoneSync) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "ms", ""

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send(self, code: int, body: bytes = b"", ctype: str = "application/json", **headers: str) -> None:
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: Any, code: int = 200) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode())

        def _run(self, method: str) -> None:
            url = urllib.parse.urlparse(self.path)
            given = self.headers.get("Authorization", "").encode()
            if not hmac.compare_digest(given, f"Bearer {sync.conf['token']}".encode()):
                self.close_connection = True   # 没有密钥的一律当这里什么都没有
                return self._send(404)
            q = dict(urllib.parse.parse_qsl(url.query))
            phone = "CFNetwork" in self.headers.get("User-Agent", "")    # 本机的导出、检查脚本不算手机
            if phone:
                sync.note(seenAt=int(time.time()), route="tunnel" if self.headers.get("Cf-Connecting-Ip") else "direct")
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    self.close_connection = True
                    return self._json({"error": "文件太大"}, 413)
                body = self.rfile.read(n) if n else b""
                route = (method, url.path)
                if route == ("GET", "/v1/hello"):
                    self._json({"ok": True, "lan": lan_ips()})
                elif route == ("GET", "/v1/memo"):
                    at = time.time()
                    tag, data = sync.memo()
                    if self.headers.get("If-None-Match", "").strip('W/"') == tag:
                        self._send(304, ETag=f'"{tag}"')
                    else:
                        self._send(200, data, ETag=f'"{tag}"', Content_Encoding="gzip")
                    if phone:
                        sync.note(memoAt=at)
                elif route == ("GET", "/v1/audio"):
                    data = sync.caf(q.get("name", ""))
                    self._send(200, data, "audio/x-caf") if data else self._json({"error": "Mac 上没有这段声音"}, 404)
                elif route == ("POST", "/v1/recordings"):
                    self._json(sync.ingest(body, q))
                elif route == ("POST", "/v1/status"):
                    self._json(sync.report(json.loads(body)))
                elif route == ("POST", "/v1/release-band"):
                    self._json(sync.release())
                elif route == ("POST", "/v1/edits"):
                    self._json({"applied": sync.edits(json.loads(body))})
                else:
                    self._send(404)
            except ValueError as e:
                self._json({"error": str(e)}, 422)
            except (ConnectionError, TimeoutError, ssl.SSLError):
                self.close_connection = True
            except Exception as e:
                sync.log(f"[手机同步] 出错：{e}")
                self._json({"error": str(e)}, 500)

        def do_GET(self) -> None:
            self._run("GET")

        def do_POST(self) -> None:
            self._run("POST")

    return Handler


class TLSServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr: tuple, handler: type, key_dir: str) -> None:
        super().__init__(addr, handler)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(os.path.join(key_dir, "cert.pem"), os.path.join(key_dir, "key.pem"))

    def get_request(self) -> tuple:
        # 握手留到各自的线程里做，有人连上不说话也不会卡住别人
        s, addr = self.socket.accept()
        s.settimeout(60)
        return self.ctx.wrap_socket(s, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass


def start_phone_sync(store: Any, asr: Any, log: Callable[[str], None], web_port: int,
                     host: str = "0.0.0.0", port: int = PORT, key_dir: str = KEY_DIR,
                     **hooks: Any) -> TLSServer:
    """hooks 见 PhoneSync：on_ingest、release、mac_info"""
    sync = PhoneSync(store, asr, log, web_port, key_dir, **hooks)
    server = TLSServer((host, port), make_handler(sync), key_dir)
    server.sync = sync
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"[手机同步] 已就绪，端口 {port}")
    return server
