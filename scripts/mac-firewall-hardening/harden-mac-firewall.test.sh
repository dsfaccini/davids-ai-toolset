#!/usr/bin/env bash
# Tests for scripts/mac-firewall-hardening/harden-mac-firewall.sh.
# Runs on both macOS and Linux (CI) using mock socketfilterfw, db.plist, defaults, and netstat.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$DIR/harden-mac-firewall.sh"
README="$DIR/README.md"
fails=0

check() {
  local label="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    echo "ok   $label"
  else
    echo "FAIL $label"
    fails=$((fails + 1))
  fi
}

check "script parses under bash" bash -n "$SCRIPT"
check "script is executable" test -x "$SCRIPT"
check "script shebang uses /bin/bash" bash -c "head -n 1 '$SCRIPT' | grep -qx '#!/bin/bash'"
check "README exists and cites original tweet" grep -Fq "https://x.com/mlosap/status/2139076080744976806" "$README"
check "script cites original tweet" grep -Fq "https://x.com/mlosap/status/2139076080744976806" "$SCRIPT"
check "no hardcoded user home paths" bash -c "! grep -rnE '/(Users|home)/[a-z]' '$DIR'"
check "--help exits 0" "$SCRIPT" --help

# Build an isolated mock macOS environment (works identically on Linux CI and macOS).
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

MOCK_BIN="$T/bin"
STATE_DIR="$T/state"
ROOT="$T/fs"
EXT_DIR="$ROOT/Library/SystemExtensions"
mkdir -p "$MOCK_BIN" "$STATE_DIR" "$EXT_DIR" \
  "$ROOT/usr/bin" "$ROOT/usr/libexec" "$ROOT/usr/sbin" \
  "$ROOT/opt/homebrew/Cellar/python@3.14/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS" \
  "$ROOT/Applications/Firefox.app/Contents/MacOS" \
  "$ROOT/Applications/CustomTool.app" \
  "$ROOT/System/Library/CoreServices/AirPlay Receiver.app/Contents/MacOS" \
  "$ROOT/private/var/folders/aa/bb/T/go-build1"

# Fake binaries placed under $ROOT mirroring real macOS paths.
PY_BIN="$ROOT/usr/bin/python3.13"
BREW_PY_BIN="$ROOT/opt/homebrew/Cellar/python@3.14/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"
BUN_BIN="$ROOT/usr/bin/bun"
AIRPLAY_BIN="$ROOT/System/Library/CoreServices/AirPlay Receiver.app/Contents/MacOS/AirPlay Receiver"
SSHD_BIN="$ROOT/usr/libexec/sshd-keygen-wrapper"
CUPSD_BIN="$ROOT/usr/sbin/cupsd"
SHARINGD_BIN="$ROOT/usr/libexec/sharingd"
FIREFOX_BIN="$ROOT/Applications/Firefox.app/Contents/MacOS/firefox"
TEMP_TEST_BIN="$ROOT/private/var/folders/aa/bb/T/go-build1/e2e.test"
CUSTOM_APP="$ROOT/Applications/CustomTool.app"
MISSING_TEST="$ROOT/usr/bin/deleted-e2e.test"
touch "$PY_BIN" "$BREW_PY_BIN" "$BUN_BIN" "$AIRPLAY_BIN" "$SSHD_BIN" "$CUPSD_BIN" "$SHARINGD_BIN" "$FIREFOX_BIN" "$TEMP_TEST_BIN"

STALE_TS_UUID="11111111-1111-1111-1111-111111111111"
LIVE_TS_UUID="22222222-2222-2222-2222-222222222222"
TERM_TS_UUID="00000000-0000-0000-0000-000000000000"
CORP_VPN_UUID="33333333-3333-3333-3333-333333333333"
STALE_TS_EXT="$EXT_DIR/$STALE_TS_UUID/io.tailscale.ipn.macsys.network-extension.systemextension"
LIVE_TS_EXT="$EXT_DIR/$LIVE_TS_UUID/io.tailscale.ipn.macsys.network-extension.systemextension"
TERM_TS_EXT="$EXT_DIR/$TERM_TS_UUID/io.tailscale.ipn.macsys.network-extension.systemextension"
CORP_VPN_EXT="$EXT_DIR/$CORP_VPN_UUID/com.example.corp-vpn.network-extension.systemextension"
mkdir -p "$LIVE_TS_EXT" "$TERM_TS_EXT" "$CORP_VPN_EXT"

