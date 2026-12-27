#!/usr/bin/env python3
"""同步前环境预检（Wi-Fi 频段 / 蓝牙耳机 / 手环电量）与 macOS 系统级异常通知模块。

遵循“正常静默、异常必达”原则：
- 正常同步不打扰；
- 仅在需要用户介入的场景发 macOS 通知（带冷却时间防刷屏）：
  1) Vokie 登录过期 / 鉴权失败；
  2) iCloud 将日记收成占位符（dataless / Errno 11）；
  3) 转写队列卡在某一段超过 1 小时；
  4) 手环超过 N 小时未同步。
"""
import re
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

_ENV_LOCK = threading.Lock()
_ENV_CACHE: Dict[str, Any] = {"ts": 0.0, "wifi": {}, "bt_audio": []}

_NOTIFY_LOCK = threading.Lock()
_NOTIFY_LAST: Dict[str, float] = {}

AUDIO_MINOR_TYPES = {"headphones", "headset", "speaker", "audio", "handsfree"}
AUDIO_NAME_HINTS = ("airpods", "beats", "buds", "headphone", "earphone", "earbud", "sony", "bose", "wh-", "wf-", "耳机", "音箱")


def _probe_wifi_band() -> Dict[str, Any]:
    """解析当前连接的 Wi-Fi 频段（2.4GHz / 5GHz / 6GHz）。"""
    try:
        res = subprocess.run(
            ["/usr/sbin/system_profiler", "SPAirPortDataType"],
            capture_output=True, text=True, timeout=6,
        )
        out = res.stdout or ""
        in_cur = False
        band = ""
        channel = ""
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("Current Network Information:"):
                in_cur = True
                continue
            if in_cur and s.startswith("Other Local Wi-Fi Networks:"):
                break
            if in_cur and s.startswith("Channel:"):
                channel = s.split(":", 1)[1].strip()
                m = re.search(r"\((\d+(?:\.\d+)?)\s*GHz", channel, re.I)
                if m:
                    g = m.group(1)
                    band = "2.4GHz" if g.startswith("2") else f"{g}GHz"
                break
        return {"band": band, "channel": channel, "is_24ghz": band == "2.4GHz"}
    except Exception:
        return {"band": "", "channel": "", "is_24ghz": False}


def _probe_bt_audio_devices() -> List[str]:
    """检测当前已连接的蓝牙耳机/音频设备（排除手环自身）。"""
    found: List[str] = []
    try:
        res = subprocess.run(
            ["/usr/sbin/system_profiler", "SPBluetoothDataType"],
            capture_output=True, text=True, timeout=6,
        )
        out = res.stdout or ""
        in_connected = False
        cur_name = ""
        cur_is_audio = False
        for line in out.splitlines():
            stripped = line.strip()
            indent = len(line) - len(line.lstrip(" "))
            if stripped == "Connected:":
                in_connected = True
                cur_name = ""
                cur_is_audio = False
                continue
            if stripped == "Not Connected:":
                if in_connected and cur_name and cur_is_audio:
                    found.append(cur_name)
                in_connected = False
                cur_name = ""
                cur_is_audio = False
                continue
            if not in_connected:
                continue
            # 设备名通常缩进 10 空格并以冒号结尾
            if indent <= 10 and stripped.endswith(":") and ":" not in stripped[:-1]:
                if cur_name and cur_is_audio:
                    found.append(cur_name)
                cur_name = stripped[:-1].strip()
                low = cur_name.lower()
                if "xgimi" in low or "memo loop" in low or "mp001" in low:
                    cur_name = ""
                    cur_is_audio = False
                else:
                    cur_is_audio = any(h in low for h in AUDIO_NAME_HINTS)
            elif cur_name and stripped.startswith("Minor Type:"):
                mt = stripped.split(":", 1)[1].strip().lower()
                if any(k in mt for k in AUDIO_MINOR_TYPES):
                    cur_is_audio = True
        if in_connected and cur_name and cur_is_audio:
            found.append(cur_name)
    except Exception:
        pass
    return found


