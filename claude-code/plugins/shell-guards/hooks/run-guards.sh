#!/usr/bin/env bash
# Runs the compiled shell-guards binary on the tool call arriving on stdin.
#
# Usage: run-guards.sh [--protocol claude|codex|antigravity|json] [--no-cwd]
#                      [--rule <name>] [--enable <name>] [--disable <name>]
#                      [legacy-guard-filename ...]
#
# Binary resolution order:
#   1. $SHELL_GUARDS_BIN (if set and executable)
#   2. Local build in <plugin>/target/release/shell-guards (git clone / CI)
#   3. `shell-guards` on PATH
#   4. Cached release binary in ${XDG_CACHE_HOME:-$HOME/.cache}/shell-guards/
#   5. Auto-download from GitHub Releases (SHA-256 verified)
#   6. Local `cargo build --release --locked` fallback (if Cargo.toml and cargo exist)
#
# Fails open if the binary cannot be found or built.

set -u

VERSION="0.2.1"
REPO="dsfaccini/davids-ai-toolset"
RELEASE_TAG="shell-guards-v${VERSION}"

DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_ROOT="$(cd "$DIR/.." && pwd)"
CACHE_DIR="${XDG_CACHE_HOME:-${HOME:-/tmp}/.cache}/shell-guards"
CACHED_BIN="$CACHE_DIR/shell-guards-${VERSION}"

detect_target() {
  local os arch
  os=$(uname -s)
  arch=$(uname -m)
  case "$os:$arch" in
    Darwin:arm64|Darwin:aarch64) echo "aarch64-apple-darwin" ;;
    Darwin:x86_64) echo "x86_64-apple-darwin" ;;
    Linux:x86_64|Linux:amd64) echo "x86_64-unknown-linux-gnu" ;;
    Linux:aarch64|Linux:arm64) echo "aarch64-unknown-linux-gnu" ;;
    *) return 1 ;;
  esac
}

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    return 1
  fi
}

download_binary() {
  [ "${SHELL_GUARDS_NO_DOWNLOAD:-0}" = "1" ] && return 1
  command -v curl >/dev/null 2>&1 || return 1
  command -v tar >/dev/null 2>&1 || return 1

  local target asset base_url tmpdir archive expected actual
  target=$(detect_target) || return 1
  asset="shell-guards-${target}.tar.gz"
  base_url="https://github.com/${REPO}/releases/download/${RELEASE_TAG}"

  mkdir -p "$CACHE_DIR" 2>/dev/null || return 1
  tmpdir=$(mktemp -d "$CACHE_DIR/.dl.XXXXXX" 2>/dev/null) || return 1
  archive="$tmpdir/$asset"

  if ! curl -fsSL --connect-timeout 10 --max-time 60 -o "$archive" "${base_url}/${asset}" 2>/dev/null; then
    rm -rf "$tmpdir"
    return 1
  fi

  expected=""
  if [ -f "$DIR/checksums.txt" ]; then
    expected=$(awk -v f="$asset" '$2 == f || $2 == ("*" f) { print $1; exit }' "$DIR/checksums.txt")
  fi
  if [ -z "$expected" ]; then
    if curl -fsSL --connect-timeout 10 --max-time 30 -o "$tmpdir/checksums.txt" "${base_url}/checksums.txt" 2>/dev/null; then
      expected=$(awk -v f="$asset" '$2 == f || $2 == ("*" f) { print $1; exit }' "$tmpdir/checksums.txt")
    fi
  fi
  if [ -z "$expected" ]; then
    rm -rf "$tmpdir"
    return 1
  fi

  actual=$(sha256_file "$archive") || { rm -rf "$tmpdir"; return 1; }
  if [ "$actual" != "$expected" ]; then
    rm -rf "$tmpdir"
    return 1
  fi

  if ! tar -xzf "$archive" -C "$tmpdir" 2>/dev/null || [ ! -f "$tmpdir/shell-guards" ]; then
    rm -rf "$tmpdir"
    return 1
  fi
  chmod +x "$tmpdir/shell-guards" 2>/dev/null || true
  mv -f "$tmpdir/shell-guards" "$CACHED_BIN" 2>/dev/null || { rm -rf "$tmpdir"; return 1; }
  rm -rf "$tmpdir"
  return 0
}

resolve_binary() {
  if [ -n "${SHELL_GUARDS_BIN:-}" ] && [ -x "$SHELL_GUARDS_BIN" ]; then
    printf '%s\n' "$SHELL_GUARDS_BIN"
    return 0
  fi
  if [ -x "$PLUGIN_ROOT/target/release/shell-guards" ]; then
    printf '%s\n' "$PLUGIN_ROOT/target/release/shell-guards"
    return 0
  fi
  local on_path
  if on_path=$(command -v shell-guards 2>/dev/null) && [ -x "$on_path" ]; then
    printf '%s\n' "$on_path"
    return 0
  fi
  if [ -x "$CACHED_BIN" ]; then
    printf '%s\n' "$CACHED_BIN"
    return 0
  fi
  if download_binary && [ -x "$CACHED_BIN" ]; then
    printf '%s\n' "$CACHED_BIN"
    return 0
  fi
  if [ -f "$PLUGIN_ROOT/Cargo.toml" ] && command -v cargo >/dev/null 2>&1; then
    if cargo build --release --locked --manifest-path "$PLUGIN_ROOT/Cargo.toml" >/dev/null 2>&1 \
      && [ -x "$PLUGIN_ROOT/target/release/shell-guards" ]; then
      printf '%s\n' "$PLUGIN_ROOT/target/release/shell-guards"
      return 0
    fi
  fi
  return 1
}

fail_open() {
  local prev="" arg
  for arg in "$@"; do
    if [ "$prev" = "--protocol" ] && { [ "$arg" = "antigravity" ] || [ "$arg" = "agy" ]; }; then
      printf '{"decision":"allow"}\n'
      exit 0
    fi
    prev="$arg"
  done
  exit 0
}

BIN=$(resolve_binary) || fail_open "$@"
exec "$BIN" pre-tool-use "$@"
