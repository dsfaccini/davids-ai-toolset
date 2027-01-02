# Waiting on you for Muse

Muse keeps working while you answer questions or mark actions done in the shared
[waiting-on-you pane](../../antigravity/waiting-on-you#tui-keys). The plugin provides the
`woy` MCP tools `add`, `list` (with optional `all: true` for cross-session visibility), and `resolve` (scoped to the calling session) over the same store the other harnesses use, with cross-session duplicate detection on `add` (`allowDuplicate: true` overrides),
plus hooks that bind the active Muse session to its herdr pane (Muse sanitizes plugin environments, so the adapter discovers the pane via `herdr agent list` and passes the session binding to the MCP server as `ANTIGRAVITY_CONVERSATION_ID`), deliver queued answers on
your next prompt, and hold the turn open at `Stop` when an answer is waiting.

## Install

```sh
muse plugins install ~/projects/davids-ai-toolset/muse/waiting-on-you --scope user
muse plugins approve waiting-on-you
```

The bundle carries byte-identical copies of the shared core (`store.py`, `mcp_server.py`,
`agy_tasks.py` from `antigravity/waiting-on-you/scripts/`): a Muse install copies the
bundle into its cache, so it cannot reach back to the checkout at runtime. The adapter
test fails if the copies drift from the shared originals; refresh them with
`muse plugins update waiting-on-you && muse plugins approve waiting-on-you` after
changing the core (an update changes the `woy` MCP server definition hash, so the
server stays inactive until re-approved and each running session restarts).

## Answer

Use the same herdr `prefix+y` binding as the other harnesses. While Muse is working, it
picks up queued answers at `Stop` or on your next prompt; an idle Muse is handed the answer straight away through `herdr-send` instead of waiting for either. An item added with `markdown` renders its detail as Markdown in the pane. Background task watches are not
wired in the Muse port yet. A reply longer than 4000 characters arrives naming a saved file instead of carrying the text; read that file for the full text.
