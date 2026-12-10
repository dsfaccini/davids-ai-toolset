#!/usr/bin/env bash
# Entry point for the Antigravity sfw-package-manager-guard plugin.
# Delegates to the shared launcher when symlinked from a repo clone; otherwise
# resolves or downloads the compiled `shell-guards` release binary directly.
set -u

SELF_DIR="$(cd -P "$(dirname "$0")" && pwd)"
SHARED_RUNNER="$SELF_DIR/../../claude-code/plugins/sfw-package-manager-guard/hooks/run-guard.sh"
if [ -f "$SHARED_RUNNER" ]; then
  exec bash "$SHARED_RUNNER" "$@"
fi

VERSION="0.2.3"
REPO="dsfaccini/davids-ai-toolset"
RELEASE_TAG="shell-guards-v${VERSION}"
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
    rm -rf "$tmpdir"; return 1
  fi
  if ! curl -fsSL --connect-timeout 10 --max-time 30 -o "$tmpdir/checksums.txt" "${base_url}/checksums.txt" 2>/dev/null; then
    rm -rf "$tmpdir"; return 1
  fi
  expected=$(awk -v f="$asset" '$2 == f || $2 == ("*" f) { print $1; exit }' "$tmpdir/checksums.txt")
  actual=$(sha256_file "$archive") || { rm -rf "$tmpdir"; return 1; }
  if [ -z "$expected" ] || [ "$actual" != "$expected" ]; then
    rm -rf "$tmpdir"; return 1
  fi
  if ! tar -xzf "$archive" -C "$tmpdir" 2>/dev/null || [ ! -f "$tmpdir/shell-guards" ]; then
    rm -rf "$tmpdir"; return 1
  fi
  chmod +x "$tmpdir/shell-guards" 2>/dev/null || true
  mv -f "$tmpdir/shell-guards" "$CACHED_BIN" 2>/dev/null || { rm -rf "$tmpdir"; return 1; }
  rm -rf "$tmpdir"
}

resolve_binary() {
  if [ -n "${SHELL_GUARDS_BIN:-}" ] && [ -x "$SHELL_GUARDS_BIN" ]; then
    printf '%s\n' "$SHELL_GUARDS_BIN"; return 0
  fi
  local on_path
  if on_path=$(command -v shell-guards 2>/dev/null) && [ -x "$on_path" ]; then
    printf '%s\n' "$on_path"; return 0
  fi
  if [ -x "$CACHED_BIN" ]; then
    printf '%s\n' "$CACHED_BIN"; return 0
  fi
  if download_binary && [ -x "$CACHED_BIN" ]; then
    printf '%s\n' "$CACHED_BIN"; return 0
  fi
  return 1
}

BIN=$(resolve_binary) || { printf '{"decision":"allow"}\n'; exit 0; }
exec "$BIN" pre-tool-use --rule unshimmed-pm "$@"
