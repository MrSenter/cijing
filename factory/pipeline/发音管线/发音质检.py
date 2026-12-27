#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
词境 · 单词发音质检与修复（双模型听写 + 音素比对 + 词首波形，抓 TTS 翻车词如 tip→"see ya bye"）

用法：
  <kokoro-venv>/bin/python 发音质检.py audit          # 增量：只查台账里没有/文件变过的词
  <kokoro-venv>/bin/python 发音质检.py audit --all    # 全量（约 1000 词 9 分钟）
  <kokoro-venv>/bin/python 发音质检.py check 词 [词…]  # 只查指定词，打印两个模型各听到什么
  <kokoro-venv>/bin/python 发音质检.py repair [词…]    # 修报告里的「翻车」词；带词名则只修指定词
  <kokoro-venv>/bin/python 发音质检.py ok 词 [词…]     # 人耳听过没问题，记台账，文件不变就不再报

怎么判「念得对不对」：
  1. whisper medium 和 large-v3-turbo 各听写一遍。两个都要：盲区互补，
     坏的 soy sauce 只有 turbo 听得出，坏的 steak（mistake）只有 medium 听得出。
  2. 比音素，不比拼写。听写文本过 espeak 转音素，跟词条自带的 IPA 算加权编辑距离，
     所以 lynx/links、hay/hey 这种同音异拼直接算对，不需要同音词白名单。
  3. 量波形抓「词首多音」：Kokoro 爱在 s/sh 开头的词前多念一个元音（snake→"uh-snake"），
     whisper 常当没听见。擦音之前本该没有浊音，量到 ≥40ms 就把结论降一档。
  4. 两个都对上 → 通过；都没对上 → 翻车；只对上一个 → 存疑（人耳听一下，没事就 ok）。

西语：任何命令加 --es，查 sounds/<英文 slug>_es.mp3 念的是不是词条里的 es 词（词名仍写英文）。
  标准答案用 espeak 的拉美口音（es-419），因为声线是墨西哥的：z/ce/ci 念 s，ll 念 y。
  修复走 edge-tts（同一声线换语速/标点重出），路径用环境变量 EDGE_TTS 指定。

听力上限：单个相近辅音之差（deodorant 的 n 念成 m）两个模型都会自动脑补成对的，
查不出来，人耳抽测不能省。

