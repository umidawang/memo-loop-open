#!/usr/bin/env python3
"""Memo Loop 本地应用层数据存储、Vokie 离线转写队列与规则/LLM 双引擎总结模块。"""
import contextlib
import datetime
import http.client
import json
import os
import queue
import re
import shlex
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import wave
from typing import Any, Callable, Dict, List, Optional, Tuple

from band_service import (
    OUT_DIR,
    analyze_wav_timeline,
    extract_bin_timerange,
    load_meta,
    load_waveform_cache,
    rebuild_wav_from_bin,
    save_waveform_cache,
)
from ai_engine import (
    DEFAULT_VERTEX_LOCATION,
    call_llm_json,
    decide_block,
    is_llm_configured,
)
import tabs
from config import HOME_DIR, env, which
from env_guard import notify_vokie_auth_expired, notify_vokie_blocked

DB_PATH = os.path.join(HOME_DIR, "memoloop.db")

VOKIE_BIN = which("vokie")
VOKIE_CLI_MJS = os.path.expanduser("~/.agents/skills/vokie-transcribe/bin/cli.mjs")
VOKIE_SERVICE_JSON = os.path.expanduser("~/.vokie/service.json")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "vokie_locale": "zh",
    "auto_transcribe_after_sync": True,
    "skip_silent_transcribe": True,
    # 手环一次只能连一台设备。phone：归手机 App，Mac 不主动去连；mac：Mac 自动连上并保持
    "band_owner": "phone",
    "auto_sync_on_discover": False,
    "auto_sync_when_connected": True,
    "auto_sync_interval_sec": 900,
    "auto_guard_long_record": True,
    "band_mac": "",  # 空着就按名字找已配对的手环
    "llm_provider": "local",  # local | vertex_ai | gemini | openai_compat
    "llm_base_url": "",
    "llm_api_key": "",
    "llm_model": "",
    "vertex_project": "",
    "vertex_location": DEFAULT_VERTEX_LOCATION,
    "decision_model_enabled": False,
    "decision_confidence_threshold": 0.72,
    "cleanup_wav_after_transcribe": True,
    "notify_unsynced_hours": 12,
    "gcs_bucket": "",
    "gcs_auto_sync": False,
    "custom_prompt": "",
    "diary_auto": True,
    "diary_memory_period_days": 4,
    "diary_last_memory_date": "",
}


def _local_date_str(ts: Optional[int]) -> str:
    if not ts or ts <= 0:
        return datetime.datetime.now().strftime("%Y-%m-%d")
    return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")


def _fmt_hhmm(ts: Optional[int]) -> str:
    if not ts or ts <= 0:
        return "--:--"
    return datetime.datetime.fromtimestamp(int(ts)).strftime("%H:%M")


def _fmt_dur(sec: float) -> str:
    s = max(0, int(sec or 0))
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m:02d}:{r:02d}"


def _mask_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}****{k[-4:]}"


def _json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


# =====================================================================
# SQLite Store
# =====================================================================