def check_sync_environment(
    device_status: Optional[Dict[str, Any]] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """返回环境状态与顶部黄条提醒列表（结果缓存 25 秒，避免拖慢轮询）。"""
    now = time.time()
    with _ENV_LOCK:
        stale = force or (now - float(_ENV_CACHE.get("ts") or 0.0)) >= 25.0
        wifi = dict(_ENV_CACHE.get("wifi") or {})
        bt_audio = list(_ENV_CACHE.get("bt_audio") or [])

    if stale:
        wifi = _probe_wifi_band()
        bt_audio = _probe_bt_audio_devices()
        with _ENV_LOCK:
            _ENV_CACHE["ts"] = now
            _ENV_CACHE["wifi"] = wifi
            _ENV_CACHE["bt_audio"] = bt_audio

    warnings: List[Dict[str, str]] = []
    if wifi.get("is_24ghz"):
        warnings.append({
            "code": "wifi_24ghz",
            "level": "warn",
            "text": f"当前 Wi-Fi/热点为 2.4 GHz（{wifi.get('channel') or '2GHz'}），大段录音同步可能变慢或断流，建议切 5 GHz 后再拉取。",
        })
    if bt_audio:
        names = "、".join(bt_audio[:3])
        warnings.append({
            "code": "bt_audio",
            "level": "warn",
            "text": f"当前连着蓝牙音频设备（{names}），同步大段录音时可能与手环抢占蓝牙带宽。",
        })

    ds = device_status or {}
    if ds.get("long_record") is False:
        warnings.append({
            "code": "long_record_off",
            "level": "warn",
            "text": "检测到手环「长录音」处于关闭状态（拨杆拨绿也不会自动录），系统正在/需要重新开启长录音开关。",
        })
    bat = ds.get("battery")
    if isinstance(bat, (int, float)) and 0 <= bat <= 20 and not ds.get("charging"):
        warnings.append({
            "code": "low_battery",
            "level": "warn",
            "text": f"手环电量偏低（{int(bat)}%），请尽快充电以免长录音意外中断。",
        })

    return {
        "wifi": wifi,
        "bt_audio": bt_audio,
        "battery": bat,
        "warnings": warnings,
        "checked_at": int(now),
    }


def send_mac_notification(
    title: str,
    message: str,
    key: str = "general",
    cooldown_sec: float = 3600.0,
) -> bool:
    """发送 macOS 原生通知（同类 key 在冷却期内不重复打扰）。"""
    now = time.time()
    with _NOTIFY_LOCK:
        last = _NOTIFY_LAST.get(key, 0.0)
        if cooldown_sec > 0 and (now - last) < cooldown_sec:
            return False
        _NOTIFY_LAST[key] = now

    safe_title = (title or "Memo Loop").replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = (message or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:220]
    script = f'display notification "{safe_msg}" with title "{safe_title}" sound name "Glass"'
    try:
        subprocess.Popen(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


def notify_vokie_auth_expired(detail: str = "") -> bool:
    return send_mac_notification(
        "Memo Loop · Vokie 需要重新登录",
        f"离线转写已暂停，请打开 Vokie 重新登录后恢复。{detail[:80]}",
        key="vokie_auth",
        cooldown_sec=1800.0,
    )


def notify_vokie_blocked(reason: str, blocked_min: int, pending: int) -> bool:
    """转写连续暂停较久时提醒（只在 8–22 点发，夜里等到早上再说）。"""
    if not 8 <= time.localtime().tm_hour <= 22:
        return False
    return send_mac_notification(
        "Memo Loop · 转写已暂停",
        f"{reason}，已暂停约 {blocked_min} 分钟，还有 {pending} 条录音在等。录音不会丢，恢复后自动续转；一直不恢复请重启 Vokie。",
        key="vokie_blocked",
        cooldown_sec=2 * 3600.0,
    )


def notify_icloud_evicted(path: str) -> bool:
    return send_mac_notification(
        "Memo Loop · iCloud 文件被收成占位符",
        f"检测到 {path} 被 iCloud 回收为云端占位符，已尝试自动拉回并兜底本地缓存，请检查桌面同步状态。",
        key=f"icloud:{path}",
        cooldown_sec=3600.0,
    )


def notify_queue_stuck(name: str, elapsed_min: int) -> bool:
    return send_mac_notification(
        "Memo Loop · 转写队列疑似卡住",
        f"录音 {name} 已在转写中停留约 {elapsed_min} 分钟，请检查 Vokie 是否无响应或需要登录。",
        key=f"queue_stuck:{name}",
        cooldown_sec=3600.0,
    )


def notify_band_not_synced(hours: float, by_phone: bool = False) -> bool:
    return send_mac_notification(
        "Memo Loop · 手环长时间未同步",
        f"已超过 {hours:.1f} 小时未从手环拉取录音，"
        + ("在手机「行动」里点一下拉取录音，免得手环存满。" if by_phone else "建议打开工作台同步以防闪存覆盖。"),
        key="band_unsynced",
        cooldown_sec=4 * 3600.0,
    )


def notify_long_record_restored(ok: bool, battery: Any = None, charging: bool = False) -> bool:
    bat_txt = f"，电量 {int(battery)}%" if isinstance(battery, (int, float)) else ""
    chg_txt = "（充电中）" if charging else ""
    if ok:
        return send_mac_notification(
            "Memo Loop · 已自动恢复手环长录音",
            f"检测到手环长录音被重置为关闭，已自动重新打开{bat_txt}{chg_txt}；以后拨开侧面开关即可自动录音。",
            key="long_record_restored_ok",
            cooldown_sec=600.0,
        )
    return send_mac_notification(
        "Memo Loop · 手环长录音自动恢复失败",
        f"检测到手环长录音处于关闭状态，自动开启未生效{bat_txt}，请打开控制台手动开启长录音。",
        key="long_record_restored_fail",
        cooldown_sec=600.0,
    )
