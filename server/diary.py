#!/usr/bin/env python3
"""把某一类录音每天写成日记，再定期从日记提炼一份长期记忆。

日记叫什么、写哪一类、放哪个文件夹、有什么背景和纠错词，都由用户在「设置 → 选项卡」里填（见 tabs.py）。
- 只记录音里真说过的事，不包装、不编造；
- 按天幂等续写，不动其他日期；写之前先备份旧版。
"""
import contextlib
import datetime
import hashlib
import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

import tabs
from ai_engine import call_llm_text, decide_block, is_llm_configured
from config import HOME_DIR
from env_guard import notify_icloud_evicted

BACKUP_DIR = os.path.join(HOME_DIR, "diary_backups")
CACHE_DIR = os.path.join(HOME_DIR, "diary_cache")
NOTHING = "NO_DIARY_CONTENT"


def folder() -> str:
    return os.path.expanduser(tabs.diary()["dir"]) or os.path.join(HOME_DIR, "diary")


def diary_path() -> str:
    return os.path.join(folder(), "日记.md")


def memory_path() -> str:
    return os.path.join(folder(), "记忆.md")


def _backup_file(path: str, tag: str) -> None:
    if not os.path.isfile(path):
        return
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = os.path.join(BACKUP_DIR, f"{tag}_{ts}.md")
        shutil.copy2(path, dst)
        # Keep latest 30 backups per tag
        files = sorted(
            [f for f in os.listdir(BACKUP_DIR) if f.startswith(f"{tag}_") and f.endswith(".md")]
        )
        for old in files[:-30]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
            except Exception:
                pass
    except Exception:
        pass


def _cache_path_for(path: str) -> str:
    return os.path.join(CACHE_DIR, hashlib.sha256(path.encode()).hexdigest()[:12] + "_" + os.path.basename(path))


