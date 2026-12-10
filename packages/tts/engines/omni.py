# /// script
# requires-python = "==3.12.*"
# dependencies = [
#   "mlx-audio==0.6.5",
#   "soundfile",
# ]
# ///
"""OmniVoice engine for tts: IN.txt OUT.wav [--lang uk] [--steps 32] [--speed 1.0].

One paragraph per line. The first paragraph picks a voice; every later one
clones it (ref_audio plus its exact ref_text), so the voice stays the same.
Paragraph WAVs go to a parts dir next to OUT and are reused on a rerun, so a
long run can resume. The first run installs mlx-audio and downloads the
model into the Hugging Face cache.
"""

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from huggingface_hub import snapshot_download
from mlx_audio.tts.utils import load_model

REPO = "mlx-community/OmniVoice-bf16"
REVISION = "8fb0b754cad788aaefec690cd55c207e8a628f85"

p = argparse.ArgumentParser(prog="tts -e omni")
p.add_argument("input")
p.add_argument("output")
p.add_argument("--lang", default="uk")
p.add_argument("--steps", type=int, default=32)
p.add_argument("--speed", type=float, default=1.0)
p.add_argument("--voice", help="reference WAV to clone; needs --voice-text")
p.add_argument("--voice-text", help="exact transcript of --voice")
p.add_argument("--parts-dir", help="dir for per-paragraph WAVs, kept to resume (default: hidden dir next to OUT)")
a = p.parse_args()
if bool(a.voice) != bool(a.voice_text):
    p.error("--voice and --voice-text go together")

lines = [l.strip() for l in Path(a.input).read_text(encoding="utf-8").splitlines() if l.strip()]
out = Path(a.output)
parts = Path(a.parts_dir) if a.parts_dir else out.parent / f".{out.stem}.parts"
# Reuse saved paragraphs only from a run with the same text and settings
stamp = hashlib.sha256(repr((lines, a.lang, a.steps, a.speed, a.voice, a.voice_text)).encode()).hexdigest()
saved = parts / "stamp"
if parts.exists() and not saved.exists() and any(parts.iterdir()):
    sys.exit(f"{parts} is not empty and not a tts parts dir")
if saved.exists() and saved.read_text() != stamp:
    shutil.rmtree(parts)
parts.mkdir(parents=True, exist_ok=True)
(parts / "stamp").write_text(stamp)

model = load_model(snapshot_download(REPO, revision=REVISION))
sr = model.config.sample_rate
ref_audio, ref_text = a.voice, a.voice_text


def generate(text, **kw):
    chunks = [np.asarray(r.audio, dtype=np.float32).reshape(-1) for r in model.generate(
        text=text, language=a.lang, num_steps=a.steps, speed=a.speed, verbose=False, **kw)]
    return np.concatenate(chunks)


for i, line in enumerate(lines):
    part = parts / f"{i:03d}.wav"
    if not part.exists():
        kw = {"ref_audio": ref_audio, "ref_text": ref_text} if ref_audio else {}
        sf.write(part, generate(line, **kw), sr)
    if not ref_audio:
        ref_audio, ref_text = str(part), line
    print(f"\r{i + 1}/{len(lines)}", end="", file=sys.stderr, flush=True)
print(file=sys.stderr)

gap = np.zeros(int(sr * 0.4), dtype=np.float32)
audio = [x for i in range(len(lines)) for x in (sf.read(parts / f"{i:03d}.wav", dtype="float32")[0], gap)]
sf.write(a.output, np.concatenate(audio), sr)
shutil.rmtree(parts)
