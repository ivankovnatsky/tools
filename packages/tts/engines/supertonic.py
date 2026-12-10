"""Supertonic 3 engine for tts: IN.txt OUT.wav VOICE SPEED LANG.

Runs in the `supertonic` uv tool's Python. The model rejects characters
outside its vocabulary (e.g. the Ukrainian apostrophe U+02BC), so normalise
Ukrainian apostrophes and drop the rest, listing them on stderr.
"""

import re
import sys

import numpy as np
from supertonic import TTS
from supertonic.config import SUPPORTED_LANGUAGES

src, out, voice, speed, lang = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4]), sys.argv[5]

if lang not in SUPPORTED_LANGUAGES:
    sys.exit(f"supertonic has no {lang}: {', '.join(SUPPORTED_LANGUAGES)}")

text = open(src, encoding="utf-8").read()
if lang == "uk":
    text = re.sub("[ʼ’‘`]", "'", text)
tts = TTS(auto_download=False)
ok, bad = tts.model.text_processor.validate_text(text)
if not ok:
    print(f"dropping unsupported characters: {bad}", file=sys.stderr)
    text = "".join(c for c in text if c not in set(bad))

# One call takes at most 100,000 characters: split at paragraphs
chunks, cur = [], ""
for para in text.split("\n"):
    if cur and len(cur) + len(para) > 90_000:
        chunks.append(cur)
        cur = ""
    cur += para + "\n"
chunks.append(cur)

style = tts.get_voice_style(voice_name=voice)
parts = []
for chunk in chunks:
    if chunk.strip():
        wav, _ = tts.synthesize(text=chunk, lang=lang, voice_style=style, speed=speed)
        parts.append(wav)
tts.save_audio(np.concatenate(parts, axis=-1), out)