def _save_cache_copy(path: str, text: str) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(_cache_path_for(path), "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        pass


def _read_text(path: str) -> str:
    """文件不存在返回空；存在但读不出来（被 iCloud 收走了）先拉回，再不行用上次的副本。"""
    if not os.path.isfile(path):
        return ""
    for attempt in (1, 2):
        try:
            with open(path, "r", encoding="utf-8") as f:
                txt = f.read()
            _save_cache_copy(path, txt)
            return txt
        except OSError:
            if attempt == 1:
                notify_icloud_evicted(os.path.basename(path))
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(["/usr/bin/brctl", "download", path], timeout=4, check=False, capture_output=True)
                time.sleep(0.4)
    with open(_cache_path_for(path), "r", encoding="utf-8") as f:   # 副本也没有就报错，别当成空文件去覆盖
        return f.read()


def llm_label(settings: Dict[str, Any]) -> str:
    """只用用户在设置里选的那个模型；没配好就是 local，不会悄悄换成别的云端模型。"""
    if not is_llm_configured(settings):
        return "local"
    provider = str(settings.get("llm_provider") or "")
    model = str(settings.get("llm_model") or "").strip()
    return f"{provider}:{model}" if model else provider


def fix_words(text: str) -> str:
    out = text or ""
    for bad, good in tabs.diary()["glossary"]:
        out = out.replace(bad, good)
    return out


def pick_recordings(day_recs: List[Dict[str, Any]], settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """挑出当天该写进日记的录音：分类对得上的，或者决策模型认为相关的。"""
    want, out = tabs.diary()["category"], []
    for r in sorted(day_recs, key=lambda x: x.get("start_ts") or x.get("mtime") or 0):
        text = (r.get("transcript_text") or "").strip()
        if r.get("deleted") or r.get("transcript_status") != "done" or r.get("category") == tabs.MEDIA or len(text) < 8:
            continue
        topics = r.get("topics") or []
        hit = r.get("category") == want or any(
            t.get("category") == want or float(t.get("is_diary_prob") or 0) >= 0.55 for t in topics)
        if not hit:
            dec = r.get("decision") or decide_block(text, settings=settings) or {}
            hit = dec.get("category") == want or float(dec.get("is_diary_prob") or 0) >= 0.5
        if hit:
            out.append(r)
    return out


def _date_headers(date_str: str) -> Tuple[str, str]:
    dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    return f"# {dt.year}年{dt.month}月", f"## {dt.year}年{dt.month}月{dt.day}日"


def _parse_month_key(line: str) -> Optional[Tuple[int, int]]:
    m = re.match(r"^#\s+(\d{4})年(\d{1,2})月\s*$", line.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _parse_day_key(line: str) -> Optional[Tuple[int, int, int]]:
    m = re.match(r"^##\s+(\d{4})年(\d{1,2})月(\d{1,2})日\s*$", line.strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def upsert_diary_entry(date_str: str, body_md: str, path: str = "") -> None:
    """幂等更新或按时间顺序插入某一天的日记段落，绝不破坏其他日期内容。"""
    path = path or diary_path()
    clean_body = (body_md or "").strip()
    if not clean_body:
        return
    # 去掉模型可能自带的重复日期标题
    month_hdr, day_hdr = _date_headers(date_str)
    lines_in = clean_body.splitlines()
    while lines_in and (
        _parse_month_key(lines_in[0]) is not None
        or _parse_day_key(lines_in[0]) is not None
        or not lines_in[0].strip()
    ):
        lines_in.pop(0)
    clean_body = "\n".join(lines_in).strip()
    if not clean_body:
        return

    os.makedirs(os.path.dirname(path), exist_ok=True)
    _backup_file(path, "diary")

    target_dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    target_ym = (target_dt.year, target_dt.month)
    target_ymd = (target_dt.year, target_dt.month, target_dt.day)

    existing = _read_text(path)
    if not existing.strip():
        new_doc = f"{month_hdr}\n\n{day_hdr}\n\n{clean_body}\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_doc)
        return

    # 按月份分段解析
    raw_lines = existing.splitlines()
    preamble: List[str] = []
    months: List[Dict[str, Any]] = []
    cur_month: Optional[Dict[str, Any]] = None
    cur_day: Optional[Dict[str, Any]] = None

    for ln in raw_lines:
        mk = _parse_month_key(ln)
        dk = _parse_day_key(ln)
        if mk is not None:
            cur_month = {"ym": mk, "header": ln.strip(), "intro": [], "days": []}
            months.append(cur_month)
            cur_day = None
        elif dk is not None and cur_month is not None:
            cur_day = {"ymd": dk, "header": ln.strip(), "lines": []}
            cur_month["days"].append(cur_day)
        else:
            if cur_day is not None:
                cur_day["lines"].append(ln)
            elif cur_month is not None:
                cur_month["intro"].append(ln)
            else:
                preamble.append(ln)

    # 查找或新建目标月份
    target_m = None
    for m_obj in months:
        if m_obj["ym"] == target_ym:
            target_m = m_obj
            break
    if target_m is None:
        target_m = {"ym": target_ym, "header": month_hdr, "intro": [], "days": []}
        months.append(target_m)
        months.sort(key=lambda x: x["ym"])

    # 查找或新建目标日期
    replaced = False
    for d_obj in target_m["days"]:
        if d_obj["ymd"] == target_ymd:
            d_obj["header"] = day_hdr
            d_obj["lines"] = ["", *clean_body.splitlines()]
            replaced = True
            break
    if not replaced:
        target_m["days"].append({"ymd": target_ymd, "header": day_hdr, "lines": ["", *clean_body.splitlines()]})
        target_m["days"].sort(key=lambda x: x["ymd"])

    # 重新序列化为干净 Markdown
    out_parts: List[str] = []
    pre_txt = "\n".join(preamble).strip()
    if pre_txt:
        out_parts.append(pre_txt)
    for m_obj in months:
        m_chunks = [m_obj["header"]]
        intro_txt = "\n".join(m_obj["intro"]).strip()
        if intro_txt:
            m_chunks.append(intro_txt)
        for d_obj in m_obj["days"]:
            d_body = "\n".join(d_obj["lines"]).strip()
            m_chunks.append(f"{d_obj['header']}\n\n{d_body}")
        out_parts.append("\n\n".join(m_chunks))

    final_text = "\n\n".join(out_parts).rstrip() + "\n"
    _save_cache_copy(path, final_text)
    with open(path, "w", encoding="utf-8") as f:
        f.write(final_text)


def list_diary_dates(path: str = "") -> List[str]:
    txt = _read_text(path or diary_path())
    dates = []
    for ln in txt.splitlines():
        dk = _parse_day_key(ln)
        if dk:
            dates.append(f"{dk[0]:04d}-{dk[1]:02d}-{dk[2]:02d}")
    return sorted(set(dates))


def get_recent_diary_entries(path: str = "", max_days: int = 12) -> str:
    txt = _read_text(path or diary_path())
    if not txt.strip():
        return ""
    blocks: List[Tuple[str, str]] = []
    cur_date = ""
    cur_lines: List[str] = []
    for ln in txt.splitlines():
        dk = _parse_day_key(ln)
        if dk:
            if cur_date:
                blocks.append((cur_date, "\n".join(cur_lines).strip()))
            cur_date = f"{dk[0]:04d}-{dk[1]:02d}-{dk[2]:02d}"
            cur_lines = [ln]
        elif cur_date and _parse_month_key(ln) is None:
            cur_lines.append(ln)
    if cur_date:
        blocks.append((cur_date, "\n".join(cur_lines).strip()))
    recent = blocks[-max_days:]
    return "\n\n".join(b for _, b in recent)


def generate_daily_diary(date_str: str, day_recs: List[Dict[str, Any]], settings: Dict[str, Any], log_fn=None) -> Dict[str, Any]:
    """根据当天已转写的录音，生成或更新这一天的日记。"""
    cfg, src = tabs.diary(), llm_label(settings)
    name, cat = cfg["name"], cfg["category"]

    def skip(reason: str, source: str = src) -> Dict[str, Any]:
        return {"ok": True, "written": False, "date_str": date_str, "reason": reason, "source": source}

    def done(body: str, source: str) -> Dict[str, Any]:
        upsert_diary_entry(date_str, body)
        if log_fn:
            log_fn(f"[{name}] 已写入 {date_str}（{source}）")
        return {"ok": True, "written": True, "date_str": date_str, "body_md": body, "source": source, "diary_path": diary_path()}

    if not cfg["enabled"]:
        return skip("日记没有开启", "skip")
    recs = pick_recordings(day_recs, settings)
    if not recs:
        return skip(f"当天没有「{cat}」类的录音", "skip")

    def stamp(r: Dict[str, Any]) -> str:
        ts = r.get("start_ts") or r.get("mtime") or 0
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%H:%M") if ts else "--:--"

    if src != "local":
        blocks = [f"[{stamp(r)} | 时长 {int(r.get('duration_sec') or 0)}秒 | {r['name']}]\n{fix_words(r['transcript_text'].strip())[:4500]}" for r in recs]
        rules = [
            f"你帮用户整理《{name}》。只根据当天的录音转写，记录跟「{cat}」有关的事。",
            f"「{cat}」指的是：{tabs.criteria().get(cat) or cat}",
            "要求：",
            "1. 写给用户自己看的大白话。真干了什么就写什么，不写套话，不拔高，不编造。",
            "2. 用户自己口述的「今天干了什么、学了什么、碰到什么坑」优先保留。",
            "3. 语音识别有同音误写，结合上下文和下面的资料纠正；拿不准的写成【待确认】。",
            f"4. 跟「{cat}」无关的内容，以及外放的视频、播客，都不要写进来。",
            "5. 不要输出年月日标题，程序会加。内容多可以用 ### 分上午、下午；没做完的事用【待处理】单独起行。",
            f"6. 如果这些录音其实都跟「{cat}」无关，只输出 {NOTHING}。",
        ]
        if cfg["about"]:
            rules.append("用户自己写的背景和要求：\n" + cfg["about"])
        user = (f"日期：{date_str}\n\n【已有的长期记忆，用来纠正人名和衔接上下文，不要抄旧事】\n{_read_text(memory_path())[:5000] or '暂无'}\n\n"
                f"【当天的录音转写】\n" + "\n\n".join(blocks)[:26000])
        try:
            body = call_llm_text(settings, "\n".join(rules), user, timeout=60)
            if NOTHING in body or not body.strip():
                return skip(f"AI 判断当天没有「{cat}」的内容")
            return done(body, src)
        except Exception as e:
            if log_fn:
                log_fn(f"[{name}] AI 整理失败（{e}），先按本地规则摘录")

    # 没配 AI：只摘录分类对得上的原话
    lines = []
    for r in recs:
        text = fix_words(r["transcript_text"].strip())
        lines.append(f"- `{stamp(r)}` {text[:280]}{'……' if len(text) > 280 else ''}")
    return done("\n".join(lines), "local")


def distill_memory(settings: Dict[str, Any], force: bool = False, log_fn=None) -> Dict[str, Any]:
    """每隔几天从日记提炼更新一份长期记忆。"""
    cfg, src = tabs.diary(), llm_label(settings)
    if not cfg["enabled"]:
        return {"ok": True, "updated": False, "reason": "日记没有开启"}
    period = max(1, int(settings.get("diary_memory_period_days") or 4))
    last = str(settings.get("diary_last_memory_date") or "").strip()
    today = datetime.date.today()
    dates = list_diary_dates()
    if not dates:
        return {"ok": False, "updated": False, "reason": "日记还没有内容"}
    if not force and last:
        gone = (today - datetime.date.fromisoformat(last)).days
        if gone < period or not any(d > last for d in dates):
            return {"ok": True, "updated": False, "reason": f"距上次提炼 {gone} 天，没到 {period} 天或没有新日记"}
    if src == "local":
        return {"ok": False, "updated": False, "reason": "提炼记忆要用 AI 模型，请先在设置里配好"}

    outline = [x.strip() for x in cfg["outline"].splitlines() if x.strip()]
    sys_prompt = "\n".join([
        f"你帮用户维护一份从《{cfg['name']}》提炼出来的长期记忆。结合现有记忆和近期日记，输出更新后的完整 Markdown。",
        "1. 简洁、能直接查用，不写套话。",
        "2. 分成这几块：" + "；".join(outline) if outline else "2. 按内容自己分成 3 到 5 块，最后一块固定是待跟进和待确认的事。",
        "3. 融进近期新的规则、进展和数字；旧记忆里还有用的不要丢，已经办完的事移出待办。",
        f"4. 只写跟「{cfg['category']}」有关的。",
        "5. 开头注明更新日期和覆盖的时间范围，总长 4000 字以内。",
    ] + (["用户自己写的背景和要求：\n" + cfg["about"]] if cfg["about"] else []))
    user = (f"今天：{today}\n日记范围：{dates[0]} 至 {dates[-1]}\n\n=== 现有记忆 ===\n{_read_text(memory_path())[:10000] or '（暂无）'}\n\n"
            f"=== 近期日记 ===\n{get_recent_diary_entries(max_days=14)[:18000]}")
    new = call_llm_text(settings, sys_prompt, user, timeout=75).strip()
    if len(new) < 100:
        raise RuntimeError("模型返回的内容太短，没有覆盖旧的记忆")
    path = memory_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _backup_file(path, "memory")
    _save_cache_copy(path, new + "\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write(new + "\n")
    if log_fn:
        log_fn(f"[{cfg['name']}] 已更新长期记忆（{src}）")
    return {"ok": True, "updated": True, "date_str": str(today), "source": src, "memory_path": path, "chars": len(new)}


def get_diary_status(settings: Dict[str, Any]) -> Dict[str, Any]:
    cfg = tabs.diary()
    period = max(1, int(settings.get("diary_memory_period_days") or 4))
    last = str(settings.get("diary_last_memory_date") or "").strip()
    left = max(0, period - (datetime.date.today() - datetime.date.fromisoformat(last)).days) if last else 0
    dates = list_diary_dates()
    return {
        "enabled": cfg["enabled"], "name": cfg["name"], "category": cfg["category"],
        "auto_enabled": bool(settings.get("diary_auto", True)), "memory_period_days": period,
        "last_diary_date": dates[-1] if dates else "", "total_diary_days": len(dates),
        "last_memory_date": last, "days_until_next_distill": left, "llm_source": llm_label(settings),
        "dir": folder(), "diary_path": diary_path(), "memory_path": memory_path(),
        "recent_diary_md": get_recent_diary_entries(max_days=3), "memory_md": _read_text(memory_path()),
    }
