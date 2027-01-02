# waiting-on-you (Antigravity)

Native Antigravity CLI (`agy`) version of [`waiting-on-you`](../../claude-code/plugins/waiting-on-you): lets the agent ask you for non-blocking actions, choices, or values and keep working.

Because `agy` CLI has no native TUI side-pane mod API, this plugin combines:

- **MCP tools (`add`, `resolve`, `list`)** bundled in `mcp_config.json` with a persistent state store (30-day TTL). `list` defaults to this session and accepts `all: true` to inspect open items across all sessions tagged with owning session, agent, and pane; `add` scans open items across all sessions and rejects likely duplicates unless `allowDuplicate: true` is passed; `resolve` only removes items owned by the calling session.
- **Always-on rule** (`rules/AGENTS.md`) instructing the agent to use `waiting-on-you` for non-blocking asks and reserve `ask_question` for blockers.
- **Lifecycle hooks** (`hooks.json`) delivering queued answers on `Stop` / `PreInvocation` when the agent is mid-turn, and notices (how a watch ended, a dismissal) as system messages on `PreInvocation` only, so a notice never starts a turn.
- **Watched tasks**: `add` takes the id of a background `run_command` task as `watch`, and the item clears itself when that task ends (see [Watches](#watches)).
- **Routed items**: `add` takes `route`, and a pressed option with no note goes to another agent through `woy-relay` (see [Routes](#routes)).
- **Markdown items**: `add` takes `markdown: true` to render `detail` as Markdown in the pane (headings, lists, code, tables, links); without it, detail shows exactly as written. Set it only when the detail carries that formatting. A detail that already reads as Markdown (a heading, **bold**, a table, a link) renders either way, so a session started before the flag existed still shows its Markdown properly. Links carry OSC 8 markers, so Cmd-click opens them and double-click selects the whole URL even when it wraps.
- **`/statusline` script** (`scripts/statusline.py`) showing `<N> waiting on you · <title> · ctrl+click or prefix+y` beneath the built-in status bar.
- **Herdr pane TUI & CLI** (`scripts/popup.py`) to inspect and answer open items across the originating pane or all panes, syncing the `waiting_on_you` pane token to herdr so panes/tabs/workspaces show the peach indicator dot.

An answer to a busy agent arrives at its next `PreInvocation` or `Stop` hook. A settled agent (`idle` or `done` in herdr, or an Antigravity pane reporting `working` only because background subagents are running while the main composer is idle and empty) is handed the answer straight away through `herdr-send` — typed, after its dialog/focus/empty-box checks, since Antigravity has no receiver — so it starts a turn with your answer instead of sleeping until your next prompt. A send that refuses or cannot be confirmed queues the answer as before, with the reason attached.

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

4. Link the herdr plugin, so Ctrl+click opens and closes the TUI:

```sh
herdr plugin link /path/to/davids-ai-toolset/antigravity/waiting-on-you/herdr-plugin
```

Ctrl+click the statusline row to open the TUI, and `✕ close (ctrl+click)` in its header to close it. herdr routes only Ctrl+click to plugins, on macOS too, and only while its `mouse_capture` is on (the default). Closing this way drops a note you are still typing; saved notes stay.

## Watches

An item can wait on something outside the conversation, such as a PR's checks or a passkey approval. The agent runs a command that ends once the item is done, such as `gh pr checks 42 --watch`, in the background with `run_command`, and passes `add` the task id it gets back (`<conversation id>/task-N`) as `watch`. It can add `dismissOn`, the exit codes that mean done (for a command that waits on an approval and exits 0 approved, 2 still pending, 3 denied, pass `[0]`).

- The task's command exits with a listed code, or with any code when the item lists none: the item leaves the pane, and nothing is sent on your behalf.
- It exits with another code: the item stays, with a dim `watch exited N` line.
- The task is canceled or killed, Antigravity stops its background tasks, or the session ends first: the item stays, with a dim `watch stopped` line. The action it asks for is still undone.
- While the task runs, the item shows a dim line saying it clears itself when its watch ends.
- The agent learns how each watch ended from a system message on its next turn.

The plugin runs no watched command: the agent starts the task with its own `run_command`, so Antigravity's approvals and `PreToolUse` hooks apply. No hook reports a task's end, so the MCP server polls each second, and the `PreInvocation` hook checks before each model call, for the message Antigravity stores when the task ends, under `~/.gemini/antigravity-cli/brain/<conversation id>/.system_generated/messages/`: its `sender` is the task id, and its text reads `Task id "…" finished with result:` with a `Command exited with code N.` line, or `… was canceled with result:`. That text is not a documented format, so a change in it leaves watches running until the session ends. A crashed session's watches read as stopped the next time anything reads the list.

## Routes

An answer can go straight to another agent. `add` takes `route` on an item with options: `agent`, the herdr agent that asked; `ref`, that agent's own text for the ask; optional `followups`, the instruction sent with each option.

- The TUI names that agent under a routed item.
- A pressed option with no note or image runs `woy-relay <hex>` from the TUI's process (or `/woy` in Pax), with no shell. Exit 0: the item is gone, nothing is sent to the agent that added it, and it reads that the answer went through its route in a system message on its next turn.
- A note, an image, no option, a `woy-relay` that exits non-zero or runs past a minute, an interrupted relay, or no `woy-relay` on PATH: the answer is delivered as without a route, with a line saying why it was not relayed. A non-zero exit or a timeout can come after the other agent got the answer, so that line says delivery is unconfirmed.
- `woy-relay` is a command you put on PATH. Its one argument is the hex-encoded UTF-8 JSON `{"agent", "ref", "choice", "title", "followup", "pane"}`, with `pane` the herdr pane of the session that added the item. It exits 0 only once the other agent has the answer. A press waits for it, up to a minute, and a timeout stops it with everything it started. The TUI drops the keys typed while it waits.

A note or reply longer than 4000 characters is not carried in the answer text: it is saved to a file in the `replies/` folder beside the state file (attached images already live in `images/` the same way, as paths), and the answer names that file. The agent reads the file when it needs the full text. Short notes stay inline.

## TUI keys

The selected item opens with the local date and time it was added, to the minute; `list` puts that time before each id.

- `↑`/`↓` or `j`/`k`: select item (or scroll the body line-by-line when only one item is shown; trackpad/wheel uses alternate scroll `?1007h` so unmodified drag-select and double-click URL selection stay intact)
- `Ctrl+D`/`Ctrl+U`, `PgUp`/`PgDn`, `Shift+↑`/`Shift+↓`, or `J`/`K`: scroll the selected item's detail when it runs past the pane
- `Enter`: mark done (or pick first option on single-select; submit toggled options on multi-select; on a text-answer item, submit saved notes/images or prompt for a single answer when none are saved)
- `1`-`9`: pick numbered option (or toggle checkbox on multi-select items; options render one per line)
- `n`: add a new saved note without sending (repeatable for multiple notes, including on text-answer items); while typing, `Ctrl+V` attaches a clipboard image and `Option+Backspace` (Esc then DEL) deletes a word. Pasted or dictated text stays in the note with its line breaks as spaces: the TUI turns on bracketed paste, and reads a line break followed at once by more input as text, not Enter. A paste in the item list is ignored.
- `e`: edit a saved note (edits directly when there is one; with 2+ notes, opens a quick picker where `1`-`9` or `↑`/`↓` + `Enter` edits, `d`/`Backspace` deletes, and `Esc` cancels). Clearing a note's text and pressing `Enter` deletes it. Multiple notes are sent to the agent as a bulleted list (`Notes:` / `- ...`).
- `Ctrl+V`: attach a clipboard image to the selected item (via `cc-clip paste`, `pngpaste`, `wl-paste`, or `xclip`)
- `r`: reply with saved notes/images alone (or prompt once if none are saved)
- `d`: dismiss without answering, after a `y`/`n` confirmation; the agent learns of it from a system message on its next turn
- `c`: copy detail to clipboard
- Saved notes and attached images stay on the item when the popup closes; reopening shows them again (`n` adds another, `e` edits). They clear when the item is answered, dismissed, or resolved.
- `a`: cycle focused pane → all live panes → all panes including closed/detached sessions (toggles focused pane vs all panes when no closed/detached items exist)
- Ctrl+click on `✕ close` in the header: close popup (needs the herdr plugin, install step 4; a pane too narrow for the label omits it)
- `q` / `Esc`: close popup (also closes itself once no items remain in the current view). Only an Esc pressed on its own closes the popup or cancels the note being typed; an escape sequence such as `Option+Backspace` does neither.

## CLI fallback

```sh
python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py list --all
python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py answer <id> [--choice "..." ...] [--note "..."] [--image /path/to/img.png]
python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py resolve <id>
python3 ~/.gemini/config/plugins/waiting-on-you/scripts/popup.py reconcile
```

`resolve` removes the item without a confirmation and without telling the agent.

## Test

```sh
bash run-tests.test.sh
agy plugin validate --strict .
```
