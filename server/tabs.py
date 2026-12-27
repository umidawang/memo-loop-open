"""分类（选项卡）和日记的设置。用户在网页「设置 → 选项卡」里自己填，存在数据目录的 tabs.json。

分类不写死在代码里：网页、手机 App、本地规则、发给 AI 的提示词，都从这里取。
"""
import json
import os
import re
import threading
from typing import Any, Dict, List, Tuple

from config import HOME_DIR

PATH = os.path.join(HOME_DIR, "tabs.json")

MEDIA, SILENT, NONE = "媒体外放", "静音/无内容", "未分类"      # 系统自带，不能改名也不能删
MEDIA_DESC = "手机、电脑、电视外放的短视频、影视剧、直播、播客，不是用户本人的对话或口述。"
FIXED_COLORS = {MEDIA: "#9a968d", SILENT: "#c5c1b6", NONE: "#a5a198"}
MAX_TABS = 8

DEFAULT: Dict[str, Any] = {
    "categories": [
        {"name": "工作", "color": "#b9d6e7", "desc": "上班和工作上的事：会议、同事和客户沟通、项目进展。",
         "keywords": ["会议", "开会", "项目", "客户", "同事", "加班", "汇报", "方案"]},
        {"name": "学习", "color": "#999dcb", "desc": "上课、看书、考试、做笔记、练技能。",
         "keywords": ["上课", "老师", "作业", "考试", "复习", "论文", "课程"]},
        {"name": "生活", "color": "#fcd5ae", "desc": "日常生活：家人朋友、吃饭、运动、出行、购物、看病。",
         "keywords": ["回家", "吃饭", "周末", "快递", "医院", "买菜", "运动"]},
    ],
    "fallback": "生活",        # 本地规则一个关键词都没碰上时归到哪
    "diary": {
        "enabled": True,
        "name": "工作日记",
        "category": "工作",    # 哪一类录音写进日记
        "dir": "",             # 日记放哪个文件夹，空着就放数据目录的 diary/
        "about": "",           # 写给 AI 看的背景：你是做什么的、想记什么、不想记什么
        "outline": "",         # 长期记忆分哪几块，一行一块；空着让 AI 自己分
        "glossary": [],        # 语音识别常听错的词：[["听错的", "对的"], ...]
    },
}

_lock = threading.RLock()
_cache: Tuple[float, Dict[str, Any]] = (-1.0, {})


def _text(v: Any, limit: int, line: bool = True) -> str:
    s = str(v if v is not None else "").strip()
    return (re.sub(r"\s+", " ", s) if line else s)[:limit]


def _words(v: Any, limit: int = 200) -> List[str]:
    items = re.split(r"[,，、\n]+", v) if isinstance(v, str) else (v or [])
    return list(dict.fromkeys(w for w in (_text(x, 40) for x in items) if w))[:limit]


def clean(d: Any) -> Dict[str, Any]:
    """校验并补齐；不合规矩就 ValueError，网页直接把原因给用户看。"""
    if not isinstance(d, dict):
        raise ValueError("格式不对")
    cats, seen = [], {MEDIA, SILENT, NONE}
    for c in d.get("categories") or []:
        name = _text(c.get("name"), 100) if isinstance(c, dict) else ""
        if not name:
            raise ValueError("分类名字不能空着")
        if len(name) > 12 or re.search(r"[\"'<>\\/|`]", name):
            raise ValueError(f"「{name[:20]}」：名字最多 12 个字，不能带引号、尖括号、斜杠")
        if name in seen:
            raise ValueError(f"「{name}」重名了，或者是系统自带的分类")
        seen.add(name)
        color = str(c.get("color") or "").lower()
        if not re.fullmatch(r"#[0-9a-f]{6}", color):
            raise ValueError(f"「{name}」的颜色要写成 #rrggbb")
        cats.append({"name": name, "color": color, "desc": _text(c.get("desc"), 400), "keywords": _words(c.get("keywords"))})
    if not 1 <= len(cats) <= MAX_TABS:
        raise ValueError(f"分类要有 1 到 {MAX_TABS} 个")
    names = [c["name"] for c in cats]
    src = {**DEFAULT["diary"], **(d.get("diary") if isinstance(d.get("diary"), dict) else {})}
    gloss = src.get("glossary") or []
    if isinstance(gloss, str):       # 网页里一行一条：听错的=对的
        gloss = [re.split(r"\s*(?:=|→|->)\s*", ln, maxsplit=1) for ln in gloss.splitlines() if ln.strip()]
    pairs = []
    for g in gloss:
        if not isinstance(g, (list, tuple)) or len(g) != 2 or not _text(g[0], 40):
            raise ValueError("纠错词表每行写成：听错的=对的")
        pairs.append([_text(g[0], 40), _text(g[1], 40)])
    folder = _text(src.get("dir"), 500)
    if folder and not os.path.isabs(os.path.expanduser(folder)):
        raise ValueError("日记文件夹要写完整路径，例如 ~/Documents/日记")
    return {
        "categories": cats,
        "fallback": d.get("fallback") if d.get("fallback") in names else names[-1],
        "diary": {
            "enabled": bool(src.get("enabled")), "name": _text(src.get("name"), 12) or "日记",
            "category": src.get("category") if src.get("category") in names else names[0],
            "dir": folder, "about": _text(src.get("about"), 3000, line=False),
            "outline": _text(src.get("outline"), 1000, line=False), "glossary": pairs[:200],
        },
    }


def load() -> Dict[str, Any]:
    global _cache
    with _lock:
        try:
            at = os.stat(PATH).st_mtime_ns
        except OSError:
            return clean(DEFAULT)
        if _cache[0] != at:
            with open(PATH, encoding="utf-8") as f:
                _cache = (at, clean(json.load(f)))
        return json.loads(json.dumps(_cache[1]))


def save(d: Any) -> Dict[str, Any]:
    out = clean(d)
    with _lock:
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PATH)
    return out


def names() -> List[str]:
    """用户自己的分类"""
    return [c["name"] for c in load()["categories"]]


def all_names() -> List[str]:
    return names() + [MEDIA, SILENT, NONE]


def colors() -> List[Dict[str, str]]:
    """网页和手机画颜色用"""
    return [{"name": c["name"], "color": c["color"]} for c in load()["categories"]] + [
        {"name": n, "color": c} for n, c in FIXED_COLORS.items()]


def criteria() -> Dict[str, str]:
    """分类说明，给 AI 判断用"""
    return {**{c["name"]: c["desc"] or c["name"] for c in load()["categories"]}, MEDIA: MEDIA_DESC}


def normalize(cat: Any) -> str:
    c = str(cat or "").strip()
    return c if c in all_names() else NONE


def fallback() -> str:
    return load()["fallback"]


def diary() -> Dict[str, Any]:
    return load()["diary"]
