import glob, io, os, re, sys, time
import numpy as np, soundfile as sf, pyarrow.parquet as pq, torch, torchaudio
from qwen_tts import Qwen3TTSModel
D = os.path.expanduser("~/podcast-tts/voicecand")
FEMALE = ["92", "8051", "9136", "11614", "11697", "12787"]
rows = []
for f in glob.glob(f"{D}/src/*.parquet"):
    for r in pq.read_table(f).to_pylist():
        if r["speaker"] in FEMALE and 11 <= r["duration"] <= 18:
            rows.append(r)
picked = {}
for r in sorted(rows, key=lambda r: abs(r["duration"] - 14)):
    t = r["text_no_preprocessing"].strip()
    if r["speaker"] in picked or not re.fullmatch(r"[A-Za-z0-9 ,.;:'\"!?\-’“”]+", t) or not t[-1] in ".!?\"”":
        continue
    picked[r["speaker"]] = r
os.makedirs(f"{D}/ref", exist_ok=True)
for sp, r in picked.items():
    a = r["audio"]
    wav, sr = sf.read(io.BytesIO(a["bytes"]), dtype="float32")
    if wav.ndim > 1: wav = wav.mean(1)
    wav = torchaudio.functional.resample(torch.from_numpy(wav), sr, 24000).numpy()
    wav = wav / max(1e-6, np.abs(wav).max()) * 0.9
    sf.write(f"{D}/ref/hifi_{sp}.wav", wav, 24000)
    open(f"{D}/ref/hifi_{sp}.txt", "w").write(r["text_no_preprocessing"].strip())
    print(sp, round(r["duration"], 1), r["text_no_preprocessing"][:90], flush=True)

SAMPLE = [
 "Git worktrees let you check out several branches of the same repository at once, each in its own directory.",
 "That makes them a natural fit for running multiple coding agents in parallel: one session can build a new feature while another fixes a bug, and neither steps on the other's files.",
 "To get started, create a worktree with a short name, open it in a second terminal, and start a fresh session there.",
 "When you're done, merge the branch back and remove the worktree. It takes about thirty seconds, and it keeps your main checkout clean.",
]
m = Qwen3TTSModel.from_pretrained("Qwen/Qwen3-TTS-12Hz-1.7B-Base", device_map="cuda:0", dtype=torch.bfloat16)
os.makedirs(f"{D}/out", exist_ok=True)
for sp in picked:
    p = m.create_voice_clone_prompt(ref_audio=f"{D}/ref/hifi_{sp}.wav", ref_text=open(f"{D}/ref/hifi_{sp}.txt").read())
    pr = p * len(SAMPLE) if isinstance(p, list) else p
    t = time.time()
    wavs, sr = m.generate_voice_clone(text=SAMPLE, language=["English"] * len(SAMPLE), voice_clone_prompt=pr)
    parts = []
    for w in wavs:
        parts += [np.asarray(w, np.float32).reshape(-1), np.zeros(int(sr * 0.45), np.float32)]
    out = np.concatenate(parts)
    sf.write(f"{D}/out/en_{sp}.wav", out / max(1e-6, np.abs(out).max()) * 0.9, sr)
    print(f"speaker {sp}: {time.time()-t:.0f}s for {len(out)/sr:.0f}s", flush=True)
