# waiting-on-you

A Claude Code mod that lets the agent ask you for things without stopping.

The agent calls `add` for anything it needs from you that does not block it right now: run a command, merge a PR, plug in a device, pick an option, type a value. The item goes on a **Waiting on you** pane: press **show** and it opens full-screen over the chat, a line above the prompt counts what is waiting, and the agent keeps working.

Answer an item on the pane: press **done** or one of its option buttons, or type in its note field. A button sends the note along; Enter in the field sends the note alone. The mod sends your answer to the agent as a prompt, which runs once the agent's current turn ends.

A note or reply longer than 4000 characters is not carried in the answer prompt: the mod saves it to a file in the `replies/` folder beside the state file (`~/.local/state/waiting-on-you/` by default, the folder the other harnesses' panes share) by running `python3` by argv, and the answer names that file. If that save cannot run, the note is sent inline as usual.

To drop an item without answering, press its **✕** and confirm. That starts no turn: the agent reads that you dismissed it beside its next prompt.

An item can clear itself. When the agent has a background task watching for the thing itself, such as a PR merging or an approval, it passes that task's id as `watch`. When the task exits with a code in `dismissOn` (any code, when it gives none), the item leaves the pane and the agent reads so beside the task's notification. Any other exit, or a stopped task, leaves the item on the pane with a line saying how its watch ended.

An answer can go straight to another agent. When the agent passes `route`, the pane names that agent under the item, and a press on an option with no note makes the mod run `woy-relay <hex>` itself, as a process with no shell and no tool call, so no permission rule, dialog or auto mode stands in its way. That press starts no turn: the agent reads that the answer went beside its next prompt, and the item stays gone after a resume, also under a new session id. Any other answer to a routed item (a note, a note alone), a `woy-relay` that exits non-zero or still runs after a minute, or no `woy-relay` on PATH sends the answer as a prompt, as without a route, with a line saying why it was not relayed. A non-zero exit or a timeout can come after the other agent got the answer, so that line says delivery is unconfirmed.

`woy-relay` is a command you put on PATH. Its one argument is the hex-encoded UTF-8 JSON `{"agent", "ref", "choice", "title", "followup"}`, so no title or option reaches a shell. It exits 0 only once the other agent has the answer.

## Install

At a Claude Code prompt:

```
/plugin install waiting-on-you --marketplace dsfaccini/davids-ai-toolset
```

Answer `y` to add the marketplace, then pick a scope.

It needs Claude Code 2.1.336 or newer, which adds transcript-kept plugin state (`lasts: 'transcript'`); it is tested on 2.1.336.

## How agents know to use it

The plugin adds a short rule to the system prompt of every session offered `add`. It tells the agent to use the pane for anything that does not block its next step, and to keep AskUserQuestion for answers it cannot continue without. It holds over instructions that send every question to AskUserQuestion, so no CLAUDE.md line is needed.

## Tools

- `mcp__waiting-on-you__add`: `title`, plus optional `detail` (Markdown: the command, link or path), `unblocks` (what the agent does next), either `options` (one button per line, plus optional `multiSelect` to toggle multiple options before submitting) or `textAnswer` (the answer is the note field; no done button), `allowDuplicate` (set `true` to bypass duplicate detection against open items across sessions), `watch` (a background task's id) with `dismissOn` (the exit codes that clear the item), and `route` (needs single-select `options`): `agent`, the herdr agent that asked; `ref`, that agent's own text for the ask; optional `followups`, the instruction sent with each option. Returns the item's id, or refuses a likely duplicate (unless `allowDuplicate: true`), a `watch` task that already ended, or a `route` without single-select options, `agent` or `ref`.
- `mcp__waiting-on-you__list`: optional `all` (default `false`). Returns this session's open items by default, or open items across all sessions (other Claude Code sessions and the shared waiting-on-you store) tagged with owning session, agent, and pane when `all: true`.
- `mcp__waiting-on-you__resolve`: `id`. Removes an item owned by this session that the agent saw done, or no longer needs.

## Where it shows

- The pane asks for the full seat (`placement: "full"`): on a surface with that seat, pressing **show** covers the chat full-screen, which is the comfortable shape on a phone; Escape closes it, and answering the last item closes it too. A surface without the full seat docks it beside the chat as before, self-opening from 144 columns wide; below that, press **show** on the line above the prompt.
- Taps and clicks register in the fullscreen layout. From the keyboard, ctrl+x then tab moves into the pane; Tab and Shift+Tab move between buttons and fields, Up and Down scroll, and Enter presses. In the full seat the pane takes the keys while shown; text it has no use for goes back to the prompt.
- A note you have typed but not sent survives closing the pane and restarting Claude Code: it is still in the field when the item next shows.
- While a question or a permission prompt is open, buttons still work, and a click on a note field lets you type in it. Esc gives the keys back to the dialog. Pasted text always goes to the dialog.
- A Markdown table in an item's detail that is wider than the pane shows as one bullet per row, since the terminal can't scroll a pane sideways.
- Each item opens with the local date and time it was added, to the minute. An item rebuilt from the transcript, as in a session continued under a new id, has no time to show.
- Unanswered items stay in the transcript, so they come back on resume, compaction, fork, and backgrounding.
- Inside a herdr pane (`HERDR_PANE_ID` set), open item counts sync to the `waiting_on_you` pane token (`herdr pane report-metadata`) so panes, tabs, and workspaces show the peach indicator dot and count.
- Subagents are not offered the tools: an answer goes to the main session, which a subagent never reads.
- Answers land in the transcript, so never use it for a secret.

## Develop

```
claude plugin validate .
claude plugin test .
claude --plugin-dir .
```
