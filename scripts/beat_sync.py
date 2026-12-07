#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
beat_sync.py —— 音乐卡点（beat-cut）+ 镜内曲线变速 视频自动生成器（纯本地，零付费额度）

原理：切点由音乐决定，素材只是被裁剪/变速去填满每个槽位。

1) 节拍：直接从音频 30–160Hz 低频能量里检出每一次底鼓冲击（kick_times），
   切点落在真实鼓击时刻上，不是靠频谱通量推出来的“拍点”，因此整首不会漂。
2) 槽位：每 N 次鼓击一刀（--beats-per-cut），镜长 = 相邻两刀的时间差，由音乐决定。
3) 镜头库：每个素材用 scdet 按场景切开，一个场景 = 一个可用镜头，镜内不跨场景；
   黑场、纯色、几乎静止的片段自动剔除。
4) 速度：每镜平均速度 base = 镜头长度 / 槽长（夹在 --min-speed..--max-speed），
   再叠一条 whip（快→正常→快）或 sin（正常→快→正常）曲线；曲线归一化后乘 base，
   所以 ∫v(t)dt 恒等于槽长 —— 变速完刚好和节拍等长，切点分毫不差。
5) 编码：帧数按“绝对时间轴”取整（round(边界*fps) 相减），避免逐镜取整累积漂移；
   rawvideo 直送 x264，一次成型并挂上音乐。

依赖：numpy + ffmpeg（PATH 或通过 FFMPEG/FFPROBE 环境变量指定）

用法
  python beat_sync.py analyze -m music.mp3                       # 看节拍/BPM
  python beat_sync.py build -m music.mp3 -c ./clips -o out.mp4   # 出片
  python beat_sync.py build -m music.mp3 -c ./clips -o out.mp4 --dry-run   # 只看排片计划
  python beat_sync.py check -m music.mp3 -o out.mp4             # 核对切点与鼓点的偏差