# Write mock SystemExtensions db.plist (including terminated old UUID and a non-hardcoded corporate VPN network extension).
python3 - "$EXT_DIR/db.plist" "$LIVE_TS_UUID" "$TERM_TS_UUID" "$CORP_VPN_UUID" <<'PY'
import plistlib, sys
db_path, live_uid, term_uid, corp_uid = sys.argv[1:5]
data = {
    "extensions": [
        {
            "identifier": "io.tailscale.ipn.macsys.network-extension",
            "uniqueID": term_uid,
            "state": "terminated_waiting_to_uninstall_on_reboot",
            "categories": ["com.apple.system_extension.network_extension"],
        },
        {
            "identifier": "io.tailscale.ipn.macsys.network-extension",
            "uniqueID": live_uid,
            "state": "activated_enabled",
            "categories": ["com.apple.system_extension.network_extension"],
        },
        {
            "identifier": "com.example.corp-vpn.network-extension",
            "uniqueID": corp_uid,
            "state": "activated_enabled",
            "categories": ["com.apple.system_extension.network_extension"],
        },
    ]
}
with open(db_path, "wb") as f:
    plistlib.dump(data, f)
PY

# Mock sudo: execute command directly (no-op for -v).
cat > "$MOCK_BIN/sudo" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-v" ]]; then
  exit 0
fi
exec "$@"
EOF
chmod +x "$MOCK_BIN/sudo"

# Mock notifyutil & killall.
cat > "$MOCK_BIN/notifyutil" <<'EOF'
#!/usr/bin/env bash
echo "$@" >> "$STATE_DIR/notify.log"
EOF
chmod +x "$MOCK_BIN/notifyutil"

cat > "$MOCK_BIN/killall" <<'EOF'
#!/usr/bin/env bash
echo "$@" >> "$STATE_DIR/killall.log"
EOF
chmod +x "$MOCK_BIN/killall"

# Mock defaults (stores key/value in $STATE_DIR/defaults.txt).
cat > "$MOCK_BIN/defaults" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
host_prefix=""
if [[ "${1:-}" == "-currentHost" ]]; then
  host_prefix="currentHost:"
  shift
fi
cmd="$1"; domain="$2"; key="$3"
file="$STATE_DIR/defaults.txt"
touch "$file"
full="${host_prefix}${domain}:${key}"
case "$cmd" in
  read)
    val="$(awk -F= -v k="$full" '$1 == k { print $2 }' "$file" | tail -n 1)"
    if [[ -z "$val" ]]; then
      exit 1
    fi
    printf '%s\n' "$val"
    ;;
  write)
    raw="${5:-${4:-}}"
    if [[ "$raw" == "false" || "$raw" == "0" ]]; then
      val="0"
    else
      val="1"
    fi
    grep -Fv "${full}=" "$file" > "$file.tmp" || true
    printf '%s=%s\n' "$full" "$val" >> "$file.tmp"
    mv "$file.tmp" "$file"
    ;;
esac
EOF
chmod +x "$MOCK_BIN/defaults"

# Mock netstat.
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/usr/bin/env bash
cat "$STATE_DIR/netstat.txt"
EOF
chmod +x "$MOCK_BIN/netstat"

# Mock socketfilterfw supporting both macOS 15–27 and macOS 13–14 (FW_FORMAT=legacy) output strings,
# macOS 27's bundle-ID dedup on --add, and --getappblocked returning "permitted" for unlisted paths.
cat > "$MOCK_BIN/socketfilterfw" <<'EOF'
#!/usr/bin/env python3
import json, os, sys

state_file = os.path.join(os.environ["STATE_DIR"], "fw.json")
ops_log = os.path.join(os.environ["STATE_DIR"], "fw_ops.log")
legacy = os.environ.get("FW_FORMAT", "modern") == "legacy"

with open(state_file) as f:
    st = json.load(f)

def save():
    with open(state_file, "w") as f:
        json.dump(st, f, indent=2)

def log_op(*parts):
    with open(ops_log, "a") as f:
        f.write(" ".join(parts) + "\n")

def bundle_id_of(path):
    if path.endswith(".systemextension"):
        return os.path.basename(path)[:-len(".systemextension")]
    return None

