#!/usr/bin/env bash
set -euo pipefail
dir="$(cd "$(dirname "$0")" && pwd)"
py="python3"
if command -v uv >/dev/null 2>&1; then
  pax_py="$(uv tool dir)/pydantic-ai-pax/bin/python"
  if [ -x "$pax_py" ]; then
    py="$pax_py"
  fi
fi
"$py" -m unittest discover -s "$dir/tests" -p 'test_*.py' -v
