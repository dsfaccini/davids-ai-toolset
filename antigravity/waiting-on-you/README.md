# waiting-on-you (Antigravity)

Native Antigravity CLI (`agy`) version of [`waiting-on-you`](../../claude-code/plugins/waiting-on-you): lets the agent ask you for non-blocking actions, choices, or values and keep working.

Because `agy` CLI has no native TUI side-pane mod API, this plugin combines:

- **MCP tools (`add`, `resolve`, `list`)** bundled in `mcp_config.json` with a persistent state store (30-day TTL).
- **Always-on rule** (`rules/AGENTS.md`) instructing the agent to use `waiting-on-you` for non-blocking asks and reserve `ask_question` for blockers.
- **Lifecycle hooks** (`hooks.json`) delivering queued answers on `Stop` / `PreInvocation` when the agent is mid-turn.
- **`/statusline` script** (`scripts/statusline.py`) showing `<N> waiting on you · <title> · prefix+y` beneath the built-in status bar.
- **Herdr pane TUI & CLI** (`scripts/popup.py`) to inspect and answer open items across the originating pane or all panes, delivering immediately via `herdr agent prompt` when idle or queuing for the `Stop` hook while working, and syncing the `waiting_on_you` pane token to herdr so panes/tabs/workspaces show the peach indicator dot.

## Install

1. Clone this repo and symlink (or copy) the plugin into Antigravity's plugins directory:

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
mkdir -p ~/.gemini/config/plugins
ln -s /path/to/davids-ai-toolset/antigravity/waiting-on-you ~/.gemini/config/plugins/waiting-on-you
```

2. Add the statusline to `~/.gemini/antigravity-cli/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 ~/.gemini/config/plugins/waiting-on-you/scripts/statusline.py",
    "stack_with_default": true
  }
}
```

3. Bind the TUI as a temporary pane in `~/.config/herdr/config.toml` (using `type = "pane"` keeps herdr tab/workspace navigation and native drag-select copy working while open, and `prefix+z` unzooms it beside the agent pane):

```toml
[[keys.command]]
key = "prefix+y"
type = "pane"
command = "python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py"
```

## TUI keys

- `↑`/`↓` or `j`/`k`: select item
- `Enter`: mark done (or pick first option / prompt for text answer)
- `1`-`9`: pick numbered option
- `n`: add/edit optional note (or submit text answer); press `Ctrl+V` while typing to attach a clipboard image
- `Ctrl+V`: attach a clipboard image to the selected item (via `cc-clip paste`, `pngpaste`, `wl-paste`, or `xclip`)
- `r`: reply with note/image alone
- `d`: dismiss/resolve without prompting
- `c`: copy detail to clipboard
- `a`: toggle focused pane vs all panes
- `q` / `Esc`: close popup (also closes itself once no items remain in the current view)

## CLI fallback

```sh
python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py list --all
python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py answer <id> [--choice "..."] [--note "..."] [--image /path/to/img.png]
python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py resolve <id>
```

## Test

```sh
bash run-tests.test.sh
agy plugin validate --strict .
```
