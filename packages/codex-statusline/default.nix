{
  lib,
  pkgs,
  git,
}:

pkgs.writeShellScriptBin "codex-statusline" ''
  export PATH="${lib.makeBinPath [ git ]}:$PATH"
  exec ${pkgs.python3}/bin/python3 -I ${./codex-statusline.py} "$@"
''
