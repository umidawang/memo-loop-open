#!/usr/bin/env python3
"""三层「媒体外放（刷抖音/看视频/播客）」检测与本人声纹比对模块（纯 numpy 实现，零额外重型依赖）。

Layer 1（声学物理特征）：
  - 低频能量比 (85-280 Hz / 400-3500 Hz)：手机小喇叭低频滚降明显，真人近距发声低频更厚；
  - 响度动态范围 (p90 - p25 dB) & BGM 持续底噪比 (p20 / p80)：短视频常做响度压限且带持续 BGM。
Layer 2（本人声纹比对）：
  - 基于用户 4 种真实发声状态（正常聊天 / 小声碎碎念 / 户外抬高音量 / 中英夹杂）建立 19 维 MFCC + F0 基频模板；
  - 滑窗计算每段人声与本人 4 模板的最大余弦相似度，输出 owner_match_pct / owner_avg_sim / owner_max_sim。
Layer 3（说话人切换 + 文本节奏信号）：
  - 结合 Vokie 的 speaker 数量与短视频口播特征词，综合给出 media_score (0~1) 与判定标签。
"""
import datetime
import json
import math
import os
import wave
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from config import HOME_DIR

VOICEPRINT_DIR = os.path.join(HOME_DIR, "voiceprint")
OWNER_WAV_PATH = os.path.join(VOICEPRINT_DIR, "owner_ref_16k.wav")
OWNER_PROFILE_PATH = os.path.join(VOICEPRINT_DIR, "owner_profile.json")

MEDIA_TEXT_CUES = [
    "本期视频", "欢迎收看", "点赞关注", "一键三连", "评论区", "家人们", "老铁",
    "关注我", "点个关注", "订阅", "下期见", "节目的最后", "扣1", "扣2", "上链接",
    "左下角", "主页", "主播", "直播间", "大家好我是", "哈喽大家好", "欢迎来到",
    "今天我们来聊聊", "今天给大家分享", "关注点赞", "转发收藏", "带货", "加盟",
]

_MEL_CACHE: Dict[Tuple[int, int, int], np.ndarray] = {}
_DCT_CACHE: Dict[Tuple[int, int], np.ndarray] = {}
_PROFILE_CACHE: Dict[str, Any] = {"mtime": 0.0, "data": None}


