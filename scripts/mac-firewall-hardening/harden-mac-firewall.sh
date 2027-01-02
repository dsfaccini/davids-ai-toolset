#!/bin/bash
# harden-mac-firewall.sh — Audit and harden the macOS Application Firewall for developer Macs.
#
# Reference: https://x.com/mlosap/status/2139076080744976806
#
# Usage:
#   ./harden-mac-firewall.sh [audit]
#   ./harden-mac-firewall.sh apply [--block-all] [--keep-airplay] [--dry-run]
#
# Compatible with macOS stock /bin/bash 3.2+ and macOS 13–27+.
set -euo pipefail

# On macOS 26/27+, non-platform Bash (e.g. Homebrew /opt/homebrew/bin/bash) causes
# /usr/sbin/netstat -anv -p tcp to silently return empty output. Re-exec under Apple's
# stock /bin/bash so listener inspection and active-SSH/SMB protection stay accurate.
if [[ "${SKIP_DARWIN_CHECK:-0}" != "1" && "$(uname -s)" == "Darwin" && "${BASH:-}" != "/bin/bash" && -x /bin/bash ]]; then
  exec /bin/bash "$0" ${1+"$@"}
fi

FW_BIN="${FW_BIN:-/usr/libexec/ApplicationFirewall/socketfilterfw}"
SYS_EXT_DB="${SYS_EXT_DB:-/Library/SystemExtensions/db.plist}"
DEFAULTS_BIN="${DEFAULTS_BIN:-defaults}"
NOTIFYUTIL_BIN="${NOTIFYUTIL_BIN:-notifyutil}"
KILLALL_BIN="${KILLALL_BIN:-killall}"
NETSTAT_BIN="${NETSTAT_BIN:-netstat}"
SUDO_BIN="${SUDO_BIN:-sudo}"
SYS_EXT_ROOT="$(dirname "$SYS_EXT_DB")"
APP_ROOT="${APP_ROOT:-}"
SKIP_DARWIN_CHECK="${SKIP_DARWIN_CHECK:-0}"
AIRPLAY_WAIT_ATTEMPTS="${AIRPLAY_WAIT_ATTEMPTS:-6}"

usage() {
  cat <<'EOF'
Usage:
  harden-mac-firewall.sh [audit]
  harden-mac-firewall.sh apply [--block-all] [--keep-airplay] [--dry-run]
  harden-mac-firewall.sh -h | --help

Commands:
  audit           Read-only inspection of firewall posture, allowlist risks, and
                  non-loopback TCP listeners (default; needs no sudo).
  apply           Harden the macOS Application Firewall and verify the final state.

Options for apply:
  --block-all     Enable "Block all incoming connections" (maximum lockdown;
                  breaks AirDrop, Continuity, and inbound VPN/Tailscale; keeps
                  localhost 127.0.0.1 and outbound connections working).
  --keep-airplay  Leave AirPlay Receiver enabled instead of closing ports 5000/7000.
  --dry-run       Show what apply would change without modifying anything.
EOF
}

MODE="audit"
BLOCK_ALL=0
KEEP_AIRPLAY=0
DRY_RUN=0

if [[ $# -gt 0 ]]; then
  case "$1" in
    audit|apply)
      MODE="$1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --*)
      echo "Error: unknown option '$1' before command. Run with --help." >&2
      exit 2
      ;;
    *)
      echo "Error: unknown command '$1'. Run with --help." >&2
      exit 2
      ;;
  esac
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --block-all)
      if [[ "$MODE" != "apply" ]]; then
        echo "Error: --block-all is only valid with 'apply'." >&2
        exit 2
      fi
      BLOCK_ALL=1
      shift
      ;;
    --keep-airplay)
      if [[ "$MODE" != "apply" ]]; then
        echo "Error: --keep-airplay is only valid with 'apply'." >&2
        exit 2
      fi
      KEEP_AIRPLAY=1
      shift
      ;;
    --dry-run)
      if [[ "$MODE" != "apply" ]]; then
        echo "Error: --dry-run is only valid with 'apply'." >&2
        exit 2
      fi
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option '$1'. Run with --help." >&2
      exit 2
      ;;
  esac
