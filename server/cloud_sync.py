#!/usr/bin/env python3
"""按日期与摘要标题整理本地录音归档，可选 Google Cloud Storage (GCS) 增量同步模块。

归档目录结构（本地 `archive/` 与云端 `gs://<bucket>/` 保持一致）：
  archive/
    2026-01-01/
      0930_工作_周会安排.bin   (硬链接，零额外占空间)
      0930_工作_周会安排.ogg   (硬链接，零额外占空间)
      0930_工作_周会安排.md    (含标题/分类/摘要/话题块/待办/逐字稿)
      _当日摘要.md
    _db_backup/
      memoloop.db                                  (SQLite 在线热备份)
"""
import base64
import datetime
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from ai_engine import get_adc_access_token
from band_service import OUT_DIR
from config import ARCHIVE_DIR

MANIFEST_PATH = os.path.join(ARCHIVE_DIR, "_manifest.json")
GCS_USER_AGENT = "MemoLoop/1.0 (GCS-Sync)"


def _sanitize_name(text: str, max_len: int = 18) -> str:
    s = (text or "").strip()
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", s)
    s = re.sub(r"\s+", "", s)
    s = s.strip("._-，。！？、；： ")
    if len(s) > max_len:
        s = s[:max_len].rstrip("._-，。！？、；： ")
    return s or "未命名"


def _fmt_hhmm_compact(ts: Optional[int]) -> str:
    if not ts or ts <= 0:
        return "0000"
    return datetime.datetime.fromtimestamp(int(ts)).strftime("%H%M")


def _fmt_dur(sec: float) -> str:
    s = max(0, int(sec or 0))
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m:02d}:{r:02d}"


def _hardlink_or_copy(src: str, dst: str) -> None:
    if os.path.exists(dst):
        try:
            if os.path.samefile(src, dst):
                return
        except OSError:
            pass
        os.remove(dst)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _render_recording_md(rec: Dict[str, Any]) -> str:
    title = rec.get("title") or rec.get("name") or "未命名"
    cat = rec.get("category") or "未分类"
    date_str = rec.get("date_str") or ""
    ts = rec.get("start_ts") or rec.get("mtime") or 0
    t_str = datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S") if ts else date_str
    dur_str = _fmt_dur(float(rec.get("duration_sec") or 0.0))
    tags = rec.get("tags") or []
    summary = (rec.get("summary") or "").strip()
    topics = rec.get("topics") or []
    todos = rec.get("todos") or []
    segs = rec.get("segments") or []
    text = (rec.get("transcript_text") or "").strip()

    lines = [
        f"# {title}",
        "",
        f"- **时间**：{t_str}（时长 {dur_str}）",
        f"- **分类**：{cat}",
        f"- **原始文件**：`{rec.get('name', '')}`",
    ]
    if tags:
        lines.append(f"- **标签**：{' '.join('#' + str(t) for t in tags)}")
    if rec.get("summary_source"):
        lines.append(f"- **引擎**：`{rec['summary_source']}`")
    lines.append("")

    if summary:
        lines.extend(["## 摘要", "", summary, ""])

    if topics:
        lines.extend(["## 话题切分", ""])
        for tb in topics:
            s0 = _fmt_dur(float(tb.get("start_sec") or 0.0))
            s1 = _fmt_dur(float(tb.get("end_sec") or 0.0))
            lines.append(f"- `{s0}-{s1}` **[{tb.get('category', '未分类')}] {tb.get('title', '')}**：{tb.get('summary', '')}")
        lines.append("")

    if todos:
        lines.extend(["## 待办", ""])
        for td in todos:
            txt = td.get("text") if isinstance(td, dict) else str(td)
            done = bool(td.get("done")) if isinstance(td, dict) else False
            if txt:
                lines.append(f"- [{'x' if done else ' '}] {txt}")
        lines.append("")

    if segs:
        lines.extend(["## 逐字稿", ""])
        for s in segs:
            st = _fmt_dur(float(s.get("startTime") or 0.0))
            spk = f"[{s['speaker']}] " if s.get("speaker") else ""
            lines.append(f"- `{st}` {spk}{s.get('text', '')}")
        lines.append("")
    elif text:
        lines.extend(["## 逐字稿", "", text, ""])

    return "\n".join(lines).rstrip() + "\n"


def _backup_sqlite(db_path: str, dst_path: str) -> bool:
    if not os.path.isfile(db_path):
        return False
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    tmp_dst = dst_path + ".tmp"
    try:
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(tmp_dst)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()
        os.replace(tmp_dst, dst_path)
        return True
    except Exception:
        if os.path.exists(tmp_dst):
            try:
                os.remove(tmp_dst)
            except OSError:
                pass
        return False


