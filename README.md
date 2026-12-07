# Beat-cut Video · 音乐鼓点自动卡点 + 镜内变速

把**任意音乐**和**任意一批视频素材**自动剪成卡点视频：切点落在真实的底鼓上，每个分镜内部再做一次「快 → 正常 → 快」的变速，而且**变速后刚好还是这一拍的长度**。

纯本地运行，只要 `python3 + numpy + ffmpeg`，不消耗任何云服务额度。

```
音乐鼓点 ──► 槽位（每 N 击一刀）──► 素材场景切成镜头 ──► 每镜变速填满槽位 ──► 一次编码出片
```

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

- 真实曲目 24s / 130.8 BPM：50 个切点偏差 **-17 ~ +16ms**，RMS 9.6ms
- 合成 120 BPM 测试曲：偏差 **±2ms**，RMS 0.9ms

## 快速开始

```bash
pip install numpy            # ffmpeg 需自行安装并加入 PATH

# 1) 看看节拍
python scripts/beat_sync.py analyze -m music.mp3

# 2) 出片（素材可以是文件或目录，自动切场景）
python scripts/beat_sync.py build -m music.mp3 -c ./clips -o out.mp4 \
    --beats-per-cut 1 --size 1280x720 --fps 30 --curve whip

# 3) 验收切点精度
python scripts/beat_sync.py check -m music.mp3 -o out.mp4 --beats-per-cut 1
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

## License

MIT
