#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成一段已知 BPM 的测试音轨（底鼓 + 底噪），用来验证节拍检测和卡点精度

用法: python gen_test_audio.py 120 out.wav 20
"""
import sys

import numpy as np

bpm = float(sys.argv[1]) if len(sys.argv) > 1 else 120.0
out = sys.argv[2] if len(sys.argv) > 2 else "click120.wav"
dur = float(sys.argv[3]) if len(sys.argv) > 3 else 20.0
sr = 44100

n = int(dur * sr)
y = np.zeros(n, dtype=np.float64)
period = 60.0 / bpm
t0 = 0.0
# 每拍一个衰减的低频“底鼓”，另加一个轻的踩镲噪声，模拟真实编曲
while t0 < dur - 0.1:
    i = int(t0 * sr)
    m = min(n - i, int(0.15 * sr))
    tt = np.arange(m) / sr
    kick = 0.9 * np.sin(2 * np.pi * (55 + 40 * np.exp(-tt * 40)) * tt) * np.exp(-tt * 22)
    y[i:i + m] += kick
    j = int((t0 + period / 2) * sr)
    if j + 1000 < n:
        hat = 0.08 * np.random.randn(1000) * np.exp(-np.arange(1000) / 200 / sr * 12)
        y[j:j + 1000] += hat
    t0 += period

y = y / (np.abs(y).max() + 1e-9) * 0.9
pcm = (y * 32767).astype(np.int16)
try:
    from scipy.io import wavfile  # noqa: F401
except Exception:
    import wave
    with wave.open(out, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes(pcm.tobytes())
print(f"{out}: {bpm} BPM, {dur}s")
