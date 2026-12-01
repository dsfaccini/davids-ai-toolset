# waiting-on-you

A Claude Code mod that lets the agent ask you for things without stopping.

The agent calls `add` for anything it needs from you that does not block it right now: run a command, merge a PR, plug in a device, pick an option, type a value. The item goes on a **Waiting on you** pane beside the chat, a line above the prompt counts what is waiting, and the agent keeps working.

Answer an item on the pane: press **done** or one of its option buttons, or type in its note field. A button sends the note along; Enter in the field sends the note alone. The mod sends your answer to the agent as a prompt, which runs once the agent's current turn ends.

## Install

At a Claude Code prompt:

```
/plugin install waiting-on-you --marketplace dsfaccini/davids-ai-toolset
```

Answer `y` to add the marketplace, then pick a scope.

It needs a Claude Code newer than 2.1.296, which lacks the `tool.run` event; it is tested on 2.1.332.

## How agents know to use it

The plugin adds a short rule to the system prompt of every session offered `add`. It tells the agent to use the pane for anything that does not block its next step, and to keep AskUserQuestion for answers it cannot continue without. It holds over instructions that send every question to AskUserQuestion, so no CLAUDE.md line is needed.

## Tools

- `mcp__waiting-on-you__add`: `title`, plus optional `detail` (Markdown: the command, link or path), `unblocks` (what the agent does next), and either `options` (one button each) or `textAnswer` (the answer is the note field; no done button). Returns the item's id.
- `mcp__waiting-on-you__resolve`: `id`. Removes an item the agent saw done, or no longer needs.

## Where it shows

- The pane docks beside the chat in the terminal's fullscreen layout. It opens by itself from 144 columns wide; below that, press **show** on the line above the prompt.
- Clicks register in the fullscreen layout. From the keyboard, ctrl+x then tab moves into the pane; Tab or the arrows move between buttons and fields, and Enter presses.
- Unanswered items come back when you resume the session, for up to 30 days.
- Subagents are not offered the tools: an answer goes to the main session, which a subagent never reads.
- Answers land in the transcript, so never use it for a secret.

## Develop

```
claude plugin validate .
claude plugin test .
claude --plugin-dir .
```
