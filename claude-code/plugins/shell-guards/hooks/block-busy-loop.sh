#!/usr/bin/env bash
DIR="$(cd "$(dirname "$0")" && pwd)"
exec bash "$DIR/run-guards.sh" "$(basename "$0")" "$@"
