# 发音管线

词境的单词发音生成 + 机器验耳质检 + 便携版打包。发音文件名 slug 规则须与成品 `index.html` 的 JS `slug()` 一致。

## 脚本

| 脚本 | 干什么 |
|------|--------|
| `生成发音.py` | 英文发音：mlx-audio + Kokoro-82M（声线 af_heart）→ `sounds/<slug>.m4a`。只补缺的词；每个词出多个候选，切掉词首多音，过 `发音质检.py` 判定才落盘。含 SineGen 补丁（别删，缺了会批量合成失败） |
| `生成中文发音.py` | 中文发音：edge-tts（微软云端晓晓声线）→ `sounds/<slug>_zh.mp3`。⚠️ 见下 |
| `发音质检.py` | 双模型听写 + 音素比对：`audit`（增量）/ `audit --all` / `check 词` / `repair`（语速网格 / 音素覆盖 / 载体短语切割）/ `ok 词`（人耳放行） |
| `打包便携版.py` | 把 html + 图（JPEG 内联）+ 音频（base64 内联）打包成单文件 html，双击即用 |

## 用法

```bash
# 英文（需 Kokoro/mlx-audio venv）
<kokoro-venv>/bin/python 生成发音.py

# 中文（需 edge-tts，改脚本里的路径）
python3 生成中文发音.py

# 机器验耳（需 whisper.cpp、espeak-ng、ffmpeg，以及 HF 缓存里的 mlx-community/whisper-large-v3-turbo）
<kokoro-venv>/bin/python 发音质检.py audit     # 抓可疑
<kokoro-venv>/bin/python 发音质检.py repair    # 修翻车
<kokoro-venv>/bin/python 发音质检.py ok "soy sauce"  # 人耳听过没问题，放行

# 西语：同样的命令加 --es（重做走 edge-tts，同一声线换语速/标点，路径用环境变量 EDGE_TTS 指定）
<kokoro-venv>/bin/python 发音质检.py audit --es
<kokoro-venv>/bin/python 发音质检.py repair --es "body wash"

# 打包单文件便携版
python3 打包便携版.py 输出.html
```

## ⚠️ 中文发音与再分发

edge-tts 用微软 Edge 在线语音，**生成的 mp3 再分发有法律灰色**。官方成品仓不内置中文音频（走浏览器 Web Speech 兜底）。

想要"离线中文发音又干净"：把中文也用 Kokoro 中文声线（`zf_/zm_`，lang_code=z，Apache-2.0）生成——照 `生成发音.py` 改 `VOICE` 和 `LANG_CODE` 即可，产出改存 `_zh` 后缀。

## 已知坑

- Kokoro 的 mlx-audio 对**超短词**偶发确定性坍缩（tip→"see ya bye" 之流，实测翻车率 ~7%）——所以单词级 TTS **必须机器验耳后再用**，`发音质检.py repair` 那套三板斧就是修这个的
- 质检比的是音素不是拼写，同音异拼（brake/break、lynx/links）不会误报。单个模型有盲区，所以 whisper medium 和 large-v3-turbo 都要听对才算通过，只对一个记「存疑」等人耳
- 只差一个相近辅音的错读（n↔m 之类）两个模型都会脑补成对的，查不出来——人耳抽测通道要保留
- 西语声线是墨西哥口音，词条音标须跟着写（z/ce/ci 是 s 不是 θ，ll 是 ʝ 不是 ʎ）
- 西语里 tejas、bistec、andén、king size 这类词 whisper 听不准，换三种声线都一样报错，不等于音频坏
