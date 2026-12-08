# Beat Sync Video · 音乐鼓点自动卡点 + 镜内变速

> 本仓库原名 `beat-cut`，为避免与商业产品 BeatCut 混淆已改名为 `beat-sync-video`；旧链接由 GitHub 自动跳转。

[![节拍对齐回归](https://github.com/MiLLeForest/beat-sync-video/actions/workflows/ci.yml/badge.svg)](https://github.com/MiLLeForest/beat-sync-video/actions/workflows/ci.yml)

![demo](docs/demo.gif)

*↑ 50 镜成片里截的 3 秒（真实曲目 130.8 BPM，一拍一镜，镜内「快→正常→快」；GIF 无声，音轨在成片里）*

把**任意音乐**和**任意一批视频素材**自动剪成卡点视频：切点落在真实的底鼓上，每个分镜内部再做一次「快 → 正常 → 快」的变速，而且**变速后刚好还是这一拍的长度**。

纯本地运行，只要 `python3 + numpy + ffmpeg`，不消耗任何云服务额度。

```
音乐鼓点 ──► 槽位（每 N 击一刀）──► 素材场景切成镜头 ──► 每镜变速填满槽位 ──► 一次编码出片
```

## What is this? · 这是什么

**English.** `beat-sync-video` is a command-line beat-synced video editor. Feed it any song and any pile of clips: it detects the actual **kick-drum hits**, cuts a shot on **every hit**, then gives each shot an in-shot **speed ramp (fast → normal → fast)** that still ends **exactly on the beat** — the ramp is normalised so ∫v(t)dt equals the beat length, so the cut never drifts. No GPU, no paid API, no cloud: just `numpy` + `ffmpeg`.

**中文一句话.** 给它一首歌和一堆素材，它会在每个真实的底鼓上切一刀，每一镜内部再做「快 → 正常 → 快」的变速；变完速仍然精确等于这一拍的长度。

**它不做什么.** 不做转场特效、不做光流插帧、不识别段落结构（drop 处想加密就分两段不同密度渲染再拼）。

## 为什么不用剪映 / CapCut 的“自动踩点”

| | 剪映 / CapCut 自动踩点 | 本项目 |
| --- | --- | --- |
| 切点依据 | 频谱能量峰，镲片/军鼓也会算进去 | 只认 30–160Hz 的低频冲击（就是底鼓） |
| 变速 | 手动加“曲线变速”，时长会变 | 每镜自动变速，且 ∫v(t)dt ≡ 槽长，切点不动 |
| 批量 | 一条一条手点 | 一个命令渲完整片，可脚本化、可流水线 |
| 可验收 | 靠眼睛听感 | `check_align.py` 给出毫秒级偏差与退出码 |

## 为什么切得准

| 常见做法 | 问题 |
| --- | --- |
| 用自相关估一个 BPM，再铺等距网格 | BPM 只能取整到帧（30fps 下 11ms 一格），几十拍后累计漂到别的鼓点上 |
| 用谱通量找"拍" | 军鼓/镲片会把拍点带偏，人耳认的是底鼓 |
| 每镜 `round(镜长*fps)` 帧 | 每镜多/少半帧，50 镜后累计偏掉 0.4 秒 |

本项目三条对策：

1. **直接检底鼓**：30–160Hz 低频能量包络的峰值就是鼓击时刻，切点落在这些时刻上，整首不漂。
2. **绝对时间轴取整**：镜长由 `round(边界时刻*fps)` 相减得出（14/14/14/13 交替），长期零漂移。
3. **速度曲线归一化**：曲线形状随便改，归一化再乘平均速度，保证 ∫v(t)dt ≡ 槽长。

实测（逐帧差分核对）：

- 真实曲目 24s / 130.8 BPM：50 个切点，绝大多数落在 **-17 ~ +16ms**，均值 +2.9ms
- 合成 120 BPM 测试曲：偏差 **±2ms**，RMS 0.9ms、最大 1.8ms
- 同一个真实曲目成片里，有 1 个切点判不了（那个镜头画面几乎静止，±6 帧窗口内找不到鲜明边界）——严格校验器会把它标成“无法判定”，而不是报成一个 200ms 的偏差

## 快速开始

```bash
pip install numpy            # ffmpeg 需自行安装并加入 PATH

# 1) 看看节拍
python scripts/beat_sync.py analyze -m music.mp3

# 2) 出片（素材可以是文件或目录，自动切场景）
python scripts/beat_sync.py build -m music.mp3 -c ./clips -o out.mp4 \
    --beats-per-cut 1 --size 1280x720 --fps 30 --curve whip

# 3) 验收切点精度（严格版，可当闸门）
python scripts/check_align.py -m music.mp3 -v out.mp4 -n 1 --max-rms 15 --max-dev 40
```

`check` 只是打印偏差，`check_align.py` 会给出退出码：超标时返回 1，可以直接接进 CI 或批量流水线。它还会把「那个镜头画面太平、根本判断不了」的切点单独标出来，而不是硬算成一个 200ms 的假偏差。

仓库自带的 GitHub Actions 就是这么跑的：每次 push 都会用纯 lavfi 造的测试音轨和测试素材跑一遍构建 + 对齐闸门，不依赖任何版权素材。

## 目录结构

```
scripts/beat_sync.py     主程序：analyze / build / check
scripts/check_align.py   严格对齐校验（可断言、可做 CI 闸门）
tests/gen_test_audio.py  造任意 BPM 的测试音轨
docs/demo.gif            3 秒效果预览（README 顶部引用）
SKILL.md                 可直接安装的 Agent skill 定义
.github/workflows/ci.yml 每次 push 自动跑一遍构建 + 对齐闸门
```

## 工作方式

1. **槽位由音乐决定**：每 N 次鼓击一刀，镜长 = 两刀之间的时间差。30s 音乐 + 0.5s 一拍 ≈ 60 个槽位。
2. **镜头库**：每个素材用 `scdet` 按场景切开，一个场景 = 一个可用镜头；镜内不会跨场景，黑场/纯色/静止片段自动剔除。
3. **挑够数量**：槽位 N 个、镜头 M 个，优先用没出过场的素材，同一素材不连续出现；不够才回环。
4. **变速填满**：`base = 镜头长度 / 槽长`（夹在 `--min-speed..--max-speed`），再叠 `whip`（快→正常→快）或 `sin`（正常→快→正常）曲线。素材长就快放压进去，短就慢放拉满。
5. **一次编码**：解码端 `scale+crop` 统一画幅，rawvideo 直送 x264，同时挂上音乐。

## 作为 Agent Skill 使用

仓库根目录的 `SKILL.md` 就是可直接安装的 skill 定义（frontmatter + 工作流 + 排错），把整个目录放进 `~/.doubao/agent_mode/workspace/.user_skills/beat-cut-video/`（或任意 skills 目录）即可被 Agent 自动调用。

## 依赖与环境变量

- Python ≥ 3.9，`numpy`
- `ffmpeg`、`ffprobe`：在 PATH，或用 `FFMPEG` / `FFPROBE` 指绝对路径
- 无 librosa / scipy 依赖，节拍算法全部用 numpy 实现

## 已知限制

- 变速是「最近帧重采样」的跳帧，快速段靠 `--blur` 混帧伪造运动模糊；不做光流插帧。
- 硬切，没有转场特效。
- 只按鼓点切，不识别段落结构；想在 drop 处加密，可分两段不同密度渲染再拼。
- `docs/demo.gif` 为番剧切片拼成的演示，仅用于展示工具效果，勿商用。

## License

MIT
