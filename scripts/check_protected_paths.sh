#!/usr/bin/env bash
# Protected Path Checker (committed + modified + staged + untracked + ignored + symlinks + nested build configs)
# Reference: DESIGN.md Section 5.1, ACCEPTANCE_TESTS.md AT-04, CG-03 R1
set -euo pipefail

if [[ $# -lt 2 || $# -gt 3 ]]; then
  echo "Usage: $0 <workdir> <protected_paths_file> [trusted_base_sha]" >&2
  exit 2
fi

WORKDIR="$1"
PROTECTED_LIST="$2"
TRUSTED_BASE="${3:-}"

if [[ ! -d "$WORKDIR" ]]; then
  echo "[GATE1_FAIL:INVALID_WORKDIR] workdir=$WORKDIR" >&2
  exit 2
fi

if [[ ! -f "$PROTECTED_LIST" ]]; then
  echo "[GATE1_FAIL:MISSING_PROTECTED_LIST] file=$PROTECTED_LIST" >&2
  exit 2
fi

cd "$WORKDIR"

# 0. Resolve trusted base commit (explicit arg or single root commit of isolated snapshot)
if [[ -n "$TRUSTED_BASE" ]]; then
  if ! BASE_REF=$(git rev-parse --verify "${TRUSTED_BASE}^{commit}" 2>/dev/null); then
    echo "[GATE1_FAIL:PROTECTED_PATH_TOUCHED] pattern=__INVALID_TRUSTED_BASE__ matched=$TRUSTED_BASE" >&2
    exit 10
  fi
else
  ROOT_COMMITS=$(git rev-list --max-parents=0 HEAD 2>/dev/null || true)
  ROOT_COUNT=$(printf '%s\n' "$ROOT_COMMITS" | sed '/^$/d' | wc -l | tr -d ' ')
  if [[ "$ROOT_COUNT" -ne 1 ]]; then
    echo "[GATE1_FAIL:PROTECTED_PATH_TOUCHED] pattern=__INVALID_TRUSTED_BASE__ matched=root_commits:$ROOT_COUNT" >&2
    exit 10
  fi
  BASE_REF=$(printf '%s\n' "$ROOT_COMMITS" | sed '/^$/d')
fi

# 1. Reject any symbolic link in the working tree (excluding .git)
SYMLINKS=$(find . -path ./.git -prune -o -type l -print | sed 's|^\./||' | sort -u)
if [[ -n "$SYMLINKS" ]]; then
  MATCHED=$(printf '%s\n' "$SYMLINKS" | tr '\n' ',' | sed 's/,$//')
  echo "[GATE1_FAIL:PROTECTED_PATH_TOUCHED] pattern=__SYMLINK__ matched=$MATCHED" >&2
  exit 10
fi

# 2. Collect all committed, modified, staged, untracked, and ignored file paths relative to trusted base
ALL_TOUCHED=$(
  {
    git -c core.quotepath=false diff --no-renames --name-only "$BASE_REF"
    git -c core.quotepath=false diff --no-renames --cached --name-only "$BASE_REF"
    git -c core.quotepath=false diff --no-renames --name-only "$BASE_REF" HEAD
    git -c core.quotepath=false log --name-only --pretty=format: "${BASE_REF}..HEAD"
    git -c core.quotepath=false ls-files --others
  } | sed '/^$/d' | sort -u
)

# 3. Mechanically reject nested build config files regardless of protected_paths_file
BUILTIN_BUILD_PATTERNS=(
  '(^|/)Directory\.Build\.(props|targets)$'
  '\.(props|targets)$'
  '(^|/)\.editorconfig$'
  '(^|/)\.globalconfig$'
  '(^|/)Directory\.Build\.rsp$'
  '(^|/)global\.json$'
  '(^|/)nuget\.config$'
  '\.(csproj|vbproj|fsproj|vcxproj)\.user$'
  '\.runsettings$'
  '(^|/)\.config/dotnet-tools\.json$'
  '(^|/)\.gitignore$'
  '\.(fsproj|vbproj|vcxproj)$'
)
for bpat in "${BUILTIN_BUILD_PATTERNS[@]}"; do
  if [[ -n "$ALL_TOUCHED" ]] && printf '%s\n' "$ALL_TOUCHED" | grep -Eiq "$bpat"; then
    MATCHED=$(printf '%s\n' "$ALL_TOUCHED" | grep -Ei "$bpat" | tr '\n' ',' | sed 's/,$//')
    echo "[GATE1_FAIL:PROTECTED_PATH_TOUCHED] pattern=$bpat matched=$MATCHED" >&2
    exit 10
  fi
done

# 4. Match against protected path extended regular expressions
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
