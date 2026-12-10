# /// script
# requires-python = ">=3.10"
# ///
"""Text file to MP3 with a local TTS engine, and checks on the result.

Usage: tts [-e ENGINE] [--lang uk|en] IN.txt OUT.mp3 [--voice NAME] [--speed 1.0] [--steps N]
       tts check OUT.mp3 [IN.txt]

Engines (each runs in its own runtime, set up on first use):
  supertonic  default; Supertonic 3, ONNX on the CPU (uv tool `supertonic`); voices F1-F5, M1-M5
  omni        OmniVoice via mlx-audio on the GPU (uv script deps); Qwen3-based; --steps (32)
  holos       HolosTTS via MLX on the GPU (uv script deps); Ukrainian only; --voice '?' lists voices
  piper       Piper (uv tool `piper-tts`); voice per language, e.g. uk_UA-tetiana-high
  say         macOS say; voice per language, `say -v '?'` lists them

Never overwrites OUT. Needs uv and ffmpeg in PATH.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path.home()
ENGINES = Path(__file__).resolve().parent / "engines"
UV_TOOLS = HOME / ".local/share/uv/tools"
PIPER_VOICES = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "piper/voices"

LANGS = {
    # supertonic: config.SUPPORTED_LANGUAGES; omni: 600+ languages (model card)
    "supertonic": None,
    "omni": None,
    "holos": {"uk"},
    "piper": {"uk": "uk_UA-tetiana-high", "en": "en_US-lessac-high"},
    "say": {"uk": "Lesya", "en": "Samantha"},
}


def run(cmd, **kw):
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def to_mp3(src, out):
    run(["ffmpeg", "-loglevel", "error", "-n", "-i", src, "-ac", "1", "-b:a", "64k", out])


def piper_text(text):
    # Ukrainian eSpeak reads these aloud ("лапки", "три крапки", "амперсанд", "коса риска")
    text = re.sub("[«»\"„“”]", "", text)
    text = text.replace("…", ".")
    text = re.sub(r"\s*&\s*", " і ", text)
    return text.replace("/", " ")


def synth(a, tmp):
    wav = tmp / "out.wav"
    langs = LANGS[a.engine]
    if langs is not None and a.lang not in langs and not (a.voice and isinstance(langs, dict)):
        sys.exit(f"{a.engine} has no {a.lang}: {', '.join(sorted(langs))}")
    voice = a.voice or (langs.get(a.lang) if isinstance(langs, dict) else None)
    if a.engine == "supertonic":
        voice = voice or "F2"
    if a.engine == "supertonic":
        python = UV_TOOLS / "supertonic/bin/python"
        if not (HOME / ".cache/supertonic3/onnx/tts.json").exists():
            run([HOME / ".local/bin/supertonic", "download"])
        run([python, "-I", ENGINES / "supertonic.py", a.input, wav, voice, a.speed, a.lang])
    elif a.engine in ("omni", "holos"):
        cmd = ["uv", "run", "--quiet", "--script", ENGINES / f"{a.engine}.py", a.input, wav]
        if voice:
            cmd += ["--voice", voice]
        if a.engine == "omni":
            out = Path(a.output)
            cmd += ["--lang", a.lang, "--steps", a.steps, "--parts-dir", out.parent / f".{out.stem}.parts"]
            if a.voice_text:
                cmd += ["--voice-text", a.voice_text]
        run(cmd + ["--speed", a.speed])
    elif a.engine == "piper":
        model = PIPER_VOICES / f"{voice}.onnx"
        if not model.exists():
            python = UV_TOOLS / "piper-tts/bin/python"
            run([python, "-m", "piper.download_voices", "--data-dir", PIPER_VOICES, voice])
        clean = tmp / "clean.txt"
        text = Path(a.input).read_text(encoding="utf-8")
        clean.write_text(piper_text(text) if a.lang == "uk" else text, encoding="utf-8")
        run([HOME / ".local/bin/piper", "-m", model, "-i", clean, "-f", wav,
             "--sentence-silence", "0.4", "--length-scale", 1 / a.speed])
    elif a.engine == "say":
        wav = tmp / "out.aiff"
        run(["say", "-v", voice, "-r", round(185 * a.speed), "-f", a.input, "-o", wav])
    return wav


def probe(path, *filters):
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-af", ",".join(filters), "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    return r.stderr


def check(a):
    dur = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", a.output],
        capture_output=True, text=True, check=True,
    ).stdout)
    print(f"duration  {int(dur // 60)}:{int(dur % 60):02d}")
    if a.input:
        words = len(Path(a.input).read_text(encoding="utf-8").split())
        print(f"words     {words}, {words / dur * 60:.0f}/min (expect ~110-130)")
    log = probe(a.output, "volumedetect", "silencedetect=n=-40dB:d=3")
    mean = re.search(r"mean_volume: (\S+) dB", log).group(1)
    peak = re.search(r"max_volume: (\S+) dB", log).group(1)
    print(f"volume    mean {mean} dB, max {peak} dB" + ("  (may clip)" if float(peak) >= 0 else ""))
    gaps = re.findall(r"silence_duration: (\S+)", log)
    print(f"gaps      {len(gaps)} silences >= 3 s" + (f": {', '.join(gaps)} s" if gaps else ""))


def main():
    if sys.argv[1:2] == ["check"]:
        p = argparse.ArgumentParser(prog="tts check")
        p.add_argument("output", help="MP3 to check")
        p.add_argument("input", nargs="?", help="its text file, for words per minute")
        return check(p.parse_args(sys.argv[2:]))

    p = argparse.ArgumentParser(
        prog="tts", description=__doc__.split("\n")[0], epilog="tts check OUT.mp3 [IN.txt]: checks"
    )
    p.add_argument("input", help="text file")
    p.add_argument("output", help="MP3 to write (never overwritten)")
    p.add_argument("-e", "--engine", default="supertonic",
                   choices=["supertonic", "omni", "holos", "piper", "say"])
    p.add_argument("-l", "--lang", default="uk", help="language code: uk (default), en, ...")
    p.add_argument("--voice", help="engine voice; omni: a reference WAV to clone")
    p.add_argument("--voice-text", help="omni: exact transcript of the --voice WAV")
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--steps", type=int, default=32, help="omni diffusion steps (fewer: faster, worse)")
    a = p.parse_args()
    if os.path.exists(a.output):
        sys.exit(f"{a.output} exists")
    with tempfile.TemporaryDirectory() as tmp:
        to_mp3(synth(a, Path(tmp)), a.output)
    print(a.output)


if __name__ == "__main__":
    main()
