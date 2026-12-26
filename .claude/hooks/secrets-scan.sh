#!/usr/bin/env bash
FILE_PATH=$(jq -r '.tool_input.file_path // empty')

case "$FILE_PATH" in
"$CLAUDE_PROJECT_DIR"/*) ;;
*) exit 0 ;;
esac
[ -f "$FILE_PATH" ] || exit 0

SCANNER=$(command -v betterleaks || command -v gitleaks) || exit 0
cd "$CLAUDE_PROJECT_DIR" || exit 0

# Only uncommitted lines: committed false positives would fire on every edit.
if git ls-files --error-unmatch -- "$FILE_PATH" >/dev/null 2>&1; then
  TEXT=$(git diff HEAD --unified=0 --no-color --no-ext-diff -- "$FILE_PATH" | sed -n '/^+++ /d; s/^+//p')
else
  TEXT=$(cat "$FILE_PATH")
fi

# Claude reads only stderr when a hook exits 2.
if ! RESULT=$("$SCANNER" stdin --redact --no-banner --no-color --exit-code 1 <<<"$TEXT" 2>&1); then
  echo "Potential secrets in $FILE_PATH, remove them:" >&2
  echo "$RESULT" >&2
  echo "False positive: add a 'gitleaks:allow' comment on the line." >&2
  exit 2
fi
