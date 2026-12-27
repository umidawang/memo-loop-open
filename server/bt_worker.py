#!/usr/bin/env python3
"""独立的短生命周期蓝牙工作子进程（由 web_app.py 宿主拉起）。

每次蓝牙操作运行在全新进程与干净的 IOBluetooth / CoreBluetooth / NSRunLoop 上下文中，
避免 macOS IOBluetoothDevice 单例在长驻进程里多次开关后丢失 RFCOMM 回调通知的问题。
"""
import argparse
import json
import os
import signal
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from band_service import (  # noqa: E402
    apply_device_settings,
    ble_peek_present,
    query_device_status,
    sync_offline_audio,
)

ABORT_FLAG = False


def _on_term(_signum, _frame) -> None:
    global ABORT_FLAG
    ABORT_FLAG = True


def emit_event(kind: str, payload) -> None:
    line = "__EVT__:" + json.dumps({"type": kind, "data": payload}, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main() -> int:
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    parser = argparse.ArgumentParser()
    parser.add_argument("--op", required=True, choices=["connect_status", "settings", "sync", "ble_peek"])
    args = parser.parse_args()

    raw_in = sys.stdin.read().strip()
    body = json.loads(raw_in) if raw_in else {}
    addr = body.get("mac") or ""

    def log(msg: str) -> None:
        emit_event("log", str(msg))

    try:
        if args.op == "ble_peek":
            found = ble_peek_present(addr=addr, scan_seconds=float(body.get("scan_seconds", 3.5)))
            emit_event("result", {"present": found})
            return 0

        if args.op == "connect_status":
            log("开始连接并读取手环状态...")
            st = query_device_status(addr=addr, log=log)
            bat_v = st.get("battery")
            lr_v = st.get("long_record")
            bat_s = f"{bat_v}%" if bat_v is not None else "未知"
            lr_s = "未知" if lr_v is None else ("开启" if lr_v else "关闭")
            log(f"状态已更新：电量 {bat_s} | 长录音={lr_s} | blockers={st.get('blockers')}")
            emit_event("result", {"device_status": st})

        elif args.op == "settings":
            log("正在向手环写入录音设置...")
            st = apply_device_settings(
                long_record=body.get("long_record"),
                quiet_enabled=body.get("quiet_enabled"),
                quiet_start_sec=int(body.get("quiet_start_sec", 79200)),
                quiet_end_sec=int(body.get("quiet_end_sec", 28800)),
                addr=addr,
                log=log,
            )
            log("设置已保存并生效")
            emit_event("result", {"device_status": st})

        elif args.op == "sync":
            mode = body.get("mode", "retain_99")
            retain_pct = float(body.get("retain_pct", 99.0))
            loop_all = bool(body.get("loop_all", False))
            items = sync_offline_audio(
                mode=mode,
                retain_pct=retain_pct,
                loop_all=loop_all,
                addr=addr,
                on_progress=lambda p: emit_event("progress", p),
                should_abort=lambda: ABORT_FLAG,
                log=log,
            )
            emit_event("result", {"exported": items})
        return 0
    except Exception as e:
        emit_event("error", str(e))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
