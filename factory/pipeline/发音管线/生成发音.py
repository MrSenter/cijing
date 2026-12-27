#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
词境 · 批量预生成英文单词发音

用法：
  <kokoro-venv>/bin/python 生成发音.py

做的事：
  1. 从 词境.html / index.html 提取词条（规则在 发音质检.py 的 load_words），找出缺音频的词
  2. 用 mlx-audio + Kokoro-82M 给每个词合成候选，词首多出来的元音自动切掉
  3. 候选当场过 发音质检.py 的判定，通过才落盘 sounds/<slug>.m4a；没过就换语速/载体短语再来，
     绝大多数词第一个候选就过。slug 规则须与 html 里的 JS 版 slugify() 完全一致

已知坑：mlx-audio 0.4.4 的 Kokoro istftnet 解码器里 SineGen 有个确定性 bug——
sine_waves（上采样路径，特定帧数会多出采样）和 uv（直接从 f0 算）长度不一致，
触发 ValueError: [broadcast_shapes] Shapes (...) cannot be broadcast。是否触发
由 (文本, 声线, 语速) 三元组确定性决定——同参数重试没用，必须变参数或修底层。
应对两层：
  1. _patch_mlx_audio_sinegen()：monkey-patch SineGen.__call__，把 sine_waves
     和 uv 裁到同长再合成，从根上修掉这个 bug（（同一套 SineGen 补丁思路））。
  2. 补丁万一没生效，某个语速崩了就自动换下一个候选，帧数一变就绕开。
  全部候选都不过就不写文件，宁缺毋滥——不回落 macOS say，避免混进不同音色
  （历史上这样污染过 146 个文件）。html 侧有 Web Speech API 兜底朗读。

可重跑：已存在且 >0 字节的 m4a 直接跳过，增量补词直接再跑一遍即可。
"""

import importlib
import re
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------
# 顶部常量：声线 / 语速，试听后按需改这里
# ---------------------------------------------------------------
VOICE = "af_heart"
LANG_CODE = "a"
MODEL_NAME = "mlx-community/Kokoro-82M-bf16"

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _patch_mlx_audio_sinegen():
    """修 mlx-audio 0.4.4 的底层 bug：SineGen 里 sine_waves（上采样路径，特定帧数会
    多出采样）和 uv（直接从 f0 算）长度不一致 → broadcast_shapes 崩溃。
    补丁：两者裁到同长再合成。幂等，失败不阻断（语速梯子仍兜底）。
    抄自 <你的 Kokoro TTS 脚本> 的 _patch_mlx_audio_sinegen()。"""
    try:
        import mlx.core as mx
        from mlx_audio.tts.models.kokoro import istftnet

        if getattr(istftnet.SineGen, "_ai_radio_patched", False):
            return

        def patched_call(self, f0):
            fn = f0 * mx.arange(1, self.harmonic_num + 2)[None, None, :]
            sine_waves = self._f02sine(fn) * self.sine_amp
            uv = self._f02uv(f0)
            n = min(sine_waves.shape[1], uv.shape[1])  # ← 对齐长度，原版没有这步
            sine_waves = sine_waves[:, :n, :]
            uv = uv[:, :n, :]
            noise_amp = uv * self.noise_std + (1 - uv) * self.sine_amp / 3
            noise = noise_amp * mx.random.normal(sine_waves.shape)
            sine_waves = sine_waves * uv + noise
            return sine_waves, uv, noise

        istftnet.SineGen.__call__ = patched_call
        istftnet.SineGen._ai_radio_patched = True
        print("SineGen 补丁已生效")
    except Exception as e:
        print(f"[提示] SineGen 补丁未生效（{e}），继续用语速梯子兜底")


def slugify(word):
    """与 词境.html 里 JS 版 slug() 规则必须完全一致：
    小写 -> 非 [a-z0-9] 全部替换为 _ -> 连续 _ 合并 -> 去首尾 _
    """
    s = word.lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s)
    s = s.strip("_")
    return s


def wav_to_m4a(wav_path, out_path):
    result = subprocess.run(
        ["afconvert", "-f", "m4af", "-d", "aac", "-b", "64000", str(wav_path), str(out_path)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"afconvert 失败: {result.stderr.strip()}")
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("m4a 未生成或为空")


def synth_kokoro(model, generate_audio, word, speed, out_path, tmp_dir):
    """用 Kokoro 以指定语速合成单词发音到 out_path（m4a）。失败抛异常。"""
    prefix = str(Path(tmp_dir) / "tts_tmp")
    generate_audio(
        text=word,
        model=model,
        voice=VOICE,
        lang_code=LANG_CODE,
        speed=speed,
        file_prefix=prefix,
        audio_format="wav",
        verbose=False,
    )
    wav_path = Path(prefix + "_000.wav")
    if not wav_path.exists():
        raise RuntimeError(f"未生成 wav：{wav_path}")
    try:
        wav_to_m4a(wav_path, out_path)
    finally:
        wav_path.unlink(missing_ok=True)


def main():
    # 词表、判定、选优都在 发音质检.py；这里只负责「缺哪些词就补哪些」
    qc = importlib.import_module("发音质检")
    ipa = qc.load_words()
    slugs = {}
    for w in sorted(ipa):
        slugs.setdefault(slugify(w), []).append(w)
    for s, ws in slugs.items():
        if len(ws) > 1:
            print(f"警告：slug 冲突，共用一个音频：{ws} -> {s}")

    qc.SOUNDS.mkdir(exist_ok=True)
    todo = [ws[0] for ws in slugs.values()
            if not (qc.path_of(ws[0]).exists() and qc.path_of(ws[0]).stat().st_size > 0)]
    print(f"词库 {len(ipa)} 词，待生成 {len(todo)} 个")
    fail = qc.make_best(todo, ipa, keep_doubtful=True)
    print(f"完成：{len(todo) - len(fail)} 个过判定，{len(fail)} 个需要人耳/人工裁决 {fail or ''}")


if __name__ == "__main__":
    main()
