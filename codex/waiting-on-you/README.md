# Waiting on you for Codex

Codex keeps working while you answer questions or mark actions done in the shared [waiting-on-you pane](../../antigravity/waiting-on-you#tui-keys). The plugin provides the `woy` MCP tools `add`, `list` (with optional `all: true` for cross-session visibility), and `resolve` (scoped to the calling thread), with cross-session duplicate detection on `add` (`allowDuplicate: true` overrides).

## Install

Run these commands with Codex CLI and Python 3.10 or newer on your PATH.

```sh
codex plugin marketplace add dsfaccini/davids-ai-toolset
codex plugin add waiting-on-you@davids-ai-toolset
```

To install from a local checkout, pass its path to `codex plugin marketplace add`. The marketplace packages the Codex adapter alongside the shared Python scripts in [the waiting-on-you plugin folder](../../antigravity/waiting-on-you).

Start a new Codex session and use `/hooks` to review and trust the Waiting on you hooks. You can approve tool calls individually or allow this plugin's tools in `~/.codex/config.toml`:

```toml
[plugins."waiting-on-you@davids-ai-toolset".mcp_servers.woy]
default_tools_approval_mode = "approve"
```

## Answer

Use the same herdr `prefix+y` binding as Antigravity and Pax. If the originating thread is outside herdr, press `a` to see all items. You can also run these commands from a checkout:

```sh
python3 antigravity/waiting-on-you/scripts/popup.py list --all
python3 antigravity/waiting-on-you/scripts/popup.py answer ITEM_ID --choice "Yes"
```

Use `--note "your answer"` for a typed answer, or run `answer ITEM_ID` to mark an action done.

Items added with `markdown` render their detail as Markdown in the pane; plain detail shows as written. While Codex is working, it picks up queued answers when the turn is about to end. An idle thread is handed the answer straight away through `herdr-send` (session-syncer, no typing). Dismissals and successful `woy-relay` deliveries appear on the next prompt. Background task watches are available in the Antigravity and Pax ports. The Codex port accepts image file paths from the shared popup as text.

Run the shared test suite with `bash antigravity/waiting-on-you/run-tests.test.sh`.
