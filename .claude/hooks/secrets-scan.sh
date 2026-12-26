#!/usr/bin/env bash
set -o pipefail

# Exit 1 is shown to the user and doesn't block; exit 2 sends stderr to Claude.
fail() {
  echo "Secrets scan did not run${FILE_PATH:+ on $FILE_PATH}: $1" >&2
  exit 1
}

for cmd in jq git; do
  command -v "$cmd" >/dev/null || fail "install $cmd"
done

FILE_PATH=$(jq -r '.tool_input.file_path // empty') || fail "unreadable hook input"
[ -f "$FILE_PATH" ] || exit 0
# git shows a symlink's target path instead of the file's content.
FILE_PATH=$(realpath "$FILE_PATH") || fail "unreadable path"

DIR=$(dirname "$FILE_PATH")
NAME=$(basename "$FILE_PATH")

# This repo only, its other worktrees included.
common_dir() { git -C "$1" rev-parse --path-format=absolute --git-common-dir 2>/dev/null; }
REPO=$(common_dir "$DIR") || exit 0
[ "$REPO" = "$(common_dir "$CLAUDE_PROJECT_DIR")" ] || exit 0

# Some betterleaks rules match on the file name.
REL_PATH=$(git -C "$DIR" rev-parse --show-prefix)$NAME
if command -v betterleaks >/dev/null; then
  scan() { betterleaks stdin --no-banner --silent --exit-code 0 --set-attr path="$REL_PATH" -o - 2>/dev/null; }
elif command -v gitleaks >/dev/null; then
  scan() { gitleaks stdin --no-banner --log-level error --exit-code 0 -f json -r - 2>/dev/null; }
else
  fail "install betterleaks or gitleaks"
fi

# Both report formats as [{values, rule, line}]. A credential pair is one finding
# with the second value in its components.
findings() {
  scan | jq -ce '(if type == "object" then .findings else . end)
    | map({values: [.match.value?, .component_sets[]?.components[]?.match.value?, .Secret | strings], rule: (.rule_id // .RuleID),
           line: (.location.start_line? // .StartLine)})'
}

NEW=$(findings <"$FILE_PATH") || fail "scanner error"
[ "$NEW" = "[]" ] && exit 0

# Findings already committed in this file would fire on every edit.
OLD="[]"
if git -C "$DIR" cat-file -e "HEAD:./$NAME" 2>/dev/null; then
  OLD=$(git -C "$DIR" show --no-textconv "HEAD:./$NAME" | findings) || fail "scanner error"
fi

# Values go through stdin, never argv, and are never printed.
RESULT=$(printf '%s\n%s\n' "$NEW" "$OLD" |
  jq -rs '(.[1] | map(.values[])) as $old | .[0][] | select(.values - $old != [])
    | "  line \(.line // "?"): \(.rule)"') || fail "report error"
[ -z "$RESULT" ] && exit 0

{
  echo "Potential secrets in $FILE_PATH, remove them:"
  echo "$RESULT"
  echo "False positive: add a 'gitleaks:allow' comment on the line."
} >&2
exit 2