args = sys.argv[1:]
i = 0
while i < len(args):
    a = args[i]
    if a == "--getglobalstate":
        print(f"Firewall is {'enabled' if st['global'] else 'disabled'}. (State = {1 if st['global'] else 0})")
    elif a == "--getblockall":
        if legacy:
            print("Block all ENABLED!" if st["blockall"] else "Block all DISABLED!")
        else:
            if st["blockall"]:
                print("Firewall is set to block all non-essential incoming connections ")
            else:
                print("Firewall has block all state set to disabled.")
    elif a == "--getstealthmode":
        if legacy:
            print("Stealth mode enabled." if st["stealth"] else "Stealth mode disabled.")
        else:
            print(f"Firewall stealth mode is {'on' if st['stealth'] else 'off'}")
    elif a == "--getallowsigned":
        if legacy:
            print(f"Automatically allow signed built-in software {'ENABLED' if st['signed'] else 'DISABLED'}")
            print(f"Automatically allow downloaded signed software {'ENABLED' if st['signedapp'] else 'DISABLED'}")
        else:
            print(f"Automatically allow built-in signed software {'ENABLED' if st['signed'] else 'DISABLED'}.")
            print(f"Automatically allow downloaded signed software {'ENABLED' if st['signedapp'] else 'DISABLED'}.")
    elif a == "--listapps":
        print(f"Total number of apps = {len(st['apps'])} ")
        for idx, entry in enumerate(st["apps"], 1):
            print(f"{idx} : {entry['path']} ")
            action = "Allow incoming connections" if entry["allow"] else "Block incoming connections"
            print(f"             ({action})")
    elif a == "--getappblocked":
        i += 1
        path = args[i]
        found = next((e for e in st["apps"] if e["path"] == path), None)
        if found is not None and not found["allow"]:
            print(f"Incoming connection to {path} is blocked.")
        else:
            print(f"Incoming connection to {path} is permitted.")
    elif a == "--setglobalstate":
        i += 1; st["global"] = (args[i] == "on"); log_op(a, args[i]); save()
    elif a == "--setblockall":
        i += 1; st["blockall"] = (args[i] == "on"); log_op(a, args[i]); save()
    elif a == "--setstealthmode":
        i += 1; st["stealth"] = (args[i] == "on"); log_op(a, args[i]); save()
    elif a == "--setallowsigned":
        i += 1; st["signed"] = (args[i] == "on"); log_op(a, args[i]); save()
    elif a == "--setallowsignedapp":
        i += 1; st["signedapp"] = (args[i] == "on"); log_op(a, args[i]); save()
    elif a == "--add":
        i += 1; path = args[i]; log_op(a, path)
        bid = bundle_id_of(path)
        existing = next((e for e in st["apps"] if e["path"] == path or (bid and bundle_id_of(e["path"]) == bid)), None)
        if existing is not None:
            existing["allow"] = True
        else:
            st["apps"].append({"path": path, "allow": True})
        save()
    elif a == "--blockapp":
        i += 1; path = args[i]; log_op(a, path)
        for e in st["apps"]:
            if e["path"] == path:
                e["allow"] = False
        save()
    elif a == "--unblockapp":
        i += 1; path = args[i]; log_op(a, path)
        for e in st["apps"]:
            if e["path"] == path:
                e["allow"] = True
        save()
    elif a == "--remove":
        i += 1; path = args[i]; log_op(a, path)
        st["apps"] = [e for e in st["apps"] if e["path"] != path]
        save()
    else:
        print(f"Unknown mock arg: {a}", file=sys.stderr)
        sys.exit(2)
    i += 1
EOF
chmod +x "$MOCK_BIN/socketfilterfw"

