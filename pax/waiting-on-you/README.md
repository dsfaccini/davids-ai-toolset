# waiting-on-you (Pax)

Native [Pax](https://github.com/pydantic/pydantic-ai) (`pydantic-ai-pax`) drop-in plugin for [`waiting-on-you`](../../claude-code/plugins/waiting-on-you): lets the agent ask you for non-blocking actions, choices, or values and keep working.

Shares the persistent state store and herdr pane TUI with [`antigravity/waiting-on-you`](../../antigravity/waiting-on-you):

- **Agent tools (`waiting_on_you_add`, `waiting_on_you_resolve`, `waiting_on_you_list`)** and instructions, scoped to the main conversation (omitted on delegated sub-agents and headless `-p` runs).
- **Status-bar segment** showing `<N> waiting on you: <title> (prefix+y)` in Pax's footer while items are open.
- **Native answer + image delivery**: watches the shared store and delivers answers straight into Pax via `host.send_input(text, images=...)` — immediately when idle, or queued behind the running turn while working — attaching images pasted in the herdr TUI (`Ctrl+V` via `cc-clip paste`) as native `BinaryContent` blocks.
- **Herdr integration**: syncs the `waiting_on_you` pane token to herdr for the peach indicator dot, and works with the same `prefix+y` herdr pane TUI (`antigravity/waiting-on-you/scripts/popup.py`).
- **`/woy` slash command** (available mid-turn) to list, answer, or resolve items directly from Pax even outside herdr.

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
/woy answer <id> [--choice "..."] [--note "..."] [--image /path/to/img.png] [--reply]
/woy resolve <id>
```

## Test

```sh
bash run-tests.test.sh
```
