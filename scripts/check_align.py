#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_align.py —— 严格的切点对齐校验器（给交付验收和 CI 当闸门用）

和 beat_sync.py 的 `check` 相比，这里多做三件事：
  1. 搜索窗口可配（--window），并且**贴边命中一律不采信**：窗口边缘的最大帧差
     说明真正的画面变化不在附近，多半是那个镜头画面太平，属于无法判定，而不是“偏差 200ms”。
  2. 要求命中点本身是鲜明的局部峰（两侧帧差都比它低、且强度达到全片中位数的倍数），
     避免把运动画面的普通帧差误认成切点。
  3. 支持阈值断言（--max-rms / --max-dev），超标直接返回非零退出码，可无脑接进 CI。

鼓点检测直接复用 beat_sync 的实现，避免两处 DSP 各算一套、最后对不上账。

用法
  python3 scripts/check_align.py -m music.mp3 -v out.mp4 -n 1
  python3 scripts/check_align.py -m music.mp3 -v out.mp4 -n 1 --max-rms 15
"""

import argparse
import os
import subprocess
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import beat_sync  # noqa: E402


def frame_diffs(video, w=64, h=36):
    p = subprocess.run([beat_sync.FFMPEG, "-v", "error", "-i", video, "-vf",
                        f"scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                       capture_output=True)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f"解码失败: {video}")
    buf = np.frombuffer(p.stdout, dtype=np.uint8)
    n = buf.size // (w * h)
    f = buf[:n * w * h].reshape(n, h, w).astype(np.float32)
    return np.abs(np.diff(f, axis=0)).mean(axis=(1, 2)), n


def compare(music, video, n=1, sr=44100, window=6, min_peak=1.6, offset=0.0):
    """返回 (dev_seconds, skipped_count, cuts_count, frames, fps)"""
    y = beat_sync.load_audio(music, sr)
    beats = beat_sync.kick_times(y, sr, 0.35, 0.25)
    cuts = beats[::n] + offset
    diff, nf = frame_diffs(video)
    fps = beat_sync.probe(video)["fps"]
    t0 = cuts[0]
    med = float(np.median(diff[diff > 0])) or 1.0
    dev, skipped = [], 0
    for c in cuts:
        e = (c - t0) * fps
        lo, hi = int(e) - window, int(e) + window
        idx = [i for i in range(lo, hi + 1) if 0 <= i < len(diff)]
        if len(idx) < 5 or e < 1 or e > nf - 3:
            skipped += 1
            continue
        best = max(idx, key=lambda i: diff[i])
        at_edge = best in (idx[0], idx[-1])
        left = diff[best - 1] if best - 1 >= 0 else 0.0
        right = diff[best + 1] if best + 1 < len(diff) else 0.0
        sharp = diff[best] >= left and diff[best] >= right
        strong = diff[best] >= min_peak * med
        if at_edge or not sharp or not strong:
            # 贴边 / 不是局部峰 / 变化太弱：这个镜头判不了，不算偏差
            skipped += 1
            continue
        dev.append((best + 1 - e) / fps)
    return np.array(dev), skipped, len(cuts), nf, fps


def main():
    ap = argparse.ArgumentParser(description="切点对齐严格校验")
    ap.add_argument("-m", "--music", required=True)
    ap.add_argument("-v", "--video", required=True, help="成片")
    ap.add_argument("-n", "--beats-per-cut", type=int, default=1)
    ap.add_argument("--window", type=int, default=6, help="每个期望切点前后各找多少帧")
    ap.add_argument("--min-peak", type=float, default=1.6, help="切点帧差至少要达到全片中位数的倍数")
    ap.add_argument("--offset", type=float, default=0.0, help="整条时间轴偏移假设(秒)")
    ap.add_argument("--max-rms", type=float, default=None, help="RMS 超过该毫秒数则失败退出")
    ap.add_argument("--max-dev", type=float, default=None, help="单点最大偏差(毫秒)超过则失败退出")
    ap.add_argument("--sr", type=int, default=44100)
    a = ap.parse_args()

    dev, skipped, ncuts, nf, fps = compare(a.music, a.video, a.beats_per_cut,
                                          a.sr, a.window, a.min_peak, a.offset)
    print(f"[核对] 切点 {ncuts} 个，参与判定 {dev.size} 个，"
          f"无法判定跳过 {skipped} 个；成片 {nf} 帧 @ {fps:.2f}fps，窗口 ±{a.window} 帧")
    if dev.size == 0:
        print("[核对] 没有一个切点能判定 —— 素材画面太单一，换有明确视觉变化的素材")
        sys.exit(2)

    mean, rms, mx = dev.mean(), float(np.sqrt((dev ** 2).mean())), float(np.abs(dev).max())
    print(f"       偏差 均值 {mean * 1000:+.1f}ms   RMS {rms * 1000:.1f}ms   "
          f"最大 {mx * 1000:.1f}ms (≈{mx * fps:.1f} 帧)")
    print("       逐个(ms): " + ", ".join(f"{x * 1000:+.0f}" for x in dev))

    bad = []
    if a.max_rms is not None and rms * 1000 > a.max_rms:
        bad.append(f"RMS {rms * 1000:.1f}ms > {a.max_rms}ms")
    if a.max_dev is not None and mx * 1000 > a.max_dev:
        bad.append(f"最大偏差 {mx * 1000:.1f}ms > {a.max_dev}ms")
    if bad:
        print("[失败] " + "；".join(bad))
        sys.exit(1)
    if a.max_rms is not None or a.max_dev is not None:
        print("[通过]")


if __name__ == "__main__":
    main()
