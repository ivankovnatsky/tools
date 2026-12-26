#!/usr/bin/env bash
FILE_PATH=$(jq -r '.tool_input.file_path // empty')

case "$FILE_PATH" in
"$CLAUDE_PROJECT_DIR"/*) ;;
*) exit 0 ;;
esac
[ -f "$FILE_PATH" ] || exit 0
command -v treefmt >/dev/null || exit 0

cd "$CLAUDE_PROJECT_DIR" || exit 0
if ! RESULT=$(treefmt --allow-missing-formatter --formatters ruff,nix,prettier "$FILE_PATH" 2>&1); then
  echo "treefmt failed on $FILE_PATH" >&2
  echo "$RESULT" >&2
  exit 2
fi