"""

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time

import numpy as np

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")


# ---------------------------------------------------------------- 基础工具
def probe(path):
    """读取媒体信息：时长 / 宽高 / 帧率 / 是否含音轨"""
    cmd = [
        FFPROBE, "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate",
        "-of", "json", path,
    ]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {path}\n{out.stderr}")
    data = json.loads(out.stdout)
    info = {"duration": float(data.get("format", {}).get("duration", 0.0)),
            "width": 0, "height": 0, "fps": 30.0, "has_audio": False}
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and not info["width"]:
            info["width"], info["height"] = int(s["width"]), int(s["height"])
            for key in ("avg_frame_rate", "r_frame_rate"):
                fr = s.get(key, "0/1")
                try:
                    num, den = fr.split("/")
                    val = float(num) / float(den) if float(den) else 0.0
                except Exception:
                    val = 0.0
                if val > 0:
                    info["fps"] = val
                    break
        elif s.get("codec_type") == "audio":
            info["has_audio"] = True
    return info


def load_audio(path, sr=44100):
    """解码成单声道 float32（-vn 丢掉视频，避免解析视频轨）"""
    cmd = [FFMPEG, "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1"]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"解码音频失败: {path}\n{p.stderr.decode('utf-8', 'ignore')[:500]}")
    y = np.frombuffer(p.stdout, dtype="<f4").astype(np.float32)
    if y.size == 0:
        raise RuntimeError(f"没有解出音频: {path}")
    return y


# ---------------------------------------------------------------- 节拍分析
def onset_envelope(y, sr, hop=512, n_fft=1024):
    """对数频谱通量（spectral flux）：对起音（鼓点、和弦变化）最敏感"""
    if y.size < n_fft:
        y = np.pad(y, (0, n_fft - y.size))
    n = 1 + (y.size - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n)[:, None]
    win = np.hanning(n_fft).astype(np.float32)
    spec = np.abs(np.fft.rfft(y[idx] * win, axis=1)).astype(np.float32)
    spec = np.log1p(spec * 200.0)
    flux = np.maximum(0.0, np.diff(spec, axis=0)).sum(axis=1)
    env = np.concatenate([[0.0], flux])
    k = int(sr / hop)
    if env.size > k > 1:
        kernel = np.ones(k, dtype=np.float32) / k
        env = env - np.convolve(env, kernel, mode="same")
    env = np.maximum(env, 0.0)
    m = env.max()
    if m > 0:
        env = env / m
    return env


def estimate_period(env, hop, sr, bpm_lo=60.0, bpm_hi=200.0, prefer=None):
    """自相关估计主周期（帧）。给了 --bpm 就在该值附近锁定，避免“半拍/双拍”八度误判"""
    e = env - env.mean()
    ac = np.correlate(e, e, mode="full")[e.size - 1:]
    ac = ac / (ac[0] + 1e-9)
    if prefer:
        span = prefer * 0.08
        bpm_lo, bpm_hi = max(40.0, prefer - span), prefer + span
    lo = max(2, int(round(60.0 * sr / hop / bpm_hi)))
    hi = min(ac.size - 1, int(round(60.0 * sr / hop / bpm_lo)))
    best_lag, best_score = lo, -1e9
    for lag in range(lo, hi + 1):
        s = ac[lag]
        if not prefer:
            bpm = 60.0 * sr / hop / lag
            prior = math.exp(-0.5 * ((bpm - 126.0) / 26.0) ** 2)
            s = s * (0.55 + 0.9 * prior)
            if 2 * lag < ac.size:
                s += 0.12 * ac[2 * lag]
        if s > best_score:
            best_score, best_lag = s, lag
    return best_lag


def low_band_env(y, sr, hop=128, n_fft=1024, lo=30.0, hi=160.0):
    """低频(底鼓/kick)能量包络：这才是人耳听到的“鼓点”，全频谱通量会被军鼓/镲片带偏"""
    n = 1 + (y.size - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n)[:, None]
    spec = np.abs(np.fft.rfft(y[idx] * np.hanning(n_fft).astype(np.float32), axis=1))
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    low = spec[:, (freqs >= lo) & (freqs <= hi)].sum(axis=1)
    low = low / (low.max() + 1e-9)
    return low, hop / sr


def beat_kick_scores(y, sr, beats):
    """给每个拍点打一个“鼓点强度”分：±30/50ms 窗口内的低频能量峰值"""
    env, dt = low_band_env(y, sr)
    t = np.arange(env.size) * dt
    out = np.zeros(len(beats))
    for i, b in enumerate(beats):
        w = env[(t >= b - 0.03) & (t <= b + 0.05)]
        out[i] = w.max() if w.size else 0.0
    return out


def kick_times(y, sr, th_rel=0.35, min_gap=0.25, hop=128, n_fft=1024):
    """直接检测底鼓的低频冲击时刻：这是“鼓点”本身，比按谱通量推拍点更贴地
    返回的每个点都是一次真实鼓击，切点直接落在这些点上就不会有漂移"""
    env, dt = low_band_env(y, sr, hop, n_fft)
    t = np.arange(env.size) * dt
    th = env.max() * th_rel
    peaks = []
    for i in range(1, env.size - 1):
        if env[i] >= th and env[i] >= env[i - 1] and env[i] > env[i + 1]:
            if peaks and t[i] - t[peaks[-1]] < min_gap:
                if env[i] > env[peaks[-1]]:
                    peaks[-1] = i
            else:
                peaks.append(i)
    return t[peaks]


def track_beats(env, period, tightness=110.0):
    """Ellis 2007 动态规划拍点跟踪：全局节拍序列，速度可以小幅漂移"""
    n = env.size
    local = env.astype(np.float64)
    cum = np.zeros(n)
    back = -np.ones(n, dtype=np.int32)
    lo = max(1, int(round(period * 0.55)))
    hi = int(round(period * 2.1))
    for i in range(n):
        j0, j1 = max(0, i - hi), i - lo
        if j1 < j0:
            cum[i], back[i] = local[i], -1
            continue
        js = np.arange(j0, j1 + 1)
        penalty = tightness * (np.log((i - js) / period)) ** 2
        score = cum[j0:j1 + 1] - penalty
        k = int(np.argmax(score))
        if score[k] > 1e-9:
            cum[i] = local[i] + score[k]
            back[i] = js[k]
        else:
            cum[i] = local[i]
    tail = cum[-int(period * 4):] if n > int(period * 4) else cum
    start = int(np.argmax(tail)) + (n - tail.size)
    beats, cur = [], start
    while cur >= 0:
        beats.append(cur)
        cur = back[cur]
    beats.reverse()
    return beats


def refine_beats(beats, env, hop, sr, win_ms=45):
    """把每个拍点微调到附近 onset 峰值（消除 ~10ms 级误差）"""
    w = int(round(win_ms / 1000.0 * sr / hop))
    out = []
    for b in beats:
        a, z = max(0, b - w), min(env.size, b + w + 1)
        out.append(a + int(np.argmax(env[a:z])))
    return out


def analyze_music(path, bpm_hint=None, hop=512, sr=44100):
    y = load_audio(path, sr)
    env = onset_envelope(y, sr, hop, 1024)
    period = estimate_period(env, hop, sr, prefer=bpm_hint)
    frames = refine_beats(track_beats(env, period), env, hop, sr)
    times = np.array(frames, dtype=np.float64) * hop / sr
    times = times[times < y.size / sr]

    if times.size >= 4:
        idx = np.arange(times.size)
        slope, intercept = np.polyfit(idx, times, 1)
        resid = times - (intercept + slope * idx)
        rms = float(np.sqrt((resid ** 2).mean()) * 1000)
    else:
        slope, intercept, rms = period * hop / sr, float(times[0]) if times.size else 0.0, 0.0

    return {
        "duration": float(y.size / sr),
        "bpm": float(60.0 / slope),
        "period": float(slope),
        "phase": float(intercept),
        "resid_ms": rms,
        "bpm_autocorr": float(60.0 * sr / hop / period),
        "beats": times.tolist(),
    }


# ---------------------------------------------------------------- 速度曲线
def speed_profile(u, d, peak, curve="sin", hold=0.22):
    """u: 分镜内相对时间(0..d) 数组；返回瞬时速度倍数"""
    x = np.clip(u / d, 0.0, 1.0)
    if curve == "sin":
        v = 1.0 + (peak - 1.0) * np.sin(np.pi * x)
    elif curve == "whip":
        v = 1.0 + (peak - 1.0) * (np.cos(np.pi * x) ** 2)
    elif curve == "ease-out":
        v = 1.0 + (peak - 1.0) * np.exp(-3.2 * x)
    elif curve == "ease-in":
        v = 1.0 + (peak - 1.0) * np.exp(-3.2 * (1.0 - x))
    elif curve == "ease":
        v = 1.0 + (peak - 1.0) * np.sin(np.pi * x) ** 2
    elif curve == "plateau":
        rise = np.clip((x - 0.05) / max(hold, 1e-3), 0.0, 1.0)
        fall = np.clip((1.0 - 0.05 - x) / max(hold, 1e-3), 0.0, 1.0)
        v = 1.0 + (peak - 1.0) * np.minimum(rise, fall)
    else:
        raise ValueError(f"未知速度曲线: {curve}")
    return v


def source_timeline(d, peak, curve, fps_fine=2000, hold=0.22, base=1.0):
    """数值积分得到 输出时间 -> 源时间 的映射表 (u, s, v)

    base = 镜内的“平均速度”：素材长就 >1（快放），素材短就 <1（慢放），
    peak 只控制曲线起伏的幅度。这样镜头时长始终由音乐决定，素材只是被拉伸/压缩去填满它。
    """
    u = np.linspace(0.0, d, fps_fine)
    v = speed_profile(u, d, peak, curve, hold)
    if base and abs(base - 1.0) > 1e-9:
        v = v * (base / (v.mean() + 1e-9))
    s = np.concatenate([[0.0], np.cumsum((v[1:] + v[:-1]) * 0.5 * np.diff(u))])
    return u, s, v


def detect_scenes(path, th=10.0, min_len=0.4, dur=None):
    """把素材按场景切开：返回 [(start, end)]，镜头内部不再跨场景"""
    p = subprocess.run([FFMPEG, "-hide_banner", "-i", path,
                        "-vf", f"scdet=threshold={th}", "-f", "null", "-"],
                       capture_output=True, text=True)
    times = sorted(float(x) for x in re.findall(r"lavfi\.scd\.time: ([\d.]+)", p.stderr))
    merged = []
    for t in times:
        if not merged or t - merged[-1] >= 0.22:
            merged.append(t)
    if not dur:
        dur = probe(path)["duration"]
    edges = [0.0] + [t for t in merged if 0.05 < t < dur - 0.05] + [dur]
    shards = []
    for i in range(len(edges) - 1):
        s0, e0 = edges[i], edges[i + 1]
        if e0 - s0 < min_len and shards:
            shards[-1] = (shards[-1][0], e0)
            continue
        shards.append((s0, e0))
    return [(s0 + 0.06, e0 - 0.06) for (s0, e0) in shards if e0 - s0 > 0.35]


def luma_profile(path, fps=4, w=64, h=36):
    """极低成本地看一遍素材的亮度曲线：用来剔除“黑场 / 静止 / 空镜”片段"""
    p = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-vf",
                        f"fps={fps},scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                       capture_output=True)
    buf = np.frombuffer(p.stdout, dtype=np.uint8)
    n = buf.size // (w * h)
    if n == 0:
        return None
    arr = buf[:n * w * h].reshape(n, h, w).astype(np.float32)
    return arr.mean(axis=(1, 2)), arr.std(axis=(1, 2)), fps


def luma_ok(prof, t0, t1, min_mean=34.0, min_std=9.0):
    """片段区间内平均亮度/细节是否够：黑场、纯色、静止画面会在这里被筛掉"""
    if prof is None:
        return True
    mean, std, fps = prof
    a = max(0, int(t0 * fps))
    b = min(len(mean), max(a + 1, int(t1 * fps)))
    if b <= a:
        return True
    if float(mean[a:b].mean()) < min_mean or float(std[a:b].mean()) < min_std:
        return False
    mid = (a + b) // 2
    return float(mean[mid]) >= min_mean * 0.75


# ---------------------------------------------------------------- 帧管道
class FrameReader:
    """按需流式解码某个素材区间，输出 yuv420p 原始帧（避免一次性吃满内存）"""

    PRE = 0.3

    def __init__(self, path, in_t, dur, w, h, fps, cover=True, pre_scaled=False):
        parts = []
        if not pre_scaled:
            if cover:
                parts.append(f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h}")
            else:
                parts.append(f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                             f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black")
        parts.append(f"fps={fps}")
        pre = min(self.PRE, max(0.0, in_t))
        parts.append(f"trim=start={pre:.4f},setpts=PTS-STARTPTS,setsar=1,format=yuv420p")
        vf = ",".join(parts)
        cmd = [FFMPEG, "-v", "error", "-ss", f"{in_t - pre:.4f}", "-t", f"{dur + pre + 0.2:.4f}",
               "-i", path, "-vf", vf, "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  bufsize=w * h * 3)
        self.size = w * h * 3 // 2
        self.buf = bytearray(self.size)
        self.view = memoryview(self.buf)
        self.idx = -1
        self.last = bytes(self.size)
        self.prev = b""
        self.acc = None
        self.acc_n = 0

    @staticmethod
    def _blend(a, b, w):
        """两帧线性混合，模拟变速时的运动模糊拖影"""
        x = np.frombuffer(a, dtype=np.uint8).astype(np.uint16)
        y = np.frombuffer(b, dtype=np.uint8).astype(np.uint16)
        return ((x * (1.0 - w) + y * w)).astype(np.uint8).tobytes()

    def at(self, i, blend=0.0):
        accumulate = blend > 0.02
        while self.idx < i:
            n = 0
            while n < self.size:
                got = self.p.stdout.readinto(self.view[n:])
                if not got:
                    break
                n += got
            if n < self.size:
                return self.last
            frame = self.buf[:]
            if accumulate:
                a = np.frombuffer(frame, dtype=np.uint8).astype(np.uint32)
                self.acc = a if self.acc is None else self.acc + a
                self.acc_n += 1
            self.prev = self.last
            self.idx += 1
            self.last = frame
        if accumulate and self.acc_n:
            avg = (self.acc.astype(np.float32) / self.acc_n).astype(np.uint8).tobytes()
            self.acc, self.acc_n = None, 0
            return self._blend(self.last, avg, min(0.85, blend))
        return self.last

    def close(self):
        try:
            self.p.stdout.close()
        except Exception:
            pass
        try:
            self.p.kill()
        except Exception:
            pass


def pick_size(fit_size, clip_info, fit):
    if fit_size and fit_size.lower() != "auto":
        w, h = fit_size.lower().split("x")
        return int(w), int(h)
    w, h = clip_info["width"], clip_info["height"]
    if not w or not h:
        w, h = 1920, 1080
    scale = min(1.0, 1920.0 / max(w, h))
    return (int(round(w * scale / 2) * 2), int(round(h * scale / 2) * 2))


# ---------------------------------------------------------------- 代理片
def make_proxy(clip, w, h, fps, cache_dir, cover=True, crf=18):
    """把素材一次性转成目标尺寸/帧率的代理片并缓存：逐镜 seek 解码 4K 太慢，读代理快十几倍"""
    os.makedirs(cache_dir, exist_ok=True)
    st = os.stat(clip)
    key = hashlib.md5(f"{os.path.abspath(clip)}|{int(st.st_mtime)}|{st.st_size}|{w}x{h}|{fps}|{cover}"
                      .encode("utf-8")).hexdigest()[:16]
    out = os.path.join(cache_dir, key + ".mp4")
    if os.path.exists(out) and os.path.getsize(out) > 1024:
        return out
    if cover:
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,"
              f"crop={w}:{h},fps={fps},setsar=1")
    else:
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,fps={fps},setsar=1")
    cmd = [FFMPEG, "-y", "-v", "error", "-i", clip, "-vf", vf, "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-g", "30",
           "-pix_fmt", "yuv420p", out]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0 or os.path.getsize(out) < 1024:
        raise RuntimeError(f"代理片生成失败: {clip}\n{p.stderr.decode('utf-8', 'ignore')[:400]}")
    return out


def adaptive_cuts(beats, scores, min_gap=0.42, max_gap=2.0, th=0.5):
    """按鼓点强弱自适应下刀：鼓重的地方一刀一刀切，安静的段落让镜头多留一会儿"""
    if beats.size == 0:
        return beats
    ref = float(np.percentile(scores, 80)) or 1.0
    cuts = [beats[0]]
    for i in range(1, beats.size):
        gap = beats[i] - cuts[-1]
        if gap >= max_gap or (gap >= min_gap and scores[i] >= th * ref):
            cuts.append(beats[i])
    if beats[-1] - cuts[-1] > min_gap * 0.6:
        cuts.append(beats[-1])
    return np.array(cuts)


# ---------------------------------------------------------------- 主流程：build
def build(args):
    t0 = time.time()

    if args.beats_json:
        with open(args.beats_json, "r", encoding="utf-8") as f:
            meta = json.load(f)
    else:
        meta = analyze_music(args.music, bpm_hint=args.bpm, hop=args.hop)
    beats = np.array(meta["beats"], dtype=np.float64)
    if args.offset:
        beats = beats + args.offset
    dur = meta["duration"]

    if args.fixed_grid and beats.size >= 4:
        idx = np.arange(beats.size)
        slope, intercept = np.polyfit(idx, beats, 1)
        per = float(meta.get("period") or slope)
        phase = float(meta.get("phase", intercept))
        n_cap = int((dur - phase) / per) + 1
        beats = phase + per * np.arange(n_cap)
        beats = beats[(beats >= 0) & (beats <= dur)]
        print(f"[网格] 恒定律动模式：拍长 {per:.4f}s ≈ {60.0 / per:.2f} BPM，"
              f"相位 {phase:.3f}s，共 {beats.size} 拍")
    print(f"[分析] BPM≈{meta['bpm']:.2f}  拍点 {beats.size} 个  音乐 {dur:.2f}s"
          + (f"  跟踪残差 RMS {meta.get('resid_ms', 0):.1f}ms" if meta.get("resid_ms") else ""))

    audio = load_audio(args.music, args.sr)

    if args.beat_source == "kick":
        beats = kick_times(audio, args.sr, args.kick_rel, args.kick_gap)
        if args.offset:
            beats = beats + args.offset
        beats = beats[(beats >= 0) & (beats <= dur)]
        gaps = np.diff(beats)
        per = float(np.median(gaps)) if gaps.size else 0.0
        print(f"[鼓点] 直接检出低频冲击 {beats.size} 个，间隔中位 {per:.4f}s "
              f"(≈{60.0 / per:.1f} BPM)，最大间隔 {gaps.max():.2f}s")
        if beats.size < 8:
            print("[鼓点] 冲击太少，回退到谱通量拍点模式")
            beats = np.array(analyze_music(args.music, bpm_hint=args.bpm)["beats"])

    scores = beat_kick_scores(audio, args.sr, beats)
    n = max(1, args.beats_per_cut)
    if args.adaptive:
        cut_beats = adaptive_cuts(beats, scores, args.min_gap, args.max_gap, args.kick_th)
    elif n > 1 and args.beat_source != "kick":
        best_phase, best_energy = 0, -1.0
        for ph in range(n):
            e = float(scores[ph::n].sum())
            if e > best_energy:
                best_phase, best_energy = ph, e
        cut_beats = beats[np.arange(best_phase, beats.size, n)]
    else:
        cut_beats = beats if n == 1 else beats[np.arange(0, beats.size, n)]
    if args.show_scores:
        print("[鼓点] 拍点 / 低频强度:")
        print("  " + "  ".join(f"{b:.2f}:{s:.2f}" for b, s in zip(beats, scores)))

    start = args.start or 0.0
    end = min(args.end if args.end else dur, dur)
    cuts = np.array([b for b in cut_beats if start - 1e-6 <= b <= end])
    if cuts.size and cuts[0] > start + 1e-6:
        cuts = np.concatenate([[start], cuts])
    if cuts.size and cut_beats.size and cuts[-1] < end - 1e-6:
        cuts = np.concatenate([cuts, [end]])
    if cuts.size < 2:
        raise RuntimeError("可用拍点太少，检查 --start/--end 或音乐")
    slots = list(zip(cuts[:-1], cuts[1:]))
    if slots and slots[0][1] - slots[0][0] < 0.35:
        slots = slots[1:]
    if args.min_shot > 0:
        slots = [(a, b) for (a, b) in slots if b - a >= args.min_shot]
    if args.max_shots:
        slots = slots[:args.max_shots]
    total = slots[-1][1] - slots[0][0] if slots else 0.0
    print(f"[排片] 分镜 {len(slots)} 个，视频长度 {total:.2f}s，"
          f"平均每镜 {total / max(1, len(slots)):.3f}s")

    clips = []
    for c in args.clips:
        if os.path.isdir(c):
            for name in sorted(os.listdir(c)):
                if name.lower().endswith((".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v")):
                    clips.append(os.path.join(c, name))
        elif os.path.isfile(c):
            clips.append(c)
    if not clips:
        raise RuntimeError("没找到任何素材视频")
    clip_info = {c: probe(c) for c in clips}
    print(f"[素材] {len(clips)} 个片段")

    w, h = pick_size(args.size, clip_info[clips[0]], args.fit)
    out_fps = args.fps or min(60, round(clip_info[clips[0]]["fps"]))

    cache_dir = args.cache or os.path.join(os.path.dirname(os.path.abspath(args.out)), "_cache")
    src_of = {}
    if args.no_proxy:
        src_of = {c: (c, round(clip_info[c]["fps"]), False) for c in clips}
    else:
        print(f"[代理] 统一分辨率 {w}x{h}，缓存目录 {cache_dir}")
        for i, c in enumerate(clips):
            pf = max(15, min(120, round(clip_info[c]["fps"])))
            src_of[c] = (make_proxy(c, w, h, pf, cache_dir, args.fit == "cover"), pf, True)
            sys.stdout.write(f"\r[代理] {i + 1}/{len(clips)}")
            sys.stdout.flush()
        print()

    shards = {}
    if args.no_split:
        for c in clips:
            shards[c] = [(0.0, max(0.0, clip_info[c]["duration"] - 0.05))]
    else:
        print(f"[场景] 切分素材（阈值 {args.scene_th}，最短片段 {args.min_shard}s）")
        for c in clips:
            shards[c] = detect_scenes(src_of[c][0], args.scene_th, args.min_shard,
                                      clip_info[c]["duration"])
        for c in clips:
            print(f"       {os.path.basename(c)[:28]}: {len(shards[c])} 个镜头")
    pool = [{"clip": c, "start": s0, "end": s1}
            for c in clips for (s0, s1) in shards[c]]
    if not pool:
        raise RuntimeError("没有可用的镜头片段")

    if not args.no_luma:
        profs = {}
        for c in clips:
            profs[c] = luma_profile(src_of[c][0])
        before = len(pool)
        pool = [p for p in pool
                if luma_ok(profs[p["clip"]], p["start"], p["end"],
                           args.min_luma, args.min_detail)]
        print(f"[亮度] 剔除黑场/空镜 {before - len(pool)} 个，剩余 {len(pool)} 个可用镜头")
        if not pool:
            raise RuntimeError("所有片段都被判为黑场，放宽 --min-luma / --min-detail 再试")
    print(f"[镜头库] 可用镜头 {len(pool)} 个（来自 {len(clips)} 个素材），需要 {len(slots)} 个")

    rng = random.Random(args.seed)
    plan = []
    used = {i: 0 for i in range(len(pool))}
    clip_use = {c: 0 for c in clips}
    recent = []
    squeezed = 0
    for (a, b) in slots:
        d = b - a
        cands = [i for i in range(len(pool))
                 if pool[i]["end"] - pool[i]["start"] >= d * args.min_speed - 1e-6]
        if cands:
            least = min(clip_use[pool[i]["clip"]] for i in cands)
            tier = [i for i in cands if clip_use[pool[i]["clip"]] == least]
            tier = [i for i in tier if pool[i]["clip"] not in recent] or tier
            fresh = [i for i in tier if used[i] == 0]
            item_i = rng.choice(fresh) if fresh else min(tier, key=lambda i: used[i])
        else:
            item_i = max(range(len(pool)), key=lambda i: pool[i]["end"] - pool[i]["start"])
            squeezed += 1
        used[item_i] += 1
        clip_use[pool[item_i]["clip"]] += 1
        recent.append(pool[item_i]["clip"])
        recent[:] = recent[-2:]
        item = pool[item_i]
        L = item["end"] - item["start"]
        base = max(args.min_speed, min(args.max_speed, L / d))
        S = base * d
        in_t = item["start"] + max(0.0, (L - S) / 2.0)
        plan.append({"clip": item["clip"], "in": round(in_t, 4), "need": round(S, 4),
                     "slot": (round(a, 4), round(b, 4)), "d": round(d, 4),
                     "base": round(base, 3), "peak": args.peak,
                     "shard": [round(item["start"], 3), round(item["end"], 3)]})
    print(f"[排片] 平均速度区间 {min(p['base'] for p in plan):.2f}~"
          f"{max(p['base'] for p in plan):.2f}x"
          + (f"，{squeezed} 镜因素材过短被慢放" if squeezed else ""))

    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2)[:4000])
        print(f"[计划] 分辨率 {w}x{h} @ {out_fps}fps  曲线 {args.curve}  峰值 {args.peak}x")
        return

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    v_start = slots[0][0]
    log_path = os.path.splitext(args.out)[0] + ".ffmpeg.log"
    log_f = open(log_path, "w", encoding="utf-8")
    enc_cmd = [
        FFMPEG, "-y", "-v", "warning",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}", "-r", str(out_fps), "-i", "pipe:0",
        "-ss", f"{v_start:.4f}", "-t", f"{total:.4f}", "-i", args.music,
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
        "-pix_fmt", "yuv420p", "-profile:v", "high",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
        "-movflags", "+faststart", args.out,
    ]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log_f,
                           bufsize=w * h)

    written = 0
    used = 0
    t_first = slots[0][0]
    for k, item in enumerate(plan):
        a, b = item["slot"]
        f0 = int(round((a - t_first) * out_fps))
        f1 = int(round((b - t_first) * out_fps))
        n_out = max(1, f1 - f0)
        d_eff = n_out / out_fps
        u, s, v = source_timeline(d_eff, item["peak"], args.curve,
                                  fps_fine=max(1200, n_out * 4), base=item.get("base", 1.0))
        src_fps = max(15.0, min(120.0, round(clip_info[item["clip"]]["fps"])))
        spath, src_fps, scaled = src_of[item["clip"]]
        rd = FrameReader(spath, item["in"], item["need"] + 0.25, w, h, src_fps,
                         args.fit == "cover", pre_scaled=scaled)
        try:
            for j in range(n_out):
                uj = j / out_fps
                sj = float(np.interp(uj, u, s))
                vj = float(np.interp(uj, u, v))
                wt = args.blur * min(1.0, max(0.0, (vj - 1.05) / 1.0))
                enc.stdin.write(rd.at(int(round(sj * src_fps)), wt))
                written += 1
        finally:
            rd.close()
        used += 1
        pct = (used / len(plan)) * 100
        sys.stdout.write(f"\r[渲染] {used}/{len(plan)} 镜  {pct:5.1f}%  帧 {written}")
        sys.stdout.flush()

    try:
        enc.stdin.close()
    except Exception:
        pass
    enc.wait()
    log_f.close()
    print()
    if enc.returncode != 0:
        try:
            tail = open(log_path, "r", encoding="utf-8", errors="ignore").read().strip()[-800:]
        except Exception:
            tail = ""
        print(tail)
        raise RuntimeError(f"编码失败，返回码 {enc.returncode}（日志 {log_path}）")
    print(f"[完成] {args.out}  {total:.2f}s  {w}x{h}@{out_fps}  镜 {len(plan)}  用时 {time.time() - t0:.1f}s")


# ---------------------------------------------------------------- CLI
def check_align(music, video, n=1, sr=44100):
    """核对成片切点是否真的压在这首曲子的鼓点上（逐帧差分，精度优于 scdet 时间戳）"""
    y = load_audio(music, sr)
    beats = kick_times(y, sr, 0.35, 0.25)
    cuts = beats if n == 1 else beats[::n]
    fps = probe(video)["fps"]
    p = subprocess.run([FFMPEG, "-v", "error", "-i", video, "-vf", "scale=64:36,format=gray",
                        "-f", "rawvideo", "-"], capture_output=True)
    buf = np.frombuffer(p.stdout, dtype=np.uint8)
    nf = buf.size // (64 * 36)
    f = buf[:nf * 64 * 36].reshape(nf, 36, 64).astype(np.float32)
    diff = np.abs(np.diff(f, axis=0)).mean(axis=(1, 2))
    off = cuts[0]
    exp = (cuts - off) * fps
    dev = []
    for e in exp:
        if e < 2 or e > nf - 3:
            continue
        best = max(range(int(e) - 6, int(e) + 7),
                   key=lambda i: diff[i] if 0 <= i < len(diff) else 0)
        dev.append((best + 1 - e) / fps)
    dev = np.array(dev)
    print(f"[核对] 曲目鼓击 {beats.size} 个，每 {n} 击一刀；成片 {nf} 帧 @ {fps:.2f}fps")
    print(f"       切点偏差 均值 {dev.mean() * 1000:+.1f}ms  "
          f"RMS {np.sqrt((dev ** 2).mean()) * 1000:.1f}ms  最大 {np.abs(dev).max() * 1000:.1f}ms"
          f"  (≈{np.abs(dev).max() * fps:.1f} 帧)")
    print("       逐个(ms): " + ", ".join(f"{x * 1000:+.0f}" for x in dev))


def main():
    ap = argparse.ArgumentParser(description="音乐卡点 + 曲线变速视频自动生成")
    sub = ap.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("analyze", help="只分析音乐节拍")
    pa.add_argument("-m", "--music", required=True)
    pa.add_argument("--bpm", type=float, default=None, help="BPM 提示值，用于纠正八度误差")
    pa.add_argument("--hop", type=int, default=512)
    pa.add_argument("--sr", type=int, default=44100)
    pa.add_argument("-o", "--out", default=None, help="把结果写成 json")

    pb = sub.add_parser("build", help="生成卡点视频")
    pb.add_argument("-m", "--music", required=True)
    pb.add_argument("-c", "--clips", nargs="+", required=True, help="素材文件或目录，可多个")
    pb.add_argument("-o", "--out", required=True)
    pb.add_argument("--beats", dest="beats_json", default=None, help="复用已分析好的 JSON")
    pb.add_argument("--bpm", type=float, default=None, help="BPM 提示值")
    pb.add_argument("--hop", type=int, default=512)
    pb.add_argument("--sr", type=int, default=44100)
    pb.add_argument("--beat-source", default="kick", choices=["kick", "onset"],
                    help="节拍来源：kick=直接抓底鼓低频冲击（默认，切点必压鼓点）；onset=谱通量推拍点")
    pb.add_argument("--kick-rel", type=float, default=0.35, help="鼓点检测阈值，占最大低频能量的比例")
    pb.add_argument("--kick-gap", type=float, default=0.25, help="两次鼓击的最小间隔(秒)")
    pb.add_argument("--beats-per-cut", type=int, default=1, help="几拍切一刀：1=每拍，2=每两拍（刀口落在鼓点上）")
    pb.add_argument("--adaptive", action="store_true",
                    help="按鼓点强弱自适应下刀：鼓重处密、安静处留长镜")
    pb.add_argument("--min-gap", type=float, default=0.42, help="自适应模式的最短镜长(秒)")
    pb.add_argument("--max-gap", type=float, default=2.0, help="自适应模式的最长镜长(秒)")
    pb.add_argument("--kick-th", type=float, default=0.5, help="自适应模式的鼓点强阈值(相对80分位)")
    pb.add_argument("--fixed-grid", action="store_true",
                    help="认定整首律动恒定：用线性拟合的拍长+相位重建等间距网格，切点绝对等距")
    pb.add_argument("--show-scores", action="store_true", help="打印每一拍的鼓点强度")
    pb.add_argument("--peak", type=float, default=1.8, help="镜内速度曲线起伏幅度（相对平均速度）")
    pb.add_argument("--min-speed", type=float, default=0.55, help="镜内平均速度下限：素材太短就慢放去填满这一拍")
    pb.add_argument("--max-speed", type=float, default=1.8, help="镜内平均速度上限：素材太长就快放压进这一拍")
    pb.add_argument("--no-split", action="store_true", help="不切分素材场景：每个素材文件当一个镜头")
    pb.add_argument("--scene-th", type=float, default=10.0, help="场景切分阈值，越小越敏感")
    pb.add_argument("--min-shard", type=float, default=0.4, help="最短可用的场景片段(秒)，过碎的并入上一段")
    pb.add_argument("--no-luma", action="store_true", help="关闭亮度过滤（默认会剔除黑场/纯色/静止片段）")
    pb.add_argument("--min-luma", type=float, default=34.0, help="片段平均亮度下限 0~255")
    pb.add_argument("--min-detail", type=float, default=9.0, help="片段平均细节(标准差)下限，太低=纯色/静止")
    pb.add_argument("--curve", default="whip",
                    choices=["sin", "whip", "ease-out", "ease-in", "ease", "plateau"],
                    help="镜内速度曲线，默认 whip（快→正常→快）；sin=正常→快→正常")
    pb.add_argument("--size", default="auto", help="如 1080x1920，或 auto")
    pb.add_argument("--fit", default="cover", choices=["cover", "contain"])
    pb.add_argument("--fps", type=float, default=None)
    pb.add_argument("--blur", type=float, default=0.55, help="变速段的运动模糊强度 0~1，0=不补模糊")
    pb.add_argument("--cache", default=None, help="代理片缓存目录，默认放在输出文件旁的 _cache")
    pb.add_argument("--no-proxy", action="store_true", help="不生成代理片，直接读原始素材（4K 会很慢）")
    pb.add_argument("--crf", type=int, default=18)
    pb.add_argument("--preset", default="medium")
    pb.add_argument("--start", type=float, default=None, help="音乐起止（秒）")
    pb.add_argument("--end", type=float, default=None)
    pb.add_argument("--offset", type=float, default=0.0, help="整体拍点偏移（秒），往前提用负值")
    pb.add_argument("--min-shot", type=float, default=0.15)
    pb.add_argument("--max-shots", type=int, default=None)
    pb.add_argument("--gap", type=float, default=0.05, help="同一素材连续使用时跳过多少秒，避免重复画面")
    pb.add_argument("--seed", type=int, default=2026)
    pb.add_argument("--dry-run", action="store_true")

    pc = sub.add_parser("check", help="核对成片切点与鼓点的偏差")
    pc.add_argument("-m", "--music", required=True)
    pc.add_argument("-o", "--out", required=True, help="已渲染好的成片")
    pc.add_argument("--beats-per-cut", type=int, default=1)
    pc.add_argument("--sr", type=int, default=44100)

    args = ap.parse_args()
    if args.cmd == "check":
        check_align(args.music, args.out, args.beats_per_cut, args.sr)
        return
    if args.cmd == "analyze":
        meta = analyze_music(args.music, bpm_hint=args.bpm, hop=args.hop, sr=args.sr)
        print(f"时长 {meta['duration']:.2f}s   BPM {meta['bpm']:.2f}   拍间隔 {meta['period']:.4f}s   "
              f"拍点 {len(meta['beats'])} 个")
        print("前 12 个拍点: " + ", ".join(f"{b:.3f}" for b in meta["beats"][:12]))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
            print(f"已写入 {args.out}")
    else:
        build(args)


if __name__ == "__main__":
    main()
