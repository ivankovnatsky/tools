{ pkgs }:

# uv and ffmpeg come from PATH; uv runs the engines that need their own deps.
pkgs.writeShellScriptBin "tts" ''
  exec uv run --quiet --script ${./.}/tts.py "$@"
''
