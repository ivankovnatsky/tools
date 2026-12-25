{ pkgs }:

# `subs` drives the actual Whisper engines (openai-whisper CUDA on Linux,
# mlx-whisper on macOS) via uv or a `whisper` wrapper — this derivation only provides the
# Click front-end and ensures ffmpeg is on PATH for audio extraction.
pkgs.writeShellScriptBin "subs" ''
  export PATH="${pkgs.ffmpeg}/bin:$PATH"
  exec ${pkgs.python3.withPackages (ps: [ ps.click ])}/bin/python ${./subs.py} "$@"
''
