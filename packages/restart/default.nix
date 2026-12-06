{ pkgs }:

pkgs.writeShellScriptBin "restart" (builtins.readFile ./restart.sh)
