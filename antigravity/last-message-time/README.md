# last-message-time (Antigravity)

Native Antigravity CLI (`agy`) version of [`last-message-time`](../../claude-code/plugins/last-message-time): tells you when the last message in a conversation was sent.

Resume a conversation, or come back to a tab you left open, and a dim line shows:

```
Last message: Fri 9 Oct, 14:32 · 3d ago
```

The hook injects it once per last message when that message is over 15 minutes old; the statusLine row stays while the last message is stale.

## Install

Clone this repo and symlink the plugin into Antigravity's plugins directory:

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
mkdir -p ~/.gemini/config/plugins
ln -s /path/to/davids-ai-toolset/antigravity/last-message-time ~/.gemini/config/plugins/last-message-time
```

For the CLI statusLine row, either use a shared `statusline.sh` that appends this plugin's segment when present (as `waiting-on-you` does), or point `statusLine` at the segment script (stacked under the built-in bar):

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 ~/.gemini/config/plugins/last-message-time/scripts/statusline.py",
    "stack_with_default": true
  }
}
```

## How it works

- `agy` has no live line above the prompt a plugin can draw, and its `SessionStart` hook does not fire when a conversation is resumed, so the hook rides `PreInvocation` at invocation 0 (the first model call of a turn) and injects the line as a step carrying markdown only you see (`metadata.user_markdown`). The IDE/App render that markdown inline; the CLI hides injected rows, so `scripts/statusline.py` renders the same line as a statusLine row under the prompt while the last message is stale (and hides once you send a prompt and a reply lands).
- The last message comes from the conversation transcript (`transcript_full.jsonl`): the latest user prompt (`USER_INPUT` / `USER_EXPLICIT`) or assistant text (`PLANNER_RESPONSE` with content) before the current prompt.
- A state file under the plugin data directory records the last reported message per conversation, so the line shows once.

## Test

```sh
python3 -m unittest discover -s tests
agy plugin validate --strict .
```
