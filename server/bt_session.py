#!/usr/bin/env python3
"""常驻单次蓝牙会话子进程（由 web_app.py 拉起）。

连接成功后保持 RFCOMM 通道在线与心跳保活，不再每次操作都断连重连：
- 通过 stdin JSON 行接收命令：status / settings / sync / abort / disconnect；
- 只有用户点击「主动断开蓝牙」、99% 断点保留收尾、或手环走出范围自然掉线时才释放通道并退出进程；
- 退出后内核完全释放 IOBluetooth 句柄，下次重连仍是 100% 干净的新进程。
"""
import argparse
import json
import os
import queue
import signal
import sys
import threading
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from band_service import (  # noqa: E402
    CMD_CH,
    OFFLINE_CH,
    REC_CH,
    _apply_settings_on_session,
    _close_session,
    _open_session,
    _query_status_on_session,
    _sync_offline_on_session,
    parse_wq_live_record,
    resolve_addr,
    save_live_vad_segment,
)
from offline_download import gm_frame, parse_gm_frames  # noqa: E402

# CH4 在线实时 VAD 长录音自动分段参数（20ms/帧 = 50 帧/秒）
LIVE_SILENCE_FLUSH_SEC = 75.0    # 连续静音 75 秒自动切片保存并送转写
LIVE_MAX_FRAMES = 45000          # 单段最多 15 分钟有效语音自动切片
LIVE_MIN_FRAMES = 75             # 至少 1.5 秒有效语音才落盘（过滤短暂摩擦/杂音）

CMD_Q: "queue.Queue[dict]" = queue.Queue()
ABORT_FLAG = False
STOP_FLAG = False