reset_state() {
  cat > "$STATE_DIR/fw.json" <<EOF
{
  "global": true,
  "blockall": false,
  "stealth": false,
  "signed": true,
  "signedapp": true,
  "apps": [
    {"path": "$PY_BIN", "allow": true},
    {"path": "$BREW_PY_BIN", "allow": true},
    {"path": "$BUN_BIN", "allow": true},
    {"path": "$AIRPLAY_BIN", "allow": true},
    {"path": "$SSHD_BIN", "allow": true},
    {"path": "$CUPSD_BIN", "allow": true},
    {"path": "$SHARINGD_BIN", "allow": true},
    {"path": "$FIREFOX_BIN", "allow": true},
    {"path": "$TEMP_TEST_BIN", "allow": true},
    {"path": "$CUSTOM_APP", "allow": true},
    {"path": "$MISSING_TEST", "allow": true},
    {"path": "$STALE_TS_EXT", "allow": true}
  ]
}
EOF
  rm -f "$STATE_DIR/fw_ops.log" "$STATE_DIR/defaults.txt" "$STATE_DIR/notify.log" "$STATE_DIR/killall.log"
  cat > "$STATE_DIR/netstat.txt" <<'EOF'
tcp4       0      0  127.0.0.1.5000         *.*                    LISTEN                 0            0  131072  131072  python3:100
tcp6       0      0  ::1.7000               *.*                    LISTEN                 0            0  131072  131072  node:101
tcp4       0      0  *.5000                 *.*                    LISTEN                 0            0  131072  131072  registry:103
tcp4       0      0  *.51663                *.*                    LISTEN                 0            0  131072  131072  rapportd:102
EOF
}

run_script() {
  STATE_DIR="$STATE_DIR" \
  APP_ROOT="$ROOT" \
  FW_BIN="$MOCK_BIN/socketfilterfw" \
  SYS_EXT_DB="${SYS_EXT_DB_OVERRIDE:-$EXT_DIR/db.plist}" \
  DEFAULTS_BIN="$MOCK_BIN/defaults" \
  NOTIFYUTIL_BIN="$MOCK_BIN/notifyutil" \
  KILLALL_BIN="$MOCK_BIN/killall" \
  NETSTAT_BIN="$MOCK_BIN/netstat" \
  SUDO_BIN="$MOCK_BIN/sudo" \
  MACOS_VERSION_OVERRIDE="${MACOS_VERSION_OVERRIDE:-27.3.1}" \
  FW_FORMAT="${FW_FORMAT:-modern}" \
  AIRPLAY_WAIT_ATTEMPTS=2 \
  SKIP_DARWIN_CHECK=1 \
  "$SCRIPT" "$@"
}

# 1. Audit mode is read-only and classifies correctly.
reset_state
audit_out="$(run_script audit)"
check "audit succeeds without mutating firewall" test ! -f "$STATE_DIR/fw_ops.log"
check "audit flags python3.13 and Homebrew Python for block" bash -c "grep -Fq '$PY_BIN' <<< \"\$1\" && grep -Fq '$BREW_PY_BIN' <<< \"\$1\"" _ "$audit_out"
check "audit flags stale extension for removal" grep -Fq "[stale extension] $STALE_TS_EXT" <<< "$audit_out"
check "audit detects active (not terminated) Tailscale & corp VPN extensions" bash -c "grep -Fq '$LIVE_TS_EXT' <<< \"\$1\" && grep -Fq '$CORP_VPN_EXT' <<< \"\$1\" && ! grep -Fq '$TERM_TS_EXT' <<< \"\$1\"" _ "$audit_out"
check "audit lists unknown custom app for manual review" grep -Fq "$CUSTOM_APP" <<< "$audit_out"

# 2. Dry-run makes zero mutations.
dry_out="$(run_script apply --dry-run)"
check "dry-run exits 0 and writes no ops" test ! -f "$STATE_DIR/fw_ops.log"
check "dry-run prints dry-run commands" grep -Fq "[dry-run]" <<< "$dry_out"

# 3. Apply (strict allowlist) hardens, migrates stale VPN extension, preserves corp VPN, and verifies cleanly.
apply_out="$(run_script apply)"
check "apply finishes cleanly" grep -Fq "Done: macOS firewall hardened and verified." <<< "$apply_out"
check "stale extension removed before live extension added" python3 - "$STATE_DIR/fw_ops.log" "$STALE_TS_EXT" "$LIVE_TS_EXT" <<'PY'
import sys
lines = [l.strip() for l in open(sys.argv[1])]
rm_idx = lines.index(f"--remove {sys.argv[2]}")
add_idx = lines.index(f"--add {sys.argv[3]}")
assert rm_idx < add_idx, f"expected remove ({rm_idx}) before add ({add_idx})"
PY
check "final state matches strict allowlist policy" python3 - "$STATE_DIR/fw.json" "$LIVE_TS_EXT" "$CORP_VPN_EXT" "$STALE_TS_EXT" "$PY_BIN" "$BREW_PY_BIN" "$CUSTOM_APP" "$MISSING_TEST" "$FIREFOX_BIN" "$TEMP_TEST_BIN" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
live, corp, stale, py_bin, brew_py, custom, missing, firefox, tmp_test = sys.argv[2:]
by_path = {e["path"]: e["allow"] for e in st["apps"]}
assert st["global"] is True and st["blockall"] is False and st["stealth"] is True
assert st["signed"] is False and st["signedapp"] is False
assert by_path.get(live) is True
assert by_path.get(corp) is True
assert stale not in by_path
assert by_path.get(py_bin) is False
assert by_path.get(brew_py) is False
assert by_path.get(custom) is True
assert missing not in by_path
assert firefox not in by_path
assert tmp_test not in by_path
PY
check "non-AirPlay listener on *:5000 did not false-positive AirPlay check" grep -Fq "registry:103" <<< "$apply_out"

