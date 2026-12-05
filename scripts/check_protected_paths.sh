#!/usr/bin/env bash
# Protected Path Checker (modified + staged + untracked files)
# Reference: DESIGN.md Section 5.1, ACCEPTANCE_TESTS.md AT-04
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <workdir> <protected_paths_file>" >&2
  exit 2
fi

WORKDIR="$1"
PROTECTED_LIST="$2"

if [[ ! -d "$WORKDIR" ]]; then
  echo "[GATE1_FAIL:INVALID_WORKDIR] workdir=$WORKDIR" >&2
  exit 2
fi

if [[ ! -f "$PROTECTED_LIST" ]]; then
  echo "[GATE1_FAIL:MISSING_PROTECTED_LIST] file=$PROTECTED_LIST" >&2
  exit 2
fi

cd "$WORKDIR"

# 1. Collect all modified, staged, and untracked (newly added) file paths
ALL_TOUCHED=$(
  {
    git diff --name-only HEAD
    git diff --cached --name-only
    git ls-files --others --exclude-standard
  } | sort -u
)

# 2. Match against protected path extended regular expressions
while IFS= read -r pattern || [[ -n "$pattern" ]]; do
  # Trim CR if present
  pattern="${pattern%$'\r'}"
  [[ -z "$pattern" || "$pattern" =~ ^[[:space:]]*# ]] && continue
  if [[ -n "$ALL_TOUCHED" ]] && printf '%s\n' "$ALL_TOUCHED" | grep -Eq "$pattern"; then
    MATCHED=$(printf '%s\n' "$ALL_TOUCHED" | grep -E "$pattern" | tr '\n' ',' | sed 's/,$//')
    echo "[GATE1_FAIL:PROTECTED_PATH_TOUCHED] pattern=$pattern matched=$MATCHED" >&2
    exit 10
  fi
done < "$PROTECTED_LIST"

exit 0
