# davids-ai-toolset

Skills, Claude Code plugins and extensions for other AI coding assistants.

## Layout

| Path | Holds | Install |
| --- | --- | --- |
| `skills/<name>/` | Agent Skills (`SKILL.md`), for any harness that reads them | `npx skills add dsfaccini/davids-ai-toolset` |
| `claude-code/plugins/<name>/` | Claude Code plugins: mods, hooks, commands, subagents. Code that several harnesses share lives here too | `/plugin install <name> --marketplace dsfaccini/davids-ai-toolset` |
| `<harness>/<name>/` | Extensions and hooks for one other harness (`antigravity`, `codex`, `pi`, `opencode`, ...), which may run code from a Claude Code plugin | See the item's README |
| `scripts/<name>/` | Standalone developer workstation scripts with tests and a README | Run directly from the folder |

## Index

### Skills

- [disk-light-worktrees](skills/disk-light-worktrees): sets up git worktrees with artifact-fs, a lazy FUSE checkout with a shared blob cache, for a fraction of a normal worktree's disk.
- [docs-review](skills/docs-review): audits a repository's user-facing docs, site pages, packaged skills, and guides via parallel light-model exploration, adversarial lead verification, and CI guard graduation.
- [spotlight-vendor-exclude](skills/spotlight-vendor-exclude): keeps macOS Spotlight out of `node_modules`, build output and package caches, so installs stop flooding the indexer while source folders stay searchable.

### Scripts

- [mac-firewall-hardening](scripts/mac-firewall-hardening): audits and hardens the macOS Application Firewall on developer Macs (stealth mode, disable signed auto-allow, block dev runtimes inbound while keeping localhost and active VPN extensions working, close AirPlay Receiver).

### Claude Code plugins

- [agent-row-details](claude-code/plugins/agent-row-details): adds each subagent's model and token count to its row in the agent list.
- [last-message-time](claude-code/plugins/last-message-time): shows when the last message was sent, after a resume or a long idle.
- [last-message-time](muse/last-message-time): on session start, reports when the last message was sent, after a resume or a long idle.
- [sfw-package-manager-guard](claude-code/plugins/sfw-package-manager-guard): blocks package installs bypassing Socket Firewall (`sfw`) shims, including path-invoked package managers, `PATH=` overrides, and `python`/`python3 -m pip install|download|wheel`. Also installs into Grok Build, Codex, Antigravity and mastracode.
- [shell-guards](claude-code/plugins/shell-guards): compiled PreToolUse guards blocking force pushes, busy-wait loops, broad process kills, unapproved recursive deletes, secret reads, `git --no-verify`, headless `claude -p`, manual `uv.lock`/drizzle meta edits, whole-suite test/typecheck runs in `pydantic-ai`, and (opt-in) unshimmed package installs. Also installs into Grok Build, Codex, Antigravity, pi, opencode2 and mastracode.
- [waiting-on-you](claude-code/plugins/waiting-on-you): a pane of actions and questions the agent is waiting on you for; it keeps working, and hears your answer when you give it.

### Antigravity plugins

- [last-message-time](antigravity/last-message-time): on the first model call of a turn, reports when the last message was sent, after a resume or a long idle.
- [sfw-package-manager-guard](antigravity/sfw-package-manager-guard): native Antigravity plugin blocking package installs that bypass Socket Firewall shims.
- [shell-guards](antigravity/shell-guards): native Antigravity plugin running `shell-guards` before shell and file tool calls.
- [waiting-on-you](antigravity/waiting-on-you): native Antigravity plugin for non-blocking user asks via MCP tools, `/statusline`, lifecycle hooks, and a herdr pane TUI.

### Pax plugins

- [waiting-on-you](pax/waiting-on-you): native Pax (`pydantic-ai-pax`) drop-in plugin for non-blocking user asks with agent tools, status-bar summary, `/woy` command, native image attachments, and the shared herdr pane TUI.

### pi extensions

- [shell-guards](pi/shell-guards): runs shell-guards before every pi `bash` call.

### opencode plugins

- [shell-guards](opencode/shell-guards): runs shell-guards before every opencode2 `shell` call.

### Codex plugins and hooks

- [duplicate-thread-guard](codex/duplicate-thread-guard): stops an agent from creating the same Codex app task twice.
- [sfw-package-manager-guard](codex/sfw-package-manager-guard): Codex `PreToolUse` hook config blocking unshimmed package installs.
- [session-details](codex/session-details): shows subagent models, token counts, and the last message time in the Codex CLI footer.
- [shell-guards](codex/shell-guards): Codex `PreToolUse` hook config running `shell-guards`.
- [waiting-on-you](codex/waiting-on-you): non-blocking actions and questions for Codex with the shared herdr pane.
- [waiting-on-you](muse/waiting-on-you): native Muse plugin for non-blocking user asks with woy MCP tools, pickup hooks, and the shared herdr pane.
