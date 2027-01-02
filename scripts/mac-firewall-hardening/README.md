# mac-firewall-hardening

Audits and hardens the macOS Application Firewall on a developer Mac in one command.

Based on [@mlosap's Day 4 host-based firewall thread](https://x.com/mlosap/status/2139076080744976806).

## Why this matters (what actually goes wrong without it)

Your laptop holds your SSH keys, cloud sessions, password manager, email, and work code — it is not a server, and nothing on a coffee shop, hotel, airport, or office network should be able to connect into it.

Even if you already turned on **System Settings → Network → Firewall**, macOS's default firewall configuration leaves three real exposures open:

1. **Every dev server you ever run can end up exposed on public Wi-Fi.**
   Many developer tools and frameworks bind to `0.0.0.0` (every network interface) instead of `127.0.0.1` (your Mac only). The first time you click **Allow** on macOS's *"Do you want python3 / node / bun to accept incoming network connections?"* prompt, macOS permanently allows **every script that will ever run under that runtime** to accept connections from any network you join — airport Wi-Fi included. A local admin panel, unauthenticated API, debug endpoint, or hot-reload server meant for `localhost` becomes reachable to everyone on the same Wi-Fi.
2. **One compromised device on your home or office network gets a free shot at your Mac (lateral movement).**
   A firewall isn't only about strangers at a coffee shop. Assume something on your Wi-Fi is already compromised — a smart TV, an unpatched laptop, a guest's phone. In the 2022 LastPass breach, attackers broke into a senior DevOps engineer's **home computer** through a vulnerable listening media-server app (reportedly Plex), dropped a keylogger, and walked out with production vault backups. Blocking inbound connections turns a compromised neighbor on the same network into a dead end instead of a launchpad.
3. **macOS silently auto-trusts signed apps and leaves listeners open.**
   Out of the box, macOS enables *"Automatically allow built-in software"* and *"Automatically allow downloaded signed software"*, leaves Stealth mode off (so your Mac answers network scans and pings), and leaves **AirPlay Receiver** listening on ports `5000` and `7000` across all interfaces.

## What this script does

Run `audit` first (read-only, no `sudo`) to see what your Mac currently allows, then `apply`:

- **Turns Firewall ON and Stealth mode ON** — your Mac stops answering pings and port probes on untrusted networks.
- **Disables both auto-allow toggles** (*built-in signed* and *downloaded signed* software) — apps no longer silently get inbound network access just because they are signed.
- **Explicitly blocks allowlisted dev runtimes inbound (`python`/`Python.app`, `node`, `bun`, `deno`, `ruby`, etc.)** — any runtime previously granted inbound access is flipped to Block so scripts binding `0.0.0.0` cannot be reached over Wi-Fi/LAN. For newly installed runtimes not yet in the list, macOS will prompt on first `0.0.0.0` bind — click **Deny**. **Localhost (`127.0.0.1` / `::1`) dev servers still work normally.**
- **Prunes stale and unnecessary allowlist entries** — removes deleted/temp test binaries, browsers, terminals, and obsolete system-extension UUIDs that accumulated over time.
- **Preserves active VPN/network system extensions** — discovers currently active (`activated_enabled`) macOS network extensions (`com.apple.system_extension.network_extension` — such as Tailscale, ProtonVPN, Mullvad, WireGuard, GlobalProtect, Cisco, Twingate, Cloudflare WARP) from `/Library/SystemExtensions/db.plist` and explicitly allowlists them before turning off signed auto-allow, so your VPN does not break.
- **Closes AirPlay Receiver (ports `5000` and `7000`)** — disables AirPlay Receiver by default (pass `--keep-airplay` if you cast screens *to* your Mac).
- **Verifies every setting** after applying and prints any remaining non-loopback TCP listeners and any unrecognized allowlisted apps for manual review.

### What stays working vs. what changes

| Feature | Default (`apply`) | Maximum lockdown (`apply --block-all`) |
| --- | --- | --- |
| Local dev servers on `127.0.0.1` / `localhost` | Works | Works |
| Outbound web, SSH, Git, Tailscale/VPN | Works | Works |
| Local printing (`localhost:631`) | Works (LAN printer sharing blocked) | Works |
| AirDrop & Continuity (Universal Clipboard, Handoff) | Works | Blocked |
| AirPlay Receiver (mirroring *to* this Mac) | Disabled (use `--keep-airplay` to keep) | Blocked |
| Dev server bound to `0.0.0.0` reached from another device | Blocked | Blocked |

> **Tip:** If you have **System Settings → General → Sharing** services enabled (Remote Login / SSH, Screen Sharing, File Sharing, Remote Management), turn off everything you do not actively use. If SSH (`22`) or SMB (`445`) is actively listening when you run this script, it leaves that daemon in the manual-review list rather than silently locking you out.
>
> **Need per-network rules?** macOS's built-in firewall cannot switch policies between home Wi-Fi and airport Wi-Fi. If you want relaxed rules at home and strict lockdown everywhere else, look at [Little Snitch](https://obdev.at/products/littlesnitch/index.html) (or use `apply --block-all`).

## Use

```sh
# 1. Inspect your Mac's current firewall posture and allowlist (read-only, no sudo)
./scripts/mac-firewall-hardening/harden-mac-firewall.sh audit

# 2. Preview every change without modifying anything
./scripts/mac-firewall-hardening/harden-mac-firewall.sh apply --dry-run

# 3. Apply strict hardening (keeps AirDrop & Continuity working)
./scripts/mac-firewall-hardening/harden-mac-firewall.sh apply
```

Optional flags for `apply`:

- `--block-all` — turns on *"Block all incoming connections"* (maximum lockdown; breaks AirDrop, Continuity, and inbound VPN/Tailscale connections).
- `--keep-airplay` — leaves AirPlay Receiver enabled instead of closing ports `5000`/`7000`.
- `--dry-run` — prints the exact commands without running them.

Run as your normal user (not `sudo ./harden-mac-firewall.sh`); the script prompts for `sudo` only for `socketfilterfw` calls so user-domain AirPlay preferences stay attached to your account.

## Develop

```sh
bash scripts/mac-firewall-hardening/harden-mac-firewall.test.sh
```

The test suite runs on both macOS and Linux (CI) using mock `socketfilterfw`, `db.plist`, `defaults`, and `netstat` fixtures, verifying `audit`, `apply`, `--block-all`, `--keep-airplay`, `--dry-run`, bundle-ID ordering on stale system extensions, idempotency on re-run, and that no private paths exist in the folder.

## Reference

- Original cybersecurity thread by `@mlosap`: https://x.com/mlosap/status/2139076080744976806