class MemoStore:
    def __init__(self, db_path: str = DB_PATH) -> None:
        self.db_path = db_path
        self.lock = threading.RLock()
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=15.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        return con

    def _init_db(self) -> None:
        with self.lock, self._conn() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS recordings (
                    filename TEXT PRIMARY KEY,
                    date_str TEXT NOT NULL,
                    start_ts INTEGER DEFAULT 0,
                    mtime INTEGER DEFAULT 0,
                    duration_sec REAL DEFAULT 0.0,
                    size_bytes INTEGER DEFAULT 0,
                    kind TEXT DEFAULT 'offline',
                    retained_in_band INTEGER DEFAULT 0,
                    title TEXT DEFAULT '',
                    category TEXT DEFAULT '未分类',
                    tags_json TEXT DEFAULT '[]',
                    summary TEXT DEFAULT '',
                    todos_json TEXT DEFAULT '[]',
                    starred INTEGER DEFAULT 0,
                    deleted INTEGER DEFAULT 0,
                    transcript_status TEXT DEFAULT 'none',
                    transcript_text TEXT DEFAULT '',
                    segments_json TEXT DEFAULT '[]',
                    transcript_error TEXT DEFAULT '',
                    transcribed_at INTEGER DEFAULT 0,
                    summary_source TEXT DEFAULT '',
                    updated_at INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS daily_digests (
                    date_str TEXT PRIMARY KEY,
                    summary_md TEXT DEFAULT '',
                    categories_json TEXT DEFAULT '{}',
                    highlights_json TEXT DEFAULT '[]',
                    todos_json TEXT DEFAULT '[]',
                    source TEXT DEFAULT 'local',
                    updated_at INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS decision_labels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL,
                    topic_index INTEGER DEFAULT -1,
                    old_category TEXT DEFAULT '',
                    new_category TEXT NOT NULL,
                    confidence REAL DEFAULT 0.0,
                    probs_json TEXT DEFAULT '{}',
                    text_snippet TEXT DEFAULT '',
                    created_at INTEGER NOT NULL
                );
                """
            )
            # 幂等字段迁移（话题切块 / Decision 1 置信度 / 待确认标记 / end_ts）
            existing_cols = {
                row["name"] for row in con.execute("PRAGMA table_info(recordings)")
            }
            migrations = [
                ("end_ts", "INTEGER DEFAULT 0"),
                ("topics_json", "TEXT DEFAULT '[]'"),
                ("decision_json", "TEXT DEFAULT '{}'"),
                ("needs_confirm", "INTEGER DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    con.execute(f"ALTER TABLE recordings ADD COLUMN {col_name} {col_def}")
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    # --- Settings ---
    def get_settings(self, mask_secret: bool = False) -> Dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        with self.lock, self._conn() as con:
            for row in con.execute("SELECT key, value_json FROM settings"):
                out[row["key"]] = _json_loads(row["value_json"], out.get(row["key"]))
        if mask_secret:
            raw_key = str(out.get("llm_api_key") or "")
            out["llm_api_key_masked"] = _mask_key(raw_key)
            out["has_api_key"] = bool(raw_key.strip())
            out["llm_api_key"] = ""
        return out

    def save_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        cur = self.get_settings(mask_secret=False)
        for k, v in patch.items():
            if k not in DEFAULT_SETTINGS:
                continue
            # 空字符串 api_key 不覆盖已有 key，除非显式传 clear_api_key=True
            if k == "llm_api_key" and (v is None or str(v).strip() == "") and not patch.get("clear_api_key"):
                continue
            cur[k] = v
        if patch.get("clear_api_key"):
            cur["llm_api_key"] = ""
        with self.lock, self._conn() as con:
            for k, v in cur.items():
                con.execute(
                    "INSERT INTO settings(key, value_json) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
        return self.get_settings(mask_secret=True)

    def rename_categories(self, names: Dict[str, str]) -> int:
        """用户给分类改了名，已有的录音和话题块跟着改（一次性替换，互换名字也对）。"""
        names = {a: b for a, b in names.items() if a and b and a != b}
        changed = 0
        if not names:
            return 0
        with self.lock, self._conn() as con:
            for r in con.execute("SELECT filename, category, topics_json, decision_json FROM recordings").fetchall():
                topics, dec = _json_loads(r["topics_json"], []), _json_loads(r["decision_json"], {})
                for x in [*topics, dec]:
                    if isinstance(x, dict) and x.get("category") in names:
                        x["category"] = names[x["category"]]
                new = (names.get(r["category"], r["category"]), json.dumps(topics, ensure_ascii=False), json.dumps(dec, ensure_ascii=False))
                if new[0] != r["category"] or _json_loads(r["topics_json"], []) != topics or _json_loads(r["decision_json"], {}) != dec:
                    con.execute("UPDATE recordings SET category=?, topics_json=?, decision_json=? WHERE filename=?", (*new, r["filename"]))
                    changed += 1
        return changed

    # --- Sync disk WAVs with SQLite + Timeline Cache ---
    def sync_disk_recordings(self) -> List[Dict[str, Any]]:
        meta = load_meta()
        wf_cache = load_waveform_cache()
        wf_dirty = False
        now_i = int(time.time())

        try:
            disk_wavs = sorted(n for n in os.listdir(OUT_DIR) if n.endswith(".wav"))
        except OSError:
            disk_wavs = []

        disk_set = set(disk_wavs)
        timelines: Dict[str, Any] = {}

        with self.lock, self._conn() as con:
            existing = {
                row["filename"]: dict(row)
                for row in con.execute("SELECT * FROM recordings")
            }

            # 清理磁盘上已经彻底不存在的音频记录（保留 imported_md；只要 .wav/.ogg/.bin 任一存在即保留）
            for fname, row in list(existing.items()):
                if row.get("kind") == "imported_md" or not fname.endswith(".wav"):
                    continue
                base = os.path.splitext(fname)[0]
                has_any_media = (
                    fname in disk_set
                    or os.path.exists(os.path.join(OUT_DIR, base + ".ogg"))
                    or os.path.exists(os.path.join(OUT_DIR, base + ".bin"))
                )
                if not has_any_media:
                    con.execute("DELETE FROM recordings WHERE filename=?", (fname,))
                    existing.pop(fname, None)

            for name in disk_wavs:
                full = os.path.join(OUT_DIR, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                mtime_int = int(st.st_mtime)
                size_bytes = st.st_size
                base = os.path.splitext(name)[0]
                bin_path = os.path.join(OUT_DIR, base + ".bin")
                m_entry = meta.get(name, {})

                row = existing.get(name)
                if row and row["size_bytes"] == size_bytes and row["mtime"] == mtime_int:
                    dur = float(row["duration_sec"] or 0.0)
                    start_ts = int(row["start_ts"] or 0)
                else:
                    dur = m_entry.get("duration_sec")
                    if dur is None:
                        try:
                            with contextlib.closing(wave.open(full, "rb")) as w:
                                dur = round(w.getnframes() / float(w.getframerate() or 16000), 1)
                        except Exception:
                            dur = 0.0
                    start_ts = m_entry.get("start_ts")
                    if start_ts is None:
                        start_ts, _, _ = extract_bin_timerange(bin_path)
                    start_ts = int(start_ts or 0)
                    date_str = _local_date_str(start_ts or mtime_int)
                    kind = "realtime" if (name.startswith("loop_") or name.startswith("vad_") or name.startswith("live_")) else "offline"
                    retained = 1 if (bool(m_entry.get("retained_in_band")) or ("_keep" in name)) else 0
                    if row is None:
                        con.execute(
                            """
                            INSERT INTO recordings(
                                filename, date_str, start_ts, mtime, duration_sec, size_bytes,
                                kind, retained_in_band, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (name, date_str, start_ts, mtime_int, float(dur or 0.0), size_bytes, kind, retained, now_i),
                        )
                    else:
                        con.execute(
                            """
                            UPDATE recordings
                            SET date_str=?, start_ts=?, mtime=?, duration_sec=?, size_bytes=?,
                                kind=?, retained_in_band=?, updated_at=?
                            WHERE filename=?
                            """,
                            (date_str, start_ts, mtime_int, float(dur or 0.0), size_bytes, kind, retained, now_i, name),
                        )

                cached_tl = wf_cache.get(name)
                if isinstance(cached_tl, dict) and cached_tl.get("size") == size_bytes and cached_tl.get("mtime") == mtime_int:
                    timelines[name] = cached_tl.get("data")
                else:
                    try:
                        tl = analyze_wav_timeline(full, bins=72)
                        wf_cache[name] = {"size": size_bytes, "mtime": mtime_int, "data": tl}
                        timelines[name] = tl
                        wf_dirty = True
                    except Exception:
                        timelines[name] = None

            rows = [dict(r) for r in con.execute("SELECT * FROM recordings")]

        if wf_dirty:
            save_waveform_cache(wf_cache)

        items: List[Dict[str, Any]] = []
        for r in rows:
            name = r["filename"]
            base = os.path.splitext(name)[0]
            wav_exists = os.path.exists(os.path.join(OUT_DIR, name)) if name.endswith(".wav") else False
            ogg_exists = os.path.exists(os.path.join(OUT_DIR, base + ".ogg"))
            bin_exists = os.path.exists(os.path.join(OUT_DIR, base + ".bin"))
            tl = timelines.get(name)
            if tl is None:
                cached_tl = wf_cache.get(name)
                if isinstance(cached_tl, dict):
                    tl = cached_tl.get("data")
            items.append({
                "name": name,
                "date_str": r["date_str"],
                "start_ts": r["start_ts"] or None,
                "end_ts": r["end_ts"] or None,
                "mtime": r["mtime"],
                "duration_sec": r["duration_sec"],
                "size_bytes": r["size_bytes"],
                "kind": r["kind"],
                "retained_in_band": bool(r["retained_in_band"]),
                "has_wav": wav_exists,
                "ogg_name": (base + ".ogg") if ogg_exists else None,
                "bin_name": (base + ".bin") if bin_exists else None,
                "play_name": (base + ".ogg") if (not wav_exists and ogg_exists) else name,
                "title": r["title"] or "",
                "category": tabs.normalize(r["category"] or "未分类"),
                "tags": _json_loads(r["tags_json"], []),
                "summary": r["summary"] or "",
                "todos": _json_loads(r["todos_json"], []),
                "topics": _json_loads(r["topics_json"], []),
                "decision": _json_loads(r["decision_json"], {}),
                "needs_confirm": bool(r["needs_confirm"]),
                "starred": bool(r["starred"]),
                "deleted": bool(r["deleted"]),
                "transcript_status": r["transcript_status"] or "none",
                "transcript_text": r["transcript_text"] or "",
                "segments": _json_loads(r["segments_json"], []),
                "transcript_error": r["transcript_error"] or "",
                "transcribed_at": r["transcribed_at"] or 0,
                "summary_source": r["summary_source"] or "",
                "timeline": tl,
            })

        items.sort(key=lambda x: (x["start_ts"] or x["mtime"], x["mtime"]), reverse=True)
        return items

    def get_recording(self, name: str) -> Optional[Dict[str, Any]]:
        for it in self.sync_disk_recordings():
            if it["name"] == name:
                return it
        return None

    def update_recording(self, name: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {
            "title", "category", "tags_json", "summary", "todos_json",
            "topics_json", "decision_json", "needs_confirm", "end_ts",
            "starred", "deleted", "transcript_status", "transcript_text",
            "segments_json", "transcript_error", "transcribed_at", "summary_source",
        }
        payload = {}
        for k, v in fields.items():
            if k == "tags":
                payload["tags_json"] = json.dumps(v if isinstance(v, list) else [], ensure_ascii=False)
            elif k == "todos":
                payload["todos_json"] = json.dumps(v if isinstance(v, list) else [], ensure_ascii=False)
            elif k == "segments":
                payload["segments_json"] = json.dumps(v if isinstance(v, list) else [], ensure_ascii=False)
            elif k == "topics":
                payload["topics_json"] = json.dumps(v if isinstance(v, list) else [], ensure_ascii=False)
            elif k == "decision":
                payload["decision_json"] = json.dumps(v if isinstance(v, dict) else {}, ensure_ascii=False)
            elif k in ("starred", "deleted", "needs_confirm"):
                payload[k] = 1 if v else 0
            elif k in allowed:
                payload[k] = v
        if not payload:
            return self.get_recording(name)
        payload["updated_at"] = int(time.time())
        cols = ", ".join(f"{k}=?" for k in payload.keys())
        vals = list(payload.values()) + [name]
        with self.lock, self._conn() as con:
            con.execute(f"UPDATE recordings SET {cols} WHERE filename=?", vals)
        return self.get_recording(name)

    def record_decision_label(
        self,
        filename: str,
        new_category: str,
        old_category: str = "",
        topic_index: int = -1,
        confidence: float = 0.0,
        probs: Optional[Dict[str, Any]] = None,
        text_snippet: str = "",
    ) -> None:
        """记录用户人工修正/确认的分类结果，积累 Decision Model 校准标注数据。"""
        with self.lock, self._conn() as con:
            con.execute(
                """
                INSERT INTO decision_labels(
                    filename, topic_index, old_category, new_category,
                    confidence, probs_json, text_snippet, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    filename,
                    int(topic_index),
                    str(old_category or ""),
                    str(new_category or ""),
                    float(confidence or 0.0),
                    json.dumps(probs or {}, ensure_ascii=False),
                    str(text_snippet or "")[:300],
                    int(time.time()),
                ),
            )

    def get_decision_label_count(self) -> int:
        with self.lock, self._conn() as con:
            return int(con.execute("SELECT COUNT(*) FROM decision_labels").fetchone()[0])

    def deduplicate_by_start_ts(self) -> Dict[str, Any]:
        """以 start_ts (±5s) 为唯一身份去重：同一段只保留最完整的一份，其余旧/短残片自动移入回收站。"""
        items = [it for it in self.sync_disk_recordings() if not it["deleted"]]
        by_ts: List[Tuple[int, List[Dict[str, Any]]]] = []
        for it in sorted(items, key=lambda x: int(x.get("start_ts") or 0)):
            st = int(it.get("start_ts") or 0)
            if st <= 1700000000 or it.get("kind") == "imported_md":
                continue
            placed = False
            for grp_st, grp in by_ts:
                if abs(st - grp_st) <= 5:
                    grp.append(it)
                    placed = True
                    break
            if not placed:
                by_ts.append((st, [it]))

        trashed: List[Dict[str, Any]] = []
        for _st, grp in by_ts:
            if len(grp) <= 1:
                continue
            # 按完整度排序：时长最长 > 文件最大 > 已转写 > 最新 mtime
            grp_sorted = sorted(
                grp,
                key=lambda x: (
                    float(x.get("duration_sec") or 0.0),
                    int(x.get("size_bytes") or 0),
                    1 if x.get("transcript_status") == "done" else 0,
                    int(x.get("mtime") or 0),
                ),
                reverse=True,
            )
            winner = grp_sorted[0]
            for loser in grp_sorted[1:]:
                self.update_recording(loser["name"], {"deleted": True})
                trashed.append({
                    "trashed": loser["name"],
                    "trashed_dur": loser.get("duration_sec"),
                    "kept": winner["name"],
                    "kept_dur": winner.get("duration_sec"),
                    "start_ts": winner.get("start_ts"),
                })
        return {"ok": True, "trashed_count": len(trashed), "details": trashed}

    def cleanup_wav_for_recording(self, name: str) -> Dict[str, Any]:
        """在 .bin 与 .ogg 均完好的前提下，安全删除已转写录音的 .wav 以节省磁盘空间（约 115MB/小时）。"""
        if not name.endswith(".wav"):
            return {"removed": False, "freed_bytes": 0}
        base = os.path.splitext(name)[0]
        wav_path = os.path.join(OUT_DIR, name)
        ogg_path = os.path.join(OUT_DIR, base + ".ogg")
        bin_path = os.path.join(OUT_DIR, base + ".bin")
        if not os.path.isfile(wav_path):
            return {"removed": False, "freed_bytes": 0}
        if not (os.path.isfile(bin_path) and os.path.isfile(ogg_path)):
            return {"removed": False, "freed_bytes": 0}
        # 确保删除前波形缓存已持久化
        wf = load_waveform_cache()
        if name not in wf:
            try:
                st = os.stat(wav_path)
                wf[name] = {"size": st.st_size, "mtime": int(st.st_mtime), "data": analyze_wav_timeline(wav_path, bins=72)}
                save_waveform_cache(wf)
            except Exception:
                pass
        try:
            sz = os.path.getsize(wav_path)
            os.remove(wav_path)
            return {"removed": True, "freed_bytes": sz}
        except OSError:
            return {"removed": False, "freed_bytes": 0}

    def cleanup_all_transcribed_wavs(self) -> Dict[str, Any]:
        """批量清理全部已完成转写（或静音跳过）且 .bin/.ogg 完好的历史 .wav 文件。"""
        items = self.sync_disk_recordings()
        removed_files = []
        freed = 0
        for it in items:
            if it.get("transcript_status") not in ("done", "empty"):
                continue
            if not it.get("has_wav"):
                continue
            res = self.cleanup_wav_for_recording(it["name"])
            if res.get("removed"):
                removed_files.append(it["name"])
                freed += int(res.get("freed_bytes") or 0)
        return {"ok": True, "removed_count": len(removed_files), "freed_bytes": freed, "removed_files": removed_files}

    def delete_recording(self, name: str, hard: bool = False) -> Dict[str, Any]:
        safe = os.path.basename(name)
        if not safe.endswith((".wav", ".md")):
            raise ValueError("无效的记录文件名")
        if not hard:
            rec = self.update_recording(safe, {"deleted": True})
            return {"ok": True, "hard": False, "name": safe, "recording": rec}

        base = os.path.splitext(safe)[0]
        removed_files = []
        if safe.endswith(".wav"):
            for ext in (".wav", ".ogg", ".bin"):
                p = os.path.join(OUT_DIR, base + ext)
                if os.path.exists(p):
                    os.remove(p)
                    removed_files.append(os.path.basename(p))
        with self.lock, self._conn() as con:
            con.execute("DELETE FROM recordings WHERE filename=?", (safe,))
        wf = load_waveform_cache()
        if safe in wf:
            wf.pop(safe, None)
            save_waveform_cache(wf)
        return {"ok": True, "hard": True, "name": safe, "removed_files": removed_files}

    def save_daily_digest(self, date_str: str, data: Dict[str, Any]) -> Dict[str, Any]:
        now_i = int(time.time())
        with self.lock, self._conn() as con:
            con.execute(
                """
                INSERT INTO daily_digests(date_str, summary_md, categories_json, highlights_json, todos_json, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date_str) DO UPDATE SET
                    summary_md=excluded.summary_md,
                    categories_json=excluded.categories_json,
                    highlights_json=excluded.highlights_json,
                    todos_json=excluded.todos_json,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (
                    date_str,
                    data.get("summary_md", ""),
                    json.dumps(data.get("categories", {}), ensure_ascii=False),
                    json.dumps(data.get("highlights", []), ensure_ascii=False),
                    json.dumps(data.get("todos", []), ensure_ascii=False),
                    data.get("source", "local"),
                    now_i,
                ),
            )
        return self.get_daily_digest(date_str)

    def get_daily_digest(self, date_str: str) -> Optional[Dict[str, Any]]:
        with self.lock, self._conn() as con:
            row = con.execute("SELECT * FROM daily_digests WHERE date_str=?", (date_str,)).fetchone()
        if not row:
            return None
        return {
            "date_str": row["date_str"],
            "summary_md": row["summary_md"] or "",
            "categories": _json_loads(row["categories_json"], {}),
            "highlights": _json_loads(row["highlights_json"], []),
            "todos": _json_loads(row["todos_json"], []),
            "source": row["source"] or "local",
            "updated_at": row["updated_at"] or 0,
        }

    def list_daily_overview(self) -> List[Dict[str, Any]]:
        items = [it for it in self.sync_disk_recordings() if not it["deleted"]]
        by_day: Dict[str, List[Dict[str, Any]]] = {}
        for it in items:
            by_day.setdefault(it["date_str"], []).append(it)

        with self.lock, self._conn() as con:
            digests = {
                r["date_str"]: {
                    "date_str": r["date_str"],
                    "summary_md": r["summary_md"] or "",
                    "categories": _json_loads(r["categories_json"], {}),
                    "highlights": _json_loads(r["highlights_json"], []),
                    "todos": _json_loads(r["todos_json"], []),
                    "source": r["source"] or "local",
                    "updated_at": r["updated_at"] or 0,
                }
                for r in con.execute("SELECT * FROM daily_digests")
            }

        out: List[Dict[str, Any]] = []
        for date_str in sorted(by_day.keys(), reverse=True):
            recs = sorted(by_day[date_str], key=lambda x: (x["start_ts"] or x["mtime"], x["mtime"]))
            total_dur = round(sum(float(x["duration_sec"] or 0.0) for x in recs), 1)
            voiced_sec = round(sum(float((x.get("timeline") or {}).get("voiced_sec") or 0.0) for x in recs), 1)
            transcribed_cnt = sum(1 for x in recs if x["transcript_status"] == "done")
            cat_counts: Dict[str, int] = {}
            cat_durations: Dict[str, float] = {}
            all_todos: List[Dict[str, Any]] = []
            for r in recs:
                cat = r["category"] or "未分类"
                cat_counts[cat] = cat_counts.get(cat, 0) + 1
                topics = r.get("topics") or []
                if topics:
                    for tb in topics:
                        tb_cat = tabs.normalize(str(tb.get("category") or cat))
                        tb_dur = max(1.0, float(tb.get("duration_sec") or 0.0))
                        cat_durations[tb_cat] = round(cat_durations.get(tb_cat, 0.0) + tb_dur, 1)
                else:
                    r_dur = max(30.0, float(r.get("duration_sec") or 0.0))
                    cat_durations[cat] = round(cat_durations.get(cat, 0.0) + r_dur, 1)
                for td in (r.get("todos") or []):
                    t_txt = td.get("text") if isinstance(td, dict) else str(td)
                    if t_txt:
                        all_todos.append({
                            "text": t_txt,
                            "done": bool(td.get("done")) if isinstance(td, dict) else False,
                            "source_name": r["name"],
                            "time": _fmt_hhmm(r["start_ts"] or r["mtime"]),
                        })

            digest = digests.get(date_str)
            if digest is None and transcribed_cnt > 0:
                digest = generate_daily_digest_local(date_str, recs)
            out.append({
                "date_str": date_str,
                "count": len(recs),
                "transcribed_count": transcribed_cnt,
                "total_duration_sec": total_dur,
                "voiced_sec": voiced_sec,
                "category_counts": cat_counts,
                "category_durations": cat_durations,
                "todos": all_todos,
                "digest": digest,
                "recordings": recs,
            })
        return out

    def search(self, query: str) -> List[Dict[str, Any]]:
        q = (query or "").strip().lower()
        if not q:
            return []
        hits: List[Dict[str, Any]] = []
        for it in self.sync_disk_recordings():
            if it["deleted"]:
                continue
            matched_segs = []
            for seg in (it.get("segments") or []):
                txt = str(seg.get("text") or "")
                if q in txt.lower():
                    matched_segs.append({
                        "startTime": float(seg.get("startTime") or 0.0),
                        "endTime": float(seg.get("endTime") or 0.0),
                        "text": txt,
                        "speaker": seg.get("speaker") or "",
                    })
            hay = " ".join([
                it["name"],
                it["title"],
                it["category"],
                it["summary"],
                " ".join(it.get("tags") or []),
                it["transcript_text"],
            ]).lower()
            if q in hay or matched_segs:
                hits.append({
                    "name": it["name"],
                    "date_str": it["date_str"],
                    "title": it["title"] or it["name"],
                    "category": it["category"],
                    "summary": it["summary"],
                    "duration_sec": it["duration_sec"],
                    "start_ts": it["start_ts"],
                    "matched_segments": matched_segs[:6],
                })
        return hits


# =====================================================================
# Vokie Local Transcription Adapter
# =====================================================================

def _vokie_cmd(extra_args: List[str]) -> List[str]:
    if VOKIE_BIN:
        return [VOKIE_BIN] + extra_args
    return ["node", VOKIE_CLI_MJS] + extra_args


def _asr_command(cmd: str, wav_path: str, locale: str, timeout_sec: int) -> Dict[str, Any]:
    """不用 Vokie 时，跑用户自己的识别程序：参数是 wav 路径和语言，往标准输出打一个 JSON。"""
    r = subprocess.run([*shlex.split(cmd), wav_path, locale], capture_output=True, text=True, timeout=timeout_sec)
    if r.returncode != 0:
        raise RuntimeError(f"识别程序出错：{(r.stderr or r.stdout).strip()[-300:]}")
    data = json.loads(r.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise RuntimeError('识别程序要输出 {"text": "...", "segments": [{"startTime": 0, "endTime": 1.5, "text": "..."}]}')
    return data


def check_vokie_status() -> Dict[str, Any]:
    """检测识别服务能不能用：自己的识别程序，或者本机 Vokie。"""
    cmd = env("ASR_COMMAND")
    if cmd:
        ok = bool(which(shlex.split(cmd)[0]))
        return {"available": ok, "message": "用自己的识别程序" if ok else f"找不到识别程序：{shlex.split(cmd)[0]}"}
    if not os.path.exists(VOKIE_SERVICE_JSON):
        return {"available": False, "message": "未检测到 Vokie 转写技能配置，请在 Vokie 设置 → Skills 中启用"}
    try:
        with open(VOKIE_SERVICE_JSON, "r", encoding="utf-8") as f:
            svc = json.load(f)
        port = int(svc.get("port") or 0)
    except Exception as e:
        return {"available": False, "message": f"读取 ~/.vokie/service.json 失败: {e}"}
    if port <= 0:
        return {"available": False, "message": "Vokie 服务端口无效"}
    # 优先直接请求本地 HTTP 健康检查（毫秒级，避免后台 QoS 下拉起 Electron CLI 超过 5 秒超时）
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/asr/health", method="GET")
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
                if isinstance(payload, dict) and payload.get("ok"):
                    ver = payload.get("version") or "?"
                    return {"available": True, "port": port, "message": f"✓ vokie-skill running on 127.0.0.1:{port} (v{ver})"}
    except Exception:
        pass
    try:
        res = subprocess.run(_vokie_cmd(["status"]), capture_output=True, text=True, timeout=8)
        out = (res.stdout + "\n" + res.stderr).strip()
        if res.returncode == 0:
            return {"available": True, "port": port, "message": out or f"Vokie 运行中 (127.0.0.1:{port})"}
        return {"available": False, "port": port, "message": out or "Vokie 桌面端未运行"}
    except Exception as e:
        return {"available": False, "port": port, "message": f"无法调用 Vokie CLI: {e}"}


def _read_vokie_port() -> int:
    try:
        with open(VOKIE_SERVICE_JSON, "r", encoding="utf-8") as f:
            svc = json.load(f)
        return int(svc.get("port") or 0)
    except Exception:
        return 0


class VokieRetryLater(RuntimeError):
    """Vokie 暂时转不了（不是录音本身的问题），录音应留在队列里稍后再试。"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


VOKIE_HOLD_REASONS = {
    "busy": "Vokie 一直在忙",
    "offline": "连不上 Vokie（可能没打开）",
    "auth": "Vokie 需要重新登录",
    "network": "Vokie 连不上云端识别",
    "timeout": "Vokie 转写超时",
    "exec": "Vokie 云端识别出错",
}


def classify_vokie_error(err: Any) -> str:
    """把 Vokie 报错归类；返回空串表示不属于「稍后再试」的错误。"""
    low = str(err).lower()
    if "busy" in low or "another transcription" in low:
        return "busy"
    if "asr_auth_required" in low or "login is requ" in low:
        return "auth"
    if any(k in low for k in ("asr_network_failed", "http 502", "http 503", "file_channel_unavailable")):
        return "network"
    if any(k in low for k in ("无法连接本机 vokie", "未运行", "cannot reach")):
        return "offline"
    if "超时" in low or "timed out" in low:
        return "timeout"
    if "asr_exec_failed" in low:
        return "exec"
    return ""


def vokie_timeout_sec(duration_sec: Any) -> int:
    """单条转写上限：10 分钟起步，按录音时长的 1.5 倍放宽，最多 1 小时。"""
    try:
        dur = max(0.0, float(duration_sec or 0.0))
    except (TypeError, ValueError):
        dur = 0.0
    return int(min(3600.0, 600.0 + dur * 1.5))


def _vokie_http_transcribe(port: int, audio_path: str, locale: str = "zh", timeout_sec: int = 600) -> Dict[str, Any]:
    """直连本机 Vokie HTTP 接口执行离线转写（绕过 Node CLI 默认 300 秒 headersTimeout 限制）。"""
    url = f"http://127.0.0.1:{port}/v1/asr/offline2pass"
    payload = json.dumps({
        "inputPath": os.path.abspath(audio_path),
        "locale": locale or "zh",
        "source": "skill",
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        code = ""
        msg = ""
        try:
            ej = json.loads(err_body)
            code = str(ej.get("error") or ej.get("code") or "")
            msg = str(ej.get("message") or ej.get("detail") or "")
        except Exception:
            msg = err_body[:240]
        detail = f"{code} — {msg}".strip(" —") if (code or msg) else f"HTTP {e.code}"
        raise RuntimeError(f"Vokie 转写失败 (HTTP {e.code}): {detail}")
    except urllib.error.URLError as e:
        reason = str(getattr(e, "reason", e))
        low = reason.lower()
        if "timed out" in low or "timeout" in low:
            raise RuntimeError(f"Vokie 转写超时（超过 {timeout_sec} 秒），云端识别耗时过长，请稍后重试。")
        raise RuntimeError(f"无法连接本机 Vokie 服务 (127.0.0.1:{port}): {reason}")
    except TimeoutError:
        raise RuntimeError(f"Vokie 转写超时（超过 {timeout_sec} 秒），请稍后重试。")
    except (ConnectionError, http.client.HTTPException) as e:
        raise RuntimeError(f"无法连接本机 Vokie 服务 (127.0.0.1:{port}): 转写中途断开 {e}")

    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(f"Vokie 返回格式异常: {str(data)[:200]}")
    return data


def transcribe_with_vokie(
    wav_path: str,
    locale: str = "zh",
    log_fn: Optional[Callable[[str], None]] = None,
    duration_sec: float = 0.0,
) -> Dict[str, Any]:
    """调用本机 Vokie 离线转写（优先直连本地 HTTP，支持 BUSY/503/502 自动退避重试），返回 text 与带时间戳的 segments。

    短重试仍不行、且属于忙/断网/没开/掉登录/超时这类情况时抛 VokieRetryLater，由队列留着稍后再试。
    """
    timeout_sec = vokie_timeout_sec(duration_sec)
    if not os.path.exists(wav_path):
        raise FileNotFoundError(f"音频文件不存在: {wav_path}")

    port = _read_vokie_port()
    max_attempts = 4
    last_err: Optional[Exception] = None
    data: Optional[Dict[str, Any]] = None

    for attempt in range(1, max_attempts + 1):
        try:
            if env("ASR_COMMAND"):
                data = _asr_command(env("ASR_COMMAND"), wav_path, locale or "zh", timeout_sec)
            elif port > 0:
                data = _vokie_http_transcribe(port, wav_path, locale=locale or "zh", timeout_sec=timeout_sec)
            else:
                cmd = _vokie_cmd(["transcribe", wav_path, "--locale", locale or "zh", "--json"])
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
                stdout = (res.stdout or "").strip()
                stderr = (res.stderr or "").strip()
                if res.returncode != 0:
                    msg = stderr or stdout or f"vokie exited with code {res.returncode}"
                    if "Cannot reach" in msg or "not running" in msg:
                        raise RuntimeError("本机 Vokie 桌面端未运行或转写请求超时，请检查 Vokie 后重试。")
                    raise RuntimeError(f"Vokie 转写失败: {msg}")
                parsed = None
                for line in reversed(stdout.splitlines()):
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            parsed = json.loads(line)
                            break
                        except json.JSONDecodeError:
                            pass
                if not isinstance(parsed, dict) or not parsed.get("ok"):
                    raise RuntimeError(f"Vokie 返回格式异常: {stdout[:200]}")
                data = parsed
            break
        except Exception as e:
            last_err = e
            err_s = str(e)
            low = err_s.lower()
            is_busy = "busy" in low or "another transcription" in low
            is_transient = (
                is_busy
                or "http 503" in low
                or "http 502" in low
                or "file_channel_unavailable" in low
                or "asr_network_failed" in low
            )
            if not is_transient or attempt >= max_attempts:
                kind = classify_vokie_error(err_s)
                if kind:
                    raise VokieRetryLater(kind, err_s) from e
                raise
            wait_sec = (15, 30, 45)[min(attempt - 1, 2)] if is_busy else (8, 20, 35)[min(attempt - 1, 2)]
            if log_fn:
                log_fn(f"[Vokie 重试] 遇到瞬时错误（{err_s[:90]}），{wait_sec} 秒后第 {attempt}/{max_attempts - 1} 次重试...")
            time.sleep(wait_sec)

    if not isinstance(data, dict):
        raise last_err or RuntimeError("Vokie 转写失败")
    raw_segs = data.get("segments") or []
    segs = []
    for s in raw_segs:
        txt = str(s.get("text") or "").strip()
        if not txt:
            continue
        segs.append({
            "startTime": round(float(s.get("startTime") or 0.0), 2),
            "endTime": round(float(s.get("endTime") or 0.0), 2),
            "text": txt,
            "speaker": str(s.get("speaker") or ""),
        })
    return {
        "text": str(data.get("text") or "").strip(),
        "segments": segs,
        "elapsed_ms": int(data.get("elapsedMs") or 0),
    }


# =====================================================================
# Local Rules Summarizer & Classifier + Optional LLM API Engine
# =====================================================================

TODO_PATTERN = re.compile(
    r"(?:记得|别忘了|需要|得|要|安排|准备|待会|回头|明天|今晚|下周|顺便|确认|联系|发给|提交|整理|买)[^。！？!?；;\n]{2,36}"
)


def _split_sentences(text: str) -> List[str]:
    parts = re.split(r"[。！？!?；;\n]+", text or "")
    return [p.strip(" ，,、") for p in parts if len(p.strip(" ，,、")) >= 2]


def summarize_recording_local(rec: Dict[str, Any], text: str, segments: List[Dict[str, Any]]) -> Dict[str, Any]:
    clean = (text or "").strip()
    if not clean:
        return {
            "title": "静音或无有效语音",
            "category": tabs.SILENT,
            "tags": ["无语音"],
            "summary": "该段录音未识别到清晰人声内容。",
            "todos": [],
            "source": "local",
        }

    # 1. 分类打分
    words = {c["name"]: c["keywords"] for c in tabs.load()["categories"]}
    scores: Dict[str, int] = {k: 0 for k in words}
    matched_tags: List[str] = []
    for cat, kws in words.items():
        for kw in kws:
            if kw in clean:
                scores[cat] += 2
                if kw not in matched_tags and len(kw) >= 2:
                    matched_tags.append(kw)

    speakers = sorted({s.get("speaker") for s in segments if s.get("speaker")})
    best_cat = max(scores.items(), key=lambda kv: kv[1])
    category = best_cat[0] if best_cat[1] > 0 else tabs.fallback()

    # 2. 提取待办
    todos: List[Dict[str, Any]] = []
    seen_todo = set()
    for m in TODO_PATTERN.findall(clean):
        item = m.strip(" ，,、的了呢啊呀吧")
        if len(item) >= 4 and item not in seen_todo:
            seen_todo.add(item)
            todos.append({"text": item, "done": False})
        if len(todos) >= 5:
            break

    # 3. 自动标题与精炼摘要
    sents = _split_sentences(clean)
    first_sent = sents[0] if sents else clean
    title = first_sent[:22] + ("…" if len(first_sent) > 22 else "")

    if len(clean) <= 95:
        summary = clean
    else:
        picked = sents[:2]
        if len(sents) > 3 and sents[-1] not in picked:
            picked.append(sents[-1])
        summary = "；".join(picked)[:180]
        if len(summary) >= 180:
            summary += "…"
    if len(speakers) >= 2:
        summary = f"（含 {len(speakers)} 位说话人）" + summary

    tags = matched_tags[:4] or [category]
    return {
        "title": title,
        "category": category,
        "tags": tags,
        "summary": summary,
        "todos": todos,
        "source": "local",
    }


def generate_daily_digest_local(date_str: str, recs: List[Dict[str, Any]]) -> Dict[str, Any]:
    valid = [r for r in recs if not r.get("deleted") and r.get("transcript_status") == "done" and r.get("transcript_text")]
    media_recs = [r for r in valid if r.get("category") == tabs.MEDIA]
    real_valid = [r for r in valid if r.get("category") != tabs.MEDIA]
    cat_counts: Dict[str, int] = {}
    highlights: List[Dict[str, Any]] = []
    todos: List[Dict[str, Any]] = []
    seen_todos = set()

    for r in real_valid:
        cat = r.get("category") or "未分类"
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        t_str = _fmt_hhmm(r.get("start_ts") or r.get("mtime"))
        highlights.append({
            "time": t_str,
            "name": r["name"],
            "category": cat,
            "title": r.get("title") or r["name"],
            "summary": r.get("summary") or (r.get("transcript_text") or "")[:90],
        })
        for td in (r.get("todos") or []):
            txt = td.get("text") if isinstance(td, dict) else str(td)
            if txt and txt not in seen_todos:
                seen_todos.add(txt)
                todos.append({
                    "text": txt,
                    "done": bool(td.get("done")) if isinstance(td, dict) else False,
                    "source_name": r["name"],
                    "time": t_str,
                })
    if media_recs:
        cat_counts[tabs.MEDIA] = len(media_recs)

    total_dur = sum(float(r.get("duration_sec") or 0.0) for r in recs if not r.get("deleted"))
    lines = [f"### {date_str} 每日记录汇总（本地规则）"]
    if not valid:
        lines.append("当天尚无已转写的有效语音内容。点击「一键转写全部」即可自动生成记录与总结。")
    else:
        cat_desc = "、".join(f"{k} {v} 条" for k, v in sorted(cat_counts.items(), key=lambda x: -x[1]))
        lines.append(f"共收录 {len(real_valid)} 段真人语音（另自动识别 {len(media_recs)} 段外放视频/音频，总时长 {_fmt_dur(total_dur)}），主要分布：{cat_desc}。")
        if highlights:
            lines.append("")
            lines.append("**时间轴要点：**")
            for h in highlights[:12]:
                lines.append(f"- `{h['time']}` [{h['category']}] **{h['title']}**：{h['summary']}")
        if media_recs:
            lines.append("")
            lines.append("**刷到的视频 / 外放音频（已自动跳过详情）：**")
            for mr in media_recs[:8]:
                t_str = _fmt_hhmm(mr.get("start_ts") or mr.get("mtime"))
                lines.append(f"- `{t_str}` {mr.get('summary') or mr.get('title') or '外放短视频'}")
        if todos:
            lines.append("")
            lines.append("**提取待办：**")
            for td in todos[:10]:
                lines.append(f"- [ ] {td['text']}（{td['time']}）")

    return {
        "date_str": date_str,
        "summary_md": "\n".join(lines),
        "categories": cat_counts,
        "highlights": highlights,
        "todos": todos,
        "source": "local",
        "updated_at": int(time.time()),
    }


def segment_long_recording_topics(
    segments: List[Dict[str, Any]],
    duration_sec: float,
    settings: Dict[str, Any],
    audio_hint: str = "",
) -> List[Dict[str, Any]]:
    """将长录音（含 Vokie 带时间戳分句）按话题切分为多个带时间范围的话题块，并用 Decision 1 逐块分类。"""
    if not segments or len(segments) < 6 or not is_llm_configured(settings):
        return []

    # 拼装带时间标记的分句（控制 token 长度）
    lines: List[str] = []
    for idx, s in enumerate(segments):
        st = float(s.get("startTime") or 0.0)
        et = float(s.get("endTime") or st)
        txt = str(s.get("text") or "").strip()
        if txt:
            lines.append(f"[{idx} | {st:.1f}s-{et:.1f}s] {txt}")
    if len(lines) < 6:
        return []

    transcript_with_ts = "\n".join(lines)[:18000]
    sys_prompt = (
        "你是语音话题切分助手。输入是一段带序号和秒级时间戳的随身录音转写。\n"
        "如果录音里明显切换了不同主题/场景（例如先聊工作、再聊晚饭、再看手机外放视频），请将其切分为 1~6 个连续且不重叠的话题块；"
        "如果整段都在聊同一件事，只输出 1 个话题块即可。\n"
        '请输出严格 JSON：{"topics": [{"start_idx": 0, "end_idx": 12, "title": "简短中文话题标题(<=16字)", "summary": "1~2句简炼总结"}]}\n'
        "要求：start_idx / end_idx 必须是输入中出现的整数序号（闭区间），覆盖主要有效内容。"
    )
    try:
        res = call_llm_json(settings, sys_prompt, transcript_with_ts, timeout=50)
        raw_topics = res.get("topics") or []
    except Exception:
        return []

    if not isinstance(raw_topics, list) or not raw_topics:
        return []

    n_segs = len(segments)
    thresh = float(settings.get("decision_confidence_threshold") or 0.72)
    out_topics: List[Dict[str, Any]] = []
    for tb in raw_topics[:6]:
        if not isinstance(tb, dict):
            continue
        si = max(0, min(n_segs - 1, int(tb.get("start_idx", 0))))
        ei = max(si, min(n_segs - 1, int(tb.get("end_idx", n_segs - 1))))
        slice_segs = segments[si : ei + 1]
        block_text = " ".join(str(s.get("text") or "").strip() for s in slice_segs if s.get("text")).strip()
        if not block_text:
            continue
        s_sec = round(float(slice_segs[0].get("startTime") or 0.0), 1)
        e_sec = round(float(slice_segs[-1].get("endTime") or s_sec), 1)
        dur = round(max(1.0, e_sec - s_sec), 1)

        dec = decide_block(block_text, audio_hint=audio_hint, settings=settings, confidence_threshold=thresh)
        if dec:
            cat = tabs.normalize(dec["category"])
            conf = dec["confidence"]
            probs = dec["probabilities"]
            is_media_p = dec["is_media_prob"]
            has_todo_p = dec["has_todo_prob"]
            is_diary_p = dec["is_diary_prob"]
            needs_confirm = bool(dec["needs_confirm"])
        else:
            cat = tabs.fallback()
            conf = 0.0
            probs = {}
            is_media_p = 0.0
            has_todo_p = 0.0
            is_diary_p = 0.0
            needs_confirm = False

        out_topics.append({
            "start_sec": s_sec,
            "end_sec": e_sec,
            "duration_sec": dur,
            "title": str(tb.get("title") or "")[:24] or f"{cat}片段",
            "summary": str(tb.get("summary") or "")[:200],
            "category": cat,
            "confidence": conf,
            "probabilities": probs,
            "is_media_prob": is_media_p,
            "has_todo_prob": has_todo_p,
            "is_diary_prob": is_diary_p,
            "needs_confirm": needs_confirm,
            "text_excerpt": block_text[:200],
        })

    return out_topics


def summarize_recording(rec: Dict[str, Any], text: str, segments: List[Dict[str, Any]], settings: Dict[str, Any]) -> Dict[str, Any]:
    local_res = summarize_recording_local(rec, text, segments)
    local_res.setdefault("topics", [])
    local_res.setdefault("decision", {})
    local_res.setdefault("needs_confirm", False)
    if not (text or "").strip():
        return local_res

    # 1. 三层声学 + 本人声纹外放检测（若 .wav 存在）
    audio_info: Dict[str, Any] = {}
    try:
        from media_detector import analyze_audio_media_and_voice
        wav_path = os.path.join(OUT_DIR, rec.get("name", ""))
        if os.path.isfile(wav_path):
            audio_info = analyze_audio_media_and_voice(wav_path, segments=segments, text=text)
    except Exception:
        audio_info = {}

    audio_hint = str(audio_info.get("hint") or "")
    thresh = float(settings.get("decision_confidence_threshold") or 0.72)

    if audio_info.get("is_media_likely"):
        snippet = re.sub(r"\s+", " ", text).strip()[:28]
        local_res = {
            "title": f"外放视频：{snippet[:14]}" if snippet else "媒体外放/刷视频",
            "category": tabs.MEDIA,
            "tags": [tabs.MEDIA, "已跳过详情"],
            "summary": f"检测到疑似手机外放/刷视频（{audio_info.get('verdict', '外放')}），大致涉及「{snippet}……」，已跳过详细总结。",
            "todos": [],
            "topics": [],
            "decision": {},
            "needs_confirm": False,
            "source": "local",
        }

    # 2. 长录音话题切分 + Gemini Decision 1 封闭决策
    dur_sec = float(rec.get("duration_sec") or 0.0)
    topics: List[Dict[str, Any]] = []
    decision: Dict[str, Any] = {}
    needs_confirm = False

    is_long = bool(segments) and len(segments) >= 8 and (dur_sec >= 180.0 or len(text) >= 450)
    if is_long and is_llm_configured(settings):
        topics = segment_long_recording_topics(segments, dur_sec, settings, audio_hint=audio_hint)

    if topics:
        # 汇总话题块决策：主分类按非外放块总时长优先，否则按总时长最长块
        dur_by_cat: Dict[str, float] = {}
        max_todo_p = 0.0
        max_diary_p = 0.0
        weighted_media = 0.0
        tot_dur = 0.0
        for tb in topics:
            c = tb["category"]
            d = float(tb.get("duration_sec") or 1.0)
            dur_by_cat[c] = dur_by_cat.get(c, 0.0) + d
            max_todo_p = max(max_todo_p, float(tb.get("has_todo_prob") or 0.0))
            max_diary_p = max(max_diary_p, float(tb.get("is_diary_prob") or 0.0))
            weighted_media += float(tb.get("is_media_prob") or 0.0) * d
            tot_dur += d
            if tb.get("needs_confirm") and d >= 20.0:
                needs_confirm = True

        non_media_cats = {k: v for k, v in dur_by_cat.items() if k != tabs.MEDIA}
        if non_media_cats:
            dom_cat = max(non_media_cats.items(), key=lambda kv: kv[1])[0]
        else:
            dom_cat = tabs.MEDIA
        dom_blocks = [tb for tb in topics if tb["category"] == dom_cat]
        dom_conf = max((float(tb.get("confidence") or 0.0) for tb in dom_blocks), default=0.0)
        decision = {
            "model": "gemini-decision-1",
            "category": dom_cat,
            "confidence": round(dom_conf, 4),
            "probabilities": dom_blocks[0].get("probabilities") if dom_blocks else {},
            "is_media_prob": round(weighted_media / max(1.0, tot_dur), 4),
            "has_todo_prob": round(max_todo_p, 4),
            "is_diary_prob": round(max_diary_p, 4),
            "needs_confirm": needs_confirm or (dom_conf < thresh),
            "topic_count": len(topics),
        }
        needs_confirm = bool(decision["needs_confirm"])
    else:
        dec = decide_block(text, audio_hint=audio_hint, settings=settings, confidence_threshold=thresh)
        if dec:
            decision = dec
            needs_confirm = bool(dec.get("needs_confirm"))

    if not is_llm_configured(settings):
        # 即使未配置生成 LLM，如果 Decision 1 可用也回填分类/待确认/待办过滤
        if decision:
            local_res["category"] = tabs.normalize(decision["category"])
            local_res["decision"] = decision
            local_res["needs_confirm"] = needs_confirm
            if decision["category"] == tabs.MEDIA or float(decision.get("has_todo_prob") or 0.0) < 0.55:
                local_res["todos"] = []
        return local_res

    # 3. 使用 Vertex AI (gemini-3.8-flash) 生成高质量标题、摘要、标签及（仅当有待办时）精炼待办
    allow_todos = True
    if decision:
        if decision.get("category") == tabs.MEDIA or float(decision.get("has_todo_prob") or 0.0) < 0.55:
            allow_todos = False
    elif audio_info.get("is_media_likely"):
        allow_todos = False

    todo_rule = (
        "todos：仅提取说话人本人明确要后续执行的具体可执行待办事项（最多 3 条，简短动宾短语）；"
        "不要把闲聊、感慨、随口一提或别人的事当成待办，没有明确待办请务必返回空数组 []！"
        if allow_todos
        else "todos：决策模型判定本段无明确个人待办，请直接返回空数组 []。"
    )

    sys_prompt = (
        "你是用户的个人随身录音整理助手。请根据语音转写文本、决策模型判断与声学/声纹分析，输出严格 JSON，包含字段：\n"
        '1. title：不超过20字的精炼中文主题标题（概括核心事件，绝不要直接照抄第一句口语如“哎你来啦”）；\n'
        "2. category：只能从下面选一项，原样照抄名字：\n"
        + "".join(f"   - {k}：{v}\n" for k, v in tabs.criteria().items()) +
        "3. tags：2~4个简短中文标签数组；\n"
        "4. summary：2~3句精炼中文摘要（如包含多个话题，简明串联）；\n"
        f"5. {todo_rule}\n"
        "特别规则：若判定为媒体外放，category 必须为 \"媒体外放\"，todos 为 []，summary 只用一句话简短写「看/听了一段关于 XX 的视频/音频（已跳过详情）」。"
    )
    if settings.get("custom_prompt"):
        sys_prompt += "\n额外要求：" + str(settings["custom_prompt"])

    hint_parts = []
    if audio_hint:
        hint_parts.append(f"声学与本人声纹分析：{audio_hint}")
    if decision:
        hint_parts.append(
            f"Decision 1 评估：推荐分类={decision.get('category')} (置信度 {decision.get('confidence', 0):.0%})，"
            f"外放概率={decision.get('is_media_prob', 0):.0%}，含待办概率={decision.get('has_todo_prob', 0):.0%}，"
            f"进日记概率={decision.get('is_diary_prob', 0):.0%}"
        )
    if topics:
        t_lines = [f"- [{_fmt_dur(tb['start_sec'])}-{_fmt_dur(tb['end_sec'])}] [{tb['category']}] {tb['title']}：{tb['summary']}" for tb in topics]
        hint_parts.append("已切分话题块：\n" + "\n".join(t_lines))

    prefix = ("\n".join(hint_parts) + "\n\n") if hint_parts else ""
    try:
        j = call_llm_json(settings, sys_prompt, f"{prefix}录音转写内容：\n{text[:14000]}")
        # 分类优先采信高置信度的 Decision 1，否则采用生成模型分类
        if decision and float(decision.get("confidence") or 0.0) >= thresh:
            cat = tabs.normalize(str(decision["category"]))
        else:
            cat = tabs.normalize(str(j.get("category") or (decision.get("category") if decision else local_res["category"])))
        if cat == tabs.NONE:
            cat = local_res["category"]

        if not allow_todos or cat == tabs.MEDIA:
            todos = []
        else:
            todos = [{"text": str(t).strip(), "done": False} for t in (j.get("todos") or []) if str(t).strip()][:3]

        tags = [str(t).strip() for t in (j.get("tags") or []) if str(t).strip()][:5]
        provider_tag = str(settings.get("llm_provider") or "llm")
        model_tag = str(settings.get("llm_model") or "")
        src_label = f"{provider_tag}:{model_tag}" if model_tag else provider_tag
        if decision:
            src_label += "+decision1"

        return {
            "title": str(j.get("title") or local_res["title"])[:40],
            "category": cat,
            "tags": tags or local_res["tags"],
            "summary": str(j.get("summary") or local_res["summary"]),
            "todos": todos,
            "topics": topics,
            "decision": decision,
            "needs_confirm": needs_confirm,
            "source": src_label,
        }
    except Exception:
        if decision:
            local_res["category"] = tabs.normalize(decision["category"])
            local_res["topics"] = topics
            local_res["decision"] = decision
            local_res["needs_confirm"] = needs_confirm
            if not allow_todos:
                local_res["todos"] = []
        return local_res


def generate_daily_digest(date_str: str, recs: List[Dict[str, Any]], settings: Dict[str, Any]) -> Dict[str, Any]:
    local_res = generate_daily_digest_local(date_str, recs)
    valid = [r for r in recs if not r.get("deleted") and r.get("transcript_status") == "done" and r.get("transcript_text")]
    if not valid:
        return local_res
    if not is_llm_configured(settings):
        return local_res

    blocks = []
    media_notes = []
    for r in valid:
        t_str = _fmt_hhmm(r.get("start_ts") or r.get("mtime"))
        if r.get("category") == tabs.MEDIA:
            media_notes.append(f"- `{t_str}` {r.get('summary') or r.get('title') or '外放视频'}")
            continue
        blocks.append(f"[{t_str} | {r.get('category')} | {r.get('title') or r['name']}]\n{r.get('transcript_text', '')[:3000]}")
    if not blocks:
        return local_res
    joined = "\n\n".join(blocks)[:24000]
    sys_prompt = (
        "你是用户的个人语音日记整理助手。请根据同一天的多段随身录音转写，生成严格 JSON："
        '{"summary_md": "结构化中文每日复盘(含核心进展、分类总结、关键洞察，用简洁 Markdown；外放短视频只一句话带过不展开)", '
        '"todos": ["具体可执行的待办事项字符串"]}'
    )
    if settings.get("custom_prompt"):
        sys_prompt += "\n额外要求：" + str(settings["custom_prompt"])
    try:
        j = call_llm_json(settings, sys_prompt, f"日期：{date_str}\n\n{joined}")
        llm_todos = [{"text": str(t).strip(), "done": False, "time": ""} for t in (j.get("todos") or []) if str(t).strip()]
        llm_md = str(j.get("summary_md") or local_res["summary_md"])
        if media_notes:
            llm_md = llm_md.rstrip() + "\n\n**刷到的视频 / 外放音频（已自动跳过详情）：**\n" + "\n".join(media_notes[:8])
        return {
            "date_str": date_str,
            "summary_md": llm_md,
            "categories": local_res["categories"],
            "highlights": local_res["highlights"],
            "todos": llm_todos or local_res["todos"],
            "source": "llm",
            "updated_at": int(time.time()),
        }
    except Exception:
        return local_res


# =====================================================================
# Background Transcription & Summary Worker
# =====================================================================

class TranscribeWorker:
    # 暂停多久再试（秒）。忙/没开的探测不花流量，试得勤；断网、超时要重新上传，间隔放长
    HOLD_STEPS_FAST = (60, 120, 300)
    HOLD_STEPS_SLOW = (60, 120, 300, 600, 1200, 1800)
    BLOCKED_NOTIFY_SEC = 1800.0
    MAX_STRIKES = 4  # 确认是这条录音自己的问题达到这个次数，才标失败

    def __init__(self, store: MemoStore, log_fn: Callable[[str], None]) -> None:
        self.store = store
        self.log = log_fn
        self.q: "queue.Queue[dict]" = queue.Queue()
        self.lock = threading.Lock()
        self.running_name: str = ""
        self.running_started_at: float = 0.0
        self.pending_names: List[str] = []
        self.last_error: str = ""
        self._dirty_dates: set = set()
        self._wake = threading.Event()
        self._hold_count = 0
        self._blocked_since = 0.0
        self._ok_seq = 0
        self._strikes: Dict[str, int] = {}
        self._last_fail_seq: Dict[str, int] = {}
        self.hold_kind: str = ""
        self.hold_until: float = 0.0
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def status(self) -> Dict[str, Any]:
        with self.lock:
            elapsed = round(time.time() - self.running_started_at, 1) if (self.running_name and self.running_started_at > 0) else 0.0
            return {
                "busy": bool(self.running_name) or len(self.pending_names) > 0,
                "current": self.running_name,
                "running_elapsed_sec": elapsed,
                "pending_count": len(self.pending_names),
                "pending": list(self.pending_names),
                "last_error": self.last_error,
                "hold_reason": VOKIE_HOLD_REASONS.get(self.hold_kind, ""),
                "hold_remaining_sec": max(0, int(self.hold_until - time.time())) if self.hold_until else 0,
            }

    def resume_pending(self) -> List[str]:
        """服务启动时调用：队列只在内存里，把上次没转完（排队中/转写中）的录音重新排上。"""
        try:
            names = [
                r["name"] for r in self.store.sync_disk_recordings()
                if not r["deleted"] and r["transcript_status"] in ("queued", "running")
            ]
            queued = self.enqueue(names) if names else []
            if queued:
                self.log(f"[转写队列] 已恢复上次未转完的 {len(queued)} 条录音")
            return queued
        except Exception as e:
            self.log(f"[转写队列] 恢复未转完的录音失败: {e}")
            return []

    def enqueue(self, names: List[str], force: bool = False) -> List[str]:
        queued: List[str] = []
        settings = self.store.get_settings(mask_secret=False)
        skip_silent = bool(settings.get("skip_silent_transcribe", True))

        all_recs = {r["name"]: r for r in self.store.sync_disk_recordings()}
        for name in names:
            rec = all_recs.get(name)
            if not rec or rec["deleted"]:
                continue
            # 已转完或已判定没人声的不再排；「排队中/转写中」以内存队列为准（见下方去重），避免重启后被永久跳过
            if not force and rec["transcript_status"] in ("done", "empty"):
                continue
            tl = rec.get("timeline") or {}
            if not force and skip_silent and tl.get("voiced_pct") == 0:
                self.store.update_recording(name, {
                    "transcript_status": "empty",
                    "title": "静音或无有效语音",
                    "category": tabs.SILENT,
                    "tags": ["静音"],
                    "summary": "时间轴检测该段音频无明显人声，已自动跳过转写。",
                    "todos": [],
                    "summary_source": "local",
                })
                continue
            with self.lock:
                if name == self.running_name or name in self.pending_names:
                    continue
                self.pending_names.append(name)
            self.store.update_recording(name, {"transcript_status": "queued", "transcript_error": ""})
            self.q.put({"name": name})
            queued.append(name)
        self._wake.set()  # 有新录音或手动点了转写：不等暂停结束，马上再试一次
        return queued

    def _note_vokie_ok(self, name: str) -> None:
        with self.lock:
            self._ok_seq += 1
            self._hold_count = 0
            self._blocked_since = 0.0
            self._strikes.pop(name, None)
            self._last_fail_seq.pop(name, None)

    def _requeue_or_fail(self, name: str, err: VokieRetryLater) -> bool:
        """返回 True 表示已留在队列里；False 表示确认是这条录音自己的问题，标失败。"""
        err_s = str(err)
        with self.lock:
            self.last_error = err_s
            # 超时/识别出错算这条录音的；断网只有在别的录音转成功过、它仍失败时才算
            others_ok = self._ok_seq > self._last_fail_seq.get(name, self._ok_seq)
            if err.kind in ("timeout", "exec") or (err.kind == "network" and others_ok):
                self._strikes[name] = self._strikes.get(name, 0) + 1
            self._last_fail_seq[name] = self._ok_seq
            strikes = self._strikes.get(name, 0)
        if strikes >= self.MAX_STRIKES:
            with self.lock:
                self._strikes.pop(name, None)
                self._last_fail_seq.pop(name, None)
            self.store.update_recording(name, {"transcript_status": "error", "transcript_error": err_s})
            self.log(f"[转写失败] {name}: 已试 {strikes} 轮仍不行，不再自动重试。{err_s}")
            return False
        self.store.update_recording(name, {"transcript_status": "queued", "transcript_error": err_s})
        with self.lock:
            if name not in self.pending_names:
                self.pending_names.append(name)
        self.q.put({"name": name})
        return True

    def _hold(self, kind: str) -> None:
        """Vokie 暂时不可用：暂停整个队列一会儿再试，久了发通知。"""
        steps = self.HOLD_STEPS_FAST if kind in ("busy", "offline") else self.HOLD_STEPS_SLOW
        now = time.time()
        with self.lock:
            self._hold_count += 1
            first = self._hold_count == 1
            wait_sec = steps[min(self._hold_count, len(steps)) - 1]
            if not self._blocked_since:
                self._blocked_since = now
            blocked = now - self._blocked_since
            pending = len(self.pending_names)
            self.hold_kind = kind
            self.hold_until = now + wait_sec
        reason = VOKIE_HOLD_REASONS.get(kind, "Vokie 暂时不可用")
        self.log(f"[转写队列] {reason}，{pending} 条录音留在队列里，{wait_sec // 60} 分钟后再试")
        if kind == "auth" and first:
            notify_vokie_auth_expired()
        elif blocked >= self.BLOCKED_NOTIFY_SEC:
            notify_vokie_blocked(reason, int(blocked // 60), pending)
        self._wake.clear()
        self._wake.wait(wait_sec)
        with self.lock:
            self.hold_kind = ""
            self.hold_until = 0.0

    def _loop(self) -> None:
        while True:
            job = self.q.get()
            name = job["name"]
            with self.lock:
                if name in self.pending_names:
                    self.pending_names.remove(name)
                self.running_name = name
                self.running_started_at = time.time()
                self.last_error = ""
            hold_kind = ""
            try:
                self._process_one(name)
            except VokieRetryLater as e:
                if self._requeue_or_fail(name, e):
                    hold_kind = e.kind
            except Exception as e:
                err_s = str(e)
                with self.lock:
                    self.last_error = err_s
                self.store.update_recording(name, {
                    "transcript_status": "error",
                    "transcript_error": err_s,
                })
                self.log(f"[转写失败] {name}: {err_s}")
                low_err = err_s.lower()
                if any(k in low_err for k in ("asr_auth_required", "login", "auth", "401", "unauthorized", "expired", "token", "登录", "过期")):
                    notify_vokie_auth_expired(err_s)
            finally:
                with self.lock:
                    self.running_name = ""
                    self.running_started_at = 0.0
                self.q.task_done()
                if self.q.empty() or hold_kind:
                    with self.lock:
                        flush_dates = sorted(self._dirty_dates)
                        self._dirty_dates.clear()
                    if flush_dates:
                        threading.Thread(
                            target=self._flush_diary,
                            args=(flush_dates,),
                            daemon=True,
                        ).start()
            if hold_kind:
                self._hold(hold_kind)

    def _flush_diary(self, dates: List[str]) -> None:
        try:
            from diary import distill_memory, generate_daily_diary
            settings = self.store.get_settings(mask_secret=False)
            if not settings.get("diary_auto", True):
                return
            all_recs = [r for r in self.store.sync_disk_recordings() if not r.get("deleted")]
            any_written = False
            for d_str in dates:
                day_recs = [r for r in all_recs if r.get("date_str") == d_str]
                res = generate_daily_diary(d_str, day_recs, settings, log_fn=self.log)
                if res.get("written"):
                    any_written = True
            if any_written:
                mem_res = distill_memory(settings, force=False, log_fn=self.log)
                if mem_res.get("updated") and mem_res.get("date_str"):
                    self.store.save_settings({"diary_last_memory_date": mem_res["date_str"]})
        except Exception as e:
            self.log(f"[日记] 自动写入异常: {e}")

    def _process_one(self, name: str) -> None:
        rec = self.store.get_recording(name)
        if not rec or rec["deleted"]:
            return
        wav_path = os.path.join(OUT_DIR, name)
        if not os.path.isfile(wav_path):
            base = os.path.splitext(name)[0]
            bin_path = os.path.join(OUT_DIR, base + ".bin")
            rebuilt = rebuild_wav_from_bin(bin_path)
            if rebuilt and os.path.isfile(rebuilt):
                wav_path = rebuilt
                self.log(f"[存储恢复] 已从 {base}.bin 临时重建 WAV 供 Vokie 转写")
        settings = self.store.get_settings(mask_secret=False)
        locale = str(settings.get("vokie_locale") or "zh")

        self.store.update_recording(name, {"transcript_status": "running", "transcript_error": ""})
        self.log(f"[Vokie 转写] 开始转写 {name} ({_fmt_dur(rec['duration_sec'])})...")
        res = transcribe_with_vokie(
            wav_path, locale=locale, log_fn=self.log, duration_sec=float(rec["duration_sec"] or 0.0),
        )
        self._note_vokie_ok(name)
        text = res["text"]
        segments = res["segments"]
        now_i = int(time.time())

        if not text:
            self.store.update_recording(name, {
                "transcript_status": "empty",
                "transcript_text": "",
                "segments": [],
                "transcribed_at": now_i,
                "title": "未识别到清晰人声",
                "category": tabs.SILENT,
                "tags": ["无语音"],
                "summary": "Vokie 离线转写未检出有效人声内容。",
                "todos": [],
                "topics": [],
                "decision": {},
                "needs_confirm": False,
                "summary_source": "local",
            })
            if settings.get("cleanup_wav_after_transcribe", True):
                self.store.cleanup_wav_for_recording(name)
            self.log(f"[Vokie 转写] {name} 无有效人声 ({res['elapsed_ms']} ms)")
            return

        sum_res = summarize_recording(rec, text, segments, settings)
        self.store.update_recording(name, {
            "transcript_status": "done",
            "transcript_text": text,
            "segments": segments,
            "transcribed_at": now_i,
            "title": sum_res["title"],
            "category": sum_res["category"],
            "tags": sum_res["tags"],
            "summary": sum_res["summary"],
            "todos": sum_res["todos"],
            "topics": sum_res.get("topics") or [],
            "decision": sum_res.get("decision") or {},
            "needs_confirm": bool(sum_res.get("needs_confirm")),
            "summary_source": sum_res["source"],
        })
        if settings.get("cleanup_wav_after_transcribe", True):
            c_res = self.store.cleanup_wav_for_recording(name)
            if c_res.get("removed"):
                self.log(f"[存储优化] 已清理 {name}（释放 {c_res['freed_bytes'] / 1048576:.1f} MB，保留 .bin/.ogg）")
        confirm_flag = " [待确认]" if sum_res.get("needs_confirm") else ""
        topic_flag = f" ({len(sum_res.get('topics') or [])}话题)" if sum_res.get("topics") else ""
        self.log(f"[Vokie 转写] 完成 {name} -> [{sum_res['category']}]{confirm_flag}{topic_flag} {sum_res['title']} ({len(text)}字, {res['elapsed_ms']}ms)")

        # 自动刷新该日期的每日汇总
        day_recs = [r for r in self.store.sync_disk_recordings() if r["date_str"] == rec["date_str"] and not r["deleted"]]
        digest = generate_daily_digest(rec["date_str"], day_recs, settings)
        self.store.save_daily_digest(rec["date_str"], digest)
        # 自动更新按日期分类的本地归档（及可选 GCS 云端同步）
        try:
            from cloud_sync import organize_archive_by_date, sync_archive_to_gcs
            organize_archive_by_date(self.store)
            bkt = str(settings.get("gcs_bucket") or "").strip()
            if settings.get("gcs_auto_sync") and bkt:
                sync_archive_to_gcs(
                    bkt,
                    project=str(settings.get("vertex_project") or ""),
                    log_fn=self.log,
                )
        except Exception as e:
            self.log(f"[归档/云同步] 自动处理异常: {e}")
        with self.lock:
            self._dirty_dates.add(rec["date_str"])
