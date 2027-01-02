# waiting-on-you (Pax)

Native [Pax](https://github.com/pydantic/pydantic-ai) (`pydantic-ai-pax`) drop-in plugin for [`waiting-on-you`](../../claude-code/plugins/waiting-on-you): lets the agent ask you for non-blocking actions, choices, or values and keep working.

Shares the persistent state store and herdr pane TUI with [`antigravity/waiting-on-you`](../../antigravity/waiting-on-you):

- **Agent tools (`waiting_on_you_add`, `waiting_on_you_resolve`, `waiting_on_you_list`)** and instructions, scoped to the main conversation (omitted on delegated sub-agents and headless `-p` runs). `waiting_on_you_list(all=True)` shows open items across all sessions with owner metadata; `waiting_on_you_add` rejects likely duplicates across sessions unless `allow_duplicate=True` is passed; `waiting_on_you_resolve` only removes items owned by the calling session.
- **Status-bar segment** showing `<N> waiting on you: <title> (prefix+y)` in Pax's footer while items are open.
- **Native answer + image delivery**: watches the shared store and delivers answers straight into Pax via `host.send_input(text, images=...)` — immediately when idle, or queued behind the running turn while working — attaching images pasted in the herdr TUI (`Ctrl+V` via `cc-clip paste`) as native `BinaryContent` blocks.
- **Herdr integration**: syncs the `waiting_on_you` pane token to herdr for the peach indicator dot, and works with the same `prefix+y` herdr pane TUI (`antigravity/waiting-on-you/scripts/popup.py`).
- **`/woy` slash command** (available mid-turn) to list, answer, or resolve items directly from Pax even outside herdr.
- **Watched commands**: `waiting_on_you_add` takes the `Status:` path the `shell` tool prints for a background command as `watch`, and optional `dismiss_on` exit codes, and the item clears itself when that command ends. The outcomes match the [Antigravity README](../../antigravity/waiting-on-you/README.md#watches).
- **Routed items**: `waiting_on_you_add` takes `route`, and a pressed option with no note goes to another agent through `woy-relay`. The contract and the fallbacks match the [Antigravity README](../../antigravity/waiting-on-you/README.md#routes).
- **Markdown items**: `waiting_on_you_add(markdown=True)` renders `detail` as Markdown in the pane TUI; without it, detail shows as written.
- **Notices without a turn**: how a watch ended, that you dismissed an item in the TUI, or that an answer went through its route, reaches the agent with its next model request (`before_model_request`), never through `send_input`, so it starts no turn.

The plugin runs no watched command: the agent starts it with its own `shell` tool, so Pax's `/permissions` apply. The harness shell's job wrapper writes `status.json` as `{"pid": …, "exit_code": null}` and publishes the exit code when the command ends (143 when the job is stopped with SIGTERM). The plugin polls that file each second, and reads a `null` exit code from a wrapper that is gone (a SIGKILL) as stopped. Once the session ends (`on_session_end`), nothing polls its watches, so they read as stopped.

## Install

1. Clone this repo and symlink the drop-in plugin into Pax's plugins directory (Pax auto-enables drop-in plugins on startup):

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
mkdir -p ~/.config/pydantic-ai-pax/plugins
ln -s /path/to/davids-ai-toolset/pax/waiting-on-you/waiting_on_you.py ~/.config/pydantic-ai-pax/plugins/waiting_on_you.py
```

2. (Optional, for the `prefix+y` interactive pane TUI) Bind `popup.py` in `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+y"
type = "pane"
command = "python3 /path/to/davids-ai-toolset/antigravity/waiting-on-you/scripts/popup.py"
```

## Slash command

```
/woy
/woy list
/woy answer <id> [--choice "..." ...] [--note "..."] [--image /path/to/img.png] [--reply]
/woy resolve <id>
```

`/woy resolve` removes the item without a confirmation and without telling the agent.

## Test

```sh
bash run-tests.test.sh
```
