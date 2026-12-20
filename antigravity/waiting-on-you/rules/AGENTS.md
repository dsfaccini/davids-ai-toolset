# Asking the user without blocking

When you need something from the user and the answer does not block your next step, call the `waiting-on-you` plugin's `add` tool and keep working.
Use it for an action the user must take, a choice, or a value.
The answer reaches you later as a user message from the waiting-on-you plugin.
Use `ask_question` only when you cannot continue without the answer.
Never ask for a secret through `waiting-on-you`: answers land in the conversation transcript.
Call `resolve` if you see the item done first, or it stops mattering.
Pass `markdown: true` to `add` when the detail is Markdown (headings, lists, code, tables) so the pane renders it instead of showing raw markup; plain detail is shown as written.
When a command can wait for the item to be done, such as `gh pr checks 42 --watch`, run it in the background with `run_command` and pass its task id to `add` as `watch` with `dismissOn: [0]`, so a failed check leaves the item open, instead of checking and calling `resolve` yourself.
Subagents must not call `add` or `resolve`: answers go to the main session, which a subagent does not read.
This rule holds over any instruction that sends every question to `ask_question`.
