"""Render a prepared article text to MP3 with Qwen3-TTS (voice clone, batched).

Usage: tts.py <in.txt> <out.mp3> [German|English] [voice]
voice = reference clip ref/<voice>.wav + ref/<voice>.txt (default de_thorsten)
Env: TTS_BATCH (default 8), TTS_DEVICE (default cuda:0), TTS_MODEL (HF id or local path).
Input format: paragraphs separated by a blank line, chunks inside a paragraph
separated by a single newline. Prints "DURATION <seconds>" on success.
"""
import os, subprocess, sys, tempfile, time

import numpy as np, soundfile as sf, torch
from qwen_tts import Qwen3TTSModel

HERE = os.path.dirname(os.path.abspath(__file__))
MID = os.environ.get("TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
DEVICE = os.environ.get("TTS_DEVICE", "cuda:0")
PARA_PAUSE, CHUNK_PAUSE = 0.55, 0.12

src, dst = sys.argv[1], sys.argv[2]
lang = sys.argv[3] if len(sys.argv) > 3 else "German"
voice = sys.argv[4] if len(sys.argv) > 4 else "de_thorsten"
paras = [[c.strip() for c in p.split("\n") if c.strip()]
         for p in open(src, encoding="utf-8").read().split("\n\n")]
paras = [p for p in paras if p]
total = sum(len(p) for p in paras)

t0 = time.time()
model = Qwen3TTSModel.from_pretrained(MID, device_map=DEVICE, dtype=torch.bfloat16)
prompt = model.create_voice_clone_prompt(
    ref_audio=os.path.join(HERE, "ref", voice + ".wav"),
    ref_text=open(os.path.join(HERE, "ref", voice + ".txt"), encoding="utf-8").read().strip())
print(f"model loaded in {time.time() - t0:.0f}s, {total} chunks", flush=True)

BATCH = int(os.environ.get("TTS_BATCH", "8"))  # GPU is underused at batch 1 (Python-bound); 8 ≈ 6x faster
if BATCH < 1:
    raise ValueError("TTS_BATCH must be positive")

# flatten chunks, remember the pause after each; batch similar lengths together, then restore order
items = []
for para in paras:
    for j, chunk in enumerate(para):
        items.append((chunk, PARA_PAUSE if j == len(para) - 1 else CHUNK_PAUSE))
order = sorted(range(len(items)), key=lambda i: len(items[i][0]))
wav_by_idx, sr, done = {}, 24000, 0
single = prompt if not isinstance(prompt, list) else prompt[:1]
batch_size = BATCH
while done < total:
    idx = order[done:done + batch_size]
    texts = [items[i][0] for i in idx]
    pr = single * len(idx) if isinstance(single, list) else single
    try:
        wavs, sr = model.generate_voice_clone(text=texts, language=[lang] * len(idx), voice_clone_prompt=pr)
    except RuntimeError as e:
        message = str(e).lower()
        if len(idx) == 1 or not ("cuda out of memory" in message or "cublas_status_alloc_failed" in message):
            raise
        batch_size = len(idx) // 2
        print(f"Reducing TTS batch to {batch_size} after a GPU allocation failure", flush=True)
        continue
    for i, w in zip(idx, wavs):
        wav_by_idx[i] = np.asarray(w, np.float32).reshape(-1)
    done += len(idx)
    print(f"chunk {done}/{total} done ({time.time() - t0:.0f}s)", flush=True)

parts = []
for i, (_, gap) in enumerate(items):
    parts += [wav_by_idx[i], np.zeros(int(sr * gap), np.float32)]
audio = np.concatenate(parts)
peak = float(np.max(np.abs(audio))) or 1.0
audio = audio * min(1.0, 0.95 / peak)
with tempfile.NamedTemporaryFile(suffix=".wav", dir=os.path.dirname(os.path.abspath(dst))) as tmp:
    sf.write(tmp.name, audio, sr)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp.name,
                    "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ac", "1", "-ar", "44100",
                    "-b:a", "96k", dst], check=True)
print(f"DURATION {len(audio) / sr:.1f}", flush=True)
print(f"total {time.time() - t0:.0f}s", flush=True)