done

if [[ "$SKIP_DARWIN_CHECK" != "1" && "$(uname -s)" != "Darwin" ]]; then
  echo "Error: macOS only." >&2
  exit 1
fi

if [[ "$MODE" == "apply" && "$DRY_RUN" -eq 0 && "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "Error: run this script as your normal user (not via sudo); it prompts for sudo only where required." >&2
  exit 1
fi

run_sudo() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run] %s' "$SUDO_BIN"
    local arg
    for arg in "$@"; do
      printf ' %q' "$arg"
    done
    printf '\n'
    return 0
  fi
  "$SUDO_BIN" "$@"
}

run_user() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run]'
    local arg
    for arg in "$@"; do
      printf ' %q' "$arg"
    done
    printf '\n'
    return 0
  fi
  "$@"
}

macos_major_version() {
  if [[ -n "${MACOS_VERSION_OVERRIDE:-}" ]]; then
    printf '%s\n' "${MACOS_VERSION_OVERRIDE%%.*}"
    return 0
  fi
  local ver
  ver="$(sw_vers -productVersion 2>/dev/null || echo "0")"
  printf '%s\n' "${ver%%.*}"
}

# Resolve a runnable python3 without triggering macOS's /usr/bin/python3 xcrun GUI dialog
# on Macs that do not have Xcode Command Line Tools installed.
resolve_python3() {
  if [[ -n "${PYTHON_BIN:-}" ]]; then
    printf '%s\n' "$PYTHON_BIN"
    return 0
  fi
  local candidate
  local IFS=':'
  for dir in $PATH; do
    candidate="${dir%/}/python3"
    if [[ "$candidate" != "/usr/bin/python3" && -x "$candidate" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  if [[ "$(uname -s)" == "Darwin" ]]; then
    if xcode-select -p >/dev/null 2>&1 && [[ -x /usr/bin/python3 ]]; then
      printf '%s\n' "/usr/bin/python3"
      return 0
    fi
  elif [[ -x /usr/bin/python3 ]]; then
    printf '%s\n' "/usr/bin/python3"
    return 0
  fi
  return 1
}

read_listapps_raw() {
  if [[ "$MODE" == "apply" && "$DRY_RUN" -eq 0 ]]; then
    "$SUDO_BIN" "$FW_BIN" --listapps
  else
    "$FW_BIN" --listapps
  fi
}

extract_app_paths() {
  awk '/^[0-9]+ : /{sub(/^[0-9]+ : /,""); sub(/ *$/,""); print}' <<< "$1"
}

in_list() {
  local target="$1"
  local list_text="$2"
  grep -Fqx -- "$target" <<< "$list_text"
}

app_rule_in_list() {
  local target="$1"
  local list_text="$2"
  awk -v target="$target" '
    /^[0-9]+ : / {
      p = $0
      sub(/^[0-9]+ : /, "", p)
      sub(/ *$/, "", p)
      matched = (p == target)
      next
    }
    matched {
      rule = $0
      sub(/^[ \t]+/, "", rule)
      sub(/[ \t]+$/, "", rule)
      print rule
      exit
    }
  ' <<< "$list_text"
}

non_loopback_tcp_listeners() {
  "$NETSTAT_BIN" -anv -p tcp 2>/dev/null | awk '$6 == "LISTEN" && $4 !~ /^(127\.0\.0\.1|::1)\./' || true
}

airplay_tcp_listeners() {
  "$NETSTAT_BIN" -anv -p tcp 2>/dev/null | awk '
    $6 == "LISTEN" &&
    $4 ~ /\.(5000|7000)$/ &&
    $4 !~ /^(127\.0\.0\.1|::1)\./ &&
    $0 ~ /(AirPlay|ControlCe)/
  ' || true
}

port_is_listening_non_loopback() {
  local port="$1"
  local listeners="$2"
  awk -v port="$port" '$4 ~ ("\\." port "$") { found = 1 } END { exit !found }' <<< "$listeners"
}

# Discover activated_enabled network/VPN system extensions from db.plist so disabling
# downloaded-signed auto-allow does not silently break Tailscale, VPN, or EDR extensions.
# Sets SYS_EXT_DB_OK=1 when db.plist was parsed successfully.
SYS_EXT_DB_OK=0
discover_live_vpn_extensions() {
  local existing_apps="$1"
  if [[ ! -r "$SYS_EXT_DB" ]]; then
    return 0
  fi

  local py=""
  py="$(resolve_python3 || true)"
  if [[ -n "$py" ]]; then
    "$py" - "$SYS_EXT_DB" "$existing_apps" <<'PY'
import os
import plistlib
import sys

db_path = sys.argv[1]
existing_lines = [line.strip() for line in sys.argv[2].splitlines() if line.strip()]

known_vpn_ids = {
    "io.tailscale.ipn.macsys.network-extension",
    "ch.protonvpn.mac.WireGuard-Extension",
    "ch.protonvpn.mac.Transparent-Proxy",
    "net.mullvad.daemon.network-extension",
    "com.wireguard.macos.network-extension",
    "com.cloudflare.1dot1dot1dot1.macos.network-extension",
}

root = os.path.dirname(db_path)
root_prefix = root.rstrip("/") + "/"
existing_ext_ids = set()
for p in existing_lines:
    if p.startswith(root_prefix) and p.endswith(".systemextension"):
        base = os.path.basename(p)
        existing_ext_ids.add(base[: -len(".systemextension")])

wanted = known_vpn_ids | existing_ext_ids

with open(db_path, "rb") as f:
    db = plistlib.load(f)

paths = []
for entry in db.get("extensions", []):
    ident = entry.get("identifier")
    uid = entry.get("uniqueID")
    cats = entry.get("categories") or []
    is_net_ext = "com.apple.system_extension.network_extension" in cats
    if entry.get("state") == "activated_enabled" and uid and (is_net_ext or ident in wanted):
        path = os.path.join(root, uid, f"{ident}.systemextension")
        if os.path.exists(path):
            paths.append(path)

for p in sorted(set(paths)):
    print(p)
PY
    return 0
  fi

  # Zero-CLT macOS fallback: plutil + osascript (JXA).
  if [[ -x /usr/bin/plutil && -x /usr/bin/osascript ]]; then
    local json_data
    json_data="$(/usr/bin/plutil -convert json -o - "$SYS_EXT_DB" 2>/dev/null || true)"
    if [[ -z "$json_data" ]]; then
      return 1
    fi
    SYS_EXT_JSON="$json_data" SYS_EXT_ROOT_ARG="$SYS_EXT_ROOT" EXISTING_APPS_ARG="$existing_apps" \
      /usr/bin/osascript -l JavaScript -e '
        ObjC.import("Foundation");
        var fm = $.NSFileManager.defaultManager;
        var env = $.NSProcessInfo.processInfo.environment;
        var db = JSON.parse(ObjC.unwrap(env.objectForKey("SYS_EXT_JSON")));
        var root = ObjC.unwrap(env.objectForKey("SYS_EXT_ROOT_ARG")).replace(/\/+$/, "");
        var existing = ObjC.unwrap(env.objectForKey("EXISTING_APPS_ARG")).split(/\r?\n/);
        var wanted = {
          "io.tailscale.ipn.macsys.network-extension": true,
          "ch.protonvpn.mac.WireGuard-Extension": true,
          "ch.protonvpn.mac.Transparent-Proxy": true,
          "net.mullvad.daemon.network-extension": true,
          "com.wireguard.macos.network-extension": true,
          "com.cloudflare.1dot1dot1dot1.macos.network-extension": true
        };
        var prefix = root + "/";
        for (var i = 0; i < existing.length; i++) {
          var line = existing[i].trim();
          if (line.indexOf(prefix) === 0 && line.slice(-16) === ".systemextension") {
            var base = line.split("/").pop();
            wanted[base.slice(0, -16)] = true;
          }
        }
        var out = {};
        var exts = db.extensions || [];
        for (var j = 0; j < exts.length; j++) {
          var e = exts[j];
          var cats = e.categories || [];
          var isNet = cats.indexOf("com.apple.system_extension.network_extension") !== -1;
          if (e.state === "activated_enabled" && e.uniqueID && e.identifier && (isNet || wanted[e.identifier])) {
            var p = root + "/" + e.uniqueID + "/" + e.identifier + ".systemextension";
            if (fm.fileExistsAtPath(p)) {
              out[p] = true;
            }
          }
        }
        Object.keys(out).sort().join("\n");
      '
    return 0
  fi

  return 1
}

# Classify an existing --listapps path into one of:
#   stale_ext | live_ext | block | remove | keep | review
classify_app() {
  local app="$1"
  local live_exts_text="$2"
  local listeners="$3"
  local rel_app="$app"
  if [[ -n "$APP_ROOT" && "$app" == "$APP_ROOT"/* ]]; then
    rel_app="${app#"$APP_ROOT"}"
  fi
  local base
  base="$(basename "$rel_app")"

  # SystemExtensions: keep active ones, remove superseded UUIDs when db.plist was readable.
  if [[ "$app" == "$SYS_EXT_ROOT"/*.systemextension ]]; then
    if [[ "$SYS_EXT_DB_OK" -ne 1 ]]; then
      if [[ -e "$app" ]]; then
        echo "review"
      else
        echo "remove"
      fi
      return 0
    fi
    if [[ -n "$live_exts_text" ]] && in_list "$app" "$live_exts_text"; then
      echo "live_ext"
    else
      echo "stale_ext"
    fi
    return 0
  fi

  # Missing / deleted binaries or temp build artifacts (e.g. go test, Chrome sign clones).
  if [[ ! -e "$app" ]]; then
    echo "remove"
    return 0
  fi

  case "$rel_app" in
    /private/var/folders/*|/var/folders/*|/tmp/*|/private/tmp/*)
      echo "remove"
      return 0
      ;;
  esac

  # High-risk dev runtimes: allowing Python/Node/Bun/Ruby means ANY script binding
  # 0.0.0.0 is exposed to coffee-shop/airport Wi-Fi and compromised LAN hosts.
  # Blocking in ALF leaves 127.0.0.1 / ::1 loopback dev servers unaffected.
  case "$base" in
    python|python3|python3.*|Python|Python.app|pypy3|node|bun|deno|ruby|perl|php|java|go|cargo|uvicorn|gunicorn|beam.smp)
      echo "block"
      return 0
      ;;
  esac

  # AirPlay Receiver (ports 5000/7000) unless --keep-airplay.
  case "$base" in
    "AirPlay Receiver"|"AirPlay Receiver.app"|AirPlayXPCHelper)
      if [[ "$KEEP_AIRPLAY" -eq 1 ]]; then
        echo "keep"
      else
        echo "block"
      fi
      return 0
      ;;
  esac

  # Sharing daemons: block when not actively listening (never silently lock out active SSH/SMB).
  case "$base" in
    sshd-keygen-wrapper|sshd)
      if port_is_listening_non_loopback 22 "$listeners"; then
        echo "review"
      else
        echo "block"
      fi
      return 0
      ;;
    smbd)
      if port_is_listening_non_loopback 445 "$listeners"; then
        echo "review"
      else
        echo "block"
      fi
      return 0
      ;;
    cupsd)
      # Local printing uses localhost:631 and /private/var/run/cupsd; blocking in ALF
      # only blocks inbound LAN Printer Sharing.
      echo "block"
      return 0
      ;;
  esac

  # Apple Continuity, AirDrop, and core system / VPN daemons needed when blockall is off.
  case "$base" in
    sharingd|rapportd|identityservicesd|ContinuityCaptureAgent|UniversalControl|replicatord|remoted|timed|"Cloudflare WARP"|CloudflareWARP)
      echo "keep"
      return 0
      ;;
  esac

  # Browsers, headless test browsers, terminals, SSH clients, media/chat clients, and
  # UI helper apps that have no reason to accept inbound LAN connections.
  case "$rel_app" in
    *ms-playwright*|*puppeteer*|*chrome-headless-shell*|*Chromium*|*WebKit.Networking*|*openAndSavePanelService*)
      echo "remove"
      return 0
      ;;
    /Applications/Google\ Chrome*.app*|/Applications/Firefox*.app*|/Applications/Arc.app*|/Applications/Zen.app*|/Applications/Brave*.app*|/Applications/DuckDuckGo.app*|/Applications/Safari*.app*)
      echo "remove"
      return 0
      ;;
    /Applications/Spotify.app*|/Applications/Termius.app*|/System/Applications/Utilities/Terminal.app*|/Applications/iTerm*.app*|/Applications/Warp.app*|/Applications/Ghostty.app*)
      echo "remove"
      return 0
      ;;
    /System/Library/CoreServices/Finder.app*|/System/Library/CoreServices/ControlCenter.app*)
      echo "remove"
      return 0
      ;;
  esac

  echo "review"
}

airplay_pref_read() {
  local major
  major="$(macos_major_version)"
  if [[ "$major" -ge 26 ]]; then
    "$DEFAULTS_BIN" read com.apple.airplay AirPlayReceiverEnabled 2>/dev/null || true
  else
    "$DEFAULTS_BIN" -currentHost read com.apple.controlcenter AirplayRecieverEnabled 2>/dev/null || true
  fi
}

airplay_pref_disable() {
  local major
  major="$(macos_major_version)"
  if [[ "$major" -ge 26 ]]; then
    run_user "$DEFAULTS_BIN" write com.apple.airplay AirPlayReceiverEnabled -bool false
    run_user "$NOTIFYUTIL_BIN" -p com.apple.airplay.receiver.prefs 2>/dev/null || true
    run_user "$NOTIFYUTIL_BIN" -p com.apple.airplay.prefsChanged 2>/dev/null || true
  else
    run_user "$DEFAULTS_BIN" -currentHost write com.apple.controlcenter AirplayRecieverEnabled -bool false
    run_user "$KILLALL_BIN" ControlCenter 2>/dev/null || true
  fi
}

if [[ "$MODE" == "apply" && "$DRY_RUN" -eq 0 ]]; then
  echo "==> Authenticating sudo..."
  "$SUDO_BIN" -v
fi

raw_list="$(read_listapps_raw)"
current_apps="$(extract_app_paths "$raw_list")"
listeners="$(non_loopback_tcp_listeners)"
live_exts_text=""
if [[ -r "$SYS_EXT_DB" ]] && live_exts_text="$(discover_live_vpn_extensions "$current_apps")"; then
  SYS_EXT_DB_OK=1
else
  SYS_EXT_DB_OK=0
  live_exts_text=""
  echo "Warning: could not read $SYS_EXT_DB; existing on-disk system extensions will be left untouched." >&2
fi

LIVE_EXTS=()
if [[ -n "$live_exts_text" ]]; then
  while IFS= read -r ext; do
    [[ -n "$ext" ]] && LIVE_EXTS+=("$ext")
  done <<< "$live_exts_text"
fi

STALE_EXTS=()
BLOCK_APPS=()
REMOVE_APPS=()
KEEP_APPS=()
REVIEW_APPS=()

if [[ -n "$current_apps" ]]; then
  while IFS= read -r app; do
    [[ -z "$app" ]] && continue
    kind="$(classify_app "$app" "$live_exts_text" "$listeners")"
    case "$kind" in
      stale_ext) STALE_EXTS+=("$app") ;;
      live_ext)  KEEP_APPS+=("$app") ;;
      block)     BLOCK_APPS+=("$app") ;;
      remove)    REMOVE_APPS+=("$app") ;;
      keep)      KEEP_APPS+=("$app") ;;
      review)    REVIEW_APPS+=("$app") ;;
    esac
  done <<< "$current_apps"
fi

if [[ "$MODE" == "audit" ]]; then
  echo "==> Current macOS Application Firewall posture"
  "$FW_BIN" --getglobalstate --getblockall --getstealthmode --getallowsigned

  echo ""
  echo "==> High-risk runtimes & sharing daemons (apply will BLOCK inbound; localhost unaffected)"
  if [[ "${#BLOCK_APPS[@]}" -gt 0 ]]; then
    for app in "${BLOCK_APPS[@]}"; do
      rule="$(app_rule_in_list "$app" "$raw_list")"
      printf '  - %s  %s\n' "$app" "$rule"
    done
  else
    echo "  (none)"
  fi

  echo ""
  echo "==> Stale or unnecessary allowlist entries (apply will REMOVE)"
  if [[ "${#STALE_EXTS[@]}" -gt 0 || "${#REMOVE_APPS[@]}" -gt 0 ]]; then
    if [[ "${#STALE_EXTS[@]}" -gt 0 ]]; then
      for app in "${STALE_EXTS[@]}"; do
        printf '  - [stale extension] %s\n' "$app"
      done
    fi
    if [[ "${#REMOVE_APPS[@]}" -gt 0 ]]; then
      for app in "${REMOVE_APPS[@]}"; do
        printf '  - %s\n' "$app"
      done
    fi
  else
    echo "  (none)"
  fi

  echo ""
  echo "==> Active VPN/network system extensions (apply will explicitly ALLOW)"
  if [[ "${#LIVE_EXTS[@]}" -gt 0 ]]; then
    for ext in "${LIVE_EXTS[@]}"; do
      printf '  - %s\n' "$ext"
    done
  else
    echo "  (none detected)"
  fi

  echo ""
  echo "==> Other allowlisted apps left untouched (review manually)"
  if [[ "${#REVIEW_APPS[@]}" -gt 0 ]]; then
    for app in "${REVIEW_APPS[@]}"; do
      rule="$(app_rule_in_list "$app" "$raw_list")"
      printf '  - %s  %s\n' "$app" "$rule"
    done
  else
    echo "  (none)"
  fi

  echo ""
  echo "==> Active non-loopback TCP listeners"
  if [[ -n "$listeners" ]]; then
    printf '%s\n' "$listeners"
  else
    echo "  (none)"
  fi

  echo ""
  airplay_val="$(airplay_pref_read)"
  echo "==> AirPlay Receiver preference: ${airplay_val:-default (enabled)}"
  echo ""
  echo "Run '$0 apply --dry-run' to preview changes, or '$0 apply' to harden."
  exit 0
fi

# === APPLY MODE ===

# Step 1: Remove stale SystemExtensions and unnecessary entries BEFORE adding LIVE_EXTS
# and BEFORE disabling allowsignedapp, so bundle-ID deduplication in socketfilterfw
# does not keep stale UUID paths.
echo "==> Removing stale system extensions and unnecessary allowlist entries..."
if [[ "${#STALE_EXTS[@]}" -gt 0 ]]; then
  for stale in "${STALE_EXTS[@]}"; do
    run_sudo "$FW_BIN" --remove "$stale"
  done
fi

if [[ "${#REMOVE_APPS[@]}" -gt 0 ]]; then
  for app in "${REMOVE_APPS[@]}"; do
    run_sudo "$FW_BIN" --remove "$app"
  done
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  raw_list="$(read_listapps_raw)"
  current_apps="$(extract_app_paths "$raw_list")"
fi

# Step 2: Explicitly allow active VPN/network system extensions before disabling allowsignedapp.
if [[ "${#LIVE_EXTS[@]}" -gt 0 ]]; then
  echo "==> Explicitly allowing active VPN/network system extensions..."
  for ext in "${LIVE_EXTS[@]}"; do
    if ! in_list "$ext" "$current_apps"; then
      run_sudo "$FW_BIN" --add "$ext"
    fi
    run_sudo "$FW_BIN" --unblockapp "$ext"
  done
fi

# Step 3: Enforce global firewall posture.
echo "==> Applying macOS Application Firewall settings..."
run_sudo "$FW_BIN" --setglobalstate on
if [[ "$BLOCK_ALL" -eq 1 ]]; then
  run_sudo "$FW_BIN" --setblockall on
else
  run_sudo "$FW_BIN" --setblockall off
fi
run_sudo "$FW_BIN" --setstealthmode on
run_sudo "$FW_BIN" --setallowsigned off
run_sudo "$FW_BIN" --setallowsignedapp off

# Step 4: Explicitly block high-risk runtimes, AirPlay Receiver, and LAN-sharing daemons.
if [[ "${#BLOCK_APPS[@]}" -gt 0 ]]; then
  echo "==> Blocking high-risk runtimes and LAN-sharing daemons (localhost unaffected)..."
  if [[ "$DRY_RUN" -eq 0 ]]; then
    raw_list="$(read_listapps_raw)"
    current_apps="$(extract_app_paths "$raw_list")"
  fi
  for app in "${BLOCK_APPS[@]}"; do
    if [[ -e "$app" ]]; then
      if [[ "$DRY_RUN" -eq 0 ]] && ! in_list "$app" "$current_apps"; then
        run_sudo "$FW_BIN" --add "$app"
      fi
      run_sudo "$FW_BIN" --blockapp "$app"
    elif [[ "$DRY_RUN" -eq 1 ]] || in_list "$app" "$current_apps"; then
      run_sudo "$FW_BIN" --remove "$app"
    fi
  done
fi

# Step 5: Disable AirPlay Receiver unless --keep-airplay was passed.
if [[ "$KEEP_AIRPLAY" -eq 0 ]]; then
  echo "==> Disabling AirPlay Receiver (closes ports 5000/7000)..."
  airplay_pref_disable
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "==> Dry run complete (no changes made)."
  exit 0
fi

# Step 6: Verify final state (supports both macOS 13–14 and macOS 15–27+ socketfilterfw wording).
echo "==> Verifying final state..."
state_out="$("$SUDO_BIN" "$FW_BIN" --getglobalstate --getblockall --getstealthmode --getallowsigned)"
printf '%s\n' "$state_out"

fail=0
grep -Eqi "Firewall is enabled\." <<< "$state_out" || { echo "FAIL: firewall not enabled" >&2; fail=1; }
if [[ "$BLOCK_ALL" -eq 1 ]]; then
  if ! grep -Eqi "(Block all ENABLED|block all non-essential|set to block all)" <<< "$state_out" || grep -Eqi "block all (state set to )?disabled" <<< "$state_out"; then
    echo "FAIL: block all not enabled" >&2
    fail=1
  fi
else
  grep -Eqi "block all (state set to )?disabled" <<< "$state_out" || { echo "FAIL: block all not disabled" >&2; fail=1; }
fi
grep -Eqi "(Firewall stealth mode is on|Stealth mode enabled)" <<< "$state_out" || { echo "FAIL: stealth mode not on" >&2; fail=1; }
grep -Eqi "Automatically allow (built-in signed|signed built-in) software DISABLED" <<< "$state_out" || { echo "FAIL: built-in signed auto-allow not disabled" >&2; fail=1; }
grep -Eqi "Automatically allow downloaded signed software DISABLED" <<< "$state_out" || { echo "FAIL: downloaded signed auto-allow not disabled" >&2; fail=1; }

final_list="$("$SUDO_BIN" "$FW_BIN" --listapps)"
final_paths="$(extract_app_paths "$final_list")"

if [[ "${#LIVE_EXTS[@]}" -gt 0 ]]; then
  for ext in "${LIVE_EXTS[@]}"; do
    rule="$(app_rule_in_list "$ext" "$final_list")"
    if [[ "$rule" != *"Allow incoming connections"* ]]; then
      echo "FAIL: expected Allow incoming connections for active extension $ext (got: ${rule:-not listed})" >&2
      fail=1
    fi
  done
fi

if [[ "${#STALE_EXTS[@]}" -gt 0 ]]; then
  for stale in "${STALE_EXTS[@]}"; do
    if in_list "$stale" "$final_paths"; then
      echo "FAIL: stale extension still present in allowlist: $stale" >&2
      fail=1
    fi
  done
fi

if [[ "${#BLOCK_APPS[@]}" -gt 0 ]]; then
  for app in "${BLOCK_APPS[@]}"; do
    if [[ -e "$app" ]]; then
      rule="$(app_rule_in_list "$app" "$final_list")"
      status_line="$("$SUDO_BIN" "$FW_BIN" --getappblocked "$app" 2>&1 || true)"
      if [[ "$rule" != *"Block incoming connections"* ]] || ! grep -Fqi "is blocked" <<< "$status_line"; then
        echo "FAIL: expected blocked for $app (list: ${rule:-not listed}; status: $status_line)" >&2
        fail=1
      fi
    fi
  done
fi

if [[ "${#REMOVE_APPS[@]}" -gt 0 ]]; then
  for app in "${REMOVE_APPS[@]}"; do
    if in_list "$app" "$final_paths"; then
      echo "FAIL: expected removed from allowlist: $app" >&2
      fail=1
    fi
  done
fi

if [[ "$KEEP_AIRPLAY" -eq 0 ]]; then
  airplay_enabled="$(airplay_pref_read)"
  if [[ "$airplay_enabled" != "0" ]]; then
    echo "FAIL: AirPlay Receiver preference expected 0 (got: ${airplay_enabled:-unset})" >&2
    fail=1
  fi
  airplay_listeners=""
  attempt=0
  while [[ "$attempt" -lt "$AIRPLAY_WAIT_ATTEMPTS" ]]; do
    airplay_listeners="$(airplay_tcp_listeners)"
    if [[ -z "$airplay_listeners" ]]; then
      break
    fi
    attempt=$((attempt + 1))
    if [[ "$attempt" -lt "$AIRPLAY_WAIT_ATTEMPTS" ]]; then
      sleep 0.5
    fi
  done
  if [[ -n "$airplay_listeners" ]]; then
    echo "FAIL: AirPlay Receiver ports 5000/7000 still listening:" >&2
    printf '%s\n' "$airplay_listeners" >&2
    fail=1
  fi
fi

if [[ "${#REVIEW_APPS[@]}" -gt 0 ]]; then
  echo "==> Left untouched for manual review:"
  for app in "${REVIEW_APPS[@]}"; do
    printf '  - %s\n' "$app"
  done
fi

echo "==> Non-loopback TCP listeners:"
final_listeners="$(non_loopback_tcp_listeners)"
if [[ -n "$final_listeners" ]]; then
  printf '%s\n' "$final_listeners"
else
  echo "(none)"
fi

if [[ "$fail" -ne 0 ]]; then
  echo "Verification failed." >&2
  exit 1
fi

echo "==> Done: macOS firewall hardened and verified."