def _read_wav_mono_16k(wav_path: str) -> Tuple[np.ndarray, int]:
    with wave.open(wav_path, "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    if n <= 0 or sw != 2:
        return np.zeros(0, dtype=np.float32), sr or 16000
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    if sr != 16000 and sr > 0 and len(pcm) > 0:
        # 轻量线性重采样到 16kHz
        new_len = int(round(len(pcm) * 16000.0 / sr))
        x_old = np.linspace(0.0, 1.0, len(pcm), endpoint=False)
        x_new = np.linspace(0.0, 1.0, max(1, new_len), endpoint=False)
        pcm = np.interp(x_new, x_old, pcm).astype(np.float32)
        sr = 16000
    return pcm, sr


def _mel_filterbank(sr: int = 16000, n_fft: int = 512, n_mels: int = 32) -> np.ndarray:
    key = (sr, n_fft, n_mels)
    if key in _MEL_CACHE:
        return _MEL_CACHE[key]
    fmin, fmax = 80.0, min(7600.0, sr / 2.0)
    mel_min = 2595.0 * math.log10(1.0 + fmin / 700.0)
    mel_max = 2595.0 * math.log10(1.0 + fmax / 700.0)
    mels = np.linspace(mel_min, mel_max, n_mels + 2)
    hz = 700.0 * (10.0 ** (mels / 2595.0) - 1.0)
    bins = np.floor((n_fft + 1) * hz / sr).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center <= left:
            center = left + 1
        if right <= center:
            right = center + 1
        for k in range(left, min(center, fb.shape[1])):
            fb[m - 1, k] = (k - left) / float(center - left)
        for k in range(center, min(right, fb.shape[1])):
            fb[m - 1, k] = (right - k) / float(right - center)
    _MEL_CACHE[key] = fb
    return fb


def _dct_matrix(n_mels: int = 32, n_mfcc: int = 20) -> np.ndarray:
    key = (n_mels, n_mfcc)
    if key in _DCT_CACHE:
        return _DCT_CACHE[key]
    n = np.arange(n_mels, dtype=np.float32)
    k = np.arange(n_mfcc, dtype=np.float32)[:, None]
    mat = np.cos(math.pi * k * (n[None, :] + 0.5) / n_mels) * math.sqrt(2.0 / n_mels)
    _DCT_CACHE[key] = mat.astype(np.float32)
    return _DCT_CACHE[key]


def _extract_frame_features(pcm: np.ndarray, sr: int = 16000) -> Dict[str, Any]:
    """提取逐帧能量、频带比、20维MFCC 与 F0 估计。"""
    frame_len = 400  # 25ms
    hop = 160        # 10ms
    n_fft = 512
    if len(pcm) < frame_len * 4:
        return {"voiced_count": 0}

    n_frames = 1 + (len(pcm) - frame_len) // hop
    # 最多取 24000 帧（4 分钟采样分析，长文件均匀抽帧保证毫秒级速度）
    if n_frames > 24000:
        stride_f = max(1, n_frames // 24000)
        idx = np.arange(0, n_frames, stride_f)
    else:
        idx = np.arange(n_frames)

    starts = idx * hop
    frames = np.stack([pcm[s : s + frame_len] for s in starts], axis=0)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    db = 20.0 * np.log10(rms + 1e-9)

    # 自适应 VAD 门限
    p20_db = float(np.percentile(db, 20))
    p85_db = float(np.percentile(db, 85))
    vad_th = max(p20_db + 7.5, -46.0)
    if p85_db - p20_db < 6.0 and p85_db > -36.0:
        # 持续高底噪/强压缩外放视频：放宽相对门限
        vad_th = max(p20_db + 2.0, -40.0)
    voiced_mask = db >= vad_th
    voiced_idx = np.where(voiced_mask)[0]
    if len(voiced_idx) < 12:
        return {"voiced_count": int(len(voiced_idx)), "db": db}

    # 预加重 + 加窗 + FFT
    pre = np.concatenate([frames[:, :1], frames[:, 1:] - 0.97 * frames[:, :-1]], axis=1)
    win = np.hamming(frame_len).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * win, n=n_fft, axis=1)) ** 2  # 未预加重谱用于频带能量比
    spec_pre = np.abs(np.fft.rfft(pre * win, n=n_fft, axis=1)) ** 2

    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    low_band = (freqs >= 85.0) & (freqs <= 280.0)
    mid_band = (freqs >= 400.0) & (freqs <= 3500.0)
    high_band = (freqs >= 3500.0) & (freqs <= 7200.0)

    v_spec = spec[voiced_idx]
    e_low = np.sum(v_spec[:, low_band], axis=1)
    e_mid = np.sum(v_spec[:, mid_band], axis=1) + 1e-12
    e_high = np.sum(v_spec[:, high_band], axis=1)
    low_ratio = float(np.median(e_low / e_mid))
    high_ratio = float(np.median(e_high / e_mid))

    # 响度动态范围 & BGM 持续底噪比
    active_db = db[voiced_idx]
    dyn_range_db = float(np.percentile(db, 90) - np.percentile(db, 25))
    bgm_floor_ratio = float(np.percentile(rms, 20) / (np.percentile(rms, 80) + 1e-9))

    # 频谱平坦度 (Wiener entropy) 在低谷帧 vs 人声帧
    geo_mean = np.exp(np.mean(np.log(v_spec[:, 3:200] + 1e-12), axis=1))
    arith_mean = np.mean(v_spec[:, 3:200], axis=1) + 1e-12
    flatness = float(np.median(geo_mean / arith_mean))

    # MFCC (保留 c2..c19 共 18 维：去掉 c0 响度与 c1 麦克风频响倾斜，跨设备稳健得多)
    fb = _mel_filterbank(sr, n_fft, 32)
    dct = _dct_matrix(32, 20)
    mel_e = np.log(np.matmul(spec_pre[voiced_idx], fb.T) + 1e-9)
    mfcc_all = np.matmul(mel_e, dct.T)[:, 2:20]  # (Nv, 18)

    # 抽样估计 F0（男声/女声基频，80~320 Hz）
    step_f0 = max(1, len(voiced_idx) // 120)
    f0_vals = []
    min_lag, max_lag = int(sr / 320), int(sr / 80)  # 50..200
    for fi in voiced_idx[::step_f0]:
        fr = frames[fi]
        fr = fr - np.mean(fr)
        ac = np.correlate(fr, fr, mode="full")[frame_len - 1 :]
        if ac[0] <= 1e-7:
            continue
        seg = ac[min_lag : min(max_lag, len(ac))]
        if len(seg) < 5:
            continue
        peak_i = int(np.argmax(seg))
        if seg[peak_i] / ac[0] > 0.38:
            f0_vals.append(float(sr) / float(min_lag + peak_i))

    f0_med = float(np.median(f0_vals)) if len(f0_vals) >= 5 else 0.0
    f0_p25 = float(np.percentile(f0_vals, 25)) if len(f0_vals) >= 5 else 0.0
    f0_p75 = float(np.percentile(f0_vals, 75)) if len(f0_vals) >= 5 else 0.0

    return {
        "voiced_count": int(len(voiced_idx)),
        "total_frames": int(len(idx)),
        "voiced_idx": voiced_idx,
        "mfcc": mfcc_all,
        "low_freq_ratio": round(low_ratio, 4),
        "high_freq_ratio": round(high_ratio, 4),
        "dyn_range_db": round(dyn_range_db, 2),
        "bgm_floor_ratio": round(bgm_floor_ratio, 4),
        "spectral_flatness": round(flatness, 4),
        "f0_median_hz": round(f0_med, 1),
        "f0_p25_hz": round(f0_p25, 1),
        "f0_p75_hz": round(f0_p75, 1),
    }


def _l2_norm(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-9 else v


def enroll_owner_voiceprint(wav_path: str = OWNER_WAV_PATH, profile_path: str = OWNER_PROFILE_PATH) -> Dict[str, Any]:
    """从 4 段式参考录音提取本人声纹模板并保存到本地。"""
    pcm, sr = _read_wav_mono_16k(wav_path)
    dur_sec = len(pcm) / float(sr) if sr else 0.0
    if dur_sec < 8.0:
        raise ValueError(f"参考音频过短 ({dur_sec:.1f}s)，建议至少 15 秒")

    full_feat = _extract_frame_features(pcm, sr)
    if full_feat.get("voiced_count", 0) < 100:
        raise ValueError("参考音频中未检测到足够清晰的人声")

    mfcc_all = full_feat["mfcc"]
    global_mean = np.mean(mfcc_all, axis=0)
    global_std = np.std(mfcc_all, axis=0) + 1e-6

    # 将整段参考音按 4 个时间区间切分（对应 4 种发声模式），提取 4 个模式向量 + 1 个全局向量
    mode_vectors: List[List[float]] = []
    mode_names = ["normal", "whisper_dictation", "loud_outdoor", "bilingual"]
    n_modes = 4
    chunk_len = len(pcm) // n_modes
    for i in range(n_modes):
        sub = pcm[i * chunk_len : (i + 1) * chunk_len if i < n_modes - 1 else len(pcm)]
        sf = _extract_frame_features(sub, sr)
        if sf.get("voiced_count", 0) >= 30:
            vec = _l2_norm(np.mean(sf["mfcc"], axis=0))
            mode_vectors.append([round(float(x), 6) for x in vec])

    global_vec = _l2_norm(global_mean)
    profile = {
        "version": 1,
        "enrolled_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_wav": wav_path,
        "duration_sec": round(dur_sec, 2),
        "voiced_frames": full_feat["voiced_count"],
        "global_vec": [round(float(x), 6) for x in global_vec],
        "global_std": [round(float(x), 6) for x in global_std],
        "mode_names": mode_names[: len(mode_vectors)],
        "mode_vecs": mode_vectors,
        "baseline": {
            "low_freq_ratio": full_feat["low_freq_ratio"],
            "high_freq_ratio": full_feat["high_freq_ratio"],
            "dyn_range_db": full_feat["dyn_range_db"],
            "bgm_floor_ratio": full_feat["bgm_floor_ratio"],
            "f0_median_hz": full_feat["f0_median_hz"],
            "f0_p25_hz": full_feat["f0_p25_hz"],
            "f0_p75_hz": full_feat["f0_p75_hz"],
        },
    }

    os.makedirs(os.path.dirname(profile_path), exist_ok=True)
    with open(profile_path, "w", encoding="utf-8") as f:
        json.dump(profile, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(profile_path, 0o600)
    except OSError:
        pass
    _PROFILE_CACHE["mtime"] = 0.0
    return profile


def load_owner_profile(profile_path: str = OWNER_PROFILE_PATH) -> Optional[Dict[str, Any]]:
    if not os.path.isfile(profile_path):
        return None
    try:
        mt = os.path.getmtime(profile_path)
        if _PROFILE_CACHE["data"] is not None and _PROFILE_CACHE["mtime"] == mt:
            return _PROFILE_CACHE["data"]
        with open(profile_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        _PROFILE_CACHE["mtime"] = mt
        _PROFILE_CACHE["data"] = data
        return data
    except Exception:
        return None


def analyze_audio_media_and_voice(
    wav_path: str,
    segments: Optional[List[Dict[str, Any]]] = None,
    text: str = "",
) -> Dict[str, Any]:
    """对单条录音执行三层分析：声学物理特征 + 本人声纹命中率 + 文本/说话人外放判定。"""
    if not wav_path or not os.path.isfile(wav_path):
        return {"ok": False, "media_score": 0.0, "is_media_likely": False}

    pcm, sr = _read_wav_mono_16k(wav_path)
    feat = _extract_frame_features(pcm, sr)
    if feat.get("voiced_count", 0) < 15:
        return {
            "ok": True,
            "voiced_frames": feat.get("voiced_count", 0),
            "media_score": 0.0,
            "is_media_likely": False,
            "owner_enrolled": load_owner_profile() is not None,
            "owner_match_pct": 0.0,
            "hint": "人声极少/静音",
        }

    profile = load_owner_profile()
    mfcc = feat["mfcc"]  # (Nv, 19)

    owner_match_pct = 0.0
    owner_avg_sim = 0.0
    owner_max_sim = 0.0
    owner_enrolled = profile is not None

    if profile:
        templates = [np.array(profile["global_vec"], dtype=np.float32)]
        for mv in profile.get("mode_vecs") or []:
            templates.append(np.array(mv, dtype=np.float32))
        T = np.stack(templates, axis=0)  # (K, 19)

        # 按每 120 个有声帧（~1.2 秒有效语音）做滑窗比对，捕捉「穿插说话」和「全程陌生人外放」
        win_n = min(150, len(mfcc))
        hop_n = max(40, win_n // 2)
        sims = []
        for s in range(0, max(1, len(mfcc) - win_n + 1), hop_n):
            w_vec = _l2_norm(np.mean(mfcc[s : s + win_n], axis=0))
            sim = float(np.max(np.matmul(T, w_vec)))
            sims.append(sim)
        if not sims:
            w_vec = _l2_norm(np.mean(mfcc, axis=0))
            sims = [float(np.max(np.matmul(T, w_vec)))]
        sims_arr = np.array(sims, dtype=np.float32)
        owner_avg_sim = round(float(np.mean(sims_arr)), 4)
        owner_max_sim = round(float(np.max(sims_arr)), 4)
        # c2..c19 跨设备（手机/手环）余弦相似度 >= 0.30 视为命中本人频谱轮廓，结合 F0 基频共同判定
        owner_f0 = float((profile.get("baseline") or {}).get("f0_median_hz") or 115.0)
        cur_f0 = float(feat.get("f0_median_hz") or 0.0)
        f0_close = (cur_f0 > 0) and (abs(cur_f0 - owner_f0) <= 42.0)
        sim_th = 0.25 if f0_close else 0.42
        owner_match_pct = round(float(np.mean(sims_arr >= sim_th) * 100.0), 1)

    # Layer 1 声学物理得分（0~0.50）
    low_r = feat["low_freq_ratio"]
    dyn_db = feat["dyn_range_db"]
    bgm_r = feat["bgm_floor_ratio"]
    base_low = (profile or {}).get("baseline", {}).get("low_freq_ratio", 2.0)

    acoustic_score = 0.0
    reasons: List[str] = []
    if low_r < min(0.65, base_low * 0.22):
        acoustic_score += 0.26
        reasons.append(f"低频偏薄({low_r:.2f})")
    elif low_r < min(1.10, base_low * 0.32):
        acoustic_score += 0.12
    if bgm_r > 0.28:
        acoustic_score += 0.20
        reasons.append(f"持续BGM/底噪({bgm_r:.2f})")
    elif bgm_r > 0.21:
        acoustic_score += 0.09
    if dyn_db < 12.5:
        acoustic_score += 0.14
        reasons.append(f"响度被压缩({dyn_db:.1f}dB)")

    # Layer 2 声纹 + 基频缺席得分（-0.35 ~ +0.35）
    voice_score = 0.0
    if owner_enrolled:
        owner_f0 = float((profile.get("baseline") or {}).get("f0_median_hz") or 115.0)
        cur_f0 = float(feat.get("f0_median_hz") or 0.0)
        f0_far = (cur_f0 > 0) and (abs(cur_f0 - owner_f0) > 55.0)
        if owner_match_pct == 0.0 and owner_max_sim < 0.15:
            voice_score += 0.34
            reasons.append(f"未检出本人声纹(max={owner_max_sim:.2f})")
        elif owner_match_pct < 12.0 and owner_avg_sim < 0.10:
            voice_score += 0.22
            reasons.append(f"本人声纹占比极低({owner_match_pct:.0f}%)")
        elif owner_match_pct >= 35.0:
            # 明确命中本人声纹，直接大幅抑制外放误报
            voice_score -= 0.35
        if f0_far and owner_match_pct < 20.0:
            voice_score += 0.10
            reasons.append(f"音高偏离本人({cur_f0:.0f}Hz)")

    # Layer 3 说话人切换 & 文本口播线索（0~0.35）
    speakers = set()
    for seg in (segments or []):
        sp = str(seg.get("speaker") or "").strip()
        if sp:
            speakers.add(sp)
    speaker_count = len(speakers)
    txt = str(text or "")
    cue_hits = [c for c in MEDIA_TEXT_CUES if c in txt]

    behavior_score = 0.0
    if len(cue_hits) >= 2:
        behavior_score += 0.28
        reasons.append(f"命中口播词({'/'.join(cue_hits[:3])})")
    elif len(cue_hits) == 1:
        behavior_score += 0.14
        reasons.append(f"含口播词({cue_hits[0]})")
    if speaker_count >= 3 and owner_match_pct < 15.0:
        behavior_score += 0.15
        reasons.append(f"多陌生人轮换({speaker_count}人)")

    media_score = round(max(0.0, min(1.0, acoustic_score + voice_score + behavior_score)), 3)
    is_media_likely = media_score >= 0.58

    if is_media_likely:
        verdict = "高度疑似手机外放/刷视频"
    elif owner_enrolled and owner_match_pct >= 40.0:
        verdict = f"本人真人发声为主(命中{owner_match_pct:.0f}%)"
    elif media_score >= 0.38:
        verdict = "可能含背景外放或他人长段讲话"
    else:
        verdict = "正常现场语音"

    hint = (
        f"{verdict} | 外放分={media_score:.2f} | "
        f"本人声纹命中={owner_match_pct:.0f}%(均{owner_avg_sim:.2f}/高{owner_max_sim:.2f}) | "
        f"低频比={low_r:.2f}, 动态={dyn_db:.1f}dB, BGM底噪={bgm_r:.2f}"
    )
    if reasons:
        hint += " | 线索: " + "、".join(reasons)

    return {
        "ok": True,
        "owner_enrolled": owner_enrolled,
        "owner_match_pct": owner_match_pct,
        "owner_avg_sim": owner_avg_sim,
        "owner_max_sim": owner_max_sim,
        "low_freq_ratio": low_r,
        "high_freq_ratio": feat["high_freq_ratio"],
        "dyn_range_db": dyn_db,
        "bgm_floor_ratio": bgm_r,
        "f0_median_hz": feat["f0_median_hz"],
        "speaker_count": speaker_count,
        "media_cue_hits": cue_hits[:5],
        "media_score": media_score,
        "is_media_likely": is_media_likely,
        "verdict": verdict,
        "reasons": reasons,
        "hint": hint,
    }
