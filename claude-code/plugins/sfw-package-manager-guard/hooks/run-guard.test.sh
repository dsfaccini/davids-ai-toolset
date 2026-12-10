#!/usr/bin/env bash
# Verifies sfw-package-manager-guard across Claude, Codex, and Antigravity protocols.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
RUN="$DIR/run-guard.sh"
export HOME=/fixture-home
export SFW_SHIMS_DIR=/fixture-home/.local/share/sfw-shims

fails=0
check() {  # <want blocked> <command> [extra_env...]
  local want=$1 cmd=$2
  shift 2
  local claude_payload codex_payload agy_payload
  claude_payload=$(jq -nc --arg c "$cmd" '{tool_name:"Bash",tool_input:{command:$c}}')
  codex_payload=$(jq -nc --arg c "$cmd" '{tool_name:"exec_command",tool_input:{cmd:$c}}')
  agy_payload=$(jq -nc --arg c "$cmd" '{toolCall:{name:"run_command",args:{CommandLine:$c}}}')

  local claude codex agy
  env "$@" bash "$RUN" <<< "$claude_payload" >/dev/null 2>&1
  [ $? -eq 2 ] && claude=true || claude=false

  local codex_dec
  codex_dec=$(env "$@" bash "$RUN" --protocol codex <<< "$codex_payload" 2>/dev/null \
    | jq -r 'try .hookSpecificOutput.permissionDecision catch ""')
  [ "$codex_dec" = "deny" ] && codex=true || codex=false

  local agy_dec
  agy_dec=$(env "$@" bash "$RUN" --protocol antigravity <<< "$agy_payload" 2>/dev/null \
    | jq -r 'try .decision catch ""')
  [ "$agy_dec" = "deny" ] && agy=true || agy=false

  if [ "$claude" = "$want" ] && [ "$codex" = "$want" ] && [ "$agy" = "$want" ]; then
    echo "ok   [$want] $cmd"
  else
    echo "FAIL want=$want claude=$claude codex=$codex agy=$agy  $cmd"
    fails=$((fails + 1))
  fi
}

# Blocked cases
check true '/opt/homebrew/bin/npm install lodash'
check true '/usr/local/bin/pip3 install requests'
check true '/usr/local/bin/uv add httpx'
check true '/usr/local/bin/uv pip install requests'
check true '/usr/local/bin/uv run --with httpx python -c "import httpx"'
check true '/usr/local/bin/uvx ruff check .'
check true 'PATH=/usr/bin npm install lodash'
check true 'PATH=/usr/bin uv add httpx'
check true 'env PATH=/usr/bin npm install lodash'
check true 'env PATH=/usr/bin uv pip install requests'
check true 'command -p pip3 install requests'
check true 'python -m pip install requests'
check true 'python3 -m pip install -r requirements.txt'
check true 'python3.12 -m pip download httpx'
check true 'python3 -m pip wheel .'
check true 'python3 -um pip install requests'
check true 'python3 -umpip install requests'
check true 'python3 -m pip --debug install requests'
check true 'uv run python -m pip install requests'
check true 'uv run -m pip install requests'
check true 'uv run --module pip install requests'
check true '/usr/local/bin/uv run -whttpx python -c "pass"'
check true 'env -P /usr/local/bin uv add httpx'
check true 'env -u PATH uv add httpx'
check true 'exec -c uv add httpx'
check true '"/usr/local/bin/uv" add httpx'
check true '"python3" -m pip install requests'

# Allowed cases
check false 'npm install lodash'
check false 'pip install requests'
check false 'pip3 install requests'
check false 'uv add httpx'
check false 'env --chdir=/tmp uv add httpx'
check false 'uv run -m pip list'
check false 'uvx ruff check .'
check false '/usr/local/bin/uv --version'
check false '/usr/local/bin/uv run pytest tests/'
check false '/usr/local/bin/uv pip list'
check false '/fixture-home/.local/share/sfw-shims/npm install lodash'
check false '.venv/bin/python -m pip install requests'
check false 'python3 -m pip list'
check false 'python3 -m pip --version'
check false 'python3 -m pip show requests'
check false 'python3 -m pip uninstall -y requests'
check false 'python3 -m pytest tests/'
check false 'npx vitest'
check false 'git push --force'  # out of scope: only unshimmed-pm runs

# Opt-in npx denial
check true  'npx vitest' SFW_GUARD_DENY_NPX=1

echo
[ "$fails" -eq 0 ] && echo "all passing" || echo "$fails failing"
exit $([ "$fails" -eq 0 ] && echo 0 || echo 1)
