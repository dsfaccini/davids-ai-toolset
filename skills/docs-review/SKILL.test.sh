#!/usr/bin/env bash
# Structure, hygiene, and portability checks for the docs-review skill.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
SKILL="$DIR/SKILL.md"
README="$DIR/README.md"
fails=0

check() { # <label> <command...>
  local label="$1"; shift
  if "$@" >/dev/null 2>&1; then echo "ok   $label"; else echo "FAIL $label"; fails=$((fails + 1)); fi
}
absent() { # <label> <extended regex> <file...>
  local label="$1" re="$2"; shift 2
  if grep -n -i -E -e "$re" "$@" >/dev/null 2>&1; then
    echo "FAIL $label"; grep -n -i -E -e "$re" "$@"; fails=$((fails + 1))
  else echo "ok   $label"; fi
}

# Frontmatter extraction and basic YAML validation.
first_line=$(head -n 1 "$SKILL")
closing_line=$(awk 'NR>1 && $0=="---" {print NR; exit}' "$SKILL")
check "frontmatter opens with ---" test "$first_line" = "---"
check "frontmatter closes with ---" test -n "$closing_line"

front=$(awk 'NR==1&&$0!="---"{exit} NR>1&&$0=="---"{exit} NR>1{print}' "$SKILL")
check "frontmatter has valid key: value lines" bash -c '
  printf "%s\n" "$1" | awk "
    NF == 0 { next }
    /^[a-z][a-z0-9_-]*:[[:space:]]+.+/ { next }
    { bad = 1 }
    END { exit bad }
  "
' _ "$front"

name=$(printf '%s\n' "$front" | sed -n 's/^name: *//p')
desc=$(printf '%s\n' "$front" | sed -n 's/^description: *//p')
desc_len=${#desc}

check "name matches the folder" test "$name" = "$(basename "$DIR")"
check "description is set" test -n "$desc"
check "description is under 1024 chars ($desc_len)" test "$desc_len" -lt 1024
check "unquoted description has no colons" bash -c '
  d="$1"
  case "$d" in
    \"*\"|"'\''"*"'\''") exit 0 ;;
    *:*) exit 1 ;;
    *) exit 0 ;;
  esac
' _ "$desc"
check "description says when to load" grep -qi 'load when' <<<"$desc"
check "description says when to skip" grep -qi 'skip' <<<"$desc"

# Body line limit (< 500 lines).
body_lines=$(awk -v c="${closing_line:-0}" 'NR > c' "$SKILL" | wc -l | tr -d ' ')
check "body is under 500 lines ($body_lines)" test "$body_lines" -lt 500

# 4-stage pipeline structure and core invariants.
check "stage 1 surface and guard discovery" grep -qi 'Stage 1:' "$SKILL"
check "stage 1 covers packaged/bundled docs" grep -qi 'packaged.*bundled docs' "$SKILL"
check "stage 2 parallel exploration" grep -qi 'Stage 2:' "$SKILL"
check "stage 2 includes Code Ground-Truth Extractor" grep -q 'Code Ground-Truth Extractor' "$SKILL"
check "stage 2 includes six audit lenses" grep -qi 'Six audit lenses' "$SKILL"
check "stage 3 adversarial verification" grep -qi 'Stage 3:' "$SKILL"
check "stage 3 defines P0/P1/P2 ranking" bash -c 'grep -q "P0:" "$1" && grep -q "P1:" "$1" && grep -q "P2:" "$1"' _ "$SKILL"
check "stage 4 deterministic guard graduation" grep -qi 'Stage 4:' "$SKILL"
check "stage 4 prefers code-derived assertions" grep -qi 'code-derived' "$SKILL"

# Capability-tier model phrasing, not single-model or single-harness lock-in.
check "lead uses capability-tier reasoning model phrasing" grep -qi 'reasoning model' "$SKILL"
check "scouts use capability-tier light model phrasing" grep -qi 'light model' "$SKILL"
check "light model lists multiple model families and harness fallback" bash -c '
  grep -qi "Haiku" "$1" && grep -qi "Flash" "$1" && grep -qi "mini" "$1" && grep -qi "equivalent" "$1"
' _ "$SKILL"
absent "no Antigravity-only model lock-in" '(^|[^A-Za-z0-9_])(Hydrogen|Neon|Carbon|Argon|Orchestrator[[:space:]]*\()([^A-Za-z0-9_]|$)' "$SKILL" "$README"
absent "no bare harness-specific tool names" '(^|[^A-Za-z0-9_])(invoke_subagent|AskUserQuestion|EnterWorktree)([^A-Za-z0-9_]|$)' "$SKILL"

# README install line and test command.
check "README includes npx skills add command" grep -qF 'npx skills add dsfaccini/davids-ai-toolset --skill docs-review' "$README"
check "README includes test command" grep -qF 'bash skills/docs-review/SKILL.test.sh' "$README"

# Public repo hygiene: no home paths, secrets, security material, or local config escapes.
absent "no absolute home paths" '/(Users|home)/[A-Za-z0-9._-]+' "$SKILL" "$README"
absent "no secrets" '(ghp_|github_pat_|sk-[A-Za-z0-9]{10,}|api[_-]?key|password *=|token *=)' "$SKILL" "$README"
absent "no security material" 'vuln''erab|embar''go|(^|[^A-Za-z0-9_])CVE-|exploit|advis''ory' "$SKILL" "$README"
absent "no hardcoded local harness paths in SKILL.md" '~/\.(claude|codex|gemini|pi)/' "$SKILL"

[ "$fails" -eq 0 ] && echo "all checks passed" || { echo "$fails check(s) failed"; exit 1; }