def organize_archive_by_date(store: Any) -> Dict[str, Any]:
    """将全部有效录音与文本纪要按 `archive/YYYY-MM-DD/<HHMM>_<分类>_<精简标题>.*` 整理归档。"""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)

    old_manifest: Dict[str, Any] = {}
    if os.path.isfile(MANIFEST_PATH):
        try:
            with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
                old_manifest = json.load(f)
        except Exception:
            old_manifest = {}

    days = store.list_daily_overview()
    new_manifest: Dict[str, Any] = {}
    used_stems_per_day: Dict[str, set] = {}
    expected_rel_paths: set = set()

    audio_linked = 0
    md_written = 0
    days_count = 0

    for day in days:
        date_str = day["date_str"]
        day_dir = os.path.join(ARCHIVE_DIR, date_str)
        os.makedirs(day_dir, exist_ok=True)
        days_count += 1
        used = used_stems_per_day.setdefault(date_str, set())

        # 当日摘要
        digest = day.get("digest")
        if digest and digest.get("summary_md"):
            d_md_path = os.path.join(day_dir, "_当日摘要.md")
            new_txt = str(digest["summary_md"]).rstrip() + "\n"
            old_txt = ""
            if os.path.isfile(d_md_path):
                try:
                    old_txt = open(d_md_path, "r", encoding="utf-8").read()
                except Exception:
                    pass
            if old_txt != new_txt:
                with open(d_md_path, "w", encoding="utf-8") as f:
                    f.write(new_txt)
            expected_rel_paths.add(f"{date_str}/_当日摘要.md")

        for rec in day.get("recordings") or []:
            if rec.get("deleted"):
                continue
            name = rec["name"]
            ts = rec.get("start_ts") or rec.get("mtime") or 0
            hhmm = _fmt_hhmm_compact(ts)
            cat_clean = _sanitize_name(rec.get("category") or "未分类", max_len=6)
            title_clean = _sanitize_name(rec.get("title") or os.path.splitext(name)[0], max_len=18)

            base_stem = f"{hhmm}_{cat_clean}_{title_clean}"
            stem = base_stem
            idx = 2
            while stem in used:
                stem = f"{base_stem}_{idx}"
                idx += 1
            used.add(stem)

            # 1. 写入可读 Markdown 纪要
            md_name = f"{stem}.md"
            md_path = os.path.join(day_dir, md_name)
            md_content = _render_recording_md(rec)
            old_md = ""
            if os.path.isfile(md_path):
                try:
                    old_md = open(md_path, "r", encoding="utf-8").read()
                except Exception:
                    pass
            if old_md != md_content:
                with open(md_path, "w", encoding="utf-8") as f:
                    f.write(md_content)
            expected_rel_paths.add(f"{date_str}/{md_name}")
            md_written += 1

            # 2. 硬链接 .ogg（播放用）和 .bin（原始数据，永久保留）
            orig_base = os.path.splitext(name)[0]
            linked_exts: List[str] = []
            for ext in (".ogg", ".bin"):
                src = os.path.join(OUT_DIR, orig_base + ext)
                if os.path.isfile(src):
                    dst_name = f"{stem}{ext}"
                    dst = os.path.join(day_dir, dst_name)
                    _hardlink_or_copy(src, dst)
                    expected_rel_paths.add(f"{date_str}/{dst_name}")
                    linked_exts.append(ext)
                    audio_linked += 1

            new_manifest[name] = {
                "date_str": date_str,
                "stem": stem,
                "exts": [".md"] + linked_exts,
            }

    # 清理改名或已删除记录遗留的旧归档文件
    cleaned_stale = 0
    for old_name, info in old_manifest.items():
        d_s = info.get("date_str") or ""
        st = info.get("stem") or ""
        for ext in (info.get("exts") or []):
            rel = f"{d_s}/{st}{ext}"
            if rel not in expected_rel_paths:
                p = os.path.join(ARCHIVE_DIR, rel)
                if os.path.isfile(p):
                    try:
                        os.remove(p)
                        cleaned_stale += 1
                    except OSError:
                        pass

    # 热备份 SQLite 数据库
    db_dst = os.path.join(ARCHIVE_DIR, "_db_backup", "memoloop.db")
    db_backed_up = _backup_sqlite(store.db_path, db_dst)

    with open(MANIFEST_PATH, "w", encoding="utf-8") as f:
        json.dump(new_manifest, f, ensure_ascii=False, indent=2)

    return {
        "ok": True,
        "archive_dir": ARCHIVE_DIR,
        "days_count": days_count,
        "md_written": md_written,
        "audio_files_linked": audio_linked,
        "cleaned_stale": cleaned_stale,
        "db_backed_up": db_backed_up,
    }


