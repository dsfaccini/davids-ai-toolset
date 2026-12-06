#!/usr/bin/env bash
set -euo pipefail
dir="$(cd "$(dirname "$0")" && pwd)"
python3 -m unittest discover -s "$dir/tests" -p 'test_*.py' -v