def emit(kind: str, payload) -> None:
    sys.stdout.write("__EVT__:" + json.dumps({"type": kind, "data": payload}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _stdin_reader() -> None:
    global ABORT_FLAG, STOP_FLAG
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        cmd = msg.get("cmd")
        if cmd == "abort":
            ABORT_FLAG = True
        elif cmd == "disconnect":
            ABORT_FLAG = True
            STOP_FLAG = True
            CMD_Q.put(msg)
            break
        else:
            CMD_Q.put(msg)
    STOP_FLAG = True


def _on_term(_signum, _frame) -> None:
    global ABORT_FLAG, STOP_FLAG
    ABORT_FLAG = True
    STOP_FLAG = True


def main() -> int:
    global ABORT_FLAG, STOP_FLAG
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    parser = argparse.ArgumentParser()
    parser.add_argument("--mac", default="")
    parser.add_argument("--guard-long-record", action="store_true")
    args = parser.parse_args()
    guard_active = bool(args.guard_long_record)

    def log(msg: str) -> None:
        emit("log", str(msg))

    reader = threading.Thread(target=_stdin_reader, daemon=True)
    reader.start()

    try:
        log("正在建立蓝牙长连接...")
        args.mac = resolve_addr(args.mac)
        dev, chans, sinks, pump = _open_session(args.mac, log)
    except Exception as e:
        emit("connect_error", str(e))
        return 1

    cmd_ch = chans[CMD_CH]
    cmd_sink = sinks[CMD_CH]
    off_sink = sinks[OFFLINE_CH]
    rec_sink = sinks[REC_CH]

    # CH4 在线实时 VAD 长录音采集状态（手环连着蓝牙时不写离线闪存，而是直接走 CH4 推 0x52 0x91 音频流）
    live_state = {
        "record_size": 40,
        "format_logged": False,
        "raw": bytearray(),
        "frames": [],
        "start_ts": None,
        "end_ts": None,
        "stream_cmd": 0x91,
        "last_rx_mono": 0.0,
    }

    def _flush_live(reason: str) -> None:
        frames = live_state["frames"]
        raw_chunk = bytes(live_state["raw"])
        st_ts = live_state["start_ts"]
        en_ts = live_state["end_ts"]
        scmd = live_state["stream_cmd"]
        live_state["raw"].clear()
        live_state["frames"] = []
        live_state["start_ts"] = None
        live_state["end_ts"] = None
        live_state["last_rx_mono"] = 0.0

        if not frames:
            return
        if len(frames) < LIVE_MIN_FRAMES:
            return
        try:
            item = save_live_vad_segment(
                raw_chunk,
                frames,
                start_ts=st_ts,
                end_ts=en_ts,
                stream_cmd=scmd,
                log=log,
            )
            if item:
                item["flush_reason"] = reason
                emit("live_exported", item)
        except Exception as le:
            log(f"[在线长录音] 保存失败 ({reason}): {le}")

    def _poll_live_rec() -> None:
        now_m = time.monotonic()
        if len(rec_sink.buf) >= 2:
            buf_bytes = bytes(rec_sink.buf)
            frames, first_ts, last_ts, consumed, neg_size, last_cmd = parse_wq_live_record(
                buf_bytes,
                record_size=live_state["record_size"] if live_state["format_logged"] else None,
            )
            if neg_size in (40, 49):
                live_state["record_size"] = neg_size
                if not live_state["format_logged"]:
                    live_state["format_logged"] = True
                    log(f"[在线长录音] CH4 通道已就绪（实时流帧长 {neg_size}B，静音 {int(LIVE_SILENCE_FLUSH_SEC)}s 自动分段保存）")
            if consumed > 0:
                consumed_bytes = buf_bytes[:consumed]
                del rec_sink.buf[:consumed]
                if frames:
                    was_empty = len(live_state["frames"]) == 0
                    live_state["raw"].extend(consumed_bytes)
                    live_state["frames"].extend(frames)
                    if live_state["start_ts"] is None:
                        live_state["start_ts"] = first_ts or int(time.time())
                    if last_ts is not None:
                        live_state["end_ts"] = last_ts
                    else:
                        live_state["end_ts"] = int(time.time())
                    if last_cmd is not None:
                        live_state["stream_cmd"] = last_cmd
                    live_state["last_rx_mono"] = now_m
                    if was_empty:
                        log(f"[在线长录音] 检测到实时语音流 (CH4 0x{live_state['stream_cmd']:02X})，正在持续录存...")
            elif len(rec_sink.buf) > 16384:
                # 防止异常非协议字节长期滞留
                del rec_sink.buf[:-64]

        if live_state["frames"]:
            if len(live_state["frames"]) >= LIVE_MAX_FRAMES:
                _flush_live("达到 15 分钟自动分段")
            elif live_state["last_rx_mono"] > 0 and (now_m - live_state["last_rx_mono"]) >= LIVE_SILENCE_FLUSH_SEC:
                _flush_live("静音停顿自动分段")

    emit("connected", {"mac": args.mac})
    _poll_live_rec()

    def _guard_restore_long_record(st_obj: dict) -> dict:
        if not guard_active or not isinstance(st_obj, dict):
            return st_obj
        if st_obj.get("long_record") is not False:
            return st_obj
        log("⚠️ [长录音守护] 检测到手环「长录音」处于关闭状态，正在自动恢复开启 (01/32=1)...")
        try:
            st_new = _apply_settings_on_session(
                cmd_ch, cmd_sink, pump, args.mac,
                long_record=True,
                log=log,
            )
            emit("status", st_new)
            ok = bool(st_new.get("long_record"))
            emit("long_record_restored", {
                "ok": ok,
                "battery": st_new.get("battery"),
                "charging": bool(st_new.get("charging")),
            })
            if ok:
                log("✅ [长录音守护] 已自动重新打开长录音，以后拨开侧面开关即可自动录。")
            else:
                log("❌ [长录音守护] 自动开启后回读仍为关闭，请在控制台检查。")
            return st_new
        except Exception as ge:
            log(f"❌ [长录音守护] 自动恢复失败: {ge}")
            emit("long_record_restored", {
                "ok": False,
                "battery": st_obj.get("battery"),
                "charging": bool(st_obj.get("charging")),
            })
            return st_obj

    # 连上后立刻顺手读取一次完整设备状态
    try:
        st = _query_status_on_session(cmd_ch, cmd_sink, pump, args.mac, base_ev=10)
        emit("status", st)
        bat_v = st.get("battery")
        lr_v = st.get("long_record")
        bat_s = f"{bat_v}%" if bat_v is not None else "未知"
        lr_s = "未知" if lr_v is None else ("开启" if lr_v else "关闭")
        log(f"手环已保持在线：电量 {bat_s} | 长录音={lr_s} | blockers={st.get('blockers')}")
        _guard_restore_long_record(st)
    except Exception as e:
        log(f"初始状态读取未完成: {e}")

    hb_ev = 50
    last_hb = time.time()
    disconnect_reason = "已主动断开蓝牙连接"

    try:
        while not STOP_FLAG:
            # 1. 检测链路是否被动断开（手环走远/关机）
            if cmd_sink.closed or off_sink.closed or not dev.isConnected():
                disconnect_reason = "手环蓝牙已断开（可能超出范围或已休眠/关机）"
                break

            # 2. 处理队列中的界面指令
            try:
                msg = CMD_Q.get_nowait()
            except queue.Empty:
                msg = None

            if msg is not None:
                cmd = msg.get("cmd")
                req_id = msg.get("req_id", "")
                ABORT_FLAG = False
                if cmd == "disconnect":
                    disconnect_reason = "已主动断开蓝牙，链路已释放给其他设备"
                    break
                try:
                    if cmd == "status":
                        st = _query_status_on_session(cmd_ch, cmd_sink, pump, args.mac, base_ev=10)
                        emit("status", st)
                        bat_v = st.get("battery")
                        lr_v = st.get("long_record")
                        bat_s = f"{bat_v}%" if bat_v is not None else "未知"
                        lr_s = "未知" if lr_v is None else ("开启" if lr_v else "关闭")
                        log(f"状态已刷新：电量 {bat_s} | 长录音={lr_s} | blockers={st.get('blockers')}")
                        st = _guard_restore_long_record(st)
                        emit("task_done", {"req_id": req_id, "op": "connect_status", "device_status": st})

                    elif cmd == "settings":
                        body = msg.get("body") or {}
                        if body.get("long_record") is False:
                            guard_active = False
                        elif body.get("long_record") is True and args.guard_long_record:
                            guard_active = True
                        log("正在向手环写入录音设置...")
                        st = _apply_settings_on_session(
                            cmd_ch, cmd_sink, pump, args.mac,
                            long_record=body.get("long_record"),
                            quiet_enabled=body.get("quiet_enabled"),
                            quiet_start_sec=int(body.get("quiet_start_sec", 79200)),
                            quiet_end_sec=int(body.get("quiet_end_sec", 28800)),
                            log=log,
                        )
                        emit("status", st)
                        emit("task_done", {"req_id": req_id, "op": "settings", "device_status": st})
                        log("设置已写入并生效（蓝牙保持连接）")

                    elif cmd == "sync":
                        # 若在线通道 4 已有已缓存语音，同步时顺手落盘，避免用户点击同步后还要等静音超时
                        _poll_live_rec()
                        if live_state["frames"]:
                            _flush_live("同步触发在线缓存落盘")
                        body = msg.get("body") or {}
                        mode = body.get("mode", "full_consume")
                        retain_pct = float(body.get("retain_pct", 99.0))
                        loop_all = bool(body.get("loop_all", mode != "retain_99"))
                        items = _sync_offline_on_session(
                            cmd_ch, cmd_sink, off_sink, pump,
                            mode=mode,
                            retain_pct=retain_pct,
                            loop_all=loop_all,
                            on_progress=lambda p: emit("progress", p),
                            should_abort=lambda: ABORT_FLAG,
                            log=log,
                        )
                        _poll_live_rec()
                        post_st = None
                        if guard_active and mode != "retain_99" and not ABORT_FLAG and dev.isConnected() and not cmd_sink.closed:
                            try:
                                post_st = _query_status_on_session(cmd_ch, cmd_sink, pump, args.mac, base_ev=30)
                                emit("status", post_st)
                                post_st = _guard_restore_long_record(post_st)
                            except Exception:
                                post_st = None
                        done_payload = {"req_id": req_id, "op": "sync", "exported": items}
                        if isinstance(post_st, dict):
                            done_payload["device_status"] = post_st
                        emit("task_done", done_payload)
                        if mode == "retain_99" and any(it.get("retained_in_band") for it in items):
                            disconnect_reason = "99% 断点模式已主动断开蓝牙，确保手环不清空队列"
                            break
                except Exception as e:
                    emit("task_error", {"req_id": req_id, "op": cmd, "error": str(e)})
                last_hb = time.time()
                continue

            # 3. 空闲保活 + 解析手环主动推送的电量/状态通知
            now = time.time()
            if now - last_hb >= 12.0:
                try:
                    hb_f = gm_frame(hb_ev, 0x01, 0x01)
                    hb_ev = 50 + ((hb_ev - 49) % 180)
                    cmd_ch.writeSync_length_(hb_f, len(hb_f))
                except Exception:
                    disconnect_reason = "蓝牙心跳发送失败，连接已断开"
                    break
                last_hb = now

            pump(0.08)
            _poll_live_rec()

            if len(cmd_sink.buf) >= 9:
                raw = bytes(cmd_sink.buf)
                cmd_sink.buf.clear()
                for g in parse_gm_frames(raw):
                    svc, c = g["service"], g["command"]
                    if (svc, c) == (0x01, 0x14) and g["tlvs"]:
                        try:
                            d = json.loads(g["tlvs"][0][1].decode("utf-8", "replace"))
                            if "bat" in d:
                                is_chg = bool(d.get("charging"))
                                emit("battery_push", {"battery": d.get("bat"), "charging": is_chg})
                                if is_chg and live_state["frames"]:
                                    _poll_live_rec()
                                    _flush_live("手环开始充电自动分段")
                        except Exception:
                            pass
                    elif (svc, c) == (0x01, 0x3C) and g["tlvs"]:
                        rec_on = bool(g["tlvs"][0][1][0])
                        emit("rec_push", {"recording_active": rec_on})
                        if not rec_on and live_state["frames"]:
                            _poll_live_rec()
                            _flush_live("手环暂停录音自动分段")
    finally:
        try:
            _poll_live_rec()
            if live_state["frames"]:
                _flush_live("蓝牙断开前自动保存")
        except Exception:
            pass
        _close_session(dev, chans, pump)
        emit("disconnected", disconnect_reason)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