# 4. Re-run is idempotent and does NOT call --add on already-blocked apps (no transient allow window).
rm -f "$STATE_DIR/fw_ops.log"
rerun_out="$(run_script apply)"
check "second apply run succeeds" grep -Fq "Done: macOS firewall hardened and verified." <<< "$rerun_out"
check "re-run does not --add already-blocked python" bash -c "! grep -Fq '--add $PY_BIN' '$STATE_DIR/fw_ops.log'"

# 5. Active SSH listener on port 22 prevents silently blocking sshd-keygen-wrapper.
reset_state
echo "tcp4       0      0  *.22                   *.*                    LISTEN                 0            0  131072  131072  sshd:200" >> "$STATE_DIR/netstat.txt"
run_script apply >/dev/null
check "active SSH on port 22 leaves sshd-keygen-wrapper allowed (not blocked)" python3 - "$STATE_DIR/fw.json" "$SSHD_BIN" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
by_path = {e["path"]: e["allow"] for e in st["apps"]}
assert by_path.get(sys.argv[2]) is True
PY

# 6. --block-all + --keep-airplay flags work as documented.
reset_state
ba_out="$(run_script apply --block-all --keep-airplay)"
check "--block-all + --keep-airplay succeeds" grep -Fq "Done: macOS firewall hardened and verified." <<< "$ba_out"
check "--block-all enables blockall and --keep-airplay leaves AirPlay allowed" python3 - "$STATE_DIR/fw.json" "$AIRPLAY_BIN" "$STATE_DIR/defaults.txt" <<'PY'
import json, os, sys
st = json.load(open(sys.argv[1]))
by_path = {e["path"]: e["allow"] for e in st["apps"]}
assert st["blockall"] is True
assert by_path.get(sys.argv[2]) is True
assert not os.path.exists(sys.argv[3])
PY

# 7. macOS 14 legacy socketfilterfw output strings + legacy AirPlay pref + ControlCenter reload.
reset_state
MACOS_VERSION_OVERRIDE=14.6 FW_FORMAT=legacy run_script apply >/dev/null
check "macOS 14 legacy strings pass and write controlcenter AirplayRecieverEnabled=0" grep -Fq "currentHost:com.apple.controlcenter:AirplayRecieverEnabled=0" "$STATE_DIR/defaults.txt"
check "macOS 14 reloads ControlCenter after disabling AirPlay Receiver" grep -Fq "ControlCenter" "$STATE_DIR/killall.log"

# 8. Unreadable db.plist preserves existing on-disk system extensions instead of deleting them.
reset_state
python3 - "$STATE_DIR/fw.json" "$LIVE_TS_EXT" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
st["apps"].append({"path": sys.argv[2], "allow": True})
json.dump(st, open(sys.argv[1], "w"))
PY
SYS_EXT_DB_OVERRIDE="$EXT_DIR/missing-db.plist" run_script apply >/dev/null 2>&1
check "unreadable db.plist keeps on-disk system extension intact" python3 - "$STATE_DIR/fw.json" "$LIVE_TS_EXT" <<'PY'
import json, sys
st = json.load(open(sys.argv[1]))
by_path = {e["path"]: e["allow"] for e in st["apps"]}
assert by_path.get(sys.argv[2]) is True
PY

if [[ "$fails" -eq 0 ]]; then
  echo "all checks pass"
else
  echo "$fails checks failed"
  exit 1
fi
