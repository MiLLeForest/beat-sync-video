---
name: beat-cut-video
description: 音乐卡点视频自动生成。用户说“卡点视频”“踩点剪辑”“beat cut”“鼓点对齐”“跟着音乐剪”“每一拍一个镜头”“镜头快慢变速”时使用。输入任意音乐与若干视频素材，自动检测底鼓把它们铺到每个节拍槽位，并对每一镜做“快→正常→快”的曲线变速且变速后仍与节拍等长。纯本地 numpy + ffmpeg，不消耗任何付费额度。
---

# 音乐卡点视频（Beat-cut Video）

把「任意音乐 + 任意素材」自动剪成卡点视频。

核心思路：**音乐定槽位，素材填进去**。先算出每个节拍的边界时刻，再把素材切成镜头去填满槽位，镜内做变速但∫v(t)dt≡槽长，所以变速不会破坏对齐。

## 环境准备

```bash
# 依赖只有 numpy，ffmpeg 需系统安装
pip install numpy
ffmpeg -version
```

没有 ffmpeg 时用环境变量指定：

```bash
# Windows
$env:FFMPEG="E:\ffmpeg\bin\ffmpeg.exe"
$env:FFPROBE="E:\ffmpeg\bin\ffprobe.exe"
```

脚本位置：`scripts/beat_sync.py`（下文命令均以此为入口）。

## 五个步骤

### 1. 先看节拍，不要盲剪

```bash
python scripts/beat_sync.py analyze -m music.mp3
```

输出 BPM、拍间隔、拍点数量。BPM 若明显是“半拍/双拍”八度误差，加 `--bpm 128` 锁在真实值附近。

### 2. 数一下素材够不够

需要的镜头数 ≈ 音乐总时长 / 每镜时长。30s 音乐 + 1 拍≈0.5s ≈ 60 个镜头，素材要明显多于这个数，否则会重复。

### 3. 出片

```bash
python scripts/beat_sync.py build -m music.mp3 -c ./clips -o out.mp4 \
    --beats-per-cut 1 --size 1280x720 --fps 30 --curve whip
```

- `-c` 可传多个文件或目录（目录自动递归识别 mp4/mov/mkv/avi/webm/m4v）。
- 先用 `--dry-run` 看排片计划，别急着渲。
- 渲完看 `out.ffmpeg.log`。

### 4. 验收对齐精度（必须做）

```bash
# 快速看一眼
python scripts/beat_sync.py check -m music.mp3 -o out.mp4 --beats-per-cut 1

# 严格验收 / 批量流水线：超标返回非零退出码
python scripts/check_align.py -m music.mp3 -v out.mp4 -n 1 --max-rms 15 --max-dev 40
```

逐帧差分找出真实切点，再与鼓点比对。健康值：偏差 RMS < 20ms、最大 < 两帧。
若偏差持续正向或负向偏移 → 调 `--offset`（如 `--offset -0.05`）重渲。

`check_align.py` 会把贴边命中、非局部峰、帧差过弱的切点判为“无法判定”并跳过，不会把它们算成几百毫秒的假偏差——报告里“参与判定 M 个 / 跳过 N 个”要看一眼，跳过过半说明素材画面太单一，应换素材而不是调参数。

### 5. 交付

产物是本地 mp4。用户若在手机端/另一台设备上，必须先用文件上传工具换成 URL 再给，直接给本地路径对方打不开。

## 参数速查

| 需求 | 参数 |
| --- | --- |
| 一拍一镜 / 两拍一镜 | `--beats-per-cut 1` / `2` |
| 跟着真实底鼓切（默认） | `--beat-source kick` |
| 鼓重处密、安静处留长镜 | `--adaptive --min-gap 0.42 --max-gap 2.0` |
| 恒定网格（曲目律动极稳定时） | `--fixed-grid` |
| 镜内曲线 | `--curve whip`（快→正常→快）/ `sin`（正常→快→正常）/ `plateau` / `ease-out` |
| 起伏幅度 | `--peak 1.8`（相对平均速度） |
| 素材长→快放的上限 | `--max-speed 1.8` |
| 素材短→慢放的下限 | `--min-speed 0.55` |
| 变速拖影/运动模糊 | `--blur 0.55`，0 关闭 |
| 画幅（必须从源头统一） | `--size 1080x1920 --fit cover`（或 `contain` 加黑边） |
| 剔黑场/纯色/静止镜头 | 默认开启，可调 `--min-luma` / `--min-detail` |
| 不要一素材多镜 | `--no-split` |
| 4K 素材很慢 | 默认自动生成代理片缓存；`--no-proxy` 关闭 |

画幅与分辨率建议在**第一镜就定死**（`--size`），别后期再裁——后期裁一定会丢构图或变形。

## 可选：素材库

- 实拍免费库：Pexels、Pixabay、Coverr、Mixkit（可商用，注意逐条看授权）
- 海外动漫作画切片：Sakugabooru（社区切片，仅个人欣赏/二次创作，不要商用）
- 国内素材库：摄图网、新片场、光厂

## 排错

| 现象 | 处理 |
| --- | --- |
| 切点整体偏早/偏晚 | 用 `check` 确认均值符号，再 `--offset` 反向补偿 |
| 一拍里换两镜（镜内跨场景） | 素材本身是混剪。默认已做场景切分，别关 `--no-split`；把 `--scene-th` 调到 8–12 |
| 镜头太少/总是重复 | 素材不够，加素材，或加大 `--beats-per-cut` 到 2 |
| 所有镜头都被当黑场剔除 | 放宽 `--min-luma 20 --min-detail 5` |
| 校验报告“跳过”过多 | 素材画面太单一（纯色/静止/极缓慢），换有明确视觉变化的素材 |
| 编码失败 | 看 `out.ffmpeg.log` 末尾；常见是路径含空格/引号、磁盘满、素材损坏 |
| 速度看不出变化 | `--peak` 提到 2.2–2.5，`--curve whip`，并把 `--blur` 提到 0.6 |

## 输出

`out.mp4`（H.264 + AAC，faststart）+ 同目录 `_cache/` 代理片缓存（可删）+ `out.ffmpeg.log`。