# =====================================================================
# Google Cloud Storage (GCS) Pure-Python Incremental Sync
# =====================================================================

def _file_md5_b64(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            buf = f.read(65536)
            if not buf:
                break
            h.update(buf)
    return base64.b64encode(h.digest()).decode("ascii")


def _gcs_list_objects(bucket: str, project: str, token: str) -> Dict[str, Tuple[int, str]]:
    """返回 {object_name: (size_bytes, md5Hash_b64)}。"""
    remote: Dict[str, Tuple[int, str]] = {}
    page_token = ""
    while True:
        qs = {"fields": "nextPageToken,items(name,size,md5Hash)"}
        if page_token:
            qs["pageToken"] = page_token
        url = f"https://storage.googleapis.com/storage/v1/b/{urllib.parse.quote(bucket, safe='')}/o?{urllib.parse.urlencode(qs)}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "x-goog-user-project": project,
                "User-Agent": GCS_USER_AGENT,
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for item in data.get("items") or []:
            remote[item["name"]] = (int(item.get("size") or 0), str(item.get("md5Hash") or ""))
        page_token = data.get("nextPageToken") or ""
        if not page_token:
            break
    return remote


def _gcs_upload_file(bucket: str, obj_name: str, local_path: str, project: str, token: str) -> int:
    ctype, _ = mimetypes.guess_type(local_path)
    if local_path.endswith(".md"):
        ctype = "text/markdown; charset=utf-8"
    elif local_path.endswith(".ogg"):
        ctype = "audio/ogg"
    elif not ctype:
        ctype = "application/octet-stream"

    with open(local_path, "rb") as f:
        data = f.read()

    qs = urllib.parse.urlencode({"uploadType": "media", "name": obj_name})
    url = f"https://storage.googleapis.com/upload/storage/v1/b/{urllib.parse.quote(bucket, safe='')}/o?{qs}"
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "x-goog-user-project": project,
            "Content-Type": ctype,
            "Content-Length": str(len(data)),
            "User-Agent": GCS_USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        resp.read()
    return len(data)


def sync_archive_to_gcs(
    bucket: str,
    project: str = "",
    prefix: str = "",
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """增量同步本地 `archive/` 到 GCS Bucket（MD5 一致的已上传文件自动跳过）。"""
    bucket = (bucket or "").strip().replace("gs://", "").strip("/")
    if not bucket:
        raise RuntimeError("请先配置 GCS Bucket 名称")
    if not os.path.isdir(ARCHIVE_DIR):
        raise RuntimeError("本地归档目录不存在，请先执行按日期整理归档")

    token = get_adc_access_token()
    remote = _gcs_list_objects(bucket, project, token)

    uploaded = 0
    skipped = 0
    uploaded_bytes = 0
    errors: List[str] = []

    pref = prefix.strip("/")
    for root, _dirs, files in os.walk(ARCHIVE_DIR):
        for fn in sorted(files):
            if fn.startswith(".") or fn == "_manifest.json":
                continue
            local_path = os.path.join(root, fn)
            rel = os.path.relpath(local_path, ARCHIVE_DIR).replace(os.sep, "/")
            obj_name = f"{pref}/{rel}" if pref else rel

            local_size = os.path.getsize(local_path)
            local_md5 = _file_md5_b64(local_path)
            rem = remote.get(obj_name)
            if rem and rem[0] == local_size and rem[1] == local_md5:
                skipped += 1
                continue

            try:
                sz = _gcs_upload_file(bucket, obj_name, local_path, project, token)
                uploaded += 1
                uploaded_bytes += sz
            except Exception as e:
                errors.append(f"{obj_name}: {e}")

    if log_fn:
        log_fn(f"[GCS 同步] gs://{bucket} 完成：新上传 {uploaded} 个（{uploaded_bytes / 1048576:.2f} MB），跳过未变更 {skipped} 个")

    return {
        "ok": len(errors) == 0,
        "bucket": bucket,
        "uploaded": uploaded,
        "skipped": skipped,
        "uploaded_bytes": uploaded_bytes,
        "errors": errors[:10],
        "synced_at": int(time.time()),
    }