依赖：whisper-cli、espeak-ng、ffmpeg；模型 ~/.cache/whisper-cpp/ggml-medium.bin 和
HF 缓存里的 mlx-community/whisper-large-v3-turbo。台账/报告写在本目录。
"""
import contextlib, glob, io, json, os, re, shutil, struct, subprocess, sys, tempfile, unicodedata, wave
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import importlib
mod = importlib.import_module('生成发音')

# 生产目录里是 词境.html，成品仓里是根目录的 index.html
HTML = next((p for p in (HERE / '词境.html', *(d / 'index.html' for d in HERE.parents[:3])) if p.exists()), None)
SOUNDS = HTML.parent / 'sounds' if HTML else None
MODEL_W = os.path.expanduser('~/.cache/whisper-cpp/ggml-medium.bin')
TURBO = '~/.cache/huggingface/hub/models--mlx-community--whisper-large-v3-turbo/snapshots/*/'
ES = '--es' in sys.argv
REPORT = HERE / ('发音质检报告_es.json' if ES else '发音质检报告.json')
EDGE_TTS = os.path.expanduser(os.environ.get('EDGE_TTS', 'edge-tts'))
ES_VOICE = 'es-MX-DaliaNeural'
LEDGER = HERE / '发音质检台账.json'
JUDGE_V = 2        # 判法改了就 +1，旧台账自动作废重查
MATCH = 0.5        # 音素距离 ≤ 它算听对了
LEAD_MS = 40       # 词首多余浊音 ≥ 它算有杂音
BATCH = 16
PAD = ['-af', 'adelay=400:all=1,apad=pad_dur=0.4']   # edge-tts 开头不留白，whisper 会漏听第一个辅音（pesa→esa），听写前先垫静音

# 已知 G2P 需音素覆盖 / 拼写变体的词（修复时优先用）
TEXT_VARIANTS = {
 "cumin": ["[cumin](/kjˈumɪn/)"], "peephole": ["peep-hole"],
 "wall sconce": ["wall [sconce](/skˈɑns/)"],
}
CARRIERS = ["{w}? {w}.", "okay. {w}.", "one, {w}.", "listen! {w}.", "number one. {w}."]
SPEEDS = [0.936, 0.9, 0.972, 0.864, 1.0, 0.85]

# ---------------------------------------------------------------- 音素比对
# 词条 IPA 和 espeak 的记法不同，先折叠到同一套；长符号必须排在前面
FOLD = [('tʃ','C'),('dʒ','J'),('eɪ','E'),('aɪ','I'),('aʊ','W'),('ɔɪ','Y'),('oʊ','O'),('əʊ','O'),
        ('ɜːɹ','əɹ'),('ɜɹ','əɹ'),('ɝ','əɹ'),('ɚ','əɹ'),('ɜː','əɹ'),('oːɹ','ɑɹ'),('oɹ','ɑɹ'),
        ('ɔ','ɑ'),('ɒ','ɑ'),('a','ɑ'),('ɛ','e'),('ɐ','ə'),('ᵻ','ɪ'),('ɾ','t'),('ʔ','t')]
CHEAP = {frozenset(p): c for p, c in {
    'əɪ': .2, 'əe': .5, 'əɑ': .5, 'əʊ': .5, 'əʌ': .2, 'ʌɑ': .6, 'iɪ': .4, 'uʊ': .3, 'td': .5, 'eE': .5, 'eɪ': .6, 'eæ': .6,
    'ɑO': .6, 'sz': .5}.items()}

# 西语只有 5 个元音，不能套英语那套合并；只折掉同音位变体（b/β、d/ð、g/ɣ）和口音差（θ/s、ʎ/ʝ）
FOLD_ES = [('tʃ','C'),('β','b'),('v','b'),('ð','d'),('ɣ','ɡ'),('θ','s'),('z','s'),('ʎ','ʝ'),('ɟʝ','ʝ'),('ɟ','ʝ'),('dʒ','ʝ'),('j','i'),('w','u'),('ʊ','u'),('ɪ','i'),
           ('ɛ','e'),('ɔ','o'),('ŋ','n'),('ɱ','n'),('ɲ','N'),('x','h'),('χ','h')]
CHEAP_ES = {frozenset(p): c for p, c in {'ɾɹ': .3, 'iʝ': .3, 'nN': .5, 'nm': .5, 'eə': .5}.items()}
if ES: CHEAP = CHEAP_ES

def fold(ipa):
    if ES:
        s = re.sub(r"[ˈˌ/\s.\-‿()̩ː]", '', ipa).replace('g', 'ɡ')
        for a, b in FOLD_ES: s = s.replace(a, b)
        s = s.replace('rr', 'r').replace('r', 'ɹ')
        return re.sub(r'(.)\1+', r'\1', s)
    s = re.sub(r"[ˈˌ/\s.\-‿()̩]", '', ipa).replace('r', 'ɹ').replace('g', 'ɡ')
    for a, b in FOLD: s = s.replace(a, b)
    s = s.replace('ː', '')
    return re.sub(r'(.)\1+', r'\1', s)

@lru_cache(None)
def phones(text):
    t = re.sub(r"[^\w' ]+", ' ', text).strip()
    if not t: return ''
    r = subprocess.run(['espeak-ng', '-q', '--ipa', '-v', 'es-419' if ES else 'en-us', '--', t], capture_output=True, text=True, check=True)
    return fold(r.stdout)

def dist(a, b):
    prev = [float(j) for j in range(len(b) + 1)]
    for i, x in enumerate(a, 1):
        cur = [float(i)]
        for j, y in enumerate(b, 1):
            sub = 0 if x == y else CHEAP.get(frozenset((x, y)), 1)
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + sub))
        prev = cur
    return prev[-1]

def plain(s):
    return re.sub(r'[^a-z0-9]', '', unicodedata.normalize('NFD', s.lower()))

def sound_dist(heard, word, ipas=()):
    if ES:   # ipas 里放的是 es 词本身；每次听写常带重复或标点，只比音素
        h = phones(heard)
        if any(plain(heard) == plain(w) for w in ipas): return 0.0   # 只差重音符号（pinguino/pingüino）不算错
        return round(min(dist(h, phones(w)) for w in ipas), 2) if h else 99.0
    """听到的跟该念的差几个音素。标准答案=词条 IPA；词条没 IPA 才退回 espeak 读法。"""
    h = phones(heard)
    if not h: return 99.0
    if re.sub(r'[^a-z0-9]', '', heard.lower()) == re.sub(r'[^a-z0-9]', '', word.lower()): return 0.0
    return round(min(dist(h, r) for r in ([fold(i) for i in ipas if i] or [phones(word)])), 2)

def verdict(dists, lead_ms=0):
    miss = sum(d > MATCH for d in dists) + (lead_ms >= LEAD_MS)
    return ('通过', '存疑', '翻车')[min(miss, 2)]

def lead_noise(pcm, ipas):
    """s/ʃ 开头的词，第一个擦音帧之前有多少毫秒响亮的浊音（正常应为 0）；其他词头不适用，返回 0"""
    return lead_scan(pcm, ipas)[0]

def lead_scan(pcm, ipas):
    """→ (多余浊音毫秒数, 擦音起点秒数)"""
    import numpy as np
    if ES or not ipas or not all(fold(i)[:1] in ('s', 'ʃ') for i in ipas) or len(pcm) < 1600: return 0, 0.0
    hop, win = 160, 400
    frames = np.lib.stride_tricks.sliding_window_view(pcm, win)[::hop] * np.hanning(win)
    power = np.abs(np.fft.rfft(frames)) ** 2
    freq = np.fft.rfftfreq(win, 1 / 16000)
    db = lambda band: 10 * np.log10(power[:, band].sum(1) + 1e-9)
    low, high, total = db((freq > 80) & (freq < 1000)), db(freq > 2500), db(freq >= 0)
    peak = total.max()
    fric = (high > low + 3) & (total > peak - 35)
    if not fric.any(): return 0, 0.0
    k = int(fric.argmax())
    return int((low[:k] > peak - 15).sum()) * 10, k * hop / 16000

# ---------------------------------------------------------------- 两只耳朵
def hear_medium(paths):
    """whisper-cli 一次吃一批，模型只加载一次"""
    with tempfile.TemporaryDirectory() as td:
        wavs = [f'{td}/{i}.wav' for i in range(len(paths))]
        cmd = lambda a, b: ['ffmpeg','-v','error','-i',a,*PAD,'-ar','16000','-ac','1',b] if ES else ['afconvert','-f','WAVE','-d','LEI16@16000','-c','1',a,b]
        conv = lambda pw: subprocess.run(cmd(str(pw[0]), pw[1]), check=True, capture_output=True)
        with ThreadPoolExecutor(8) as ex: list(ex.map(conv, zip(paths, wavs)))
        subprocess.run(['whisper-cli','-m',MODEL_W,'-l','es' if ES else 'en','-np','-nt','-otxt',*wavs], check=True, capture_output=True)
        return [' '.join(Path(w + '.txt').read_text(encoding='utf-8', errors='replace').split()) for w in wavs]

def pcm(p):
    import numpy as np
    r = subprocess.run(['ffmpeg','-v','error','-i',str(p),*(PAD if ES else []),'-f','s16le','-ac','1','-ar','16000','-'], capture_output=True, check=True)
    return np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768

class Turbo:
    """large-v3-turbo 批量贪心解码。HF 上的 mlx 版不带分词器，词表从 ggml-medium 里读（文本 token 编号相同）"""
    SOT, EOT = [50258, 50262 if ES else 50259, 50360, 50364], 50257   # <sot><es|en><transcribe><notimestamps>
    def __init__(self):
        import mlx.core as mx
        from mlx.utils import tree_unflatten
        from mlx_audio.stt.models.whisper import whisper, audio
        self.mx, self.audio = mx, audio
        with open(MODEL_W, 'rb') as f:
            f.seek(48); n_mel, n_fft = struct.unpack('2i', f.read(8)); f.seek(4 * n_mel * n_fft, 1)
            f.read(4); self.vocab = [f.read(struct.unpack('I', f.read(4))[0]) for _ in range(self.EOT)]
        snap = next(iter(glob.glob(os.path.expanduser(TURBO))), None)
        if not snap: sys.exit('缺模型：mlx-community/whisper-large-v3-turbo（HF 缓存里没有）')
        cfg = json.loads(Path(snap, 'config.json').read_text()); cfg.pop('model_type', None)
        self.m = whisper.Model(whisper.ModelDimensions(**cfg), mx.float16)
        w = self.m.sanitize(mx.load(snap + 'weights.safetensors')); w.pop('alignment_heads', None)
        self.m.update(tree_unflatten(list(w.items()))); mx.eval(self.m.parameters())

    def hear(self, paths):
        mx = self.mx
        out = []
        for i in range(0, len(paths), BATCH):
            with ThreadPoolExecutor(8) as ex: xs = list(ex.map(pcm, paths[i:i + BATCH]))
            mel = mx.stack([self.audio.log_mel_spectrogram(self.audio.pad_or_trim(mx.array(x)), n_mels=128) for x in xs])
            feat = self.m.encoder(mel.astype(mx.float16))
            cur, kv, toks, done = mx.array([self.SOT] * len(xs)), None, [[] for _ in xs], [False] * len(xs)
            for _ in range(24):
                logits, kv, _x = self.m.decoder(cur, feat, kv_cache=kv)
                nxt = mx.argmax(logits[:, -1, :self.EOT + 1], axis=-1).tolist()
                for k, t in enumerate(nxt):
                    if t == self.EOT: done[k] = True
                    elif not done[k]: toks[k].append(t)
                if all(done): break
                cur = mx.array([[self.EOT if d else t] for d, t in zip(done, nxt)])
            out += [b''.join(self.vocab[t] for t in ts).decode('utf-8', 'replace').strip() for ts in toks]
        return out

_turbo = None
def judge(paths, words, ipa):
    """→ [{word, verdict, medium, turbo, dist}]，与输入同序"""
    global _turbo
    if not paths: return []
    _turbo = _turbo or Turbo()
    res = []
    with ThreadPoolExecutor(1) as ex:   # medium 是子进程，跟 turbo 同时跑
        fut = ex.submit(hear_medium, paths); turbo = _turbo.hear(paths); medium = fut.result()
    for p, w, a, b in zip(paths, words, medium, turbo):
        ds = [sound_dist(a, w, ipa.get(w, ())), sound_dist(b, w, ipa.get(w, ()))]
        lead = lead_noise(pcm(p), ipa.get(w, ()))
        res.append({'word': w, 'verdict': verdict(ds, lead), 'medium': a, 'turbo': b, 'dist': ds, 'lead_ms': lead})
    return res

# ---------------------------------------------------------------- 词库 / 台账
def load_words():
    """词条 → 该词出现过的所有 IPA。抓到 0 个词直接报错：格式变了却报「可疑 0」是假绿灯"""
    if not HTML: sys.exit('找不到 词境.html / index.html')
    html = HTML.read_text(encoding='utf-8')
    ipa = {}
    for w, p in re.findall(r'terms:\s*\{\s*en:\s*"((?:[^"\\]|\\.)+)"[^}]*\}\s*,\s*reading:\s*\{\s*en:\s*"([^"]*)"', html):
        ipa.setdefault(w, set()).add(p)
    if ES: return load_es(html)
    n = len(re.findall(r'terms:\s*\{\s*en:\s*"[^"]', html))
    if not ipa: sys.exit(f'{HTML.name} 里一个词条都没抓到，词条格式变了，先修 load_words()')
    if sum(1 for _ in re.finditer(r'terms:\s*\{\s*en:\s*"(?:[^"\\]|\\.)+"[^}]*\}\s*,\s*reading:', html)) != n:
        print(f'[警告] 有词条没带 reading，未纳入质检（词条总数 {n}）')
    return ipa

def load_es(html):
    """英文词 → {es 词}。同一个英文词有两种 es 写法时音频只有一份，必有一处字音不符，直接报出来"""
    out = {}
    for w, t in re.findall(r'terms:\s*\{\s*en:\s*"((?:[^"\\]|\\.)+)"([^}]*)\}', html):
        m = re.search(r'\bes:\s*"((?:[^"\\]|\\.)+)"', t)
        if m: out.setdefault(w, set()).add(m[1])
        else: print(f'[警告] {w} 没有 es 译词')
    if not out: sys.exit('一个 es 词都没抓到，词条格式变了，先修 load_es()')
    for w, v in out.items():
        if len(v) > 1: print(f'[警告] {w} 有多种 es 写法，共用一个音频：{sorted(v)}')
    return out

def key_of(word): return mod.slugify(word) + ('_es' if ES else '')

def load_ledger():
    return json.loads(LEDGER.read_text(encoding='utf-8')) if LEDGER.exists() else {}

def ledger_key(m4a):
    st = m4a.stat()
    return {'mtime': int(st.st_mtime), 'size': st.st_size, 'v': JUDGE_V}

def mark_verified(words):
    led = load_ledger()
    for w in words: led[key_of(w)] = ledger_key(path_of(w))
    LEDGER.write_text(json.dumps(led, ensure_ascii=False, indent=0), encoding='utf-8')

def path_of(word): return SOUNDS / (key_of(word) + ('.mp3' if ES else '.m4a'))

def show(r):
    print(f"  [{r['verdict']}] {r['word']}: medium={r['medium']!r} turbo={r['turbo']!r} 距离={r['dist']}" + (f" 词首多音{r['lead_ms']}ms" if r.get('lead_ms') else ''), flush=True)

def audit(full=False):
    ipa = load_words(); led = load_ledger(); bad = []; todo = []
    for w in sorted(ipa):
        p = path_of(w)
        if not p.exists(): bad.append({'word': w, 'verdict': '缺文件', 'medium': '', 'turbo': '', 'dist': []})
        elif full or led.get(key_of(w)) != ledger_key(p): todo.append(w)
    for i in range(0, len(todo), 100):
        part = todo[i:i + 100]
        res = judge([path_of(w) for w in part], part, ipa)
        mark_verified([r['word'] for r in res if r['verdict'] == '通过'])
        bad += [r for r in res if r['verdict'] != '通过']
        print(f'已查 {i + len(part)}/{len(todo)}，待处理 {len(bad)}', flush=True)
    bad.sort(key=lambda r: (r['verdict'] == '存疑', -sum(r['dist'])))
    REPORT.write_text(json.dumps(bad, ensure_ascii=False, indent=1), encoding='utf-8')
    for r in bad: show(r)
    n = lambda v: sum(r['verdict'] == v for r in bad)
    print(f"对账完成：库 {len(ipa)} 词，实查 {len(todo)}，翻车 {n('翻车')}，存疑 {n('存疑')}，缺文件 {n('缺文件')} → {REPORT.name}")

def cut_last(cm, tmp):
    full = str(tmp/'f.wav')
    subprocess.run(['afconvert','-f','WAVE','-d','LEI16@24000','-c','1',str(cm),full],check=True,capture_output=True)
    w = wave.open(full,'rb'); fr=w.getframerate(); n=w.getnframes()
    data = struct.unpack(f'<{n}h', w.readframes(n)); w.close()
    win = int(fr*0.02)
    rms = [sum(abs(x) for x in data[i:i+win])/win for i in range(0,n-win,win)]
    voiced = [i for i,v in enumerate(rms) if v>max(rms)*0.10]
    if not voiced: return None
    gaps = [(voiced[k+1]-voiced[k],k) for k in range(len(voiced)-1) if voiced[k+1]-voiced[k]>4]
    if not gaps: return None
    gaps.sort(reverse=True)
    cutpos = voiced[gaps[0][1]+1]
    t0 = max(0, cutpos*win-int(0.05*fr)); t1 = min(n,(voiced[-1]+1)*win+int(0.10*fr))
    cutw = str(tmp/'cut.wav')
    wo = wave.open(cutw,'wb'); wo.setnchannels(1); wo.setsampwidth(2); wo.setframerate(fr)
    wo.writeframes(struct.pack(f'<{t1-t0}h', *data[t0:t1])); wo.close()
    cand = tmp/'cand.m4a'; mod.wav_to_m4a(Path(cutw), cand); return cand

def candidates(word, synth):
    """按好坏顺序列出候选：直读语速网格 → 拼写/音素变体 → 载体短语切后段"""
    texts = TEXT_VARIANTS.get(word.lower(), []) + [word]
    out = [(f'direct<{t}>@{v}', lambda d, t=t, v=v: synth(t, v, d)) for t in texts for v in SPEEDS]
    return out + [(f'carrier<{c}>', lambda d, c=c: cut_last(synth(c.format(w=word), 0.9, d), d)) for c in CARRIERS]

def candidates_es(word, es):
    """同一声线换语速/标点重出。只认一种 es 写法，写法有冲突的先改词条"""
    if len(es) != 1: sys.exit(f'{word} 有多种 es 写法 {sorted(es)}，先统一词条再重做')
    t = next(iter(es))
    def make(text, rate):
        def run(d):
            out = d / 'c.mp3'
            subprocess.run([EDGE_TTS, '-t', text, '-v', ES_VOICE, f'--rate={rate}', '--write-media', str(out)], check=True, capture_output=True, timeout=60)
            return out if out.stat().st_size else None
        return run
    return [(f'<{x}>@{r}', make(x, r)) for r in ('-10%', '-20%', '-30%', '+0%') for x in (t + '.', t, f'¡{t}!')]

def trim_lead(m4a, ipas, tmp):
    """词首多念了元音就从擦音起点切开，前面全扔；没有就原样返回"""
    noise, start = lead_scan(pcm(m4a), ipas)
    if not noise: return m4a
    wav, out = tmp / 'trim.wav', tmp / 'trim.m4a'
    subprocess.run(['ffmpeg','-v','error','-y','-i',str(m4a),'-af',f'atrim=start={start:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.008,adelay=60:all=1',
                    '-ar','24000','-ac','1',str(wav)], check=True, capture_output=True)
    mod.wav_to_m4a(wav, out); return out

def make_best(words, ipa, keep_doubtful=False):
    """给每个词合成并挑出过判定的发音，返回没成的词。
    分轮做：每轮给还没过的词各出几个候选，攒一批一起判，过了就落盘退出——多数词第一轮就结束。
    keep_doubtful：全程没有「通过」时落一个「存疑」的（新词用，不记台账，下次 audit 会再报）。"""
    if not words: return []
    synth = None
    if not ES:
        mod._patch_mlx_audio_sinegen()
        from mlx_audio.tts.utils import load_model
        from mlx_audio.tts.generate import generate_audio
        model = load_model(mod.MODEL_NAME)
        def synth(text, speed, tmp):
            out = tmp / 'c.m4a'
            with contextlib.redirect_stdout(io.StringIO()):
                mod.synth_kokoro(model, generate_audio, text, speed, out, tmp)
            return out
    with tempfile.TemporaryDirectory() as td:
        queue = {w: candidates_es(w, ipa[w]) if ES else candidates(w, synth) for w in words}; doubt = {}; pos = 0
        for size in (1, 3, 4, 99):
            def build(job):
                w, k, (name, make) = job
                tmp = Path(td, f'{mod.slugify(w)}-{k}'); tmp.mkdir()
                try:
                    cand = make(tmp)
                    return cand and (w, name, trim_lead(cand, ipa.get(w, ()), tmp))
                except Exception: return None   # SineGen 残余崩溃、网络失败等：换下一个候选
            jobs = [(w, pos + k, c) for w, cs in queue.items() for k, c in enumerate(cs[pos:pos + size])]
            with ThreadPoolExecutor(6 if ES else 1) as ex: made = [m for m in (ex.map(build, jobs) if ES else map(build, jobs)) if m]
            pos += size
            for i in range(0, len(made), 100):
                part = made[i:i + 100]
                for (w, name, cand), r in zip(part, judge([c for *_, c in part], [w for w, *_ in part], ipa)):
                    if w not in queue: continue
                    if r['verdict'] == '通过':
                        shutil.copy(cand, path_of(w)); mark_verified([w]); del queue[w]; print(f'{w}: {name}', flush=True)
                    elif r['verdict'] == '存疑': doubt.setdefault(w, (name, cand))
            if not queue: break
        for w in queue:
            if keep_doubtful and w in doubt:
                shutil.copy(doubt[w][1], path_of(w)); print(f'{w}: 只有存疑版 {doubt[w][0]}，已落盘，请人耳听', flush=True)
            else: print(f'{w}: FAIL(没有写入，人工裁决)', flush=True)
        return list(queue)

def repair(only=()):
    ipa = load_words()
    if not only:
        if not REPORT.exists(): sys.exit('没有报告，先跑 audit')
        only = [r['word'] for r in json.loads(REPORT.read_text(encoding='utf-8')) if r['verdict'] in ('翻车', '缺文件')]
    fail = make_best(only, ipa)
    print(f'修复完成：{len(only) - len(fail)}/{len(only)}')

def main(argv):
    argv = [a for a in argv if a != '--es']
    cmd, args = (argv[0] if argv else 'audit'), argv[1:]
    if cmd == 'audit': return audit(full='--all' in args)
    if cmd not in ('check', 'repair', 'ok') or (cmd != 'repair' and not args): sys.exit(__doc__)
    ipa = load_words()
    bad = [w for w in args if w not in ipa or (cmd != 'repair' and not path_of(w).exists())]
    if bad: sys.exit(f'词库里没有或缺音频：{bad}')
    if cmd == 'repair': return repair(args)
    if cmd == 'ok':
        mark_verified(args); return print(f'已记台账：{args}')
    for r in judge([path_of(w) for w in args], args, ipa): show(r)

if __name__ == '__main__':
    main(sys.argv[1:])
