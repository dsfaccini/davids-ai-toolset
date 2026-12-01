# waiting-on-you

A Claude Code mod that lets the agent ask you for things without stopping.

The agent calls `add` for anything it needs from you that does not block it right now: run a command, merge a PR, plug in a device, pick an option, type a value. The item goes on a **Waiting on you** pane beside the chat, a line above the prompt counts what is waiting, and the agent keeps working.

Answer an item on the pane: press **done**, pick an option, or type a value. The mod sends your answer to the agent as a prompt, which runs once the agent's current turn ends.

## Install

At a Claude Code prompt:

```
/plugin install waiting-on-you --marketplace dsfaccini/davids-ai-toolset
```

Answer `y` to add the marketplace, then pick a scope.

It needs a Claude Code newer than 2.1.296, which lacks the `tool.run` event; it is tested on 2.1.332.

## Tools

- `mcp__waiting-on-you__add`: `title`, plus optional `detail` (Markdown: the command, link or path), `unblocks` (what the agent does next), and either `options` (you pick one) or `textAnswer` (you type a value). Returns the item's id.
- `mcp__waiting-on-you__resolve`: `id`. Removes an item the agent saw done, or no longer needs.

## Where it shows

- The pane docks beside the chat in the terminal's fullscreen layout. It opens by itself from 144 columns wide; below that, press **show** on the line above the prompt.
- Clicks register in the fullscreen layout. Elsewhere, ctrl+x then tab moves the keyboard to the line or the pane.
- The list lives in the session: a restart or `--resume` starts it empty.
- Subagents are not offered the tools: an answer goes to the main session, which a subagent never reads.
- Answers land in the transcript, so never use it for a secret.

## Develop

```
claude plugin validate .
claude plugin test .
claude --plugin-dir .
```
